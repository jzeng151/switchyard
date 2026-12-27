"""End-to-end tests: only disposable, fixed Python fixtures."""

import _winapi
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import queue_lab as lab


class QueueTests(unittest.TestCase):
    def test_queued_and_cancelled_markers_follow_ticket_state(self):
        with lab.Queue() as q, ThreadPoolExecutor(max_workers=1) as pool:
            blocker = q.submit("one", "alpha", "hold")
            blocker.ready()
            pending = q.submit("two", "alpha", "tree")
            for op in (pending.release, pending.pid):
                with self.subTest(op=op.__name__):
                    with self.assertRaisesRegex(RuntimeError, "queued"):
                        op()
            started = Event()

            def wait_for_marker():
                started.set()
                pending.ready()

            waiter = pool.submit(wait_for_marker)
            self.assertTrue(started.wait(1))
            self.assertTrue(q.cancel(pending))
            with self.subTest("wake on cancellation"):
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    waiter.result(timeout=1)
            self.assertEqual(q.wait(pending).state, "cancelled")
            self.assertFalse(q.cancel(pending))
            for op in (pending.release, pending.pid):
                with self.subTest(op=op.__name__, state="cancelled"):
                    with self.assertRaisesRegex(RuntimeError, "cancelled"):
                        op()
            self.assertFalse(pending.workspace.exists())
            next_job = q.submit("two", "alpha", "hold")
            next_ready = pool.submit(next_job.ready)
            blocker.release()
            self.assertEqual(q.wait(blocker).state, "succeeded")
            next_ready.result(timeout=3)
            self.assertTrue(q.cancel(next_job))
            for op in (next_job.ready, next_job.pid, next_job.release):
                with self.assertRaisesRegex(RuntimeError, "cancelled"):
                    op()
            self.assertEqual(q.wait(next_job).state, "cancelled")
        with self.assertRaisesRegex(RuntimeError, "closed"):
            blocker.release()

    def test_foreign_or_invalid_ticket_is_rejected_before_waiting(self):
        with lab.Queue() as old:
            expired = old.submit("one", "alpha", "pass")
            old.wait(expired)
        with lab.Queue() as q:
            current = q.submit("one", "alpha", "hold")
            current.ready()
            for ticket in (expired, None, [], object()):
                for op in (q.status, q.cancel, lambda t: q.wait(t, 0)):
                    with self.subTest(ticket=type(ticket), op=op.__name__):
                        with self.assertRaisesRegex(ValueError, "ticket"):
                            op(ticket)
            self.assertEqual(q.status(current), "running")
            current.release()
            self.assertEqual(q.wait(current).state, "succeeded")

    def test_coordinator_failure_preserves_results_and_stops_unresolved_tickets(self):
        with self.assertRaisesRegex(RuntimeError, "coordinator stopped") as stopped:
            with lab.Queue() as q:
                done = q.submit("one", "alpha", "pass")
                saved = q.wait(done)
                active = q.submit("one", "alpha", "tree")
                child = self.live_child(active)
                # Waiting after context exit can hide cleanup racing a live child.
                at_cleanup = []
                cleanup = q._temp.cleanup

                def observe_cleanup():
                    at_cleanup.append(_winapi.WaitForSingleObject(child, 0))
                    cleanup()

                q._temp.cleanup = observe_cleanup
                blocker = q.submit("two", "beta", "hold")
                blocker.ready()
                bad = q.submit("two", "beta", "pass")
                following = q.submit("one", "alpha", "pass")
                bad.workspace.touch()  # A real mkdir failure, confined to this run.
                blocker.release()
                with self.assertRaisesRegex(
                    RuntimeError, "coordinator stopped"
                ) as error:
                    q.wait(bad, 3)
                self.assertIsInstance(error.exception.__cause__, FileExistsError)
                self.assertFalse(following.workspace.exists())
        self.assertIsInstance(stopped.exception.__cause__, FileExistsError)
        for op in (bad.ready, active.pid, active.release):
            with self.assertRaisesRegex(
                RuntimeError, "coordinator stopped: FileExistsError"
            ):
                op()
        with self.assertRaisesRegex(
            RuntimeError, "coordinator stopped: FileExistsError"
        ):
            q.submit("one", "alpha", "pass")
        self.assertEqual(
            _winapi.WaitForSingleObject(child, 2000), _winapi.WAIT_OBJECT_0
        )
        self.assertFalse(active.workspace.parent.exists(), str(stopped.exception))
        self.assertEqual(at_cleanup, [_winapi.WAIT_OBJECT_0])
        self.assertEqual(q.status(done), "succeeded")
        with self.subTest("completed"):
            self.assertEqual(q.wait(done, 0), saved)
            self.assertFalse(q.cancel(done))
        for ticket in (active, bad, following):
            for op in (q.status, q.wait, q.cancel):
                with self.subTest(ticket=ticket.fixture, op=op.__name__):
                    with self.assertRaisesRegex(
                        RuntimeError, "coordinator stopped"
                    ) as error:
                        op(ticket)
                    self.assertIsInstance(error.exception.__cause__, FileExistsError)
        with lab.Queue() as fresh:
            self.assertEqual(
                fresh.wait(fresh.submit("one", "alpha", "pass")).state, "succeeded"
            )

    def test_locked_workspace_does_not_hide_coordinator_failure(self):
        from contextlib import ExitStack
        import shutil

        with ExitStack() as cleanup:
            with self.assertRaisesRegex(RuntimeError, "coordinator stopped") as stopped:
                with lab.Queue() as q:
                    blocker = q.submit("one", "alpha", "hold")
                    blocker.ready()
                    bad = q.submit("two", "alpha", "pass")
                    # Keep the collision open beyond queue exit, then remove only our run.
                    cleanup.callback(
                        shutil.rmtree, bad.workspace.parent, ignore_errors=True
                    )
                    cleanup.enter_context(bad.workspace.open("xb"))
                    blocker.release()
                    with self.assertRaisesRegex(
                        RuntimeError, "coordinator stopped"
                    ) as original:
                        q.wait(bad, 3)
            self.assertIsInstance(stopped.exception.__cause__, FileExistsError)
            self.assertIs(stopped.exception.__cause__, original.exception.__cause__)
            self.assertIn("cleanup", str(stopped.exception))
            self.assertIsInstance(stopped.exception.__context__, PermissionError)
            self.assertEqual(q.wait(blocker).state, "succeeded")
        self.assertFalse(bad.workspace.parent.exists())

    def test_invalid_submission_does_not_stop_queue(self):
        with lab.Queue() as q:
            with self.assertRaises(ValueError):
                q.submit("one", "alpha", "custom command")
            with self.assertRaises(ValueError):
                q.submit("one", "alpha", "pass", timeout=float("nan"))
            with self.assertRaises(ValueError):
                q.submit("one", [], "pass")
            self.assertEqual(
                q.wait(q.submit("one", "alpha", "pass")).state, "succeeded"
            )

    def test_nonzero_exit_does_not_poison_project_or_fresh_run(self):
        with lab.Queue() as q:
            bad = q.submit("one", "alpha", "fail")
            good = q.submit("two", "alpha", "pass")
            result = q.wait(bad)
            self.assertEqual((result.state, result.exit_code), ("failed", 7))
            self.assertEqual(q.wait(good).state, "succeeded")
            self.assertLessEqual(result.finished, q.wait(good).started)
        with lab.Queue() as fresh:
            retry = fresh.submit("one", "alpha", "pass")
            self.assertNotEqual(retry.workspace.parent, bad.workspace.parent)
            self.assertEqual(fresh.wait(retry).exit_code, 0)

    def test_context_exit_cancels_pending_and_drains_active_tree(self):
        with lab.Queue() as q:
            active = q.submit("one", "alpha", "tree")
            pending = q.submit("two", "alpha", "hold")
            child = self.live_child(active)
        self.assertEqual(_winapi.WaitForSingleObject(child, 0), _winapi.WAIT_OBJECT_0)
        self.assertEqual(q.wait(active).state, "cancelled")
        self.assertIsNone(q.wait(pending).started)
        self.assertFalse(active.workspace.parent.exists())

    def test_queue_wait_exceeds_execution_budget_then_tree_gets_full_timeout(self):
        with lab.Queue() as q:
            blocker = q.submit("one", "alpha", "hold")
            blocker.ready()
            timed = q.submit("two", "alpha", "tree", timeout=1)
            fresh = q.submit("one", "alpha", "hold")
            with self.assertRaises(TimeoutError):
                q.wait(timed, seconds=1.1)
            self.assertEqual(q.status(timed), "queued")
            self.assertFalse(timed.workspace.exists())
            blocker.release()
            child = self.live_child(timed)
            result = q.wait(timed, seconds=5)
            self.assertEqual(result.state, "timed_out")
            self.assertGreater(result.started - timed.submitted, timed.timeout)
            self.assertGreaterEqual(result.finished - result.started, timed.timeout)
            self.assertEqual(
                _winapi.WaitForSingleObject(child, 0), _winapi.WAIT_OBJECT_0
            )
            fresh.ready()
            fresh.release()
            self.assertEqual(q.wait(fresh).state, "succeeded")
            self.assertLessEqual(result.finished, q.wait(fresh).started)

    def live_child(self, job):
        job.ready()  # Tree fixture publishes the leaf PID, not the root's.
        handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, job.pid())
        self.addCleanup(_winapi.CloseHandle, handle)
        self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT)
        return handle

    def test_cancel_active_drains_child_before_reuse_without_stopping_peer(self):
        with lab.Queue() as q:
            a = q.submit("one", "alpha", "tree")
            b = q.submit("two", "beta", "hold")
            next_a = q.submit("two", "alpha", "hold")
            child = self.live_child(a)
            b.ready()
            self.assertTrue(q.cancel(a))
            self.assertFalse(q.cancel(a))
            result = q.wait(a)
            self.assertEqual(result.state, "cancelled")
            self.assertEqual(
                _winapi.WaitForSingleObject(child, 0), _winapi.WAIT_OBJECT_0
            )
            next_a.ready()
            self.assertEqual(q.status(b), "running")
            next_a.release()
            b.release()
            self.assertEqual(q.wait(b).state, "succeeded")
            self.assertLessEqual(result.finished, q.wait(next_a).started)

    def test_cancel_queued_never_creates_workspace_or_launch_marker(self):
        with lab.Queue() as q:
            a = q.submit("one", "alpha", "hold")
            skipped = q.submit("two", "alpha", "hold")
            following = q.submit("two", "alpha", "hold")
            a.ready()
            self.assertTrue(q.cancel(skipped))
            self.assertFalse(q.cancel(skipped))
            result = q.wait(skipped)
            self.assertEqual(result.state, "cancelled")
            self.assertIsNone(result.started)
            self.assertIsNone(result.exit_code)
            a.release()
            following.ready()
            following.release()
            self.assertEqual(q.wait(following).state, "succeeded")
            self.assertFalse(skipped.workspace.exists())
            self.assertFalse(q.cancel(following))

    def test_different_submitters_run_in_distinct_disposable_workspaces(self):
        with lab.Queue() as q:
            a = q.submit("one", "alpha", "hold")
            b = q.submit("two", "beta", "hold")
            a.ready()
            b.ready()
            self.assertNotEqual(a.workspace, b.workspace)
            self.assertNotEqual(a.pid(), b.pid())
            self.assertEqual([q.status(j) for j in (a, b)], ["running", "running"])
            a.release()
            b.release()
            for job in (a, b):
                result = q.wait(job)
                self.assertEqual((result.state, result.exit_code), ("succeeded", 0))
        self.assertFalse(a.workspace.parent.exists())

    def test_first_eligible_skips_busy_project_but_preserves_fifo_and_cap(self):
        with lab.Queue() as q:
            a = q.submit("one", "alpha", "hold")
            a2 = q.submit("two", "alpha", "hold")
            a3 = q.submit("one", "alpha", "hold")
            b = q.submit("one", "beta", "hold")
            c = q.submit("two", "gamma", "hold")
            a.ready()
            b.ready()
            for job in (a2, a3, c):
                self.assertEqual(q.status(job), "queued")
                self.assertFalse(job.workspace.exists())
            a.release()
            a2.ready()
            self.assertEqual(q.status(a3), "queued")
            self.assertEqual(q.status(c), "queued")
            b.release()
            c.ready()
            self.assertEqual(q.status(a3), "queued")
            a2.release()
            a3.ready()
            a3.release()
            c.release()
            results = [q.wait(j) for j in (a, a2, a3, b, c)]
            self.assertTrue(all(r.state == "succeeded" for r in results))
            self.assertLessEqual(results[0].finished, results[1].started)
            self.assertLessEqual(results[1].finished, results[2].started)
