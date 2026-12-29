"""Explicit Windows terminal profiling. Run with python -I -B track.py."""

import ctypes
import json
import os
import signal
import sys
import time
from contextlib import ExitStack, suppress
from pathlib import Path

try:
    if __package__:
        from . import direct, native, queue_windows
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import direct
        import native
        import queue_windows
except Exception:
    direct = None


def profile_data():
    home = Path(os.environ["HERMES_HOME"])
    queue_windows.directory(home)
    # Compare only after checking each original component for redirects.
    if home.resolve(strict=True) != home:
        raise ValueError
    data = home / "plugin-data" / "switchyard"
    for path in (data.parent, data):
        try:
            queue_windows.directory(path)
        except FileNotFoundError:
            break
    return data


def refuse(message, code=125):
    print(message, file=sys.stderr)
    return code


def executable(name):
    # Resolve the exact image, not PATHEXT fallbacks or an implicit cwd match.
    if not Path(name).suffix:
        name += ".exe"
    if os.path.dirname(name):
        return os.path.abspath(name)
    for directory in os.get_exec_path():
        if directory:
            candidate = Path(directory.strip('"')) / name
            if candidate.is_file():
                return str(candidate.absolute())
    raise FileNotFoundError


def wait_empty(tree, seconds, stopped=lambda: False):
    deadline = time.monotonic() + seconds
    while native.active(tree):
        if stopped() or time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def execute(tree, publisher, argv, stopped):
    started_at = time.time()
    started = time.monotonic()

    def measure(finished=False):
        try:
            counters = native.accounting(tree)
        except Exception:
            counters = dict(
                cpu_seconds=None, total_processes=None, peak_commit_bytes=None
            )
        return {
            "started_at_unix_s": started_at,
            "finished_at_unix_s": time.time() if finished else None,
            "elapsed_seconds": time.monotonic() - started,
            **counters,
        }

    try:
        program = executable(argv[0])
        if stopped():
            return 130, "cancelled", measure(True)
        proc = native.launch(
            tree, [program, *argv[1:]], os.getcwd(), 1, 2, terminal=True
        )
    except OSError:
        return (
            refuse("Switchyard could not start the executable."),
            "failed",
            measure(True),
        )

    rc = None
    next_sample = started
    try:
        while rc is None and not stopped():
            if time.monotonic() >= next_sample:
                publisher.submit(None, measure())
                next_sample = time.monotonic() + 0.5
            rc = native.poll(proc, 50)
        # The root owns the exit code. Let its children finish briefly, then
        # bound the drain independently of descendants holding console handles.
        empty = wait_empty(tree, 0.5, stopped)
        if not empty:
            native.terminate(tree, 130)
            empty = wait_empty(tree, 3)
    except OSError:
        empty = False  # Kill-on-close remains in force.
    finally:
        native.close(proc)

    if stopped():
        rc, state = 130, "cancelled"
    else:
        state = "failed" if rc else "succeeded"
    if not empty or rc is None:
        state = "cleanup_unverified"
    return rc if rc is not None else 125, state, measure(True)


def run(data, kind, argv):
    interrupted = False

    def cancel(*_):
        # Don't unwind through CreateProcessW or a partially published sample.
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGINT, cancel)
    writer = None
    publisher = None
    try:
        # A launcher can pass on Windows' ignore-Ctrl+C flag even when Python
        # has a SIGINT handler. Clear it here, before the child inherits it.
        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
        with ExitStack() as handles:
            tree = native.job_object()
            handles.callback(native.close, tree)
            writer = direct.begin(data, "terminal", kind)
            if writer is None:
                return refuse(
                    "Direct profiling disabled. Enable it for this profile first."
                )
            publisher = direct.Publisher(lambda: writer)
            rc, state, metrics = execute(tree, publisher, argv, lambda: interrupted)
        publisher.submit(state, metrics)
        return rc
    finally:
        if publisher is not None:
            publisher.close()
        elif writer is not None:
            with suppress(Exception):
                writer.close()
        signal.signal(signal.SIGINT, previous)


def operator_policy(data):
    class Operator:
        # Local CLI, not an SDK call. Restrict reads to this profile's store.
        @staticmethod
        def check_read(path):
            return path != data and not path.is_relative_to(data / "direct")

    return Operator


def forecast(data, kind):
    if __package__:
        from .prediction import predict
    else:
        from prediction import predict

    return predict(direct.observe(data, operator_policy(data)), "terminal", kind)


def shadow_command(args):
    if __package__:
        from . import shadow_window
    else:
        import shadow_window

    reading = args == ["shadow"]
    if not reading and not (
        len(args) == 3
        and args[1] == "--seconds"
        and 1 <= len(args[2]) <= 4
        and args[2].isascii()
        and args[2].isdecimal()
        and not args[2].startswith("0")
        and 2 <= int(args[2]) <= shadow_window.shadow.MAX_SECONDS
    ):
        return refuse("Usage: track.py shadow [--seconds 2..3600]", 2)
    data = profile_data()
    policy = operator_policy(data)
    if reading:
        result = shadow_window.read(data, policy)
    else:

        def ready():
            print(
                "Observing direct starts. No work will be delayed.",
                file=sys.stderr,
                flush=True,
            )

        result = shadow_window.capture(data, policy, int(args[2]), ready=ready)
    print(json.dumps(result, allow_nan=False))
    return 0


def main(args):
    if direct is None:
        return refuse("Switchyard requires the native Windows tracker.")
    if args[:1] == ["shadow"]:
        try:
            return shadow_command(args)
        except KeyboardInterrupt:
            return refuse("Shadow observation interrupted.", 130)
        except Exception:
            return refuse(
                "Shadow observation unavailable. Check HERMES_HOME, direct opt-in, system clock, other windows and storage."
            )
    predicting = (
        len(args) == 3
        and args[:2] == ["predict", "--kind"]
        and args[2] in direct.TERMINAL_KINDS
    )
    if (
        not predicting
        and args not in (["enable"], ["disable"], ["status"])
        and not (
            len(args) >= 5
            and args[:2] == ["run", "--kind"]
            and args[2] in direct.TERMINAL_KINDS
            and args[3] == "--"
            and args[4]
            and Path(args[4]).suffix.lower() in ("", ".exe")
        )
    ):
        return refuse(
            "Usage: track.py enable | disable | status | shadow [--seconds N] | predict --kind KIND | run --kind KIND -- program.exe [args ...]",
            2,
        )
    try:
        data = profile_data()
    except (KeyError, ValueError, OSError):
        return refuse("Set HERMES_HOME to an existing direct local directory.", 2)
    try:
        if args[0] == "run":
            return run(data, args[2], args[4:])
        if predicting:
            print(json.dumps(forecast(data, args[2]), allow_nan=False))
        elif args == ["status"]:
            print(json.dumps({"enabled": direct.active(data)}))
        else:
            direct.set_enabled(data, args == ["enable"])
        return 0
    except Exception:
        return refuse("Direct profiling unavailable. Check the profile data directory.")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
