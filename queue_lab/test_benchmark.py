"""Deterministic controls only. Real timing trials require explicit opt-in."""

import _winapi
import io
import json
import os
import shlex
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from . import admission, benchmark
from .coordinator import native, scratch_root
from .recipes import RecipeClient


class BenchmarkTests(unittest.TestCase):
    def test_interruption_closes_admission_before_pressure_recovers(self):
        blocked = threading.Event()
        recovered = threading.Event()
        original = benchmark.ThreadPoolExecutor.submit

        def sensor():
            blocked.set()
            return (0 if recovered.is_set() else 100), 8 * 1024**3

        def interrupted(pool, fn, root, *args, **kwargs):
            if root.name == "web":
                self.assertTrue(blocked.wait(4))
                recovered.set()
                raise KeyboardInterrupt
            return original(pool, fn, root, *args, **kwargs)

        with (
            patch.object(admission, "measure", sensor),
            patch.object(benchmark.ThreadPoolExecutor, "submit", interrupted),
            patch.object(
                RecipeClient, "decide", side_effect=RuntimeError("late decision")
            ) as decide,
            self.assertRaises(KeyboardInterrupt),
        ):
            benchmark._trial("adaptive")
        decide.assert_not_called()

    def test_requires_exact_opt_in_and_bounded_rounds_before_setup(self):
        with patch.object(benchmark, "RecipeHost") as host:
            for args in (
                [],
                ["--disp"],
                ["--disposable", "--ro", "2"],
                ["--disposable", "--rounds", "0"],
                ["--disposable", "--rounds", "6"],
                ["--disposable", "--project", "PRIVATE"],
            ):
                err = io.StringIO()
                with self.subTest(args=args), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as stopped:
                        benchmark.main(args)
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertNotIn("PRIVATE", err.getvalue())
            host.assert_not_called()

    def test_rotates_and_pairs_overhead_with_direct_in_the_same_round(self):
        times = iter((100, 140, 120, 250, 180, 200, 310, 300, 320))

        def trial(mode):
            return dict(batch_ms=next(times), errors=0, tree_empty=True)

        output = io.StringIO()
        with patch.object(benchmark, "_trial", trial), redirect_stdout(output):
            self.assertEqual(benchmark.main(["--disposable", "--rounds", "3"]), 0)
        rows = json.loads(output.getvalue())["trials"]
        self.assertEqual(
            [(r["round"], r["mode"], r["overhead_ms"]) for r in rows],
            [
                (1, "direct", 0),
                (1, "fixed", 40),
                (1, "adaptive", 20),
                (2, "fixed", 50),
                (2, "adaptive", -20),
                (2, "direct", 0),
                (3, "adaptive", 10),
                (3, "direct", 0),
                (3, "fixed", 20),
            ],
        )

    def test_aborts_visibly_without_exporting_a_broker_error_or_retrying(self):
        output = io.StringIO()
        with (
            patch.object(benchmark, "_trial") as run,
            redirect_stdout(output),
        ):
            run.side_effect = ConnectionError("PRIVATE")
            self.assertEqual(benchmark.main(["--disposable"]), 1)
        run.assert_called_once_with("direct")
        self.assertNotIn("PRIVATE", output.getvalue())
        (row,) = json.loads(output.getvalue())["trials"]
        self.assertEqual(row["errors"], 1)
        self.assertFalse(row["tree_empty"])

    def test_counts_bad_checks_and_stops_before_the_next_workload(self):
        output = io.StringIO()
        with (
            patch.object(benchmark, "RecipeHost"),
            patch.object(benchmark, "_direct") as run,
            redirect_stdout(output),
        ):
            run.side_effect = (
                benchmark._Result(False, True),
                benchmark._Result(False, False),
            )
            self.assertEqual(benchmark.main(["--disposable"]), 1)
        (row,) = json.loads(output.getvalue())["trials"]
        self.assertEqual(row["errors"], 2)
        self.assertFalse(row["tree_empty"])
        self.assertIsNone(row["cancellation_ms"])
        self.assertIsNone(row["overhead_ms"])
        self.assertEqual(run.call_count, 2)

    def test_one_matching_prompt_per_ticket_and_verified_evidence(self):
        root = Path("C:/generated/api")
        cmd = (
            shlex.quote(sys.executable) + " -I -B -X utf8 -m unittest discover -s tests"
        )
        prompt = (
            f"Switchyard api / unittest:  run {cmd} in {root} "
            "(executes project code; 15s). One run only."
        )
        client = Mock()
        client.submit.return_value = "owned"
        for changed in (
            prompt.replace("api", "slow"),
            prompt.replace("tests", "other"),
        ):
            client.approval.return_value = changed
            with self.assertRaises(RuntimeError):
                benchmark._queued(client, root)
            client.decide.assert_not_called()

        client.approval.return_value = prompt
        client.decide.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            benchmark._queued(client, root)
        client.decide.assert_called_once_with("owned", "once")
        client.wait.assert_not_called()

        client.decide.side_effect = None
        client.decide.return_value = True
        check = dict(tree_empty=True, output_complete=True, stdout="checkout total: 42")
        client.wait.return_value = dict(
            project="api",
            fixture="unittest",
            state="succeeded",
            exit_code=0,
            check=check,
        )
        self.assertTrue(benchmark._queued(client, root).ok)
        for key, bad in (
            ("stdout", ""),
            ("output_complete", False),
            ("tree_empty", None),
        ):
            with self.subTest(key=key), patch.dict(check, {key: bad}):
                self.assertFalse(benchmark._queued(client, root).ok)

    def test_cancel_requires_a_live_marker_and_exit_of_that_same_child(self):
        live, gone = _winapi.WAIT_TIMEOUT, _winapi.WAIT_OBJECT_0
        for observations in ([gone], [live, live], [live, gone]):
            with (
                self.subTest(observations=observations),
                patch.object(Path, "exists", return_value=True),
                patch.object(Path, "read_text", return_value="123"),
                patch.object(_winapi, "OpenProcess", return_value=456) as opened,
                patch.object(_winapi, "WaitForSingleObject", side_effect=observations),
                patch.object(_winapi, "CloseHandle") as closed,
            ):
                cancel = Mock(return_value=True)
                wait = Mock(return_value=benchmark._Result(True, True))
                args = (Path("C:/generated/slow"), cancel, wait)
                if observations == [live, gone]:
                    result = benchmark._observe(*args)
                    self.assertIsNotNone(result.cancellation_ms)
                else:
                    with self.assertRaises(RuntimeError):
                        benchmark._observe(*args)
                opened.assert_called_once_with(_winapi.SYNCHRONIZE, False, 123)
                self.assertEqual(cancel.call_count, int(observations[0] == live))
                closed.assert_called_once_with(456)

    def test_direct_waits_for_descendants_and_checks_actual_output(self):
        def launch(tree, argv, cwd, out, err):
            self.assertEqual(tree, 7)
            self.assertEqual(cwd, root)
            self.assertEqual(argv[-5:], ["-m", "unittest", "discover", "-s", "tests"])
            os.write(out, text)
            return 8

        for text in (b"checkout total: 42", b""):
            with (
                self.subTest(text=text),
                TemporaryDirectory(dir=scratch_root()) as folder,
                patch.object(native, "job_object", return_value=7),
                patch.object(native, "launch", launch),
                patch.object(native, "poll", return_value=0),
                patch.object(native, "active", side_effect=[1, 0, 0]) as active,
                patch.object(native, "close") as close,
                patch.object(benchmark, "sleep"),
            ):
                root = Path(folder) / "api"
                root.mkdir()
                result = benchmark._direct(root)
                self.assertEqual(result.ok, bool(text))
                self.assertTrue(result.tree_empty)
                self.assertGreaterEqual(active.call_count, 2)
                self.assertEqual(close.call_args_list, [call(8), call(7)])

    def test_pair_starts_together_then_separate_cancel_in_each_mode(self):
        pair = threading.Barrier(2, timeout=5)
        completed = []

        def run(root, *, abort=None):
            if root.name == "slow":
                self.assertCountEqual(completed, ["api", "web"])
                completed.clear()
                return benchmark._Result(True, True, 33)
            pair.wait()
            completed.append(root.name)
            return benchmark._Result(True, True)

        output = io.StringIO()
        with (
            patch.object(benchmark, "RecipeHost") as host,
            patch.object(benchmark, "_direct", side_effect=run) as direct,
            patch.object(
                benchmark, "_queued", side_effect=lambda _, root, **kw: run(root, **kw)
            ) as queued,
            patch.object(benchmark, "_elapsed", side_effect=[5, 8, 9, 12, 14, 20]),
            redirect_stdout(output),
        ):
            host.return_value.__enter__.return_value.projects = Path("C:/generated")
            self.assertEqual(benchmark.main(["--disposable"]), 0)
        self.assertEqual(host.call_args_list, [call(), call(), call(adaptive=True)])
        self.assertEqual((direct.call_count, queued.call_count), (3, 6))
        rows = json.loads(output.getvalue())["trials"]
        self.assertEqual([r["first_feedback_ms"] for r in rows], [5, 9, 14])
        self.assertEqual([r["batch_ms"] for r in rows], [8, 12, 20])
        self.assertEqual([r["cancellation_ms"] for r in rows], [33] * 3)
