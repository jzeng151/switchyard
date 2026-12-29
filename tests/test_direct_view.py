"""Profile activity is shared only as counts and measured totals."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import switchyard as sy


class DirectView(unittest.TestCase):
    def test_measurement_failure_never_changes_process_outcome(self):
        from switchyard import runner, supervise

        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            data = Path(temp).resolve()
            project = data / "project"
            tests = project / "tests"
            tests.mkdir(parents=True)
            (tests / "test_case.py").write_text(
                "import time, os\ntime.sleep(.5)\nos._exit(7)\n"
            )
            job = data / "jobs" / ("a" * 32)
            job.mkdir(parents=True)
            profile = Mock()
            profile.sample.side_effect = OSError("write failed")
            profile.finish.side_effect = OSError("store full")
            profile.close.side_effect = OSError("close failed")
            begin = Mock(return_value=profile)
            result = supervise.execute(
                job, project, 15, runner.resolve(project), begin=begin
            )
            self.assertEqual(
                (result["state"], result["exit_code"], result["tree_empty"]),
                ("failed", 7, True),
            )
            begin.assert_called_once_with(data, "switchyard", "unittest")
            self.assertTrue(profile.sample.called)
            profile.finish.assert_called_once_with("failed", result["metrics"])
            profile.close.assert_called_once_with()
            begin.side_effect = PermissionError("metrics denied")
            result = supervise.execute(
                job, project, 15, runner.resolve(project), begin=begin
            )
            self.assertEqual(
                (result["state"], result["exit_code"], result["tree_empty"]),
                ("failed", 7, True),
            )

    def test_slow_measurement_cannot_extend_the_execution_deadline(self):
        import threading

        from switchyard import runner, supervise

        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            data = Path(temp).resolve()
            project = data / "project"
            tests = project / "tests"
            tests.mkdir(parents=True)
            (tests / "test_case.py").write_text(
                'from pathlib import Path\nimport time\ntime.sleep(1.7)\nPath("overran").touch()\n'
            )
            job = data / "jobs" / ("b" * 32)
            job.mkdir(parents=True)
            blocked = threading.Event()
            closed = threading.Event()
            writer = Mock()
            writer.sample.side_effect = lambda metrics: blocked.wait(3)
            writer.close.side_effect = closed.set
            try:
                result = supervise.execute(
                    job,
                    project,
                    1,
                    runner.resolve(project),
                    begin=Mock(return_value=writer),
                )
            finally:
                blocked.set()
            self.assertTrue(closed.wait(2))
            self.assertTrue(writer.sample.called)
            self.assertEqual(result["state"], "timed_out")
            self.assertTrue(result["tree_empty"])
            self.assertFalse((project / "overran").exists())

    def test_consent_replaced_between_approval_and_tracking(self):
        from switchyard import direct, supervise

        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as home:
            data = Path(home).resolve() / "plugin-data" / "switchyard"
            job = data / "jobs" / ("c" * 32)
            job.mkdir(parents=True)
            self.assertIsNone(supervise._tracking(job))
            direct.set_enabled(data, True)
            begin = supervise._tracking(job)
            self.assertIsNotNone(begin)
            direct.set_enabled(data, False)
            direct.set_enabled(data, True)
            stale = begin(data, "switchyard", "unittest")
            if stale is not None:
                stale.close()
            self.assertIsNone(stale)
            fresh = supervise._tracking(job)(data, "switchyard", "unittest")
            self.assertIsNotNone(fresh)
            fresh.close()

    def test_direct_requires_consistent_local_session_through_return(self):
        from unittest.mock import patch
        from switchyard import direct

        context = SimpleNamespace(
            platform="local",
            surface="desktop",
            session_id="current",
            origin=None,
            cron=None,
        )
        services = SimpleNamespace(
            host_settings={"terminal.backend": "local"},
            policy=object(),
            data_dir=Path("ignored"),
        )
        call = SimpleNamespace(
            session_id="current", session=context, interrupted=False, services=services
        )
        denied = {"status": "unavailable"}
        for field, value in (
            ("surface", "telegram"),
            ("platform", "discord"),
            ("session_id", "elsewhere"),
            ("origin", object()),
            ("cron", object()),
        ):
            with (
                self.subTest(field=field),
                patch.object(context, field, value),
                patch.object(direct, "observe") as read,
            ):
                self.assertEqual(sy.switchyard_direct(call), denied)
                read.assert_not_called()

        def change_session(*args, **kwargs):
            context.platform = "telegram"
            return dict(status="ok", limited=False, rows=[])

        with patch.object(direct, "observe", side_effect=change_session) as read:
            self.assertNotIn("groups", sy.switchyard_direct(call))
            read.assert_called_once()

    def test_no_direct_read_without_a_local_chat(self):
        call = SimpleNamespace(
            session_id="private",
            interrupted=False,
            services=SimpleNamespace(host_settings={"terminal.backend": "ssh"}),
        )
        self.assertNotEqual(sy.switchyard_direct(call).get("status"), "ok")
        call.services.host_settings["terminal.backend"] = "local"
        for session, interrupted in ((None, False), (" ", False), ("here", True)):
            call.session_id, call.interrupted = session, interrupted
            self.assertIn("error", sy.switchyard_direct(call))

    def test_live_and_finished_groups_do_not_add_unknowns_as_zero(self):
        from switchyard.direct_view import summarize

        running = dict(
            source="terminal",
            kind="build",
            state="running",
            elapsed_seconds=1.25,
            cpu_seconds=0.375,
            peak_commit_bytes=100,
            total_processes=3,
            started_at_unix_s=100,
            finished_at_unix_s=None,
        )
        other = dict(
            running,
            elapsed_seconds=2,
            cpu_seconds=None,
            peak_commit_bytes=25,
            total_processes=1,
            started_at_unix_s=101,
        )
        finished = dict(
            other,
            source="switchyard",
            kind="unittest",
            state="failed",
            finished_at_unix_s=103,
        )
        report = summarize(
            dict(status="ok", limited=True, rows=[running, other, finished])
        )
        self.assertEqual(report["running"], 2)
        self.assertTrue(report["limited"])
        self.assertNotIn("rows", report)
        self.assertEqual(len(report["groups"]), 2)
        by_source = {g["source"]: g for g in report["groups"]}
        self.assertEqual(
            by_source["terminal"],
            dict(
                source="terminal",
                kind="build",
                state="running",
                count=2,
                elapsed_seconds_sum=3.25,
                cpu_seconds_sum=0.375,
                cpu_samples=1,
                max_peak_commit_bytes=100,
                peak_samples=2,
                total_processes_sum=4,
                process_samples=2,
            ),
        )
        self.assertIsNone(by_source["switchyard"]["cpu_seconds_sum"])
        self.assertEqual(by_source["switchyard"]["cpu_samples"], 0)
