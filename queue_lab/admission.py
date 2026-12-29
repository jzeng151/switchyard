"""One optional headroom sampler per recipe host. Never starts or stops jobs."""

import threading
from dataclasses import dataclass
from time import monotonic

GIB = 1024**3


def measure():
    import psutil

    return psutil.cpu_percent(interval=0.1), psutil.virtual_memory().available


@dataclass(frozen=True)
class Sample:
    started: float
    cpu: float | None
    available: int | None

    def limit(self, submitted, now):
        if not submitted <= self.started <= now or now - self.started > 1:
            return 0, "sampling"
        if (
            type(self.cpu) not in (float, int)
            or not 0 <= self.cpu <= 100
            or type(self.available) is not int
            or self.available < 0
        ):
            return 0, "unknown"
        if self.cpu >= 95 or self.available < 2 * GIB:
            return 0, "pressure"
        if self.cpu >= 80 or self.available < 4 * GIB:
            return 1, "one_slot"
        return 2, "two_slots"


class Headroom:
    """Sample outside the queue locks. Publish under the selection lock."""

    def __init__(self, changed):
        self.changed = changed
        self.sample = None
        self.requested = None
        self.stopped = False
        self.thread = threading.Thread(
            target=self._run, name="lab-headroom", daemon=True
        )
        self.thread.start()

    def limit(self, submitted):
        if self.sample is None:
            return 0, "sampling"
        return self.sample.limit(submitted, monotonic())

    def permits(self, submitted, active):
        # Called under the same condition as project selection. Only a blocked
        # eligible job requests a reading. Listing tickets never wakes the sensor.
        if active < self.limit(submitted)[0]:
            return True
        if self.requested is None:
            self.requested = object()
            self.changed.notify_all()
        return False

    def consumed(self):
        # A refresh may still be in flight when a worker drains and a
        # one-slot limit becomes sufficient to start its successor.
        self.sample = None
        self.requested = None

    def _run(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.stopped or self.requested)
                if self.stopped:
                    return
                request = self.requested
            started = monotonic()
            try:
                cpu, available = measure()
            except Exception:
                cpu, available = None, None
            with self.changed:
                if self.requested is request:
                    self.sample = Sample(started, cpu, available)
                    self.requested = None
                    self.changed.notify_all()
                if self.changed.wait_for(lambda: self.stopped, timeout=0.4):
                    return

    def close(self):
        with self.changed:
            self.stopped = True
            self.changed.notify_all()
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            raise RuntimeError("Resource sampler did not stop")
