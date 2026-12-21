"""Rate feedback for the resident's own local YonCode sessions, without reading message bodies."""
from collections import deque
from datetime import datetime
import json
from pathlib import Path
from statistics import median
import sys
import threading
import time
from uuid import UUID


class Throughput:
    """Five-minute effective output rate; changes only new-start spacing."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.samples = deque(maxlen=8192)
        self.spacing = 10
        self.next_check = 0

    def record(self, tokens, seconds, first=None, age=0):
        if tokens < 128 or seconds <= 0 or not 0 <= age < 300:
            return
        with self.lock:
            self.samples.append((self.clock() - age, tokens / seconds, first))

    def interval(self):
        with self.lock:
            now = self.clock()
            if now < self.next_check:
                return self.spacing
            self.next_check = now + 15
            self.samples = deque((s for s in self.samples if now - s[0] < 300), maxlen=8192)
            if len(self.samples) < 20:
                self.spacing = 10
                return self.spacing
            rate = median(s[1] for s in self.samples)
            if rate < 40:
                self.spacing = 60
            elif rate >= 50:
                self.spacing = max(10, self.spacing - 10)
            elif self.spacing == 10:
                self.spacing = 20
            first = [s[2] for s in self.samples if s[2] is not None]
            print("YonCode rate " + json.dumps(dict(
                window_s=300, samples=len(self.samples), effective_tps=round(rate, 2),
                first_chunk_samples=len(first), first_chunk_s=round(median(first), 3) if first else None,
                spacing_s=self.spacing)), file=sys.stderr, flush=True)
            return self.spacing


class SessionRates:
    """Tail only completed inference metadata. Ignore pre-resume requests and incomplete lines."""
    def __init__(self, session_id, rates):
        self.rates = rates
        self.started = time.time()
        self.path = None
        self.offset = 0
        self.chunks = deque(maxlen=512)
        self.warned = False
        try:
            self.session = str(UUID(str(session_id)))
        except ValueError:
            self.session = None

    def chunk(self):
        self.chunks.append(time.time())

    def collect(self):
        if not self.session:
            return
        try:
            if not self.path:
                root = Path.home() / ".yoncode" / "projects"
                self.path = next(root.glob(f"*/transcripts/{self.session}.jsonl"), None)
                if not self.path:
                    return
            with self.path.open("rb") as log:
                log.seek(0, 2)
                end = log.tell()
                start = max(self.offset, end - 2**22)
                log.seek(start)
                if start != self.offset:
                    log.readline(end - start)
                while log.tell() < end:
                    line = log.readline(end - log.tell())
                    if not line.endswith(b"\n"):
                        break
                    self.offset = log.tell()
                    if b'"inference_ended"' not in line[:256]:
                        continue
                    try:
                        self.observe(json.loads(line))
                    except (KeyError, ValueError, TypeError, OverflowError):
                        continue
        except OSError as exc:
            if not self.warned:
                print(f"YonCode rate telemetry unavailable: {type(exc).__name__}", file=sys.stderr, flush=True)
                self.warned = True

    def observe(self, event):
        if event["type"] != "inference_ended" or event["sessionId"] != self.session:
            return
        meta = event["metadata"]
        duration = meta["durationMs"] / 1000
        end = datetime.fromisoformat(event["timestamp"]).timestamp()
        start = end - duration
        if start < self.started:
            return
        while self.chunks and self.chunks[0] < start:
            self.chunks.popleft()
        first = self.chunks[0] - start if self.chunks and self.chunks[0] <= end else None
        self.rates.record(meta["usage"]["outputTokens"], duration, first, time.time() - end)
