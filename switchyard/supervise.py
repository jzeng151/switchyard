"""Dedicated finite Windows supervisor. Run with Python -I -B."""

import os
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import native
import runner


class Tail:
    def __init__(self, stack):
        self.r, self.w = os.pipe()
        stack.callback(os.close, self.w)
        self.data = bytearray()
        self.complete = self.truncated = False
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        with os.fdopen(self.r, "rb", buffering=0) as stream:
            while chunk := stream.read(16384):
                self.data.extend(chunk)
                if len(self.data) > 65536:
                    self.truncated = True
                    del self.data[:-65536]
        self.complete = True


def fingerprint(root, name):
    import hashlib
    from pathlib import Path

    digest = hashlib.sha256()

    def fail(exc):
        raise exc

    try:
        total = 0
        python = name == "unittest"
        for directory, dirs, files in os.walk(
            root / "tests" if python else root, onerror=fail
        ):
            if not python:
                dirs[:] = [
                    d
                    for d in dirs
                    if d.lower()
                    not in {
                        ".git",
                        "node_modules",
                        "dist",
                        "build",
                        ".next",
                        "coverage",
                        "test-results",
                        "playwright-report",
                    }
                ]
            dirs.sort()
            if any(
                (Path(directory) / d).is_junction()
                or (Path(directory) / d).is_symlink()
                for d in dirs
            ):
                return None
            for filename in sorted(files):
                if not filename.lower().endswith(
                    ".py"
                    if python
                    else (
                        ".js",
                        ".jsx",
                        ".mjs",
                        ".cjs",
                        ".ts",
                        ".tsx",
                        ".mts",
                        ".cts",
                        ".html",
                        ".css",
                        ".json",
                        ".vue",
                        ".svelte",
                    )
                ):
                    continue
                p = Path(directory) / filename
                total += p.stat().st_size
                if total > 32000000 or p.is_symlink():
                    return None
                digest.update(p.relative_to(root).as_posix().encode() + b"\0")
                digest.update(hashlib.sha256(p.read_bytes()).digest())
        return digest.hexdigest()
    except OSError:
        return None


def snapshot(out, err):
    return dict(
        stdout=out.data.decode("utf8", "replace"),
        stderr=err.data.decode("utf8", "replace"),
        stdout_truncated=out.truncated,
        stderr_truncated=err.truncated,
    )


def watch_tree(job, tree, proc, deadline, out, err, measure):
    """One execution budget and one cancel signal until the last member exits."""
    grace_end = None
    last_live = 0
    rc = None
    while True:
        if rc is None:
            rc = native.poll(proc, 0)
        now = time.monotonic()
        if rc is not None and grace_end is None:
            grace_end = now + 0.5
        cancel = (job / "cancel").exists()
        remaining = native.active(tree)
        expired = now >= deadline
        if not remaining and rc is not None:
            # A completion can race the final stop request. Acknowledge it if
            # observed, but never change a result already published.
            return rc, "cancelled" if cancel else None, False
        grace_over = grace_end is not None and now >= grace_end
        if cancel or expired or grace_over:
            reason = "cancelled" if cancel else "timed_out" if expired else None
            leftovers = rc is not None and bool(remaining)
            if remaining:
                native.jobs.TerminateJobObject(
                    tree, 124 if reason == "timed_out" else 130
                )
            if rc is None:
                rc = native.poll(proc, 2500)
            # This budget only verifies termination. It never extends execution.
            verify_until = time.monotonic() + 3
            while native.active(tree) and time.monotonic() < verify_until:
                time.sleep(0.01)
            return rc, reason, leftovers
        # Don't spend the last part of the budget writing status snapshots.
        if grace_end is None and deadline - now > 0.25 and now - last_live > 0.4:
            live = snapshot(out, err)
            live["metrics"] = measure()
            try:
                runner.publish(job / "live.json", live, durable=False)
            except OSError:
                pass
            last_live = now
        until = min(deadline, grace_end) if grace_end is not None else deadline
        time.sleep(max(0, min(0.01 if grace_end else 0.03, until - time.monotonic())))


def execute(job, root, timeout, plan):
    with ExitStack() as stack:
        tree = native.job_object()
        stack.callback(tree.Close)
        with ExitStack() as writers:
            out, err = Tail(writers), Tail(writers)
            started_at = time.time()
            started = time.monotonic()
            deadline = started + timeout
            proc = native.launch(tree, plan.argv, root, out.w, err.w)
            stack.callback(native.close, proc)

        def measure(*, finished=False):
            return {
                "started_at_unix_s": started_at,
                "finished_at_unix_s": time.time() if finished else None,
                "elapsed_seconds": time.monotonic() - started,
                **native.accounting(tree),
            }

        rc, end_state, leftovers = watch_tree(
            job, tree, proc, deadline, out, err, measure
        )
        empty = not native.active(tree)
        metrics = measure(finished=empty)
        out.thread.join(1)
        err.thread.join(1)
        state = end_state or ("failed" if rc else "succeeded")
        if not empty or rc is None:
            state = "cleanup_unverified"
        return dict(
            exit_code=rc,
            state=state,
            tree_empty=empty,
            leftovers_ended=leftovers and empty,
            output_complete=out.complete and err.complete,
            metrics=metrics,
            **snapshot(out, err),
        )


def approved_recipe(job, root, timeout, name, executable, grant):
    # Re-read after the source scan, immediately before native process creation.
    try:
        plan = runner.resolve(root, name, executable)
        if (
            runner.worktree_identity(root, name) == grant["identity"]
            and runner.command(job, root, timeout, plan) == grant["command"]
            and grant["evidence"] == plan.evidence
            and 0 <= time.time() - grant["issued"] <= 60
        ):
            return plan
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return None


def main():
    job, root = map(Path, sys.argv[1:3])
    timeout = int(sys.argv[3])
    import json
    import msvcrt

    try:
        grant = json.loads((job / "grant.json").read_text())
        name = sys.argv[4]
        expected = grant["command"]
        if (
            not 1 <= timeout <= 3600
            or not 0 <= time.time() - grant["issued"] <= 60
            or grant["identity"] != runner.worktree_identity(root, name)
            or [s.replace("\\", "/") for s in sys.argv[1:]]
            != [s.replace("\\", "/") for s in expected[4:]]
        ):
            return 64
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return 64
    with (job / "owner").open("x+b") as owner:
        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        start = fingerprint(root, name)
        if (job / "cancel").exists():
            result = dict(
                state="cancelled", tree_empty=True, exit_code=None, output_complete=True
            )
        else:
            try:
                plan = approved_recipe(job, root, timeout, name, sys.argv[6], grant)
                if plan is None:
                    result = dict(
                        state="approval_changed",
                        tree_empty=True,
                        exit_code=None,
                        output_complete=True,
                    )
                else:
                    result = execute(job, root, timeout, plan)
            except Exception as exc:
                result = dict(
                    state="cleanup_unverified",
                    error=str(exc),
                    tree_empty=None,
                    exit_code=None,
                    output_complete=False,
                )
        end = fingerprint(root, name)
        result.update(
            recipe=name,
            start_fingerprint=start,
            end_fingerprint=end,
            inputs="unknown"
            if not start or not end
            else ("unchanged" if start == end else "changed"),
        )
        runner.publish(job / "result.json", result)
    print(
        "Switchyard",
        job.name,
        result["state"],
        result["exit_code"],
        "inputs:",
        result["inputs"],
        "tree empty:",
        result["tree_empty"],
        "output complete:",
        result["output_complete"],
        "leftovers ended:",
        result.get("leftovers_ended", False),
        "metrics:",
        json.dumps(result.get("metrics")),
    )
    if not result["tree_empty"] or not result["output_complete"]:
        return 125
    if result["state"] == "timed_out":
        return 124
    if result["state"] == "cancelled":
        return 130
    return result["exit_code"] if result["exit_code"] is not None else 125


if __name__ == "__main__":
    sys.exit(main())
