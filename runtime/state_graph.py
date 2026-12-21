"""Formal Hewitt unified state-transition graph, deadlock verifier, and live ledger auditor.

Models every coupled state machine in Hewitt:
  1. Business item lifecycle (`items.state`)
  2. Provider execution & capacity (`attempts`, `provider_slots`, `provider_intents`)
  3. Recovery dispatch (`dsh_recovery_dispatch`)
  4. Advanced supervision (`supervisor_handoffs`, `investigations`)
  5. SAMPLE/YonCode original flow (`supervisor_flow`, `wake_journal`)
  6. Host infrastructure (`maintenance_barrier`, `terminal_spool`)

Legal resting states are strictly limited to:
  - TERMINAL: completed / superseded / withdrawn / released / resolved / stale / cancelled / recorded / quarantined
  - MONITORED_WAIT: explicit user pause, valid non-cyclic dependency wait with live producer,
                    future scheduled `wake_at`, or monitored external event
  - MAJOR_BUSINESS_DECISION: `supervisor_handoff:needs_human` reached ONLY via
                    `requires_major_business_decision=True` edges (never technical faults).
"""
from collections import defaultdict
from dataclasses import dataclass
import json
import time

from human_decision_gate import classify_escalation
from process_identity import host_boot_time, observe_process, process_exited


@dataclass(frozen=True)
class StateNode:
    id: str
    layer: str
    kind: str  # "active" | "terminal" | "monitored_wait" | "major_business_decision" | "legacy"
    description: str


@dataclass(frozen=True)
class TransitionEdge:
    src: str
    dst: str
    trigger: str
    automated: bool = True
    requires_major_business_decision: bool = False
    is_legacy_cutover: bool = False
    preserves_unknown_write_safety: bool = True


LEGAL_RESTING_KINDS = frozenset(("terminal", "monitored_wait", "major_business_decision"))


def build_hewitt_state_graph():
    """Return `(nodes_dict, edges_list)` for the deadlock-free Hewitt state machine."""
    nodes = [
        # --- Layer 1: items.state ---
        StateNode("item:pending", "items", "active", "Executable or queued business item"),
        StateNode("item:running", "items", "active", "Claimed with live lease"),
        StateNode("item:running_stale", "items", "legacy", "Running item with expired or NULL lease"),
        StateNode("item:needs_verification_uninvoked", "items", "active", "Pre-attempt abort proven never invoked"),
        StateNode("item:needs_verification_unknown", "items", "active", "Returned/interrupted attempt awaiting read-only verification"),
        StateNode("item:needs_verification_obsolete", "items", "legacy", "Superseded version holding logical-step verification lock"),
        StateNode("item:investigating", "items", "active", "Structured reflection / failure frontier investigation"),
        StateNode("item:waiting_monitored", "items", "monitored_wait", "Waiting on future wake_at, live non-cyclic dep, or monitored event"),
        StateNode("item:waiting_stale_producer", "items", "legacy", "Waiting on completed/superseded/cyclic producer"),
        StateNode("item:blocked_recoverable", "items", "active", "Blocked by recoverable/technical hold awaiting supervision"),
        StateNode("item:blocked_goal_failure", "items", "terminal", "5-gate confirmed goal failure (no blind auto-wake)"),
        StateNode("item:paused", "items", "monitored_wait", "Explicitly paused by user"),
        StateNode("item:completed", "items", "terminal", "Independently verified business completion"),
        StateNode("item:superseded", "items", "terminal", "Replaced or explicitly withdrawn"),

        # --- Layer 2: provider_slots & provider_intents ---
        StateNode("slot:reserved", "capacity", "active", "Pre-attempt capacity reservation"),
        StateNode("slot:starting", "capacity", "active", "Invoke committed, spawning worker"),
        StateNode("slot:running", "capacity", "active", "Live OS executor holding capacity"),
        StateNode("slot:unknown", "capacity", "active", "Uncertain slot awaiting OS exit / boot-time / terminal reconciliation"),
        StateNode("slot:legacy_orphaned", "capacity", "legacy", "Dead-PID / pre-boot / historical / conflict slot leak"),
        StateNode("slot:released", "capacity", "terminal", "Capacity released"),

        StateNode("intent:queued", "intents", "active", "Queued one-shot execution intent"),
        StateNode("intent:claiming", "intents", "active", "Intra-tx claiming one-shot intent"),
        StateNode("intent:claimed", "intents", "terminal", "Consumed one-shot intent"),
        StateNode("intent:stale_or_expired", "intents", "legacy", "Expired, mismatched, or obsolete queued intent"),
        StateNode("intent:cancelled", "intents", "terminal", "Retired or cancelled one-shot intent"),

        # --- Layer 3: dsh_recovery_dispatch ---
        StateNode("recovery:queued", "recovery_dispatch", "active", "Queued exact recovery/verify/continue request"),
        StateNode("recovery:queued_stale", "recovery_dispatch", "legacy", "Queued recovery on paused/obsolete/drifted item"),
        StateNode("recovery:claimed", "recovery_dispatch", "terminal", "Claimed recovery generation"),
        StateNode("recovery:rejected", "recovery_dispatch", "active", "Rejected recovery (replaceable on cleared conditions)"),

        # --- Layer 4: supervisor_handoffs ---
        StateNode("handoff:queued", "supervisor", "active", "Queued for automated supervisor"),
        StateNode("handoff:claimed", "supervisor", "active", "Claimed by live supervisor turn"),
        StateNode("handoff:waiting", "supervisor", "active", "Awaiting backoff cooldown, new evidence, or idle readback"),
        StateNode("handoff:waiting_legacy_hold", "supervisor", "legacy", "Legacy _host_retry_gate or missed workspace_verdict wait"),
        StateNode("handoff:unknown", "supervisor", "active", "Supervisor lease expired; reconciling terminal/OS exit"),
        StateNode("handoff:unknown_legacy", "supervisor", "legacy", "Dead/pre-boot/unstarted unknown supervisor handoff"),
        StateNode("handoff:needs_human_technical_legacy", "supervisor", "legacy", "Legacy technical fault falsely pushed to human"),
        StateNode("handoff:needs_human", "supervisor", "major_business_decision", "Genuine major business decision awaiting user"),
        StateNode("handoff:resolved", "supervisor", "terminal", "Supervision resolved"),
        StateNode("handoff:stale", "supervisor", "terminal", "Supervision retired/adopted"),

        # --- Layer 5: supervisor_flow & wake_journal ---
        StateNode("flow:queued_screen", "original_flow", "active", "Queued for YonCode first-line screening"),
        StateNode("flow:queued_verify", "original_flow", "active", "Queued for read-only independent verification"),
        StateNode("flow:queued_review", "original_flow", "active", "Queued for second-line YonCode review / acceptance"),
        StateNode("flow:queued_continue", "original_flow", "active", "Queued for verified safe continuation"),
        StateNode("flow:active", "original_flow", "active", "Active review/probe session with deadline"),
        StateNode("flow:wait_monitored", "original_flow", "monitored_wait", "Validated acyclic dependency wait"),
        StateNode("flow:incident_legacy", "original_flow", "legacy", "Legacy 3-failure incident sink"),
        StateNode("flow:astra_legacy", "original_flow", "legacy", "Legacy unstarted Astra order"),

        StateNode("wake:technical_wait", "wake_journal", "active", "Technical interruption awaiting host health / bounded recovery"),
        StateNode("wake:legacy_poison", "wake_journal", "legacy", "Legacy failed/held/rejected-closed/pre-boot uncertain wake"),
        StateNode("wake:delivered", "wake_journal", "terminal", "Delivered wake receipt"),
        StateNode("wake:released", "wake_journal", "terminal", "Released/migrated wake record"),

        # --- Layer 6: Host infrastructure ---
        StateNode("barrier:open", "infra", "terminal", "Admissions open"),
        StateNode("barrier:requested", "infra", "active", "Live owner draining for cutover"),
        StateNode("barrier:orphaned_dead_owner", "infra", "legacy", "Drain/cutover barrier held by dead PID"),
        StateNode("spool:pending", "infra", "active", "Pending terminal return spool file"),
        StateNode("spool:recorded", "infra", "terminal", "Ingested terminal return"),
        StateNode("spool:review", "infra", "terminal", "Ingested requiring verification review"),
        StateNode("spool:quarantined", "infra", "terminal", "Corrupt/permanently-rejected spool file quarantined"),
    ]

    edges = [
        # --- Layer 1: items.state ---
        TransitionEdge("item:pending", "item:running", "claim_work / normal_claim / one_shot_claim"),
        TransitionEdge("item:pending", "item:paused", "pause_task"),
        TransitionEdge("item:pending", "item:superseded", "replan_supersede"),
        TransitionEdge("item:paused", "item:pending", "resume_task", automated=False),

        TransitionEdge("item:running", "item:completed", "complete / import_run (independently verified)"),
        TransitionEdge("item:running", "item:needs_verification_unknown", "abandon / terminal_ingest / lease_expired"),
        TransitionEdge("item:running", "item:needs_verification_uninvoked", "cancel_prelaunch / memory_admission_deferred"),
        TransitionEdge("item:running", "item:investigating", "defer(investigating=True | stalled)"),
        TransitionEdge("item:running", "item:waiting_monitored", "defer(wake_at | monitored wait_for)"),
        TransitionEdge("item:running", "item:blocked_recoverable", "defer(blocked=True)"),
        TransitionEdge("item:running", "item:pending", "defer(continue)"),
        TransitionEdge("item:running", "item:running_stale", "owner_crash_or_lease_expiry"),

        TransitionEdge("item:running_stale", "item:needs_verification_unknown", "expire_leases / state_cutover(C2)", is_legacy_cutover=True),
        TransitionEdge("item:needs_verification_uninvoked", "item:pending", "recover_item(requeued_prelaunch_never_invoked) / schedule_memory_retry / state_cutover(C3)"),
        TransitionEdge("item:needs_verification_uninvoked", "item:superseded", "recover_item(obsolete)"),

        TransitionEdge("item:needs_verification_unknown", "item:completed", "recover_item(verified+terminal) / apply_supervision_decision(verified) / yoncode_verdict(verified)"),
        TransitionEdge("item:needs_verification_unknown", "item:pending", "recover_item(not_started|continue) / apply_supervision_decision(retry+readback) / recovery_dispatch(continue)"),
        TransitionEdge("item:needs_verification_unknown", "item:investigating", "recover_item(investigating) / failure_receipt"),
        TransitionEdge("item:needs_verification_unknown", "item:waiting_monitored", "recover_item(wait) / yoncode_verdict(acyclic wait)"),
        TransitionEdge("item:needs_verification_unknown", "item:blocked_recoverable", "recover_item(blocked_not_started)"),
        TransitionEdge("item:needs_verification_unknown", "item:superseded", "recover_item(obsolete_no_effect)"),

        TransitionEdge("item:needs_verification_obsolete", "item:completed", "apply_supervision_decision(verified on obsolete)", is_legacy_cutover=True),
        TransitionEdge("item:needs_verification_obsolete", "item:superseded", "apply_supervision_decision(retry+readback on obsolete) / state_cutover(C3)", is_legacy_cutover=True),

        TransitionEdge("item:investigating", "item:pending", "resolve_investigation(redispatch) / apply_supervision_decision(retry)"),
        TransitionEdge("item:investigating", "item:completed", "apply_supervision_decision(verified)"),
        TransitionEdge("item:investigating", "item:blocked_recoverable", "resolve_investigation(execution_stop) / apply_supervision_decision(stop)"),
        TransitionEdge("item:investigating", "item:blocked_goal_failure", "resolve_investigation(goal_failure 5-gates)"),
        TransitionEdge("item:investigating", "item:superseded", "replan_supersede (closes open investigation)"),

        TransitionEdge("item:waiting_monitored", "item:pending", "scheduler_tick(wake_at) / ingest_event / wake_dependency"),
        TransitionEdge("item:waiting_monitored", "item:superseded", "withdraw_waiting_item / replan_supersede"),
        TransitionEdge("item:waiting_stale_producer", "item:pending", "tick_stale_dependency_wake / state_cutover(C8)", is_legacy_cutover=True),

        TransitionEdge("item:blocked_recoverable", "item:pending", "scheduler_tick / ingest_event / supervisor_reassess / wake_item"),
        TransitionEdge("item:blocked_recoverable", "item:superseded", "replan_supersede"),

        # --- Layer 2: capacity & intents ---
        TransitionEdge("slot:reserved", "slot:starting", "attempt_start"),
        TransitionEdge("slot:reserved", "slot:released", "cancel_unstarted / reconcile_unbound / state_cutover(C4)"),
        TransitionEdge("slot:starting", "slot:running", "observe_spawn"),
        TransitionEdge("slot:starting", "slot:unknown", "crash_before_spawn_record / attempt_unknown"),
        TransitionEdge("slot:starting", "slot:released", "reconcile_attempt(not_started|terminal) / reconcile_local_exit(spawner_dead|pre_boot)"),
        TransitionEdge("slot:running", "slot:released", "attempt_finish / reconcile_attempt / reconcile_local_exit"),
        TransitionEdge("slot:running", "slot:unknown", "worker_crash_or_lease_expiry"),
        TransitionEdge("slot:unknown", "slot:released", "reconcile_attempt / reconcile_local_exit(os_exit|spawner_dead|pre_boot) / state_cutover(C4)"),
        TransitionEdge("slot:legacy_orphaned", "slot:released", "state_cutover(C4: completed|superseded_gen|pre_boot|exited)", is_legacy_cutover=True),

        TransitionEdge("intent:queued", "intent:claiming", "claim_exact_one_shot"),
        TransitionEdge("intent:queued", "intent:cancelled", "cancel_provider_intent / retire_stale_intents"),
        TransitionEdge("intent:claiming", "intent:claimed", "claim_commit"),
        TransitionEdge("intent:claiming", "intent:queued", "claim_rollback"),
        TransitionEdge("intent:stale_or_expired", "intent:cancelled", "retire_stale_intents / state_cutover(C5)", is_legacy_cutover=True),

        # --- Layer 3: dsh_recovery_dispatch ---
        TransitionEdge("recovery:queued", "recovery:claimed", "claim_requested / _commit_recovery_claim"),
        TransitionEdge("recovery:queued", "recovery:rejected", "reject_request / retire_stale_recovery_dispatches"),
        TransitionEdge("recovery:queued_stale", "recovery:rejected", "retire_stale_recovery_dispatches / state_cutover(C6)", is_legacy_cutover=True),
        TransitionEdge("recovery:rejected", "recovery:queued", "enqueue(replace_request_id) on cleared condition"),
        TransitionEdge("recovery:rejected", "item:needs_verification_unknown", "re_enter_flow_or_supervisor_review"),

        # --- Layer 4: supervisor_handoffs ---
        TransitionEdge("handoff:queued", "handoff:claimed", "claim_supervision / _claim_exact_return_review"),
        TransitionEdge("handoff:queued", "handoff:resolved", "auto_resolve(terminal_or_executable_or_items_exist)"),
        TransitionEdge("handoff:queued", "handoff:stale", "adopt_supervision / newer_handoff"),

        TransitionEdge("handoff:claimed", "handoff:resolved", "apply_supervision_decision(verified|retry|route|decompose|stop)"),
        TransitionEdge("handoff:claimed", "handoff:waiting", "finish_supervision(need_help) / technical_downgrade"),
        TransitionEdge("handoff:claimed", "handoff:needs_human", "finish_supervision(need_human_action + major_business_decision)", requires_major_business_decision=True),
        TransitionEdge("handoff:claimed", "handoff:unknown", "lease_expired_unconfirmed_exit"),
        TransitionEdge("handoff:claimed", "handoff:stale", "mid_run_identity_drift_retire"),

        TransitionEdge("handoff:waiting", "handoff:claimed", "supervision_wake(timer|evidence|idle_batch|binding_change)"),
        TransitionEdge("handoff:waiting", "handoff:resolved", "auto_resolve(item_terminal_or_executable)"),
        TransitionEdge("handoff:waiting", "handoff:stale", "adopt_supervision / superseded_identity"),

        TransitionEdge("handoff:waiting_legacy_hold", "handoff:waiting", "state_cutover(C7: clear stale _host_retry_gate / missed wait)", is_legacy_cutover=True),
        TransitionEdge("handoff:unknown", "handoff:waiting", "reconcile_supervision_provider(terminal|os_exit|pre_boot)"),
        TransitionEdge("handoff:unknown", "handoff:stale", "reconcile_supervision(superseded_identity + unstarted_or_exited)"),
        TransitionEdge("handoff:unknown", "handoff:resolved", "reconcile_supervision(item_terminal)"),
        TransitionEdge("handoff:unknown_legacy", "handoff:waiting", "state_cutover(C7: unstarted|exited|pre_boot)", is_legacy_cutover=True),
        TransitionEdge("handoff:unknown_legacy", "handoff:stale", "state_cutover(C7: superseded_identity)", is_legacy_cutover=True),

        TransitionEdge("handoff:needs_human_technical_legacy", "handoff:queued", "state_cutover(C7: reclaim_technical_human)", is_legacy_cutover=True),
        TransitionEdge("handoff:needs_human", "handoff:queued", "answer_supervision(direct=None)", automated=False),
        TransitionEdge("handoff:needs_human", "handoff:resolved", "answer_supervision(direct=queue_hud_command) / item_completed"),

        # --- Layer 5: supervisor_flow & wake_journal ---
        TransitionEdge("flow:queued_screen", "flow:queued_continue", "yoncode_screened(continue)"),
        TransitionEdge("flow:queued_screen", "flow:queued_verify", "yoncode_screened(verify)"),
        TransitionEdge("flow:queued_screen", "flow:queued_review", "yoncode_screened(escalate|acceptance) / screen_failed(3x)"),
        TransitionEdge("flow:queued_screen", "flow:wait_monitored", "yoncode_screened(acyclic wait)"),

        TransitionEdge("flow:queued_verify", "flow:active", "Flow.start_probe(verify)"),
        TransitionEdge("flow:queued_review", "flow:active", "Flow.start_probe(review|acceptance)"),
        TransitionEdge("flow:queued_continue", "recovery:queued", "Flow.resume -> screen_dispatch(continue)"),
        TransitionEdge("flow:queued_continue", "flow:queued_verify", "Flow.resume fallback"),

        TransitionEdge("flow:active", "item:completed", "review_turn -> toolkit(verified)"),
        TransitionEdge("flow:active", "item:pending", "review_turn -> toolkit(retry|continue)"),
        TransitionEdge("flow:active", "flow:queued_review", "answer_order(verify->review | bounded backoff retry)"),
        TransitionEdge("flow:active", "flow:queued_verify", "answer_order(verify) / review_result(timeout_with_null_result)"),
        TransitionEdge("flow:active", "flow:wait_monitored", "answer_order(validated acyclic dependency)"),
        TransitionEdge("flow:active", "handoff:needs_human", "human_decision(major_business_decision)", requires_major_business_decision=True),

        TransitionEdge("flow:wait_monitored", "flow:queued_verify", "dependency_completed_or_changed"),
        TransitionEdge("flow:incident_legacy", "flow:queued_review", "decide(cutover legacy incident after cooldown/evidence)", is_legacy_cutover=True),
        TransitionEdge("flow:astra_legacy", "flow:queued_review", "decide(cutover legacy astra)", is_legacy_cutover=True),
        TransitionEdge("flow:astra_legacy", "flow:queued_verify", "decide(cutover legacy PLAN-only astra)", is_legacy_cutover=True),

        TransitionEdge("wake:technical_wait", "recovery:queued", "technical_returns.recover(host_healthy_or_cooldown)"),
        TransitionEdge("wake:technical_wait", "wake:released", "technical_returns.recover(superseded|completed)"),
        TransitionEdge("wake:legacy_poison", "wake:released", "state_cutover(C9: retire failed/held/rejected-closed/pre-boot wake)", is_legacy_cutover=True),

        # --- Layer 6: Host infrastructure ---
        TransitionEdge("barrier:requested", "barrier:open", "abort / cutover_complete"),
        TransitionEdge("barrier:orphaned_dead_owner", "barrier:open", "MaintenanceBarrier.recover_dead_owner / state_cutover(C10)", is_legacy_cutover=True),
        TransitionEdge("spool:pending", "spool:recorded", "TerminalReconciler(committed)"),
        TransitionEdge("spool:pending", "spool:review", "TerminalReconciler(needs_review)"),
        TransitionEdge("spool:pending", "spool:quarantined", "ReceiptSpool.quarantine(corrupt/permanently-rejected)"),
    ]

    node_map = {n.id: n for n in nodes}
    for e in edges:
        if e.src not in node_map or e.dst not in node_map:
            raise ValueError(f"Unknown state node in edge {e}")
    return node_map, edges


def _tarjan_scc(node_ids, adj):
    index = 0
    stack = []
    on_stack = set()
    indices = {}
    lowlink = {}
    sccs = []

    def strongconnect(v):
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for v in node_ids:
        if v not in indices:
            strongconnect(v)
    return sccs


def analyze_state_graph(nodes=None, edges=None):
    """Formally prove deadlock-freedom, legacy cutover coverage, and human-gate purity.

    Checks:
      1. Every non-resting node (`active` or `legacy`) has at least one automated
         directed path to a LEGAL_RESTING_KIND node (`terminal`, `monitored_wait`,
         or `major_business_decision`).
      2. ZERO non-resting sink nodes (out-degree 0).
      3. ZERO trap SCCs (multi-node cycles with no automated exit toward a legal resting state).
      4. Every edge entering a `major_business_decision` node has
         `requires_major_business_decision=True` and never originates from a `legacy`
         or technical-fault node.
      5. Every `legacy` node has at least one `is_legacy_cutover=True` outgoing edge.
    """
    if nodes is None or edges is None:
        nodes, edges = build_hewitt_state_graph()

    adj_auto = defaultdict(list)
    rev_auto = defaultdict(list)
    out_edges = defaultdict(list)
    for e in edges:
        out_edges[e.src].append(e)
        if e.automated:
            adj_auto[e.src].append(e.dst)
            rev_auto[e.dst].append(e.src)

    # Reverse BFS from legal resting states over automated edges.
    resting = {nid for nid, n in nodes.items() if n.kind in LEGAL_RESTING_KINDS}
    reachable_to_rest = set(resting)
    queue = list(resting)
    while queue:
        cur = queue.pop()
        for prev in rev_auto.get(cur, ()):
            if prev not in reachable_to_rest:
                reachable_to_rest.add(prev)
                queue.append(prev)

    unreachable = sorted(nid for nid in nodes if nid not in reachable_to_rest)
    sinks = sorted(
        nid for nid, n in nodes.items()
        if n.kind not in LEGAL_RESTING_KINDS and not adj_auto.get(nid)
    )

    # Trap SCCs: SCC containing non-resting nodes whose automated edges all stay inside the SCC.
    sccs = _tarjan_scc(list(nodes), adj_auto)
    trap_sccs = []
    for comp in sccs:
        comp_set = set(comp)
        if any(nodes[nid].kind in LEGAL_RESTING_KINDS for nid in comp):
            continue
        has_exit = any(
            dst not in comp_set
            for nid in comp
            for dst in adj_auto.get(nid, ())
        )
        if not has_exit:
            trap_sccs.append(sorted(comp))

    # Human-gate purity check.
    illegal_human_edges = []
    for e in edges:
        if nodes[e.dst].kind == "major_business_decision":
            if not e.requires_major_business_decision or nodes[e.src].kind == "legacy":
                illegal_human_edges.append(f"{e.src} -[{e.trigger}]-> {e.dst}")

    # Legacy cutover coverage check.
    uncovered_legacy = sorted(
        nid for nid, n in nodes.items()
        if n.kind == "legacy" and not any(e.is_legacy_cutover for e in out_edges.get(nid, ()))
    )

    deadlock_free = not (unreachable or sinks or trap_sccs or illegal_human_edges or uncovered_legacy)
    return {
        "deadlock_free": deadlock_free,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "resting_nodes": sorted(resting),
        "unreachable_from_resting": unreachable,
        "non_resting_sinks": sinks,
        "trap_sccs": trap_sccs,
        "illegal_human_edges": illegal_human_edges,
        "uncovered_legacy_nodes": uncovered_legacy,
    }


def _has_table(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def proven_uninvoked_for_cutover(con, row):
    """This migration may only requeue a positive prelaunch proof, never a missing receipt.

    A later generation can hide a prior unknown effect even without a trace. The
    normal recovery/readback path, not a bulk migration, must adjudicate it.
    """
    if (row["attempt"] != 1 or row["paused"] or row["checkpoint"] not in (None, "{}")
            or not all(_has_table(con, table) for table in ("attempts", "provider_slots"))):
        return None
    ident, generation = row["id"], row["attempt"]
    if (con.execute("SELECT 1 FROM attempts WHERE item_id=? LIMIT 1", (ident,)).fetchone()
            or con.execute("""SELECT 1 FROM provider_slots WHERE item_id=?
                              AND request_id IS NOT NULL LIMIT 1""", (ident,)).fetchone()
            or con.execute("""SELECT 1 FROM events WHERE task_id=? AND item_id=?
                              AND action IN ('checkpoint','outcome_unknown','attempt_evidence_recorded',
                                             'terminal_return_review_required','failure_receipt_recorded')
                              LIMIT 1""", (row["task_id"], ident)).fetchone()
            or (_has_table(con, "conductor_direct_runs")
                and con.execute("""SELECT 1 FROM conductor_direct_runs WHERE item_id=?
                                   AND (invoked=1 OR request_id IS NOT NULL) LIMIT 1""", (ident,)).fetchone())):
        return None
    if _has_table(con, "provider_managed_prelaunch"):
        managed = con.execute("""SELECT route FROM provider_managed_prelaunch
                                 WHERE item_id=? AND generation=?""", (ident, generation)).fetchone()
        if managed is not None:
            # Even a proven non-invoked recovery may be for an older uncertain write.
            return "managed_prelaunch" if managed["route"] in ("normal", "one_shot") else None
    if con.execute("""SELECT 1 FROM provider_slots WHERE item_id=? AND generation=?
                      AND request_id IS NULL AND state='released'
                      AND CASE WHEN json_valid(terminal_detail)
                               THEN json_extract(terminal_detail,'$.status')='not_started'
                               ELSE 0 END LIMIT 1""", (ident, generation)).fetchone():
        return "recorded_not_started"
    return None


def audit_ledger_deadlocks(con, *, wake_con=None, now=None, boot_time=None):
    """Audit a real SQLite ledger (and optional wake journal) for stuck/legacy deadlock states."""
    now = time.time() if now is None else float(now)
    boot = host_boot_time() if boot_time is None else boot_time
    findings = []

    # 1. Stale or NULL-lease running items
    for r in con.execute(
        "SELECT id, task_id, key, attempt, lease_until FROM items "
        "WHERE state='running' AND (lease_until IS NULL OR lease_until <= ?)",
        (now,),
    ):
        findings.append({
            "class": "C2_stale_running",
            "table": "items",
            "id": r["id"],
            "task_id": r["task_id"],
            "detail": f"running with expired/NULL lease (attempt={r['attempt']})",
            "cutover": "expire_to_needs_verification",
        })

    # 2. Separate recoverable prelaunch failures from protected unknown effects.
    has_attempts = _has_table(con, "attempts")
    has_slots = _has_table(con, "provider_slots")
    has_exec_id = _has_table(con, "provider_execution_identity")
    if has_attempts:
        for r in con.execute("""SELECT i.id,i.task_id,i.key,i.attempt,i.checkpoint,t.paused
                                FROM items i JOIN tasks t ON t.id=i.task_id
                                WHERE i.state='needs_verification'"""):
            proof = proven_uninvoked_for_cutover(con, r)
            if proof:
                findings.append({
                    "class": "C3_prelaunch_uninvoked_verification",
                    "table": "items",
                    "id": r["id"],
                    "task_id": r["task_id"],
                    "detail": f"{proof} at gen={r['attempt']}; no prior operation evidence",
                    "cutover": "requeue_to_pending_or_superseded",
                })

    # 3. Orphaned / dead / pre-boot / historical provider_slots
    if has_slots:
        for s in con.execute("SELECT * FROM provider_slots WHERE state<>'released'"):
            item = con.execute("SELECT state, attempt, claim_token, lease_until FROM items WHERE id=?", (s["item_id"],)).fetchone()
            reason = None
            if item is None or item["state"] in ("completed", "superseded"):
                reason = "item_terminal"
            elif item["attempt"] > s["generation"]:
                reason = "superseded_generation"
            elif boot is not None and s["reserved_at"] < boot - 5 and not (item["claim_token"] and (item["lease_until"] or 0) > now):
                reason = "predates_host_boot"
            elif has_exec_id and s["request_id"]:
                ei = con.execute("SELECT * FROM provider_execution_identity WHERE request_id=?", (s["request_id"],)).fetchone()
                if ei and ei["process_identity"] and ei["process_id"] and process_exited(ei["process_identity"], ei["process_id"]):
                    reason = "os_process_exited"
            if reason:
                findings.append({
                    "class": "C4_orphaned_provider_slot",
                    "table": "provider_slots",
                    "id": f"{s['provider']}:{s['item_id']}:{s['generation']}",
                    "item_id": s["item_id"],
                    "detail": f"active slot state={s['state']} ({reason})",
                    "cutover": "release_slot_preserve_verification",
                })

    # 4. Stale/expired provider_intents
    if _has_table(con, "provider_intents"):
        has_iv = _has_table(con, "item_versions")
        for p in con.execute("SELECT * FROM provider_intents WHERE state IN ('queued','claiming')"):
            item = con.execute("SELECT state, attempt FROM items WHERE id=?", (p["item_id"],)).fetchone()
            obsolete = has_iv and con.execute(
                "SELECT 1 FROM item_versions WHERE item_id=? AND (obsolete=1 OR superseded_by IS NOT NULL)",
                (p["item_id"],),
            ).fetchone()
            reason = None
            if not item or item["state"] in ("completed", "superseded") or obsolete:
                reason = "original_terminal_or_obsolete"
            elif item["attempt"] != p["expected_generation"]:
                reason = "generation_changed"
            elif p["authorization_expires"] and p["authorization_expires"] <= now:
                reason = "authorization_expired"
            if reason:
                findings.append({
                    "class": "C5_stale_provider_intent",
                    "table": "provider_intents",
                    "id": p["id"],
                    "item_id": p["item_id"],
                    "detail": f"intent state={p['state']} ({reason})",
                    "cutover": "cancel_intent",
                })

    # 5. Stale queued dsh_recovery_dispatch
    if _has_table(con, "dsh_recovery_dispatch"):
        has_iv = _has_table(con, "item_versions")
        for d in con.execute("SELECT * FROM dsh_recovery_dispatch WHERE state='queued'"):
            item = con.execute("SELECT state, attempt FROM items WHERE id=?", (d["item_id"],)).fetchone()
            obsolete = has_iv and con.execute(
                "SELECT 1 FROM item_versions WHERE item_id=? AND (obsolete=1 OR superseded_by IS NOT NULL)",
                (d["item_id"],),
            ).fetchone()
            if not item or item["state"] != "needs_verification" or item["attempt"] != d["expected_attempt"] or obsolete:
                findings.append({
                    "class": "C6_stale_recovery_dispatch",
                    "table": "dsh_recovery_dispatch",
                    "id": d["id"],
                    "item_id": d["item_id"],
                    "detail": f"queued recovery for stale state={item['state'] if item else 'missing'}",
                    "cutover": "reject_stale_recovery",
                })

    # 6. Stuck / legacy supervisor_handoffs
    if _has_table(con, "supervisor_handoffs"):
        for h in con.execute("SELECT * FROM supervisor_handoffs WHERE state NOT IN ('resolved','stale')"):
            details = {}
            try:
                details = json.loads(h["details"] or "{}")
            except (TypeError, ValueError):
                pass
            item = con.execute("SELECT state, attempt FROM items WHERE id=?", (h["item_id"],)).fetchone() if h["item_id"] else None
            if item and item["state"] in ("completed", "superseded"):
                findings.append({
                    "class": "C7_terminal_item_open_handoff",
                    "table": "supervisor_handoffs",
                    "id": h["id"],
                    "item_id": h["item_id"],
                    "detail": f"handoff state={h['state']} on {item['state']} item",
                    "cutover": "resolve_handoff",
                })
                continue
            if h["item_id"] is None and con.execute(
                "SELECT 1 FROM items WHERE task_id=? AND state<>'superseded' LIMIT 1", (h["task_id"],)
            ).fetchone():
                findings.append({
                    "class": "C7_stale_empty_decomposition",
                    "table": "supervisor_handoffs",
                    "id": h["id"],
                    "task_id": h["task_id"],
                    "detail": "task-level decomposition handoff but task already has items",
                    "cutover": "resolve_handoff",
                })
                continue
            if h["state"] == "unknown" and (
                not h["provider_started"]
                or (boot is not None and (h["updated"] or 0) < boot - 5)
                or (item and item["attempt"] != h["generation"])
            ):
                findings.append({
                    "class": "C7_stuck_unknown_handoff",
                    "table": "supervisor_handoffs",
                    "id": h["id"],
                    "item_id": h["item_id"],
                    "detail": f"unknown handoff started={h['provider_started']} terminal={h['provider_terminal']}",
                    "cutover": "recover_or_retire_unknown_handoff",
                })
            elif h["state"] == "waiting" and details.get("_host_retry_gate") == "unchanged" and h["retry_at"] is None:
                findings.append({
                    "class": "C7_permanent_waiting_gate",
                    "table": "supervisor_handoffs",
                    "id": h["id"],
                    "item_id": h["item_id"],
                    "detail": "waiting handoff locked on _host_retry_gate=unchanged with retry_at=NULL",
                    "cutover": "schedule_bounded_recheck",
                })
            elif h["state"] == "needs_human":
                verdict = classify_escalation(details)
                if not verdict["allowed"]:
                    findings.append({
                        "class": "C7_technical_human_escalation",
                        "table": "supervisor_handoffs",
                        "id": h["id"],
                        "item_id": h["item_id"],
                        "detail": verdict["reason"],
                        "cutover": "reclaim_to_agent_supervision",
                    })

    # 7. Stale waiting items on completed/superseded yoncode-followup producer + superseded deps
    if _has_table(con, "item_waits"):
        for w in con.execute(
            "SELECT i.id, i.task_id, w.wait_for FROM items i JOIN item_waits w ON w.item_id=i.id "
            "WHERE i.state='waiting' AND w.wait_for LIKE 'yoncode-followup:%'"
        ):
            prod_id = w["wait_for"].split(":", 1)[1]
            prod = con.execute("SELECT state FROM items WHERE id=?", (prod_id,)).fetchone()
            if prod is None or prod["state"] in ("completed", "superseded"):
                findings.append({
                    "class": "C8_stale_followup_wait",
                    "table": "item_waits",
                    "id": w["id"],
                    "task_id": w["task_id"],
                    "detail": f"waiting on {prod_id[:8]} which is {prod['state'] if prod else 'missing'}",
                    "cutover": "wake_waiting_item",
                })

    if _has_table(con, "investigations"):
        for inv in con.execute(
            "SELECT v.id, v.item_id, i.state FROM investigations v JOIN items i ON i.id=v.item_id "
            "WHERE v.status='open' AND i.state IN ('completed','superseded')"
        ):
            findings.append({
                "class": "C8_orphaned_open_investigation",
                "table": "investigations",
                "id": inv["id"],
                "item_id": inv["item_id"],
                "detail": f"open investigation on {inv['state']} item",
                "cutover": "close_investigation",
            })

    # 8. Legacy supervisor_flow phase='incident' heads
    if _has_table(con, "events"):
        for row in con.execute("""
            WITH latest AS (
                SELECT item_id, max(seq) seq FROM events WHERE action='supervisor_flow' GROUP BY item_id
            )
            SELECT e.seq, e.task_id, e.item_id, e.data, i.state
            FROM latest l JOIN events e ON e.seq=l.seq JOIN items i ON i.id=e.item_id
            WHERE i.state NOT IN ('completed','superseded')
              AND json_extract(e.data,'$.phase')='incident'
        """):
            findings.append({
                "class": "C9_legacy_flow_incident",
                "table": "events",
                "id": str(row["seq"]),
                "item_id": row["item_id"],
                "task_id": row["task_id"],
                "detail": "supervisor_flow parked in legacy phase=incident sink",
                "cutover": "reopen_to_queued_review",
            })

    # 9. Optional wake_journal audit
    if wake_con is not None and _has_table(wake_con, "wake_journal"):
        for w in wake_con.execute(
            "SELECT id, item_id, status, mode, updated_at, detail FROM wake_journal "
            "WHERE status IN ('held','failed','technical_closed','uncertain')"
        ):
            stale_uncertain = w["status"] == "uncertain" and boot is not None and (w["updated_at"] or 0) < boot - 5
            rejected_closed = w["status"] == "technical_closed" and str(w["detail"] or "").startswith("rejected:")
            if w["status"] in ("held", "failed") or stale_uncertain or rejected_closed:
                findings.append({
                    "class": "C9_legacy_wake_poison",
                    "table": "wake_journal",
                    "id": str(w["id"]),
                    "item_id": w["item_id"],
                    "detail": f"wake_journal status={w['status']} mode={w['mode']} detail={w['detail']}",
                    "cutover": "release_wake_entry",
                })

    return {
        "deadlock_count": len(findings),
        "findings": findings,
        "observed_at": now,
    }
