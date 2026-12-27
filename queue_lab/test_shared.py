"""Public clients in separate Windows processes, fixed disposable jobs only."""

import _winapi
import os
import unittest
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch

import queue_lab as lab
from queue_lab.shared import _Broker


def process_call(action, *args):
    with ProcessPoolExecutor(1, mp_context=get_context("spawn")) as pool:
        pid = pool.submit(os.getpid).result(5)
        return pid, pool.submit(action, *args).result(5)


def submit_and_exit(client, project, fixture):
    client.submit(project, fixture)
    # Drop even the returned ticket. Only the broker has the job list now.
    os._exit(17)


class SharedTests(unittest.TestCase):
    def test_concurrent_submitters_and_same_owner_cancel_race(self):
        with (
            lab.SharedQueue() as host,
            ProcessPoolExecutor(1, mp_context=get_context("spawn")) as left,
            ProcessPoolExecutor(1, mp_context=get_context("spawn")) as right,
        ):
            owner = host.client()
            a = left.submit(owner.submit, "same", "hold")
            b = right.submit(owner.submit, "same", "hold")
            tickets = {a.result(5), b.result(5)}
            first, second = owner.tickets()
            self.assertEqual({first, second}, tickets)
            owner.ready(first)
            self.assertEqual(owner.status(second)["state"], "queued")
            cancel_a = left.submit(owner.cancel, first)
            cancel_b = right.submit(owner.cancel, first)
            self.assertEqual(
                sorted([cancel_a.result(3), cancel_b.result(3)]), [False, True]
            )
            owner.ready(second)
            owner.release(second)
            self.assertEqual(owner.wait(first)["state"], "cancelled")
            self.assertEqual(owner.wait(second)["state"], "succeeded")
            self.assertLessEqual(
                owner.wait(first)["finished"], owner.wait(second)["started"]
            )
            failed = owner.submit("same", "fail")
            self.assertEqual(left.submit(owner.wait, failed).result(4)["exit_code"], 7)
            self.assertEqual(owner.wait(owner.submit("same", "pass"))["exit_code"], 0)

    def test_bad_tickets_do_not_touch_other_clients(self):
        with lab.SharedQueue() as shared:
            owner, other = shared.client(), shared.client()
            ticket = owner.submit("alpha", "hold")
            owner.ready(ticket)
            for bad in (object(), [], None, ticket, "missing"):
                for op in (
                    other.status,
                    other.cancel,
                    other.release,
                    other.wait,
                    other.ready,
                ):
                    with (
                        self.subTest(op=op.__name__, kind=type(bad)),
                        self.assertRaisesRegex(ValueError, "Unknown ticket"),
                    ):
                        op(bad)
            self.assertEqual(other.tickets(), [])
            self.assertEqual(owner.status(ticket)["state"], "running")
            owner.release(ticket)
            self.assertEqual(owner.wait(ticket)["state"], "succeeded")

    def test_abrupt_disconnect_preserves_active_and_queued_work(self):
        with lab.SharedQueue() as shared:
            owner = shared.client()
            for fixture in ("hold", "tree"):
                p = get_context("spawn").Process(
                    target=submit_and_exit, args=(owner, "alpha", fixture)
                )
                p.start()
                try:
                    p.join(5)
                    self.assertEqual(p.exitcode, 17)
                finally:
                    if p.is_alive():
                        p.terminate()
                        p.join(3)
                    p.close()
            _, tickets = process_call(owner.tickets)
            active, queued = tickets
            owner.ready(active)
            self.assertEqual(owner.status(queued)["state"], "queued")
            self.assertEqual(shared.client().tickets(), [])
            process_call(owner.release, active)
            owner.ready(queued)
            self.assertTrue(process_call(owner.cancel, queued)[1])
            result = owner.wait(queued)
            self.assertEqual(result["state"], "cancelled")
            self.assertLessEqual(owner.wait(active)["finished"], result["started"])

    def test_parallel_clients_share_slots_and_wait_does_not_spend_the_budget(self):
        with (
            lab.SharedQueue() as shared,
            ProcessPoolExecutor(1, mp_context=get_context("spawn")) as left,
            ProcessPoolExecutor(1, mp_context=get_context("spawn")) as right,
        ):
            a, b = shared.client(), shared.client()
            self.assertNotEqual(
                left.submit(os.getpid).result(5), right.submit(os.getpid).result(5)
            )
            first = left.submit(a.submit, "alpha", "hold").result(5)
            left.submit(a.ready, first).result(6)
            next_job = right.submit(b.submit, "alpha", "tree", timeout=1).result(5)
            peer = right.submit(b.submit, "beta", "hold").result(5)
            right.submit(b.ready, peer).result(6)
            last = left.submit(a.submit, "gamma", "pass").result(5)
            self.assertEqual(a.status(last)["state"], "queued")
            with self.assertRaises(TimeoutError):
                right.submit(b.wait, next_job, 1.1).result(4)
            self.assertEqual(b.status(next_job)["state"], "queued")
            waiting = right.submit(b.wait, next_job, 5)
            left.submit(a.release, first).result(3)
            b.ready(next_job)
            self.assertEqual(a.status(last)["state"], "queued")
            result = waiting.result(6)
            self.assertEqual((result["state"], result["exit_code"]), ("timed_out", 124))
            self.assertGreater(result["started"] - result["submitted"], 1)
            self.assertGreaterEqual(result["finished"] - result["started"], 1)
            self.assertLessEqual(a.wait(first)["finished"], result["started"])
            self.assertLessEqual(result["finished"], a.wait(last)["started"])
            self.assertEqual(b.status(peer)["state"], "running")
            b.release(peer)
            self.assertEqual(b.wait(peer)["state"], "succeeded")

    def test_invalid_submissions_and_wait_budgets_do_not_create_or_change_jobs(self):
        with lab.SharedQueue() as shared:
            client = shared.client()
            for project, fixture, timeout in [
                (Path("alpha"), "pass", 1),
                ("alpha", b"pass", 1),
                ("alpha", "pass", object()),
                ("", "hold", 1),
                ("x" * 50000, "pass", 3),
                ("a", "other", 2),
                ("a", "pass", True),
                ("a", "tree", 0),
            ]:
                with (
                    self.subTest(
                        project=type(project), fixture=fixture, timeout=timeout
                    ),
                    self.assertRaises(ValueError),
                ):
                    client.submit(project, fixture, timeout=timeout)
            self.assertEqual(client.tickets(), [])
            ticket = client.submit("東京", "hold")
            client.ready(ticket)
            for seconds in (-1, True, None, float("inf"), float("nan")):
                with self.subTest(seconds=seconds), self.assertRaises(ValueError):
                    client.ready(ticket, seconds)
            with self.assertRaises(TimeoutError):
                client.wait(ticket, 0)
            self.assertEqual(client.status(ticket)["project"], "東京")
            client.release(ticket)
            self.assertEqual(client.wait(ticket)["state"], "succeeded")

    def test_exit_stops_admissions_before_broker_shutdown(self):
        shutdown = _Broker.shutdown
        tickets = []

        def during_shutdown(broker):
            # Keep the listener up until the original slot has drained. Only
            # now unblock the project if exit hasn't already cancelled it.
            try:
                client.cancel(active)
                first = client.wait(active, 5)
                self.assertEqual(first["state"], "cancelled")
                self.assertIsNotNone(first["started"])
                with self.subTest("queued job"):
                    second = client.status(pending)
                    self.assertEqual(second["state"], "cancelled")
                    self.assertIsNone(second["started"])
                with (
                    self.subTest("late submission"),
                    self.assertRaisesRegex(RuntimeError, "closed"),
                ):
                    client.submit("beta", "pass")
                tickets.extend(client.tickets())
            finally:
                shutdown(broker)

        with (
            patch.object(_Broker, "shutdown", during_shutdown),
            lab.SharedQueue() as host,
        ):
            client = host.client()
            active = client.submit("alpha", "tree")
            client.ready(active)
            pending = client.submit("alpha", "hold")
            self.assertEqual(client.status(pending)["state"], "queued")
        self.assertEqual(tickets, [active, pending])

    def test_fatal_launch_error_directs_client_to_restart_host(self):
        with self.assertRaisesRegex(RuntimeError, "coordinator stopped") as stopped:
            with lab.SharedQueue() as host:
                client = host.client()
                blocker = client.submit("alpha", "hold")
                client.ready(blocker)
                pending = client.submit("alpha", "pass")
                # Force a real mkdir collision in this host's disposable run.
                run = Path(host._broker.queue._temp.name)
                (run / "1").touch(exist_ok=False)
                client.release(blocker)
                with (
                    self.subTest("client"),
                    self.assertRaisesRegex(
                        RuntimeError, "FileExistsError.*SharedQueue host"
                    ),
                ):
                    client.wait(pending, 5)
        self.assertIsInstance(stopped.exception.__cause__, FileExistsError)
        self.assertFalse(run.exists())

    def test_closed_broker_does_not_issue_clients_or_reuse_old_tickets(self):
        broker = lab.SharedQueue()
        with self.assertRaisesRegex(RuntimeError, "not running"):
            broker.client()
        with broker:
            client = broker.client()
            running = client.submit("one", "tree")
            child = _winapi.OpenProcess(
                _winapi.SYNCHRONIZE, False, client.ready(running)
            )
            self.addCleanup(_winapi.CloseHandle, child)
            pending = client.submit("one", "pass")
            self.assertEqual(client.status(pending)["state"], "queued")
        self.assertEqual(_winapi.WaitForSingleObject(child, 0), _winapi.WAIT_OBJECT_0)
        with self.assertRaisesRegex(RuntimeError, "not running"):
            broker.client()
        with self.assertRaisesRegex(RuntimeError, "new SharedQueue"):
            with broker:
                self.fail("must not overwrite a previous broker")
        with self.assertRaises(ConnectionError):
            client.status(running)
        with lab.SharedQueue() as fresh:
            replacement = fresh.client()
            self.assertEqual(replacement.tickets(), [])
            with self.assertRaises(ValueError):
                replacement.cancel(pending)
            self.assertEqual(
                replacement.wait(replacement.submit("one", "pass"))["exit_code"], 0
            )

    def test_owner_reconnects_to_the_backlog_without_cross_client_access(self):
        with lab.SharedQueue() as shared:
            one, two = shared.client(), shared.client()
            _, first = process_call(one.submit, "alpha", "hold")
            _, second = process_call(two.submit, "alpha", "tree")
            _, peer = process_call(two.submit, "beta", "hold")
            self.assertEqual(process_call(two.tickets)[1], [second, peer])
            self.assertEqual(process_call(one.tickets)[1], [first])
            self.assertEqual(two.status(second)["state"], "queued")
            two.ready(peer)
            self.assertEqual(two.status(peer)["state"], "running")
            for op in (two.status, two.cancel, two.release, two.wait, two.ready):
                with (
                    self.subTest(method=op.__name__),
                    self.assertRaisesRegex(ValueError, "Unknown ticket"),
                ):
                    process_call(op, first)
            self.assertEqual(one.status(first)["state"], "running")
            self.assertNotEqual(one.ready(first), two.ready(peer))
            with self.assertRaisesRegex(RuntimeError, "queued"):
                two.release(second)
            self.assertTrue(process_call(two.cancel, second)[1])
            self.assertIsNone(two.wait(second)["started"])
            self.assertFalse(two.cancel(second))
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                two.ready(second)
            process_call(one.release, first)
            self.assertEqual(one.wait(first)["state"], "succeeded")
            self.assertEqual(two.status(peer)["state"], "running")
            two.release(peer)
            self.assertEqual(two.wait(peer)["exit_code"], 0)

    def test_finished_submitter_leaves_work_for_a_new_process(self):
        with lab.SharedQueue() as shared:
            owner = shared.client()
            submitter, ticket = process_call(owner.submit, "alpha", "tree")
            self.assertNotEqual(submitter, os.getpid())
            reader, tickets = process_call(owner.tickets)
            self.assertNotEqual(reader, os.getpid())
            self.assertEqual(tickets, [ticket])
            owner.ready(ticket)
            self.assertEqual(owner.status(ticket)["state"], "running")
            _, accepted = process_call(owner.cancel, ticket)
            self.assertTrue(accepted)
            result = owner.wait(ticket, 3)
            self.assertEqual(result["state"], "cancelled")
            self.assertEqual(result["exit_code"], 130)
            self.assertEqual(process_call(owner.status, ticket)[1], result)
