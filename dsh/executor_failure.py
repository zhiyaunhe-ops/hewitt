"""Classify bounded, exact-request native executor evidence after termination.

This reads the Codex JSONL format consumed by ``runtime/providers.py``. Assistant
messages, final decisions, command arguments and free-form stderr are never used
to declare a native tool unavailable. The known provisioning marker is an exact
service signature, not a generic match for 'error' or 'permission'.

A positive observation is scoped to the native tool categories seen in this
request. It is neither business acceptance nor authority to launch a fallback:
the caller still owns termination, registered-route and approval checks. The
helper performs no writes, launches, cancellations or permission changes.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat


_PROVISIONING = "app runtime provisioning service is unavailable"
_NATIVE = frozenset(("command_execution", "mcp_tool_call"))
_TERMINAL = frozenset(("finished", "failed", "cancelled", "completed"))
_DENIAL_CODES = frozenset(("approval_required", "approval_denied", "approval_rejected",
                           "policy_denied", "host_policy_denied", "sandbox_policy_denied"))
_HOST_DENIAL = re.compile(
    r"(?:tool|command|execution)\s+approval\s+(?:required|denied|rejected|pending)|"
    r"(?:user|approval reviewer|automatic approval review)\s+(?:has\s+)?rejected\s+(?:the\s+)?(?:tool|command|execution|action|request)|"
    r"(?:denied|rejected|blocked|not allowed)\s+by\s+(?:the\s+)?(?:host\s+|sandbox\s+)?policy|"
    r"(?:host|sandbox)\s+policy\s+(?:denied|rejected|blocked)", re.I)
_DIRECT_APPROVAL = re.compile(
    r"^\s*(?:error\s*:\s*)?(?:approval\s+(?:required|denied|rejected|pending)|"
    r"user\s+(?:denied|rejected)\s+(?:the\s+)?(?:tool|command|execution|action|request))\b", re.I)


class _Unavailable(Exception):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_bounded(path, limit):
    try:
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            raise _Unavailable("artifact_not_regular_file")
        if before.st_size > limit:
            raise _Unavailable("artifact_too_large")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or _signature(before) != _signature(opened):
                raise _Unavailable("artifact_changed_during_read")
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        if len(data) > limit:
            raise _Unavailable("artifact_too_large")
        if _signature(opened) != _signature(after) or _signature(after) != _signature(path.stat()):
            raise _Unavailable("artifact_changed_during_read")
        return data, _signature(after)
    except OSError as error:
        # Do not return filesystem errors containing host paths or credentials.
        raise _Unavailable("artifact_unreadable") from error


def _error_parts(value):
    """Read only explicit error fields, never arguments or arbitrary payloads."""
    if isinstance(value, str):
        return [value], []
    if not isinstance(value, dict):
        return [], []
    texts = [value[key] for key in ("message", "reason", "description") if isinstance(value.get(key), str)]
    codes = [value["code"].lower()] if isinstance(value.get("code"), str) else []
    return texts, codes


def _mcp_error_content(result):
    if not isinstance(result, dict):
        return []
    content = result.get("content", [])
    if not isinstance(content, list):
        return []
    return [block["text"] for block in content if isinstance(block, dict)
            and block.get("type") == "text" and isinstance(block.get("text"), str)]


def _native_observation(item):
    """Return (classification, signal); success is explicit, never inferred."""
    category, status = item["type"], item.get("status")
    error = item.get("error")
    texts, codes = _error_parts(error)
    transport_error = bool(texts or codes)
    if category == "command_execution":
        exit_code = item.get("exit_code")
        success = status == "completed" and type(exit_code) is int and exit_code == 0 and not error
        if success:
            return "success", "native_command_completed"
        # A normal shell exit (including a failing application) is not proof of
        # an unavailable launcher. -1/null is the native failed-launch shape.
        failed_launch = status == "failed" and (exit_code is None or (type(exit_code) is int and exit_code < 0))
        if failed_launch and isinstance(item.get("aggregated_output"), str):
            texts.append(item["aggregated_output"])
            transport_error = True
        if not failed_launch and not (status == "failed" and transport_error):
            return None, None
    else:
        # Codex exec reports this refusal as a transport message without a
        # structured denial code. Never infer policy from MCP result content.
        if "MCP tool call requires approval, but approval policy is never" in texts:
            return "approval_required", "native_approval_or_policy_refusal"
        result = item.get("result")
        result_error = isinstance(result, dict) and result.get("isError") is True
        if status == "completed" and not error and not result_error:
            return "success", "native_mcp_completed"
        if status != "failed" and not error and not result_error:
            return None, None
        if result_error:
            texts.extend(_mcp_error_content(result))
    if any(code in _DENIAL_CODES for code in codes):
        return "approval_required", "native_approval_or_policy_refusal"
    if any(_HOST_DENIAL.search(text) or (transport_error and _DIRECT_APPROVAL.search(text)) for text in texts):
        return "approval_required", "native_approval_or_policy_refusal"
    if any(_PROVISIONING in text.lower() for text in texts):
        return "provisioning_unavailable", _PROVISIONING
    return None, None


def classify_executor_failure(artifact_dir, *, request_id, provider=None,
                              max_log_bytes=4 * 1024 * 1024, max_run_bytes=128 * 1024):
    """Return a small JSON-safe classification for one saved provider request.

    ``kind`` is ``provisioning_unavailable``, ``approval_required``, ``none`` or
    ``inconclusive``. Only the first can set ``eligible_for_fallback=True``.
    Approval/policy evidence takes precedence over service failures. A later
    explicit success of the same native category suppresses that category's
    provisioning diagnosis, including when MCP servers or tools differ.

    Only the exact terminal ``run.json`` and its adjacent ``stdout.log`` are
    read. Oversized, malformed, mixed-request or changing artifacts fail closed;
    logs are never partially scanned and then used to authorize a switch.
    Evidence contains line numbers and hashes with constant error signatures,
    not raw commands, arguments, outputs, credentials or assistant prose.
    """
    if not isinstance(request_id, str) or not request_id.strip():
        raise ValueError("request_id must be the exact nonempty host request")
    if provider is not None and (not isinstance(provider, str) or not provider.strip()):
        raise ValueError("provider must be the exact provider name or None")
    for name, limit in (("max_log_bytes", max_log_bytes), ("max_run_bytes", max_run_bytes)):
        if type(limit) is not int or limit < 1:
            raise ValueError(name + " must be a positive integer")
    directory = Path(artifact_dir)
    result = {"kind": "inconclusive", "eligible_for_fallback": False, "terminal_confirmed": False,
              "request_id": request_id, "reason": "unreadable_run", "affected_categories": [],
              "recovered_categories": [], "evidence": {}}

    def reject(reason):
        result.update(kind="inconclusive", eligible_for_fallback=False, reason=reason)
        return result

    try:
        run_bytes, run_sig = _read_bounded(directory / "run.json", max_run_bytes)
        run = json.loads(run_bytes.decode("utf-8-sig"))
    except _Unavailable as error:
        return reject("run_" + str(error))
    except (ValueError, UnicodeError, RecursionError):
        return reject("malformed_run")
    if not isinstance(run, dict) or run.get("request_id") != request_id:
        return reject("request_mismatch")
    if not isinstance(run.get("provider"), str) or not run["provider"] or (provider is not None and run["provider"] != provider):
        return reject("provider_mismatch")
    if (run.get("status") not in _TERMINAL or type(run.get("returncode")) is not int
            or type(run.get("process_id")) is not int or run["process_id"] <= 0
            or run.get("process_exited") is False):
        return reject("execution_not_confirmed_terminal")
    result["terminal_confirmed"] = True
    if run.get("provider_type") != "codex":
        result.update(kind="none", reason="unsupported_native_log_format")
        return result
    if run.get("artifact_dir"):
        try:
            if Path(run["artifact_dir"]).resolve() != directory.resolve():
                return reject("artifact_directory_mismatch")
        except (OSError, TypeError, ValueError):
            return reject("artifact_directory_mismatch")
    try:
        log_bytes, log_sig = _read_bounded(directory / "stdout.log", max_log_bytes)
        lines = log_bytes.decode("utf-8-sig").splitlines()
    except _Unavailable as error:
        return reject("log_" + str(error))
    except UnicodeError:
        return reject("malformed_log_encoding")
    observations, failures, successes, denials = [], {}, {}, []
    event_count = 0
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return reject("malformed_jsonl")
        if not isinstance(event, dict):
            return reject("malformed_jsonl")
        event_count += 1
        if "request_id" in event and event["request_id"] != request_id:
            return reject("mixed_request_log")
        if event.get("type") == "thread.started" and run.get("provider_session_id") is not None:
            if event.get("thread_id") != run["provider_session_id"]:
                return reject("session_mismatch")
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if not isinstance(item, dict) or not isinstance(item.get("type"), str) or item["type"] not in _NATIVE:
            continue
        classification, signal = _native_observation(item)
        if classification is None:
            continue
        category = item["type"]
        observation = {"line": line_number, "item_type": category, "classification": classification,
                       "signal": signal, "line_sha256": _sha(line.encode("utf-8"))}
        if isinstance(item.get("id"), str):
            observation["item_id_sha256"] = _sha(item["id"].encode("utf-8"))
        observations.append(observation)
        if classification == "success":
            successes[category] = line_number
        elif classification == "approval_required":
            denials.append(observation)
        else:
            failures[category] = observation
    # Recheck the exact saved request and log after parsing. A provider still
    # changing either artifact is not a settled source for transport failover.
    try:
        if (_signature((directory / "run.json").stat()) != run_sig
                or _signature((directory / "stdout.log").stat()) != log_sig):
            return reject("artifact_changed_during_scan")
    except OSError:
        return reject("artifact_changed_during_scan")
    affected = sorted(category for category, failure in failures.items() if successes.get(category, 0) < failure["line"])
    recovered = sorted(set(failures) - set(affected))
    result.update(affected_categories=affected, recovered_categories=recovered)
    if denials:
        result.update(kind="approval_required", reason="native_approval_or_policy_refusal",
                      summary="Native tool approval or host policy refused execution; preserve the original approval path.")
        selected = denials[-4:] + [value for value in failures.values()][:2]
    elif affected:
        result.update(kind="provisioning_unavailable", eligible_for_fallback=True,
                      reason="native_provisioning_failure_unrecovered",
                      summary="Native tool failure: " + _PROVISIONING)
        selected = [failures[category] for category in affected]
    else:
        result.update(kind="none", reason="provisioning_recovered" if recovered else "no_native_provisioning_failure",
                      summary="No unrecovered native provisioning failure was established.")
        selected = [value for value in failures.values()] + [ob for ob in observations if ob["classification"] == "success"][-2:]
    result["evidence"] = {"source": str(directory / "stdout.log"), "run_sha256": _sha(run_bytes),
                          "stdout_sha256": _sha(log_bytes), "bytes_scanned": len(log_bytes),
                          "event_count": event_count, "observations": selected[:8]}
    return result
