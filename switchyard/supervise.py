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


def fingerprint(root):
    import hashlib
    from pathlib import Path

    digest = hashlib.sha256()

    def fail(exc):
        raise exc

    try:
        total = 0
        for directory, dirs, files in os.walk(root / "tests", onerror=fail):
            dirs.sort()
            if any(
                (Path(directory) / d).is_junction()
                or (Path(directory) / d).is_symlink()
                for d in dirs
            ):
                return None
            for filename in sorted(files):
                if not filename.lower().endswith(".py"):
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


def watch_tree(job, tree, proc, deadline, out, err):
    """One execution budget and one cancel signal until the last member exits."""
    grace_end = None
    last_live = 0
    previous = None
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
            if live != previous and (out.data or err.data):
                try:
                    runner.publish(job / "live.json", live, durable=False)
                    previous = live
                except OSError:
                    pass
            last_live = now
        until = min(deadline, grace_end) if grace_end is not None else deadline
        time.sleep(max(0, min(0.01 if grace_end else 0.03, until - time.monotonic())))


def execute(job, root, timeout):
    with ExitStack() as stack:
        tree = native.job_object()
        stack.callback(tree.Close)
        with ExitStack() as writers:
            out, err = Tail(writers), Tail(writers)
            deadline = time.monotonic() + timeout
            proc = native.launch(tree, runner.recipe(), root, out.w, err.w)
            stack.callback(native.close, proc)
        rc, end_state, leftovers = watch_tree(job, tree, proc, deadline, out, err)
        empty = not native.active(tree)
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
            **snapshot(out, err),
        )


def main():
    job, root = map(Path, sys.argv[1:3])
    timeout = int(sys.argv[3])
    if [s.replace("\\", "/") for s in sys.argv[4:]] != [
        "--",
        *[s.replace("\\", "/") for s in runner.recipe()],
    ] or not 1 <= timeout <= 3600:
        return 64
    import json
    import msvcrt

    try:
        grant = json.loads((job / "grant.json").read_text())
        if grant.get("identity") != runner.worktree_identity(root):
            return 64
    except (OSError, ValueError):
        return 64
    if (
        grant["command"] != runner.command(job, root, timeout)
        or not 0 <= time.time() - grant["issued"] <= 60
    ):
        return 64
    with (job / "owner").open("x+b") as owner:
        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        start = fingerprint(root)
        if (job / "cancel").exists():
            result = dict(
                state="cancelled", tree_empty=True, exit_code=None, output_complete=True
            )
        else:
            try:
                result = execute(job, root, timeout)
            except Exception as exc:
                result = dict(
                    state="cleanup_unverified",
                    error=str(exc),
                    tree_empty=None,
                    exit_code=None,
                    output_complete=False,
                )
        end = fingerprint(root)
        result.update(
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
