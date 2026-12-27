"""Run from the worktree root: python -B -m queue_lab.demo"""

from . import Queue


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    with Queue() as q:
        a = q.submit("one", "alpha", "hold")
        skip = q.submit("two", "alpha", "pass")
        timed = q.submit("two", "alpha", "tree", timeout=1)
        b = q.submit("two", "beta", "tree")
        a.ready()
        b.ready()
        check(q.status(a) == q.status(b) == "running", "no overlap")
        check(q.status(skip) == q.status(timed) == "queued", "alpha overlap")
        print(
            f"alpha PID {a.pid()} and beta leaf PID {b.pid()} live; two alpha jobs queued"
        )

        check(q.cancel(skip) and q.wait(skip).started is None, "queued cancel failed")
        check(q.cancel(b) and q.wait(b).state == "cancelled", "active cancel failed")
        print("beta tree cancelled and drained; alpha still running:", q.status(a))
        try:
            q.wait(
                timed, seconds=1.1
            )  # Intentionally longer than its execution budget.
        except TimeoutError:
            pass
        check(q.status(timed) == "queued", "wait consumed execution budget")
        a.release()
        check(q.wait(a).state == "succeeded", "blocker failed")
        timed.ready()
        result = q.wait(timed)
        check(result.state == "timed_out", "expected execution timeout")
        queued = result.started - timed.submitted
        elapsed = result.finished - result.started
        check(queued > timed.timeout and elapsed >= timed.timeout, "short budget")
        print(
            f"alpha tree: waited {queued:.3f}s, ran through drain {elapsed:.3f}s, {result.state}"
        )

        failed = q.submit("one", "alpha", "fail")
        fresh = q.submit("two", "alpha", "pass")
        bad, good = q.wait(failed), q.wait(fresh)
        check(bad.exit_code == 7 and good.state == "succeeded", "recovery failed")
        check(not skip.workspace.exists(), "cancelled job launched")
        print(
            f"alpha exit {bad.exit_code}, fresh run {good.state}; queued cancel never launched"
        )
    check(not a.workspace.parent.exists(), "run workspace remains")
    print("PASS: disposable queue removed")


if __name__ == "__main__":
    main()
