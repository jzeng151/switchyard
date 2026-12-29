"""Windows 10+ only. Attach the job atomically in CreateProcessW, never after launch."""

import ctypes as c
import msvcrt
import os
import subprocess
from contextlib import ExitStack, suppress
from ctypes import wintypes as w

k = c.WinDLL("kernel32", use_last_error=True)
PTR = c.c_void_p
SIZE = c.c_size_t
JOB_LIST = 0x2000D
HANDLE_LIST = 0x20002
EXTENDED_STARTUPINFO_PRESENT = 0x80000


class Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("reserved", w.LPWSTR),
        ("desktop", w.LPWSTR),
        ("title", w.LPWSTR),
        ("geometry", w.DWORD * 7),
        ("flags", w.DWORD),
        ("show", w.WORD),
        ("reserved2", w.WORD),
        ("bytes", PTR),
        ("stdin", w.HANDLE),
        ("stdout", w.HANDLE),
        ("stderr", w.HANDLE),
        ("attributes", PTR),
    ]


class Info(c.Structure):
    _fields_ = [
        ("process", w.HANDLE),
        ("thread", w.HANDLE),
        ("pid", w.DWORD),
        ("tid", w.DWORD),
    ]


def api(name, result, *args):
    fn = getattr(k, name)
    fn.argtypes = list(args)
    fn.restype = result
    return fn


init = api(
    "InitializeProcThreadAttributeList", w.BOOL, PTR, w.DWORD, w.DWORD, c.POINTER(SIZE)
)
update = api(
    "UpdateProcThreadAttribute", w.BOOL, PTR, w.DWORD, SIZE, PTR, SIZE, PTR, PTR
)
delete = api("DeleteProcThreadAttributeList", None, PTR)
create = api(
    "CreateProcessW",
    w.BOOL,
    w.LPCWSTR,
    w.LPWSTR,
    PTR,
    PTR,
    w.BOOL,
    w.DWORD,
    PTR,
    w.LPCWSTR,
    c.POINTER(Startup),
    c.POINTER(Info),
)
close = api("CloseHandle", w.BOOL, w.HANDLE)
wait = api("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
code = api("GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))


def require(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


# winnt.h: the isolated gateway Python does not necessarily have pywin32.
# SIZE_T and ULONG_PTR are pointer-sized, even though DWORD stays 32-bit.
class BasicAccounting(c.Structure):
    _fields_ = [
        ("TotalUserTime", w.LARGE_INTEGER),
        ("TotalKernelTime", w.LARGE_INTEGER),
        ("ThisPeriodTotalUserTime", w.LARGE_INTEGER),
        ("ThisPeriodTotalKernelTime", w.LARGE_INTEGER),
        ("TotalPageFaultCount", w.DWORD),
        ("TotalProcesses", w.DWORD),
        ("ActiveProcesses", w.DWORD),
        ("TotalTerminatedProcesses", w.DWORD),
    ]


class BasicLimits(c.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", w.LARGE_INTEGER),
        ("PerJobUserTimeLimit", w.LARGE_INTEGER),
        ("LimitFlags", w.DWORD),
        ("MinimumWorkingSetSize", SIZE),
        ("MaximumWorkingSetSize", SIZE),
        ("ActiveProcessLimit", w.DWORD),
        ("Affinity", SIZE),
        ("PriorityClass", w.DWORD),
        ("SchedulingClass", w.DWORD),
    ]


class ExtendedLimits(c.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicLimits),
        ("IoInfo", w.ULARGE_INTEGER * 6),  # IO_COUNTERS
        ("ProcessMemoryLimit", SIZE),
        ("JobMemoryLimit", SIZE),
        ("PeakProcessMemoryUsed", SIZE),
        ("PeakJobMemoryUsed", SIZE),
    ]


BASIC_ACCOUNTING = 1
EXTENDED_LIMITS = 9
KILL_ON_CLOSE = 0x2000
create_job = api("CreateJobObjectW", w.HANDLE, PTR, w.LPCWSTR)
set_job = api("SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, PTR, w.DWORD)
query_job = api(
    "QueryInformationJobObject", w.BOOL, w.HANDLE, c.c_int, PTR, w.DWORD, PTR
)
terminate_job = api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)


def job_object():
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = KILL_ON_CLOSE
    job = create_job(None, None)
    require(job)
    try:
        require(set_job(job, EXTENDED_LIMITS, c.byref(limits), c.sizeof(limits)))
    except BaseException:
        close(job)
        raise
    return job


def terminate(job, exit_code):
    require(terminate_job(job, exit_code))


def query(job, kind):
    info = {BASIC_ACCOUNTING: BasicAccounting, EXTENDED_LIMITS: ExtendedLimits}[kind]()
    require(query_job(job, kind, c.byref(info), c.sizeof(info), None))
    return info


def active(job):
    return query(job, BASIC_ACCOUNTING).ActiveProcesses


def accounting(job):
    # Optional counters must never replace a result or weaken active() checks.
    stats = {"cpu_seconds": None, "total_processes": None, "peak_commit_bytes": None}
    with suppress(OSError):
        basic = query(job, BASIC_ACCOUNTING)
        stats["total_processes"] = basic.TotalProcesses
        # Windows reports cumulative user and kernel times in 100 ns ticks.
        ticks = basic.TotalUserTime + basic.TotalKernelTime
        stats["cpu_seconds"] = ticks / 10_000_000
    with suppress(OSError):
        stats["peak_commit_bytes"] = query(job, EXTENDED_LIMITS).PeakJobMemoryUsed
    return stats


class ProcessCreationError(OSError):
    """CreateProcessW explicitly failed, so there is no child to account for."""


def launch(job, argv, cwd, out, err, *, terminal=False):
    # Dedicated supervisor: only the listed handles cross into the child. The job
    # handle must never be inherited or kill-on-close will not be effective.
    with ExitStack() as stack:
        if terminal:
            # Duplicate rather than changing the parent's standard handles.
            files = []
            for fd in (0, out, err):
                duplicate = os.dup(fd)
                stack.callback(os.close, duplicate)
                files.append(duplicate)
        else:
            null = stack.enter_context(open(os.devnull, "rb"))
            files = (null.fileno(), out, err)
        for fd in files:
            os.set_inheritable(fd, True)
            stack.callback(os.set_inheritable, fd, False)
        handles = (w.HANDLE * 3)(*(msvcrt.get_osfhandle(fd) for fd in files))
        group = (w.HANDLE * 1)(int(job))
        size = SIZE()
        init(None, 2, 0, c.byref(size))
        attrs = c.create_string_buffer(size.value)
        require(init(attrs, 2, 0, c.byref(size)))
        stack.callback(delete, attrs)
        for key, value in [(HANDLE_LIST, handles), (JOB_LIST, group)]:
            require(update(attrs, 0, key, value, c.sizeof(value), None, None))
        si = Startup(
            cb=c.sizeof(Startup),
            flags=subprocess.STARTF_USESTDHANDLES,
            stdin=handles[0],
            stdout=handles[1],
            stderr=handles[2],
            attributes=c.addressof(attrs),
        )
        if terminal:
            # Same console and unmodified parent environment, including stdin.
            return _spawn(argv, cwd, si, EXTENDED_STARTUPINFO_PRESENT, None)
        keep = {
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "WINDIR",
            "COMSPEC",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
            "NUMBER_OF_PROCESSORS",
        }
        env = {k.upper(): v for k, v in os.environ.items() if k.upper() in keep}
        if os.path.basename(argv[0]).lower() == "node.exe":
            if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
                env["PLAYWRIGHT_BROWSERS_PATH"] = os.environ["PLAYWRIGHT_BROWSERS_PATH"]
            env.update(
                CI="1", PATH=os.path.dirname(argv[0]) + os.pathsep + env.get("PATH", "")
            )
        block = "\0".join(f"{k}={v}" for k, v in sorted(env.items())) + "\0"
        flags = (
            EXTENDED_STARTUPINFO_PRESENT | subprocess.CREATE_NO_WINDOW | 0x400
        )  # UNICODE_ENVIRONMENT
        return _spawn(argv, cwd, si, flags, c.create_unicode_buffer(block))


def _spawn(argv, cwd, si, flags, environment):
    info = Info()
    if not create(
        argv[0],
        c.create_unicode_buffer(subprocess.list2cmdline(argv)),
        None,
        None,
        True,
        flags,
        environment,
        str(cwd),
        c.byref(si),
        c.byref(info),
    ):
        raise ProcessCreationError(c.get_last_error(), "CreateProcessW failed")
    close(info.thread)
    return info.process


def poll(process, ms):
    status = wait(process, ms)
    if status == 258:  # WAIT_TIMEOUT
        return None
    require(status == 0)
    exit_code = w.DWORD()
    require(code(process, c.byref(exit_code)))
    return exit_code.value
