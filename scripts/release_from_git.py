#!/usr/bin/env python3
"""Prepare an immutable Toolkit source release without copying a live installation."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile


FORMAT = "yonclaw-git-release.v1"
MANIFEST = "RELEASE-MANIFEST.json"
LOCAL = "RELEASE-LOCAL.json"
EXCLUDED = ("deployments/", ".github/")
REQUIRED = ("dsh/bridge.py", "runtime/app.py", "runtime/workspace_tool.py",
            "runtime/workspace-tool.json")


class ReleaseError(ValueError):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def git(source: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(source), *args], capture_output=True)
    if result.returncode:
        raise ReleaseError("Git command failed: " + result.stderr.decode("utf-8", "replace").strip())
    return result.stdout


def exact_commit(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", value):
        raise ReleaseError("Supply the full 40-character Git commit SHA, not a branch or tag.")
    return value.lower()


def relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or ".." in path.parts
            or "\\" in value or ":" in value or any(ord(c) < 32 for c in value)
            or str(path) != value or path.parts[0] == ".git"):
        raise ReleaseError("Unsafe source path: " + repr(value))
    return path


def binding_paths(binding: Path, db: Path) -> dict:
    if not binding.is_absolute() or not db.is_absolute():
        raise ReleaseError("--binding and --db must be explicit absolute paths.")
    binding, db = binding.resolve(strict=True), db.resolve(strict=True)
    if not binding.is_file() or not db.is_file():
        raise ReleaseError("The existing binding and ledger must both be files.")
    raw = binding.read_bytes()
    config = json.loads(raw.decode("utf-8-sig"))
    value = config.get("db") if isinstance(config, dict) else None
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ReleaseError("The existing binding must name an absolute db path.")
    if Path(value).resolve(strict=True) != db:
        raise ReleaseError("--db does not match the existing binding; no files were changed.")
    return {"binding": str(binding), "db": str(db), "binding_sha256_at_prepare": sha256(raw)}


def source_inventory(source: Path, commit: str) -> dict:
    root = Path(git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    if root != source:
        raise ReleaseError("--source must be the repository root.")
    if git(source, "rev-parse", "HEAD").decode().strip() != commit:
        raise ReleaseError("Source HEAD is not the requested exact commit.")
    if git(source, "status", "--porcelain=v1", "--untracked-files=all"):
        raise ReleaseError("Source checkout has staged, modified, or untracked files; use a clean checkout.")
    files = {}
    for row in git(source, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not row:
            continue
        header, raw_path = row.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split(" ")
        name = raw_path.decode("utf-8")
        relative_path(name)
        if name.startswith(EXCLUDED):
            continue
        if name in (MANIFEST, LOCAL):
            raise ReleaseError("Reserved generated release filename is tracked: " + name)
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ReleaseError("Release source cannot contain symlinks or submodules: " + name)
        files[name] = {"git_blob": oid, "mode": mode}
    missing = sorted(set(REQUIRED) - files.keys())
    if missing:
        raise ReleaseError("Missing Toolkit entry points in commit: " + ", ".join(missing))
    return files


def prepare(source: Path, commit: str, destination: Path, binding: Path, db: Path) -> dict:
    commit = exact_commit(commit)
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise ReleaseError("Destination already exists; use a new release directory.")
    destination = destination.resolve()
    if source == destination or source in destination.parents:
        raise ReleaseError("The release destination must be outside the source checkout.")
    local = binding_paths(binding, db)
    files = source_inventory(source, commit)
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="." + destination.name + ".", suffix=".tmp", dir=destination.parent))
    try:
        for name, details in files.items():
            payload = git(source, "cat-file", "blob", details["git_blob"])
            target = stage.joinpath(*relative_path(name).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
            target.chmod(0o755 if details["mode"] == "100755" else 0o644)
            details.update(sha256=sha256(payload), bytes=len(payload))
        manifest = {"format": FORMAT, "commit": commit,
                    "excluded_prefixes": list(EXCLUDED), "files": files}
        (stage / MANIFEST).write_bytes(encode(manifest))
        (stage / LOCAL).write_bytes(encode(local))
        if sha256(Path(local["binding"]).read_bytes()) != local["binding_sha256_at_prepare"]:
            raise ReleaseError("Binding changed during preparation; repeat with its current values.")
        verify(stage, commit)
        if destination.exists() or destination.is_symlink():
            raise ReleaseError("Destination appeared during preparation; it was left untouched.")
        stage.rename(destination)
        return {"release": str(destination), "commit": commit, "files": len(files),
                "manifest_sha256": sha256((destination / MANIFEST).read_bytes()),
                "binding": local["binding"], "db": local["db"], "activated": False}
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def verify(release: Path, commit: str, manifest_sha256: str | None = None) -> dict:
    commit = exact_commit(commit)
    release = release.resolve(strict=True)
    manifest_file = release / MANIFEST
    if manifest_file.is_symlink() or (release / LOCAL).is_symlink():
        raise ReleaseError("Release metadata must be ordinary files.")
    raw = manifest_file.read_bytes()
    if manifest_sha256 is not None and sha256(raw) != manifest_sha256.lower():
        raise ReleaseError("Release manifest does not match the expected SHA256.")
    manifest = json.loads(raw)
    if manifest.get("format") != FORMAT or manifest.get("commit") != commit:
        raise ReleaseError("Release manifest format or commit does not match.")
    files = manifest.get("files")
    if not isinstance(files, dict) or not set(REQUIRED).issubset(files):
        raise ReleaseError("Release manifest has no complete Toolkit source inventory.")
    actual = set()
    for entry in release.rglob("*"):
        name = entry.relative_to(release).as_posix()
        if entry.is_symlink():
            raise ReleaseError("Unexpected symlink in release: " + name)
        if entry.is_file():
            if entry.parent.name == "__pycache__" and entry.suffix == ".pyc":
                try:
                    source = Path(importlib.util.source_from_cache(str(entry)))
                    source_name = source.relative_to(release).as_posix()
                except ValueError:
                    source_name = None
                # Only interpreter caches for already inventoried Python source
                # are runtime artifacts. Extra .py, .json and orphan .pyc files
                # remain unexpected additions to the release.
                if source_name in files and source_name.endswith(".py"):
                    continue
            actual.add(name)
    expected = set(files) | {MANIFEST, LOCAL}
    if actual != expected:
        raise ReleaseError("Release file inventory differs: missing=" + repr(sorted(expected - actual))
                           + "; extra=" + repr(sorted(actual - expected)))
    for name, details in files.items():
        path = release.joinpath(*relative_path(name).parts)
        data = path.read_bytes()
        if sha256(data) != details["sha256"] or len(data) != details["bytes"]:
            raise ReleaseError("Release source changed: " + name)
        blob = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()
        if blob != details["git_blob"]:
            raise ReleaseError("Release Git blob identity differs: " + name)
        if details.get("mode") not in ("100644", "100755"):
            raise ReleaseError("Unsupported source mode: " + name)
        if os.name != "nt" and bool(path.stat().st_mode & 0o111) != (details["mode"] == "100755"):
            raise ReleaseError("Release executable mode changed: " + name)
    local = json.loads((release / LOCAL).read_bytes())
    binding_paths(Path(local["binding"]), Path(local["db"]))
    return {"release": str(release), "commit": commit, "files": len(files),
            "manifest_sha256": sha256(raw), "verified": True}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_cmd = commands.add_parser("prepare", help="Build from committed Git blobs; never activate it.")
    prepare_cmd.add_argument("--source", required=True, type=Path)
    prepare_cmd.add_argument("--commit", required=True)
    prepare_cmd.add_argument("--destination", required=True, type=Path)
    prepare_cmd.add_argument("--binding", required=True, type=Path)
    prepare_cmd.add_argument("--db", required=True, type=Path)
    verify_cmd = commands.add_parser("verify", help="Check every release file and the existing ledger binding.")
    verify_cmd.add_argument("--release", required=True, type=Path)
    verify_cmd.add_argument("--commit", required=True)
    verify_cmd.add_argument("--manifest-sha256")
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare(args.source, args.commit, args.destination, args.binding, args.db)
        else:
            result = verify(args.release, args.commit, args.manifest_sha256)
    except (ReleaseError, OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
