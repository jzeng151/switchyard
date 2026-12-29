"""Direct-run history fixtures. No supervisor, approval hook or queue."""

import _winapi
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from switchyard import inputs, queue_windows, runner


class Evidence(unittest.TestCase):
    def setUp(self):
        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=scratch)))
        self.folder = base / "profile/jobs"
        self.root = base / "private checkout"
        self.source = self.root / "tests/test_case.py"
        self.source.parent.mkdir(parents=True)
        self.source.write_text("# original\n")
        self.now = time.time()
        self.policy = SimpleNamespace(check_read=lambda _: None)
        self.plan = runner.resolve(self.root)
        self.selected = self.root, 30, self.plan, runner.worktree_identity(self.root)
        self.sample = inputs.fingerprint(self.root, self.plan.name)

    def job(
        self, *, offset=100, startup=1.5, elapsed=2.25, session="mine", project=None
    ):
        job = self.folder / uuid.uuid4().hex
        job.mkdir(parents=True)
        runner.publish(
            job / "session.json",
            dict(
                session=session, key="private", project=project, recipe=self.plan.name
            ),
        )
        issued = self.now - offset
        started = issued + startup
        runner.publish(
            job / "grant.json",
            dict(
                command=runner.command(job, self.root, 30, self.plan),
                evidence=self.plan.evidence,
                identity=self.selected[3],
                approval_fingerprint=self.sample,
                issued=issued,
            ),
        )
        runner.publish(
            job / "result.json",
            dict(
                state="succeeded",
                recipe=self.plan.name,
                tree_empty=True,
                leftovers_ended=False,
                output_complete=True,
                exit_code=0,
                start_fingerprint=self.sample,
                end_fingerprint=self.sample,
                inputs_before_launch="unchanged",
                inputs="unchanged",
                stdout="private log",
                metrics=dict(
                    started_at_unix_s=started,
                    finished_at_unix_s=started + elapsed,
                    elapsed_seconds=elapsed,
                ),
            ),
        )
        return job

    def collect(self, project=None, *, stopped=lambda: False):
        from switchyard.timing_evidence import collect

        with patch.object(time, "time", return_value=self.now):
            return collect(
                self.folder,
                "mine",
                project,
                self.selected,
                self.policy,
                stopped=stopped,
            )

    def test_only_owned_matching_grants_open_results_and_sample_once(self):
        self.assertEqual(self.collect(), ([], False))
        self.assertFalse(self.folder.exists())
        foreign = self.job(session="other")
        alias = self.job(project="other")
        moved = self.job()
        moved.rename(self.folder / uuid.uuid4().hex)
        self.job(offset=31 * 86400)
        denied = self.job()
        (denied / "grant.json").unlink()
        (denied / "result.json").unlink()
        (self.job() / "result.json").unlink()
        with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
            self.assertEqual(self.collect(), ([], False))
            scan.assert_not_called()
        first, second = self.job(), self.job(offset=200, startup=0, elapsed=3)
        with (
            patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan,
            patch.object(queue_windows, "read", wraps=queue_windows.read) as read,
        ):
            rows, limited = self.collect()
            self.assertFalse(limited)
            self.assertCountEqual(rows, [(1.5, 2.25), (0, 3)])
            scan.assert_called_once()
            self.assertIsInstance(
                scan.call_args.kwargs["advisory"], inputs.AdvisoryScan
            )
            paths = [args[0] for args, _ in read.call_args_list]
            self.assertNotIn(foreign / "grant.json", paths)
            self.assertNotIn(alias / "grant.json", paths)
            self.assertCountEqual(
                [p.parent for p in paths if p.name == "result.json"], [first, second]
            )
        self.assertEqual(self.collect(project="other"), ([(1.5, 2.25)], False))
        self.source.write_text("# changed\n")
        self.assertEqual(self.collect(), ([], False))

    def test_missing_grant_is_not_a_denial_if_execution_evidence_survives(self):
        job = self.job()
        grant = job / "grant.json"
        data = grant.read_bytes()
        grant.unlink()
        for name in (
            "result.json",
            "live.json",
            "owner",
            "match.json",
            "cleanup_unverified",
        ):
            path = job / name
            path.touch()
            with (
                self.subTest(name=name),
                patch.object(queue_windows, "read", wraps=queue_windows.read) as read,
            ):
                self.assertEqual(self.collect(), ([], True))
                self.assertNotIn(path, [a[0] for a, _ in read.call_args_list])
            path.unlink()
            self.assertEqual(self.collect(), ([], False))
        grant.write_bytes(data)
        self.assertEqual(self.collect(), ([], False))

    def test_missing_result_distinguishes_a_live_lease_from_an_abandoned_claim(self):
        import msvcrt

        job = self.job()
        result = job / "result.json"
        saved = result.read_bytes()
        result.unlink()
        self.assertEqual(self.collect(), ([], False))
        with (job / "owner").open("x+b") as owner:
            msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertEqual(self.collect(), ([], False))
        self.assertEqual(self.collect(), ([], True))
        (job / "owner").unlink()
        (job / "live.json").touch()
        self.assertEqual(self.collect(), ([], True))
        result.write_bytes(saved)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_legacy_single_project_is_not_a_registry_record(self):
        job = self.job()
        meta = job / "session.json"
        old = runner.read_metadata(meta)
        del old["project"]
        runner.publish(meta, old)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))
        self.assertEqual(self.collect(project="web"), ([], False))
        grant = job / "grant.json"
        runner.publish(
            grant, dict(runner.read_metadata(grant), issued=self.now - 31 * 86400)
        )
        self.assertEqual(self.collect(), ([], False))
        grant.unlink()
        (job / "result.json").unlink()
        self.assertEqual(self.collect(), ([], False))

    def test_before_recipe_labels_denials_and_old_grants_are_not_samples(self):
        job = self.job()
        meta = job / "session.json"
        runner.publish(meta, {"session": "mine", "key": "private"})
        path = job / "grant.json"
        old = runner.read_metadata(path)
        del old["approval_fingerprint"]
        runner.publish(path, old)
        with patch.object(queue_windows, "read", wraps=queue_windows.read) as read:
            self.assertEqual(self.collect(), ([], True))
            self.assertEqual(self.collect(project="web"), ([], False))
            self.assertNotIn(
                job / "result.json", [a[0] for a, _ in read.call_args_list]
            )
        runner.publish(path, dict(old, issued=self.now - 31 * 86400))
        self.assertEqual(self.collect(), ([], False))
        path.unlink()
        self.assertEqual(self.collect(), ([], True))
        (job / "result.json").unlink()
        self.assertEqual(self.collect(), ([], False))
        self.assertEqual(self.collect(project="web"), ([], False))

    def test_lease_probe_spends_one_read_and_one_byte(self):
        import msvcrt
        from switchyard import timing_evidence

        job = self.job()
        (job / "result.json").unlink()
        data = sum(p.stat().st_size + 1 for p in job.iterdir())
        with (job / "owner").open("x+b") as owner:
            msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            for key, used in (("_MAX_READS", 2), ("_MAX_BYTES", data)):
                with (
                    self.subTest(key=key),
                    patch.object(
                        queue_windows, "lease_held", wraps=queue_windows.lease_held
                    ) as probe,
                ):
                    with patch.object(timing_evidence, key, used):
                        self.assertEqual(self.collect(), ([], True))
                        probe.assert_not_called()
                    with patch.object(timing_evidence, key, used + 1):
                        self.assertEqual(self.collect(), ([], False))
                        probe.assert_called_once_with(job / "owner")

    def test_never_started_submissions_do_not_exhaust_the_record_budget(self):
        from switchyard import timing_evidence

        for i in range(10):
            job = self.job()
            (job / "result.json").unlink()
            if i % 2:
                (job / "grant.json").unlink()
        self.job()
        with patch.object(timing_evidence, "_MAX_READS", 4):
            self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_only_final_success_with_consistent_input_and_cleanup_evidence(self):
        job = self.job()
        path = job / "result.json"
        result = runner.read_metadata(path)
        other = "f" * 64
        for patch_fields, limited in (
            ({"state": "failed", "exit_code": 1}, False),
            ({"state": "cancelled", "exit_code": None}, False),
            ({"state": "timed_out", "exit_code": 124}, False),
            ({"state": "approval_changed", "metrics": None}, False),
            ({"state": "startup_failed", "metrics": None}, False),
            ({"state": "cleanup_unverified"}, True),
            ({"state": "unknown"}, True),
            ({"recipe": "npm-test"}, True),
            ({"tree_empty": 1}, True),
            ({"tree_empty": False}, True),
            ({"leftovers_ended": True}, True),
            ({"leftovers_ended": 0}, True),
            ({"output_complete": 1}, True),
            ({"output_complete": False}, True),
            ({"exit_code": False}, True),
            ({"exit_code": 0.0}, True),
            ({"exit_code": 3}, True),
            ({"metrics": None}, True),
            ({"end_fingerprint": None}, True),
            ({"end_fingerprint": other}, True),
            ({"start_fingerprint": other}, True),
            ({"end_fingerprint": other, "inputs": "changed"}, False),
            ({"inputs_before_launch": "unknown"}, True),
        ):
            with (
                self.subTest(changes=patch_fields),
                patch.object(inputs, "fingerprint") as scan,
            ):
                runner.publish(path, {**result, **patch_fields})
                self.assertEqual(self.collect(), ([], limited))
                scan.assert_not_called()
        for field in (
            "metrics",
            "end_fingerprint",
            "start_fingerprint",
            "leftovers_ended",
        ):
            with self.subTest(missing=field):
                runner.publish(path, {k: v for k, v in result.items() if k != field})
                self.assertEqual(self.collect(), ([], True))
        runner.publish(path, result)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_clock_and_age_boundaries_and_copied_intervals(self):
        job = self.job(offset=30 * 86400, startup=60)
        path = job / "result.json"
        result = runner.read_metadata(path)
        metrics = result["metrics"]
        grant_path = job / "grant.json"
        grant = runner.read_metadata(grant_path)
        self.assertEqual(self.collect(), ([(60, 2.25)], False))
        for issued in (True, 0, -1, self.now + 1, metrics["started_at_unix_s"] + 1):
            with self.subTest(issued=issued):
                runner.publish(grant_path, dict(grant, issued=issued))
                self.assertEqual(self.collect(), ([], True))
        runner.publish(grant_path, grant)
        start = metrics["started_at_unix_s"]
        for changes in (
            {"elapsed_seconds": 0},
            {"elapsed_seconds": True},
            {"elapsed_seconds": 2.501},
            {"elapsed_seconds": float("inf")},
            {"elapsed_seconds": float("nan")},
            {"elapsed_seconds": 10**500},
            {"started_at_unix_s": True},
            {"started_at_unix_s": start + 0.01},
            {"finished_at_unix_s": self.now + 1},
            {"finished_at_unix_s": start, "elapsed_seconds": 0.01},
            {"finished_at_unix_s": None},
        ):
            with self.subTest(changes=changes):
                runner.publish(path, dict(result, metrics={**metrics, **changes}))
                self.assertEqual(self.collect(), ([], True))
        runner.publish(path, dict(result, metrics=dict(metrics, elapsed_seconds=2.5)))
        self.assertEqual(self.collect(), ([(60, 2.5)], False))
        runner.publish(path, result)
        self.job(offset=100, startup=60)
        self.assertEqual(self.collect(), ([(60, 2.25)] * 2, False))
        self.job(offset=100, startup=60)
        self.assertEqual(self.collect(), ([(60, 2.25)] * 2, True))

    def test_private_tails_have_separate_bounded_reads_and_no_cached_results(self):
        path = self.job() / "result.json"
        result = runner.read_metadata(path)
        size = 2 * 1024 * 1024
        result["stdout"] += "z" * (size - path.stat().st_size)
        runner.publish(path, result)
        self.assertEqual(path.stat().st_size, size)
        with self.assertRaises(ValueError):
            queue_windows.read(path)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))
        result["stdout"] += "z"
        runner.publish(path, result)
        self.assertEqual(self.collect(), ([], True))
        result["stdout"] = "private"
        runner.publish(path, result)
        raw = path.read_bytes()
        path.write_bytes(b'{"state": "failed", ' + raw[1:])
        self.assertEqual(self.collect(), ([], True))
        path.write_bytes(raw)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_scan_budget_reports_partial_without_overreading(self):
        from switchyard import timing_evidence

        jobs = [self.job(offset=offset) for offset in (100, 200, 300)]
        bytes_per_job = sum(p.stat().st_size for p in jobs[0].iterdir())
        for name, value in (
            ("_MAX_ENTRIES", 1),
            ("_MAX_READS", 5),
            ("_MAX_BYTES", bytes_per_job + 512),
        ):
            with (
                self.subTest(limit=name),
                patch.object(timing_evidence, name, value, create=True),
                patch.object(queue_windows, "read", wraps=queue_windows.read) as read,
            ):
                self.assertEqual(self.collect(), ([(1.5, 2.25)], True))
                paths = [args[0] for args, _ in read.call_args_list]
                self.assertEqual(sum(p.name == "result.json" for p in paths), 1)
                if name == "_MAX_READS":
                    self.assertLessEqual(len(paths), value)
                if name == "_MAX_BYTES":
                    self.assertLessEqual(sum(p.stat().st_size for p in paths), value)
        self.assertEqual(self.collect(), ([(1.5, 2.25)] * 3, False))

    def test_policy_and_link_faults_are_private_and_recover(self):
        job = self.job()
        files = [job / name for name in ("session.json", "grant.json", "result.json")]
        for denied in (
            self.folder.parent,
            self.folder,
            job,
            *files,
            self.root,
            self.source.parent,
            self.source,
        ):
            with (
                self.subTest(denied=denied),
                patch.object(self.policy, "check_read", lambda p: p == denied),
                patch.object(
                    queue_windows, "_open_reader", wraps=queue_windows._open_reader
                ) as reader,
            ):
                self.assertEqual(self.collect(), ([], True))
                self.assertNotIn(denied, [args[0] for args, _ in reader.call_args_list])
        for target in (*files, self.source):
            with self.subTest(link=target):
                link = self.folder.parent / "linked"
                link.hardlink_to(target)
                try:
                    self.assertEqual(self.collect(), ([], True))
                finally:
                    link.unlink()
                self.assertEqual(self.collect(), ([(1.5, 2.25)], False))
        redirect = self.folder / uuid.uuid4().hex
        _winapi.CreateJunction(str(job), str(redirect))
        try:
            with patch.object(queue_windows, "read", wraps=queue_windows.read) as read:
                self.assertEqual(self.collect(), ([(1.5, 2.25)], True))
                self.assertFalse(
                    any(args[0].parent == redirect for args, _ in read.call_args_list)
                )
        finally:
            redirect.rmdir()
        for fault in (RuntimeError, FileNotFoundError):
            with (
                self.subTest(fault=fault),
                patch.object(self.policy, "check_read", side_effect=fault("PRIVATE")),
            ):
                self.assertEqual(self.collect(), ([], True))
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_replacements_during_input_scan_discard_the_sample(self):
        job = self.job()
        fingerprint = inputs.fingerprint
        for name in ("grant.json", "session.json", "result.json", "tests"):

            def replace(*args, **kwargs):
                current = fingerprint(*args, **kwargs)
                if name == "tests":
                    self.source.parent.rename(self.root / "old")
                    self.source.parent.mkdir()
                else:
                    path = job / name
                    runner.publish(path, runner.read_metadata(path))
                return current

            with self.subTest(file=name), patch.object(inputs, "fingerprint", replace):
                self.assertEqual(self.collect(), ([], True))
            if name == "tests":
                self.source.parent.rmdir()
                (self.root / "old").rename(self.source.parent)
            self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_drift_before_private_read_never_opens_result(self):
        job = self.job()
        result = job / "result.json"
        for change in ("session.json", "grant.json", "interrupted"):
            interrupted = False
            original = queue_windows.read
            reads = []

            def observe(path, **kwargs):
                nonlocal interrupted
                data = original(path, **kwargs)
                reads.append(path)
                if path.name == "grant.json":
                    if change == "interrupted":
                        interrupted = True
                    else:
                        target = job / change
                        runner.publish(target, runner.read_metadata(target))
                return data

            with (
                self.subTest(change=change),
                patch.object(queue_windows, "read", observe),
            ):
                self.assertEqual(self.collect(stopped=lambda: interrupted), ([], True))
                self.assertNotIn(result, reads)
            self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_invalid_metadata_is_not_a_different_selection_or_authority_to_read(self):
        job = self.job()
        owner = job / "session.json"
        grant = job / "grant.json"
        for path, fields in (
            (owner, {"session": None}),
            (owner, {"key": []}),
            (owner, {"project": False}),
            (owner, {"recipe": 1}),
            (grant, {"command": None}),
            (grant, {"identity": [[True, 1], [1, 2]]}),
            (grant, {"evidence": 0}),
            (grant, {"approval_fingerprint": "bad"}),
        ):
            before = runner.read_metadata(path)
            runner.publish(path, {**before, **fields})
            with (
                self.subTest(fields=fields),
                patch.object(queue_windows, "read", wraps=queue_windows.read) as read,
            ):
                self.assertEqual(self.collect(), ([], True))
                self.assertNotIn(
                    job / "result.json", [a[0] for a, _ in read.call_args_list]
                )
            runner.publish(path, before)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))
        owner.unlink()
        self.assertEqual(self.collect(), ([], True))
        grant.unlink()
        self.assertEqual(self.collect(), ([], True))
        (job / "result.json").unlink()
        self.assertEqual(self.collect(), ([], False))

    def test_other_commands_identity_timeout_and_old_grants_stop_before_results(self):
        job = self.job()
        path = job / "grant.json"
        grant = runner.read_metadata(path)
        command = grant["command"]
        for fields in (
            {"command": ["other", *command[1:]]},
            {"command": command[:6] + ["31"] + command[7:]},
            {"identity": [[1, 2], [3, 4]]},
            {"issued": self.now - 30 * 86400 - 1},
        ):
            runner.publish(path, {**grant, **fields})
            with (
                self.subTest(fields=fields),
                patch.object(inputs, "fingerprint") as scan,
                patch.object(
                    self.policy, "check_read", lambda p: p.name == "result.json"
                ),
            ):
                self.assertEqual(self.collect(), ([], False))
                scan.assert_not_called()
        runner.publish(path, grant)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

    def test_only_trusted_node_plan_and_policy_checked_inputs_count(self):
        node = self.root.parent / "node.exe"
        cli = self.root / "node_modules/vitest/vitest.mjs"
        manifest = self.root / "package.json"
        cli.parent.mkdir(parents=True)
        node.touch()
        cli.write_text("// original")
        manifest.write_text("{}")
        self.plan = runner.resolve(self.root, "vitest", node)
        self.selected = (
            self.root,
            30,
            self.plan,
            runner.worktree_identity(self.root, "vitest"),
        )
        self.sample = inputs.fingerprint(self.root, "vitest")
        job = self.job(project="web")
        for denied in (node, cli, manifest):
            with (
                self.subTest(denied=denied),
                patch.object(self.policy, "check_read", lambda p: p == denied),
            ):
                self.assertEqual(self.collect("web"), ([], True))
        self.assertEqual(self.collect("web"), ([(1.5, 2.25)], False))
        cli.write_text("// another version")
        plan = runner.resolve(self.root, "vitest", node)
        self.selected = self.root, 30, plan, self.selected[3]
        with patch.object(queue_windows, "read", wraps=queue_windows.read) as read:
            self.assertEqual(self.collect("web"), ([], False))
            self.assertNotIn(
                job / "result.json", [args[0] for args, _ in read.call_args_list]
            )

    def test_ignore_other_projects_before_grant_access_and_recheck_before_read(self):
        other = self.job(project="elsewhere")
        job = self.job()
        owner = job / "session.json"
        initial = runner.read_metadata(owner)
        self.policy.check_read = lambda path: path == other / "grant.json"
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))

        def change_owner(path):
            if path == job / "result.json":
                runner.publish(owner, dict(initial, session="another chat"))
            return None

        with (
            patch.object(self.policy, "check_read", change_owner),
            patch.object(queue_windows, "read", wraps=queue_windows.read) as read,
        ):
            self.assertEqual(self.collect(), ([], True))
            self.assertNotIn(
                job / "result.json", [a[0] for a, _ in read.call_args_list]
            )
        self.assertEqual(self.collect(), ([], False))
        runner.publish(owner, initial)
        self.assertEqual(self.collect(), ([(1.5, 2.25)], False))
