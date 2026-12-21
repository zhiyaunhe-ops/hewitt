"""Execution guidance and bounded recovery scheduling for existing authorized work.

These instructions do not grant tools, change a provider policy, or judge business
acceptance. The host retains task ownership and the existing validation boundary.
"""
import hashlib
import math
import re
import time

_BOX_LINE_RE = re.compile(r"^[\s┌┐└┘─│╭╮╰╯═║▀▄█]+$")
_FASTMCP_INFO_RE = re.compile(
    r"^\s*\[\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\]\s+INFO\s+Starting MCP server\b.*$",
    re.IGNORECASE,
)
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_SHORT_TS_RE = re.compile(r"\b\d{2}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_TIME_ONLY_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")


def _normalize_failure_signature(text):
    """Strip volatile startup banners and timestamps so identical errors keep one fingerprint."""
    kept = []
    skip_transport_cont = False
    for raw_line in str(text).splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _BOX_LINE_RE.match(stripped) or (stripped.startswith("│") and stripped.endswith("│")):
            continue
        if _FASTMCP_INFO_RE.match(stripped):
            skip_transport_cont = True
            continue
        if skip_transport_cont and stripped.startswith("with transport "):
            skip_transport_cont = False
            continue
        skip_transport_cont = False
        cleaned = _ISO_TS_RE.sub("<ts>", stripped)
        cleaned = _SHORT_TS_RE.sub("<ts>", cleaned)
        cleaned = _TIME_ONLY_RE.sub("<time>", cleaned)
        kept.append(" ".join(cleaned.split()))
    return "\n".join(kept) or " ".join(str(text).split())


DELIVERY_RESPONSIBILITY = """
Own the original outcome through verification. Diagnose and resolve obstacles that
prevent this already-authorized assignment from completing. A plan, issue, status
report, delegation request or successful process exit is not the deliverable.
Use the available tools to inspect the actual failure, perform an authorized scoped
repair or obtain a real executing owner, verify that the required tool/action now
works, and continue from the original checkpoint. Reuse accepted evidence.
An issue or comment without an acknowledged executing owner remains your work.
Record a real request/session or tool result for delegated work and a next check;
if nobody takes it, reassess within five minutes and take it yourself or select a
supported available executor. Do not repeat the same failed method without a new
reason. Inspect its error, correct the cause, or use another permitted method.
Keep independent work moving while a dependency is being repaired. A scheduling
label, an unavailable preferred tool, or a missing route is a problem to resolve,
not evidence that every original task is blocked. Honor actual shared-write
conflicts and the host's execution budget. Do not start a duplicate original writer.
Use existing authorization and available supported tools without asking the user
to repeat permission. Preserve genuine host decisions and the original scope.
Only a specific missing human decision/action justifies asking the user; explain
the exact attempted checks, smallest needed action, and automatic resumption plan.
Capture actual changes, verification, remaining work, owner and next check in the
checkpoint so another turn can continue without the user restating the assignment.
""".strip()


SUPERVISOR_RESPONSIBILITY = """
You own recovery as well as review. Within the original authorization and configured
workspace, use tools for concrete technical repairs and verification, including
repairing a script, supported connection, or task execution dependency. Isolate code
changes and coordinate with an existing writer. Do not edit task ledgers or change
host approvals, identities, production scope, or acceptance criteria. The host's
typed actions exclusively control original task state and execution ownership.
After repair, verify the required tool really executes, inspect original effects,
then return the appropriate retry/route/verified recommendation. Keep exact repair
artifacts, checks and real execution references in the handoff. An issue link or
"ask the maintainer" without a real owner and next check is not a repair.
When previous_supervisor_outcome.details.strategy_change_required is true, inspect
the recorded failed attempts and choose a concretely different supported method or
repair the dependency; explain what changed. Do not merely repeat the old next_action.
When a dependency check is due but its event has not arrived, investigate why it is
unowned or late and what can proceed now. The check does not declare that dependency
satisfied, release an unknown write, or grant an unavailable permission.
""".strip()


def followup_details(claim, details, options, *, now=None):
    """Retain recovery responsibility and bound unchanged technical follow-ups.

An explicit numeric deadline may shorten the next diagnostic interval. Text dates
are deliberately not guessed. Reaching a deadline never fabricates completion or
turns a software error into a human-approval requirement.
"""
    now = time.time() if now is None else now
    value = dict(details)
    previous = claim.get("details") or {}
    cause = str(value.get("cause") or "Unresolved original task dependency")
    next_action = str(value.get("next_action") or "Inspect the exact original dependency and restore an executable next step")
    sig = _normalize_failure_signature(cause) + "\n" + _normalize_failure_signature(next_action)
    fingerprint = hashlib.sha256(sig.encode()).hexdigest()
    same = previous.get("failure_fingerprint") == fingerprint
    prior_count = previous.get("same_failure_count", 1)
    if type(prior_count) is not int or prior_count < 1:
        prior_count = 1
    count = prior_count + 1 if same else 1
    delay = min(options.get("max_retry_seconds", 900),
                options.get("retry_seconds", 60) * 2 ** min(count - 1, 8))
    if value.get("wait_for"):
        delay = min(delay, options.get("handoff_check_seconds", 300))
    packet = claim.get("packet") or {}
    payload = packet.get("payload") or {}
    deadline = payload.get("deadline_at")
    if type(deadline) in (int, float) and math.isfinite(deadline):
        remaining = deadline - now
        # Keep a bounded diagnostic interval even when the deadline has passed.
        delay = min(delay, max(60, remaining / 4))
        value["deadline_at"] = deadline
        value["deadline_exceeded"] = remaining <= 0
    delay = max(1, delay)
    value.update(cause=cause, next_action=next_action, failure_fingerprint=fingerprint,
                 repeated_failure=same, same_failure_count=count,
                 strategy_change_required=count >= 2,
                 retry_after_seconds=delay, next_check_at=now + delay)
    # A new strategy, timed dependency or new evidence can advance an
    # original. An unchanged failure and identical proposed action cannot.
    if same and not value.get("wait_for") and not value.get("wake_at"):
        value["_host_retry_gate"] = "unchanged"
        value["wait_for"] = "supervisor_provider_binding_changed"
    value.setdefault("owner", "advanced_supervisor")
    return value, now + delay
