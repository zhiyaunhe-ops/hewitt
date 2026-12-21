"""YonClaw Task HUD projection service: multi-harness status, attention inbox,
task timeline, wake/flight feed, SSE revisioning, and Tailscale detection.

Keeps the Toolkit SQLite ledger as the single source of truth while exposing
Agent HUD-inspired lightweight snapshots and interactive controls.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from hud_wake import (
    HARNESS_ABILITIES,
    WakeJournal,
    journal_path_for,
    send_journaled_wake,
)
from workbench_projects import delivery_plan_parents
from hud_operations import trail
from task_progress import dependency_progress
from task_presentation import counts as presentation_counts, current_attempts, decorate_item, read_connection, read_task
from task_archive import archive_presentation, archive_record


# Only the all-task list uses this projection. The drawer, evidence and
# command readers use the live ledger, never this compact presentation.
_LIST_TABLES = """
    tasks task_classification task_versions automation items item_versions item_waits
    item_recovery plan_members attempts events failure_followups supervisor_handoffs
    provider_intents provider_limits provider_capacity_migrations provider_slots
    provider_execution_identity provider_external_processes conductor_direct_runs
    workbench_managed workbench_attention dsh_item_plans dsh_delivery_reviews
    dsh_member_reviews dsh_provider_routes dsh_workspace_queues dsh_issue_details
    dsh_recovery_dispatch attempt_evidence
""".split()
_LIST_COLUMNS = {
    # Keep all event coordinates and timestamps. Only the current checkpoint
    # (on items) is rendered; no history or progress payload is needed here.
    "events": """seq, task_id, item_id, action,
        CASE WHEN action NOT IN ('checkpoint','progress_observed','supervisor_flow') THEN data END AS data, at""",
    "attempt_evidence": "id, item_id, attempt, created",
    # Ownership, decisions and pending answers use details. Neither the
    # provider's transcript nor the original dispatch packet is list data.
    "supervisor_handoffs": """id, task_id, item_id, generation, goal_revision, plan_revision,
        target_provider, state, details, note, created, updated, retry_at, claim_token,
        lease_until, worker, execution_count, provider_started, provider_terminal""",
}

_LIST_INDEXES = {
    "tasks": ("id",), "items": ("id", "task_id,state,id", "state,id"),
    "events": ("seq", "item_id,at", "task_id,seq"),
    "supervisor_handoffs": ("item_id,created",), "attempt_evidence": ("item_id,attempt,created",),
    "provider_external_processes": ("released_at",), "provider_slots": ("provider,state",),
    "provider_execution_identity": ("request_id",), "dsh_item_plans": ("plan_id",),
    "item_versions": ("item_id", "task_id"), "task_versions": ("task_id",),
    "task_classification": ("task_id",), "plan_members": ("task_id,logical_key",),
}

HUD_SCOPES = ("overview", "desk", "tasks", "light", "full")


def _task_index(lanes):
    """Full search coverage without provider records, reply packets or history."""
    def display(row):
        fields = ('status_code', 'status_label', 'independent', 'label', 'reason', 'next_action')
        return {name: row['presentation'][name] for name in fields}

    for lane in lanes:
        items = [{'id': it['id'], 'key': it['key'], 'title': it['title'],
                  'presentation': display(it), 'flow': it['flow']} for it in lane['items']]
        yield {**{k: lane[k] for k in ('id', 'title', 'project_tag', 'lane_kind', 'total', 'done',
                                      'counts', 'status_counts', 'updated')},
               'presentation': display(lane), 'items': items}


@contextmanager
def ledger_projection(db):
    """Pin one read-only revision, detach before computing per-task admission."""
    uri = Path(db).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(':memory:', uri=True)) as snapshot:
        snapshot.execute("ATTACH DATABASE ? AS ledger", (uri,))
        with snapshot:
            snapshot.execute("BEGIN")
            present = {r[0] for r in snapshot.execute("SELECT name FROM ledger.sqlite_master WHERE type='table'")}
            # Identifiers come only from the list above. Copy no source DDL,
            # triggers, command receipts, or recovery archives. Preserve row
            # order for ties in the item, intent and handoff projections.
            for table in _LIST_TABLES:
                if table in present:
                    columns = _LIST_COLUMNS.get(table, "*")
                    suffix = ""
                    if table in ("items", "provider_intents", "supervisor_handoffs"):
                        suffix = " ORDER BY rowid"
                    elif table == "dsh_recovery_dispatch":
                        # List readers use only outstanding recovery commands.
                        suffix = " WHERE state='queued'"
                    snapshot.execute(f"CREATE TABLE main.{table} AS SELECT {columns} FROM ledger.{table}{suffix}")
            if 'events' in present:
                # supervisor_flow._events consumes only the newest payload per
                # item. Keep every timestamp/sequence for counts and ordering,
                # then fetch just those heads from the same pinned revision.
                snapshot.execute("""UPDATE main.events AS dst
                    SET data=(SELECT src.data FROM ledger.events AS src WHERE src.seq=dst.seq)
                    WHERE dst.action='supervisor_flow' AND dst.seq IN (
                        SELECT max(seq) FROM main.events WHERE action='supervisor_flow' GROUP BY item_id
                    )""")
        snapshot.execute("DETACH DATABASE ledger")
        for table, indexes in _LIST_INDEXES.items():
            if table in present:
                for i, fields in enumerate(indexes):
                    snapshot.execute(f"CREATE INDEX hud_{table}_{i} ON {table}({fields})")
        snapshot.row_factory = sqlite3.Row
        snapshot.execute('PRAGMA query_only=ON')
        yield snapshot


def _default_binding_path() -> Path | None:
    env = os.environ.get("YONCLAW_TOOLKIT_CONFIG", "").strip()
    if env and Path(env).is_file():
        return Path(env)
    for candidate in (
        Path.home() / ".dsh" / "yonclaw-tasks.json",
        Path.home() / ".yonclaw" / "toolkit.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def _load_binding(binding_path: Path | None = None) -> dict:
    path = binding_path or _default_binding_path()
    if not path or not Path(path).is_file():
        return {}
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _short_text(value: object, limit: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split())
    return cleaned[:limit] + ("…" if len(cleaned) > limit else "")


def _pass_limit(value):
    """Preserve an unset cap and the journal's zero/unlimited representation."""
    return None if value is None else int(value)


def _counter_limit(counter, configured):
    # A recorded zero is an explicit unlimited cap, not a missing value.
    return _pass_limit(counter['limit_cap'] if 'limit_cap' in counter else configured)


def _execution_identity(row: dict, checkpoint: dict, now: float) -> dict:
    """Attribute the current claim, without treating review work as execution.

    Attempts are matched to the current claim generation when loaded. Worker
    labels support older ledgers; an unrecognised provider remains unknown.
    A lease records ownership, not proof of CPU or model activity.
    """
    attempt = row.get("provider_attempt") or {}
    worker_tokens = set(re.findall(r"[a-z0-9]+", str(row.get("worker") or "").lower()))
    known = {"yoncode", "codex", "antigravity"}
    provider = str(attempt.get("provider") or "").lower()
    source = "attempt" if provider else "unknown"
    if not provider:
        owners = known & worker_tokens
        if len(owners) == 1:
            provider, source = next(iter(owners)), "worker"
        elif checkpoint.get("yoncode_session") and row.get("attempt") == 1:
            # A resumed claim may retain a previous provider's checkpoint.
            provider, source = "yoncode", "checkpoint"
    harness = provider if provider in known else "unknown"
    lease = row.get("lease_until")
    try:
        detail = json.loads(attempt.get("detail") or "{}")
    except (TypeError, ValueError):
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    session = attempt.get("provider_session_id")
    session_matches = bool(isinstance(session, str) and session and detail.get("provider_session_id") == session)
    process_known = type(detail.get("process_id")) is int and detail["process_id"] > 0
    identity_matches = detail.get("request_id") == attempt.get("id") and bool(attempt)
    for key, expected in (("item_id", row.get("id")), ("generation", row.get("attempt")),
                          ("provider", attempt.get("provider"))):
        if key in detail and detail[key] != expected:
            identity_matches = False
    if detail.get("provider_session_id") and session and detail["provider_session_id"] != session:
        identity_matches = False
    started = detail.get("status") == "running" or (
        not detail.get("status") and detail.get("type") in
        ("provider.started", "provider.session", "provider.usage"))
    # A claim (including a child step) or a preparing attempt is not evidence
    # of an independent provider execution. This read never frees a slot.
    live = bool(row.get("state") == "running" and lease is not None and lease > now
                and attempt.get("status") == "running" and attempt.get("finished") is None
                and not attempt.get("slot_released")
                and detail.get("finished_at") is None and started and identity_matches
                and (process_known or session_matches))
    return {
        "harness": harness,
        "provider": provider or None,
        "provider_source": source,
        "provider_request_id": attempt.get("id"),
        "provider_session_id": attempt.get("provider_session_id"),
        "execution_status": "running" if live else "unconfirmed" if row.get("state") == "running" else "inactive",
        "dispatcher": "dsh" if "dsh" in worker_tokens else None,
    }


def _detect_processes() -> set[str]:
    """Return lowercase image names of currently running processes (best-effort)."""
    names: set[str] = set()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if sys.platform == "win32":
            res = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                creationflags=creationflags,
            )
            for line in res.stdout.splitlines():
                if line.startswith('"'):
                    img = line.split('"', 2)[1].strip().lower()
                    if img:
                        names.add(img)
        else:
            res = subprocess.run(
                ["ps", "-A", "-o", "comm="],
                capture_output=True,
                text=True,
                timeout=3,
            )
            for line in res.stdout.splitlines():
                img = Path(line.strip()).name.lower()
                if img:
                    names.add(img)
    except Exception:
        pass
    return names


def _find_tailscale_exe() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


def _probe_tailscale(port: int = 9341) -> dict:
    exe = _find_tailscale_exe()
    setup_script = str(Path(__file__).resolve().with_name("tailscale-hud.ps1"))
    serve_cmd = f"tailscale serve --bg http://127.0.0.1:{port}"
    base = {
        "installed": bool(exe),
        "connected": False,
        "ip": None,
        "dns_name": None,
        "serve_active": False,
        "serve_url": None,
        "setup_script": setup_script,
        "serve_cmd": serve_cmd,
    }
    if not exe:
        return base
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        st = subprocess.run(
            [exe, "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            creationflags=creationflags,
        )
        if st.returncode == 0 and st.stdout.strip():
            data = json.loads(st.stdout)
            self_node = data.get("Self") or {}
            ips = self_node.get("TailscaleIPs") or []
            ipv4 = next((ip for ip in ips if "." in ip), ips[0] if ips else None)
            dns = (self_node.get("DNSName") or "").rstrip(".") or None
            base["connected"] = data.get("BackendState") == "Running"
            base["ip"] = ipv4
            base["dns_name"] = dns
    except Exception:
        pass
    if base["connected"]:
        try:
            sv = subprocess.run(
                [exe, "serve", "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.5,
                creationflags=creationflags,
            )
            config = json.loads(sv.stdout) if sv.returncode == 0 else {}
            authority = f"{base['dns_name']}:443"
            handlers = config.get("Web", {}).get(authority, {}).get("Handlers", {})
            if (base["dns_name"] and config.get("TCP", {}).get("443", {}).get("HTTPS") is True
                    and handlers.get("/", {}).get("Proxy") == f"http://127.0.0.1:{port}"
                    and not (config.get("AllowFunnel") or {}).get(authority)):
                base["serve_active"] = True
                base["serve_url"] = f"https://{base['dns_name']}/hud"
        except Exception:
            pass
    return base


_JUDGMENTS = {
    "business_review_reopened": ("验收纠正", "$.gap"),
    "resolved": ("复核决定", "$.note"),
    "supervision_decided": ("监督决定", "$.note"),
    "supervisor_flow": ("独立复核", "$.result.finding"),
    "yoncode_screened": ("初审意见", "$.finding"),
    "completed": ("交付结论", "$.summary"),
}


def _judgments(con, item_id, seq=None):
    from attempt_evidence import redact_text
    paths = json.dumps({key: value[1] for key, value in _JUDGMENTS.items()})
    rows = con.execute("""SELECT seq,at,action,json_extract(events.data,fields.value) AS body
        FROM events JOIN json_each(?) fields ON fields.key=events.action
        WHERE item_id=? AND (? IS NULL OR seq=?)
          AND (action!='supervisor_flow' OR json_extract(data,'$.phase')='queued')
          AND typeof(body)='text' AND length(trim(body))>0
        ORDER BY seq DESC LIMIT 12""", (paths, item_id, seq, seq))
    return [dict(seq=r["seq"], at=r["at"], label=_JUDGMENTS[r["action"]][0],
                 text=redact_text(r["body"][:1600])) for r in rows]


class HudService:
    """Projects Toolkit tasks, multi-harness status, wake journal, and Tailscale state."""

    def __init__(
        self,
        store,
        workbench=None,
        *,
        binding_path: Path | None = None,
        journal_db: Path | None = None,
        port: int = 9341,
        probe_processes: bool = True,
        probe_tailscale: bool = True,
    ):
        self.store = store
        self.workbench = workbench
        self.binding_path = Path(binding_path) if binding_path else None
        self.port = int(port)
        self._probe_processes_enabled = probe_processes
        self._probe_tailscale_enabled = probe_tailscale
        self._lock = threading.RLock()
        self._proc_cache: tuple[float, set[str]] = (0.0, set())
        self._ts_cache: tuple[float, dict] = (0.0, {})
        self._projection_lock = threading.Lock()
        self._projection = None
        self._expires = 0.0
        self._journal_override = Path(journal_db) if journal_db else None

    def _binding(self) -> dict:
        return _load_binding(self.binding_path)

    def _wake_cfg(self) -> dict:
        cfg = self._binding()
        wake = cfg.get("sample_return_wake") or {}
        return {
            "configured": bool(wake.get("thread") or wake.get("target_id")),
            "target_harness": wake.get("target_harness", "codex"),
            "target_id": str(wake.get("thread") or wake.get("target_id") or ""),
            "codex": wake.get("codex", ""),
            "cursor": wake.get("cursor", ""),
            "interval": int(wake.get("interval", 60)) if wake.get("interval") else 60,
            # Preserve the older API's configured value for clients reading
            # historical journal data. It never gates normal SAMPLE return wakes.
            "pass_limit": _pass_limit(wake.get("pass_limit")),
        }

    def journal(self) -> WakeJournal:
        if self._journal_override is not None:
            return WakeJournal(self._journal_override)
        wake = self._wake_cfg()
        cursor = Path(wake["cursor"]) if wake.get("cursor") else None
        path = journal_path_for(Path(self.store.db), cursor)
        return WakeJournal(path)

    def _processes(self) -> set[str]:
        if not self._probe_processes_enabled:
            return set()
        now = time.monotonic()
        with self._lock:
            ts, cached = self._proc_cache
            if now - ts < 4.0:
                return cached
        fresh = _detect_processes()
        with self._lock:
            self._proc_cache = (now, fresh)
        return fresh

    def _tailscale(self) -> dict:
        if not self._probe_tailscale_enabled:
            return {
                "installed": False,
                "connected": False,
                "ip": None,
                "dns_name": None,
                "serve_active": False,
                "serve_url": None,
                "setup_script": str(Path(__file__).resolve().with_name("tailscale-hud.ps1")),
                "serve_cmd": f"tailscale serve --bg http://127.0.0.1:{self.port}",
            }
        now = time.monotonic()
        with self._lock:
            ts, cached = self._ts_cache
            if cached and now - ts < 20.0:
                return cached
        fresh = _probe_tailscale(self.port)
        with self._lock:
            self._ts_cache = (now, fresh)
        return fresh

    def _load_ledger_rows(self):
        with ledger_projection(self.store.db) as con:
            archive = archive_record(con)
            archive_id = archive['id'] if archive else None
            archive_items = ({r[0] for r in con.execute('SELECT id FROM items WHERE task_id=?', (archive_id,))}
                             if archive else set())
            tables = {
                r[0]
                for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            has_versions = "item_versions" in tables
            has_class = "task_classification" in tables
            has_attention = "workbench_attention" in tables
            has_ws = "dsh_workspace_queues" in tables
            ws_queue_ids = (
                {r[0] for r in con.execute("SELECT queue FROM dsh_workspace_queues").fetchall()}
                if has_ws
                else set()
            )
            parent_links = delivery_plan_parents(con) if "dsh_item_plans" in tables else {}

            c_join = "LEFT JOIN task_classification c ON c.task_id=t.id" if has_class else ""
            c_cols = "c.project_tag, coalesce(c.for_fun, 0) AS for_fun" if has_class else "NULL AS project_tag, 0 AS for_fun"

            item_updated = {
                r[0]: r[1]
                for r in con.execute(
                    "SELECT item_id, max(at) FROM events WHERE item_id IS NOT NULL GROUP BY item_id"
                ).fetchall()
            }
            task_updated = {
                r[0]: r[1]
                for r in con.execute("SELECT task_id, max(at) FROM events GROUP BY task_id").fetchall()
            }

            tasks = []
            provider_attempts = current_attempts(con)
            for r in con.execute(
                f"""SELECT t.id, t.title, t.paused, t.created, {c_cols}
                    FROM tasks t {c_join}
                    ORDER BY t.created DESC"""
            ).fetchall():
                if r['id'] == archive_id:
                    continue
                td = read_task(self.store, con, r['id'], attempts=provider_attempts, include_details=False)
                td["updated"] = task_updated.get(td["id"]) or td["created"]
                tasks.append(td)

            flow_items, flow_summary = {}, None
            cfg = self._binding()
            if (cfg.get("yoncode_screen") is True and cfg.get("sample_return_wake")
                    and Path(cfg["db"]).resolve() == Path(self.store.db).resolve()):
                from supervisor_flow import dashboard
                flow_items, flow_summary = dashboard(con,cfg,time.time())
            items = []
            for task in tasks:
                visible = [i for i in task['items'] if i['state'] != 'superseded']
                visible += [i for i in task['historical_items'] if i['id'] in task['unresolved_history']]
                for item in visible:
                    items.append({**item, 'task_title': task['title'], 'task_created': task['created'],
                                  'flow': flow_items.get(item["id"]),
                                  'project_tag': task.get('project_tag'), 'for_fun': task.get('for_fun'),
                                  'updated': item_updated.get(item['id']) or task['created']})
            items.sort(key=lambda x: -(x["updated"] or 0))
            attention_rows = []
            if has_attention:
                attention_rows = [
                    dict(r)
                    for r in con.execute(
                        """SELECT a.*, t.title AS task_title, i.key AS item_key, i.title AS item_title
                           FROM workbench_attention a
                           JOIN tasks t ON t.id=a.task_id
                           LEFT JOIN items i ON i.id=a.item_id
                           WHERE a.status='open' AND a.generation=i.attempt
                             AND i.state NOT IN ('completed','superseded')
                             AND (? IS NULL OR a.task_id<>?)
                           ORDER BY a.created DESC""", (archive_id, archive_id)
                    ).fetchall()
                ]
            recent_events = [
                dict(r)
                for r in con.execute(
                    """SELECT e.seq, e.task_id, e.item_id, e.action, e.data, e.at,
                              i.key AS item_key, i.title AS item_title
                       FROM events e
                       LEFT JOIN items i ON i.id=e.item_id
                       WHERE e.action IN ('claimed', 'outcome_unknown', 'resolved', 'completed', 'manually_woken', 'deferred')
                         AND (? IS NULL OR e.task_id<>?)
                       ORDER BY e.seq DESC LIMIT 40""", (archive_id, archive_id)
                ).fetchall()
            ]
        return tasks, items, attention_rows, recent_events, parent_links, ws_queue_ids, flow_summary, archive_items

    def snapshot(self, *, scope: str = "light", shared: bool = False) -> dict:
        if scope not in HUD_SCOPES:
            raise ValueError('scope must be ' + ', '.join(HUD_SCOPES))
        # One detached read per stream interval, not one ledger scan for
        # every connected phone, desktop, and simultaneous "show all" request.
        # Direct reads and manual refreshes still get a fresh projection.
        with self._projection_lock:
            if not shared or self._projection is None or time.monotonic() >= self._expires:
                full = self._full_snapshot()
                self._projection = full
                self._expires = time.monotonic() + 2.0
            else:
                full = self._projection
        if scope == 'full':
            return full
        if scope != 'light':
            tasks, desk = scope == 'tasks', scope == 'desk'
            paging = {**full['paging'], 'scope': scope}
            for key in ('lanes', 'items', 'inbox'):
                if not (desk if key == 'inbox' else tasks):
                    paging[key] = {**paging[key], 'returned': 0}
            paging['truncated'] = any(paging[k]['returned'] < paging[k]['total']
                                      for k in ('lanes', 'items', 'inbox'))
            return {**full, 'scope': scope, 'paging': paging,
                    'task_lanes': list(_task_index(full['task_lanes'])) if tasks else [],
                    'attention_inbox': full['attention_inbox'] if desk else [],
                    'running_items': full['running_items'] if desk else [],
                    'flights': full['flights'] if desk else []}
        lanes = [{**lane, "items": lane["items"][:12], "items_returned": min(12, lane["items_total"]),
                  "items_truncated": lane["items_total"] > 12} for lane in full["task_lanes"][:25]]
        inbox = full["attention_inbox"][:40]
        returned = {'lanes': len(lanes), 'inbox': len(inbox), 'items': sum(len(lane["items"]) for lane in lanes)}
        paging = {key: {'total': full['paging'][key]['total'], 'returned': count} for key, count in returned.items()}
        truncated = any(value['total'] > value['returned'] for value in paging.values())
        return {**full, 'scope': 'light', 'attention_inbox': inbox, 'task_lanes': lanes,
                'paging': {**full['paging'], **paging, 'scope': 'light', 'truncated': truncated}}

    def _full_snapshot(self):
        now = time.time()
        # OS process listing and the private Serve check involve subprocesses.
        # They share no ledger data and need not add their latency to the read.
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="hud-probe") as probes:
            processes = probes.submit(self._processes)
            tailscale = probes.submit(self._tailscale)
            tasks, raw_items, attention_rows, recent_events, parent_links, ws_queue_ids, flow_summary, archive_items = self._load_ledger_rows()
            procs, ts = processes.result(), tailscale.result()
        primary_queue_id = self._binding().get("queue", "")
        j = self.journal()
        held_entries = [entry for entry in j.list_held(limit=-1) if entry.get('item_id') not in archive_items]
        recent_wakes = [entry for entry in j.list_recent(limit=30) if entry.get('item_id') not in archive_items]
        counters = {c["item_id"]: c for c in j.list_pass_counters()}
        wake_cfg = self._wake_cfg()

        deps = dependency_progress(raw_items)
        affected = {}
        for _, blockers in deps.values():
            for ident in blockers:
                affected[ident] = affected.get(ident, 0) + 1
        blocked = {r["id"]: r for r in raw_items if r["state"] == "blocked"}

        def reference(row):
            cp = row["checkpoint"] or {}
            execution, event = cp.get("linked_execution"), cp.get("source_event")
            if isinstance(execution, str) and execution and type(event) is int:
                return execution, event

        matches = {}
        for ident, row in blocked.items():
            parent = parent_links.get(row["task_id"], {}).get("delivery", {}).get("id")
            if parent in blocked and reference(row) and reference(row) == reference(blocked[parent]):
                if not blocked[parent]["presentation"]["requires_human"]:
                    matches.setdefault(parent, []).append(ident)
        mirrors = {parent: ids[0] for parent, ids in matches.items()
                   if len(ids) == 1 and ids[0] not in matches}
        summary = {
            "flow": flow_summary,
            "blocked_visible": len(blocked) - len(mirrors),
            "blocked_mirrors": len(mirrors),
            "queued": 0, "dependency_wait": 0, "blocked_dependencies": 0,
            "running": 0,
            "needs_verification": 0,
            "blocked": 0,
            "pending": 0,
            "completed": 0,
            "waiting": 0,
            "investigating": 0,
            "held": len(held_entries),
            "questions": len(attention_rows),
            "total_items": len(raw_items),
        }

        running_items: list[dict] = []
        task_items_map: dict[str, list[dict]] = {}

        for r in raw_items:
            state = r["state"]
            if state in summary:
                summary[state] += 1
            cp = r['checkpoint'] or {}

            project_tag = r.get("project_tag")
            if not project_tag and str(r["key"]).startswith("sample-uat-fix-"):
                project_tag = "SAMPLE"

            counter = counters.get(r["id"]) or {}
            pass_count = int(counter.get("consecutive_passes") or 0)
            limit_cap = _counter_limit(counter, wake_cfg['pass_limit'])
            yoncode_sid = cp.get("yoncode_session")
            identity = _execution_identity(r, cp, now)
            harness = identity["harness"]
            started_at = cp.get("started") or r["updated"]

            receipt_status = "none"
            if cp.get("receipt"):
                receipt = cp["receipt"]
                receipt_status = ("partial" if isinstance(receipt, dict) and
                                  (receipt.get("receipt_issues") or receipt.get("format") == "toolkit.failure.v1"
                                   or any(entry.get("outcome") != "observed" for entry in (receipt.get("results") or [])
                                          if isinstance(entry, dict))) else "ok")
            elif cp.get("receipt_error"):
                receipt_status = "error"
            elif cp.get("error"):
                receipt_status = "interrupted"
            elif cp.get("reply"):
                receipt_status = "raw"

            display_state = state
            if state == "pending":
                unmet, blockers = deps[r["id"]]
                display_state = "blocked_dependencies" if blockers else "dependency_wait" if unmet else "queued"
                summary[display_state] += 1
            elif r["id"] in mirrors:
                display_state = "blocked_mirror"
            compact_item = {
                "display_state": display_state,
                "id": r["id"],
                "task_id": r["task_id"],
                "task_title": r["task_title"],
                "key": r["key"],
                "title": r["title"],
                "state": state,
                "presentation": r['presentation'],
                "flow": r["flow"],
                "supervision": r['supervision'],
                "historical": r.get('historical', False),
                "project_tag": project_tag or ("做着好玩" if r.get("for_fun") else "未分项目"),
                **identity,
                "worker": r["worker"] or (harness if harness != "unknown" else "来源待确认"),
                "attempt": r["attempt"],
                "updated": r["updated"],
                "started_at": started_at if state == "running" else None,
                "lease_until": r["lease_until"],
                "yoncode_session": yoncode_sid,
                "receipt_status": receipt_status,
                "pass_count": pass_count,
                "limit_cap": limit_cap,
                "limit_enabled": limit_cap is not None and limit_cap > 0,
                "held": bool(counter.get("held_reason")),
                "summary": r['presentation']['reason'],
            }
            task_items_map.setdefault(r["task_id"], []).append(compact_item)

            if state == "running":
                running_items.append(compact_item)

        # Every responsibility count and corresponding list uses this same set
        # of independent originals. An unplanned goal is a task subject, never
        # a fabricated work item or executor.
        by_id = {it['id']: it for rows in task_items_map.values() for it in rows}
        subjects = list(by_id.values())
        for task in tasks:
            if not task_items_map.get(task['id']):
                subjects.append({'id': None, 'task_id': task['id'], 'key': '',
                    'title': task['title'], 'task_title': task['title'],
                    'project_tag': task.get('project_tag') or '未分项目',
                    'state': task['state'], 'presentation': task['presentation'],
                    'updated': task['updated'], 'historical': False})
        summary.update(presentation_counts([it['presentation'] for it in subjects]))
        # Never add a zero-item parent to work-item counts. Parents and items
        # have distinct denominators and are projected from this same snapshot.
        item_counts = presentation_counts([it['presentation'] for it in by_id.values()])
        parent_counts = presentation_counts([task['presentation'] for task in tasks])
        summary.update(status_counts=item_counts['status_counts'],
                       status_count_unit='independent_work_item',
                       parent_task_status_counts=parent_counts['status_counts'],
                       one_shot_queued=item_counts['one_shot_queued'],
                       dispatch_ready=item_counts['dispatch_ready'],
                       archived_total=item_counts['archived_total'])
        summary['unplanned_tasks'] = sum(it['id'] is None and it['state'] != 'superseded'
                                         and it['presentation']['independent'] for it in subjects)
        summary['unresolved_history'] = sum(bool(it.get('historical')) for it in subjects)
        attention_inbox = []
        represented = set()
        for it in subjects:
            p = it['presentation']
            if not p['requires_human'] and it.get('display_state') in ('dependency_wait', 'blocked_dependencies'):
                continue
            if it['id'] in mirrors:
                continue
            if not p['independent'] and it['state'] != 'blocked':
                continue
            kind = ('human' if p['requires_human'] else
                    ('review' if it['state'] == 'needs_verification' else 'agent')
                    if p.get('requires_agent') else None)
            if not kind and it['state'] == 'blocked':
                kind = 'agent'
            if not kind:
                continue
            subject_key = it['id'] or 'task:' + it['task_id']
            represented.add(it['id'])
            attention_inbox.append({
                'affected_pending': affected.get(it['id'], 0),
                'mirrored_items': [parent for parent, child in mirrors.items() if child == it['id']],
                'kind': kind, 'priority': 1 if kind == 'human' else 3 if kind == 'review' else 2,
                'id': kind + ':' + subject_key, 'item_id': it['id'], 'task_id': it['task_id'],
                'key': it['key'], 'title': it['title'], 'project_tag': it.get('project_tag'),
                'harness': it.get('harness'), 'dispatcher': it.get('dispatcher'),
                'presentation': p, 'handoff_id': p['handoff_id'],
                'human_action': p['human_action'], 'summary': p['reason'],
                'receipt_status': it.get('receipt_status'), 'pass_count': it.get('pass_count', 0),
                'limit_cap': it.get('limit_cap', wake_cfg['pass_limit']), 'at': it['updated'],
            })
        for h in held_entries:
            original = by_id.get(h.get('item_id'))
            p = original['presentation'] if original else {
                'code': 'need_help', 'label': '待 Agent 处理', 'disposition': 'need_help',
                'reason': '自动接力已触及既有次数限制。',
                'next_action': '核对原任务进展和接力记录后再处理。',
                'independent': False, 'requires_human': False, 'handoff_id': None,
            }
            p = {**p, 'independent': False, 'requires_human': False, 'handoff_id': None, 'human_action': None}
            attention_inbox.append({
                'kind': 'held', 'priority': 0, 'id': 'held:' + h['id'], 'entry_id': h['id'],
                'maintenance': True,
                'item_id': h.get('item_id'), 'task_id': original.get('task_id') if original else None,
                'key': h.get('item_key') or '', 'title': h.get('item_title') or '自动接力已暂停',
                'target_harness': h.get('target_harness'), 'target_id': h.get('target_id'),
                'pass_count': h.get('pass_count', 0),
                'limit_cap': _counter_limit(counters.get(h.get('item_id')) or {}, wake_cfg['pass_limit']),
                'seqs': h.get('seqs', []), 'presentation': p, 'summary': p['reason'],
                'at': h.get('created_at', now),
            })
        for q in attention_rows:
            original = by_id.get(q.get('item_id'))
            if not original or q.get('item_id') in represented or not original['presentation']['independent']:
                continue
            p = original['presentation']
            p = {**p, 'independent': False, 'requires_human': False, 'handoff_id': None, 'human_action': None}
            attention_inbox.append({
                'kind': 'question', 'priority': 2, 'id': 'question:' + q['id'],
                'maintenance': True,
                'attention_id': q['id'], 'task_id': q['task_id'], 'item_id': q.get('item_id'),
                'key': q.get('item_key') or '', 'title': q.get('item_title') or q.get('task_title'),
                'presentation': p, 'summary': p['reason'], 'legacy_question': q.get('question'),
                'context': _short_text(q.get('context') or '', 220), 'at': q.get('created', now),
            })
        attention_inbox.sort(key=lambda x: (x['priority'], -(x.get('at') or 0)))

        # Build project/task timeline groups (prioritize active/SAMPLE tasks with real items)
        task_lanes: list[dict] = []
        for t in tasks:
            t_items = task_items_map.get(t["id"], [])
            counts = {"running": 0, "needs_verification": 0, "blocked": 0, "pending": 0, "completed": 0,
                      "waiting": 0, "investigating": 0}
            for it in t_items:
                if it["state"] != it["display_state"]:
                    key = it["display_state"]
                    counts[key] = counts.get(key, 0) + 1
                if it["state"] in counts:
                    counts[it["state"]] += 1
            total = len(t_items)
            done = counts["completed"]
            active_score = counts["running"] * 10 + counts["blocked"] * 5 + counts["needs_verification"] * 3 + counts["pending"]
            proj = t.get("project_tag") or ("做着好玩" if t.get("for_fun") else "未分项目")
            sorted_items = sorted(
                t_items,
                key=lambda x: (
                    {"running": 0, "blocked": 1, "needs_verification": 2, "pending": 3, "completed": 4}.get(x["state"], 5),
                    -(x["updated"] or 0),
                ),
            )
            lane_kind = (
                "执行队列"
                if (t["id"] == primary_queue_id or t["id"] in ws_queue_ids)
                else ("私有计划" if t["id"] in parent_links else ("Issue Intake" if "intake" in t["title"].lower() else "跟踪任务"))
            )
            task_lanes.append(
                {
                    "id": t["id"],
                    "title": t["title"],
                    "state": t["state"],
                    "presentation": t['presentation'],
                    **presentation_counts([it['presentation'] for it in t_items] or [t['presentation']]),
                    "lane_kind": lane_kind,
                    "project_tag": proj,
                    "parent_delivery": parent_links.get(t["id"]),
                    "total": total,
                    "done": done,
                    "counts": counts,
                    "updated": t["updated"],
                    "current_total": t['total'],
                    "unresolved_history": len(t['unresolved_history']),
                    "items_total": len(sorted_items),
                    "items_returned": len(sorted_items),
                    "items_truncated": False,
                    "active_score": active_score,
                    "items": sorted_items,
                }
            )
        # Aggregate before light snapshots discard lanes and item rows.
        project_counts = {}
        for lane in task_lanes:
            if not lane["items_total"]:
                continue
            totals = project_counts.setdefault(lane["project_tag"], {})
            for status, count in lane["status_counts"].items():
                totals[status] = totals.get(status, 0) + count

        task_lanes.sort(key=lambda x: (-1 if x["counts"]["running"] > 0 else 0, -(x["active_score"]), -(x["updated"] or 0)))

        # Build unified flight / wake activity stream
        flights: list[dict] = []
        for w in recent_wakes:
            flights.append(
                {
                    "kind": "wake",
                    "id": w["id"],
                    "from": w["source_harness"],
                    "to": w["target_harness"],
                    "target_id": w["target_id"],
                    "mode": w["mode"],
                    "status": w["status"],
                    "original_review_counts": w.get("original_review_counts", {}),
                    "item_id": w.get("item_id"),
                    "item_key": w.get("item_key") or "",
                    "title": w.get("item_title") or w.get("item_key") or "唤醒消息",
                    "seqs": w.get("seqs", []),
                    "pass_count": w.get("pass_count", 0),
                    "detail": _short_text(w.get("detail") or w.get("message") or "", 200),
                    "at": w["updated_at"],
                }
            )
        for ev in recent_events[:20]:
            action = ev["action"]
            if action == "claimed":
                src, dst, label = "toolkit", "yoncode", "派单认领"
            elif action == "outcome_unknown":
                src, dst, label = "yoncode", "ledger", "回传落账"
            elif action == "resolved":
                src, dst, label = "codex", "ledger", "复核结论"
            elif action == "completed":
                src, dst, label = "codex", "ledger", "验收通过"
            elif action == "manually_woken":
                src, dst, label = "human", "yoncode", "人工唤醒"
            else:
                src, dst, label = "toolkit", "ledger", action
            flights.append(
                {
                    "kind": "event",
                    "id": f"ev:{ev['seq']}",
                    "seq": ev["seq"],
                    "from": src,
                    "to": dst,
                    "mode": action,
                    "status": "delivered",
                    "item_id": ev.get("item_id"),
                    "item_key": ev.get("item_key") or "",
                    "title": ev.get("item_title") or ev.get("item_key") or label,
                    "detail": label,
                    "at": ev["at"],
                }
            )
        flights.sort(key=lambda x: -(x.get("at") or 0))
        flights = flights[:35]

        # Execution, review backlog, and dispatcher health are distinct signals.
        executing = [it for it in running_items if it["execution_status"] == "running"]
        execution_counts = {name: sum(it["harness"] == name for it in executing)
                            for name in ("codex", "yoncode", "antigravity", "unknown")}
        unconfirmed_counts = {name: sum(it["harness"] == name and it["execution_status"] != "running"
                                       for it in running_items)
                              for name in execution_counts}
        managed_count = sum(it["dispatcher"] == "dsh" for it in executing)
        summary["executing"] = len(executing)
        summary["unconfirmed_running"] = len(running_items) - len(executing)
        summary["unknown_provider_running"] = execution_counts["unknown"]
        codex_running = any(p in procs for p in ("chatgpt.exe", "codex.exe"))
        yoncode_running = any(p in procs for p in ("yoncode-cli.exe", "yoncode.exe")) or bool(execution_counts["yoncode"])
        agy_running = any(p in procs for p in ("antigravity.exe", "language_server.exe")) or bool(
            os.environ.get("ANTIGRAVITY_LS_ADDRESS")
        )
        dsh_running = any("dsh" in p for p in procs)

        last_codex_wake = next((w for w in recent_wakes if w["target_harness"] == "codex"), None)
        review_count = flow_summary["counts"]["astra"] if flow_summary else summary["needs_verification"]
        attention_count = (flow_summary["counts"]["human"]+flow_summary["counts"]["unowned"]
                           if flow_summary else summary["held"]+review_count)
        harnesses = [
            {
                **HARNESS_ABILITIES["codex"],
                "online": codex_running or bool(execution_counts["codex"]),
                "status": "running" if execution_counts["codex"] else "attention"
                if attention_count or review_count
                else ("idle" if codex_running else "offline"),
                "active_count": execution_counts["codex"],
                "active_count_kind": "execution",
                "unconfirmed_count": unconfirmed_counts["codex"],
                "review_count": review_count,
                "attention_count": attention_count,
                "target_id": wake_cfg["target_id"] if wake_cfg["target_harness"] == "codex" else "",
                "detail": (
                    f"监督复核 {review_count} · 需要关注 {attention_count}" if flow_summary else
                    f"SAMPLE 监督会话 · 待复核 {summary['needs_verification']} · 熔断 {summary['held']}"
                    if wake_cfg["configured"]
                    else "未配置唤醒会话"
                ),
                "last_activity": last_codex_wake["updated_at"] if last_codex_wake else None,
            },
            {
                **HARNESS_ABILITIES["yoncode"],
                "online": yoncode_running,
                "status": "running"
                if execution_counts["yoncode"]
                else ("attention" if summary["blocked"] > 0 else ("idle" if yoncode_running else "offline")),
                "active_count": execution_counts["yoncode"],
                "active_count_kind": "execution",
                "unconfirmed_count": unconfirmed_counts["yoncode"],
                "review_count": 0,
                "attention_count": summary["blocked"],
                "target_id": "bridge.py serve",
                "detail": (
                    f"执行中 {execution_counts['yoncode']} 项 · 执行待确认 {unconfirmed_counts['yoncode']} · 阻塞 {summary['blocked']} · 排队 {summary['pending']}"
                ),
                "last_activity": max((it["updated"] for it in executing if it["harness"] == "yoncode"), default=None),
            },
            {
                **HARNESS_ABILITIES["antigravity"],
                "online": agy_running or bool(execution_counts["antigravity"]),
                "status": "running" if execution_counts["antigravity"] else "idle" if agy_running else "offline",
                "active_count": execution_counts["antigravity"],
                "active_count_kind": "execution",
                "unconfirmed_count": unconfirmed_counts["antigravity"],
                "review_count": 0,
                "attention_count": 0,
                "target_id": os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""),
                "detail": "支持 ConversationService 建新会话" if agy_running else "未检测到本地服务",
                "last_activity": None,
            },
            {
                **HARNESS_ABILITIES["dsh"],
                "label": "DSH 调度器",
                "role": "Dispatcher",
                "online": dsh_running,
                "status": "unknown",
                "active_count": managed_count,
                "active_count_kind": "managed_execution",
                "unconfirmed_count": sum(it["dispatcher"] == "dsh" and it["execution_status"] != "running"
                                         for it in running_items),
                "review_count": 0,
                # Image names cannot establish health of Python bridge.py.
                "scheduler_status": "unconfirmed",
                "attention_count": 0,
                "target_id": "dsh-yonclaw-tasks",
                "detail": f"调度器状态待确认 · 托管执行 {managed_count} 项（已计入对应执行端）· 进程名探测不能确认 bridge.py 健康",
                "last_activity": None,
            },
        ]
        if execution_counts["unknown"] or unconfirmed_counts["unknown"]:
            harnesses.append({
                "id": "unknown", "label": "来源待确认", "role": "Unknown",
                "color": "#94a3b8", "online": False, "status": "unknown",
                "active_count": execution_counts["unknown"], "active_count_kind": "execution",
                "unconfirmed_count": unconfirmed_counts["unknown"], "review_count": 0,
                "attention_count": execution_counts["unknown"] + unconfirmed_counts["unknown"],
                "detail": "账本有执行记录，但缺少可确认的执行端归属；未计入其他执行端。",
                "target_id": "", "last_activity": None,
            })

        returned_items = sum(len(lane['items']) for lane in task_lanes)
        paging = {
            'scope': 'full', 'full_url': '/api/hud/snapshot?scope=full',
            'lanes': {'total': len(task_lanes), 'returned': len(task_lanes)},
            'items': {'total': len(raw_items), 'returned': returned_items},
            'inbox': {'total': len(attention_inbox), 'returned': len(attention_inbox)},
            'truncated': returned_items < len(raw_items),
        }
        human = [row for row in attention_inbox if row['kind'] == 'human']
        def link(row, id_key):
            return {'id': row[id_key], 'title': row['title'], 'project': row.get('project_tag'),
                    'at': row.get('updated') or row.get('at')}

        # Sample *before* truncating lanes. A busy project can otherwise push
        # the only active item or an entire stage out of the phone overview.
        highlights = {status: [] for status in summary['status_counts']}
        for item in sorted(by_id.values(), key=lambda row: row['updated'] or 0, reverse=True):
            presentation = item['presentation']
            bucket = highlights.get(presentation.get('status_code'))
            if bucket is not None and presentation['independent'] and len(bucket) < 5:
                bucket.append(link(item, 'id'))
        core_payload = {
            'decisions': [{**link(row, 'item_id'), 'card_id': row['id'],
                           'question': (row.get('human_action') or {}).get('human_action'),
                           'recommendation': (row.get('human_action') or {}).get('recommendation')}
                          for row in human],
            'recent': highlights['done'][:3],
            'highlights': highlights,

            "summary": summary,
            "paging": paging,
            "execution_scope": {
                'kind': 'tracked', 'label': '账本托管执行', 'includes_untracked': False,
                'description': '仅统计与当前账本请求匹配的托管执行；未关联账本的直接启动不在此计数中。',
            },
            "harnesses": harnesses,
            "attention_inbox": attention_inbox,
            "running_items": running_items,
            "project_counts": project_counts,
            "task_lanes": task_lanes,
            "flights": flights,
            "wake_config": {
                "configured": wake_cfg["configured"],
                "target_harness": wake_cfg["target_harness"],
                "target_id": wake_cfg["target_id"],
                "pass_limit": wake_cfg["pass_limit"],
                "pass_limit_enabled": wake_cfg['pass_limit'] is not None and wake_cfg['pass_limit'] > 0,
                "effective_pass_limit": None,
                "effective_pass_limit_enabled": False,
                "interval": wake_cfg["interval"],
            },
            "tailscale": ts,
        }
        revision = hashlib.sha1(
            json.dumps(core_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]
        # The browser advances elapsed time locally. Derive this compatibility
        # field after revisioning so the passing of a second is not an event.
        for item in by_id.values():
            started = item.pop("started_at")
            item["elapsed_seconds"] = max(0, int(now - float(started))) if started else None
        return {
            "schema": "yonclaw.hud.v1",
            "scope": "full",
            "revision": revision,
            "generated_at": now,
            **core_payload,
        }

    def judgment_feedback(self, *, item_id, decision_seq, vote, reason, scope):
        if type(decision_seq) is not int:
            raise ValueError("请选择原判断。")
        with self.store.read_snapshot() as con:
            item = self.store.row(con, "items", item_id)
            if archive_record(con, item["task_id"]) or not _judgments(con, item_id, decision_seq):
                raise ValueError("未找到这条原单判断。")
            tag = self.store._classification(con, item["task_id"])["project_tag"] or ""
            module = json.loads(item["payload"]).get("module") or ""
        return self.journal().record_judgment(item_id, decision_seq, tag, module, vote, reason, scope)

    def item_detail(self, item_id: str) -> dict:
        with read_connection(self.store) as con:
            row = con.execute(
                """SELECT i.*, t.title AS task_title, t.created AS task_created
                   FROM items i JOIN tasks t ON t.id=i.task_id
                   WHERE i.id=?""",
                (item_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"未找到任务项: {item_id}")
            archive = archive_record(con, row['task_id'])
            if archive:
                return {'id': row['id'], 'task_id': row['task_id'], 'task_title': row['task_title'],
                        'key': row['key'], 'title': row['title'], 'state': 'archived',
                        'presentation': archive_presentation(row['id'], 'item'), 'execution_status': 'inactive',
                        'supervision': {}, 'archive': {**archive, 'recorded_state': row['state']},
                        'events': [dict(e) for e in con.execute('''SELECT seq,action,at FROM events
                                   WHERE item_id=? ORDER BY seq DESC''', (item_id,))]}
            task = self.store.row(con, 'tasks', row['task_id'])
            metadata = con.execute('SELECT obsolete,superseded_by FROM item_versions WHERE item_id=?', (item_id,)).fetchone()
            projected = {**dict(row), 'historical': bool(metadata and (metadata['obsolete'] or metadata['superseded_by']))}
            projected = decorate_item(self.store, con, projected, task, current_attempts(con, item_id))
            judgments = _judgments(con, item_id)
            tag = self.store._classification(con, row["task_id"])["project_tag"]
            from sample_original import history as diagnostic_history
            attached = diagnostic_history(con,row["task_id"],item_id)
            history = trail(con, item_id)
            flow = None
            cfg = self._binding()
            if (cfg.get("yoncode_screen") is True and cfg.get("sample_return_wake")
                    and Path(cfg["db"]).resolve() == Path(self.store.db).resolve()):
                from supervisor_flow import dashboard
                flow = dashboard(con,cfg,time.time())[0].get(item_id)
            events = [
                dict(r)
                for r in con.execute(
                    "SELECT seq, action, data, at FROM events WHERE item_id=? ORDER BY seq DESC LIMIT 20",
                    (item_id,),
                ).fetchall()
            ]
        d = dict(row)
        payload = json.loads(d.get("payload") or "{}")
        checkpoint = json.loads(d.get("checkpoint") or "{}")
        evidence = json.loads(d.get("evidence") or "{}")
        if isinstance(checkpoint.get("reply"), str) and len(checkpoint["reply"]) > 16000:
            checkpoint["reply"] = checkpoint["reply"][:16000] + "\n…(已截断，完整内容请看账本)"
        j = self.journal()
        feedback = j.item_feedback(item_id)
        for judgment in judgments:
            judgment["feedback"] = feedback.get(judgment["seq"])
        counter = j.get_pass_counter(item_id)
        if counter is not None:
            cap = _counter_limit(counter, self._wake_cfg()['pass_limit'])
            counter = {**counter, 'limit_cap': cap, 'limit_enabled': cap is not None and cap > 0}
        wakes = [w for w in j.list_recent(limit=50) if w.get("item_id") == item_id or d["key"] in (w.get("item_key") or "")]
        latest_at = events[0]["at"] if events else d.get("task_created")
        return {
            "id": d["id"],
            "task_id": d["task_id"],
            "task_title": d["task_title"],
            "key": d["key"],
            "title": d["title"],
            "state": d["state"],
            "presentation": projected['presentation'],
            "flow": flow,
            "supervision": projected['supervision'],
            "execution_status": projected['execution_status'],
            "worker": d["worker"],
            "attempt": d["attempt"],
            "created": d.get("task_created"),
            "updated": latest_at,
            "brief": payload.get("brief", ""),
            "criteria": payload.get("criteria", ""),
            "judgments": judgments,
            "project_tag": tag,
            "module": payload.get("module"),
            "checkpoint": checkpoint,
            "evidence": evidence,
            "pass_counter": counter,
            "history": history,
            "diagnostic_history": attached,
            "goal": task.get('goal'),
            "events": [
                {"seq": e["seq"], "action": e["action"], "at": e["at"], "data": json.loads(e["data"] or "{}")}
                for e in events
            ],
            "wakes": wakes[:15],
            "original_return_reviews": j.item_return_reviews(item_id),
        }

    def _check_original_wake(self, item_id):
        if item_id:
            from sample_original import ensure_original
            with read_connection(self.store) as con:
                item = con.execute("SELECT id,task_id,payload FROM items WHERE id=?",(item_id,)).fetchone()
                if item:
                    ensure_original(con,item)

    def release_held(self, entry_id: str, *, send_now: bool = True, note: str = "", deliver_fn=None) -> dict:
        j = self.journal()
        entry = j.get_entry(entry_id)
        if not entry:
            raise KeyError(f"未找到暂扣记录: {entry_id}")
        if send_now:
            self._check_original_wake(entry.get("item_id"))
        if not j.transition_held(entry_id, "released", f"人工放行并清零计数{(' · ' + note) if note else ''}"):
            return {"released": None, "sent": None, "already_resolved": True}
        if entry.get("item_id"):
            j.reset_pass_limit(entry["item_id"], entry.get("item_key") or "", entry.get("item_title") or "")
        sent = None
        if send_now:
            wake_cfg = self._wake_cfg()
            msg = entry["message"]
            if note.strip():
                msg = f"{msg}\n【人工放行备注】{note.strip()}"
            sent = send_journaled_wake(
                j,
                target_harness=entry["target_harness"],
                target_id=entry["target_id"],
                message=msg,
                source_harness="human",
                mode="release",
                item_id=entry.get("item_id"),
                item_key=entry.get("item_key"),
                item_title=entry.get("item_title"),
                seqs=entry.get("seqs") or [],
                pass_count=0,
                deduplicate=False,
                deduplicate_events=True,
                codex_exe=wake_cfg.get("codex"),
                deliver_fn=deliver_fn,
            )
        return {"released": entry_id, "sent": sent}

    def dismiss_held(self, entry_id: str) -> dict:
        j = self.journal()
        entry = j.get_entry(entry_id)
        if not entry:
            raise KeyError(f"未找到暂扣记录: {entry_id}")
        if not j.transition_held(entry_id, "dismissed", "人工忽略并清零熔断状态"):
            return {"dismissed": None, "entry": j.get_entry(entry_id), "already_resolved": True}
        if entry.get("item_id"):
            j.reset_pass_limit(entry["item_id"], entry.get("item_key") or "", entry.get("item_title") or "")
        return {"dismissed": entry_id, "entry": j.get_entry(entry_id)}

    def reset_pass_limit(self, item_id: str) -> dict:
        return self.journal().reset_pass_limit(item_id)

    def send_manual_wake(
        self,
        *,
        message: str,
        target_harness: str | None = None,
        target_id: str | None = None,
        item_id: str | None = None,
        item_key: str | None = None,
        deliver_fn=None,
    ) -> dict:
        self._check_original_wake(item_id)
        text_msg = (message or "").strip()
        if not text_msg:
            raise ValueError("唤醒消息不能为空")
        wake_cfg = self._wake_cfg()
        harness = (target_harness or wake_cfg["target_harness"] or "codex").strip().lower()
        tid = (target_id or wake_cfg["target_id"] or "").strip()
        if not tid and harness == "codex":
            raise ValueError("未配置目标 Codex 会话 ID")
        j = self.journal()
        if item_id:
            j.reset_pass_limit(item_id, item_key or "")
        return send_journaled_wake(
            j,
            target_harness=harness,
            target_id=tid or harness,
            message=text_msg,
            source_harness="human",
            mode="manual",
            item_id=item_id,
            item_key=item_key,
            item_title=item_key or "人工 HUD 唤醒",
            seqs=[],
            pass_count=0,
            deduplicate=False,
            codex_exe=wake_cfg.get("codex"),
            deliver_fn=deliver_fn,
        )

    def reply_attention(self, *, attention_id: str | None = None, task_id: str | None = None, item_id: str | None = None, handoff_id: str | None = None, text: str) -> dict:
        answer = (text or "").strip()
        if not answer:
            raise ValueError("回复内容不能为空")
        if handoff_id:
            binding = self.binding_path or _default_binding_path()
            dsh = str(Path(__file__).resolve().parents[1] / "dsh")
            if dsh not in sys.path:
                sys.path.insert(0, dsh)
            from recovery_dispatch import queue_hud_command

            def direct(con, job, command):
                if not binding:
                    raise ValueError("找不到原调度配置，指令未发送。")
                return queue_hud_command(self.store, con, binding, job, command)

            handoff = self.store._answer_handoff(handoff_id, answer, direct=direct)
            return {'submitted': True, 'queued': True, 'handoff': handoff,
                    'message': '已排队发送到原会话，内存不足时会自动等待。'}
        if item_id:
            self.journal().reset_pass_limit(item_id)
        if attention_id and self.workbench is not None:
            if not task_id:
                with self.store.tx() as con:
                    row = con.execute("SELECT task_id FROM workbench_attention WHERE id=?", (attention_id,)).fetchone()
                    if row:
                        task_id = row["task_id"]
            if task_id:
                return self.workbench.act("submit", {"task_id": task_id, "attention_id": attention_id, "text": answer})
        if item_id:
            woken = self.store.wake_item(item_id, answer)
            return {"woken": True, "item": woken}
        raise ValueError("需要提供 attention_id 或 item_id")
