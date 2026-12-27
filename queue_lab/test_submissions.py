"""Retry real shared submissions without creating another job."""

import threading
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import get_context
from unittest.mock import patch

from queue_lab import SharedQueue, shared


class SubmissionTests(unittest.TestCase):
    def test_timeout_before_dispatch_and_retry_overlapping_the_original(self):
        entered, release, finished = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )
        dispatch = shared._Broker.dispatch

        def delay_first(broker, request):
            if request[1] == "submit" and not entered.is_set():
                entered.set()
                if not release.wait(8):
                    raise RuntimeError("test gate expired")
                try:
                    return dispatch(broker, request)
                finally:
                    finished.set()
            return dispatch(broker, request)

        with (
            SharedQueue() as host,
            patch.object(shared._Broker, "dispatch", delay_first),
        ):
            owner = host.client()
            try:
                with self.assertRaises(shared.SubmissionUncertain) as lost:
                    owner.submit("late", "hold")
                self.assertTrue(entered.is_set())
                self.assertEqual(owner.tickets(), [])  # Not proof of rejection.
                key = lost.exception.request_id
                with ThreadPoolExecutor(4) as pool:
                    futures = [
                        pool.submit(owner.submit, "late", "hold", request_id=key)
                        for _ in range(4)
                    ]
                    replies = {f.result(4) for f in futures}
                (ticket,) = replies
                pid = owner.ready(ticket)
            finally:
                release.set()
            self.assertTrue(finished.wait(3))
            self.assertEqual(owner.tickets(), [ticket])
            self.assertEqual(owner.ready(ticket), pid)
            owner.release(ticket)
            self.assertEqual(owner.wait(ticket)["state"], "succeeded")

    def test_retries_still_work_when_the_owner_is_full(self):
        with SharedQueue() as host:
            owner = host.client()
            blocker = owner.submit("A", "hold", timeout=15, request_id="blocker")
            owner.ready(blocker)
            tickets = [owner.submit("A", "pass", request_id=str(i)) for i in range(255)]
            self.assertTrue(owner.cancel(tickets[0]))
            with self.assertRaisesRegex(ValueError, "limit"):
                owner.submit("A", "pass", request_id="new")
            self.assertEqual(owner.submit("A", "pass", request_id="0"), tickets[0])
            self.assertEqual(owner.submit("A", "pass", request_id="254"), tickets[-1])
            self.assertEqual(owner.tickets(), [blocker, *tickets])

    def test_invalid_keys_never_reserve_work_and_omission_is_fresh(self):
        with SharedQueue() as host:
            owner = host.client()
            for bad in ("", " ", "a\n", "x" * 129, b"abc", 1, [], object()):
                with self.subTest(request_id=bad), self.assertRaises(ValueError):
                    owner.submit("A", "pass", request_id=bad)
            with self.assertRaises(ValueError):
                owner.submit("A", "bad-fixture", request_id="correctable")
            self.assertEqual(owner.tickets(), [])
            keys = ["correctable", "Correctable", "a" * 128, None, None]
            tickets = [owner.submit("A", "pass", request_id=key) for key in keys]
            self.assertEqual(len(set(tickets)), len(keys))
            self.assertEqual(owner.tickets(), tickets)
            self.assertEqual(owner.wait(tickets[-1])["state"], "succeeded")

    def test_lost_reply_returns_a_reusable_id_across_processes(self):
        send = shared._send

        def drop_receipt(sock, message):
            if message[0] == "ok":
                raise ConnectionResetError("drop real receipt after dispatch")
            send(sock, message)

        with (
            SharedQueue() as host,
            ProcessPoolExecutor(2, mp_context=get_context("spawn")) as workers,
        ):
            owner = host.client()
            with patch.object(shared, "_send", drop_receipt):
                with self.assertRaises(ConnectionError) as error:
                    workers.submit(owner.submit, "alpha", "hold").result(8)
            (original,) = owner.tickets()
            request_id = error.exception.request_id
            self.assertIsInstance(request_id, str)
            self.assertTrue(request_id)
            replies = [
                workers.submit(owner.submit, "alpha", "hold", request_id=request_id)
                for _ in range(6)
            ]
            self.assertEqual([reply.result(5) for reply in replies], [original] * 6)
            self.assertEqual(owner.tickets(), [original])
            owner.release(original)
            self.assertEqual(owner.wait(original)["exit_code"], 0)
            with patch.object(shared, "_send", drop_receipt):
                with self.assertRaises(ConnectionError) as error:
                    owner.submit("alpha", "pass", request_id="supplied")
            self.assertEqual(error.exception.request_id, "supplied")
            second = owner.submit("alpha", "pass", request_id="supplied")
            self.assertEqual(owner.tickets(), [original, second])
            self.assertEqual(owner.wait(second)["state"], "succeeded")

    def test_retry_matches_owner_and_exact_request_not_job_contents(self):
        with SharedQueue() as host:
            a, b = host.client(), host.client()
            first = a.submit("A", "hold", timeout=5, request_id="run-1")
            pid = a.ready(first)
            self.assertEqual(
                a.submit("A", "hold", timeout=5.0, request_id="run-1"), first
            )
            for project, fixture, seconds in [
                ("a", "hold", 5),
                ("A", "pass", 5),
                ("A", "hold", 6),
            ]:
                with self.subTest(project=project, fixture=fixture, timeout=seconds):
                    with self.assertRaisesRegex(ValueError, "different"):
                        a.submit(project, fixture, timeout=seconds, request_id="run-1")
            self.assertEqual(a.tickets(), [first])
            self.assertEqual(a.ready(first), pid)
            other = b.submit("A", "hold", timeout=5, request_id="run-1")
            self.assertNotEqual(other, first)
            self.assertEqual(b.tickets(), [other])
            self.assertEqual(b.status(other)["state"], "queued")
            self.assertTrue(b.cancel(other))
            self.assertEqual(
                b.submit("A", "hold", timeout=5, request_id="run-1"), other
            )
            self.assertEqual(b.wait(other)["state"], "cancelled")
            a.release(first)
            self.assertEqual(a.wait(first)["state"], "succeeded")
            self.assertEqual(
                a.submit("A", "hold", timeout=5, request_id="run-1"), first
            )
            fresh = a.submit("A", "hold", timeout=5, request_id="run-2")
            self.assertNotEqual(first, fresh)
            self.assertEqual(a.tickets(), [first, fresh])
