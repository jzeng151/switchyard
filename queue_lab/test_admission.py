"""Adaptive policy and owner-visible broker behavior, with controlled pressure."""

import threading
import unittest
from time import monotonic, sleep
from unittest.mock import patch

from . import admission
from .pilot import run_console
from .recipes import RecipeHost

GIB = 1024**3


class AdmissionTests(unittest.TestCase):
    def test_boundaries_bad_readings_and_age(self):
        for cpu, ram, slots in [
            (0, 4 * GIB, 2),
            (79.99, 4 * GIB, 2),
            (80, 4 * GIB, 1),
            (94.99, 2 * GIB, 1),
            (95, 8 * GIB, 0),
            (100, 8 * GIB, 0),
            (20, 4 * GIB - 1, 1),
            (20, 2 * GIB - 1, 0),
            (20, 0, 0),
            (False, 8 * GIB, 0),
            (float("nan"), 8 * GIB, 0),
            (-1, 8 * GIB, 0),
            (None, 8 * GIB, 0),
            (0, None, 0),
            (0, float("inf"), 0),
        ]:
            with self.subTest(cpu=cpu, ram=ram):
                sample = admission.Sample(10, cpu, ram)
                self.assertEqual(sample.limit(10, 11)[0], slots)
        for submitted, now in [(10, 11.001), (9, 9), (10.01, 10.5)]:
            self.assertEqual(
                admission.Sample(10, 0, 8 * GIB).limit(submitted, now)[0], 0
            )

    def test_fixed_host_never_requests_a_sample(self):
        with self.assertRaises(ValueError):
            RecipeHost(adaptive=1)
        with patch.object(admission, "measure") as sensor, RecipeHost() as host:
            c = host.client()
            t = c.submit("api", "unittest")
            c.approval(t)
            self.assertNotIn("admission", c.status(t))
            c.cancel(t)
        sensor.assert_not_called()

    def wait_reason(self, client, ticket, reason):
        end = monotonic() + 6
        while monotonic() < end:
            row = client.status(ticket)
            self.assertEqual(row["state"], "queued", row)
            if row["admission"] == reason:
                return
            sleep(0.02)
        self.fail(row)

    def test_unavailable_memory_and_recovery_do_not_prompt_early(self):
        reading = None

        def sensor():
            if reading is None:
                raise OSError("measurement unavailable")
            return reading

        with (
            patch.object(admission, "measure", sensor),
            RecipeHost(adaptive=True) as host,
        ):
            c = host.client()
            ticket = c.submit("api", "unittest", request_id="x")
            self.wait_reason(c, ticket, "unknown")
            reading = (20, GIB)
            self.wait_reason(c, ticket, "pressure")
            lines = []
            commands = iter(["submit x api unittest", "review x", "quit"])
            run_console(c, read=lambda _: next(commands), write=lines.append)
            self.assertIn("pressure", lines[-1])
            with self.assertRaises(RuntimeError):
                c.decide(ticket, "once")
            self.assertFalse(list(host.projects.rglob("prompt.json")))
            reading = (10, 8 * GIB)
            c.approval(ticket)
            c.decide(ticket, "once")
            result = c.wait(ticket)
            self.assertEqual(result["state"], "succeeded", result)
            self.assertTrue(result["check"]["tree_empty"])
            self.assertEqual(c.tickets(), [ticket])

    def test_second_slot_project_order_and_drain_under_pressure(self):
        reading = (85, 8 * GIB)
        with (
            patch.object(admission, "measure", lambda: reading),
            RecipeHost(adaptive=True) as host,
        ):
            a, b = host.client(), host.client()
            first = a.submit("api", "unittest")
            a.approval(first)
            same = b.submit("api", "unittest")
            second = b.submit("web", "npm-test")
            self.wait_reason(b, second, "one_slot")
            self.assertEqual(b.status(same)["admission"], "waiting_turn")
            with self.assertRaises(ValueError):
                b.cancel(first)
            reading = (20, 8 * GIB)
            b.approval(second)
            self.assertEqual(b.status(same)["state"], "queued")
            reading = (100, 0)
            a.decide(first, "deny")
            self.assertEqual(a.wait(first)["state"], "denied")
            self.wait_reason(b, same, "pressure")
            self.assertTrue(b.cancel(same))
            self.assertIsNone(b.wait(same)["started"])
            self.assertTrue(b.cancel(second))
            self.assertEqual(b.wait(second)["state"], "cancelled")
        self.assertFalse(host.projects.exists())

    def test_refresh_started_before_a_launch_cannot_admit_the_next_job(self):
        changed = threading.Condition()
        entered, release = threading.Event(), threading.Event()

        def sensor():
            entered.set()
            release.wait(5)
            return 10, 8 * GIB

        with patch.object(admission, "measure", sensor):
            gate = admission.Headroom(changed)
            try:
                with changed:
                    self.assertFalse(gate.permits(0, 1))
                self.assertTrue(entered.wait(3))
                with changed:
                    gate.consumed()
                release.set()
                gate.close()
                self.assertEqual(gate.limit(0)[0], 0)
            finally:
                release.set()
                gate.close()

    def test_slow_sensor_does_not_own_the_stop_path(self):
        entered, release = threading.Event(), threading.Event()

        def sensor():
            entered.set()
            release.wait(5)
            return 0, 8 * GIB

        with (
            patch.object(admission, "measure", sensor),
            RecipeHost(adaptive=True) as host,
        ):
            c = host.client()
            t = c.submit("api", "unittest")
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(c.cancel(t))
                self.assertIsNone(c.wait(t)["started"])
            finally:
                release.set()
        self.assertFalse(host.projects.exists())
