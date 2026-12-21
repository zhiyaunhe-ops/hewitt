"""Observe ACP execution progress without controlling the executor.

Create one ``ProgressWatch`` for each provider turn. Feed ``observe(event)`` from
the session's update callback and poll ``snapshot()`` from the host watcher.
Both methods are thread-safe and the clock is monotonic. Snapshots contain no
tool arguments or outputs and can be stored with the original request/session.

Communication, execution progress and business acceptance are different facts:
plain agent text, heartbeats and repeated tool updates prove communication only.
A new identified call, forward lifecycle transition or novel tool output is an
execution observation, never proof that the business goal was achieved.

An active tool gets a longer silence allowance than an idle agent. Even after
that allowance the result is a diagnostic, not permission to kill, replay or
release ownership. The host must inspect the exact executor and use its existing
controlled cancellation/readback path. This module performs no I/O and does not
change permissions, claims, processes or business state.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import hashlib
import json
import math
import threading
import time


def live_progress(item):
    """Compact supervisor view. A retained checkpoint may be from a previous attempt."""
    if item["state"] != "running":
        return None
    cp = item.get("checkpoint") or {}
    observation = cp.get("progress_diagnostic") or cp.get("progress_observation")
    if (not isinstance(observation, dict) or not cp.get("request_id")
            or observation.get("request_id") != cp["request_id"]
            or observation.get("generation") != item["attempt"]):
        return None
    return {key: observation[key] for key in (
        "state", "reason", "observed_at", "last_progress_at", "progress_events",
        "last_progress_kind", "active_tool_count", "execution_outcome", "repeat_episodes",
        "same_result_streak", "next_action") if key in observation}


_TOOLS = frozenset(("tool_call", "tool_call_update", "tool_summary"))
_TERMINAL = frozenset(("completed", "failed", "cancelled"))
_STATUS = {"pending": "pending", "in_progress": "in_progress", "running": "in_progress",
           "completed": "completed", "failed": "failed", "cancelled": "cancelled", "canceled": "cancelled"}
_RANK = {"unknown": 0, "pending": 1, "in_progress": 2,
         "completed": 3, "failed": 3, "cancelled": 3}
_ANONYMOUS = "<unidentified-tool>"


def _positive(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(name + " must be a positive finite number")
    return float(value)


def _output_fingerprints(event):
    # Titles, arguments, summaries, event timestamps and sequence numbers can
    # change without execution progress. Only structured tool output is used.
    for key in ("rawOutput", "content", "result"):
        if key not in event:
            continue
        value = event[key]
        if value is None or value == "" or value == [] or value == {}:
            continue
        try:
            encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError):
            continue
        yield hashlib.sha256(encoded).hexdigest()


@dataclass
class _Tool:
    status: str
    started: float
    progress: float
    outputs: set = field(default_factory=set)
    name: str = ""
    inputs: tuple = ()


class ProgressWatch:
    """Track one provider turn; a diagnostic never authorizes cancellation.

    ``idle_timeout_seconds`` applies when no tool is running and to calls still
    pending. Running tools use ``tool_timeout_seconds`` (by default at least
    30 minutes and twice the idle timeout). Timeouts detect missing observations,
    not proven executor failure. A caller can tune them for known long tasks.

    ``observe`` returns whether execution progress advanced. ``snapshot`` returns
    ``needs_diagnosis``, a stable reason, ages and the known active calls. The host
    should deduplicate diagnostics by request/reason/call and send them to its
    recovery owner, without treating them as terminal process receipts.
    """

    def __init__(self, *, idle_timeout_seconds=900, tool_timeout_seconds=None,
                 stale_connection_limit=10, clock=time.monotonic):
        self.idle_timeout_seconds = _positive(idle_timeout_seconds, "idle_timeout_seconds")
        if tool_timeout_seconds is None:
            tool_timeout_seconds = max(1800.0, self.idle_timeout_seconds * 2)
        self.tool_timeout_seconds = _positive(tool_timeout_seconds, "tool_timeout_seconds")
        if self.tool_timeout_seconds < self.idle_timeout_seconds:
            raise ValueError("tool_timeout_seconds must be at least idle_timeout_seconds")
        if type(stale_connection_limit) is not int or stale_connection_limit < 1:
            raise ValueError("stale_connection_limit must be a positive integer")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.stale_connection_limit = stale_connection_limit
        self._clock = clock
        self._lock = threading.RLock()
        started = self._now()
        self._last_activity = self._last_progress = started
        self._last_progress_kind = "turn_started"
        self._progress_events = 0
        self._stale_errors = 0
        self._tools = {}
        self._anonymous = None
        self._previous_result = None
        self._same_result_streak = 0
        self._repeat_episodes = 0

    def _compare_result(self, tool, event, output):
        """Compare terminal calls, not a streaming tool with its own updates."""
        outcome = event.get("rawOutput") or event.get("result") or event.get("content")
        # Some ACP tools omit arguments. Short boilerplate without a request
        # identity cannot distinguish checking different objects from a loop.
        comparable = tool.name and output and (tool.inputs or len(str(outcome)) >= 160)
        signature = (tool.name, tool.inputs, tool.status, frozenset(output)) if comparable else None
        if signature is not None and signature == self._previous_result:
            self._same_result_streak += 1
        else:
            self._same_result_streak = int(bool(signature))
        self._previous_result = signature
        if self._same_result_streak == 3:
            self._repeat_episodes += 1

    def _now(self):
        now = self._clock()
        if isinstance(now, bool) or not isinstance(now, (int, float)) or not math.isfinite(now):
            raise ValueError("clock must return a finite monotonic timestamp")
        return float(now)

    def _advanced(self, now, kind):
        self._last_progress = now
        self._last_progress_kind = kind
        self._progress_events += 1
        self._stale_errors = 0

    def observe(self, event):
        """Consume a raw ACP session update, returning True for new progress.

        ACP's ``toolCallId`` (or normalized ``tool_call_id``) binds updates to a
        call. Replayed or out-of-order starts cannot reopen a terminal call.
        Missing identities are retained as uncertain activity; an uncorrelated
        completion cannot prove that all tools have stopped.
        """
        with self._lock:
            now = self._now()
            self._last_activity = now
            if not isinstance(event, Mapping):
                return False
            kind = event.get("sessionUpdate") or event.get("type")
            if kind == "error":
                try:
                    stale = "stale_connection" in json.dumps(dict(event), ensure_ascii=True).lower()
                except (ValueError, TypeError):
                    stale = False
                if stale:
                    self._stale_errors += 1
                return False
            if not isinstance(kind, str) or kind not in _TOOLS:
                return False
            raw_status = event.get("status")
            status = _STATUS.get(raw_status) if isinstance(raw_status, str) else None
            # A prose tool summary is not a tool result or lifecycle receipt.
            if kind == "tool_summary" and status is None:
                return False
            call_id = event.get("toolCallId") or event.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id.strip():
                if kind == "tool_call" or status in ("pending", "in_progress"):
                    if self._anonymous is None:
                        self._anonymous = _Tool("unknown", now, now)
                        self._advanced(now, "unidentified_tool_activity")
                        return True
                return False
            output = set(_output_fingerprints(event))
            tool = self._tools.get(call_id)
            initial = tool is None
            if tool is None:
                if kind != "tool_call" and status is None and not output:
                    return False
                tool = _Tool(status or ("pending" if kind == "tool_call" else "unknown"), now, now, output)
                self._tools[call_id] = tool
            if initial or tool.status not in _TERMINAL:
                name = event.get("name") or event.get("title")
                if not tool.name and isinstance(name, str):
                    tool.name = name
                args = event.get("rawInput") or event.get("input") or event.get("arguments")
                if args:
                    tool.inputs = tuple(_output_fingerprints({"result": args}))
                if status in _TERMINAL:
                    self._compare_result(tool, event, output)
            if initial:
                self._advanced(now, "tool_observed")
                return True
            advanced = False
            if status is not None and tool.status not in _TERMINAL and _RANK[status] > _RANK[tool.status]:
                tool.status = status
                advanced = True
            # Retain seen fingerprints for the whole turn, not just the latest,
            # so alternating the same old outputs does not count as progress.
            if output - tool.outputs:
                tool.outputs.update(output)
                advanced = True
            if advanced:
                tool.progress = now
                self._advanced(now, "tool_progress")
            return advanced

    def snapshot(self):
        """Return an observation and recovery suggestion, never a stop command."""
        with self._lock:
            now = self._now()
            active = [(ident, tool, True) for ident, tool in self._tools.items() if tool.status not in _TERMINAL]
            if self._anonymous is not None:
                active.append((_ANONYMOUS, self._anonymous, False))
            calls = [{"call_id": ident, "identity_known": known, "status": tool.status,
                      "active_for_seconds": max(0.0, now - tool.started),
                      "progress_idle_seconds": max(0.0, now - tool.progress)}
                     for ident, tool, known in active]
            overdue = [call["call_id"] for call in calls if call["progress_idle_seconds"] >= (
                self.idle_timeout_seconds if call["status"] == "pending" else self.tool_timeout_seconds)]
            progress_idle = max(0.0, now - self._last_progress)
            if self._stale_errors >= self.stale_connection_limit:
                state, reason = "needs_diagnosis", "stale_connection_loop"
            elif overdue:
                state, reason = "needs_diagnosis", "tool_progress_unobserved"
            elif not active and progress_idle >= self.idle_timeout_seconds:
                state, reason = "needs_diagnosis", "no_execution_progress"
            elif self._same_result_streak >= 3:
                state, reason = "needs_diagnosis", "repeated_tool_result"
            elif active:
                state = ("tool_running" if any(tool.status == "in_progress" for _, tool, _ in active)
                         else "tool_pending" if all(tool.status == "pending" for _, tool, _ in active)
                         else "tool_activity_unknown")
                reason = None
            else:
                state, reason = "active", None
            diagnosis = state == "needs_diagnosis"
            repeated = reason == "repeated_tool_result"
            return {
                "state": state, "needs_diagnosis": diagnosis, "reason": reason,
                "next_action": ("compare_evidence_and_change_check" if repeated else
                                "inspect_executor_and_readback" if diagnosis else "continue_observing"),
                "cancellation_advice": "consider_controlled_cancel_after_inspection" if diagnosis and not repeated else None,
                "same_result_streak": self._same_result_streak,
                "repeat_episodes": self._repeat_episodes,
                "communication_idle_seconds": max(0.0, now - self._last_activity),
                "progress_idle_seconds": progress_idle,
                "last_progress_kind": self._last_progress_kind,
                "progress_events": self._progress_events,
                "consecutive_stale_errors": self._stale_errors,
                "active_tool_count": len(calls), "active_tools": calls,
                "overdue_tool_ids": overdue,
                "tool_identity_uncertain": self._anonymous is not None,
                "execution_outcome": "unverified",
                "replay_requires_readback": True,
            }
