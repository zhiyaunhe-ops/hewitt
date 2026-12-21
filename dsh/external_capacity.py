"""Read-only, workspace-scoped observation from the supported launcher.

This is not an admission lock. Externally launched turns do not acquire the
managed SQLite claim transaction; retain the configured external headroom.
A desktop/ACP process without a supported binding is outside this inventory.
"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from uuid import UUID


def observe(db, workspace, archive_root, launcher_state):
    uri = Path(db).resolve().as_uri() + "?mode=ro"
    workspace = Path(workspace).resolve()
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as con:
        managed = {r[0] for r in con.execute("""SELECT a.provider_session_id
            FROM provider_slots s JOIN attempts a ON a.id=s.request_id
            WHERE s.provider='yoncode' AND s.state<>'released'
              AND a.provider_session_id IS NOT NULL""")}
    seen = {}
    uncertain = 0
    try:
        archive_root = Path(archive_root).resolve(strict=True)
        dirs = list(archive_root.iterdir())
    except OSError:
        return {"available": False, "reason": "launcher_archive_unavailable"}
    for archive in dirs:
        try:
            if not archive.is_dir() or archive.is_symlink() or archive.resolve().parent != archive_root:
                continue
            ids = set()
            for name in ("session.json", "live-session.json"):
                try:
                    binding = archive / name
                    if binding.is_symlink():
                        raise ValueError("unexpected symbolic binding")
                    with binding.open(encoding="utf-8") as source:
                        row = json.loads(source.read(8193))
                except FileNotFoundError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("workspace"), str):
                    raise ValueError("malformed binding")
                if Path(row["workspace"]).resolve() == workspace:
                    ids.add(str(UUID(row["yoncode_session"])))
            if not ids:
                continue
            if len(ids) != 1:
                uncertain += 1
                continue
            state, _ = launcher_state(archive)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            uncertain += 1
            continue
        if state not in ("free", "idle", "running", "approval", "occupied"):
            uncertain += 1
            continue
        sid, = ids
        seen.setdefault(sid, []).append(state)
    # An idle/free historical copy never cancels a positive TURN or APPROVAL
    # witness for the same SID. No process-name or mtime heuristics are used.
    active, idle, unresolved, matched = [], [], [], []
    for sid, states in sorted(seen.items()):
        if "running" in states or "approval" in states:
            (matched if sid in managed else active).append(sid)
        elif "occupied" in states:
            unresolved.append(sid)
        elif "idle" in states:
            idle.append(sid)
    return {"available": True, "scope": "supported_launcher_this_workspace",
            "not_admission_authority": True, "active_external_sids": active,
            "matched_managed_sids": matched, "idle_sids": idle,
            "unresolved_sids": unresolved, "unreadable_or_ambiguous_archives": uncertain}


def observe_configured(db, workspace, launcher):
    if not launcher or not (Path(launcher) / "yoncode.py").is_file():
        return {"available": False, "reason": "configured_launcher_unavailable"}
    launcher = Path(launcher).resolve()
    sys.path.insert(0, str(launcher))
    try:
        import yoncode
        if Path(yoncode.__file__).resolve().parent != launcher:
            return {"available": False, "reason": "configured_launcher_identity_mismatch"}
        return observe(db, workspace, yoncode.archive_home(), yoncode.launcher_state)
    except (AttributeError, ImportError, OSError, sqlite3.Error, RuntimeError):
        return {"available": False, "reason": "configured_launcher_observation_unavailable"}
    finally:
        sys.path.remove(str(launcher))
