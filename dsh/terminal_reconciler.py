"""One bounded owner-side scan of the existing native terminal return spool."""

from collections import OrderedDict
import sqlite3
from threading import Lock
import time

from receipt_spool import ReceiptSpool, artifact_digest


class ActiveReturns:
    """One-process guard; a crashed process leaves durable artifacts scannable."""
    def __init__(self):
        self._lock, self._ids = Lock(), set()

    def enter(self, request):
        with self._lock:
            self._ids.add(request)

    def exit(self, request):
        with self._lock:
            self._ids.discard(request)

    def contains(self, request):
        with self._lock:
            return request in self._ids


class TerminalReconciler:
    def __init__(self, db, executor, authority, *, one_shot_route=None):
        self.spool = ReceiptSpool(db)
        self.executor = executor
        self.authority = authority
        self.one_shot_route = one_shot_route
        self.active_returns = ActiveReturns()
        self.cursor = ""
        self._notified = OrderedDict()

    def _committed_hint(self, event, digest):
        """Report an exact ledger commit independently of local archive cleanup."""
        same = self._notified.get(event) == digest
        self._notified[event] = digest
        self._notified.move_to_end(event)
        if len(self._notified) > 1024:
            self._notified.popitem(last=False)
        return not same

    def scan(self, limit=8, *, wait=0):
        from ledger_commands import LedgerCommand
        from ledger_terminal_ingest import COMMAND_KIND, ONE_SHOT_KIND

        counts = {"recorded": 0, "review": 0, "committed": 0, "pending": 0, "invalid": 0,
                  "outside_scope": 0, "contended": 0, "unavailable": 0}
        for req in self.spool.pending(limit, self.cursor):
            self.cursor = req
            if self.active_returns.contains(req):
                # An already returned worker is still completing legacy
                # checkpoint/abandon. Do not race the same native transition.
                counts["pending"] += 1
                continue
            try:
                artifact = self.spool.read(req)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                # No secret, artifact payload, absolute path, or untrusted
                # exception text in operator health diagnostics.
                counts["invalid"] += 1
                continue
            specialized, owning_queue = False, None
            if self.one_shot_route is not None:
                try:
                    specialized, owning_queue = self.one_shot_route(artifact)
                except sqlite3.Error as exc:
                    code = getattr(exc, "sqlite_errorcode", None)
                    counts["contended" if type(code) is int and code & 255 == sqlite3.SQLITE_BUSY
                           else "unavailable"] += 1
                    continue
            if specialized:
                if owning_queue not in self.authority.task_ids:
                    counts["outside_scope"] += 1
                    continue
                command = LedgerCommand(ONE_SHOT_KIND, artifact["event_id"], owning_queue,
                                        params={"observation": artifact})
            else:
                if artifact["task_id"] not in self.authority.task_ids:
                    counts["outside_scope"] += 1
                    continue
                command = LedgerCommand(
                    kind=COMMAND_KIND, operation_id=artifact["event_id"], task_id=artifact["task_id"],
                    item_id=artifact["item_id"], expected_generation=artifact["generation"], request_id=req,
                    params={"observation": artifact},
                )
            # A prior asynchronous submit may already have committed. Read
            # its outcome before another submit; a mere timeout is not failure.
            result = self.executor.status(command.operation_id, self.authority)
            prior = result
            if (prior.status == "pending" or (prior.status == "contended"
                    and (prior.retry_at is None or prior.retry_at <= time.time()))):
                result = self.executor.submit(command, self.authority, wait=wait)
                # Starting an asynchronous retry is not evidence pressure
                # ended. Preserve the last BUSY observation until an exact
                # committed receipt or another terminal result supersedes it.
                if prior.status == "contended" and result.status in ("pending", "backpressure"):
                    result = prior
            if result.status == "committed":
                value = result.value or {}
                disposition = value.get("disposition")
                if (disposition not in ("recorded", "review") or value.get("event_id") != artifact["event_id"]
                        or value.get("request_id") != req or value.get("generation") != artifact["generation"]
                        or value.get("artifact_sha256") != artifact_digest(artifact)):
                    counts["invalid"] += 1
                    continue
                # Windows can temporarily deny file rename or deletion even
                # after this exact mutation committed. That cannot withhold
                # the downstream capacity wake or justify re-invocation.
                counts["committed"] += self._committed_hint(value["event_id"], value["artifact_sha256"])
                try:
                    self.spool.acknowledge(req, disposition, value["artifact_sha256"])
                except FileNotFoundError:
                    pass  # E.g. an active peer already archived the exact result.
                except ValueError:
                    counts["invalid"] += 1
                    continue
                except OSError:
                    counts["unavailable"] += 1
                    continue
                counts[disposition] += 1
            elif result.status in ("rejected", "conflict"):
                # No verified operation receipt; retain the exact bytes for
                # recovery and auditable investigation, never auto-accept.
                counts["invalid"] += 1
            elif result.status in ("pending", "backpressure"):
                counts["pending"] += 1
            elif result.status == "contended":
                counts["contended"] += 1
            else:
                counts["unavailable"] += 1
        return counts
