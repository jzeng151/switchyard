"""Public estimate semantics and selection fences, separate from reading records."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import switchyard as sy


class Timing(unittest.TestCase):
    def setUp(self):
        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch)))
        self.root = base / "private project"
        (self.root / "tests").mkdir(parents=True)
        self.settings = {"project": str(self.root), "history_enabled": True}
        self.call = SimpleNamespace(
            session_id="this-chat",
            interrupted=False,
            services=SimpleNamespace(
                host_settings={"terminal.backend": "local"},
                settings=self.settings,
                policy=SimpleNamespace(
                    check_read=lambda _: None, check_write=lambda _: None
                ),
                data_dir=base / "data",
            ),
        )

    def test_total_range_uses_pairs_not_sum_of_independent_extremes(self):
        from switchyard.estimates import summarize

        rows = [(5.0, 1.0), (1.0, 10.0), (3.0, 5.0), (9.0, 0.5)]
        answer = summarize(rows, limited=False)
        self.assertEqual(answer["status"], "estimated")
        self.assertEqual(answer["samples"], 4)
        self.assertEqual(answer["minimum_samples"], 3)
        for key, values in (
            ("startup_wait_s", (1, 4, 9)),
            ("execution_s", (0.5, 3, 10)),
            ("total_s", (6, 8.75, 11)),
        ):
            self.assertEqual(answer[key], dict(zip(("min", "median", "max"), values)))
        self.assertEqual(summarize(rows[::-1], limited=False), answer)
        self.assertEqual(summarize(rows[:3], limited=False)["status"], "estimated")

    def test_incomplete_and_sparse_samples_do_not_get_a_range(self):
        from switchyard.estimates import summarize

        for count, limited in (
            (0, False),
            (1, False),
            (2, False),
            (0, True),
            (4, True),
        ):
            with self.subTest(count=count, limited=limited):
                result = summarize(
                    [(0.2, v + 1) for v in range(count)], limited=limited
                )
                self.assertEqual(result["samples"], count)
                self.assertEqual(
                    result["status"],
                    "incomplete" if limited else "insufficient_history",
                )
                for key in ("startup_wait_s", "execution_s", "total_s"):
                    self.assertIsNone(result[key])

    def test_disabled_never_opens_jobs_or_source_and_invalid_calls_fail_closed(self):
        for off in (False, "true", 1, None):
            self.settings["history_enabled"] = off
            with (
                patch.object(sy, "preflight") as preflight,
                patch.object(sy, "jobs") as jobs,
            ):
                self.assertEqual(
                    sy.switchyard_estimate(self.call), {"status": "disabled"}
                )
                preflight.assert_not_called()
                jobs.assert_not_called()
        self.settings["history_enabled"] = True
        self.assertIn("error", sy.switchyard_estimate(self.call, "untrusted"))
        for session in (None, " ", 123):
            self.call.session_id = session
            self.assertIn("error", sy.switchyard_estimate(self.call))
        self.call.session_id = "this-chat"
        self.call.interrupted = True
        self.assertIn("error", sy.switchyard_estimate(self.call))
        self.call.interrupted = False
        self.call.services.host_settings["terminal.backend"] = "ssh"
        self.assertIn("error", sy.switchyard_estimate(self.call))
        self.assertFalse(self.call.services.data_dir.exists())

    def test_changed_selection_session_opt_in_or_storage_discard_results(self):
        for field, value in (
            ("timeout_seconds", 45),
            ("history_enabled", False),
            ("interrupted", True),
            ("session_id", "another"),
            ("data_dir", self.root / "other"),
        ):
            target = self.call.services if field == "data_dir" else self.call
            old = getattr(target, field, None)
            before = self.settings.copy()

            def change(*args, stopped):
                self.assertFalse(stopped())
                if field in ("history_enabled", "timeout_seconds"):
                    self.settings[field] = value
                else:
                    setattr(target, field, value)
                return [(0.1, 1), (0.1, 2), (0.1, 3)], False

            with (
                self.subTest(field=field),
                patch("switchyard.timing_evidence.collect", change),
            ):
                self.assertEqual(set(sy.switchyard_estimate(self.call)), {"error"})
            self.settings.clear()
            self.settings.update(before)
            if old is not None:
                setattr(target, field, old)
        with patch(
            "switchyard.timing_evidence.collect", side_effect=OSError("PRIVATE")
        ):
            reply = sy.switchyard_estimate(self.call)
            self.assertEqual(set(reply), {"error"})
            self.assertNotIn("PRIVATE", str(reply))

    def test_queue_advisories_do_not_treat_direct_work_as_visible(self):
        from switchyard import observer, peer

        with patch.dict(os.environ, HEAVY_QUEUE_DIR=str(self.root)):
            view = observer.snapshot(self.call.services).capacity()
        self.assertIn("direct", view["advisory"].lower())
        reply = peer.compare(self.call.services, view)
        self.assertIn("direct", reply["advisory"].lower())
