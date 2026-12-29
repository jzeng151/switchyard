"""Profile-local, explicitly enabled Windows workload measurements."""

import json
import msvcrt
import os
import re
import secrets
import stat
import threading
import time
from contextlib import closing, contextmanager, suppress
from itertools import islice
from pathlib import Path

if __package__:
    from . import queue_windows as windows
else:
    import queue_windows as windows

TERMINAL_KINDS = ("test", "build", "browser", "install", "render", "other")
_KINDS = {
    "terminal": TERMINAL_KINDS,
    "switchyard": ("unittest", "npm-test", "npm-build", "vitest", "playwright"),
}
_FINAL = ("succeeded", "failed", "cancelled", "timed_out", "cleanup_unverified")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_MAX_ROWS = 1024
WINDOW_DAYS = 30
_RETENTION = WINDOW_DAYS * 86400


def _directory(path):
    expanded, identity = windows.expanded_directory(path)
    if path != expanded:
        raise ValueError
    return identity


def _child(folder):
    # Only below a checked root, with a fixed or generated single component.
    info = folder.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError
    return info.st_dev, info.st_ino


def _consent(root):
    try:
        _directory(root)
        marker = root / "enabled"
        marker.lstat()
    except FileNotFoundError:
        return None
    raw = windows.read(marker, max_bytes=64)
    return _parse(raw)


def _parse(raw):
    match = re.fullmatch(rb"switchyard-direct-v1 ([0-9a-f]{32})\n", raw)
    if not match:
        raise ValueError
    return match[1].decode("ascii")


def generation(data: Path) -> str | None:
    root = data / "direct"
    token = _consent(root)
    if token:
        _child(root / token)
    return token


def active(data: Path) -> bool:
    return generation(data) is not None


def _publish(path, payload, *, replace=False):
    temp = path.with_name(secrets.token_hex(16) + ".tmp")
    stream = temp.open("xb")
    try:
        with stream:
            stream.write(payload)
        # On Windows rename (unlike replace) never clobbers an existing file.
        if replace:
            os.replace(temp, path)
        else:
            os.rename(temp, path)
    except BaseException:
        with suppress(OSError):
            temp.unlink(missing_ok=True)
        raise


def set_enabled(data: Path, enabled: bool) -> None:
    if type(enabled) is not bool:
        raise ValueError
    root = data / "direct"
    current = _consent(root)
    if not enabled:
        if current:
            (root / "enabled").unlink()
        return
    if current:
        _directory(root / current)
        return
    # The supplied home must exist. Only the plugin data components can be new.
    _directory(data.parent.parent)
    for folder in (data.parent, data, root):
        folder.mkdir(exist_ok=True)
        _directory(folder)
    token = secrets.token_hex(16)
    (root / token).mkdir()
    try:
        _publish(root / "enabled", f"switchyard-direct-v1 {token}\n".encode("ascii"))
    except BaseException:
        # Do not undo a successful rename if only its reply was lost.
        with suppress(OSError, ValueError):
            if _consent(root) != token:
                (root / token).rmdir()
        raise


@contextmanager
def _writing(root, expected):
    # A normal Windows open denies deletion during one publication, not during
    # the workload. Never pin the marker in observe (readers share DELETE).
    marker = root / "enabled"
    try:
        _directory(root)
        before = marker.lstat()
        if not windows.regular(before):
            raise ValueError
        stream = marker.open("rb", buffering=0)
    except FileNotFoundError:
        yield None
        return
    with stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError
        token = _parse(stream.read(65))
        if expected is not None and token != expected:
            yield None
            return
        _child(root / token)
        yield root / token


def _number(value, maximum, *, integer=False):
    if (
        type(value) not in ((int,) if integer else (int, float))
        or not 0 <= value <= maximum
    ):
        raise ValueError


def check_kind(source, kind):
    if (
        type(source) is not str
        or type(kind) is not str
        or kind not in _KINDS.get(source, ())
    ):
        raise ValueError


def _row(
    source,
    kind,
    state,
    started_at_unix_s,
    finished_at_unix_s,
    elapsed_seconds,
    cpu_seconds=None,
    total_processes=None,
    peak_commit_bytes=None,
):
    check_kind(source, kind)
    if type(state) is not str or state not in ("running", *_FINAL):
        raise ValueError
    latest = time.time() + 120
    _number(started_at_unix_s, latest)
    if finished_at_unix_s is None:
        if state not in ("running", "cleanup_unverified"):
            raise ValueError
    else:
        _number(finished_at_unix_s, latest)
        if state == "running" or finished_at_unix_s < started_at_unix_s:
            raise ValueError
    _number(elapsed_seconds, latest)
    if cpu_seconds is not None:
        _number(cpu_seconds, 2**63 / 10_000_000)
    if total_processes is not None:
        _number(total_processes, 2**32 - 1, integer=True)
    if peak_commit_bytes is not None:
        _number(peak_commit_bytes, 2**64 - 1, integer=True)
    return dict(
        source=source,
        kind=kind,
        state=state,
        started_at_unix_s=started_at_unix_s,
        finished_at_unix_s=finished_at_unix_s,
        elapsed_seconds=elapsed_seconds,
        cpu_seconds=cpu_seconds,
        total_processes=total_processes,
        peak_commit_bytes=peak_commit_bytes,
    )


def _encode(folder, row):
    # Bind the evidence to the series and writer. Neither ID leaves the store.
    return json.dumps([folder.parent.name, folder.name, row], allow_nan=False).encode(
        "ascii"
    )


class Writer:
    def __init__(self, folder, source, kind):
        self._folder = folder
        self._source = source
        self._kind = kind
        self._identity = _child(folder)
        self._owner = (folder / "owner").open("x+b")
        try:
            msvcrt.locking(self._owner.fileno(), msvcrt.LK_NBLCK, 1)
            initial = _row(source, kind, "running", time.time(), None, 0.0)
            self._payload = _encode(folder, initial)
            _publish(folder / "row.json", self._payload)
        except BaseException:
            self.close()
            with suppress(OSError):
                (folder / "owner").unlink()
            raise

    def _update(self, state, metrics):
        folder = self._folder
        with _writing(folder.parent.parent, folder.parent.name) as series:
            if not series:
                self.close()
                return
            path = folder / "row.json"
            if (
                _child(folder) != self._identity
                or windows.read(path, max_bytes=1024) != self._payload
            ):
                raise ValueError
            payload = _encode(folder, _row(self._source, self._kind, state, **metrics))
            _publish(path, payload, replace=True)
            self._payload = payload
            return True

    def sample(self, metrics: dict) -> None:
        if not self._owner.closed:
            self._update("running", metrics)

    def finish(self, state: str, metrics: dict) -> None:
        if self._owner.closed:
            return
        try:
            if state not in _FINAL:
                raise ValueError
            published = self._update(state, metrics)
        finally:
            self.close()
        if published:
            # No scans before launch or during timeout/cancellation handling.
            with suppress(Exception):
                _prune(self._folder.parent)

    def close(self) -> None:
        self._owner.close()


def begin(data: Path, source: str, kind: str, *, expected=None) -> Writer | None:
    with _writing(data / "direct", expected) as series:
        if not series:
            return None
        check_kind(source, kind)
        folder = series / secrets.token_hex(16)
        folder.mkdir()
        try:
            return Writer(folder, source, kind)
        except BaseException:
            with suppress(OSError):
                folder.rmdir()
            raise


class Publisher:
    """Serialize optional disk writes off the watchdog. Keep only the latest sample."""

    def __init__(self, start):
        self.condition = threading.Condition()
        self.pending = None
        self.closed = False
        self.thread = threading.Thread(target=self._write, args=(start,), daemon=True)
        self.thread.start()

    def submit(self, state, metrics):
        with self.condition:
            self.pending = (state, metrics.copy())
            self.condition.notify()

    def _write(self, start):
        with suppress(Exception):
            writer = start()
            if writer is not None:
                with closing(writer):
                    self._drain(writer)

    def _drain(self, writer):
        sampling = True
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending is not None or self.closed)
                if self.pending is None:
                    return
                state, metrics = self.pending
                self.pending = None
            if state is not None:
                writer.finish(state, metrics)
                return
            if sampling:
                try:
                    writer.sample(metrics)
                except Exception:
                    # Don't retry a failed write. Still attempt the terminal record.
                    sampling = False

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify()
        # A stuck disk must not prevent the owner from receiving the result.
        self.thread.join(0.5)


def _read_row(folder):
    raw = windows.read(folder / "row.json", max_bytes=1024)
    _, _, fields = json.loads(raw)
    row = _row(**fields)
    if _encode(folder, row) != raw:
        raise ValueError
    return row


def _record(folder, check=lambda path: None):
    if not _TOKEN.fullmatch(folder.name):
        raise ValueError
    check(folder)
    identity = _child(folder)
    check(folder / "row.json")
    row = _read_row(folder)
    check(folder / "owner")
    if row["state"] == "running" and not windows.lease_held(folder / "owner"):
        # A successful finish may have landed between reading and probing.
        check(folder / "row.json")
        row = _read_row(folder)
        if row["state"] == "running":
            row["state"] = "abandoned"
    if _child(folder) != identity:
        raise ValueError
    return row


def _expired(row, cutoff):
    # For a released lease with no verified end, window by last measurement.
    end = row["finished_at_unix_s"]
    if end is None:
        end = row["started_at_unix_s"] + row["elapsed_seconds"]
    return row["state"] != "running" and end < cutoff


def _candidates(root):
    # Bound directory work even if a profile contains many old generations.
    folders = []
    remaining = _MAX_ROWS
    with os.scandir(root) as generations:
        for entry in islice(generations, 64):
            if not _TOKEN.fullmatch(entry.name):
                continue
            series = root / entry.name
            with suppress(OSError, ValueError):
                _child(series)
                with os.scandir(series) as entries:
                    for item in islice(entries, remaining):
                        remaining -= 1
                        if _TOKEN.fullmatch(item.name):
                            folders.append(series / item.name)
                        if not remaining:
                            return folders
    return folders


def _prune(series):
    # Sample across the bounded prefix, not the same handful of rows every
    # time. Old generations remain inaccessible to readers even before cleanup.
    root = series.parent
    if _consent(root) != series.name:
        return
    cutoff = time.time() - _RETENTION
    folders = _candidates(root)
    for folder in secrets.SystemRandom().sample(folders, min(32, len(folders))):
        with suppress(OSError, TypeError, ValueError, RecursionError):
            if not _expired(_record(folder), cutoff):
                continue
            # Pin consent only for the deletion, never for a scan. Released
            # records are immutable and their single-use leases never recur.
            with _writing(root, series.name) as consent:
                if not consent:
                    return
                if windows.lease_held(folder / "owner"):
                    continue
                # Retire a current record as a unit before any destructive step.
                # A sharing violation must not strand half a row in the view.
                # Old series are already retired and will never be read again.
                old_series = folder.parent
                if old_series == series:
                    with os.scandir(folder) as entries:
                        if {e.name for e in islice(entries, 3)} != {
                            "owner",
                            "row.json",
                        }:
                            continue
                    retired = root / ("expired-" + secrets.token_hex(16))
                    folder.rename(retired)
                    folder = retired
                (folder / "row.json").unlink()
                (folder / "owner").unlink()
                folder.rmdir()
                if old_series != series:
                    old_series.rmdir()


def observe(data: Path, policy, *, stopped=lambda: False) -> dict:
    def check(*paths):
        for path in paths:
            if stopped() or policy.check_read(path):
                raise PermissionError

    try:
        root = data / "direct"
        check(data, root, root / "enabled")
        token = _consent(root)
        if not token:
            return dict(status="disabled", limited=False, rows=[])
        series = root / token
        check(series)
        identity = _child(series)
        rows = []
        seen = set()
        limited = False
        cutoff = time.time() - _RETENTION
        with os.scandir(series) as entries:
            for index, entry in enumerate(entries):
                if index == _MAX_ROWS or stopped():
                    limited = True
                    break
                if entry.name in seen:
                    limited = True
                    continue
                seen.add(entry.name)
                try:
                    row = _record(series / entry.name, check)
                    if not _expired(row, cutoff):
                        rows.append(row)
                except Exception:
                    limited = True
        check(data, root, root / "enabled", series)
        if token != _consent(root) or _child(series) != identity:
            raise ValueError
        return dict(status="ok", limited=limited, rows=rows)
    except Exception:
        return dict(status="unavailable", limited=True, rows=[])
