"""Apply the local YonBuddy optional-skill profile without editing generated client config."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
SCOPE_START = "<!-- yonbuddy-log-diagnostic-scope -->"
SCOPE_END = "<!-- /yonbuddy-log-diagnostic-scope -->"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def child(root, *parts):
    path = root.joinpath(*parts)
    path.resolve().relative_to(root.resolve())
    return path


def skill_name(path):
    text = path.read_text(encoding="utf-8-sig")
    match = re.search(r"^name:\s*([^\r\n]+)", text, re.M)
    if not match:
        raise ValueError(f"No skill name: {path}")
    return match.group(1).strip().strip("\"'")


def narrow_diagnostic(data, profile):
    text = data.decode("utf-8-sig").replace("\r\n", "\n")
    match = re.match(r"\A---\n(.*?)\n---\n?", text, re.S)
    if not match:
        raise ValueError("Diagnostic skill has no YAML frontmatter")
    front = match.group(1)
    description = "description: " + json.dumps(profile["diagnostic_description"], ensure_ascii=False)
    front, count = re.subn(r"^description:[^\n]*(?:\n[ \t]+[^\n]*)*", lambda _: description, front, count=1, flags=re.M)
    if count != 1:
        raise ValueError("Diagnostic skill must have one description")
    body = text[match.end():].lstrip("\n")
    scope = f"{SCOPE_START}\n{profile['diagnostic_scope']}\n{SCOPE_END}"
    if SCOPE_START in body:
        body, count = re.subn(re.escape(SCOPE_START) + r".*?" + re.escape(SCOPE_END), lambda _: scope, body, count=1, flags=re.S)
        if count != 1:
            raise ValueError("Diagnostic scope marker is incomplete")
    else:
        heading = re.match(r"#[^\n]*\n", body)
        offset = heading.end() if heading else 0
        body = body[:offset].rstrip("\n") + "\n\n" + scope + "\n\n" + body[offset:].lstrip("\n")
    return ("---\n" + front + "\n---\n\n" + body.rstrip() + "\n").encode("utf-8")


def make_plan(workspace, profile):
    workspace = workspace.resolve()
    root = child(workspace, ".yonbuddy")
    active = child(root, "skills")
    optional = child(root, "optional-skills")
    archive = child(root, "skill-archive")
    names = profile["optional_skills"]
    if len(names) != len(set(names)):
        raise ValueError("Duplicate optional skill names in profile")
    moves = []
    for name in names:
        if Path(name).name != name or name in (".", ".."):
            raise ValueError(f"Invalid skill directory: {name}")
        source, target = child(active, name), child(optional, name)
        moves.append(plan_move(source, target, name))
    for entry in profile["duplicate_entries"]:
        name = entry["directory"]
        source, target = child(active, name), child(archive, name)
        original = source if source.exists() else target
        canonical = active / entry["canonical"] / "SKILL.md"
        if skill_name(canonical) != skill_name(original / "SKILL.md"):
            raise ValueError(f"Duplicate and canonical skill names differ: {name}")
        canonical_text = canonical.read_text(encoding="utf-8-sig").replace("\r\n", "\n").strip()
        legacy_text = (original / "SKILL.md").read_text(encoding="utf-8-sig").replace("\r\n", "\n").strip()
        if canonical_text != legacy_text:
            raise ValueError(f"Duplicate entry needs content reconciliation: {source}")
        moves.append(plan_move(source, target, name))
    installed_diagnostic = child(optional, "session-log-recovery", "SKILL.md")
    original_diagnostic = child(active, "session-log-recovery", "SKILL.md")
    diagnostic_input = original_diagnostic if original_diagnostic.exists() else installed_diagnostic
    writes = [(installed_diagnostic, narrow_diagnostic(diagnostic_input.read_bytes(), profile), diagnostic_input)]
    source_diagnostic = child(workspace, ".skill-sources", "session-log-recovery", "SKILL.md")
    if source_diagnostic.exists():
        writes.append((source_diagnostic, narrow_diagnostic(source_diagnostic.read_bytes(), profile), source_diagnostic))
    router = child(active, "optional-skills", "SKILL.md")
    router_data = (BASE / "optional-skills" / "SKILL.md").read_bytes()
    if router.exists() and skill_name(router) != "optional-skills":
        raise ValueError(f"Unrelated skill occupies the router path: {router}")
    writes.append((router, router_data, router))
    return moves, writes


def plan_move(source, target, name):
    if source.exists() and target.exists():
        raise ValueError(f"Both active and destination directories exist: {name}")
    existing = source if source.exists() else target
    if not (existing / "SKILL.md").is_file():
        raise ValueError(f"Missing skill entry: {existing}")
    return {"name": name, "source": str(source), "target": str(target),
            "status": "move" if source.exists() else "already_moved"}


def apply(workspace, profile, record, mutate=False):
    moves, writes = make_plan(workspace, profile)
    changes = []
    for target, data, original in writes:
        before = original.read_bytes() if original.exists() else None
        if before != data:
            changes.append({"path": str(target), "original_path": str(original),
                            "before_sha256": digest(before) if before is not None else None,
                            "after_sha256": digest(data)})
    summary = {"workspace": str(workspace.resolve()), "moves": moves, "file_changes": changes,
               "mode": "apply" if mutate else "preview"}
    if not mutate:
        return summary
    if record is None:
        raise ValueError("--record-dir is required with --apply")
    record = record.resolve()
    record.mkdir(parents=True, exist_ok=True)
    before_record = record / "context-profile-before.json"
    if before_record.exists():
        raise ValueError(f"Preserve the existing record; use a new --record-dir: {record}")
    backups = []
    for index, (target, data, original) in enumerate(writes):
        if original.exists():
            backups.append({"original_path": str(original), "file": f"bak/{index:02d}.bin",
                            "sha256": digest(original.read_bytes())})
    summary["backups"] = backups
    before_record.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    backup = record / "bak"
    backup.mkdir()
    for entry in backups:
        (record / entry["file"]).write_bytes(Path(entry["original_path"]).read_bytes())
    for move in moves:
        if move["status"] == "move":
            source, target = Path(move["source"]), Path(move["target"])
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
    for target, data, original in writes:
        if not target.exists() or target.read_bytes() != data:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    summary["applied_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    (record / "context-profile-applied.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--profile", type=Path, default=BASE / "context_profile.json")
    parser.add_argument("--record-dir", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        profile = json.loads(args.profile.read_text(encoding="utf-8-sig"))
        print(json.dumps(apply(args.workspace, profile, args.record_dir, args.apply), ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
