"""Compare direct, fixed and adaptive runs of disposable Windows checks."""

import _winapi
import argparse
import json
import os
import shlex
import shutil
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event
from time import monotonic, sleep

from .coordinator import Running, native
from .recipes import RecipeHost

_MARKERS = {"api": "checkout total: 42", "web": "npm total: 42"}
_TIMEOUT = 15


@dataclass
class _Result:
    ok: bool
    tree_empty: bool
    cancellation_ms: int | None = None


def _argv(root):
    # Mirror the two fixed recipes without importing or registering the plugin.
    # The scheduled arm checks its actual approval against this same argv.
    if root.name in ("api", "slow"):
        return [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
        ]
    if root.name != "web":
        raise ValueError("Unknown fixture")
    node = Path(shutil.which("node.exe"))
    cli = node.parent / "node_modules/npm/bin/npm-cli.js"
    for path in (node, cli):
        if path.drive.startswith("\\\\") or path.resolve(strict=True) != path:
            raise ValueError("Expected local Node with bundled npm")
    return [
        str(node),
        str(cli),
        "--prefix",
        str(root),
        "--workspaces=false",
        "--ignore-scripts=false",
        "--offline",
        "run",
        "test",
    ]


def _elapsed(start):
    return round((monotonic() - start) * 1000)


def _observe(root, cancel, wait):
    if root.name != "slow":
        return wait()
    marker = root / "child.pid"
    deadline = monotonic() + _TIMEOUT
    while not marker.exists():
        if monotonic() >= deadline:
            raise TimeoutError("Child not observed")
        sleep(0.01)
    child = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, int(marker.read_text()))
    try:
        if _winapi.WaitForSingleObject(child, 0) != _winapi.WAIT_TIMEOUT:
            raise RuntimeError("Child already exited")
        start = monotonic()
        if cancel() is not True:
            raise RuntimeError("Stop not accepted")
        result = wait()
        if _winapi.WaitForSingleObject(child, 0) != _winapi.WAIT_OBJECT_0:
            raise RuntimeError("Child still running")
        result.cancellation_ms = _elapsed(start)
        return result
    finally:
        _winapi.CloseHandle(child)


def _queued(client, root, *, abort=None):
    project = root.name
    recipe = "npm-test" if project == "web" else "unittest"
    ticket = client.submit(project, recipe, timeout=_TIMEOUT)
    prompt = client.approval(ticket, seconds=90)
    preview = '{"test": "node test.cjs"}' if project == "web" else ""
    expected = (
        f"Switchyard {project} / {recipe}: {preview} run {shlex.join(_argv(root))} "
        f"in {root} (executes project code; {_TIMEOUT}s). One run only."
    )
    if abort is not None and abort.is_set():
        raise RuntimeError("Trial stopped")
    if prompt != expected or client.decide(ticket, "once") is not True:
        raise RuntimeError("Unexpected approval")

    def wait():
        row = client.wait(ticket, seconds=45)
        check = row.get("check", {})
        empty = check.get("tree_empty") is True
        ok = (
            empty
            and row["project"] == project
            and row["fixture"] == recipe
            and check.get("output_complete") is True
        )
        if project == "slow":
            return _Result(ok and row["state"] == "cancelled", empty)
        passed = (
            row["state"] == "succeeded"
            and row["exit_code"] == 0
            and _MARKERS[project] in check.get("stdout", "")
        )
        return _Result(ok and passed, empty)

    return _observe(root, lambda: client.cancel(ticket), wait)


def _direct(root, *, abort=None):
    # No submissions or plugin. Reuse only the Job Object lifetime controls.
    with ExitStack() as handles:
        tree = native.job_object()
        handles.callback(native.close, tree)
        output = root.parent / (root.name + ".out")
        with output.open("xb") as out, open(os.devnull, "wb") as err:
            argv = _argv(root)
            if abort is not None and abort.is_set():
                raise RuntimeError("Trial stopped")
            proc = native.launch(tree, argv, root, out.fileno(), err.fileno())
            handles.callback(native.close, proc)
        run = Running(handles, tree, proc, monotonic())

        def cancel():
            run.reason = "cancelled"
            return True

        def wait():
            while (result := run.poll(_TIMEOUT)) is None:
                if run.reason is None and abort is not None and abort.is_set():
                    cancel()
                sleep(0.01)
            empty = native.active(tree) == 0
            if root.name == "slow":
                passed = result.state == "cancelled" and result.exit_code == 130
            else:
                passed = (
                    result.state == "succeeded"
                    and _MARKERS[root.name].encode() in output.read_bytes()
                )
            return _Result(passed and empty, empty)

        try:
            return _observe(root, cancel, wait)
        except BaseException:
            # A missing marker must not race workspace deletion with live children.
            if run.reason is None:
                cancel()
                wait()
            raise


def _trial(mode):
    # Setup and teardown are outside both clocks. The direct arm uses the
    # host only as a generator of identical disposable projects.
    lab = RecipeHost(adaptive=True) if mode == "adaptive" else RecipeHost()
    with lab as host:
        run = _direct if mode == "direct" else partial(_queued, host.client())
        results = []
        times = []
        # Each caller handles its own prompt immediately, even at one slot.
        # Measure observed terminal feedback, not submission or launch receipts.
        abort = Event()
        with ThreadPoolExecutor(2) as pool:
            try:
                start = monotonic()
                pending = [
                    pool.submit(run, host.projects / name, abort=abort)
                    for name in _MARKERS
                ]
                while pending:
                    # Bound blocking waits so older Windows interpreters can
                    # deliver Ctrl+C even while both callers await admission.
                    done, pending = wait(
                        pending, timeout=0.1, return_when=FIRST_COMPLETED
                    )
                    for future in done:
                        results.append(future.result())
                        times.append(_elapsed(start))
                        if not results[-1].ok:
                            abort.set()
                            host.stop()
            except BaseException:
                # Close admission before the executor joins waiting callers.
                # The broker also rejects decisions racing the local flag.
                abort.set()
                host.stop()
                raise
        if all(r.ok for r in results):
            results.append(run(host.projects / "slow"))
        return dict(
            first_feedback_ms=times[0],
            batch_ms=times[-1],
            cancellation_ms=results[-1].cancellation_ms,
            errors=sum(not r.ok for r in results),
            tree_empty=all(r.tree_empty for r in results),
        )


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Don't echo rejected arguments (possibly paths or commands).
        self.exit(2, self.format_usage())


def main(argv=None):
    parser = _Parser(prog="benchmark", description=__doc__, allow_abbrev=False)
    parser.add_argument("--disposable", action="store_true", required=True)
    parser.add_argument("--rounds", type=int, default=1, choices=range(1, 6))
    args = parser.parse_args(argv)
    trials = []
    order = ("direct", "fixed", "adaptive")
    for number in range(1, args.rounds + 1):
        results = {}
        for mode in order:
            try:
                result = _trial(mode)
            except (Exception, KeyboardInterrupt) as exc:
                # A lost reply is not permission to replay a decision or stop.
                failure = "timeout" if isinstance(exc, TimeoutError) else "aborted"
                result = dict(errors=1, tree_empty=False, failure=failure)
            results[mode] = dict(round=number, mode=mode, overhead_ms=None, **result)
            trials.append(results[mode])
            if result["errors"]:
                print(json.dumps({"trials": trials}))
                return 1
        baseline = results["direct"]["batch_ms"]
        for row in results.values():
            row["overhead_ms"] = row["batch_ms"] - baseline
        order = order[1:] + order[:1]
    print(json.dumps({"trials": trials}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
