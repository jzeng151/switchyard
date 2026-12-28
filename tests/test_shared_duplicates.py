"""Synthetic launches under real Windows locks for deterministic advisory races."""

import _winapi
import ctypes
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
from contextlib import ExitStack

import switchyard as sy
from switchyard import duplicates, inputs, queue_windows, runner


class Shared(unittest.TestCase):
    def setUp(self):
        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch)))
        self.root = base / "private checkout"
        self.source = self.root / "tests/test_case.py"
        self.source.parent.mkdir(parents=True)
        self.source.write_text("# private source\n")
        self.settings = {"project": str(self.root), "timeout_seconds": 30}
        self.policy = SimpleNamespace(
            check_read=lambda p: None, check_write=lambda p: None
        )
        self.call = SimpleNamespace(
            session_id="here",
            interrupted=False,
            services=SimpleNamespace(
                host_settings={"terminal.backend": "local"},
                settings=self.settings,
                policy=self.policy,
                data_dir=base / "data",
            ),
        )
        self.folder = sy.jobs(self.call.services)
        self.job, self.owner = self.held("private peer")

    def held(self, session, plan=None):
        job = self.folder / uuid.uuid4().hex
        job.mkdir(parents=True)
        runner.publish(job / "session.json", {"session": session, "key": "route"})
        plan = plan or runner.resolve(self.root)
        runner.authorize(job, self.root, 30, plan)
        owner = self.enterContext((job / "owner").open("x+b"))
        msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
        grant = runner.read_metadata(job / "grant.json")
        sample = inputs.fingerprint(self.root, plan.name)
        marker = duplicates.evidence(job, grant, sample)
        runner.publish(job / "match.json", marker)
        return job, owner

    def expect(self, status="possible", *, this=0, other=1, limited=False):
        self.assertEqual(
            sy.switchyard_duplicates(self.call),
            dict(
                project=None,
                recipe="unittest",
                status=status,
                this_chat=this,
                other_chats=other,
                limited=limited,
            ),
        )

    def deny(self, before_prompt=None):
        session = self.call.session_id
        prompts = []

        def terminal(name, args):
            self.assertEqual(name, "terminal")
            if before_prompt:
                before_prompt()
            event = SimpleNamespace(tool_name=name, args=args, session_id=session)
            prompt = sy.check(self.call, event)
            self.assertIsInstance(prompt, sy.hooks.RequestApproval)
            prompts.append(prompt.message)
            return {
                "error": f"BLOCKED: User denied this action ({prompt.message}). Do NOT retry.",
                "executed": False,
            }

        self.call.session = SimpleNamespace(key="route")
        self.call.services.tools = SimpleNamespace(call=terminal)
        reply = sy.switchyard_run(self.call)
        self.assertEqual(reply["error"], "Hermes did not confirm launch")
        (message,) = prompts
        return message, reply["detail"]

    def test_long_unconfirmed_reply_keeps_the_cause_and_no_retry_guidance(self):
        self.held("here")
        pending, _ = self.held("here")
        (pending / "match.json").unlink()
        prompt, detail = self.deny()
        self.assertIn("another chat", prompt)
        self.assertIn("BLOCKED: User denied this action", detail)
        self.assertLessEqual(len(detail), 500)
        self.assertIn("Do NOT retry", detail)

        # A missing confirmation alone is not a denial or proof of nonexecution.
        with patch.object(
            self.call.services.tools, "call", return_value="Lost reply " + "x" * 500
        ) as terminal:
            reply = sy.switchyard_run(self.call)
            terminal.assert_called_once()
        self.assertEqual(reply["error"], "Hermes did not confirm launch")
        self.assertTrue(reply["detail"].startswith("Lost reply"))
        self.assertLessEqual(len(reply["detail"]), 500)
        self.assertIn("Do NOT retry", reply["detail"])
        self.assertNotIn("denied", reply["detail"])

    def test_run_needs_a_direct_selection_before_sampling_foreign_work(self):
        redirect = self.root.parent / "alias"
        _winapi.CreateJunction(str(self.root), str(redirect))
        aliases = [redirect]
        short = Path(_winapi.GetShortPathName(str(self.root)))
        if short != self.root:
            self.assertTrue(short.samefile(self.root))
            aliases.append(short)
        for alias in aliases:
            with (
                self.subTest(alias=alias),
                patch.dict(self.settings, project=str(alias)),
                patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan,
            ):
                self.assertIn("error", sy.switchyard_duplicates(self.call))
                self.assertNotIn("another chat", str(self.deny()))
                scan.assert_not_called()
        mine, _ = self.held("here")
        with patch.dict(self.settings, project=str(redirect)):
            prompt, detail = self.deny()
            self.assertIn(mine.name[:8], prompt)
            self.assertNotIn("another chat", prompt + detail)
        self.assertIn("another chat", self.deny()[0])

    def test_run_rechecks_shared_selection_at_the_prompt(self):
        redirect = self.root.parent / "alias"
        _winapi.CreateJunction(str(self.root), str(redirect))
        mine, _ = self.held("here")
        reads = []

        def redirect_during_read(path):
            if path == self.source:
                reads.append(path)
                self.settings["project"] = str(redirect)

        with (
            patch.dict(self.settings),
            patch.object(self.policy, "check_read", redirect_during_read),
        ):
            prompt, detail = self.deny()
            self.assertEqual(reads, [self.source])
            self.assertIn(mine.name[:8], prompt)
            self.assertNotIn("another chat", prompt + detail)
        for obj, field, value in (
            (self.call.services, "data_dir", self.root.parent / "other"),
            (self.call, "interrupted", True),
            (self.call, "session_id", "someone else"),
        ):
            with (
                self.subTest(field=field),
                patch.object(obj, field, getattr(obj, field)),
            ):
                prompt, detail = self.deny(lambda: setattr(obj, field, value))
                self.assertNotIn("another chat", prompt + detail)
        self.assertIn("another chat", self.deny()[0])

    def test_hardlinked_source_is_only_for_an_own_run_hint(self):
        alias = self.root / "outside-tests.py"
        alias.hardlink_to(self.source)
        opened = []
        original = Path.open

        def watch(path, *args, **kwargs):
            if path in (self.source, alias):
                opened.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", watch):
            self.assertNotIn("another chat", str(self.deny()))
            self.assertEqual(opened, [])  # A foreign candidate alone cannot read it.
        mine, _ = self.held("here")
        with (
            patch.object(Path, "open", watch),
            patch.object(msvcrt, "locking", wraps=msvcrt.locking) as lock,
            patch.object(runner, "lease_held") as claim,
        ):
            self.expect("unknown", other=0, limited=True)
            with patch.object(self.policy, "check_read", lambda p: p == self.source):
                self.assertNotIn("Possible duplicate", str(self.deny()))
            linked_marker = self.root / "linked-marker"
            linked_marker.hardlink_to(mine / "match.json")
            self.assertNotIn("Possible duplicate", str(self.deny()))
            linked_marker.unlink()
            self.assertEqual(opened, [])
            prompt, detail = self.deny()
            self.assertIn(mine.name[:8], prompt)
            self.assertNotIn("another chat", prompt + detail)
            self.assertEqual(opened, [self.source])
            lock.assert_not_called()
            claim.assert_not_called()
        alias.unlink()
        self.expect(this=1)
        self.assertIn("another chat", self.deny()[0])

    def test_hardlinked_recipe_files_are_only_for_an_own_run_hint(self):
        # Inert files only. Unlike package.json, Node and the CLI aren't sampled.
        node = self.root.parent / "node.exe"
        node.touch()
        package = self.root / "package.json"
        package.write_text('{"scripts":{"test":"noop","build":"noop"}}')
        npm = node.parent / "node_modules/npm/bin/npm-cli.js"
        self.call.services.redaction = SimpleNamespace(redact=lambda value: value)
        for recipe, cli in (
            ("npm-test", npm),
            ("npm-build", npm),
            ("vitest", self.root / "node_modules/vitest/vitest.mjs"),
            ("playwright", self.root / "node_modules/@playwright/test/cli.js"),
        ):
            cli.parent.mkdir(parents=True, exist_ok=True)
            cli.touch()
            self.settings.update(node_executable=str(node), recipe=recipe)
            selected = sy.preflight(self.call, None, None)
            mine, _ = self.held("here", selected[2])
            self.held("elsewhere", selected[2])
            for path in (package, cli, node):
                with self.subTest(recipe=recipe, file=path.name):
                    self.assert_private_prerequisite(path, selected, mine)

    def assert_private_prerequisite(self, path, selected, mine):
        def survey(chat, *, for_run=True):
            return duplicates.survey(
                self.folder, chat, selected, self.policy, for_run=for_run
            )

        alias = self.root.parent / "second-name"
        alias.hardlink_to(path)
        try:
            self.assertEqual(path.stat().st_nlink, 2)
            self.assertTrue(sy.switchyard_check(self.call)["ready"])
            self.assertIn("error", sy.switchyard_duplicates(self.call))
            prompt, detail = self.deny()
            self.assertIn(mine.name[:8], prompt)
            self.assertNotIn("another chat", prompt + detail)

            # Even if both candidates were admitted before the link appeared,
            # only the owner can use the sample. Never rescan for the peer.
            unknown = duplicates.Advisory(duplicates.Hints([], []), 0, True)
            with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
                self.assertEqual(survey("here", for_run=False), unknown)
                self.assertEqual(survey("visitor"), unknown)
                with patch.object(self.policy, "check_read", lambda p: p == path):
                    self.assertEqual(survey("here"), unknown)
                scan.assert_not_called()
                self.assertEqual(
                    survey("here"),
                    duplicates.Advisory(duplicates.Hints([mine.name], []), 0, True),
                )
                scan.assert_called_once()
        finally:
            alias.unlink()
        reply = sy.switchyard_duplicates(self.call)
        self.assertEqual((reply["this_chat"], reply["other_chats"]), (1, 1))
        self.assertIn("another chat", self.deny()[0])

    def test_inactive_history_does_not_multiply_policy_checks(self):
        selected = sy.preflight(self.call, None, None)
        checked = []
        self.policy.check_read = checked.append

        def survey(for_run):
            checked.clear()
            view = duplicates.survey(
                self.folder, "here", selected, self.policy, for_run=for_run
            )
            self.assertEqual(
                view, duplicates.Advisory(duplicates.Hints([], []), 1, False)
            )
            # The active peer still needs both the initial and post-sample checks.
            self.assertGreaterEqual(checked.count(self.job / "match.json"), 2)
            return len(checked)

        baseline = {mode: survey(mode) for mode in (False, True)}
        for marker, size in (("result.json", 200), ("cancel", 1), ("session.json", 1)):
            for _ in range(size):
                job = self.folder / uuid.uuid4().hex
                job.mkdir()
                (job / marker).touch()
        for mode, count in baseline.items():
            with self.subTest(for_run=mode):
                self.assertEqual(survey(mode), count)

    def test_expired_unclaimed_approval_stops_limiting_the_survey(self):
        pending = self.folder / uuid.uuid4().hex
        pending.mkdir()
        runner.publish(pending / "session.json", {"session": "here"})
        runner.authorize(pending, self.root, 30)
        before = {p.name: p.read_bytes() for p in pending.iterdir()}
        deadline = runner.read_metadata(pending / "grant.json")["issued"] + 60
        with patch("time.time", return_value=deadline):
            self.expect(limited=True)
            self.assertIn(pending.name[:8], self.deny()[0])
        with patch("time.time", return_value=deadline + 0.001):
            self.expect()  # A matching peer still counts, even past startup grace.
            prompt, _ = self.deny()
            self.assertIn("another chat", prompt)
            self.assertNotIn(pending.name[:8], prompt)
            (self.job / "result.json").touch()
            self.expect("no_match_observed", other=0)
            self.call.session_id = "elsewhere"
            self.expect("no_match_observed", other=0)
        self.assertEqual({p.name: p.read_bytes() for p in pending.iterdir()}, before)

    def test_expiry_does_not_excuse_incomplete_launch_evidence(self):
        (self.job / "result.json").touch()
        job = self.folder / uuid.uuid4().hex
        job.mkdir()
        runner.publish(job / "session.json", {"session": "private peer"})
        runner.authorize(job, self.root, 30, sample=(1000.0, None))

        def incomplete():
            self.expect("unknown", other=0, limited=True)

        for name in ("owner", "live.json", "match.json", "unexpected.tmp"):
            with self.subTest(marker=name):
                path = job / name
                path.touch()
                incomplete()
                path.unlink()
                self.expect("no_match_observed", other=0)
        for name in ("owner", "live.json", "match.json", "grant.json", "session.json"):
            with (
                self.subTest(denied=name),
                patch.object(self.policy, "check_read", lambda p: p == job / name),
            ):
                incomplete()
        grant = runner.read_metadata(job / "grant.json")
        for issued in (False, 0, -1, "1000", None, 10**20):
            with self.subTest(issued=issued):
                runner.publish(job / "grant.json", dict(grant, issued=issued))
                incomplete()
        runner.publish(job / "grant.json", grant)
        self.expect("no_match_observed", other=0)

    def test_expired_record_changed_during_observation_stays_uncertain(self):
        pending = self.folder / uuid.uuid4().hex
        pending.mkdir()
        runner.publish(pending / "session.json", {"session": "here"})
        runner.authorize(pending, self.root, 30, sample=(1000.0, None))

        def claim_during_read(path):
            if path == pending / "live.json":
                (pending / "owner").touch()

        with patch.object(self.policy, "check_read", claim_during_read):
            self.expect(limited=True)
        (pending / "owner").unlink()
        self.expect()

    def test_owner_cancel_cannot_clear_unverified_cleanup(self):
        for marker in ("owner", "live.json"):
            with self.subTest(marker=marker), ExitStack() as cleanup:
                job = self.folder / uuid.uuid4().hex
                job.mkdir()
                cleanup.callback(shutil.rmtree, job)
                cleanup.callback(self.source.write_bytes, self.source.read_bytes())
                runner.publish(job / "session.json", {"session": "here"})
                runner.authorize(job, self.root, 30, sample=(1000.0, None))
                if marker == "live.json":
                    runner.publish(job / marker, {"stdout": "private"})
                else:
                    (job / marker).touch()
                self.expect(limited=True)
                with patch.object(self.call, "session_id", "visitor"):
                    self.assertEqual(
                        sy.switchyard_cancel(self.call, job.name),
                        {"error": "Unknown job"},
                    )
                self.assertFalse((job / "cancel").exists())
                reply = sy.switchyard_cancel(self.call, job.name)
                self.assertEqual(reply["state"], "cleanup_unverified")
                self.assertIsNone(reply["tree_empty"])
                self.expect(limited=True)
                with patch.object(self.call, "session_id", "private peer"):
                    self.expect(this=1, other=0, limited=True)
                self.source.write_text("# edited\n")
                self.expect("unknown", other=0, limited=True)
                runner.publish(
                    job / "result.json", {"state": "cancelled", "tree_empty": True}
                )
                self.expect("no_match_observed", other=0)
                self.source.write_text("# private source\n")
                self.expect()

    def test_stopping_job_is_neither_a_match_nor_a_recent_hint(self):
        self.call.session_id = "private peer"
        self.assertEqual(
            sy.switchyard_cancel(self.call, self.job.name)["state"], "stopping"
        )
        with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
            self.expect("unknown", other=0, limited=True)
            self.assertNotIn("Possible duplicate", self.deny()[0])
            (self.job / "match.json").unlink()
            self.expect("unknown", other=0, limited=True)
            self.assertNotIn("Possible duplicate", self.deny()[0])
            scan.assert_not_called()
        with patch.dict(self.settings, timeout_seconds=31):
            self.expect("no_match_observed", other=0)
        self.expect("unknown", other=0, limited=True)

    def test_cancel_does_not_keep_an_unclaimed_approval_alive(self):
        job = self.folder / uuid.uuid4().hex
        job.mkdir()
        runner.publish(job / "session.json", {"session": "here"})
        runner.authorize(job, self.root, 30)
        issued = runner.read_metadata(job / "grant.json")["issued"]
        sy.switchyard_cancel(self.call, job.name)
        with patch("time.time", return_value=issued + 60):
            self.expect(limited=True)
            self.assertNotIn(job.name[:8], self.deny()[0])
        with patch("time.time", return_value=issued + 61):
            self.expect()
            (job / "owner").touch()
            self.expect(limited=True)

    def test_cancel_with_unverified_result_never_requires_reading_logs(self):
        # Inject a stop and an unexpected failure after the supervisor claims
        # the job. The real supervisor must still publish the owner's result.
        package = self.root.parent / "copy"
        shutil.copytree(
            Path(runner.__file__).parent,
            package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        (package / "native.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "def job_object():\n"
            "    (Path(sys.argv[1]) / 'cancel').touch()\n"
            "    raise RuntimeError('private')\n"
        )
        job = self.folder / uuid.uuid4().hex
        job.mkdir()
        runner.publish(job / "session.json", {"session": "here"})
        with patch.object(runner, "__file__", str(package / "runner.py")):
            runner.authorize(job, self.root, 30)
            proc = subprocess.run(
                runner.command(job, self.root, 30), capture_output=True, timeout=15
            )
            self.assertEqual(proc.returncode, 125, proc.stderr)
            result = sy.switchyard_status(self.call, job.name)
            self.assertEqual(result["state"], "cleanup_unverified")
            self.assertIsNone(result["tree_empty"])
            self.assertTrue((job / "cancel").is_file())
            self.call.session_id = "visitor"
            with patch.object(queue_windows, "read", wraps=queue_windows.read) as read:
                self.expect("unknown", other=0, limited=True)
                self.assertNotIn(
                    job / "result.json", [args[0] for args, _ in read.call_args_list]
                )

    def test_ambiguous_history_still_limits_the_survey(self):
        job = self.folder / uuid.uuid4().hex
        job.mkdir()
        target = self.root.parent / "outside"
        target.touch()
        for name in ("owner", "match.json", "result.json", "cancel"):
            with self.subTest(name=name):
                marker = job / name
                if name in ("owner", "match.json"):
                    marker.touch()  # Launch evidence without a grant.
                else:
                    marker.hardlink_to(target)
                self.expect(limited=True)
                marker.unlink()
                self.expect()
        (job / "result.json").touch()
        alias = self.folder / uuid.uuid4().hex
        _winapi.CreateJunction(str(job), str(alias))
        self.expect(limited=True)

    def test_survey_observes_live_and_recent_leases_without_locking_or_writing(self):
        mine, mine_owner = self.held("here")
        recent, recent_owner = self.held("here")
        (recent / "match.json").unlink()
        selected = sy.preflight(self.call, None, None)
        owners = {job / "owner" for job in (self.job, mine, recent)}

        def observe():
            with (
                patch.object(
                    Path, "open", autospec=True, side_effect=Path.open
                ) as files,
                patch.object(msvcrt, "locking", wraps=msvcrt.locking) as lock,
                patch.object(
                    queue_windows, "_open", wraps=queue_windows._open
                ) as opened,
            ):
                view = duplicates.survey(
                    self.folder, "here", selected, self.policy, for_run=True
                )
            lock.assert_not_called()
            self.assertFalse(any(args[0] in owners for args, _ in files.call_args_list))
            observed = set()
            for args, _ in opened.call_args_list:
                path = Path(args[0])
                if path in owners:
                    # GENERIC_READ, share all, OPEN_EXISTING, OPEN_REPARSE_POINT.
                    self.assertEqual(
                        args[1:], (0x80000000, 7, None, 3, 0x00200000, None)
                    )
                    observed.add(path)
            self.assertEqual(observed, owners)
            return view

        active = duplicates.Advisory(
            duplicates.Hints([mine.name], [recent.name]), 1, False
        )
        self.assertEqual(observe(), active)
        for stream in (self.owner, mine_owner, recent_owner):
            stream.close()
        stale = duplicates.Advisory(duplicates.Hints([], []), 0, True)
        self.assertEqual(observe(), stale)
        for path in owners:
            stream = self.enterContext(path.open("r+b"))
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        self.assertEqual(observe(), active)

    def test_nonempty_locked_owner_cannot_back_a_recent_approval(self):
        recent, owner = self.held("here")
        (recent / "match.json").unlink()
        owner.close()
        path = recent / "owner"
        path.write_bytes(b"x")
        with path.open("r+b") as stream:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            selected = sy.preflight(self.call, None, None)
            view = duplicates.survey(
                self.folder, "here", selected, self.policy, for_run=True
            )
            self.assertEqual(view.hints.recent, [])
            self.assertTrue(view.limited)

    def test_read_error_or_release_during_sampling_cannot_confirm_a_lease(self):
        def denied(*args):
            ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED, not a byte lock.
            return False

        with patch.object(queue_windows, "_read_file", side_effect=denied) as read:
            self.expect("unknown", other=0, limited=True)
            read.assert_called_once()
        self.expect()
        fingerprint = inputs.fingerprint

        def release(*args, **kwargs):
            sample = fingerprint(*args, **kwargs)
            self.owner.close()
            return sample

        with patch.object(inputs, "fingerprint", side_effect=release) as scan:
            self.expect("unknown", other=0, limited=True)
            scan.assert_called_once()
        self.assertFalse(queue_windows.lease_held(self.job / "owner"))

    def test_denied_metadata_or_input_never_read(self):
        opened = []
        original = Path.open

        def watch(path, *args, **kwargs):
            opened.append(path)
            return original(path, *args, **kwargs)

        for denied in (
            self.folder.parent,
            self.folder,
            self.job,
            self.job / "session.json",
            self.job / "grant.json",
            self.job / "match.json",
            self.job / "owner",
            self.job / "result.json",
            self.job / "cancel",
            self.source.parent,
            self.source,
        ):
            with self.subTest(denied=denied):
                opened.clear()
                self.policy.check_read = lambda path: path == denied
                reader = queue_windows.read
                with (
                    patch.object(Path, "open", watch),
                    patch.object(queue_windows, "read", wraps=reader) as read,
                    patch.object(
                        queue_windows, "_open", wraps=queue_windows._open
                    ) as native,
                ):
                    self.expect("unknown", other=0, limited=True)
                    self.assertNotIn(denied, opened)
                    self.assertNotIn(
                        denied, [Path(a[0]) for a, _ in native.call_args_list]
                    )
                    self.assertFalse(
                        any(args == (denied,) for args, _ in read.call_args_list)
                    )
        self.policy.check_read = lambda path: None
        self.expect()
        self.assertTrue(runner.lease_held(self.job))

    def test_no_links_out_of_approved_scope(self):
        for target in (self.job / "match.json", self.source):
            with self.subTest(target=target):
                alias = self.root.parent / "private-link"
                alias.hardlink_to(target)
                try:
                    self.expect("unknown", other=0, limited=True)
                finally:
                    alias.unlink()
                self.expect()
        redirect = self.root.parent / "other-data"
        _winapi.CreateJunction(str(self.folder.parent), str(redirect))
        with (
            patch.object(self.call.services, "data_dir", redirect),
            patch.object(queue_windows, "read", wraps=queue_windows.read) as read,
        ):
            self.expect("unknown", other=0, limited=True)
            read.assert_not_called()
        self.expect()

    def test_advisory_rejects_redirected_single_project_before_sampling(self):
        redirect = self.root.parent / "alias"
        _winapi.CreateJunction(str(self.root), str(redirect))
        with (
            patch.dict(self.settings, project=str(redirect)),
            patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan,
        ):
            self.assertTrue(sy.switchyard_check(self.call)["ready"])
            self.assertIn("error", sy.switchyard_duplicates(self.call))
            scan.assert_not_called()
        self.expect()

    def test_policy_applies_to_recipe_reads_before_preflight(self):
        # Inert prerequisites in the generated test project, never executed.
        node = self.root / "node.exe"
        node.touch()
        package = self.root / "package.json"
        package.write_text('{"scripts":{"test":"private text"}}')
        cli = self.root / "node_modules/npm/bin/npm-cli.js"
        cli.parent.mkdir(parents=True)
        cli.touch()
        self.call.services.redaction = SimpleNamespace(redact=lambda value: value)
        self.settings.update(node_executable=str(node), recipe="npm-test")
        for denied in (package, cli):
            opened = []
            original = Path.open

            def watch(path, *args, **kwargs):
                opened.append(path)
                return original(path, *args, **kwargs)

            with self.subTest(denied=denied), patch.object(Path, "open", watch):
                self.policy.check_read = lambda path: path == denied
                reply = sy.switchyard_duplicates(self.call)
                self.assertNotIn(denied, opened)
                self.assertIn("error", reply)
                self.assertNotIn("private", str(reply))
                self.policy.check_read = lambda path: None
                self.assertEqual(
                    sy.switchyard_duplicates(self.call)["status"], "no_match_observed"
                )

    def test_only_unchanged_bound_owner_and_launch_can_match(self):
        another, _ = self.held("here")
        (another / "result.json").touch()  # Settled control, not a pending stop.
        session = self.job / "session.json"
        record = runner.read_metadata(session)
        grant = self.job / "grant.json"
        marker = self.job / "match.json"
        for path, replacement in (
            (session, dict(record, session="here")),
            (session, dict(record, key=["private"])),
            (session, dict(record, recipe="playwright")),
            (session, {"session": None}),
            (grant, None),
            (marker, None),
            (marker, {"start_fingerprint": "bad"}),
            (marker, runner.read_metadata(another / "match.json")),
            (grant, runner.read_metadata(another / "grant.json")),
        ):
            with self.subTest(path=path.name, replacement=replacement):
                saved = path.read_bytes()
                try:
                    if replacement is None:
                        path.unlink()
                    else:
                        runner.publish(path, replacement)
                    reply = sy.switchyard_duplicates(self.call)
                    self.assertEqual((reply["this_chat"], reply["other_chats"]), (0, 0))
                    self.assertNotEqual(reply["status"], "possible")
                finally:
                    path.write_bytes(saved)
                self.expect()
        self.owner.close()
        self.expect("unknown", other=0, limited=True)
        self.assertFalse(runner.lease_held(self.job))

    def test_selection_and_lease_rechecked_after_scan(self):
        entry = dict(name="api", path=str(self.root), recipes=["unittest"])
        self.settings["projects"] = [entry]
        args = dict(project="api", recipe="unittest")
        fingerprint = inputs.fingerprint
        for change in (
            "withdraw",
            "timeout",
            "replace",
            "interrupt",
            "owner",
            "finish",
            "stop",
        ):
            with self.subTest(change=change):
                flag = self.job / ("cancel" if change == "stop" else "result.json")

                def scan(*args, **kwargs):
                    sample = fingerprint(*args, **kwargs)
                    if change == "withdraw":
                        self.settings["projects"] = []
                    elif change == "timeout":
                        self.settings["timeout_seconds"] += 1
                    elif change == "replace":
                        self.source.parent.rename(self.root / "saved")
                        shutil.copytree(self.root / "saved", self.source.parent)
                    elif change == "interrupt":
                        self.call.interrupted = True
                    elif change == "owner":
                        self.call.session_id = "private peer"
                    else:
                        flag.touch()
                    return sample

                with (
                    patch.dict(self.settings),
                    patch.object(self.call, "interrupted", False),
                    patch.object(self.call, "session_id", "here"),
                    patch.object(inputs, "fingerprint", side_effect=scan) as observed,
                ):
                    reply = sy.switchyard_duplicates(self.call, **args)
                    observed.assert_called_once()
                    if change in ("stop", "finish"):
                        self.assertEqual(
                            reply["status"],
                            "unknown" if change == "stop" else "no_match_observed",
                        )
                        self.assertEqual(reply["limited"], change == "stop")
                        self.assertEqual(
                            (reply["this_chat"], reply["other_chats"]), (0, 0)
                        )
                        flag.unlink()
                    else:
                        self.assertEqual(set(reply), {"error"})
                    if change == "replace":
                        shutil.rmtree(self.source.parent)
                        (self.root / "saved").rename(self.source.parent)
                retry = sy.switchyard_duplicates(self.call, **args)
                self.assertEqual(retry["other_chats"], 1)

    def test_replacement_lease_or_job_files_cannot_confirm_an_earlier_read(self):
        fingerprint = inputs.fingerprint
        for name in ("grant.json", "session.json", "match.json", "owner"):
            with self.subTest(name=name):

                def replace(*args, **kwargs):
                    sample = fingerprint(*args, **kwargs)
                    path = self.job / name
                    if name == "owner":
                        self.owner.close()
                        path.rename(self.job / "old-owner")
                        self.owner = self.enterContext(path.open("x+b"))
                        msvcrt.locking(self.owner.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        runner.publish(path, runner.read_metadata(path))
                    return sample

                with patch.object(inputs, "fingerprint", side_effect=replace):
                    self.expect("unknown", other=0, limited=True)
                self.expect()

    def test_one_sample_only_for_matching_settings_and_live_evidence(self):
        self.held("here")
        self.held("another peer")
        other = self.root.parent / "same bytes"
        shutil.copytree(self.root, other)
        with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
            with patch.dict(self.settings, project=str(other)):
                self.expect("no_match_observed", other=0)
            with patch.dict(self.settings, timeout_seconds=31):
                self.expect("no_match_observed", other=0)
            self.assertTrue(sy.switchyard_check(self.call)["ready"])
            scan.assert_not_called()
            self.expect(this=1, other=2)
            scan.assert_called_once()
        self.source.write_text("# modified\n")
        self.expect("no_match_observed", other=0)
        with patch.object(inputs, "fingerprint", return_value=None):
            self.expect("unknown", other=0, limited=True)
        self.source.write_text("# private source\n")
        (self.job / "match.json").unlink()
        self.expect(this=1, other=1, limited=True)

    def test_recent_approvals_and_ids_never_cross_chats_or_displace_own_hints(self):
        mine, _ = self.held("here")
        pending = self.folder / uuid.uuid4().hex
        pending.mkdir()
        runner.publish(pending / "session.json", {"session": "here"})
        runner.authorize(pending, self.root, 30)
        selected = sy.preflight(self.call, None, None)

        def approval(chat):
            return duplicates.survey(
                self.folder, chat, selected, self.policy, for_run=True
            )

        with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
            view = approval("here")
            scan.assert_called_once()
            self.assertEqual(view.other_chats, 1)
            self.assertEqual(view.hints, ([mine.name], [pending.name]))
        with patch.object(duplicates, "_MAX_ENTRIES", 0):
            self.expect("unknown", other=0, limited=True)
            self.assertEqual(approval("here").hints, ([mine.name], [pending.name]))

        (mine / "cancel").touch()
        (self.job / "result.json").touch()
        with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
            foreign = approval("private peer")
            self.assertFalse(foreign.other_chats)
            self.assertEqual(foreign.hints, ([], []))
            self.expect("unknown", other=0, limited=True)
            self.assertEqual(approval("here").hints, ([], [pending.name]))
            scan.assert_not_called()

    def test_refusals_and_storage_failures_are_private(self):
        def fail(*args):
            raise ValueError("private path and configuration")

        for field, value in (
            ("session_id", ""),
            ("session_id", " "),
            ("interrupted", True),
        ):
            with patch.object(self.call, field, value):
                reply = sy.switchyard_duplicates(self.call)
                self.assertEqual(reply, {"error": "No active session"})
        with (
            patch.dict(self.call.services.host_settings, {"terminal.backend": "ssh"}),
            patch.object(queue_windows, "read") as read,
        ):
            self.assertIn("error", sy.switchyard_duplicates(self.call))
            read.assert_not_called()
        for field, value in (
            ("policy", SimpleNamespace(check_read=fail)),
            ("settings", SimpleNamespace(get=fail)),
        ):
            with patch.object(self.call.services, field, value):
                reply = sy.switchyard_duplicates(self.call)
                self.assertEqual(set(reply), {"error"})
                self.assertNotIn("private", str(reply))
        with patch.object(queue_windows, "read", side_effect=fail):
            self.expect("unknown", other=0, limited=True)
        self.expect()
