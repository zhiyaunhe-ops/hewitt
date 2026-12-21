"""Opt-in controls inside the existing DSH lock. No separate scheduler/IPC."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from threading import Condition, Event, Lock, Thread
from uuid import uuid4

from dispatch_health import Monitor, Result, State, WakeLatch
from maintenance_barrier import DrainRefused, MaintenanceBarrier
from receipt_spool import ReceiptSpool, canonical_id
from terminal_reconciler import TerminalReconciler


def _binding_path(path):
    return os.path.normcase(str(Path(path).resolve()))


def authorized_routes(store, cfg):
    """Explicit existing routes, never derived from an artifact or request."""
    queues = cfg.get("resident_terminal_task_ids", [])
    primary = canonical_id(cfg["queue"])
    if not isinstance(queues, list) or len(queues) > 31 or len(set(map(canonical_id, queues))) != len(queues):
        raise ValueError("Invalid resident terminal task scope")
    routes = {}
    with store.read_snapshot() as con:
        # Activation requires the explicit A bootstrap; no schema writes here.
        con.execute("SELECT operation_id FROM ledger_command_receipts LIMIT 0")
        # Ordinary admission also checks for a live advanced owner of the same
        # original, even when advanced execution is disabled on this host.
        con.execute("SELECT item_id, generation, invoked, terminal FROM conductor_direct_runs LIMIT 0")
        for queue in {primary, *queues}:
            row = con.execute("SELECT scope FROM dsh_provider_routes WHERE queue_id=?", (queue,)).fetchone()
            tag = store._classification(con, queue)["project_tag"]
            if not row:
                raise ValueError("Resident terminal scope requires an existing exact DSH route")
            route = json.loads(row["scope"])
            if route.get("queue") != queue or route.get("project_tag") != tag:
                raise ValueError("Resident terminal scope does not match current project routing")
            if queue == primary:
                workspace = cfg["workspace"]
            else:
                bound = con.execute("SELECT workspace,project_tag FROM dsh_workspace_queues WHERE queue=?",
                                    (queue,)).fetchone()
                explicit = (cfg.get("supervisor") or {}).get("routes", {}).get(queue)
                if bound and (bound["project_tag"] or None) == tag:
                    workspace = bound["workspace"]
                elif (explicit and queue in cfg["supervisor"].get("task_ids", [])
                      and explicit.get("project_tag") == tag):
                    workspace = explicit["workspace"]
                else:
                    raise ValueError("Resident terminal task is outside the existing dispatch scopes")
            if _binding_path(workspace) != _binding_path(route["workspace"]):
                raise ValueError("Resident terminal route workspace mismatch")
            # Persist the exact authorized workspace string, not a guess at a
            # similarly named project, for same-transaction route validation.
            routes[queue] = (route["workspace"], tag)
    return routes


def dispatch_lanes(cfg):
    """Select owners at startup; never route around a refused command."""
    if "resident_dispatch_lanes" not in cfg:
        return {"ordinary", "workbench"} if cfg.get("resident_typed_ordinary") is True else set()
    lanes = cfg["resident_dispatch_lanes"]
    if ("resident_typed_ordinary" in cfg or not isinstance(lanes, list)
            or any(lane not in ("ordinary", "workbench") for lane in lanes)
            or len(lanes) != len(set(lanes))):
        raise ValueError("Specify one unambiguous resident dispatch lane selection")
    return set(lanes)


class ResidentOwner:
    """Lifecycle of B's resident adapter under bridge.worker_lock.

    Operational code must use only the callable handed to the actual holder,
    not construct this class in CLI/MCP or a second process.
    """
    def __init__(self, store, cfg):
        from ledger_commands import CommandAuthority, LedgerCommandExecutor
        from ledger_terminal_ingest import (AUTHORITY_PRINCIPAL, AUTHORITY_SCOPE, COMMAND_KIND,
                                            ONE_SHOT_KIND, build_handler, one_shot_route)
        from process_identity import observe_process

        routes = authorized_routes(store, cfg)
        # A resident promising durable returns may not silently start work
        # with a known unusable existing artifact home. Do not repair ACLs.
        ReceiptSpool(store.db).ensure_private()
        pid = os.getpid()
        observed = observe_process(pid)
        if observed["state"] != "live" or not observed["identity"]:
            raise RuntimeError("Cannot prove resident DSH owner identity")
        self.identity = {"instance": str(uuid4()), "pid": pid, "creation": observed["identity"]}
        self.task_ids = frozenset(routes)
        self.routes = routes
        self._return_cursor = (cfg.get("sample_return_wake") or {}).get("cursor") if isinstance(cfg, dict) else None
        self._held, self.stopped, self._receipt_stop = Event(), Event(), Event()
        self._held.set()
        self._turns, self._active = Condition(), 0
        self._scan_gate = Lock()
        self._controls_gate = Lock()
        self.barrier = MaintenanceBarrier(store.db, self.identity)
        self.dispatch_wake, self._receipt_wake = WakeLatch(), WakeLatch()
        self.receipt_epoch = WakeLatch()
        handlers = {COMMAND_KIND: build_handler(store, routes=routes),
                    ONE_SHOT_KIND: build_handler(store, routes=routes, one_shot=True)}
        self.normal = self.one_shot = None
        lanes = dispatch_lanes(cfg)
        claim_open = lambda: not self.stopped.is_set() and not self.barrier.status()["fenced"]
        if "ordinary" in lanes:
            from resident_dispatch import OrdinaryCommands
            self.normal = OrdinaryCommands(store, routes, claim_open=claim_open, binding=cfg)
            handlers.update(self.normal.handlers())
        if "workbench" in lanes:
            from resident_one_shot import KIND, OneShotCommands
            self.one_shot = OneShotCommands(store, routes, claim_open=claim_open)
            handlers[KIND] = self.one_shot.handler()
            handlers.update(self.one_shot.lifecycle_handlers())
        self.writer = LedgerCommandExecutor(store, handlers, owner_guard=self.is_current)
        if self.normal is not None:
            self.normal.connect(self.writer)
        if self.one_shot is not None:
            self.one_shot.connect(self.writer)
        authority = CommandAuthority(AUTHORITY_PRINCIPAL, AUTHORITY_SCOPE, self.task_ids)
        def discover(artifact):
            with store.read_snapshot() as con:
                return one_shot_route(store, con, artifact, routes)
        self.reconciler = TerminalReconciler(store.db, self.writer, authority, one_shot_route=discover)
        self._scanner = Thread(name="DSH terminal receipt reconciliation", target=self._scan,
                               daemon=False)

    def can_capture_one_shot(self, cfg, item):
        # This in-process packet comes from native _claim_queued_provider_intent,
        # not from arbitrary item payload. Persist a local product only; the
        # reconciler separately rechecks authoritative intent/route/ownership.
        route = self.routes.get(cfg.get("queue"))
        intent = item.get("_one_shot_intent")
        return bool(route and isinstance(intent, dict) and intent.get("item_id") == item["id"]
                    and route == (cfg.get("workspace"), cfg.get("project_tag"))
                    and route == (intent.get("workspace"), intent.get("project_tag"))
                    and item["worker"] == "DSH / YonCode one-shot")

    def is_current(self):
        return self._held.is_set() and os.getpid() == self.identity["pid"]

    def start(self):
        self._scanner.start()

    def request_exit(self):
        """Gracefully stop this owner; does not kill or abort any executor."""
        self.stopped.set()
        self.dispatch_wake.signal()

    def turn_enter(self):
        with self._turns:
            self._active += 1

    def turn_exit(self):
        with self._turns:
            self._active -= 1
            self._turns.notify_all()
        self._receipt_wake.signal()
        self.dispatch_wake.signal()

    def _owner_call(self, operation, **args):
        with self._controls_gate:
            if not self.is_current():
                raise DrainRefused("The existing owner lock is no longer held")
            result = operation(**args)
        self.dispatch_wake.signal()
        return result

    def request_drain(self, *, request_id, release, expected_owner):
        return self._owner_call(self.barrier.request, request_id=request_id, release=release,
                                expected_owner=expected_owner)

    def abort_drain(self, *, request_id, expected_owner):
        return self._owner_call(self.barrier.abort, request_id=request_id, expected_owner=expected_owner)

    def mark_cutover(self, *, request_id, expected_owner, verify_safe):
        def safety():
            with self._turns:
                active = self._active
            # No local turns PLUS separately supplied native ledger, provider,
            # callback and release-manifest evidence, never timer-only.
            health = self.writer.health()
            return (not active and not health["queue_depth"] and health["active_kind"] is None
                    and (self.normal is None or (not self.normal.has_unconfirmed_claims()
                                                 and not self.normal.capacity_pending()))
                    and (self.one_shot is None or not self.one_shot.has_unconfirmed_claim())
                    and not self.reconciler.spool.pending(limit=1)
                    and callable(verify_safe) and verify_safe() is True)
        with self._scan_gate:
            return self._owner_call(self.barrier.mark_cutover, request_id=request_id,
                                    expected_owner=expected_owner, verify_safe=safety)

    def _scan(self):
        monitor = Monitor()
        prior = None
        while not self._receipt_stop.is_set():
            seen = self._receipt_wake.cursor()
            state = monitor.invoke("terminal-receipts", self._scan_once, control=True)
            signature = state.state, state.reason
            if signature != prior:
                prior = signature
                print("DSH terminal observation: " + json.dumps({
                    "owner_pid": self.identity["pid"], "state": state.state.value, "reason": state.reason}),
                    file=sys.stderr, flush=True)
            self._receipt_wake.wait(seen, monitor.retry_delay(fallback=.5))

    def _scan_once(self):
        with self._scan_gate:
            if self.barrier.status()["phase"] == "cutover":
                return Result(State.BLOCKED, "owner_cutover")
            counts = self.reconciler.scan()
        if counts["committed"]:
            self.receipt_epoch.signal()
            self.dispatch_wake.signal()
            if self._return_cursor:
                try:
                    from return_signal import notify
                    notify(self._return_cursor)
                except OSError:
                    pass
        if counts["contended"]:
            return Result(State.CONTENDED, "terminal_ingest_busy")
        if counts["unavailable"]:
            return Result(State.UNAVAILABLE, "terminal_receipt_unavailable")
        if counts["invalid"] or counts["outside_scope"]:
            return Result(State.BLOCKED, "terminal_receipt_requires_audit")
        if counts["pending"]:
            return Result(State.BLOCKED, "terminal_receipt_pending")
        return Result(State.IDLE, "terminal_scan_complete")

    def settle_bound_capacity(self):
        with self._scan_gate:
            if self.barrier.status()["phase"] == "cutover":
                return False, Result(State.BLOCKED, "owner_cutover")
            return self.normal.tick_bound_capacity()

    def close(self):
        self.request_exit()
        with self._turns:
            self._turns.wait_for(lambda: not self._active)
        self._receipt_stop.set()
        self._receipt_wake.signal()
        if self._scanner.ident is not None:
            self._scanner.join()
        # No new commands before the existing OS lock is released. Any late
        # command ends without committing; its durable artifact remains.
        with self._controls_gate:
            self._held.clear()
        while not self.writer.close():
            pass
