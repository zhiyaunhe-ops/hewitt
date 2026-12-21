"""One non-blocking start gate per DSH owner; never cancel a running turn."""
import ctypes
from pathlib import Path
import sys
import threading
import time

from throughput import Throughput


def ask_login():
    title = "YonCode · 需要重新登录"
    body = "Hewitt 已暂停新派单，在途任务不受影响。请在 YonCode 扫码登录 YongGPT。点“是”先放行一项，点“否”保持暂停，15 分钟后再提醒。已登录吗？"
    answer = ctypes.c_ulong()
    send = ctypes.WinDLL("wtsapi32", use_last_error=True).WTSSendMessageW
    if not send(None, -1, title, len(title.encode("utf-16-le")), body,
                len(body.encode("utf-16-le")), 0x124, 0, ctypes.byref(answer), True):
        raise ctypes.WinError(ctypes.get_last_error())
    return answer.value == 6


def cpu_times():
    idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
    if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    return idle.value, kernel.value + user.value


class CpuPressure:
    """Windows cumulative times: ignore single spikes, sample without sleeping."""
    def __init__(self, clock, probe=cpu_times):
        self.clock, self.probe = clock, probe
        self.at, self.previous, self.busy = clock(), probe(), False

    def saturated(self):
        now = self.clock()
        if now - self.at >= 10:
            current = self.probe()
            if current and self.previous:
                idle = current[0] - self.previous[0]
                total = current[1] - self.previous[1]
                self.busy = total > 0 and idle * 20 <= total
            else:
                self.busy = False
            self.at, self.previous = now, current
        return self.busy


class TurnHealth:
    """Observe provider updates independently of the bounded evidence trace."""
    def __init__(self):
        self.upstream = False

    def error(self, message):
        if any(code in message for code in (
                "upstream_error", "310071", "Streaming response contained no server-sent events",
                "upstream stream truncated", "OpenAI streaming error: java.io.IOException: Tunnel failed")):
            self.upstream = True

    def observe(self, event):
        kind = event.get("sessionUpdate") or event.get("type")
        if kind == "error":
            self.error(str(event))
        elif kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call"):
            # A new model response supersedes an earlier transient retry.
            self.upstream = False


class StartGate:
    def __init__(self, binding, clock=time.monotonic, notify=ask_login):
        self.clock = clock
        self.rates = Throughput(clock)
        self.last_spawn = None
        self.pressure = CpuPressure(clock) if sys.platform == 'win32' else None
        self.lock = threading.Lock()
        self.preparing = self.trial = None
        self.next_start = self.retry = self.failures = 0
        self.marker = Path(binding).with_suffix(".login-required") if binding else None
        self.notify = notify
        self.remind_at = float("inf")
        self.paused = bool(self.marker and self.marker.exists())
        if self.paused:
            print("Restored yoncode_login_required", file=sys.stderr, flush=True)
            self.alert()

    def alert(self):
        def remind():
            try:
                if self.notify():
                    with self.lock:
                        if self.marker:
                            self.marker.unlink(missing_ok=True)
                        self.paused = False
                        # Allow one normal, already eligible turn before reopening the queue.
                        self.retry = max(self.clock(), 0.001)
                        print("YonCode login acknowledged; single trial", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"YonCode login notification failed: {exc}", file=sys.stderr, flush=True)
            finally:
                with self.lock:
                    self.remind_at = self.clock() + 900
        self.remind_at = float("inf")
        threading.Thread(target=remind, daemon=True).start()

    def error(self, message):
        if "YongGPT" not in message or not any(term in message for term in ("重新扫码登录", "需要有效登录身份")):
            return
        with self.lock:
            if self.paused:
                return
            self.paused = True
            print("YonCode paused: yoncode_login_required", file=sys.stderr, flush=True)
            try:
                if self.marker:
                    self.marker.touch()
            except OSError as exc:
                print(f"Cannot persist login pause: {exc}", file=sys.stderr, flush=True)
            self.alert()

    def blocked(self):
        with self.lock:
            if self.paused:
                if not self.marker or self.marker.exists():
                    if self.clock() >= self.remind_at:
                        self.alert()
                    return "yoncode_login_required"
                self.paused = False
            if self.preparing or self.clock() < self.next_start:
                return "yoncode_start_spacing"
            if self.last_spawn is not None and self.clock() - self.last_spawn < self.rates.interval():
                return "yoncode_throughput_pacing"
            if self.trial or self.clock() < self.retry:
                return "yoncode_provider_backoff"
        return None

    def starting(self, turn):
        with self.lock:
            self.preparing = turn
            if self.retry:
                self.trial = turn

    def spawned(self, turn):
        with self.lock:
            if self.preparing is turn:
                self.preparing = None
                self.last_spawn = self.clock()
                self.next_start = self.last_spawn + 10

    def outcome(self, turn, health, returned):
        with self.lock:
            if self.paused or (self.retry and turn is not self.trial):
                return
            if returned:
                self.retry = self.failures = 0
            elif health.upstream:
                self.failures += 1
                if self.failures >= 3:
                    self.retry = self.clock() + 300
                    print("YonCode provider backoff: 300s", file=sys.stderr, flush=True)

    def finished(self, turn):
        with self.lock:
            if self.preparing is turn:
                self.preparing = None
                self.next_start = self.clock() + 10
            if self.trial is turn:
                self.trial = None
                if self.retry:
                    self.retry = self.clock() + 300


def preclaim(scope, store):
    gate = scope.get("_start_gate")
    if not gate:
        return None
    from dispatch_health import Result, State
    from provider_capacity import memory_admission, memory_mode
    reason = gate.blocked()
    if not reason:
        with store.read_snapshot() as con:
            dynamic = memory_mode(con)
        if dynamic:
            if gate.pressure and gate.pressure.saturated():
                return Result(State.BLOCKED, "yoncode_cpu_saturated")
            _, reason = memory_admission()
            if not reason and sys.platform == "win32":
                try:
                    from yoncode_memory import headroom
                except ImportError:
                    pass  # Legacy SDK: physical admission only.
                else:
                    try:
                        if not headroom().sufficient():
                            reason = "yoncode_memory_headroom"
                    except OSError:
                        reason = "memory_unavailable"
    return Result(State.BLOCKED, reason) if reason else None
