"""Independent advanced-model reviews driven by the existing DSH owner loop.

The supervisor owns a separate durable handoff, never the original execution
claim.  Providers return a typed recommendation; only the host applies it under
the handoff's generation/revision fence.  No YonCode capacity is reserved here.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
import uuid

from autonomy_policy import DELIVERY_RESPONSIBILITY, SUPERVISOR_RESPONSIBILITY, followup_details
from ledger_connections import dispatch_poll
from supervisor_providers import ProviderSelectionUnavailable, ProviderSelector
from supervisor_lease import confirmed_no_launch
from supervisor_state import DEFAULT_SUPERVISOR_CONCURRENCY, MAX_SUPERVISOR_CONCURRENCY


ACTIONS = frozenset(("verified", "retry", "route", "decompose", "need_help", "need_human_action"))
HUMAN_FIELDS = ("problem", "attempted_checks", "evidence", "why_agent_cannot_resolve",
                "human_action", "options", "recommendation", "resume_plan", "impact")


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonempty text")
    return value.strip()


def _nonempty(value):
    return isinstance(value, (str, list, dict)) and bool(value) and (not isinstance(value, str) or bool(value.strip()))


def decision_from_result(result, handoff_id):
    """Reject ambiguous output before any original task mutation is possible."""
    checkpoint = result.get("checkpoint") if isinstance(result, dict) else None
    decision = checkpoint.get("supervision") if isinstance(checkpoint, dict) else None
    if not isinstance(decision, dict):
        raise ValueError("The result requires checkpoint.supervision")
    if type(decision.get("version")) is not int or decision["version"] != 1:
        raise ValueError("supervision.version must be 1")
    if decision.get("handoff_id") != handoff_id:
        raise ValueError("The supervisor result belongs to another handoff")
    action = decision.get("action")
    if action not in ACTIONS:
        raise ValueError("Unsupported supervision action")
    note = _text(decision.get("note"), "supervision.note")
    details = decision.get("details", {})
    if not isinstance(details, dict):
        raise ValueError("supervision.details must be an object")
    evidence = decision.get("evidence")
    if evidence is not None and not isinstance(evidence, dict):
        raise ValueError("supervision.evidence must be an object")
    if action == "verified":
        if not isinstance(evidence, dict) or any(not _nonempty(evidence.get(k)) for k in ("source", "summary")):
            raise ValueError("verified requires observed evidence with source and summary")
        if "expected" not in evidence or "observed" not in evidence:
            raise ValueError("verified requires actual expected and observed values")
    if action == "need_human_action":
        missing = [key for key in HUMAN_FIELDS if not _nonempty(details.get(key))]
        if missing:
            raise ValueError("Human escalation lacks detailed rationale: " + ", ".join(missing))
        if not isinstance(details["attempted_checks"], list) or any(
                not isinstance(check, dict) or not _nonempty(check.get("check") or check.get("action"))
                or not _nonempty(check.get("result")) for check in details["attempted_checks"]):
            raise ValueError("Human escalation requires concrete attempted_checks with results")
        if not isinstance(details["options"], list) or any(not _nonempty(option) for option in details["options"]):
            raise ValueError("Human escalation requires concrete options")
        for key in ("why_agent_cannot_resolve", "human_action", "recommendation", "resume_plan", "impact"):
            _text(details[key], key)
    if action == "need_help":
        missing = [key for key in ("cause", "next_action", "evidence") if not _nonempty(details.get(key))]
        if missing:
            raise ValueError("Technical handoff lacks: " + ", ".join(missing))
        _text(details["cause"], "details.cause")
        _text(details["next_action"], "details.next_action")
    # Copy JSON data, rejecting NaN and nonserializable provider objects.
    normalized = {"version": 1, "handoff_id": handoff_id, "action": action,
                  "note": note, "details": details}
    if evidence is not None:
        normalized["evidence"] = evidence
    return json.loads(json.dumps(normalized, ensure_ascii=False, allow_nan=False))


def supervisor_context(claim):
    packet = claim["packet"]
    handoff_id = claim["handoff_id"]
    original = packet.get("original", {})
    task_id = packet.get("task_id") or original.get("task_id")
    instructions = (
        "You are the advanced supervisor for an already-authorized task. Inspect the detailed handoff, "
        "the original goal, current evidence and actual provider artifacts. Resolve technical blockers "
        "and review returned execution without asking the user to repeat authorization. Your synthetic "
        "review item is not an original business item: do not claim, release, complete, replan, create "
        "duplicates or directly edit any runtime database. Use tools for scoped technical repairs, inspection "
        "and verification within the original authorized scope and configured workspace. Return outer decision=continue and put exactly "
        "one typed host recommendation in checkpoint.supervision. The host alone applies task-state changes. "
        "The required object is {version:1,handoff_id:<this handoff ID>,action:<one allowed action>,"
        "note:<detailed reason>,details:<object>,evidence:<optional observed evidence>}. "
        "Allowed actions: verified, retry, route, decompose, need_help, need_human_action. "
        "verified requires evidence {source,summary,expected,observed} from actual business readback; "
        "a successful process exit or your own assertion is not business verification. retry requires "
        "top-level evidence and details.readback {source,summary,expected,observed}, plus "
        "details.previous_request_id,details.reason,details.next_action, documenting "
        "the exact previous execution and inspected effects. Never clear an unknown or live execution. "
        "If the original state is investigating, first read its failure receipt and reflection packet. "
        "A retry additionally requires details.reflection with evidence_analysis,root_cause_assessment,"
        "knowledge_plan_or_findings,plan_adjustment; details.adjusted_plan and a novel "
        "details.next_hypothesis. Explain how the new path differs from the ruled-out dead ends. "
        "The host invokes the installation's existing reflection and novelty checks atomically; "
        "do not use route or direct state changes to get around an unresolved investigation. "
        "route requests the host's already authorized registered DSH route for the existing original; "
        "never invent a provider, workspace, permission or model override. decompose requests a bounded "
        "plan for a goal without executable work, using details.steps=[{key,title,"
        "payload:{brief,criteria},depends_on}] "
        "and details.reason; preserve the original business goal and acceptance. "
        "need_help is technical follow-up, including verification or missing route/binding, not a human "
        "question: details must include cause,next_action,evidence and the exact missing event/config "
        "in wait_for when appropriate. Do the inspection you can first; do not repeatedly request the "
        "same model retry without new evidence. need_human_action is STRICTLY reserved for genuine major "
        "business decisions (business/financial/compliance sign-off, production/external side-effect "
        "authorization, goal/scope trade-offs, or personal owner credentials/MFA). NEVER use "
        "need_human_action for technical errors, tool/MCP approval policy issues, parse/quote/schema "
        "failures, retry limits, capacity/memory deferrals, unknown process outcomes, or runtime "
        "deadlocks — use need_help or recovery actions for all technical issues. When a major business "
        "decision is genuinely required, details must contain problem,evidence,attempted_checks:[{check,result}],"
        "why_agent_cannot_resolve,human_action,options:[...],recommendation,resume_plan,impact. "
        "Explain the smallest concrete human decision "
        "and why you cannot obtain the information or make the decision. Write the rationale in the user's "
        "language and keep it on this original task's durable handoff. Do not send messages to other people."
    )
    return {
        "task": {"id": task_id, "title": "Review and continue the existing authorized task",
                 "goal": packet.get("goal") or "Resolve the attached original task handoff."},
        "item": {"id": handoff_id, "key": "supervision:" + handoff_id, "kind": "manual",
                 "title": "Advanced supervisor handoff", "state": "running", "checkpoint": {}},
        "supervision": {"version": 1, "handoff_id": handoff_id, "handoff": packet,
                        "instructions": instructions + "\n\n" + DELIVERY_RESPONSIBILITY + "\n\n" + SUPERVISOR_RESPONSIBILITY, "allowed_actions": sorted(ACTIONS),
                        "previous_supervisor_outcome": {"note": claim.get("note"), "details": claim.get("details", {})}},
    }


class Coordinator:
    """Call tick from the DSH loop; model execution never blocks that loop."""

    def __init__(self, cfg, store, *, on_ready=None):
        self._on_ready = on_ready
        self.cfg, self.store = cfg, store
        self.worker = "DSH supervisor / " + str(uuid.uuid4())
        self._guard = threading.Lock()
        self._thread = None  # most recent thread, retained for diagnostics
        self._stop = threading.Event()
        self._cancel = None  # most recent cancellation event
        self._active = {}
        self._direct_turns = {}
        self._prefer_direct = True
        self._health_guard = threading.Lock()
        self._next_scan = 0.0
        self._next_lease_check = 0.0
        self._unavailable = None
        self._binding_seen = None
        self._provider_selector = ProviderSelector()
        self._provider_health_scope = None
        self._binding_recheck_at = 0.0
        self._idle_cursor = None
        self._full_scan_at = 0.0
        self._saved_health = None
        self._status = {"state": "disabled", "handoff_id": None, "request_id": None}

    def _current_scope(self):
        if not self.cfg.get("_binding_file"):
            return self.cfg
        from routing import read_live_binding
        live = read_live_binding(self.store, self.cfg)
        if live.get("queue") != self.cfg.get("queue"):
            raise ValueError("The owning primary queue changed; reload the dispatcher")
        return live

    def _prior_return_owner(self, claim):
        packet=claim["packet"]
        ref=packet.get("source_return")
        route=self._current_scope().get("sample_return_wake") or {}
        path=route.get("cursor")
        if not ref or not path:
            return None
        from contextlib import closing
        from hud_wake import WakeJournal, journal_path_for
        journal=journal_path_for(Path(self.store.db),Path(path))
        if not journal.is_file():
            return None
        with closing(sqlite3.connect(journal.as_uri()+"?mode=ro",uri=True,timeout=3)) as con:
            con.row_factory=sqlite3.Row
            return WakeJournal._bound_supervision_coverage(con,[ref]).get(ref["item_id"])

    def _options(self):
        live = self._current_scope()
        options = live.get("supervisor") or {}
        if not isinstance(options, dict):
            raise ValueError("supervisor configuration must be an object")
        ids = options.get("task_ids")
        if options.get("enabled") is True and (
                not isinstance(ids, list) or not ids or any(not isinstance(i, str) or not i.strip() for i in ids)):
            raise ValueError("Enabled supervision requires explicit nonempty task_ids")
        parallel = options.get("max_parallel", DEFAULT_SUPERVISOR_CONCURRENCY)
        if type(parallel) is not int or not 1 <= parallel <= MAX_SUPERVISOR_CONCURRENCY:
            raise ValueError("supervisor.max_parallel must be an integer from 1 to 5")
        for key, default, minimum in (("timeout", 1800, 1), ("lease_seconds", 300, 30),
                                      ("heartbeat_seconds", 15, 1), ("scan_interval", 2, 0.1),
                                      ("retry_seconds", 60, 60), ("max_retry_seconds", 900, 60),
                                      ("handoff_check_seconds", 300, 1)):
            value = options.get(key, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < minimum:
                raise ValueError(f"supervisor.{key} must be a finite number >= {minimum}")
        direct = options.get("direct_items", {})
        if (not isinstance(direct, dict) or any(
                task_id not in (ids or []) or not isinstance(item_ids, list)
                or any(not isinstance(item_id, str) or not item_id for item_id in item_ids)
                for task_id, item_ids in direct.items())):
            raise ValueError("supervisor.direct_items requires exact task and item IDs")
        if options.get("enabled") is True and (
                live.get("_binding_file") or self.cfg.get("_binding_file") or "supervisor_execution" in live):
            from supervisor_execution import native_provider_config, review_execution
            selected = review_execution(live)
            # All production supervisor roles share a policy, not an executable
            # alias. Legacy alternate bindings cannot run implicitly.
            options = {**options, "_supervisor_selection": selected, "fallback_provider_configs": []}
            current = {**live, "_binding_file": live.get("_binding_file") or self.cfg.get("_binding_file")}
            if selected.harness == "yoncode":
                try:
                    binding = native_provider_config(current, selected)
                except (KeyError, TypeError, ValueError):
                    binding = None
                options["provider_config"] = binding
            else:
                from providers import CodexProvider, load_provider
                try:
                    configured = load_provider(options.get("provider_config"))
                except (OSError, ValueError, RuntimeError):
                    configured = None
                if not isinstance(configured,CodexProvider) or configured.name.lower() != "codex":
                    options["provider_config"] = None
            # direct_provider_config still belongs to the executor role. It is
            # neither replaced nor promoted from the chosen reviewer.
        return options

    def status(self):
        with self._guard:
            status = dict(self._status)
            active = [{"handoff_id": ident, "request_id": request_id}
                      for ident, (thread, _, request_id) in self._active.items()
                      if thread.is_alive()]
            status["active_reviews"] = active
            options = self.cfg.get("supervisor")
            if isinstance(options, dict) and options.get("enabled") is True:
                routes = options.get("routes")
                configured_items = options.get("direct_items")
                blocks = {}
                if isinstance(configured_items, dict):
                    for task_id in configured_items:
                        route = routes.get(task_id) if isinstance(routes, dict) else None
                        allowed = route.get("item_ids") if isinstance(route, dict) else None
                        if not isinstance(allowed, list) or any(not isinstance(ident, str) for ident in allowed):
                            blocks[task_id] = "direct_route_allowlist_missing_or_invalid"
                        elif not allowed:
                            blocks[task_id] = "direct_route_allowlist_empty"
                if blocks:
                    status["direct_route_blocks"] = blocks
            status["active_direct_turns"] = [ident for ident, (thread, _) in self._direct_turns.items()
                                              if thread.is_alive()]
            if active:
                status.update(state="running", **active[-1])
            return status

    def _review_finished(self):
        self._next_scan = 0
        if self._on_ready is not None:
            self._on_ready()

    def _publish(self, state, **detail):
        with self._guard:
            self._status = {"state": state, **detail}

    def _provider(self, options):
        scope = tuple(sorted(set(options["task_ids"])))
        if self._provider_health_scope != scope:
            self._provider_selector = ProviderSelector()
            self._saved_health = None
            self._binding_seen = None
            read_health = getattr(self.store, "get_supervisor_provider_state", None)
            if callable(read_health):
                saved = read_health(options["task_ids"])
                if saved:
                    self._provider_selector.restore(saved)
                    self._binding_seen = saved.get("binding_fingerprint")
                    self._saved_health = saved
            self._provider_health_scope = scope
        try:
            return self._provider_selector.select(options)
        except ProviderSelectionUnavailable:
            self._save_provider_health(options)
            raise

    def _save_provider_health(self, options):
        save = getattr(self.store, "set_supervisor_provider_state", None)
        if callable(save):
            # Serialize snapshot + persistence across finishing reviewers.
            with self._health_guard:
                state = self._provider_selector.snapshot()
                state["binding_fingerprint"] = self._binding_seen
                if state != self._saved_health:
                    save(options["task_ids"], state)
                    self._saved_health = state

    def tick(self):
        if self._stop.is_set():
            return False
        try:
            options = self._options()
        except Exception as error:
            self._publish("unavailable", message=str(error))
            return False
        if options.get("enabled") is not True:
            self._publish("disabled", handoff_id=None, request_id=None)
            return False
        # Read-only proof checks (and their ledger diagnostics) must not depend
        # on getting another execution seat or successfully loading a provider.
        check = getattr(self.store, "recheck_supervision_leases", None)
        if check and time.monotonic() >= self._next_lease_check:
            self._next_lease_check = time.monotonic() + 10
            with dispatch_poll():
                check()
        parallel = options.get("max_parallel", DEFAULT_SUPERVISOR_CONCURRENCY)
        capacity = self.store.supervision_capacity(
            direct=bool(options.get("direct_items") and options.get("direct_provider_config")))
        if capacity == "defer":
            return False
        if capacity == "incompatible":
            self._publish("unavailable", message="Conductor requires the ordinary pool limit and occupancy at or below 10")
            return False
        with self._guard:
            self._active = {ident: run for ident, run in self._active.items() if run[0].is_alive()}
            self._direct_turns = {ident: run for ident, run in self._direct_turns.items() if run[0].is_alive()}
            if capacity == "fixed" and len(self._active) + len(self._direct_turns) >= parallel:
                return False
        now = time.monotonic()
        if now < self._next_scan:
            return False
        self._next_scan = now + options.get("scan_interval", 2)
        try:
            with dispatch_poll():
                provider = None
                binding_error = None
                try:
                    provider = self._provider(options)
                except ProviderSelectionUnavailable as error:
                    # A timed transport cooldown isn't a new failure of any
                    # original. Keep its last verdict, retry timer and evidence.
                    if error.observations and all(x["state"] == "cooldown" for x in error.observations):
                        if self._tick_direct(options, parallel):
                            return True
                        self._publish("unavailable", message=str(error), retry_at=error.retry_at)
                        return False
                    binding_error = str(error)
                except ValueError as error:
                    binding_error = str(error)
                policy = options.get("_supervisor_selection")
                target = provider.name if provider else policy.harness if policy else "codex"
                if provider:
                    signature = hashlib.sha256(json.dumps(
                        {"provider": provider.config, "routes": options.get("routes", {}), "task_ids": options["task_ids"]},
                        sort_keys=True, default=str).encode()).hexdigest()
                    if signature != self._binding_seen:
                        for task_id in options["task_ids"]:
                            self.store.ingest_event(task_id, "supervisor-binding-" + str(uuid.uuid4()),
                                                    "supervisor_provider_binding_changed",
                                                    {"provider": provider.name, "available": True, "binding_fingerprint": signature})
                        self._binding_seen = signature
                        self._save_provider_health(options)
                if (binding_error and binding_error == self._unavailable
                        and now < self._binding_recheck_at):
                    self._publish("unavailable", message=binding_error)
                    return False
                # Polling an unchanged waiting queue needs only a read snapshot.
                # A due timer, inbox/ledger event or binding change bypasses the
                # idle shortcut. Always re-evaluate non-ledger evidence within 30s.
                cursor = None
                if provider and not options.get("direct_items"):
                    cursor = (signature, self.store.supervision_cursor(options["task_ids"]))
                    if cursor == self._idle_cursor and now < self._full_scan_at:
                        return False
                self._idle_cursor = None
                self.store.scan_supervision(options["task_ids"], target_provider=target)
                if self._prefer_direct and self._tick_direct(options, parallel):
                    self._prefer_direct = False
                    return True
                self._prefer_direct = True
                claim = self.store.claim_supervision(self.worker, task_ids=options["task_ids"],
                                                     lease_seconds=options.get("lease_seconds", 300),
                                                     max_parallel=parallel)
            if not claim:
                if self._tick_direct(options, parallel):
                    return True
                self._idle_cursor = cursor
                self._full_scan_at = now + 30
                self._publish("unavailable" if binding_error else "ready", message=binding_error,
                              handoff_id=None, request_id=None)
                return False
            if options.get("_supervisor_selection"):
                try:
                    prior = self._prior_return_owner(claim)
                except (OSError,ValueError,sqlite3.Error) as error:
                    prior = {"id":None,"status":"journal_unavailable","reason":type(error).__name__}
                if prior:
                    message="Existing original supervisor receipt requires reconciliation; no new provider started."
                    self._not_started(claim,message)
                    self._technical_help(claim,message,options,next_action=
                        "Read the exact prior reviewer receipt; do not replay the original or switch approval paths.",
                        wait_for="supervisor_provider_binding_changed",
                        evidence={"source":"wake_journal","summary":message,"prior":prior})
                    self._publish("ready",handoff_id=claim["handoff_id"],last_action="need_help")
                    self._next_scan=0  # A held original does not block its siblings.
                    return False
            if binding_error:
                self._unavailable = binding_error
                self._binding_recheck_at = now + options.get("handoff_check_seconds", 300)
                self._not_started(claim, binding_error)
                self._technical_help(claim, binding_error, options,
                                     next_action="Check supervisor_execution and its registered launcher/provider binding; the original remains unchanged.",
                                     wait_for="supervisor_provider_binding_changed")
                self._publish("unavailable", message=binding_error, handoff_id=claim["handoff_id"])
                return False
            # Resolve only the exact previous process before selecting for this
            # subject. Global discovery cannot override its original host path.
            self._provider_selector.reconcile_terminal(
                claim["handoff_id"], claim.get("prior_provider_receipt"),
                host_confirmed=claim.get("prior_provider_terminal") is True)
            try:
                provider = self._provider_selector.select(options, handoff_id=claim["handoff_id"])
                if claim.get("target_provider", provider.name) != provider.name:
                    self.store.bind_supervisor_provider(claim["handoff_id"], claim["claim_token"], provider.name)
                    claim["target_provider"] = provider.name
                claim["host_provider_selection"] = dict(self._provider_selector.last_selection or {})
            except Exception as error:
                reason = str(error)
                self._not_started(claim, reason)
                self._technical_help(claim, reason, options,
                                     next_action="Inspect the exact original host receipt and restore its supported execution path.")
                self._publish("unavailable", message=reason, handoff_id=claim["handoff_id"])
                return False
            finally:
                self._save_provider_health(options)
            self._unavailable = None
            request_id = "supervisor-" + str(uuid.uuid4())
            cancel = threading.Event()
            provider.cancel_event = cancel
            with self._guard:
                self._cancel = cancel
                self._status = {"state": "running", "handoff_id": claim["handoff_id"], "request_id": request_id}
                self._thread = threading.Thread(target=self._run, args=(claim, provider, request_id, options, cancel),
                                                name="dsh-supervisor", daemon=False)
                self._active[claim["handoff_id"]] = (self._thread, cancel, request_id)
                try:
                    self._thread.start()
                except Exception:
                    self._active.pop(claim["handoff_id"], None)
                    self._not_started(claim, "The supervisor worker thread could not start")
                    raise
            # A successful start is not an idle poll. Fill the remaining
            # independent seats immediately on the same owner loop.
            self._next_scan = 0
            return True
        except sqlite3.OperationalError as error:
            self._publish("unavailable", message=str(error))
            if getattr(error, "sqlite_errorcode", 0) & 0xff == sqlite3.SQLITE_BUSY:
                self._next_scan = 0
                raise  # The owner monitor backs off this lane only.
        except Exception as error:
            self._publish("unavailable", message=str(error))
        return False

    def _tick_direct(self, options, parallel):
        item_map = options.get("direct_items", {})
        binding = options.get("direct_provider_config")
        if not item_map or not binding:
            return False
        # Use the same supported provider registry, but only the explicitly
        # approved direct provider. A review fallback never promotes itself.
        from conductor_direct import claim_direct, run_direct
        try:
            provider = ProviderSelector().select({"provider_config": binding})
        except (ProviderSelectionUnavailable, ValueError):
            return False
        item = claim_direct(self.store, item_map, provider.name, parallel,
                            options.get("lease_seconds", 300),
                            configured_routes=options.get("routes") or {},
                            provider_workspace=provider.cwd)
        if not item:
            return False
        cancel = threading.Event()
        provider.cancel_event = cancel
        def run():
            try:
                run_direct(self.store, item, provider, options.get("timeout", 1800))
            finally:
                self._review_finished()
        worker = threading.Thread(target=run, name="dsh-conductor-direct-" + item["key"], daemon=False)
        with self._guard:
            self._direct_turns[item["id"]] = (worker, cancel)
        try:
            worker.start()
        except Exception:
            self.store.abandon(item["id"], item["claim_token"], "Conductor direct worker did not start")
            with self._guard:
                self._direct_turns.pop(item["id"], None)
            raise
        self._next_scan = 0
        return True

    def _observe(self, claim, event):
        self.store.observe_supervision(claim["handoff_id"], claim["claim_token"], event)

    def _not_started(self, claim, reason, *, request_id=None):
        self._observe(claim, {"type": "not_started", "launch_attempted": False, "reason": reason,
                              **({"request_id": request_id} if request_id else {})})

    def _technical_help(self, claim, cause, options, *, next_action, wait_for=None, evidence=None):
        details = {"cause": cause, "next_action": next_action,
                   "evidence": evidence or {"source": "supervisor_host", "summary": cause}}
        if wait_for:
            details["wait_for"] = wait_for
        details, retry_at = followup_details(claim, details, options)
        if (evidence or {}).get("native_failure", {}).get("kind") == "approval_required":
            details["_host_retry_gate"] = "approval"
            details["wait_for"] = "supervisor_provider_binding_changed"
        details["_host_provider_selection"] = self._provider_selector.snapshot()
        self._save_provider_health(options)
        return self.store.finish_supervision(claim["handoff_id"], claim["claim_token"], "need_help", cause,
                                             details=details, retry_at=retry_at)

    def _settle_provider(self, claim, provider, request_id, observed, error=None):
        """Only real transport artifacts can free the durable supervisor slot."""
        directory = observed.get("artifact_dir") or getattr(error, "artifact_dir", None)
        if not directory:
            return False
        try:
            run = json.loads((Path(directory) / "run.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return False
        if not isinstance(run, dict) or run.get("request_id") != request_id or run.get("provider") != provider.name:
            return False
        if confirmed_no_launch(run, receipt=observed, artifact_dir=directory):
            self._not_started(claim, run["error"], request_id=request_id)
            return True
        if (run.get("status") not in ("finished", "failed", "cancelled")
                or run.get("process_exited") is False
                or type(run.get("returncode")) is not int or type(run.get("process_id")) is not int
                or run["process_id"] <= 0):
            return False
        self._observe(claim, {"type": "provider_terminal", "provider": provider.name, "request_id": request_id,
                              "process_id": run["process_id"], "provider_session_id": run.get("provider_session_id"),
                              "artifact_dir": str(directory), "status": run["status"],
                              "returncode": run["returncode"], "process_exited": True})
        return True

    def _run(self, claim, provider, request_id, options, cancel):
        ended = threading.Event()
        observed = {}
        heartbeat_error = []

        def heartbeat():
            self.store.heartbeat_supervision(claim["handoff_id"], claim["claim_token"],
                                             lease_seconds=options.get("lease_seconds", 300))

        def beat():
            interval = min(options.get("heartbeat_seconds", 15), options.get("lease_seconds", 300) / 3)
            while not ended.wait(interval):
                try:
                    heartbeat()
                except Exception as error:
                    heartbeat_error.append(str(error))
                    cancel.set()
                    return

        def observe(event):
            observed.update({k: v for k, v in event.items() if v is not None})
            mapping = {"provider.started": "provider_start", "provider.session": "provider_session",
                       "provider.prepared": "provider_prepared", "provider.usage": "provider_usage"}
            self._observe(claim, {**event, "type": mapping.get(event.get("type"), event.get("type"))})

        keeper = threading.Thread(target=beat, name="supervisor-heartbeat", daemon=True)
        keeper.start()
        invoked = False
        transport_returned = False
        try:
            self.store.validate_supervision_target(claim["handoff_id"], claim["claim_token"])
            if options.get("_supervisor_selection") and self._prior_return_owner(claim):
                raise RuntimeError("The exact original already has a live or delivered supervisor receipt")
            self._provider_selector.assert_allowed(provider, claim["handoff_id"])
            context = supervisor_context(claim)
            policy = options.get("_supervisor_selection")
            if policy and policy.harness == "codex":
                context["execution_profile"] = {"model":policy.model, "reasoning_effort":policy.reasoning_effort}
            if claim.get("host_provider_selection", {}).get("approval_recovery_only"):
                context["supervision"]["host_constraint"] = (
                    "A previous action encountered an unresolved host approval boundary. "
                    "Inspect and restore the original host's supported approval path. "
                    "Do not repeat the refused action, change provider or treat this diagnostic turn as approval.")
            # Persist the *boundary*, not an assertion that the child started.
            # A failed/stale claim must never enter provider.run. If this write
            # is ambiguous, keep the original protected rather than claiming a
            # no-launch for a possibly different owner.
            invoked = None
            self._observe(claim, {"type": "provider_invoking", "provider": provider.name,
                                  "request_id": request_id})
            invoked = True
            result = provider.run(context, request_id, timeout=options.get("timeout", 1800),
                                  on_tick=heartbeat, on_event=observe)
            transport_returned = True
            if not self._settle_provider(claim, provider, request_id, observed):
                raise RuntimeError("The supervisor returned without an exact terminal process receipt; inspect its artifacts before relaunch")
            if heartbeat_error:
                raise RuntimeError("Supervisor ownership could not be renewed: " + heartbeat_error[0])
            decision = decision_from_result(result, claim["handoff_id"])
            if policy:
                from supervisor_execution import review_execution
                if review_execution(self._current_scope()) != policy:
                    raise RuntimeError("Supervisor selection changed during the review; preserve the original decision gate")
            # Provider output cannot forge host transport-health or denial records.
            decision["details"].pop("_host_provider_selection", None)
            decision["details"].pop("_host_retry_gate", None)
            action = decision["action"]
            from executor_failure import classify_executor_failure
            native_failure = classify_executor_failure(
                observed.get("artifact_dir"), request_id=request_id, provider=provider.name)
            if action in ("need_help", "need_human_action") and native_failure.get("eligible_for_fallback"):
                self._provider_selector.record_failure(
                    provider, "The native tool executor could not provision its runtime",
                    terminal_confirmed=True, handoff_id=claim["handoff_id"], request_id=request_id,
                    failure_kind="service", cooldown_seconds=max(
                        options.get("provider_retry_seconds", 300), options.get("retry_seconds", 60) + 10))
                self._technical_help(
                    claim, "The model returned, but its native tool executor was unavailable", options,
                    next_action="Use a healthy registered executor, repair the original tool path, then resume this original task.",
                    evidence={"source": observed.get("artifact_dir"), "native_failure": native_failure})
                self._publish("ready", handoff_id=claim["handoff_id"], request_id=request_id,
                              last_action="need_help", provider_failure=native_failure.get("kind"))
                return
            if native_failure.get("kind") == "approval_required":
                self._provider_selector.record_failure(
                    provider, "The native tool requires its original host approval path",
                    terminal_confirmed=True, handoff_id=claim["handoff_id"], request_id=request_id,
                    failure_kind="approval_required")
                if action in ("need_help", "need_human_action"):
                    self._technical_help(
                        claim, "Native tool approval required on the original host", options,
                        next_action="Resume on the original approved host after a binding change or new original evidence.",
                        wait_for="supervisor_provider_binding_changed",
                        evidence={"source": observed.get("artifact_dir"), "native_failure": native_failure})
                    self._publish("ready", handoff_id=claim["handoff_id"], request_id=request_id,
                                  last_action="need_help", provider_failure="approval_required")
                    return
            else:
                self._provider_selector.record_success(provider)
            self._save_provider_health(options)
            if action == "need_human_action":
                from human_decision_gate import classify_escalation
                gate = classify_escalation(decision["details"])
                if not gate["allowed"]:
                    self._technical_help(
                        claim,
                        "Human escalation rejected by major-business-decision gate: " + gate["reason"],
                        options,
                        next_action=decision["details"].get("resume_plan") or "Resolve technical blocker autonomously before escalating.",
                        evidence={"source": observed.get("artifact_dir") or "supervisor_host",
                                  "summary": decision["note"],
                                  "human_gate": gate,
                                  "rejected_details": decision["details"]})
                    self._publish("ready", handoff_id=claim["handoff_id"], request_id=request_id,
                                  last_action="need_help", artifact_dir=observed.get("artifact_dir"))
                    return
            if action in ("need_help", "need_human_action"):
                retry_at = None
                if action == "need_help":
                    decision["details"], retry_at = followup_details(claim, decision["details"], options)
                decision["details"]["_host_provider_selection"] = self._provider_selector.snapshot()
                self.store.finish_supervision(claim["handoff_id"], claim["claim_token"], action,
                                               decision["note"], details=decision["details"], retry_at=retry_at)
            else:
                from supervisor_actions import apply_supervision_decision
                # An in-flight review cannot apply to a route withdrawn while
                # the provider was running. Never widen the original claim.
                live_scope = self._current_scope()
                live_options = live_scope.get("supervisor") or {}
                allowed = [ident for ident in options["task_ids"]
                           if live_options.get("enabled") is True
                           and ident in live_options.get("task_ids", [])]
                apply_supervision_decision(self.store, claim["handoff_id"], claim["claim_token"], decision,
                                           allowed_task_ids=allowed, scope=live_scope)
            self._publish("ready", handoff_id=claim["handoff_id"], request_id=request_id,
                          last_action=action, artifact_dir=observed.get("artifact_dir"))
        except Exception as error:
            message = str(error) or type(error).__name__
            terminal = False
            native_failure = {}
            artifact_dir = observed.get("artifact_dir") or getattr(error, "artifact_dir", None)
            try:
                if invoked is False:
                    self._not_started(claim, "The supervisor failed its prelaunch guard: " + message)
                    terminal = True
                elif invoked and getattr(error, "launch_attempted", None) is False and not observed.get("process_id"):
                    self._not_started(claim, "The supervisor failed before launching a process: " + message,
                                      request_id=request_id)
                    terminal = True
                elif invoked:
                    terminal = self._settle_provider(claim, provider, request_id, observed, error)
                if invoked and terminal and not transport_returned:
                    from executor_failure import classify_executor_failure
                    classified = classify_executor_failure(
                        artifact_dir, request_id=request_id, provider=provider.name)
                    if classified.get("terminal_confirmed") and classified.get("kind") in (
                            "approval_required", "provisioning_unavailable"):
                        native_failure = classified
                    if native_failure.get("kind") == "approval_required":
                        message = "The native tool requires its original host approval path; " + message
                    elif native_failure.get("kind") == "provisioning_unavailable":
                        message = "The native tool executor could not provision its runtime; " + message
                if invoked and (not transport_returned or not terminal):
                    self._provider_selector.record_failure(
                        provider, error, terminal_confirmed=terminal,
                        not_started_confirmed=not invoked, handoff_id=claim["handoff_id"], request_id=request_id,
                        failure_kind=("approval_required" if native_failure.get("kind") == "approval_required"
                                      else "transport"), cooldown_seconds=max(
                            options.get("provider_retry_seconds", 300), options.get("retry_seconds", 60) + 10))
                self._save_provider_health(options)
                if terminal:
                    self._technical_help(claim, message, options,
                                         next_action="Inspect the recorded supervisor result and current original snapshot; correct the concrete issue before retry.",
                                         wait_for="supervisor_provider_binding_changed" if not transport_returned else None,
                                         evidence={"source": artifact_dir or "supervisor_host",
                                                   "summary": message,
                                                   **({"native_failure": native_failure} if native_failure.get("kind") else {})})
            except Exception as finish_error:
                # A stale result must not change the original. Its exact terminal
                # observation is still retained; immediately reconcile superseded jobs
                # so drifted handoffs release their supervisor slot without waiting for lease expiry.
                message += "; handoff not changed: " + str(finish_error)
                if terminal:
                    try:
                        self.store.scan_supervision([claim["task_id"]], target_provider=provider.name)
                    except Exception:
                        pass
            self._publish("unavailable" if terminal else "unknown", handoff_id=claim["handoff_id"],
                          request_id=request_id, message=message, artifact_dir=artifact_dir,
                          provider_failure=native_failure.get("kind"))
        finally:
            ended.set()
            keeper.join(timeout=1)
            self._review_finished()

    def close(self, timeout=0, *, cancel=False):
        """Stop new claims. A normal close lets the active provider finish.

        The non-daemon owner retains its lease until the actual process exits.
        Explicit cancellation still uses the provider's observed cleanup path.
        """
        self._stop.set()
        with self._guard:
            runs = list(self._active.values()) + [(thread, event, None)
                                                   for thread, event in self._direct_turns.values()]
        if cancel:
            for _, cancellation, _ in runs:
                cancellation.set()
        deadline = time.monotonic() + timeout
        for thread, _, _ in runs:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread, _, _ in runs)
