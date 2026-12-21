"""Exercise clean source releases through the public CLI with real Git commits."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "release_from_git.py"


class GitReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.release = self.root / "release"
        self.db = self.root / "original.sqlite3"
        self.db.write_bytes(b"existing ledger remains untouched\x00")
        self.binding = self.root / "toolkit.json"
        self.binding.write_text(json.dumps({"db": str(self.db), "queue": "original-queue",
                                            "policy": "existing policy"}), encoding="utf-8")
        for name in ("dsh/bridge.py", "runtime/app.py", "runtime/workspace_tool.py"):
            self.write(name, b"# committed source\n")
        self.write("runtime/workspace-tool.json", b'{"name":"toolkit"}\n')
        self.write("assets/binary.dat", b"\x00\xff\r\n")
        self.write("deployments/old/overlay/runtime/app.py", b"obsolete duplicate source\n")
        self.write(".github/workflows/ci.yml", b"name: historical CI\n")
        self.write(".gitignore", b"runtime/data/\nprivate-config.json\n")
        self.run_git("init", "-q")
        self.run_git("add", ".")
        self.run_git("-c", "user.name=Release Test", "-c", "user.email=release-test@example.invalid",
                     "commit", "-qm", "Initial release fixture")
        self.commit = self.run_git("rev-parse", "HEAD").strip()

    def write(self, name, data):
        target = self.source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def run_git(self, *args):
        result = subprocess.run(["git", "-C", str(self.source), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def cli(self, *args, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def prepare(self, ok=True, commit=None, db=None):
        return self.cli("prepare", "--source", self.source, "--commit", commit or self.commit,
                        "--destination", self.release, "--binding", self.binding,
                        "--db", db or self.db, ok=ok)

    def verify(self, ok=True, digest=None):
        args = ["verify", "--release", self.release, "--commit", self.commit]
        if digest:
            args.extend(["--manifest-sha256", digest])
        return self.cli(*args, ok=ok)

    def test_release_is_committed_source_without_old_overlays_or_local_data(self):
        self.write("runtime/data/tasks.sqlite3", b"ignored local ledger")
        self.write("private-config.json", b"ignored local host settings")
        before_db, before_binding = self.db.read_bytes(), self.binding.read_bytes()
        result = self.prepare()
        self.assertFalse(result["activated"])
        self.assertEqual(result["commit"], self.commit)
        self.assertEqual((self.release / "assets/binary.dat").read_bytes(), b"\x00\xff\r\n")
        for excluded in ("deployments", ".github", ".git", "runtime/data", "private-config.json"):
            self.assertFalse((self.release / excluded).exists(), excluded)
        manifest = json.loads((self.release / "RELEASE-MANIFEST.json").read_bytes())
        self.assertNotIn(str(self.binding), json.dumps(manifest))
        self.assertEqual(self.db.read_bytes(), before_db)
        self.assertEqual(self.binding.read_bytes(), before_binding)
        self.assertTrue(self.verify(digest=result["manifest_sha256"])["verified"])
        self.assertEqual(self.run_git("status", "--porcelain"), "")

    def test_tracked_staged_and_untracked_changes_are_rejected(self):
        for kind in ("tracked", "staged", "untracked"):
            with self.subTest(kind=kind):
                if kind == "untracked":
                    self.write("new.py", b"unexpected source")
                else:
                    self.write("runtime/app.py", b"uncommitted source")
                    if kind == "staged":
                        self.run_git("add", "runtime/app.py")
                result = self.prepare(ok=False)
                self.assertIn("clean checkout", result["error"])
                self.assertFalse(self.release.exists())
                self.run_git("reset", "--hard", "-q", self.commit)
                (self.source / "new.py").unlink(missing_ok=True)

    def test_branch_and_wrong_exact_commit_are_rejected(self):
        self.assertIn("full 40-character", self.prepare(ok=False, commit="main")["error"])
        self.assertIn("HEAD", self.prepare(ok=False, commit="a" * 40)["error"])
        self.assertFalse(self.release.exists())

    def test_checkout_crlf_conversion_does_not_change_release_bytes(self):
        self.run_git("config", "core.autocrlf", "true")
        app = self.source / "runtime/app.py"
        app.unlink()
        self.run_git("checkout", "--", "runtime/app.py")
        self.assertEqual(app.read_bytes(), b"# committed source\r\n")
        self.assertEqual(self.run_git("status", "--porcelain"), "")
        self.prepare()
        self.assertEqual((self.release / "runtime/app.py").read_bytes(), b"# committed source\n")
        self.assertTrue(self.verify()["verified"])

    def test_existing_destination_and_different_ledger_are_never_replaced(self):
        other = self.root / "other.sqlite3"
        other.write_bytes(b"not the configured ledger")
        self.assertIn("does not match", self.prepare(ok=False, db=other)["error"])
        self.assertFalse(self.release.exists())
        self.release.mkdir()
        sentinel = self.release / "sentinel.txt"
        sentinel.write_bytes(b"keep me")
        self.assertIn("already exists", self.prepare(ok=False)["error"])
        self.assertEqual(sentinel.read_bytes(), b"keep me")

    def test_verify_rejects_changed_missing_and_added_source(self):
        self.prepare()
        app = self.release / "runtime/app.py"
        original = app.read_bytes()
        app.write_bytes(b"changed")
        self.assertIn("source changed", self.verify(ok=False)["error"])
        app.unlink()
        self.assertIn("missing=", self.verify(ok=False)["error"])
        app.write_bytes(original)
        extra = self.release / "runtime/extra.py"
        extra.write_bytes(b"unexpected")
        self.assertIn("extra=", self.verify(ok=False)["error"])

    def test_real_import_cache_is_allowed_but_extra_source_and_orphan_cache_are_not(self):
        self.prepare()
        env = dict(os.environ)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env.pop("PYTHONPYCACHEPREFIX", None)
        result = subprocess.run([sys.executable, "-c", "import runtime.app"], cwd=self.release,
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cache = self.release / "runtime/__pycache__"
        self.assertTrue(list(cache.glob("app.*.pyc")))
        self.assertTrue(self.verify()["verified"])
        extra = cache / "intruder.py"
        extra.write_bytes(b"unexpected executable source")
        self.assertIn("extra=", self.verify(ok=False)["error"])
        extra.unlink()
        orphan = cache / ("missing." + sys.implementation.cache_tag + ".pyc")
        orphan.write_bytes(b"not a cache for tracked source")
        self.assertIn("extra=", self.verify(ok=False)["error"])

    def test_manifest_identity_and_binding_ledger_are_checked(self):
        result = self.prepare()
        self.assertIn("expected SHA256", self.verify(ok=False, digest="0" * 64)["error"])
        self.assertTrue(self.verify(digest=result["manifest_sha256"])["verified"])
        replacement = self.root / "replacement.sqlite3"
        replacement.write_bytes(b"wrong ledger")
        self.binding.write_text(json.dumps({"db": str(replacement)}), encoding="utf-8")
        self.assertIn("does not match", self.verify(ok=False)["error"])

    def test_tracked_symlink_is_rejected_without_reading_its_target(self):
        try:
            (self.source / "external.py").symlink_to(self.binding)
        except (OSError, NotImplementedError):
            self.skipTest("Creating symlinks requires privileges on this host")
        self.run_git("add", "external.py")
        self.run_git("-c", "user.name=Release Test", "-c", "user.email=release-test@example.invalid",
                     "commit", "-qm", "Symlink fixture")
        self.commit = self.run_git("rev-parse", "HEAD").strip()
        self.assertIn("symlinks or submodules", self.prepare(ok=False)["error"])
        self.assertFalse(self.release.exists())

    def test_executable_mode_is_preserved_and_verified(self):
        if os.name == "nt":
            self.skipTest("POSIX executable permission check")
        self.write("run.sh", b"#!/bin/sh\nexit 0\n")
        (self.source / "run.sh").chmod(0o755)
        self.run_git("add", "run.sh")
        self.run_git("-c", "user.name=Release Test", "-c", "user.email=release-test@example.invalid",
                     "commit", "-qm", "Executable fixture")
        self.commit = self.run_git("rev-parse", "HEAD").strip()
        self.prepare()
        target = self.release / "run.sh"
        self.assertTrue(target.stat().st_mode & 0o111)
        target.chmod(0o644)
        self.assertIn("executable mode", self.verify(ok=False)["error"])


if __name__ == "__main__":
    unittest.main()
