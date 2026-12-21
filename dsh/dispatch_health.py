"""Typed scheduling observations and coalesced hints for one existing DSH loop."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import random
import sqlite3
import threading
import time


class State(str, Enum):
    IDLE = "idle"
    DISPATCHED = "dispatched"
    CONTENDED = "contended"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


@dataclass(frozen=True)
class Result:
    state: State
    reason: str = ""
    retry_at: float | None = None


class WakeLatch:
    """Hints do not store work. The authoritative ledger is always rescanned."""
    def __init__(self):
        self._change = threading.Condition()
        self._sequence = 0

    def cursor(self):
        with self._change:
            return self._sequence

    def signal(self):
        with self._change:
            self._sequence += 1
            self._change.notify_all()

    def wait(self, since, timeout):
        with self._change:
            return self._change.wait_for(lambda: self._sequence != since, timeout)


def classify(error):
    if isinstance(error, sqlite3.Error):
        full_code = getattr(error, "sqlite_errorcode", None)
        code = full_code & 0xff if type(full_code) is int else None
        if code == sqlite3.SQLITE_BUSY:
            return State.CONTENDED, getattr(error, "sqlite_errorname", "SQLITE_BUSY")
        if code == sqlite3.SQLITE_LOCKED:
            return State.ERROR, "SQLITE_LOCKED"
        if code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR,
                    sqlite3.SQLITE_FULL, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            return State.UNAVAILABLE, getattr(error, "sqlite_errorname", "SQLITE_UNAVAILABLE")
        return State.ERROR, getattr(error, "sqlite_errorname", "sqlite_error")
    if isinstance(error, OSError):
        return State.UNAVAILABLE, type(error).__name__
    return State.ERROR, type(error).__name__


class Monitor:
    def __init__(self, *, clock=time.monotonic, jitter=random.uniform):
        self.clock, self.jitter = clock, jitter
        self._lanes = {}

    def invoke(self, label, operation, *, control=False):
        lane = self._lanes.setdefault(label, {"calls": 0, "busy": 0, "consecutive_busy": 0})
        start = self.clock()
        if (last := lane.get("result")) and last.state is State.CONTENDED and last.retry_at > start:
            return last
        lane["calls"] += 1
        try:
            value = operation()
            if isinstance(value, Result):
                result = value
            elif control:
                result = Result(State.IDLE, "control_scan_completed")
            elif value is True:
                # This is a local scheduling event, not provider/tool/business proof.
                result = Result(State.DISPATCHED, "worker_thread_started")
            else:
                # A compatibility bool cannot distinguish zero eligible items
                # from unknown, policy-gated, or paused candidates.
                result = Result(State.UNAVAILABLE, "eligibility_unreported")
        except Exception as error:
            state, reason = classify(error)
            result = Result(state, reason)
        end = self.clock()
        lane["last_scan_duration"] = end - start
        if result.state is State.CONTENDED:
            lane["busy"] += 1
            lane["consecutive_busy"] += 1
            cap = min(2.0, 0.2 * 2**min(lane["consecutive_busy"] - 1, 5))
            result = Result(State.CONTENDED, result.reason, end + self.jitter(cap / 2, cap))
        else:
            lane["consecutive_busy"] = 0
            if result.state in (State.DISPATCHED, State.IDLE, State.BLOCKED) or result.reason == "eligibility_unreported":
                lane["last_successful_scan"] = end
            if result.state is State.DISPATCHED:
                lane["last_dispatch"] = end
        lane["result"] = result
        return result

    def retry_delay(self, fallback=2):
        now = self.clock()
        delays = [lane["result"].retry_at - now for lane in self._lanes.values()
                  if lane["result"].state is State.CONTENDED and lane["result"].retry_at > now]
        return min([fallback, *delays])

    def snapshot(self):
        return {label: {**lane, "result": {"state": lane["result"].state.value,
                    "reason": lane["result"].reason, "retry_at_monotonic": lane["result"].retry_at}}
                for label, lane in self._lanes.items()}
