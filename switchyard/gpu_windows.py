"""On-demand Windows GPU Engine samples; no background collection."""

import ctypes as c
import re
from ctypes import wintypes as w
from functools import cache
from threading import Lock
from time import monotonic_ns
from types import SimpleNamespace

_COUNTER = r"\GPU Engine(*)\Utilization Percentage"
_INSTANCE = re.compile(
    r"pid_([0-9]{1,10})_(luid_0x[0-9a-f]{8}_0x[0-9a-f]{8}"
    r"_phys_[0-9]{1,10}_eng_[0-9]{1,10})_engtype_[a-z0-9_ -]+"
)
_MORE_DATA = w.LONG(0x800007D2).value
_BAD_HANDLES = (None, w.HANDLE(-1).value)
_MIN_NS, _MAX_NS = 100_000_000, 30_000_000_000
_state = SimpleNamespace(lock=Lock(), previous=None)


class _Raw(c.Structure):
    _fields_ = [
        ("status", w.DWORD),
        ("timestamp", w.FILETIME),
        ("busy", c.c_longlong),
        ("clock", c.c_longlong),
        ("multi_count", w.DWORD),
    ]


class _Item(c.Structure):
    # Never let ctypes dereference a name before checking the buffer bounds.
    _fields_ = [("name", c.c_void_p), ("raw", _Raw)]


@cache
def _pdh():
    dll = c.WinDLL("pdh.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32

    def bind(fn, *args):
        fn.argtypes = args
        fn.restype = w.LONG  # PDH_STATUS, signed even for PDH_MORE_DATA

    bind(dll.PdhOpenQueryW, w.LPCWSTR, c.c_size_t, w.PHANDLE)
    bind(dll.PdhCloseQuery, w.HANDLE)
    bind(dll.PdhAddEnglishCounterW, w.HANDLE, w.LPCWSTR, c.c_size_t, w.PHANDLE)
    bind(dll.PdhCollectQueryData, w.HANDLE)
    bind(dll.PdhGetRawCounterValue, w.HANDLE, w.LPDWORD, c.POINTER(_Raw))
    bind(dll.PdhGetRawCounterArrayW, w.HANDLE, w.LPDWORD, w.LPDWORD, c.POINTER(_Item))
    return dll


def _check(status):
    if status:
        raise OSError


def _decode(buffer, size, count):
    header = count * c.sizeof(_Item)
    if not 0 < count <= 16384 or not header < size <= len(buffer):
        raise ValueError
    clock, totals = None, {}
    for item in (_Item * count).from_buffer(buffer):
        raw = item.raw
        if raw.status not in (0, 1) or raw.clock <= 0:  # VALID_DATA or NEW_DATA
            raise ValueError
        if clock is not None and raw.clock != clock:
            raise ValueError
        offset = (item.name or 0) - c.addressof(buffer)
        if not header <= offset < size or offset % 2:
            raise ValueError
        limit = min(256, (size - offset) // 2)
        name = (c.c_wchar * limit).from_buffer(buffer, offset).value
        match = _INSTANCE.fullmatch(name.lower())
        if not match or len(name) == limit:
            raise ValueError
        # Carry only process-local opaque keys and ticks across calls.
        pid, engine = match.groups()
        key = hash(engine), hash(pid)
        if key in totals:
            raise ValueError
        totals[key] = raw.busy
        clock = raw.clock
    return clock, totals


def _read_array(read, counter):
    for _ in range(2):
        size, count = w.DWORD(), w.DWORD()
        if read(counter, size, count, None) != _MORE_DATA:
            raise OSError
        if not 0 < size.value <= 4 << 20:
            raise ValueError
        buffer = c.create_string_buffer(size.value)
        items = c.cast(c.addressof(buffer), c.POINTER(_Item))
        status = read(counter, size, count, items)
        if status == _MORE_DATA:
            continue  # PDH requires sizing again from zero after a resize.
        _check(status)
        return _decode(buffer, size.value, count.value)
    raise OSError


def _snapshot():
    pdh = _pdh()
    query, counter = w.HANDLE(), w.HANDLE()
    try:
        _check(pdh.PdhOpenQueryW(None, 0, query))
        if query.value in _BAD_HANDLES:
            raise OSError
        _check(pdh.PdhAddEnglishCounterW(query, _COUNTER, 0, counter))
        if counter.value in _BAD_HANDLES:
            raise OSError
        _check(pdh.PdhCollectQueryData(query))
        kind = w.DWORD()
        _check(pdh.PdhGetRawCounterValue(counter, kind, _Raw()))
        if kind.value != 0x20510500:  # PERF_100NSEC_TIMER
            raise ValueError
        return _read_array(pdh.PdhGetRawCounterArrayW, counter)
    finally:
        # Closing a query also releases its counters, even on a failed read.
        if query.value not in _BAD_HANDLES:
            _check(pdh.PdhCloseQuery(query))


def _busiest(old, totals, elapsed):
    if old.keys() != totals.keys():  # A partial sum can look like an idle GPU.
        return None
    busy = {}
    for key, value in totals.items():
        engine, _ = key
        # Signed absolute readings can be negative; only deltas matter.
        delta = value - old[key]
        if delta < 0:
            return None
        busy[engine] = busy.get(engine, 0) + delta
    peak = max(busy.values())
    return round(100 * peak / elapsed, 1) if peak <= elapsed else None


def gpu_percent() -> float | None:
    """Return the busiest sampled engine's utilization or None if unavailable."""
    state = _state  # Keep the lock and its baseline together across module reloads.
    if not state.lock.acquire(blocking=False):
        return None
    try:
        prior = state.previous
        if prior and monotonic_ns() - prior[0] < _MIN_NS:
            return None
        clock, totals = _snapshot()
        now = monotonic_ns()
        result = None
        if prior and now - prior[0] <= _MAX_NS:
            _, old_clock, old = prior
            # PERF_100NSEC_TIMER: both values are ticks of 100 ns. Use the
            # provider's denominator, not time spent loading and calling PDH.
            elapsed = clock - old_clock
            if 0 <= elapsed * 100 < _MIN_NS:
                return None
            if _MIN_NS <= elapsed * 100 <= _MAX_NS:
                result = _busiest(old, totals, elapsed)
        state.previous = now, clock, totals
        return result
    except Exception:
        state.previous = None
        return None
    finally:
        state.lock.release()
