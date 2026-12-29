"""Dedicated finite Windows supervisor. Run with Python -I -B."""

import os
import re
import sys
import threading
import time
from contextlib import ExitStack, suppress
from functools import partial
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner

# Do not spend the interval after the final approval check importing DLLs.
# Report a binding failure only once we hold a valid job's exclusive lease.
try:
    if __package__:
        from . import native
    else:
        import native
except Exception:
    native = None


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
                native.terminate(tree, 124 if reason == "timed_out" else 130)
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


def startup_failure(message):
    # Only for failures known to precede process creation. Never put exception
    # text, command arguments or local paths into a user-visible diagnostic.
    return dict(
        state="startup_failed",
        error=message,
        stderr=message,
        exit_code=None,
        tree_empty=True,
        output_complete=False,
        inputs_before_launch="unknown",
        inputs="unknown",
    )


def _tracking(job):
    # Check consent before launch. Load optional support before the final
    # grant check, never between that check and creation of the process.
    if job.parent.name == "jobs":
        with suppress(Exception):
            if __package__:
                from . import direct
            else:
                import direct
            token = direct.generation(job.parent.parent)
            if token is not None:
                return partial(direct.begin, expected=token)
    return None


def execute(job, root, timeout, plan, *, evidence=None, begin=None):
    with ExitStack() as stack:
        if native is None:
            return startup_failure(
                "Could not load the Windows runner. Check the Switchyard installation."
            )
        try:
            tree = native.job_object()
        except OSError:
            return startup_failure(
                "Windows could not create a managed job. Check Job Object support."
            )
        stack.callback(native.close, tree)
        with ExitStack() as writers:
            out, err = Tail(writers), Tail(writers)
            started_at = time.time()
            started = time.monotonic()
            deadline = started + timeout
            try:
                proc = native.launch(tree, plan.argv, root, out.w, err.w)
            except native.ProcessCreationError as exc:
                return startup_failure(
                    f"Windows error {exc.errno} starting the check. Verify the executable and project."
                )
            stack.callback(native.close, proc)

        # No launch, no direct profile. The writer checks consent again.
        # Never turn a telemetry fault into a failed check or a second launch.
        profile = None
        if begin is not None:
            with suppress(Exception):
                if __package__:
                    from .direct import Publisher
                else:
                    from direct import Publisher
                profile = Publisher(
                    partial(begin, job.parent.parent, "switchyard", plan.name)
                )
                stack.callback(profile.close)

        def measure(*, finished=False):
            metrics = {
                "started_at_unix_s": started_at,
                "finished_at_unix_s": time.time() if finished else None,
                "elapsed_seconds": time.monotonic() - started,
                **native.accounting(tree),
            }
            if profile is not None and not finished:
                profile.submit(None, metrics)
            return metrics

        marker = job / "match.json"
        if evidence:
            with suppress(OSError):
                runner.publish(marker, evidence, durable=False)
        try:
            rc, end_state, leftovers = watch_tree(
                job, tree, proc, deadline, out, err, measure
            )
        finally:
            # The supervisor still holds the lease during log draining and the end scan.
            if evidence:
                with suppress(OSError):
                    marker.unlink(missing_ok=True)
        empty = not native.active(tree)
        metrics = measure(finished=empty)
        out.thread.join(1)
        err.thread.join(1)
        state = end_state or ("failed" if rc else "succeeded")
        if not empty or rc is None:
            state = "cleanup_unverified"
        if profile is not None:
            profile.submit(state, metrics)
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
            and runner.grant_is_current(grant)
        ):
            return plan
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return None


def run_check(job, root, timeout, name, grant):
    # Only the lease holder may report a changed worktree. Never sample it.
    try:
        identity = runner.worktree_identity(root, name)
    except (OSError, ValueError, RuntimeError):
        identity = None
    if identity != grant["identity"]:
        return startup_failure(
            "The approved project or tests directory is missing, redirected or replaced. "
            "Check the directories and request a new run."
        )

    # Load the workload helpers only after validating the grant and taking
    # the exclusive lease so import failures can produce a durable result.
    try:
        import duplicates
        from inputs import compare, fingerprint
    except Exception:
        return startup_failure(
            "Could not load the input checks. Check the Switchyard installation."
        )

    start = fingerprint(root, name)
    if (job / "cancel").exists():
        result = dict(
            state="cancelled", tree_empty=True, exit_code=None, output_complete=True
        )
    else:
        try:
            evidence = duplicates.evidence(job, grant, start)
            begin = _tracking(job)
            plan = approved_recipe(job, root, timeout, name, sys.argv[6], grant)
            if plan is None:
                result = dict(
                    state="approval_changed",
                    tree_empty=True,
                    exit_code=None,
                    output_complete=True,
                )
            else:
                result = execute(
                    job, root, timeout, plan, evidence=evidence, begin=begin
                )
        except Exception as exc:
            result = dict(
                state="cleanup_unverified",
                error=str(exc),
                tree_empty=None,
                exit_code=None,
                output_complete=False,
            )
    if "metrics" in result:
        end = fingerprint(root, name)
    else:
        # No verified execution interval, e.g. cancelled before launch.
        start = end = None
    result.update(
        start_fingerprint=start,
        end_fingerprint=end,
        inputs_before_launch=compare(grant.get("approval_fingerprint"), start),
        inputs=compare(start, end),
    )
    return result


def matches_grant(grant, job, root, timeout, name):
    # Check the envelope without resolving a recipe against an unverified root.
    if not runner.grant_is_current(grant) or not 1 <= timeout <= 3600:
        return False
    command = grant["command"]
    prefix = runner.command(job, root, timeout, runner.Recipe(name, ()))
    identity = grant["identity"]
    sample = grant["approval_fingerprint"]
    if (
        not root.is_absolute()
        or root.drive.startswith("\\\\")
        or not isinstance(identity, list)
        or len(identity) != (2 if name == "unittest" else 1)
        or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int and n >= 0 for n in pair)
            for pair in identity
        )
        or (sample is not None and not re.fullmatch("[0-9a-f]{64}", sample))
        or not isinstance(command, list)
        or not all(isinstance(s, str) and s for s in command)
        or command[: len(prefix)] != prefix
        or [s.replace("\\", "/") for s in sys.orig_argv]
        != [s.replace("\\", "/") for s in command]
    ):
        return False
    args = command[len(prefix) :]
    if name == "unittest":
        return args == runner.recipe() and grant["evidence"] == ""
    return (
        name in ("vitest", "playwright", "npm-test", "npm-build")
        and len(args) == (9 if name.startswith("npm-") else 4)
        and Path(args[0]).is_absolute()
        and Path(args[0]).name.lower() == "node.exe"
        and Path(args[1]).is_absolute()
        and re.fullmatch("[0-9a-f]{64}", grant["evidence"]) is not None
    )


def main():
    import json
    import msvcrt

    try:
        job, root = map(Path, sys.argv[1:3])
        timeout = int(sys.argv[3])
        name = sys.argv[4]
        grant = runner.read_metadata(job / "grant.json")
        if not matches_grant(grant, job, root, timeout, name):
            return 64
        if (job / "result.json").exists():
            return 64
        owner = (job / "owner").open("x+b")
    except (OSError, ValueError, KeyError, IndexError, TypeError, RecursionError):
        return 64
    with owner:
        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        result = run_check(job, root, timeout, name, grant)
        result["recipe"] = name
        # A stop can race publication. Flag uncertain cleanup first, without
        # exposing the owner's result or delaying it if the marker fails.
        if result["state"] == "cleanup_unverified":
            with suppress(OSError):
                (job / "cleanup_unverified").touch(exist_ok=False)
        runner.publish(job / "result.json", result)
    print(
        "Switchyard",
        job.name,
        result["state"],
        result["exit_code"],
        "before launch:",
        result["inputs_before_launch"],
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
    if result["state"] == "startup_failed":
        print(result["error"], file=sys.stderr)
        return 125
    if not result["tree_empty"] or not result["output_complete"]:
        return 125
    if result["state"] == "timed_out":
        return 124
    if result["state"] == "cancelled":
        return 130
    return result["exit_code"] if result["exit_code"] is not None else 125


if __name__ == "__main__":
    sys.exit(main())
