"""Isolated tests for the YonBuddy optional-skill context profile."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


HERE = Path(__file__).resolve().parents[1]
WORKSPACE_SOURCE = HERE.parents[1]
ACTIVE_SOURCE = WORKSPACE_SOURCE / ".yonbuddy" / "skills"
PROFILE_PATH = HERE / "context_profile.json"
APPLIER_PATH = HERE / "apply_context_profile.py"
QUICK_VALIDATE = Path.home() / Path(r".codex\skills\.system\skill-creator\scripts\quick_validate.py")
APP_SERVER = Path.home() / Path(r"AppData\Roaming\yonyou-bridge\bin\codex-app-server.exe")
CODEX_HOME = Path.home() / Path(r"AppData\Roaming\yonyou-bridge\codex-home")

spec = importlib.util.spec_from_file_location("apply_context_profile", APPLIER_PATH)
APPLIER = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(APPLIER)
PROFILE = json.loads(PROFILE_PATH.read_text(encoding="utf-8-sig"))


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_snapshot(root: Path) -> dict[str, tuple[str, str]]:
    """Hash every file and preserve empty directories/symlink targets in the snapshot."""
    result: dict[str, tuple[str, str]] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            result[relative] = ("symlink", os.readlink(path))
        elif path.is_dir():
            result[relative] = ("directory", "")
        else:
            result[relative] = ("file", file_sha256(path))
    return result


def copy_tree(source: Path, destination: Path) -> None:
    if not source.is_dir():
        raise AssertionError(f"Required fixture source is missing: {source}")
    # Dereference managed skill junctions into the temp fixture so every assertion
    # observes the bytes that a directory rename will preserve.
    shutil.copytree(source, destination, symlinks=False)


def build_workspace(temp_root: Path) -> Path:
    workspace = temp_root / "workspace"
    skills = workspace / ".yonbuddy" / "skills"
    skills.parent.mkdir(parents=True)
    # The clean Git release has no personal skill tree. Supply representative
    # fixture bundles rather than reading or mutating a user's installed skills.
    names = set(PROFILE["optional_skills"]) | {"unrelated", "yonclaw-tasks"}
    aliases = {entry["directory"]: entry["canonical"] for entry in PROFILE["duplicate_entries"]}
    names.update(aliases)
    names.update(aliases.values())
    for name in names:
        target = skills / name
        target.mkdir(parents=True)
        source = f"---\nname: {aliases.get(name, name)}\ndescription: Fixture bundle for migration tests.\n---\n\n# Fixture\n\nBytes must be preserved.\n"
        (target / "SKILL.md").write_text(source, encoding="utf-8")
        (target / "assets").mkdir()
        (target / "assets" / "payload.bin").write_bytes(b"fixture\x00\xff")
    destination = workspace / ".skill-sources" / "session-log-recovery"
    destination.parent.mkdir()
    copy_tree(skills / "session-log-recovery", destination)
    (workspace / "unrelated-workspace-file.txt").write_text("leave me alone\n", encoding="utf-8")
    sentinel = workspace / ".yonbuddy" / "skills" / ".context-profile-sentinel"
    sentinel.mkdir()
    (sentinel / "keep.bin").write_bytes(b"unchanged-skill-root-data\x00")
    return workspace


def normalized(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve())).replace("\\", "/")


def native_skill_list(workspace: Path) -> list[dict]:
    """Use the installed app-server's read-only skills/list method; no thread or turn."""
    if not APP_SERVER.is_file() or not CODEX_HOME.is_dir():
        raise unittest.SkipTest("Installed YonBuddy app-server/CODEX_HOME is unavailable")
    env = os.environ.copy()
    env["CODEX_HOME"] = str(CODEX_HOME)
    process = subprocess.Popen(
        [str(APP_SERVER), "--listen", "stdio://", "--session-source", "vscode"],
        cwd=workspace,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    messages: queue.Queue = queue.Queue()

    def read_messages() -> None:
        assert process.stdout
        for line in process.stdout:
            try:
                messages.put(json.loads(line))
            except ValueError:
                continue

    reader = threading.Thread(target=read_messages, daemon=True)
    reader.start()

    def send(value: dict) -> None:
        assert process.stdin
        process.stdin.write(json.dumps(value, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def response(request_id: int, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                message = messages.get(timeout=min(1.0, max(0.05, deadline - time.monotonic())))
            except queue.Empty:
                if process.poll() is not None:
                    break
                continue
            if message.get("id") == request_id:
                return message
        raise AssertionError(f"App-server did not return response id {request_id}")

    try:
        send({
            "method": "initialize",
            "id": 1,
            "params": {
                "clientInfo": {"name": "context-profile-fixture", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        })
        initialized = response(1)
        if "error" in initialized:
            raise AssertionError(f"App-server initialize failed: {initialized['error']}")
        send({"method": "initialized", "params": {}})
        send({"method": "skills/list", "id": 2, "params": {"cwd": str(workspace)}})
        listed = response(2)
        if "error" in listed:
            raise AssertionError(f"Read-only skills/list failed: {listed['error']}")
        groups = (listed.get("result") or {}).get("data") or []
        if not groups or not isinstance(groups[0], dict):
            raise AssertionError(f"Unexpected skills/list response shape: {type(groups).__name__}")
        return groups[0].get("skills") or []
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for stream in (process.stdin, process.stdout):
            if stream is not None and not stream.closed:
                stream.close()
        reader.join(timeout=1)


class ContextProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="yonbuddy-context-profile-")
        self.root = Path(self.temp.name)
        self.workspace = build_workspace(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_apply(self, record: Path) -> dict:
        return APPLIER.apply(self.workspace, PROFILE, record, mutate=True)

    def test_moves_preserve_all_skill_bytes_except_diagnostic_entrypoints(self) -> None:
        workspace = self.workspace
        active = workspace / ".yonbuddy" / "skills"
        optional = workspace / ".yonbuddy" / "optional-skills"
        archive = workspace / ".yonbuddy" / "skill-archive"
        names = PROFILE["optional_skills"]
        before = {name: tree_snapshot(active / name) for name in names}
        duplicate_name = PROFILE["duplicate_entries"][0]["directory"]
        duplicate_before = tree_snapshot(active / duplicate_name)
        canonical_before = tree_snapshot(active / PROFILE["duplicate_entries"][0]["canonical"])
        source_diag = workspace / ".skill-sources" / "session-log-recovery"
        source_diag_before = tree_snapshot(source_diag) if source_diag.exists() else None
        original_entry = (active / "session-log-recovery" / "SKILL.md").read_bytes()
        original_source = (source_diag / "SKILL.md").read_bytes() if source_diag_before else None
        unrelated_before = tree_snapshot(active / "unrelated") if (active / "unrelated").exists() else None
        sentinel_before = tree_snapshot(active / ".context-profile-sentinel")
        unrelated_file = workspace / "unrelated-workspace-file.txt"
        unrelated_file_before = file_sha256(unrelated_file)

        summary = self.run_apply(self.root / "record-first")

        self.assertEqual(len(names), sum(1 for move in summary["moves"] if move["name"] in names))
        self.assertEqual("apply", summary["mode"])
        for name in names:
            source = active / name
            target = optional / name
            self.assertFalse(source.exists(), name)
            self.assertTrue((target / "SKILL.md").is_file(), name)
            expected = dict(before[name])
            if name == "session-log-recovery":
                # Apply the same pure transform to the source fixture to derive
                # the only allowed entrypoint edit.
                source_copy = self.root / "expected-session-log-recovery.md"
                source_copy.write_bytes(original_entry)
                expected_bytes = APPLIER.narrow_diagnostic(source_copy.read_bytes(), PROFILE)
                expected["SKILL.md"] = ("file", hashlib.sha256(expected_bytes).hexdigest())
                self.assertEqual(expected_bytes, (target / "SKILL.md").read_bytes())
            self.assertEqual(expected, tree_snapshot(target), name)
        self.assertEqual(duplicate_before, tree_snapshot(archive / duplicate_name))
        self.assertEqual(canonical_before, tree_snapshot(active / PROFILE["duplicate_entries"][0]["canonical"]))
        self.assertEqual(unrelated_file_before, file_sha256(unrelated_file))
        self.assertEqual(sentinel_before, tree_snapshot(active / ".context-profile-sentinel"))
        if unrelated_before is not None:
            self.assertEqual(unrelated_before, tree_snapshot(active / "unrelated"))
        if source_diag_before is not None:
            expected_source = dict(source_diag_before)
            source_bytes = original_source
            updated = APPLIER.narrow_diagnostic(source_bytes, PROFILE)
            expected_source["SKILL.md"] = ("file", hashlib.sha256(updated).hexdigest())
            self.assertEqual(expected_source, tree_snapshot(source_diag))

        # All non-entry resources are byte-identical, including any openai.yaml,
        # scripts, references and assets present in the installed source trees.
        for name in names:
            target = optional / name
            for rel, (kind, sha) in before[name].items():
                if name == "session-log-recovery" and rel == "SKILL.md":
                    continue
                self.assertEqual((kind, sha), tree_snapshot(target)[rel], f"{name}/{rel}")

        diagnostic = (optional / "session-log-recovery" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(PROFILE["diagnostic_description"], diagnostic.split("---", 2)[1])
        self.assertIn(PROFILE["diagnostic_scope"], diagnostic)
        self.assertIn("registered work through YonTask", diagnostic)
        diagnostic_scope = diagnostic.split(APPLIER.SCOPE_START, 1)[1].split(APPLIER.SCOPE_END, 1)[0]
        self.assertIn("conversation-log and native history-index diagnosis only", diagnostic_scope)
        self.assertIn("Do not reconstruct ordinary task progress from transcripts", diagnostic_scope)

        router = active / "optional-skills" / "SKILL.md"
        router_text = router.read_text(encoding="utf-8")
        links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", router_text)
        linked = set()
        for link in links:
            target = (router.parent / link).resolve()
            self.assertTrue(target.is_file(), link)
            linked.add(target.parent.name)
        self.assertEqual(set(names), linked.intersection(set(names)))
        validate_skills = [router, optional / "session-log-recovery" / "SKILL.md"]
        if QUICK_VALIDATE.is_file():
            for skill_file in validate_skills:
                result = subprocess.run(
                    [sys.executable, "-X", "utf8", str(QUICK_VALIDATE), str(skill_file.parent)],
                    cwd=HERE,
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    timeout=60,
                )
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def test_second_apply_with_fresh_record_is_idempotent(self) -> None:
        first = self.run_apply(self.root / "record-first")
        after_first = tree_snapshot(self.workspace)
        second = self.run_apply(self.root / "record-second")
        after_second = tree_snapshot(self.workspace)
        self.assertEqual([], second["file_changes"])
        self.assertTrue(all(move["status"] == "already_moved" for move in second["moves"]))
        self.assertEqual(after_first, after_second)
        self.assertTrue(first["file_changes"])

    def test_deep_record_path_uses_short_numbered_backups_and_preserves_bytes(self) -> None:
        # Match the deep task-record path that exceeded MAX_PATH when backups
        # used a full-path hash as the filename.
        record = self.root / ("r" * 140) / ("s" * 10) / "a2"
        projected_old_backup = (
            record / "context-profile-backup" /
            ("e" * 64 + ".bin")
        )
        self.assertGreaterEqual(len(str(projected_old_backup)), 260)
        source_hashes = {
            str(path.resolve()): file_sha256(path)
            for path in self.workspace.rglob("*")
            if path.is_file() and not path.is_symlink()
        }

        summary = self.run_apply(record)
        self.assertEqual("apply", summary["mode"])
        self.assertTrue(summary["backups"])
        for backup in summary["backups"]:
            path = record / backup["file"]
            original = Path(backup["original_path"])
            self.assertTrue(path.is_file(), backup["file"])
            self.assertLess(len(str(path)), 260)
            expected_hash = source_hashes[str(original.resolve())]
            self.assertEqual(expected_hash, backup["sha256"])
            self.assertEqual(expected_hash, file_sha256(path))
        recorded = json.loads((record / "context-profile-before.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["backups"], recorded["backups"])
        self.assertTrue((record / "context-profile-applied.json").is_file())

    def test_destination_collision_is_preflighted_before_any_mutation(self) -> None:
        active = self.workspace / ".yonbuddy" / "skills"
        optional = self.workspace / ".yonbuddy" / "optional-skills"
        last_name = PROFILE["optional_skills"][-1]
        collision = optional / last_name
        collision.mkdir(parents=True)
        (collision / "collision-sentinel.txt").write_text("preserve collision\n", encoding="utf-8")
        before = tree_snapshot(self.workspace)
        record = self.root / "should-not-exist"
        with self.assertRaisesRegex(ValueError, "Both active and destination"):
            self.run_apply(record)
        self.assertEqual(before, tree_snapshot(self.workspace))
        self.assertFalse(record.exists())
        self.assertTrue((active / PROFILE["optional_skills"][0] / "SKILL.md").is_file())

    def test_router_path_collision_is_preflighted_before_any_mutation(self) -> None:
        router_dir = self.workspace / ".yonbuddy" / "skills" / "optional-skills"
        router_dir.mkdir(parents=True)
        (router_dir / "SKILL.md").write_text(
            "---\nname: unrelated-router\ndescription: Unrelated.\n---\n", encoding="utf-8"
        )
        before = tree_snapshot(self.workspace)
        record = self.root / "should-not-exist"
        with self.assertRaisesRegex(ValueError, "Unrelated skill occupies the router path"):
            self.run_apply(record)
        self.assertEqual(before, tree_snapshot(self.workspace))
        self.assertFalse(record.exists())

    @unittest.skipUnless(APP_SERVER.is_file() and CODEX_HOME.is_dir(), "YonBuddy app-server unavailable")
    def test_read_only_native_catalog_drops_moved_entries_and_keeps_canonical(self) -> None:
        before = native_skill_list(self.workspace)
        before_count = len(before)
        before_paths = {normalized(entry["path"]): entry.get("name") for entry in before}
        self.assertTrue(before)
        active = self.workspace / ".yonbuddy" / "skills"
        for name in PROFILE["optional_skills"]:
            self.assertIn(normalized(active / name / "SKILL.md"), before_paths, name)
        legacy_path = active / PROFILE["duplicate_entries"][0]["directory"] / "SKILL.md"
        legacy_norm = normalized(legacy_path)
        self.assertIn(legacy_norm, before_paths)

        self.run_apply(self.root / "record-first")
        after = native_skill_list(self.workspace)
        after_paths = {normalized(entry["path"]): entry.get("name") for entry in after}
        self.assertEqual(before_count - 13, len(after))  # 13 moved entries, 1 router added, 1 legacy duplicate archived.
        for name in PROFILE["optional_skills"]:
            self.assertFalse(any(entry.get("name") == name for entry in after), name)
        self.assertNotIn(legacy_norm, after_paths)
        self.assertIn(normalized(active / "advanced-print-template" / "SKILL.md"), after_paths)
        self.assertIn(normalized(active / "optional-skills" / "SKILL.md"), after_paths)
        print(f"fixture skills/list count: {before_count} -> {len(after)}")


if __name__ == "__main__":
    unittest.main()
