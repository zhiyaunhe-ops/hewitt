#!/usr/bin/env python3
"""Daily skill evidence evaluation. Python standard library; source logs are read-only."""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import math
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from evaluation_config import load_config, output_dir, path_value
from operational import (build_operational, command_output, coordination_evidence, interaction_event,
                         receipt_output, runtime_workbook_checks)
import strategy
from usage import UsageLedger, build_token_usage, markdown_usage

HKT = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(temp, path)


def git_value(root, *args):
    try:
        p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.stdout.decode("utf-8", "replace").strip() if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def skill_name(root):
    p = root / "SKILL.md"
    if not p.exists():
        return None
    text = p.read_text(encoding="utf-8-sig")
    m = re.search(r"^name:\s*([^\r\n]+)", text, re.M)
    return m.group(1).strip().strip("\"'") if m else root.name


def discover(config):
    """Registry provenance identifies upstream repositories, not backup folder ancestry."""
    base = Path(config.get("_base", BASE))
    profiles = read_json(path_value(config.get("profiles", "profiles.json"), base))
    skills = {}
    excluded = []
    owners = config.get("owners", [])

    def owned(remote):
        return any(re.search(r"[/:]" + re.escape(owner) + r"/", remote, re.I) for owner in owners)

    def add(root, remote, reason):
        root = path_value(root, base)
        name = skill_name(root)
        if not name:
            excluded.append({"path": str(root), "reason": "SKILL.md missing"})
            return
        s = skills.setdefault(name, {"name": name, "repository": remote, "scope": reason,
                                     "paths": [], "profile": profiles.get(name, {})})
        if str(root) not in s["paths"]:
            s["paths"].append(str(root))

    registry = path_value(config.get("registry", "missing"), base)
    install = path_value(config.get("install_root", "missing"), base)
    for p in sorted(registry.glob("*.json")):
        try:
            entry = read_json(p)
            source = entry.get("source") or {}
            remote = source.get("ref") or ""
            if source.get("type") == "git" and owned(remote):
                add(install / entry["path"], remote, "owned-upstream-repository")
            else:
                excluded.append({"path": entry.get("path"), "reason": "no owned upstream repository in registry"})
        except (OSError, ValueError, KeyError) as exc:
            excluded.append({"path": str(p), "reason": str(exc)})
    for value in config.get("repositories", []):
        root = path_value(value, base)
        remote = git_value(root, "remote", "get-url", "origin")
        if not owned(remote):
            excluded.append({"path": str(root), "reason": "repository unavailable or ownership not matched"})
            continue
        candidates = [root]
        candidates += list((root / "skills").glob("*"))
        candidates += [p.parent for p in root.glob("*/SKILL.md")]
        for candidate in candidates:
            if candidate.is_dir() and (candidate / "SKILL.md").is_file():
                add(candidate, remote, "owned-upstream-repository")
    for value in config.get("priority_skills", []):
        add(value, git_value(path_value(value, base), "remote", "get-url", "origin"), "explicit-priority-local-skill")
    for value in config.get("skill_roots", []):
        root = path_value(value, base)
        for child in root.glob("*"):
            if child.is_dir():
                name = skill_name(child)
                if name in skills:
                    p = str(child.absolute())
                    if p not in skills[name]["paths"]:
                        skills[name]["paths"].append(p)
    for s in skills.values():
        p = Path(s["paths"][0]) / "SKILL.md"
        s["skill_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
        s["reference_gaps"] = reference_gaps(p)
        # A renamed skill keeps receiving evidence from its previous install paths.
        for legacy in s.get("profile", {}).get("legacy_paths", []):
            legacy_path = str(path_value(legacy, base))
            if legacy_path not in s["paths"]:
                s["paths"].append(legacy_path)
    excluded = [x for x in excluded if Path(x["path"] or "").name not in skills]
    return sorted(skills.values(), key=lambda s: s["name"]), excluded


def reference_gaps(skill):
    gaps = []
    for target in re.findall(r"\]\(([^)]+)\)", skill.read_text(encoding="utf-8-sig")):
        target = target.strip("<>").split("#")[0]
        if not target or re.match(r"[a-z]+://", target, re.I) or target.startswith("/"):
            continue
        if not (skill.parent / target).exists():
            gaps.append(target)
    return sorted(set(gaps))


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text"))
    return json.dumps(content, ensure_ascii=False) if content is not None else ""


def normalize(row):
    """Normalize Codex/YonBuddy and Claude records without reading injected catalogs."""
    timestamp = row.get("timestamp", "")
    kind = row.get("type")
    common = {"time": timestamp}
    if kind == "session_meta":
        p = row.get("payload") or {}
        return [{**common, "kind": "meta", "session_id": p.get("id"), "cwd": p.get("cwd", "")}]
    if kind == "response_item":
        p = row.get("payload") or {}
        t = p.get("type")
        if t in ("function_call", "custom_tool_call"):
            return [{**common, "kind": "call", "id": p.get("call_id", p.get("id", "")), "name": p.get("name", ""),
                     "namespace": p.get("namespace", ""), "text": p.get("arguments", p.get("input", ""))}]
        if t in ("function_call_output", "custom_tool_call_output"):
            return [{**common, "kind": "output", "id": p.get("call_id", ""), "text": p.get("output", ""),
                     "output_present": "output" in p, "is_error": p.get("is_error")}]
        if t == "message" and p.get("role") in ("user", "assistant"):
            return [{**common, "kind": p["role"], "text": text_content(p.get("content"))}]
    if kind in ("user", "assistant"):
        msg = row.get("message") or {}
        events = []
        content = msg.get("content", [])
        if text_content(content):
            events.append({**common, "kind": kind, "text": text_content(content)})
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                events.append({**common, "kind": "call", "id": b.get("id", ""), "name": b.get("name", ""), "text": json.dumps(b.get("input", {}), ensure_ascii=False)})
            elif b.get("type") == "tool_result":
                events.append({**common, "kind": "output", "id": b.get("tool_use_id", ""), "text": b.get("content", ""), "is_error": b.get("is_error")})
        return events
    return []


def parse_time(value):
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d if d.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def canon(value):
    # Shell arguments often contain JSON-escaped Windows paths.
    value = str(value).replace("\\\\", "/").replace("\\", "/").lower()
    return value.replace("//?/", "")


def direct_evidence(event, skill, cwd):
    """Only command arguments/path-based reads or execution count as invocation evidence."""
    if not re.search(r"exec|command|shell|read|file|bash|powershell|python|node|run", event.get("name", ""), re.I):
        return None
    raw = event.get("text", "")
    raw = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    text = canon(raw)
    paths = [canon(p).rstrip("/") for p in skill["paths"]]
    # File content echoed in a script/string is not a read. Require an operation.
    reader = re.search(r"get-content|read_text|readfile|read_file|\bcat\b|\btype\b|\bread\b|\bopen\(", text) or re.search(r"read|file", event.get("name", ""), re.I)
    for path in paths:
        if path + "/skill.md" in text and reader:
            return "load"
        if path + "/scripts/" in text and re.search(r"\bpython\b|\bnode\b|\bpwsh\b|\bbash\b|\bsh\b", text):
            return "script"
    # Relative scripts are attributable only with a matching observed cwd/workdir.
    workdirs = [canon(cwd)]
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            workdirs += [canon(obj.get(k, "")) for k in ("cwd", "workdir")]
    except ValueError:
        pass
    if any(w.rstrip("/") in paths for w in workdirs if w) and re.search(r"\b(python|node|pwsh|bash)\b[^\n]*\bscripts/", text):
        return "script"
    return None


def error_signal(text):
    """Read error channels line by line: printed documentation is not a runtime error."""
    for line in str(text).splitlines():
        s = line.strip()
        if not s or re.match(r"^\d+:", s):
            continue
        if re.match(r"^Traceback \(most recent call last\)", s):
            return True
        if re.match(r"^(?:ERROR|Error):\s", s):
            return True
        if re.match(r"^(?:python|node|npm|git|rg|Select-String|pwsh):", s):
            return True
        if s.startswith("{") and re.search(r'"(?:isError|is_error)"\s*:\s*true|"ok"\s*:\s*false|"status"\s*:\s*"(?:failed|error)"', s):
            return True
        if re.search(r"\b(?:ENOENT|EACCES|MODULE_NOT_FOUND)\b", s) and re.search(
                r"(?:Error|error|错误|can't|cannot|No such|not found|失败)", s):
            return True
    return False


def output_status(event):
    command = command_output(event)
    return command["outer_status"] if command else envelope_status(event)


def envelope_status(event):
    raw = event.get("text", "")
    if event.get("is_error") is True:
        return "failures"
    if isinstance(raw, list):
        text = text_content(raw)
    elif isinstance(raw, dict):
        text = json.dumps(raw, ensure_ascii=False)
    else:
        text = str(raw)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        if isinstance(data.get("error"), dict) and "code" in data["error"]:
            return "failures"
        if isinstance(data.get("result"), dict) and data["result"].get("isError") is True:
            return "failures"
        if data.get("isError") is True or data.get("ok") is False or data.get("status") in ("failed", "error", "outcomeUnknown"):
            return "unknown" if data.get("status") == "outcomeUnknown" else "failures"
        if isinstance(data.get("exit_code"), int):
            return "succeeded" if data["exit_code"] == 0 else "failures"
        mcp_result = data.get("result", data)
        if isinstance(mcp_result, dict) and isinstance(mcp_result.get("content"), list):
            return "failures" if mcp_result.get("isError") is True else "succeeded"
    code_pattern = r"(?m)^[ \t]*(?:Process exited with code|exit[_ ]code|exited with code)[\":'= \t]+(-?\d+)\b"
    header = re.split(r"(?:^|\n)(?:Output|Final output):\s*\n", text, maxsplit=1)[0]
    codes = re.findall(code_pattern, header, re.I)
    if any(int(c) != 0 for c in codes):
        return "failures"
    if codes:
        return "succeeded"
    if error_signal(header):
        return "failures"
    if event.get("is_error") is False or (isinstance(data, dict) and data.get("ok") is True):
        return "succeeded"
    return "unknown"


def failure_type(event):
    value = event.get("text", "")
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    for category, pattern in [
        ("filesystem.missing", r"ENOENT|FileNotFoundError|Cannot find path|MODULE_NOT_FOUND"),
        ("filesystem.access", r"EACCES|PermissionError|Access is denied"),
        ("transport.connection", r"ECONNREFUSED|ECONNRESET|ConnectionError"),
        ("timeout", r"ETIMEDOUT|TimeoutError|timed out|deadline exceeded"),
        ("protocol.error", r'"error"\s*:\s*\{\s*"code"\s*:\s*-\d+'),
        ("runtime.exception", r"Traceback \(most recent call last\)"),
        ("tool.is_error", r'"(?:isError|is_error)"\s*:\s*true|"ok"\s*:\s*false'),
    ]:
        if re.search(pattern, text, re.I):
            return category
    return "tool.is_error" if event.get("is_error") else "process.nonzero_or_error"


def percentile(values, q):
    values = sorted(values)
    return values[max(0, math.ceil(q * len(values)) - 1)] if values else None


def call_metrics(calls):
    """All rates keep unknown outcomes in the denominator; repeats are not proven retries."""
    statuses = Counter(c["status"] for c in calls)
    errors = Counter(c["error_type"] for c in calls if c["status"] == "failures")
    elapsed = [c["duration_ms"] for c in calls if c["duration_ms"] is not None]
    groups = {}
    for call in calls:
        groups.setdefault((call["name"], call["args_hash"]), []).append(call)
    repeats = sum(max(0, len(v) - 1) for v in groups.values())
    # Observe only exact argument repeats with a prior failure, not arbitrary later successes.
    failed_groups = [v for v in groups.values() if any(c["status"] == "failures" for c in v)]
    recovered = sum(any(v[i]["status"] == "succeeded" for i in range(next(j for j,c in enumerate(v) if c["status"] == "failures") + 1, len(v))) for v in failed_groups)
    return {"calls": len(calls), "succeeded": statuses["succeeded"], "failures": statuses["failures"],
            "unknown": statuses["unknown"], "tool_failure_rate": statuses["failures"] / len(calls) if calls else None,
            "unknown_rate": statuses["unknown"] / len(calls) if calls else None,
            "confirmed_outcome_failure_rate": statuses["failures"] / (statuses["succeeded"] + statuses["failures"]) if statuses["succeeded"] + statuses["failures"] else None,
            "output_return_rate": sum(c["has_output"] for c in calls) / len(calls) if calls else None,
            "error_types": dict(errors), "duration_samples": len(elapsed), "p50_call_to_output_ms": percentile(elapsed, .5),
            "p95_call_to_output_ms": percentile(elapsed, .95), "exact_repeat_calls": repeats,
            "failed_exact_call_groups": len(failed_groups), "recovered_exact_call_groups": recovered,
            "exact_call_recovery_rate": recovered / len(failed_groups) if failed_groups else None}


def empty_metric():
    return {"loads": 0, "calls": 0, "failures": 0, "succeeded": 0, "unknown": 0,
            "evidence": [], "functions": {}}


def analyze_file(path, skills, start, end):
    result = {"session_id": str(path), "active": False, "skills": {}, "parse_errors": 0,
              "unparsed_rows": 0, "ignored_rows": 0, "timestamp_gaps": 0, "total_calls": 0, "tool_calls": []}
    loaded = set()
    calls = {}
    cwd = ""
    seen = set()
    source = str(path)
    usage_ledger = UsageLedger(source, start, end)
    with Path(path).open(encoding="utf-8-sig", errors="replace") as stream:
        for lineno, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("not an object")
            except ValueError:
                result["parse_errors"] += 1
                continue
            if usage_ledger.observe(row, lineno) is False:
                result["ignored_rows"] += 1
                continue
            cwd = row.get("cwd", cwd)
            events = normalize(row)
            if not events:
                known = row.get("type") in {
                    "event_msg", "token_usage_record", "turn_context", "world_state", "compacted",
                    "mode", "permission-mode", "atis-latch", "file-history-snapshot", "cost-state",
                    "ai-title", "last-prompt", "attachment", "progress", "queue-operation", "system",
                    "inter_agent_communication_metadata",
                } or (row.get("type") == "response_item" and (row.get("payload") or {}).get("type") in {"reasoning", "message"})
                result["ignored_rows" if known else "unparsed_rows"] += 1
                target = interaction_event(row)
                if target in calls and 'receipt_outputs' in calls[target]:
                    when = parse_time(row.get('timestamp'))
                    if when is not None and calls[target]['start'] <= when < end:
                        calls[target]['interaction_line'] = lineno
            for event in events:
                kind = event["kind"]
                if kind == "meta":
                    cwd = event.get("cwd") or cwd
                    continue
                when = parse_time(event.get("time"))
                if when is None:
                    result["timestamp_gaps"] += 1
                    continue
                if when >= end:
                    continue
                in_window = when >= start
                if kind in ("user", "assistant", "call") and in_window:
                    result["active"] = True
                if kind == "call":
                    call_id = event.get("id") or f"line-{lineno}"
                    if call_id in seen:
                        continue
                    seen.add(call_id)
                    if in_window:
                        result["total_calls"] += 1
                    targets = []
                    namespace = str(event.get("namespace", ""))
                    identity = f"{namespace}::{event.get('name', '')}" if namespace else str(event.get("name", ""))
                    raw = identity + " " + str(event.get("text", ""))
                    for skill in skills:
                        name = skill["name"]
                        profile = skill.get("profile", {})
                        direct = direct_evidence(event, skill, cwd)
                        functions = [f["id"] for f in profile.get("functions", []) if re.search(f["pattern"], raw, re.I)]
                        # MCP tools carry no file path; the declared tool identity is the invocation evidence.
                        tool_functions = [f["id"] for f in profile.get("functions", []) if profile.get("mcp") and re.search(f["pattern"], identity, re.I)]
                        if direct:
                            loaded.add(name)
                        if not in_window or not (direct or (name in loaded and functions) or tool_functions):
                            continue
                        metric = result["skills"].setdefault(name, empty_metric())
                        metric["calls"] += 1
                        if direct == "load":
                            metric["loads"] += 1
                        for f in set(functions) | set(tool_functions):
                            metric["functions"][f] = metric["functions"].get(f, 0) + 1
                        if len(metric["evidence"]) < 12:
                            metric["evidence"].append({"file": source, "line": lineno, "call_id": call_id,
                                                       "tool": event.get("name"), "tool_identity": identity,
                                                       "basis": direct or ("mcp-tool" if tool_functions else "loaded-skill-function")})
                        targets.append(name)
                    if in_window:
                        argument = event.get("text", "")
                        try:
                            argument = json.loads(argument) if isinstance(argument, str) else argument
                        except ValueError:
                            pass
                        args_hash = hashlib.sha256(json.dumps(argument, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                        calls[call_id] = {"targets": targets, "statuses": [], "line": lineno,
                                          "start": when, "end": None, "name": event.get("name", ""),
                                          "namespace": namespace,
                                          "args_hash": args_hash, "error_type": None}
                        if namespace == "collaboration":
                            calls[call_id]["receipt_outputs"] = []
                elif kind == "output" and event.get("id") in calls:
                    call = calls[event["id"]]
                    command = command_output(event)
                    status = command["outer_status"] if command else envelope_status(event)
                    workbook_checks = runtime_workbook_checks(call, event)
                    if workbook_checks:
                        command = {"outer_status": status, "processes": [], "artifact_checks": workbook_checks}
                    if command:
                        call.setdefault("command_results", []).append({"line": lineno, **command})
                    call["statuses"].append(status)
                    call["end"] = when
                    if 'receipt_outputs' in call and call['start'] <= when:
                        call['receipt_outputs'].append((receipt_output(call['name'], event), lineno))
                    if status == "failures":
                        call["error_type"] = failure_type(event)
    for call_id, call in calls.items():
        statuses = call["statuses"]
        status = "failures" if "failures" in statuses else "succeeded" if "succeeded" in statuses else "unknown"
        result["tool_calls"].append({"file": source, "line": call["line"], "call_id": call_id,
                                    "name": call["name"], "namespace": call.get("namespace", ""),
                                    "args_hash": call["args_hash"],
                                    "start": call["start"].isoformat(), "end": call["end"].isoformat() if call["end"] else None,
                                    "status": status, "error_type": call["error_type"], "has_output": bool(statuses),
                                    "duration_ms": max(0, (call["end"] - call["start"]).total_seconds()*1000) if call["end"] else None,
                                    "skills": call["targets"], **coordination_evidence(call),
                                    **({"command_results": call["command_results"]} if "command_results" in call else {})})
        for name in call["targets"]:
            result["skills"][name][status] += 1
            if status == "failures":
                result["skills"][name]["evidence"].append({"file": source, "line": call["line"], "call_id": call_id, "status": "failure", "error_type": call["error_type"]})
    result['token_usage'] = usage_ledger.finish()
    result['session_id'] = result['token_usage']['session_id']
    return result


IGNORE_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", "temp"}
LOG_DIR_HINTS = re.compile(r"^(sessions|archived_sessions|projects|conversations|threads|logs)$", re.I)


def count_jsonl(root):
    """Directory walk that counts *.jsonl and remembers the newest file."""
    total, latest, newest = 0, 0.0, None
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in IGNORE_DIRS]
        for name in filenames:
            if name.endswith(".jsonl"):
                total += 1
                try:
                    stamp = os.path.getmtime(os.path.join(dirpath, name))
                    if stamp > latest:
                        latest, newest = stamp, os.path.join(dirpath, name)
                except OSError:
                    pass
    return total, latest, newest


def sample_kind(path):
    """First record's type on one file, so a candidate can be judged as session log or not."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as stream:
            first = stream.readline()
    except OSError:
        return "unreadable"
    try:
        row = json.loads(first)
    except ValueError:
        return "non-json"
    return row.get("type") if isinstance(row, dict) else "not-object"


def iso_time(stamp):
    return datetime.fromtimestamp(stamp, HKT).isoformat(timespec="seconds") if stamp else None


def normalize_path(value):
    """Cheap absolute normalization: os.walk already yields absolute paths, and
    Path.resolve() on Windows costs a filesystem round trip per directory."""
    return os.path.normcase(os.path.abspath(str(value)))


def find_unregistered_roots(config, known):
    """Walk the search roots for log-shaped directories the config does not list yet."""
    base = Path(config.get("_base", BASE))
    discovered = []
    for value in config.get("log_search_paths", []):
        search = path_value(value, base)
        if not search.is_dir():
            continue
        for dirpath, dirnames, _ in os.walk(search):
            dirnames[:] = [d for d in dirnames if d.lower() not in IGNORE_DIRS]
            current = normalize_path(dirpath)
            if current in known:
                dirnames[:] = []
                continue
            if not LOG_DIR_HINTS.match(os.path.basename(dirpath)):
                continue
            files, latest, newest = count_jsonl(dirpath)
            if not files:
                continue
            known.add(current)
            discovered.append({"path": os.path.abspath(dirpath), "available_files": files,
                               "latest_write": iso_time(latest), "sample_type": sample_kind(newest),
                               "search_root": str(search)})
    return discovered


def probe_log_roots(config):
    """Resolve configured roots on disk and surface unregistered log directories.

    The harness owns where it writes; this only reports what exists now, so a moved
    or added log directory shows up as a candidate instead of a silent zero.
    """
    base = Path(config.get("_base", BASE))
    known, registered = set(), []
    for spec in config.get("log_roots", []):
        root = path_value(spec["path"], base)
        known.add(normalize_path(root))
        files, latest, newest = count_jsonl(root) if root.is_dir() else (0, 0.0, None)
        registered.append({"id": spec["id"], "label": spec.get("label", spec["id"]), "path": str(root),
                           "role": spec.get("role", "secondary"), "exists": root.is_dir(),
                           "available_files": files, "latest_write": iso_time(latest),
                           "sample_type": sample_kind(newest)})
    discovered = find_unregistered_roots(config, known)
    return {"primary": config.get("primary_log_source"), "registered": registered, "discovered": discovered,
            "missing": [r["id"] for r in registered if not r["exists"]],
            "empty": [r["id"] for r in registered if r["exists"] and not r["available_files"]]}


def candidate_id(path, taken):
    name = re.sub(r"[^a-z0-9]+", "-", Path(path).name.lower()).strip("-") or "logs"
    parent = re.sub(r"[^a-z0-9]+", "-", Path(path).parent.name.lower()).strip("-")
    candidate, n = (f"{parent}-{name}" if parent else name), 2
    while candidate in taken:
        candidate, n = f"{parent}-{name}-{n}", n + 1
    return candidate


def adopt_log_candidates(config, config_path):
    """Register discovered log directories as secondary sources. Explicit, never automatic."""
    probe = probe_log_roots(config)
    specs = config.setdefault("log_roots", [])
    taken = {s["id"] for s in specs}
    indexed = {str(path_value(s["path"], Path(config.get("_base", BASE)))) for s in specs}
    added = []
    for item in probe["discovered"]:
        if item["path"] in indexed:
            continue
        ident = candidate_id(item["path"], taken)
        taken.add(ident)
        specs.append({"id": ident, "label": Path(item["path"]).name, "path": item["path"],
                      "role": "secondary", "discovered": True})
        added.append(ident)
    if added:
        save_json(config_path, {k: v for k, v in config.items() if not k.startswith("_")})
    return added


def build_report(config, date_string, mode="single-day", requested=None, discover_logs=False):
    day = datetime.fromisoformat(date_string).date()
    start = datetime.combine(day, datetime.min.time(), HKT)
    end = start + timedelta(days=1)
    completeness = "partial" if end > datetime.now(HKT) else "complete"
    skills, excluded = discover(config)
    coverage = {"sources": [], "files_scanned": 0, "parse_errors": 0, "unparsed_rows": 0, "ignored_rows": 0,
                "timestamp_gaps": 0, "read_errors": [], "active_sessions": 0, "total_calls": 0}
    sessions = {}
    usage_files = []
    base = Path(config.get("_base", BASE))
    primary_id = config.get("primary_log_source")
    seen_files = set()
    known_roots = set()
    for spec in config.get("log_roots", []):
        root = path_value(spec["path"], base)
        known_roots.add(normalize_path(root))
        if spec.get("role"):
            role = spec["role"]
        elif primary_id:
            # An archived root belongs to the same harness as its live root.
            role = "primary" if spec["id"].replace("-archived", "") == primary_id else "secondary"
        else:
            role = "primary"
        source = {"id": spec["id"], "label": spec.get("label", spec["id"]), "role": role,
                  "path": str(root), "exists": root.is_dir(), "files_scanned": 0,
                  "available_files": 0, "latest_write": None}
        coverage["sources"].append(source)
        if not root.is_dir():
            continue
        latest = 0.0
        for p in sorted(root.rglob("*.jsonl")):
            resolved = str(p.resolve())
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            try:
                mtime = p.stat().st_mtime
                source["available_files"] += 1
                latest = max(latest, mtime)
                if mtime < start.timestamp():
                    continue
                row = analyze_file(p, skills, start, end)
                row["source_id"] = spec["id"]
                row["role"] = role
                usage_files.append(row)
                source["files_scanned"] += 1
                coverage["files_scanned"] += 1
                for k in ("parse_errors", "unparsed_rows", "ignored_rows", "timestamp_gaps"):
                    coverage[k] += row[k]
                # A duplicate archived/live rollout is one session, not two.
                key = (spec["id"].replace("-archived", ""), row["session_id"])
                old = sessions.get(key)
                if old is None or (row['total_calls'], sum(m['calls'] for m in row['skills'].values())) > (old['total_calls'], sum(m['calls'] for m in old['skills'].values())):
                    sessions[key] = row
            except (OSError, ValueError) as exc:
                coverage["read_errors"].append({"file": str(p), "error": str(exc)})
        source["latest_write"] = iso_time(latest)
    # Discovery walks every search root, so a daily report does not pay for it;
    # --check-logs owns the unanswered question of "where are the logs now".
    coverage["discovered_log_roots"] = find_unregistered_roots(config, known_roots) if discover_logs else []
    observed = [s for s in sessions.values() if s["active"]]
    primary = [s for s in observed if s.get("role") == "primary"]
    if primary_id:
        # The primary harness owns the denominator; other harnesses stay visible but
        # cannot dilute or inflate a usage share computed for yonclaw.
        active = primary
        coverage["primary_source"] = primary_id
        coverage["secondary_active_sessions"] = len(observed) - len(primary)
        coverage["secondary_total_calls"] = sum(s["total_calls"] for s in observed if s.get("role") != "primary")
    else:
        active = observed
        coverage["primary_source"] = None
    coverage["active_sessions"] = len(active)
    coverage["total_calls"] = sum(s["total_calls"] for s in active)
    coverage["unique_failing_calls"] = len({(e["file"], e["call_id"]) for session in active
        for m in session["skills"].values() for e in m["evidence"] if e.get("status") == "failure"})
    results = []
    for skill in skills:
        rows = [s["skills"][skill["name"]] for s in active if skill["name"] in s["skills"]]
        metric = {k: sum(m[k] for m in rows) for k in ("loads", "calls", "failures", "succeeded", "unknown")}
        skill_calls = [c for s in active for c in s["tool_calls"] if skill["name"] in c["skills"]]
        # Recovery groups are session-scoped: add a session identity to their key.
        per_session = [call_metrics([c for c in s["tool_calls"] if skill["name"] in c["skills"]]) for s in active]
        metric.update(call_metrics(skill_calls))
        for key in ("exact_repeat_calls", "failed_exact_call_groups", "recovered_exact_call_groups"):
            metric[key] = sum(m[key] for m in per_session)
        metric["exact_call_recovery_rate"] = metric["recovered_exact_call_groups"] / metric["failed_exact_call_groups"] if metric["failed_exact_call_groups"] else None
        metric["invoked_sessions"] = len(rows)
        metric["usage_share"] = len(rows) / len(active) if active else None
        metric["tool_failure_rate"] = metric["failures"] / metric["calls"] if metric["calls"] else None
        functions = Counter()
        for m in rows:
            functions.update(m["functions"])
        profile = skill.get("profile", {})
        metric["functions"] = [{"id": f["id"], "observed_calls": functions[f["id"]], "status": "observed" if functions[f["id"]] else "no-sample"} for f in profile.get("functions", [])]
        metric["evidence"] = [e for m in rows for e in m["evidence"]][:40]
        metric["observation_status"] = "failure-observed" if metric["failures"] else "no-sample" if not rows else "observed"
        results.append({**skill, **metric})
    repositories = []
    for remote in sorted({s["repository"] for s in skills}):
        names = {s["name"] for s in skills if s["repository"] == remote}
        used = sum(any(name in row["skills"] for name in names) for row in active)
        repositories.append({"repository": remote, "skills": sorted(names), "invoked_sessions": used,
                             "usage_share": used / len(active) if active else None})
    limits = ["Usage share = invoked sessions / observed active sessions of the primary harness; this is not eligible-task trigger recall.",
              "Invocation evidence: targeted SKILL.md read or skill script execution; catalog and name mentions are excluded.",
              "Tool success does not establish business outcome; no AI or semantic quality score is computed.",
              "Exact repeats and later success are measurable proxies, not proof of a causal retry/recovery.",
              "Unrecognized rows, missing outputs, unavailable sources and absent samples never establish a pass.",
              "Files older than the window by mtime are skipped; logs outside configured roots are not covered until adopted via --adopt-logs.",
              "A partial window (the day is still running) and a backfilled range are labelled in window.completeness and window.mode.",
              "The evaluator reads session logs only; it never starts the skills it measures."]
    if primary_id:
        limits.insert(0, f"Denominator: {primary_id} only ({coverage['active_sessions']} active sessions). Secondary harnesses "
                          f"({coverage.get('secondary_active_sessions', 0)} active sessions, {coverage.get('secondary_total_calls', 0)} calls) "
                          f"are listed under coverage.sources and never enter a usage share.")
        if not coverage["active_sessions"]:
            limits.insert(1, f"No {primary_id} session was active in this window, so usage share is undefined rather than zero; "
                             f"check the Log roots table before reading a zero as non-adoption.")
    else:
        limits.insert(0, "No primary_log_source is configured, so every harness shares one denominator.")
    operational = build_operational(observed, skills, call_metrics)
    report = {"schema_version": 3, "date_hkt": str(day), "generated_at_hkt": datetime.now(HKT).isoformat(timespec="seconds"),
            "evaluator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "window": {"start": start.isoformat(), "end_exclusive": end.isoformat(),
                       "completeness": completeness, "mode": mode, "requested_range": requested},
            "coverage": coverage, "skills": results, "repositories": repositories, "excluded": excluded,
            "tool_calls": [c for s in active for c in s["tool_calls"]],
            "global_call_metrics": call_metrics([dict(c, args_hash=str(i)+c["args_hash"]) for i,s in enumerate(active) for c in s["tool_calls"]]),
            "operational": operational, "token_usage": build_token_usage(usage_files, coverage['sources'],
                window={'start': start.timestamp(), 'end': end.timestamp()}),
            "limitations": limits + [
                "Operational MCP groups identify observed transport namespaces, not installed plugin packages.",
                "Nested tools inside wrappers are not separately counted without native call records."]}
    if config.get("yoncode_strategy"):
        report["yoncode_strategy"] = strategy.collect(config["yoncode_strategy"], start, end)
    return report


def markdown(report, previous=None):
    c = report["coverage"]
    w = report.get("window", {})
    scope = f'Window: {w.get("start")} inclusive to {w.get("end_exclusive")} exclusive; completeness: {w.get("completeness", "unknown")}; mode: {w.get("mode", "unknown")}'
    if w.get("requested_range"):
        scope += f' (backfill {w["requested_range"]["from"]} to {w["requested_range"]["to"]})'
    primary = c.get("primary_source")
    if primary:
        harness = (f'Primary harness: {primary} — {c["active_sessions"]} active sessions form the denominator. '
                   f'Secondary harnesses: {c.get("secondary_active_sessions", 0)} active sessions / '
                   f'{c.get("secondary_total_calls", 0)} calls, reported but excluded from every usage share.')
    else:
        harness = "Primary harness: not configured — all sources share one denominator."
    lines = [f'# Skill evaluation — {report["date_hkt"]} HKT', "", f'Generated: {report["generated_at_hkt"]}', "", scope, "", harness, "",
             f'Observed active sessions: {c["active_sessions"]}; scanned files: {c["files_scanned"]}; malformed lines: {c["parse_errors"]}; timestamp gaps: {c["timestamp_gaps"]}.', "",
             "Usage is the share of observed active sessions with targeted load/script evidence. Tool success does not establish task success.", "",
             "| Skill | Sessions | Usage | Change vs previous day | Calls / failures / unknown | Status |", "|---|---:|---:|---:|---:|---|"]
    if "yoncode_strategy" in report:
        lines[4:4] = [strategy.markdown(report["yoncode_strategy"]), "## Skill usage", ""]
    prior = {s["name"]: s for s in (previous or {}).get("skills", [])}
    alerts = []
    for s in report["skills"]:
        usage = f'{s["usage_share"]:.1%}' if s["usage_share"] is not None else "N/A"
        old_usage = prior.get(s["name"], {}).get("usage_share")
        delta = f'{(s["usage_share"] - old_usage) * 100:+.1f} pp' if s["usage_share"] is not None and old_usage is not None else "N/A"
        lines.append(f'| {s["name"]} | {s["invoked_sessions"]} | {usage} | {delta} | {s["calls"]} / {s["failures"]} / {s["unknown"]} | {s["observation_status"]} |')
        if s["failures"]:
            old = prior.get(s["name"], {}).get("failures", 0)
            alerts.append(f'{s["name"]}: {s["failures"]} failing tool calls (previous available day: {old}).')
        if s["reference_gaps"]:
            alerts.append(f'{s["name"]}: missing references: {", ".join(s["reference_gaps"])}')
    lines += ["", "## Attention", ""] + ([f"- {a}" for a in alerts] or ["No failing calls observed; missing samples and unknowns still require review."])
    lines += ["", f'Unique failing call IDs: {c.get("unique_failing_calls", 0)}. One batched call may be attributed to several loaded skills; skill totals can overlap.', "", "## Repository / plugin usage", ""]
    for repo in report.get("repositories", []):
        lines.append(f'- {repo["repository"]}: {repo["invoked_sessions"]} active sessions; skills: {", ".join(repo["skills"])}')
    lines += ['', '## Per-harness operational metrics', '',
              'Each harness below owns its denominator. MCP service groups are observed transport identities, not installed plugin packages. Nested wrapper references are not independent calls.']
    for harness in (report.get('operational') or {}).get('harnesses', []):
        metric = harness['metrics']
        lines += ['', f"### {harness['id']} ({harness['role']})", '',
                  f"Observed sessions: {harness['active_sessions']}; calls: {metric['calls']}; failures: {metric['failures']}; unknown: {metric['unknown']}.", '',
                  '| Observed group | Kind | Calls | Failures | Unknown | p50 / p95 ms | Timing samples |',
                  '|---|---|---:|---:|---:|---|---:|']
        for group in harness['components']:
            lines.append(f"| {group['name']} | {group['kind']} | {group['calls']} | {group['failures']} | {group['unknown']} | {group['p50_call_to_output_ms']} / {group['p95_call_to_output_ms']} | {group['duration_samples']} |")
    lines += ['', '## Native collaboration receipts', '']
    operational = report.get('operational') or {}
    if operational.get('coordination_receipt_version') != 1:
        lines.append('This report predates receipt tracking. Refresh this date to read the native receipts.')
    elif not operational['harnesses']:
        lines.append('No active harness sessions were observed in this window.')
    else:
        lines += ['Each call contributes one receipt status in its own harness. Work-item acceptance is measured separately.', '',
                  '| Harness | Calls | Confirmed acknowledgment | Wait timed out | Aborted before dispatch | Unknown | Transport failure |',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for harness in operational['harnesses']:
            receipt = harness['coordination_receipts']
            lines.append(f"| {harness['id']} | {receipt['calls']} | {receipt['confirmed_ack']} | {receipt['wait_timeout']} "
                         f"| {receipt['aborted_before_dispatch']} | {receipt['unknown']} | {receipt['transport_failure']} |")
    exports = [(call, result, process) for call in operational.get('observed_tool_calls', [])
               for result in call.get('command_results', []) for process in result['processes']
               if process['source'] == 'artifact_tool']
    if exports:
        lines += ['', '## Workbook export observations', '',
                  '| Call ID and output line | Outer tool | Exporter exit | Recorded workbook check |',
                  '|---|---|---:|---|']
        for call, result, process in exports:
            checks = [check['status'] for check in result['artifact_checks']
                      if check.get('chunk_id') == process.get('chunk_id')]
            lines.append(f"| {call['call_id']} (line {result['line']}) | {result['outer_status']} "
                         f"| {process['exit_code']} | {', '.join(checks) or 'unknown'} |")
    readbacks = [(call, result, check) for call in operational.get('observed_tool_calls', [])
                 for result in call.get('command_results', []) for check in result['artifact_checks']
                 if 'next_action' in check]
    if readbacks:
        lines += ['', '## Independent workbook checks', '',
                  '| Call ID and output line | Workbook and range | Result | Next action |', '|---|---|---|---|']
        for call, result, check in readbacks:
            target = f"{check['source']} ({check['sheet']}!{check['range']})".replace('|', '\\|')
            lines.append(f"| {call['call_id']} (line {result['line']}) | {target} | {check['status']} | {check['next_action']} |")
    lines += markdown_usage(report.get('token_usage'))
    g = report.get("global_call_metrics", {})
    lines += ["", "## Quantitative call metrics", "",
              f'All tools: {g.get("calls", 0)} calls; {g.get("failures", 0)} failures; {g.get("unknown", 0)} unknown outcomes.',
              f'Call-to-output latency: p50={g.get("p50_call_to_output_ms")} ms; p95={g.get("p95_call_to_output_ms")} ms; samples={g.get("duration_samples", 0)}.',
              f'Exact argument repeats: {g.get("exact_repeat_calls", 0)}; failed exact-call groups: {g.get("failed_exact_call_groups", 0)}; later-success groups: {g.get("recovered_exact_call_groups", 0)}.',
              "Error types: " + json.dumps(g.get("error_types", {}), ensure_ascii=False), "",
              "## Function call evidence", ""]
    for s in report["skills"]:
        lines += [f'### {s["name"]}', "", f'Repository: {s["repository"]}; scope: {s["scope"]}; SKILL SHA256: {s["skill_sha256"]}', ""]
        if not s["functions"]:
            lines.append("Load-only metrics: no attributable function markers are configured.")
        for f in s["functions"]:
            lines.append(f'- {f["id"]}: {f["observed_calls"]} observed calls ({f["status"]})')
        lines.append(f'- Latency p50/p95: {s["p50_call_to_output_ms"]}/{s["p95_call_to_output_ms"]} ms; duration samples={s["duration_samples"]}')
        lines.append(f'- Exact repeats={s["exact_repeat_calls"]}; failed groups={s["failed_exact_call_groups"]}; later-success groups={s["recovered_exact_call_groups"]}')
        lines.append('- Error types: ' + json.dumps(s["error_types"], ensure_ascii=False))
        for e in s["evidence"]:
            if e.get("status") == "failure":
                lines.append(f'- Failure locator: {e["file"]}:{e["line"]}, call_id={e["call_id"]}')
        lines.append("")
    lines += ["## Log roots", "",
              "Resolved at run time, not hardcoded: a harness that moves its directory shows up as missing plus a new candidate, never as a silent zero.", "",
              "| Source | Role | Files on disk | In window | Latest write | Path |", "|---|---|---:|---:|---|---|"]
    for x in c["sources"]:
        state = "" if x["exists"] else " **(missing)**"
        lines.append(f'| {x.get("label", x["id"])} | {x.get("role", "-")} | {x.get("available_files", 0)} | '
                     f'{x["files_scanned"]} | {x.get("latest_write") or "-"} | `{x["path"]}`{state} |')
    if c.get("discovered_log_roots"):
        lines += ["", "Discovered but not registered — review, then `--adopt-logs` to include:", ""]
        lines += [f'- `{d["path"]}` — {d["available_files"]} files, latest {d["latest_write"]}, first record: {d.get("sample_type")}' for d in c["discovered_log_roots"]]
    else:
        lines += ["", "Unregistered log directories are not scanned during a report; run `--check-logs` to detect them."]
    lines += ["", "## Coverage and limits", ""]
    lines += [f'- {x["id"]}: {x["files_scanned"]} files inside the window; {x.get("available_files", x["files_scanned"])} on disk' for x in c["sources"]]
    lines += [f'- Read error: {e["file"]}: {e["error"]}' for e in c["read_errors"]]
    lines += [f'- {x}' for x in report["limitations"]]
    lines += ["", "## Excluded discovery candidates", ""] + [f'- {x["path"]}: {x["reason"]}' for x in report["excluded"]]
    return "\n".join(lines) + "\n"


@contextmanager
def evaluation_lock(output):
    """Serialize writers and keep older runners outside their existing lock path."""
    with (output / "run.guard").open("a+b") as guard:
        try:
            if os.name == "nt":
                import msvcrt
                guard.seek(0)
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise SystemExit(f"Another evaluator holds the run lock in {output}") from error

        # Publish a complete marker by rename. After a crash the kernel releases
        # the guard and the next owner can distinguish our marker from a legacy PID.
        lock = output / "run.lock"
        parked = output / "run.marker"
        signature = "yonclaw-evaluation-v2"
        if not lock.exists():
            parked.mkdir(exist_ok=True)
            (parked / signature).touch()
            try:
                parked.rename(lock)
            except OSError:
                if not lock.exists():
                    raise
        if not lock.is_dir() or not (lock / signature).is_file():
            raise SystemExit(f"Existing run lock: {lock}; inspect the running/interrupted job before retrying")
        try:
            yield
        finally:
            lock.rename(parked)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Configuration file; otherwise YONCLAW_EVALUATION_CONFIG or package config.json")
    parser.add_argument("--date", default=(datetime.now(HKT).date() - timedelta(days=1)).isoformat(), help="Complete HKT day; defaults to yesterday")
    parser.add_argument("--from-date", help="First HKT day for manual backfill (inclusive)")
    parser.add_argument("--to-date", help="Last HKT day for manual backfill (inclusive)")
    parser.add_argument("--reuse-complete", action="store_true", help="Keep a complete daily review input written by a concurrent run")
    parser.add_argument("--inventory", action="store_true", help="List skills plus resolved log roots")
    parser.add_argument("--check-logs", action="store_true", help="Report log roots only; no report is written")
    parser.add_argument("--adopt-logs", action="store_true", help="Register discovered log directories in the config as secondary sources")
    args = parser.parse_args()
    config_path, config = load_config(args.config, default_root=BASE)
    if args.check_logs or args.adopt_logs or args.inventory:
        added = adopt_log_candidates(config, config_path) if args.adopt_logs else []
        probe = probe_log_roots(config)
        if args.check_logs or args.adopt_logs:
            print(json.dumps({**probe, "added": added}, ensure_ascii=False, indent=2))
            return
        skills, excluded = discover(config)
        print(json.dumps({"skills": skills, "excluded": excluded, "log_roots": probe}, ensure_ascii=False, indent=2))
        return
    output = output_dir(config)
    output.mkdir(parents=True, exist_ok=True)
    with evaluation_lock(output):
        first = datetime.fromisoformat(args.from_date or args.date).date()
        last = datetime.fromisoformat(args.to_date or args.from_date or args.date).date()
        if last < first:
            raise ValueError("--to-date must be on/after --from-date")
        backfill = args.from_date is not None or args.to_date is not None
        requested = {"from": first.isoformat(), "to": last.isoformat()} if backfill else None
        for offset in range((last - first).days + 1):
            day = (first + timedelta(days=offset)).isoformat()
            folder = output / day
            if args.reuse_complete and (folder / "report.md").is_file():
                try:
                    saved = read_json(folder / "report.json")
                    reusable = (saved.get("date_hkt") == day and saved.get("schema_version", 0) >= 3
                                and saved.get("window", {}).get("completeness") == "complete"
                                and (not config.get("yoncode_strategy") or "yoncode_strategy" in saved)
                                and (not (config.get("yoncode_strategy") or {}).get("supervisor_binding")
                                     or "efficiency" in saved["yoncode_strategy"].get("supervisor", {}))
                                and isinstance(saved.get("coverage", {}).get("sources"), list)
                                and isinstance(saved.get("operational"), dict) and isinstance(saved.get("token_usage"), dict))
                except (OSError, ValueError, TypeError, AttributeError):
                    reusable = False
                if reusable:
                    print(json.dumps({"date_hkt": day, "reused": True}))
                    continue
            report = build_report(config, day, mode="backfill" if backfill else "single-day", requested=requested)
            previous_date = (datetime.fromisoformat(day).date() - timedelta(days=1)).isoformat()
            previous_file = output / previous_date / "report.json"
            previous = read_json(previous_file) if previous_file.exists() else None
            rendered = markdown(report, previous)
            folder.mkdir(parents=True, exist_ok=True)
            draft = folder / "report.md.tmp"
            draft.write_text(rendered, encoding="utf-8")
            draft.replace(folder / "report.md")
            save_json(folder / "report.json", report)
            latest = output / "latest.json"
            try:
                latest_day = read_json(latest)["date_hkt"]
            except (FileNotFoundError, ValueError, TypeError, KeyError):
                latest_day = ""
            if not isinstance(latest_day, str) or day >= latest_day:
                newest = max(p.parent for p in output.glob("????-??-??/report.json")
                             if (p.parent / "report.md").is_file())
                for extension in ("md", "json"):
                    draft = output / ("latest." + extension + ".tmp")
                    shutil.copyfile(newest / ("report." + extension), draft)
                    draft.replace(output / ("latest." + extension))
            print(json.dumps({"report": str(folder / "report.md"), "date_hkt": day,
                              "completeness": report["window"]["completeness"], "mode": report["window"]["mode"],
                              "active_sessions": report["coverage"]["active_sessions"], "skills": len(report["skills"]),
                              "failing_calls": report["global_call_metrics"]["failures"],
                              "skill_attributed_failing_calls": report["coverage"]["unique_failing_calls"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
