"""Real Windows workers, real SQLite stalls, public client observations."""

import _winapi
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from queue_lab import SharedQueue, SubmissionUncertain
from queue_lab.recovery import Journal
from queue_lab.test_recovery import remote_host


class SupervisionTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ["QUEUE_LAB_SCRATCH"])
        self.assertTrue(base.is_absolute() and not base.drive.startswith("\\\\"))
        base.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=base)))
        stack.enter_context(patch.dict(os.environ, QUEUE_LAB_SCRATCH=str(self.root)))

    def running_tree(self, client, label, timeout=10):
        ticket = client.submit(label, "tree", timeout=timeout)
        child = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, client.ready(ticket))
        self.addCleanup(_winapi.CloseHandle, child)
        self.assertEqual(_winapi.WaitForSingleObject(child, 0), _winapi.WAIT_TIMEOUT)
        return ticket, child

    @contextmanager
    def stalled(self, method):
        entered = Event()
        write = getattr(Journal, method)

        def observe(journal, *args):
            entered.set()
            return write(journal, *args)

        path = self.root / "queue-state-slow" / "jobs.db"
        with closing(sqlite3.connect(path, isolation_level=None)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            try:
                with patch.object(Journal, method, observe):
                    yield entered
            finally:
                lock.execute("ROLLBACK")

    def test_stalled_admission_cannot_delay_deadline_or_hide_other_tickets(self):
        with SharedQueue(recovery="slow") as host, ThreadPoolExecutor(4) as pool:
            a, b = host.client(), host.client()
            timed, child = self.running_tree(a, "A", timeout=1)
            with self.stalled("accept") as entered:
                write = pool.submit(b.submit, "B", "pass", request_id="one")
                self.assertTrue(entered.wait(2))
                status = pool.submit(a.status, timed)
                listing = pool.submit(a.tickets)
                unconfirmed = pool.submit(b.tickets)
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1500), _winapi.WAIT_OBJECT_0
                )
                self.assertTrue(status.done() and listing.done() and unconfirmed.done())
                self.assertIn(status.result()["state"], ("running", "finishing"))
                self.assertEqual(listing.result(), [timed])
                self.assertEqual(unconfirmed.result(), [])
                # A signalled leaf can precede root exit and zero job members.
                # Wait for the original two-second reply deadline, not a sleep.
                with self.assertRaises(SubmissionUncertain):
                    write.result(2)
                self.assertEqual(a.status(timed)["state"], "finishing")
                with self.assertRaises(TimeoutError):
                    a.wait(timed, 0)
            result = a.wait(timed)
            self.assertEqual(result["state"], "timed_out")
            self.assertLess(result["finished"] - result["started"], 1.5)
            accepted = b.submit("B", "pass", request_id="one")
            self.assertEqual(b.tickets(), [accepted])
            self.assertEqual(b.wait(accepted)["state"], "succeeded")
        with SharedQueue(recovery="slow") as host:
            self.assertEqual(host.reconnect(a).wait(timed), result)
            self.assertEqual(
                host.reconnect(b).submit("B", "pass", request_id="one"), accepted
            )

    def test_stalled_result_does_not_block_peer_cancel_or_expose_an_unsaved_exit(self):
        with SharedQueue(recovery="slow") as host, ThreadPoolExecutor(1) as pool:
            a, b = host.client(), host.client()
            first = a.submit("A", "hold")
            a.ready(first)
            peer, child = self.running_tree(b, "B")
            next_a = a.submit("A", "pass")
            with self.stalled("finish") as entered:
                a.release(first)
                self.assertTrue(entered.wait(2))
                self.assertTrue(pool.submit(b.cancel, peer).result(1))
                self.assertFalse(b.cancel(peer))
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1000), _winapi.WAIT_OBJECT_0
                )
                row = a.status(first)
                self.assertEqual(row["state"], "finishing")
                self.assertNotIn("exit_code", row)
                self.assertFalse(a.cancel(first))
                self.assertEqual(a.status(next_a)["state"], "queued")
                self.assertEqual(b.tickets(), [peer])
                with self.assertRaisesRegex(ValueError, "Unknown ticket"):
                    b.cancel(first)
                with self.assertRaises(TimeoutError):
                    a.wait(first, 0)
            self.assertEqual(a.wait(first)["state"], "succeeded")
            self.assertEqual(b.wait(peer)["state"], "cancelled")
            self.assertEqual(a.wait(next_a)["state"], "succeeded")

    def test_prolonged_result_lock_keeps_peer_alive_until_it_is_cancelled(self):
        with SharedQueue(recovery="slow") as host:
            a, b = host.client(), host.client()
            first = a.submit("A", "hold")
            a.ready(first)
            peer, child = self.running_tree(b, "B", timeout=15)
            waiting = a.submit("A", "pass", request_id="next")
            with self.stalled("finish") as entered:
                a.release(first)
                self.assertTrue(entered.wait(2))
                # Hold a real lock past SQLite's default five-second wait.
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 6500), _winapi.WAIT_TIMEOUT
                )
                row = a.status(first)
                self.assertEqual(row["state"], "finishing")
                self.assertNotIn("exit_code", row)
                self.assertEqual(b.status(peer)["state"], "running")
                self.assertEqual(a.status(waiting)["state"], "queued")
                self.assertTrue(b.cancel(peer))
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1000), _winapi.WAIT_OBJECT_0
                )
            done = a.wait(first)
            stopped = b.wait(peer)
            self.assertEqual(done["state"], "succeeded")
            self.assertEqual(stopped["state"], "cancelled")
            self.assertEqual(a.wait(waiting)["state"], "succeeded")
        with SharedQueue(recovery="slow") as host:
            a = host.reconnect(a)
            self.assertEqual(a.wait(first), done)
            self.assertEqual(host.reconnect(b).wait(peer), stopped)
            self.assertEqual(a.submit("A", "pass", request_id="next"), waiting)
            self.assertEqual(a.tickets(), [first, waiting])

    def test_stalled_claim_does_not_block_active_cancel(self):
        with SharedQueue(recovery="slow") as host, ThreadPoolExecutor(1) as pool:
            a, b = host.client(), host.client()
            peer, child = self.running_tree(a, "A")
            path = self.root / "queue-state-slow" / "jobs.db"
            with closing(
                sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            ) as lock:
                entered = Event()
                claim = Journal.claim

                def block_claim(journal, job):
                    lock.execute("BEGIN IMMEDIATE")
                    entered.set()
                    claim(journal, job)

                with patch.object(Journal, "claim", block_claim):
                    pending = b.submit("B", "pass")
                    self.assertTrue(entered.wait(2))
                    try:
                        self.assertTrue(pool.submit(a.cancel, peer).result(1))
                        self.assertEqual(
                            _winapi.WaitForSingleObject(child, 1000),
                            _winapi.WAIT_OBJECT_0,
                        )
                        self.assertEqual(b.status(pending)["state"], "queued")
                        self.assertEqual(b.tickets(), [pending])
                    finally:
                        lock.execute("ROLLBACK")
            self.assertEqual(a.wait(peer)["state"], "cancelled")
            self.assertEqual(b.wait(pending)["state"], "succeeded")

    def test_prolonged_claim_lock_preserves_the_other_project(self):
        path = self.root / "queue-state-slow" / "jobs.db"
        connect = sqlite3.connect
        entered = Event()
        path.parent.mkdir()
        with closing(
            connect(path, isolation_level=None, check_same_thread=False)
        ) as lock:

            def open_writer(*args, **kwargs):
                db = connect(*args, **kwargs)

                def before_claim(sql):
                    if (
                        armed.is_set()
                        and not entered.is_set()
                        and "SET state='claimed'" in sql
                    ):
                        lock.execute("BEGIN IMMEDIATE")
                        entered.set()

                db.set_trace_callback(before_claim)
                return db

            armed = Event()
            with (
                patch.object(sqlite3, "connect", open_writer),
                SharedQueue(recovery="slow") as host,
            ):
                a, b = host.client(), host.client()
                peer, child = self.running_tree(a, "A", timeout=15)
                armed.set()
                try:
                    waiting = b.submit("B", "pass", timeout=1, request_id="once")
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(
                        _winapi.WaitForSingleObject(child, 6500), _winapi.WAIT_TIMEOUT
                    )
                    self.assertEqual(b.status(waiting)["state"], "queued")
                    self.assertEqual(a.status(peer)["state"], "running")
                finally:
                    lock.rollback()
                self.assertEqual(b.wait(waiting)["state"], "succeeded")
                self.assertEqual(
                    b.submit("B", "pass", timeout=1, request_id="once"), waiting
                )
                a.release(peer)
                self.assertEqual(a.wait(peer)["state"], "succeeded")

    def test_shutdown_limits_lock_wait_and_reports_unsaved_work(self):
        with ThreadPoolExecutor(1) as pool, ExitStack() as stack:
            host = stack.enter_context(SharedQueue(recovery="slow"))
            owner = host.client()
            done = owner.submit("A", "fail")
            saved = owner.wait(done)
            first = owner.submit("A", "hold")
            owner.ready(first)
            peer, child = self.running_tree(owner, "B", timeout=15)
            queued = owner.submit("A", "pass", request_id="next")
            with self.stalled("finish") as entered:
                owner.release(first)
                self.assertTrue(entered.wait(2))
                start = monotonic()
                close = pool.submit(stack.pop_all().close)
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1000), _winapi.WAIT_OBJECT_0
                )
                with self.assertRaisesRegex(RuntimeError, "locked.*unsaved.*reopen"):
                    close.result(4)
                self.assertLess(monotonic() - start, 4)
        with SharedQueue(recovery="slow") as host:
            c = host.reconnect(owner)
            self.assertEqual(c.wait(done), saved)
            for job in (first, peer):
                self.assertEqual(c.wait(job)["state"], "interrupted")
                self.assertIsNone(c.wait(job)["exit_code"])
            self.assertEqual(c.wait(queued)["state"], "succeeded")
            self.assertEqual(c.submit("A", "pass", request_id="next"), queued)

    def test_shutdown_stops_tree_before_admission_unblocks_and_never_launches_it(self):
        with ThreadPoolExecutor(2) as pool, ExitStack() as stack:
            host = stack.enter_context(SharedQueue(recovery="slow"))
            a, b = host.client(), host.client()
            active, child = self.running_tree(a, "A")
            with self.stalled("accept") as entered:
                incoming = pool.submit(b.submit, "B", "hold", request_id="closing")
                self.assertTrue(entered.wait(2))
                closing_host = pool.submit(stack.pop_all().close)
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1000), _winapi.WAIT_OBJECT_0
                )
                self.assertFalse(closing_host.done())
                self.assertEqual(b.tickets(), [])
            ticket = incoming.result(3)
            closing_host.result(5)
        with SharedQueue(recovery="slow") as host:
            self.assertEqual(host.reconnect(a).wait(active)["state"], "cancelled")
            client = host.reconnect(b)
            self.assertEqual(client.tickets(), [ticket])
            self.assertEqual(client.wait(ticket)["state"], "cancelled")
            self.assertIsNone(client.wait(ticket)["started"])

    def test_late_shutdown_cannot_extend_submission_or_shorten_result_save(self):
        for method in ("accept", "finish"):
            with (
                self.subTest(method=method),
                ThreadPoolExecutor(2) as pool,
                ExitStack() as stack,
            ):
                host = stack.enter_context(SharedQueue(recovery="slow"))
                client = host.client()
                job = client.submit("A", "hold")
                client.ready(job)
                with self.stalled(method) as entered:
                    if method == "accept":
                        receipt = pool.submit(
                            client.submit, "B", "pass", request_id="late"
                        )
                    else:
                        client.release(job)
                    self.assertTrue(entered.wait(2))
                    start = monotonic()
                    if method == "accept":
                        with self.assertRaises(SubmissionUncertain):
                            receipt.result(3)
                    # Unlock after the client's five seconds but still inside
                    # the scheduler's two-second close grace.
                    sleep(max(0, start + 4.4 - monotonic()))
                    close = pool.submit(stack.pop_all().close)
                    sleep(max(0, start + 5.65 - monotonic()))
                close.result(3)
                with SharedQueue(recovery="slow") as replacement:
                    owner = replacement.reconnect(client)
                    self.assertEqual(owner.tickets(), [job])
                    state = "cancelled" if method == "accept" else "succeeded"
                    self.assertEqual(owner.wait(job)["state"], state)
                    retry = owner.submit("B", "pass", request_id="late")
                    self.assertEqual(owner.wait(retry)["state"], "succeeded")

    def test_unlock_during_shutdown_saves_finished_and_cancelled_tickets(self):
        with ThreadPoolExecutor(1) as pool, ExitStack() as stack:
            host = stack.enter_context(SharedQueue(recovery="slow"))
            owner = host.client()
            first = owner.submit("A", "hold")
            owner.ready(first)
            peer, child = self.running_tree(owner, "B")
            queued = owner.submit("A", "pass")
            with self.stalled("finish") as entered:
                owner.release(first)
                self.assertTrue(entered.wait(2))
                close = pool.submit(stack.pop_all().close)
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1000), _winapi.WAIT_OBJECT_0
                )
                with self.assertRaises(TimeoutError):
                    close.result(0.4)
            close.result(4)
        with SharedQueue(recovery="slow") as host:
            client = host.reconnect(owner)
            self.assertEqual(client.wait(first)["state"], "succeeded")
            self.assertEqual(client.wait(peer)["state"], "cancelled")
            self.assertEqual(client.wait(queued)["state"], "cancelled")
            self.assertIsNone(client.wait(queued)["started"])

    def test_host_loss_while_finishing_cannot_publish_or_replay_a_result(self):
        db = self.root / "queue-state-crash" / "jobs.db"
        with ExitStack() as stack:
            with remote_host() as owner:
                active, child = self.running_tree(owner, "A")
                waiting = owner.submit("A", "pass")
                lock = stack.enter_context(
                    closing(sqlite3.connect(db, isolation_level=None))
                )
                lock.execute("BEGIN IMMEDIATE")
                self.assertTrue(owner.cancel(active))
                self.assertEqual(
                    _winapi.WaitForSingleObject(child, 1000), _winapi.WAIT_OBJECT_0
                )
                with self.assertRaises(TimeoutError):
                    owner.wait(active, 0.15)
                self.assertEqual(owner.status(active)["state"], "finishing")
            lock.execute("ROLLBACK")
        with SharedQueue(recovery="crash") as host:
            client = host.reconnect(owner)
            self.assertEqual(client.wait(active)["state"], "interrupted")
            self.assertEqual(client.wait(waiting)["state"], "succeeded")
            self.assertEqual(client.tickets(), [active, waiting])
