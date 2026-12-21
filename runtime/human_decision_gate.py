"""Strict Major-Business-Decision-Only gate for human escalations.

Hewitt resolves technical faults, retries, deadlocks, missing receipts,
unknown execution effects, parse errors, capacity holds, and host policy
errors inside automated agent supervision. Only genuine major business
decisions (or irreplaceable owner-only authority/credentials) may transition
a task into human-action waiting (`needs_human` / `need_human_action`).
"""
import json
import re

ALLOWED_DECISION_CLASSES = frozenset((
    "major_business_decision",
    "business_policy_tradeoff",
    "scope_or_requirement_decision",
    "financial_or_risk_signoff",
    "irreversible_business_action",
    "owner_authority_or_credential",
))

# Explicitly rejected technical/internal decision classes if supplied directly.
REJECTED_DECISION_CLASSES = frozenset((
    "technical_failure",
    "technical_limit",
    "retry_limit",
    "parse_error",
    "tool_error",
    "approval_policy",
    "missing_receipt",
    "unknown_effects",
    "capacity_limit",
    "deadlock",
    "pass_limit",
    "plan_mode",
))

# High-precision patterns identifying internal/technical/runtime faults that
# must NEVER be pushed to the human as `need_human_action`.
_TECHNICAL_ESCALATION_PATTERNS = (
    # Host/tool approval policy & provisioning errors (internal harness config)
    re.compile(r"approval\s+policy\s+is\s+never|approval_required|approval_denied|approval_resolution_required", re.I),
    re.compile(r"mcp\s+tool\s+call\s+requires\s+approval|native\s+tool\s+approval\s+required", re.I),
    re.compile(r"provisioning_unavailable|tool\s+provisioning", re.I),
    re.compile(r"provider\s+unavailable|provider\s+exited\s+\d|command\s+not\s+found", re.I),
    # Retry/pass/turn/loop count fuses
    re.compile(r"\b(technical_limit|retry_limit|retry_exhausted|pass_limit|max_retries|max_turns)\b", re.I),
    re.compile(r"连续自动接力已达上限|连续三次裁决未落地|技术恢复已耗尽|重试次数.*上限|达到重试上限"),
    # Parse / quote / receipt / schema / readback mechanical errors
    re.compile(r"\b(missing_or_unmatched_quote|invalid\s+final\s+readback|receipt_error|malformed_readback|untrusted_batch_receipt|malformed\s+json|parse\s+error)\b", re.I),
    re.compile(r"json\s*(decode|parse)\s*error|回执格式|未取得可核对的工具结果|初审失败"),
    # Runtime / SQLite / lease / lock / capacity / memory / deadlock / maintenance drain / PLAN mode
    re.compile(r"\b(sqlite3?|database\s+is\s+locked|lease_expired|owner_maintenance_drain|memory_admission_deferred|low_commit_memory|low_physical_memory|yoncode_cpu_saturated)\b", re.I),
    re.compile(r"\b(no_matching_trace|missing_execution_session|trace_not_captured|execution_terminal|execution_outcome_unknown|previous\s+executor\s+termination\s+is\s+unproven|plan\s+mode|permission_mode)\b", re.I),
    re.compile(r"未确认退出|监督进程退出未确认|原执行.*尚未确认释放|调度器.*死锁|状态.*死锁|宿主限定\s*plan"),
    # Missing internal routing / dispatch wiring (operator/agent config, not business decision)
    re.compile(r"\b(dispatch_route_missing|eligibility_unreported|awaiting_native_scope|native_census_unavailable|producer_source_mismatch|stale_wave|snapshot_changed)\b", re.I),
)

# Clear positive business/owner signals that legitimately override ambiguous wording
# (e.g., an owner's MFA authenticator or an explicit business policy choice).
_OWNER_OR_BUSINESS_DECISION_PATTERNS = (
    re.compile(r"本人(?:手机|操作|验证|持有)|短信验证码|账户验证|动态验证码|验证器|sign-in challenge|owner (?:approval|chooses)", re.I),
    re.compile(r"会计政策|财务口径|经营政策|业务负责人拍板|重大业务决策|预算审批|不可逆业务操作"),
    re.compile(r"authenticator|mfa|2fa|sign-in\s+step|owner\s+authentication|扫码登录|人工确认口径|业务拍板|客户确认|审批签字|重大决策", re.I),
    re.compile(r"business\s+(choice|decision|policy|trade-?off|approval|sign-?off)|scope\s+decision|budget\s+approval", re.I),
)


def _flatten_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def classify_escalation(details):
    """Classify a proposed human escalation without mutating the payload.

    Returns ``{"allowed": bool, "decision_class": str, "reason": str}``.
    """
    if not isinstance(details, dict):
        return {"allowed": False, "decision_class": "invalid", "reason": "Escalation details must be an object"}

    declared = details.get("decision_class") or details.get("decision_type") or details.get("escalation_kind")
    if declared is not None:
        if not isinstance(declared, str) or not declared.strip():
            return {"allowed": False, "decision_class": "invalid",
                    "reason": "decision_class must be a non-empty string when supplied"}
        norm = declared.strip().lower()
        if norm in REJECTED_DECISION_CLASSES:
            return {"allowed": False, "decision_class": norm,
                    "reason": f"Technical/internal escalation '{norm}' must remain with agent supervision; only major business decisions escalate to human"}
        if norm not in ALLOWED_DECISION_CLASSES:
            return {"allowed": False, "decision_class": norm,
                    "reason": f"Unsupported human decision_class '{norm}'; allowed: {', '.join(sorted(ALLOWED_DECISION_CLASSES))}"}

    # Inspect the substantive escalation explanation fields for internal/technical faults.
    primary_text = "\n".join(
        _flatten_text(details.get(k))
        for k in ("problem", "why_agent_cannot_resolve", "human_action", "recommendation", "cause")
        if details.get(k) is not None
    )
    # Also check explicit machine markers if attached by upstream code.
    marker_text = "\n".join(
        _flatten_text(details.get(k))
        for k in ("escalation", "code", "reason_code", "provider_failure", "error")
        if details.get(k) is not None
    )
    combined = f"{primary_text}\n{marker_text}".strip()

    matched_technical = None
    for pattern in _TECHNICAL_ESCALATION_PATTERNS:
        hit = pattern.search(combined)
        if hit:
            matched_technical = hit.group(0)
            break

    if matched_technical is not None:
        return {
            "allowed": False,
            "decision_class": "technical_failure",
            "reason": (
                f"Rejected human escalation for technical/runtime condition ({matched_technical!r}); "
                "only major business decisions may escalate to the user."
            ),
        }

    # The action, not a label or a speculative exception in the options, determines ownership.
    action = _flatten_text(details.get("human_action"))
    if re.search(r"(?:核对|检查|查看|打开|确认).{0,24}(?:截图|红框|PNG|进程|会话退出|执行回执)|(?:check|inspect|verify).{0,24}(?:process|screenshot|session exit)", action, re.I):
        return {"allowed": False, "decision_class": "agent_review",
                "reason": "Review the evidence and continue within the existing scope; keep restricted actions blocked."}

    if declared:
        return {"allowed": True, "decision_class": declared.strip().lower(), "reason": "major_business_decision"}

    # Infer class cleanly for backwards-compatible callers providing genuine business/owner decisions.
    if any(p.search(combined) for p in _OWNER_OR_BUSINESS_DECISION_PATTERNS):
        return {"allowed": True, "decision_class": "major_business_decision", "reason": "major_business_decision"}

    return {"allowed": False, "decision_class": "agent_review",
            "reason": "No owner-only action or major business decision established; retain for automated review."}


def is_technical_question(text):
    """Return True when a free-form worker question is a technical/runtime fault dump."""
    if not isinstance(text, str) or not text.strip():
        return False
    for pattern in _TECHNICAL_ESCALATION_PATTERNS:
        if pattern.search(text):
            return True
    return False


def validate_major_decision_escalation(details):
    """Raise TaskError if a proposed human escalation is a technical/non-decision fault."""
    verdict = classify_escalation(details)
    if not verdict["allowed"]:
        from runtime import TaskError
        raise TaskError(verdict["reason"])
    return verdict
