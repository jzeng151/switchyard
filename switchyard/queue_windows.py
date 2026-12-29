"""Read the Windows helper's tickets without its mutex or its cleanup code."""

import _winapi
import ctypes as c
import msvcrt
import os
import stat
import threading
import time
from ctypes import wintypes as w
from pathlib import Path

if __package__:
    from .native import api, close, wait
else:  # The isolated supervisor and terminal tracker load siblings directly.
    from native import api, close, wait

_open = api(
    "CreateFileW",
    w.HANDLE,
    w.LPCWSTR,
    w.DWORD,
    w.DWORD,
    w.LPVOID,
    w.DWORD,
    w.DWORD,
    w.HANDLE,
)
_final_path = api(
    "GetFinalPathNameByHandleW", w.DWORD, w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD
)
_read_file = api(
    "ReadFile", w.BOOL, w.HANDLE, w.LPVOID, w.DWORD, c.POINTER(w.DWORD), w.LPVOID
)
_drive_type = api("GetDriveTypeW", w.UINT, w.LPCWSTR)
_process = api("OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_times = api("GetProcessTimes", w.BOOL, w.HANDLE, *[c.POINTER(c.c_uint64)] * 4)


class _Memory(c.Structure):
    _fields_ = [("length", w.DWORD), ("load", w.DWORD)] + [
        (name, c.c_uint64)
        for name in (
            "ram",
            "ram_free",
            "commit",
            "commit_free",
            "virtual",
            "virtual_free",
            "extended",
        )
    ]


_memory = api("GlobalMemoryStatusEx", w.BOOL, c.POINTER(_Memory))
_system = api("GetSystemTimes", w.BOOL, *[c.POINTER(c.c_uint64)] * 3)
_cpu_lock = threading.Lock()
_previous = None


def _cpu_point():
    idle, kernel, user = (c.c_uint64() for _ in range(3))
    if _system(idle, kernel, user):
        return time.monotonic(), idle.value, kernel.value + user.value  # includes idle


def _usage(prior, current, max_seconds):
    if not prior or not current or not 0.1 <= current[0] - prior[0] <= max_seconds:
        return None
    total = current[2] - prior[2]
    idle = current[1] - prior[1]
    if total > 0 and 0 <= idle <= total:
        return round(100 * (1 - idle / total), 1)


def _cpu():
    global _previous
    with _cpu_lock:
        current = _cpu_point()
        prior = _previous
        if current and (not prior or current[0] - prior[0] >= 0.1):
            _previous = current
        return _usage(prior, current, 30)


def _gpu():
    # An unavailable counter or provider must not hide CPU or memory readings.
    try:
        from .gpu_windows import gpu_percent

        value = gpu_percent()
        if type(value) in (float, int) and 0 <= value <= 100:
            return round(float(value), 1)
    except Exception:
        pass
    return None


def _available():
    mem = _Memory(length=c.sizeof(_Memory))
    valid = _memory(mem)
    return {
        "available_ram_bytes": mem.ram_free if valid else None,
        "available_commit_bytes": mem.commit_free if valid else None,
    }


def resources():
    return {**_available(), "cpu_percent": _cpu(), "gpu_percent": _gpu()}


def headroom():
    """One independent pair. Do not warm or consume the dashboard's CPU sample."""
    first = _cpu_point()
    if first:
        time.sleep(0.15)
    return {**_available(), "cpu_percent": _usage(first, _cpu_point(), 1)}


def directory(path):
    if (
        not path.is_absolute()
        or len(path.drive) != 2
        or path == path.parent
        or ".." in path.parts
        or os.path.isreserved(path)
        or _drive_type(path.anchor) != 3  # DRIVE_FIXED
    ):
        raise ValueError
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError
    return info.st_dev, info.st_ino


def expanded_directory(source):
    # Final handle names use long components. Expand 8.3 names only after
    # rejecting redirects, and verify both spellings name the same directory.
    identity = directory(source)
    root = Path(_winapi.GetLongPathName(str(source)))
    if str(root) != str(source) and directory(root) != identity:
        raise ValueError
    return root, identity


def regular(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _open_reader(path):
    # GENERIC_READ, share READ | WRITE | DELETE, OPEN_EXISTING, OPEN_REPARSE_POINT.
    # Ordinary Python open prevents the helper from deleting a finished ticket.
    handle = _open(str(path), 0x80000000, 7, None, 3, 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        raise OSError
    try:
        name = c.create_unicode_buffer(32768)
        if not 0 < _final_path(handle, name, len(name), 0) < len(name):
            raise OSError
        if os.path.normcase(name.value) != os.path.normcase("\\\\?\\" + str(path)):
            raise ValueError
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        close(handle)
        raise


def lease_held(path):
    """Observe the supervisor's first-byte lock without ever claiming it."""
    before = path.lstat()
    if not regular(before) or before.st_size:
        raise ValueError
    fd = _open_reader(path)
    try:
        info = os.fstat(fd)
        if not regular(info) or info.st_size or not os.path.samestat(info, before):
            raise ValueError
        # On an empty owner file the read reaches EOF unless byte zero is locked.
        handle = msvcrt.get_osfhandle(fd)
        byte, count = c.c_char(), w.DWORD()
        ok = _read_file(handle, c.byref(byte), 1, c.byref(count), None)
        if not ok and c.get_last_error() != 33:  # ERROR_LOCK_VIOLATION
            raise OSError
    finally:
        os.close(fd)
    after = path.lstat()
    if (
        count.value
        or not regular(after)
        or after.st_size
        or not os.path.samestat(info, after)
    ):
        raise ValueError
    return not ok


def read(path, *, max_bytes=16384):
    if type(max_bytes) is not int or not 0 <= max_bytes <= 2 * 1024 * 1024:
        raise ValueError
    fd = _open_reader(path)
    try:
        info = os.fstat(fd)
        if not regular(info) or info.st_size > max_bytes:
            raise ValueError
        data = os.read(fd, max_bytes + 1)
    finally:
        os.close(fd)
    # A delete-pending file may only disappear when our shared handle closes.
    after = path.lstat()
    if (
        not regular(after)
        or not os.path.samestat(info, after)
        or info.st_size != len(data)
        or after.st_size != len(data)
        or len(data) > max_bytes
    ):
        raise ValueError
    return data


def live(pid, created_ns, since):
    # SYNCHRONIZE | QUERY_LIMITED_INFORMATION. A recycled PID isn't the owner.
    if not 0 < pid <= 0xFFFFFFFF:
        return False
    handle = _process(0x101000, False, pid)
    if not handle:
        return False
    try:
        start, end, kernel, user = (c.c_uint64() for _ in range(4))
        if not _times(handle, start, end, kernel, user):
            return False
        start_ns = (start.value - 116444736000000000) * 100
        # Allow small wall-clock skew, not an age limit on long-lived helpers.
        return (
            start_ns <= created_ns
            and start_ns / 1_000_000_000 <= since + 120
            and wait(handle, 0) == 258  # WAIT_TIMEOUT
        )
    finally:
        close(handle)
