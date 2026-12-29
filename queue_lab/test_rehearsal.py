"""Reversible pilot routing in an explicitly disposable Windows lab."""

import _winapi
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from . import admission, rehearsal
from .coordinator import scratch_root
from .recipes import RecipeClient


class RehearsalTests(unittest.TestCase):
    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = rehearsal.main(["--disposable", *args])
        self.assertNotIn("PRIVATE", output.getvalue())
        self.assertNotIn(
            json.dumps(os.environ["QUEUE_LAB_SCRATCH"])[1:-1], output.getvalue()
        )
        return code, json.loads(output.getvalue())

    def test_exact_opt_in_and_no_external_destination(self):
        with patch.object(rehearsal, "RecipeHost") as host:
            for args in [
                [],
                ["--adaptive"],
                ["--disp"],
                ["--disposable", "--apply"],
                ["--disposable", "--profile", "PRIVATE"],
            ]:
                err = io.StringIO()
                with (
                    self.subTest(args=args),
                    redirect_stderr(err),
                    self.assertRaises(SystemExit) as exit,
                ):
                    rehearsal.main(args)
                self.assertEqual(exit.exception.code, 2)
                self.assertNotIn("PRIVATE", err.getvalue())
            host.assert_not_called()

    def test_real_routes_restore_and_drain_without_replay(self):
        with (
            TemporaryDirectory(dir=scratch_root()) as temp,
            patch.dict(os.environ, QUEUE_LAB_SCRATCH=temp),
        ):
            sentinel = Path(temp) / "route.json"
            sentinel.write_bytes(b"PRIVATE - do not read or replace")
            original = rehearsal._direct
            for args, target in [((), "fixed"), (("--adaptive",), "adaptive")]:
                with (
                    self.subTest(target=target),
                    patch.object(
                        admission, "measure", return_value=(20, 8 * 1024**3)
                    ) as sensor,
                    patch.object(rehearsal, "_direct", wraps=original) as direct,
                ):
                    code, result = self.invoke(*args)
                    self.assertEqual(code, 0, result)
                    self.assertEqual(
                        result,
                        dict(
                            target=target,
                            baseline=True,
                            pilot=True,
                            pending_cancelled=True,
                            restored=True,
                            rechecked=True,
                            phase="verified",
                        ),
                    )
                    self.assertEqual(sensor.called, bool(args))
                    self.assertEqual(direct.call_count, 2)
                    self.assertNotEqual(
                        direct.call_args_list[0], direct.call_args_list[1]
                    )
                    self.assertEqual(list(Path(temp).iterdir()), [sentinel])
                    self.assertEqual(
                        sentinel.read_bytes(), b"PRIVATE - do not read or replace"
                    )

    def test_existing_scratch_uses_canonical_case_for_exact_approval(self):
        with TemporaryDirectory(dir=scratch_root()) as temp:
            root = Path(temp).resolve() / "Review Lab"
            root.mkdir()
            for spelling in [
                str(root)[0].lower() + str(root)[1:],
                str(root.with_name("review lab")),
            ]:
                with (
                    self.subTest(spelling=spelling),
                    patch.dict(os.environ, QUEUE_LAB_SCRATCH=spelling),
                ):
                    code, result = self.invoke()
                    self.assertEqual((code, result["phase"]), (0, "verified"), result)
                    self.assertEqual(os.environ["QUEUE_LAB_SCRATCH"], spelling)
                    self.assertEqual(list(root.iterdir()), [])

    def test_unverified_baseline_never_stages(self):
        with (
            patch.object(rehearsal, "_direct") as direct,
            patch.object(rehearsal, "_pilot") as pilot,
        ):
            direct.return_value.ok = False
            code, result = self.invoke()
            self.assertEqual((code, result["phase"]), (1, "baseline"))
            self.assertIsNone(result["restored"])
            pilot.assert_not_called()

    def test_failure_restores_settings_but_does_not_launch_a_retry(self):
        for failure in [OSError("PRIVATE"), KeyboardInterrupt(), TimeoutError()]:
            with (
                self.subTest(error=type(failure)),
                patch.object(rehearsal, "_pilot", side_effect=failure),
                patch.object(rehearsal, "_direct", wraps=rehearsal._direct) as direct,
            ):
                code, result = self.invoke()
                self.assertEqual((code, result["phase"]), (1, "pilot"))
                self.assertTrue(result["restored"])
                self.assertFalse(result["rechecked"])
                self.assertEqual(direct.call_count, 1)

    def test_unsupported_scratch_fails_before_launch_with_guidance(self):
        root = scratch_root()
        with (
            TemporaryDirectory(dir=root) as parent,
            patch.object(rehearsal, "RecipeHost") as host,
        ):
            for leaf in [
                "[job]",
                "a&b",
                "a;b",
                "85%",
                "a'b",
                "🚦",
                "x" * (239 - len(parent)),
            ]:
                with (
                    self.subTest(leaf=leaf),
                    patch.dict(os.environ, QUEUE_LAB_SCRATCH=str(Path(parent) / leaf)),
                ):
                    code, result = self.invoke()
                    self.assertEqual((code, result["phase"]), (1, "setup"))
                    self.assertIn("QUEUE_LAB_SCRATCH", result["hint"])
            host.assert_not_called()

    def test_reject_redirect_before_creating_scratch(self):
        with TemporaryDirectory(dir=scratch_root()) as temp:
            outside = Path(temp) / "neighbor"
            outside.mkdir()
            redirect = Path(temp) / "redirect"
            _winapi.CreateJunction(str(outside), str(redirect))
            try:
                with patch.dict(os.environ, QUEUE_LAB_SCRATCH=str(redirect / "new")):
                    code, result = self.invoke()
                self.assertEqual((code, result["phase"]), (1, "setup"))
                self.assertEqual(list(outside.iterdir()), [])
            finally:
                redirect.rmdir()

    def test_unreadable_second_home_cannot_prove_absence_of_grants(self):
        scan, wait = os.scandir, RecipeClient.wait
        armed = False
        denied = []

        def after_stop(owner, *args, **kwargs):
            nonlocal armed
            result = wait(owner, *args, **kwargs)
            if result["state"] == "cancelled" and result["started"] is None:
                armed = True
            return result

        def inaccessible(path):
            if armed and not denied and Path(path).parts[-2:] == ("1", "HERMES_HOME"):
                denied.append(True)
                raise PermissionError("PRIVATE")
            return scan(path)

        with (
            patch.object(RecipeClient, "wait", after_stop),
            patch.object(os, "scandir", inaccessible),
            patch.object(rehearsal, "_direct", wraps=rehearsal._direct) as direct,
        ):
            code, result = self.invoke()
            self.assertTrue(denied)
            self.assertEqual((code, result["phase"]), (1, "pilot"))
            self.assertTrue(result["restored"])
            self.assertFalse(result["rechecked"])
            self.assertEqual(direct.call_count, 1)

    def test_rollback_io_error_blocks_direct_recheck(self):
        original = Path.replace

        def reject_backup(src, dest):
            if src.name == "previous.json":
                raise PermissionError("PRIVATE")
            return original(src, dest)

        with (
            patch.object(Path, "replace", reject_backup),
            patch.object(rehearsal, "_pilot"),
            patch.object(rehearsal, "_direct", wraps=rehearsal._direct) as direct,
        ):
            code, result = self.invoke()
            self.assertEqual((code, result["phase"]), (1, "rollback"))
            self.assertIs(result["restored"], False)
            self.assertEqual(direct.call_count, 1)
