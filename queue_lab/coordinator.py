"""Serialize durable decisions separately from Windows process supervision."""

import importlib.util
import math
import os
import re
import secrets
import sys
import tempfile
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, sleep

from .recovery import RetryTransition, StorageBusy

# Load only the stdlib Win32 primitive. Importing switchyard registers a plugin.
HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "_lab_native", HERE.parent / "switchyard/native.py"
)
native = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(native)


@dataclass(frozen=True, eq=False)
class Job:
    submitter: str
    project: str
    fixture: str
    workspace: Path
    submitted: float
    timeout: float
    _queue: "Queue" = field(repr=False)
    ticket: str = field(default_factory=lambda: secrets.token_hex(16))
    request_id: str | None = None

    def ready(self):
        deadline = monotonic() + 5
        changed = self._queue._changed
        with changed:
            while True:
                state = self._queue._marker_state(self)
                if state != "queued" and (self.workspace / "ready").is_file():
                    return
                if state not in ("queued", "running"):
                    raise RuntimeError(
                        f"fixture finished without a ready marker: {state}"
                    )
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{self.fixture} did not signal ready")
                # Only the fixture can write the marker. Queue transitions wake us directly.
                changed.wait(remaining if state == "queued" else min(remaining, 0.01))

    def pid(self, *, allow_pending=False):
        with self._queue._changed:
            state = self._queue._marker_state(self)
            if state == "queued" or not (self.workspace / "ready").is_file():
                if allow_pending and state in ("queued", "running"):
                    return None
                raise RuntimeError(f"fixture PID not ready: {state}")
            try:
                return int((self.workspace / "pid").read_text(encoding="ascii"))
            except (OSError, ValueError) as exc:
                raise RuntimeError("fixture PID unavailable") from exc

    def release(self):
        with self._queue._changed:
            state = self._queue._marker_state(self)
            if state != "running":
                raise RuntimeError(f"cannot release fixture: {state}")
            try:
                (self.workspace / "release").touch()
            except OSError as exc:
                raise RuntimeError("cannot signal fixture release") from exc


@dataclass(frozen=True)
class Result:
    state: str
    exit_code: int | None
    started: float | None
    finished: float


@dataclass
class Running:
    handles: ExitStack
    tree: int
    process: int
    started: float
    reason: str | None = None
    drain_by: float | None = None

    def drained_exit(self):
        code = native.poll(self.process, 0)
        if code is None or native.active(self.tree):
            return None
        return code

    def poll(self, timeout):
        code = self.drained_exit()
        if code is not None:
            state = self.reason or ("failed" if code else "succeeded")
            return Result(state, code, self.started, monotonic())
        if not self.reason and monotonic() >= self.started + timeout:
            self.reason = "timed_out"
        if self.reason and self.drain_by is None:
            native.terminate(self.tree, 124 if self.reason == "timed_out" else 130)
            self.drain_by = monotonic() + 5
        if self.drain_by is not None and monotonic() >= self.drain_by:
            raise RuntimeError("could not confirm empty process tree")
        return None


def _launch(job):
    argv = [sys.executable, "-I", "-B", "-S", str(HERE / "fixture.py"), job.fixture]
    return _launch_worker(job, argv, Running)


def _launch_worker(job, argv, running):
    job.workspace.mkdir()
    with ExitStack() as handles:
        tree = native.job_object()
        handles.callback(native.close, tree)
        with open(os.devnull, "wb") as out, open(os.devnull, "wb") as err:
            started = monotonic()
            proc = native.launch(tree, argv, job.workspace, out.fileno(), err.fileno())
            handles.callback(native.close, proc)
        return running(handles.pop_all(), tree, proc, started)


def scratch_root():
    base = Path(os.environ.get("QUEUE_LAB_SCRATCH", ""))
    if not base.is_absolute() or base.drive.startswith("\\\\"):
        raise ValueError("QUEUE_LAB_SCRATCH must be an absolute local directory")
    base.mkdir(parents=True, exist_ok=True)
    # Use the on-disk case before creating workspaces: the dispatcher and
    # the approval prompt compare exact strings. Never substitute a redirect.
    canonical = base.resolve(strict=True)
    return canonical if canonical == base else base


def validate_request_id(value):
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise ValueError("Use 1-128 ASCII letters, digits, _, ., : or - for request_id")


def _validate(submitter, project, fixture, timeout):
    if any(type(s) is not str or not s.strip() for s in (submitter, project)):
        raise ValueError("submitter and project must be nonempty labels")
    if type(fixture) is not str or fixture not in ("hold", "tree", "pass", "fail"):
        raise ValueError("unknown fixture")
    if type(timeout) not in (float, int) or not 0 < timeout <= 15:
        raise ValueError("execution timeout must be in (0, 15] seconds")


class Queue:
    _restart_hint = "Start a new Queue."
    _validate_submission = staticmethod(_validate)
    _launch_job = staticmethod(_launch)

    def __init__(self, *, journal=None):
        self._journal = journal
        self._history = {}
        # Writers take this first; neither readers nor the supervisor take it.
        # Never wait for SQLite or the writer lock while holding _changed.
        self._writes = threading.Lock()
        self._changed = threading.Condition()
        self._pending = []
        self._active = {}
        self._drained = {}
        self._results = {}
        self._closed = True
        self._stop_saved = False
        self._error = None
        self._drain_unverified = False
        self._thread = threading.Thread(target=self._run, name="fixture-queue")
        self._supervisor = threading.Thread(
            target=self._watch, name="fixture-supervisor"
        )

    def __enter__(self):
        if self._thread.ident is not None:
            raise RuntimeError("use a new Queue for each run")
        base = scratch_root()
        self._temp = (
            self._journal.workspaces()
            if self._journal
            else tempfile.TemporaryDirectory(prefix="queue-", dir=base)
        )
        try:
            if self._journal:
                self._restore()
            self._closed = False
            self._supervisor.start()
            self._thread.start()
        except BaseException:
            with self._changed:
                self._closed = True
                self._changed.notify_all()
            if self._supervisor.ident is not None:
                self._supervisor.join()
            self._temp.cleanup()
            raise
        return self

    def _restore(self):
        self._history = self._journal.owners()
        for number, r in enumerate(self._journal.records()):
            try:
                _validate(r["owner"], r["project"], r["fixture"], r["timeout"])
                if r["request_id"] is not None:
                    validate_request_id(r["request_id"])
            except ValueError as exc:
                raise RuntimeError("Invalid recovery record") from exc
            if (
                r["seq"] != number + 1
                or len(r["project"]) > 128
                or r["owner"] not in self._history
                or not re.fullmatch("[0-9a-f]{32}", r["ticket"])
                or not math.isfinite(r["submitted"])
            ):
                raise RuntimeError("Invalid recovery record")
            job = Job(
                r["owner"],
                r["project"],
                r["fixture"],
                Path(self._temp.name) / str(number),
                r["submitted"],
                r["timeout"],
                self,
                r["ticket"],
                r["request_id"],
            )
            self._history[job.submitter][job.ticket] = job
            if r["state"] == "queued" and all(
                r[field] is None for field in ("finished", "started", "exit_code")
            ):
                self._pending.append(job)
            elif (
                r["state"]
                in ("interrupted", "cancelled", "failed", "succeeded", "timed_out")
                and r["finished"] is not None
            ):
                self._results[job] = Result(
                    r["state"], r["exit_code"], r["started"], r["finished"]
                )
            else:
                raise RuntimeError("Unexpected recovery record state")

    def register(self, owner):
        with self._writes:
            with self._changed:
                self._check_open()
            if self._journal:
                self._journal.register(owner)
            with self._changed:
                self._history[owner] = {}

    def tickets_for(self, owner):
        with self._changed:
            if owner not in self._history:
                raise ValueError("Unknown recovery client")
            return self._history[owner].copy()

    def _check_open(self):
        self._check_coordinator()
        if self._closed:
            raise RuntimeError("queue is closed")

    def _fail(self, exc):
        with self._changed:
            if self._error is None:
                self._error = exc
            if self._journal:
                self._journal.begin_shutdown()
            self._closed = True
            self._changed.notify_all()

    def _request_stop(self):
        with self._changed:
            if self._closed:
                return
            if self._journal:
                self._journal.begin_shutdown()
            self._closed = True
            for job, run in self._active.items():
                if job not in self._drained and not run.reason:
                    run.reason = "cancelled"
            self._changed.notify_all()
        # Stop the active trees before waiting for any in-flight acceptance.
        try:
            with self._writes:
                with self._changed:
                    if self._error:
                        return
                    cancelled = Result("cancelled", None, None, monotonic())
                if self._journal and self._pending:
                    self._journal.cancel_pending(len(self._pending), cancelled.finished)
                with self._changed:
                    self._results.update(dict.fromkeys(self._pending, cancelled))
                    self._pending.clear()
                    self._stop_saved = True
                    self._changed.notify_all()
        except BaseException as exc:
            self._fail(exc)

    def __exit__(self, *exc):
        self._request_stop()
        self._thread.join()
        self._supervisor.join()
        try:
            self._temp.cleanup()
        except OSError as exc:
            self._check_coordinator(cleanup_error=exc)
            raise  # Cleanup alone failed.
        self._check_coordinator()

    def _check_coordinator(self, *, cleanup_error=None):
        if self._error is not None:
            message = f"fixture coordinator stopped: {type(self._error).__name__}."
            if isinstance(self._error, StorageBusy):
                message += (
                    " Recovery storage is locked; results or cancellations may be "
                    "unsaved. Release the lock and reopen the same queue. "
                    "Unconfirmed jobs may be interrupted; queued jobs may resume."
                )
            if self._drain_unverified:
                message += " Could not confirm empty process trees."
            if cleanup_error is not None:
                message += (
                    f" Scratch cleanup also failed: {type(cleanup_error).__name__}."
                )
            raise RuntimeError(f"{message} {self._restart_hint}") from self._error

    def submit(self, submitter, project, fixture, *, timeout=10):
        return self._submit(submitter, project, fixture, timeout, None)

    def _submit(self, submitter, project, fixture, timeout, request_id):
        with self._writes:
            self._validate_submission(submitter, project, fixture, timeout)
            if request_id is not None:
                # At most 256 jobs per owner. Look in the same history that
                # serves tickets(), before admitting new work or charging quota.
                validate_request_id(request_id)
                history = self.tickets_for(submitter)
                for job in history.values():
                    if job.request_id == request_id:
                        if (job.project, job.fixture, job.timeout) != (
                            project,
                            fixture,
                            timeout,
                        ):
                            raise ValueError(
                                "Request ID already used for a different submission"
                            )
                        return job
                if len(history) >= 256:
                    raise ValueError("Client ticket limit reached")
            with self._changed:
                self._check_open()
                number = len(self._pending) + len(self._active) + len(self._results)
            workspace = Path(self._temp.name) / str(number)
            job = Job(
                submitter,
                project,
                fixture,
                workspace,
                monotonic(),
                timeout,
                self,
                request_id=request_id,
            )
            if self._journal:
                self._accept(job)
            with self._changed:
                if submitter in self._history:
                    self._history[submitter][job.ticket] = job
                self._pending.append(job)
                self._changed.notify_all()
            return job

    def _accept(self, job):
        try:
            self._journal.accept(job)
        except Exception:
            # An insert can commit before the caller sees an error. Do not
            # allocate the next workspace until memory and disk agree.
            try:
                committed = self._journal.accepted(job)
            except Exception as exc:
                self._fail(exc)
                raise ConnectionError("Cannot confirm submission") from exc
            if not committed:
                raise

    def _result(self, job):
        # Published outcomes survive later failures. A stopped coordinator
        # cannot confirm the outcome of a ticket it was still tracking.
        if type(job) is not Job:
            raise ValueError("Expected a ticket issued by this queue")
        if job in self._results:
            return self._results[job]
        if job not in self._active and job not in self._pending:
            raise ValueError("Expected a ticket issued by this queue")
        self._check_coordinator()
        return None

    def _marker_state(self, job):
        # Called under the condition. Don't read stale markers while stopping.
        state = self.status(job)
        if state == "running":
            state = self._active[job].reason or state
        if state in ("cancelled", "timed_out", "interrupted", "finishing"):
            raise RuntimeError(f"fixture unavailable: {state}")
        if self._closed:
            raise RuntimeError("queue is closed")
        return state

    def status(self, job):
        with self._changed:
            if result := self._result(job):
                return result.state
            if job in self._drained:
                return "finishing"
            return "queued" if job in self._pending else "running"

    def cancel(self, job):
        with self._changed:
            if self._result(job) or job not in self._pending:
                return self._stop_active(job)
        with self._writes:
            with self._changed:
                if self._result(job) or job not in self._pending:
                    return self._stop_active(job)
                if self._closed:
                    return False  # Shutdown owns the bulk cancellation.
            self._finish(job, Result("cancelled", None, None, monotonic()))
            return True

    def _stop_active(self, job):
        run = self._active.get(job)
        if run is None or run.reason or job in self._drained:
            return False
        run.reason = "cancelled"
        self._changed.notify_all()
        return True

    def _finish(self, job, result):
        if self._journal:
            self._journal.finish(job, result)
        with self._changed:
            self._results[job] = result
            if job in self._drained:
                del self._drained[job]
                del self._active[job]
            else:
                self._pending.remove(job)
            self._changed.notify_all()

    def wait(self, job, seconds=30):
        with self._changed:
            result = self._changed.wait_for(lambda: self._result(job), seconds)
            if result is None:
                raise TimeoutError("caller wait expired")
            return result

    def _watch(self):
        # This thread alone polls, terminates and closes active trees. A
        # drained tree keeps its slot until the writer publishes its result.
        with self._changed:
            try:
                while self._error is None:
                    for job, run in list(self._active.items()):
                        if job not in self._drained and (
                            result := run.poll(job.timeout)
                        ):
                            self._drained[job] = result
                            run.handles.close()
                            if self._journal:
                                self._changed.notify_all()
                            else:
                                # No write to await: publish in this same turn.
                                self._finish(job, result)
                    live = len(self._active) != len(self._drained)
                    if self._closed and not live:
                        return
                    self._changed.wait(0.01 if live else None)
            except BaseException as exc:
                self._fail(exc)
            # Failure stops admission. Snapshot only trees whose handles are
            # still open, then let clients observe the error while we drain.
            live_runs = [r for j, r in self._active.items() if j not in self._drained]
        self._abort_active(live_runs)

    def _abort_active(self, runs):
        # Kill-on-close alone can race scratch deletion: Windows may still
        # have a descendant using its workspace as the current directory.
        deadline = monotonic() + 5
        stopping = []
        try:
            for run in runs:
                try:
                    native.terminate(run.tree, 130)
                    stopping.append(run)
                except OSError:
                    run.handles.close()  # Fall back to kill-on-close.
                    self._drain_unverified = True
            for run in stopping:
                try:
                    while run.drained_exit() is None:
                        if monotonic() >= deadline:
                            self._drain_unverified = True
                            break
                        sleep(0.01)
                except OSError:
                    self._drain_unverified = True
        finally:
            for run in runs:
                run.handles.close()

    def _next(self):
        if self._closed and not self._stop_saved:
            return None
        if self._drained:
            return next(iter(self._drained))
        if not self._closed and len(self._active) < 2:
            busy = {job.project for job in self._active}
            return next((job for job in self._pending if job.project not in busy), None)

    def _run(self):
        try:
            while True:
                with self._changed:
                    while self._next() is None:
                        if self._error or (self._closed and not self._active):
                            return
                        self._changed.wait()
                with self._writes:
                    # Another writer may have cancelled the ticket or closed
                    # the queue while we were waiting. Select again under lock.
                    with self._changed:
                        if self._error:
                            return
                        job = self._next()
                        if job is None:
                            continue
                        result = self._drained.get(job)
                    try:
                        if result:
                            self._finish(job, result)
                        else:
                            self._start(job)
                    except RetryTransition:
                        # Neither the claim nor the result was committed. Leave
                        # the ticket in place and reselect after other writers.
                        pass
                    else:
                        continue
                with self._changed:
                    self._changed.wait_for(lambda: self._closed, 0.05)
        except BaseException as exc:
            self._fail(exc)

    def _start(self, job):
        if self._journal:
            self._journal.claim(job)
        with self._changed:
            if self._error:
                return
            if not self._closed:
                self._active[job] = self._launch_job(job)
                self._pending.remove(job)
                self._changed.notify_all()
                return
        # Shutdown won during the claim. No process was created; this row
        # is no longer covered by the bulk cancellation of queued tickets.
        self._finish(job, Result("cancelled", None, None, monotonic()))
