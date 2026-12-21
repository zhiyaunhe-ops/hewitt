"""Supervisor transport proof and *inspection* deadlines, never business retries."""
import math


def confirmed_no_launch(run, *, started=False, receipt=None, artifact_dir=None):
    """Require an affirmative no-child result, never infer one from a missing PID.

    The caller binds the host's request, provider and artifact path. Old process
    transports wrote status + error + finished_at on Popen failure. A contradictory
    start/session/exit observation defeats that receipt, including process_id=0.
    """
    if not isinstance(run, dict) or started or run.get("status") != "not_started":
        return False
    # Never use a transplanted receipt, even if its request and provider match.
    expected = (receipt or {}).get("artifact_dir") or artifact_dir
    if "artifact_dir" in run and (not expected or run["artifact_dir"] != str(expected)):
        return False
    for evidence in (receipt or {}, run):
        if any(evidence.get(k) is not None for k in (
                "process_id", "provider_session_id", "returncode", "process_exited")):
            return False
        if any(evidence.get(k, False) is not False for k in ("launch_attempted", "process_created")):
            return False
    end = run.get("finished_at")
    return (type(end) in (int, float) and math.isfinite(end) and end > 0
            and isinstance(run.get("error"), str) and bool(run["error"].strip()))


def lease_check(job, now):
    """A missing transport observation is a diagnostic, not a release condition."""
    receipt = job["provider_receipt"]
    old = job["details"].get("_host_lease_check") or {}
    reason = ("exit_unconfirmed" if job["provider_started"] or receipt.get("process_id") else
              "launch_unconfirmed" if receipt.get("request_id") else "claim_without_provider_receipt")
    count = old.get("checks", 0) + 1
    return {
        "owner": "supervisor_host",
        "worker": job["worker"],
        "reason": reason,
        "checked_at": now,
        "checks": count,
        "next_check_at": now + min(60 * 2 ** min(count - 1, 3), 300),
        "next_action": ("Check the original host's exact claim and request. Await a confirmed "
                        "no-launch or exact process exit; do not replay or release the original."),
    }
