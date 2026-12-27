"""Windows queue fixtures only. Never use the machine's queue or project roots."""

import json
import msvcrt
import os
import sys
import tempfile
import threading
import time
import unittest
import _winapi
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import switchyard as sy
from switchyard import queue_windows


class Observation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = self.root / "heavy-queue"
        self.queue.mkdir()
        self.enterContext(
            patch.dict(os.environ, LOCALAPPDATA=str(self.root), HEAVY_QUEUE_DIR="")
        )
        self.services = SimpleNamespace(
            host_settings={"terminal.backend": "local"},
            settings={},
            policy=SimpleNamespace(check_read=lambda path: None),
        )
        self.call = SimpleNamespace(
            session_id="private-session", interrupted=False, services=self.services
        )
        self.stamp = time.time_ns()

    def ticket(self, repo="C:/private-repo/.git", **fields):
        self.stamp += 1
        path = self.queue / f"{self.stamp:020}-{os.getpid()}.json"
        record = dict(
            what="private-command --key=SECRET",
            repo=repo,
            lane="private-lane",
            exclusive=False,
            running=0,
            since=time.time() - 90,
            timeout=1200,
        )
        record.update(fields)
        handle = self.enterContext(path.open("x+b", buffering=0))
        handle.write(json.dumps(record).encode())
        return path

    def test_only_registry_can_name_rows_across_sessions(self):
        app = self.root / "private-tool"
        self.services.settings["projects"] = [
            {"path": str(app), "name": "api", "recipes": ["unittest"]}
        ]
        self.ticket((app / ".git").as_posix().lower(), running=time.time() - 33)
        self.ticket("D:/elsewhere/private-tool/.git", what="api", project="api")
        self.ticket("api", session="private-session")
        result = sy.switchyard_workloads(self.call)
        known, other, fake = result["rows"]
        self.assertEqual(known["state"], "running")
        self.assertEqual(known["project"], "api")
        self.assertIn(known["elapsed_seconds"], range(33, 36))
        self.assertIn(other["elapsed_seconds"], range(90, 93))
        self.assertIsNone(other["project"])
        self.assertIsNone(fake["project"])
        self.assertNotRegex(
            str(result), r"private|SECRET|elsewhere|lane|session|pid|command|what"
        )
        self.assertEqual(len({r["id"] for r in result["rows"]}), 3)
        self.call.session_id = "other-chat"
        found = sy.switchyard_workloads(self.call, state="running", project="api")
        self.assertEqual([row["id"] for row in found["rows"]], [known["id"]])
        self.assertEqual(
            sy.switchyard_status(self.call, known["id"]), {"error": "Unknown job"}
        )
        limited = sy.switchyard_workloads(self.call, state="waiting", limit=1)
        self.assertEqual(len(limited["rows"]), 1)
        self.assertTrue(limited["limited"])
        self.services.settings["projects"].append({"name": "private-mistake"})
        self.assertFalse(sy.switchyard_workloads(self.call, project="api")["rows"])
        for args in (
            {"state": "other"},
            {"project": "../private"},
            {"limit": 51},
            {"limit": True},
        ):
            bad = sy.switchyard_workloads(self.call, **args)
            self.assertIn("error", bad)
            self.assertNotIn("private", str(bad))

    def test_alias_matching_does_not_create_repo_conflicts(self):
        app = self.root / "private-tool"
        self.services.settings["projects"] = [
            {"path": str(app), "name": "api", "recipes": ["unittest"]}
        ]
        repo = (app / ".git").as_posix().lower()
        self.ticket(repo, running=time.time() - 30)
        self.ticket(repo.upper())
        self.ticket(repo.replace("/", "\\"))
        self.ticket(repo)
        with patch.dict(os.environ, HEAVY_SETTLE_S="0"):
            result = sy.switchyard_blockers(self.call, project="api")
        self.assertEqual(
            [row["inferred_blocker"] for row in result["rows"]],
            ["resource_sample_unknown", "older_eligible", "repo_conflict"],
        )

    def test_capacity_samples_without_waiting_or_promising_admission(self):
        self.ticket(running=time.time(), exclusive=True)
        with patch.object(time, "sleep", side_effect=AssertionError):
            sample = sy.switchyard_capacity(self.call)
        self.assertEqual((sample["free"], sample["slot_ceiling"]), (3, 4))
        self.assertTrue(sample["advisory"])
        self.assertGreater(sample["available_ram_bytes"], 0)
        self.assertGreater(sample["available_commit_bytes"], 0)
        time.sleep(0.2)
        cpu = sy.switchyard_capacity(self.call)["cpu_percent"]
        self.assertTrue(0 <= cpu <= 100)
        with patch.dict(os.environ, HEAVY_QUEUE_DIR=str(self.root / "absent")):
            unknown = sy.switchyard_capacity(self.call)
        self.assertIsNone(unknown["free"])
        self.assertGreater(unknown["available_ram_bytes"], 0)

    def test_only_capacity_and_dashboard_take_optional_gpu_samples(self):
        gpu = Mock(side_effect=[0.0, 47.36, OSError("PRIVATE-engine"), 100.0])
        module = SimpleNamespace(gpu_percent=gpu)
        with patch.dict(sys.modules, {"switchyard.gpu_windows": module}):
            token = sy.switchyard_overview(self.call)["token"]
            sy.switchyard_workloads(self.call)
            sy.switchyard_blockers(self.call)
            sy.switchyard_wait(self.call, token, 0)
            sy.switchyard_history(self.call)
            gpu.assert_not_called()
            with patch.object(os, "scandir", wraps=os.scandir) as scans:
                capacity = sy.switchyard_capacity(self.call)
                dashboard = sy.shared_workloads(self.call, {"gpu_percent": 99})
            self.assertEqual(scans.call_count, 2)
            self.assertIn("gpu_percent", capacity)
            self.assertEqual(capacity["gpu_percent"], 0.0)
            self.assertEqual(dashboard["gpu_percent"], 47.4)
            self.assertEqual(dashboard["token"], token)
            failed = sy.shared_workloads(self.call, {})
            self.assertIsNone(failed["gpu_percent"])
            self.assertNotIn("PRIVATE", str(failed))
            self.assertGreater(failed["available_ram_bytes"], 0)
            self.assertEqual(sy.switchyard_capacity(self.call)["gpu_percent"], 100.0)
            self.assertEqual(gpu.call_count, 4)

        bad = (None, True, "PRIVATE", float("nan"), float("inf"), -0.01, 100.01)
        for invalid in bad:
            with self.subTest(invalid=invalid):
                module = SimpleNamespace(gpu_percent=Mock(return_value=invalid))
                with patch.dict(sys.modules, {"switchyard.gpu_windows": module}):
                    self.assertIsNone(sy.switchyard_capacity(self.call)["gpu_percent"])
        with patch.dict(sys.modules, {"switchyard.gpu_windows": None}):
            missing = sy.switchyard_capacity(self.call)
            self.assertIsNone(missing["gpu_percent"])
            self.assertEqual(missing["token"], token)
            self.assertGreater(missing["available_commit_bytes"], 0)

    def test_wait_stays_stable_until_the_queue_changes(self):
        self.ticket("a", running=time.time())
        self.ticket("b")
        with patch.dict(os.environ, HEAVY_SETTLE_S="2"):
            token = sy.switchyard_overview(self.call)["token"]
        with patch.dict(os.environ, HEAVY_SETTLE_S="0"):
            start = time.monotonic()
            result = sy.switchyard_wait(self.call, token, timeout_seconds=0.32)
            self.assertEqual(result["outcome"], "timeout")
            self.assertGreaterEqual(time.monotonic() - start, 0.3)
            self.assertEqual(sy.switchyard_capacity(self.call)["token"], token)
        added = threading.Timer(0.1, self.ticket)
        start = time.monotonic()
        added.start()
        try:
            result = sy.switchyard_wait(self.call, token, timeout_seconds=3)
        finally:
            added.join()
        self.assertEqual(result["outcome"], "changed")
        self.assertEqual(result["waiting"], 2)
        self.assertLess(time.monotonic() - start, 2)
        self.assertNotEqual(token, result["token"])
        self.assertEqual(sy.switchyard_wait(self.call, token, 0)["outcome"], "changed")

    def test_wait_discards_late_scans_but_zero_reads_once(self):
        token = sy.switchyard_overview(self.call)["token"]
        read = os.read
        reads = []

        def slow_read(fd, size):
            reads.append(fd)
            clock.return_value += 0.5
            return read(fd, size)

        with (
            patch.object(time, "monotonic", return_value=0) as clock,
            patch.object(time, "sleep", side_effect=AssertionError),
            patch.object(os, "read", slow_read),
        ):
            for count in (1, 2):  # Expire on the final read, then between tickets.
                with self.subTest(count=count):
                    self.ticket()
                    reads.clear()
                    result = sy.switchyard_wait(self.call, token, 0.2)
                    self.assertEqual(len(reads), 1)
                    self.assertEqual(result["outcome"], "timeout")
                    self.assertEqual(result["token"], token)
                    self.assertEqual(result["health"], "unknown")
                    for key in ("busy", "free", "waiting"):
                        self.assertIsNone(result[key])
            reads.clear()
            retry = sy.switchyard_wait(self.call, token, 0)
            self.assertEqual(len(reads), 2)
            self.assertEqual(retry["outcome"], "changed")
            self.assertEqual(retry["waiting"], 2)

    def test_wait_keeps_last_matching_overview_on_late_change(self):
        token = sy.switchyard_overview(self.call)["token"]
        read = os.read

        def add_during_poll(seconds):
            clock.return_value += seconds
            self.ticket()

        def slow_read(fd, size):
            clock.return_value += 1
            return read(fd, size)

        with (
            patch.object(time, "monotonic", return_value=0) as clock,
            patch.object(time, "sleep", add_during_poll),
            patch.object(os, "read", slow_read),
        ):
            result = sy.switchyard_wait(self.call, token, 1)
            self.assertGreater(clock.return_value, 1)
        self.assertEqual(result["outcome"], "timeout")
        self.assertEqual(result["token"], token)
        self.assertEqual(result["health"], "ok")
        self.assertEqual(result["waiting"], 0)
        retry = sy.switchyard_wait(self.call, token, 3)
        self.assertEqual(retry["outcome"], "changed")
        self.assertEqual(retry["waiting"], 1)

    def test_wait_stops_between_ticket_reads_on_interruption(self):
        token = sy.switchyard_overview(self.call)["token"]
        self.ticket()
        self.ticket()
        read = os.read

        def interrupt(fd, size):
            self.call.interrupted = True
            return read(fd, size)

        with patch.object(os, "read", side_effect=interrupt) as reads:
            result = sy.switchyard_wait(self.call, token, 3)
        self.assertIn("error", result)
        self.assertEqual(reads.call_count, 1)

    def test_wait_tracks_state_and_helper_override_not_command_text(self):
        self.ticket("a")
        self.ticket("b")
        alternate = self.root / "other-queue"
        alternate.mkdir()
        path = alternate / f"{self.stamp:020}-{os.getpid()}.json"
        record = dict(
            since=time.time(), running=0, exclusive=False, repo="", what="private"
        )
        path.write_text(json.dumps(record))
        with patch.dict(os.environ, HEAVY_QUEUE_DIR=str(alternate)):
            first = sy.switchyard_overview(self.call)
            self.assertEqual(first["waiting"], 1)
            token = first["token"]
            path.write_text(json.dumps(dict(record, what="changed")))
            self.assertEqual(
                sy.switchyard_wait(self.call, token, 0)["outcome"], "timeout"
            )
            path.write_text(json.dumps(dict(record, running=time.time())))
            current = sy.switchyard_wait(self.call, token, 0)
            self.assertEqual(current["outcome"], "changed")
            self.assertEqual(current["busy"], 1)
            path.rename(alternate / f"{time.time_ns():020}-{os.getpid()}.json")
            self.assertEqual(
                sy.switchyard_wait(self.call, current["token"], 0)["outcome"], "changed"
            )

    def test_wait_is_bounded_and_interruptible(self):
        token = sy.switchyard_overview(self.call)["token"]
        for timeout in (True, -1, 31, float("nan"), float("inf"), "5"):
            self.assertIn("error", sy.switchyard_wait(self.call, token, timeout))
        self.assertIn("error", sy.switchyard_wait(self.call, "not-a-token", 0))
        stop = threading.Timer(0.1, setattr, args=(self.call, "interrupted", True))
        start = time.monotonic()
        stop.start()
        try:
            result = sy.switchyard_wait(self.call, token, 3)
        finally:
            stop.join()
        self.assertIn("error", result)
        self.assertLess(time.monotonic() - start, 2)

    def test_delete_during_read_is_not_blocked_or_reported_as_current(self):
        path = self.queue / f"{self.stamp:020}-{os.getpid()}.json"
        record = dict(since=time.time(), running=0, exclusive=False, repo="")
        path.write_text(json.dumps(record))
        self.assertEqual(sy.switchyard_overview(self.call)["waiting"], 1)
        read = os.read
        deleted = []

        def finish(fd, size):
            data = read(fd, size)
            path.unlink()  # Models the helper releasing the ticket during a read.
            deleted.append(True)
            return data

        with patch.object(os, "read", finish):
            during = sy.switchyard_workloads(self.call)
        self.assertEqual(deleted, [True])
        self.assertIsNone(during["free"])
        self.assertFalse(during["rows"])
        self.assertEqual(sy.switchyard_overview(self.call)["free"], 4)

    def test_no_session_or_exposed_policy_exception(self):
        def fail(path):
            raise RuntimeError("private-policy-denial")

        self.services.policy.check_read = fail
        view = sy.switchyard_overview(self.call)
        self.assertEqual(view["health"], "unknown")
        self.assertNotIn("private", str(view))
        self.call.session_id = ""
        self.assertIn("error", sy.switchyard_overview(self.call))

    def test_short_parent_reads_only_policy_allowed_long_ticket(self):
        ticket = self.ticket().resolve(strict=True)
        root = ticket.parent
        short = Path(_winapi.GetShortPathName(str(root.parent))) / root.name
        if short == root:
            # No 8.3 names on this volume. Simulate just the directory alias;
            # enumeration, policy and the final handle path still use real files.
            short = self.root / "PARENT~1" / root.name
            directory = queue_windows.directory
            self.enterContext(
                patch.object(
                    queue_windows,
                    "directory",
                    lambda path: directory(root if path == short else path),
                )
            )
            self.enterContext(
                patch.object(_winapi, "GetLongPathName", return_value=str(root))
            )
        self.assertNotEqual(short, root)
        self.enterContext(patch.dict(os.environ, HEAVY_QUEUE_DIR=str(short)))
        checks = []
        self.services.policy.check_read = checks.append
        view = sy.switchyard_overview(self.call)
        self.assertEqual((view["health"], view["waiting"]), ("ok", 1))
        self.assertIn(root, checks)
        self.assertIn(ticket, checks)
        for denied in (root, ticket):
            with self.subTest(denied=denied), patch.object(os, "read") as read:
                self.services.policy.check_read = lambda path: path == denied
                self.assertIsNone(sy.switchyard_overview(self.call)["waiting"])
                read.assert_not_called()

    def test_redirects_hardlinks_and_policy_denials_are_not_idle(self):
        outside = self.root / "private-outside"
        outside.mkdir()
        redirect = self.root / "redirect"
        _winapi.CreateJunction(str(outside), str(redirect))
        with patch.dict(os.environ, HEAVY_QUEUE_DIR=str(redirect)):
            self.assertIsNone(sy.switchyard_overview(self.call)["free"])
        path = self.ticket()
        other = outside / "private-data"
        other.hardlink_to(path)
        self.assertIsNone(sy.switchyard_overview(self.call)["free"])
        self.services.policy.check_read = lambda path: "private-policy-denial"
        denied = sy.switchyard_workloads(self.call)
        self.assertNotIn("private", str(denied))
        self.assertEqual(denied["health"], "unknown")
        self.assertIsNone(denied["busy"])

    def test_stale_locked_and_invalid_records_are_not_idle(self):
        path = self.ticket()
        stale = self.queue / f"{1:020}-{os.getpid()}.json"
        stale.write_bytes(path.read_bytes())
        for data in (
            path.read_bytes(),
            b"{",
            b"\xff",
            b"[" * 4000,
            b"{}" + b" " * 16384,
        ):
            stale.write_bytes(data)
            partial = sy.switchyard_workloads(self.call)
            self.assertEqual(partial["health"], "partial")
            self.assertIsNone(partial["free"])
            self.assertEqual(partial["rows"][0]["inferred_blocker"], "unknown")
            self.assertEqual(stale.read_bytes(), data)
        stale.unlink()
        with path.open("r+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertIsNone(sy.switchyard_overview(self.call)["waiting"])
        self.assertEqual(sy.switchyard_overview(self.call)["waiting"], 1)

    def test_scan_is_bounded_and_cannot_follow_a_redirected_ticket(self):
        path = self.queue / f"{self.stamp:020}-{os.getpid()}.json"
        outside = self.root / "outside"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(path))
        checks = []
        self.services.policy.check_read = checks.append
        self.assertIsNone(sy.switchyard_overview(self.call)["free"])
        self.assertNotIn(path, checks)
        path.rmdir()
        for n in range(129):
            (self.queue / str(n)).touch()
        self.assertIsNone(sy.switchyard_overview(self.call)["free"])

    def test_invalid_protocol_and_duplicate_fields_do_not_count_as_work(self):
        path = self.queue / f"{self.stamp:020}-{os.getpid()}.json"
        record = dict(since=time.time(), running=0, exclusive=False, repo="")
        valid = json.dumps(record).encode()
        for invalid in (
            json.dumps(dict(record, since=True)).encode(),
            json.dumps(dict(record, running=float("nan"))).encode(),
            valid.replace(b'"repo": ""', b'"repo":{},"repo":"private"'),
            valid + b" " * 16384,
        ):
            path.write_bytes(invalid)
            # Reject malformed fields before checking the process start time.
            with patch.object(queue_windows, "live", wraps=queue_windows.live) as live:
                self.assertIsNone(sy.switchyard_overview(self.call)["waiting"])
                live.assert_not_called()
        path.write_bytes(valid)
        self.assertEqual(sy.switchyard_overview(self.call)["waiting"], 1)

    def test_non_ascii_decimal_ticket_names_are_not_idle(self):
        path = self.queue / f"{self.stamp:020}-{os.getpid()}.json"
        record = dict(since=time.time(), running=0, exclusive=False, repo="same")
        path.write_text(json.dumps(record))
        for name in ("０" + path.name[1:], path.name.replace("-", "-０")):
            with self.subTest(name=name):
                odd = path.rename(self.queue / name)
                view = sy.switchyard_workloads(self.call)
                odd.rename(path)
                self.assertEqual(view["health"], "partial")
                self.assertIsNone(view["free"])
                self.assertFalse(view["rows"])
                self.assertEqual(sy.switchyard_overview(self.call)["waiting"], 1)

    def test_times_before_owner_start_do_not_create_a_conflict(self):
        path = self.queue / f"{self.stamp:020}-{os.getpid()}.json"
        self.ticket("same")
        now = time.time()
        record = dict(repo="same", exclusive=False, since=now - 90, running=now - 30)
        for running in (0, 2, now - 30):
            with self.subTest(running=running):
                path.write_text(json.dumps(dict(record, since=1, running=running)))
                bad = sy.switchyard_workloads(self.call)
                self.assertEqual(bad["health"], "partial")
                for key in ("busy", "free", "waiting"):
                    self.assertIsNone(bad[key])
                (waiter,) = bad["rows"]
                self.assertEqual(waiter["inferred_blocker"], "unknown")
                path.write_text(json.dumps(record))
                restored = sy.switchyard_workloads(self.call)
                self.assertEqual(restored["health"], "ok")
                self.assertEqual(restored["busy"], 1)
                blocker = restored["rows"][1]["inferred_blocker"]
                self.assertEqual(blocker, "repo_conflict")
        with patch.object(time, "time", return_value=now + 86400):
            later = sy.switchyard_workloads(self.call)
        self.assertEqual(later["health"], "ok")
        self.assertEqual(later["rows"][0]["elapsed_seconds"], 86430)

    def reasons(self):
        result = sy.switchyard_blockers(self.call)
        self.assertNotRegex(str(result), "private|SECRET|position|eta_seconds|lane")
        return [row["inferred_blocker"] for row in result["rows"]]

    @patch.dict(os.environ, HEAVY_SETTLE_S="0")
    def test_checkout_separation_requires_both_private_identities(self):
        self.ticket(
            lane="",
            running=time.time() - 30,
            checkout_root="1:10001",
            checkout_admin="1:10002",
        )
        waiter = self.ticket(lane="")
        legacy = json.loads(waiter.read_bytes())
        isolated = dict(legacy, checkout_root="1:20001", checkout_admin="1:20002")

        def check(record, expected):
            waiter.write_text(json.dumps(record))
            blockers = sy.switchyard_blockers(self.call)
            dashboard = sy.shared_workloads(self.call, {})
            for view in (blockers, dashboard):
                self.assertEqual(view["health"], "ok")
                self.assertNotRegex(str(view), r"checkout|1:[12]000|private|SECRET")
                self.assertEqual(view["rows"][-1]["inferred_blocker"], expected)
            self.assertEqual(blockers["token"], dashboard["token"])
            return blockers["token"]

        before = check(legacy, "repo_conflict")
        after = check(isolated, "resource_sample_unknown")
        self.assertNotEqual(before, after)
        for record in (
            dict(legacy, checkout_root="1:20001"),
            dict(legacy, checkout_admin="1:20002"),
            dict(isolated, checkout_root=""),
            dict(isolated, checkout_admin=""),
            dict(isolated, checkout_root="1:10001"),
            dict(isolated, checkout_admin="1:10002"),
            dict(isolated, lane="named"),
        ):
            with self.subTest(record=record):
                self.assertEqual(check(record, "repo_conflict"), before)
        check(dict(isolated, exclusive=True), "exclusive")
        check(dict(isolated, repo=""), "exclusive")
        self.assertEqual(check(isolated, "resource_sample_unknown"), after)

    @patch.dict(os.environ, HEAVY_SETTLE_S="0")
    def test_malformed_checkout_ids_do_not_prove_isolation(self):
        active = self.ticket(lane="", checkout_root="1:10", running=time.time())
        record = json.loads(active.read_bytes())
        self.ticket(lane="", checkout_root="1:20", checkout_admin="1:21")
        for invalid in (
            None,
            ["1:11"],
            "C:/private-dir",
            "1:11\n",
            "１:11",
            "1:0",
            "01:21",
            "1:021",
            f"{2**64}:11",
            f"1:{2**128}",
        ):
            with self.subTest(invalid=invalid):
                active.write_text(json.dumps(dict(record, checkout_admin=invalid)))
                self.assertEqual(self.reasons(), ["repo_conflict"])
        active.write_text(json.dumps(dict(record, checkout_admin=f"1:{2**80}")))
        self.assertEqual(self.reasons(), ["resource_sample_unknown"])

    @patch.dict(os.environ, HEAVY_SETTLE_S="0")
    def test_isolated_waiters_skip_only_ineligible_nonconflicting_work(self):
        self.ticket(
            lane="", checkout_root="0:1", checkout_admin="0:2", running=time.time()
        )
        # Shared admin blocks the first waiter. Its root holds up the second.
        self.ticket(lane="", checkout_root="0:3", checkout_admin="0:2")
        self.ticket(lane="", checkout_root="0:3", checkout_admin="0:4")
        self.ticket(lane="", checkout_root="1:1", checkout_admin="1:2")
        self.ticket(lane="", checkout_root="2:1", checkout_admin="2:2")
        self.assertEqual(
            self.reasons(),
            [
                "repo_conflict",
                "older_conflict",
                "resource_sample_unknown",
                "older_eligible",
            ],
        )

    def test_order_skips_blocked_waiters_but_never_an_intervening_writer(self):
        self.ticket(lane="first", running=time.time() - 30)
        self.ticket(lane="first")
        self.ticket(lane="")
        self.ticket(lane="second")
        self.ticket("other")
        self.ticket("third")
        with patch.dict(os.environ, HEAVY_SETTLE_S="8"):
            self.assertEqual(
                self.reasons(),
                [
                    "repo_conflict",
                    "repo_conflict",
                    "older_conflict",
                    "resource_sample_unknown",
                    "older_eligible",
                ],
            )
        with patch.dict(os.environ, HEAVY_SETTLE_S="120"):
            self.assertEqual(self.reasons()[-2], "settling")
        self.ticket("new", running=time.time())
        self.ticket("newer", running=time.time())
        self.ticket("newest", running=time.time())
        self.assertEqual(self.reasons(), ["slot_ceiling"] * 5)

    def test_exclusive_drains_when_at_head_of_its_own_line(self):
        self.ticket("a", exclusive=True)
        self.ticket("b")
        self.assertEqual(self.reasons(), ["unknown", "older_eligible"])
        self.ticket("a", running=time.time())
        self.assertEqual(self.reasons(), ["exclusive", "older_exclusive"])
        self.ticket("", running=time.time())
        self.assertEqual(self.reasons(), ["exclusive", "exclusive"])

    def test_overview_reads_open_tickets_not_other_files(self):
        self.ticket(running=time.time() - 30)
        self.ticket()
        (self.queue / "other.json").write_bytes(b"unrelated")
        before = {p: p.read_bytes() for p in self.queue.iterdir()}
        view = sy.switchyard_overview(self.call)
        self.assertEqual(view["health"], "ok")
        self.assertEqual((view["busy"], view["free"], view["waiting"]), (1, 3, 1))
        self.assertLess(abs(view["sampled_at_unix_s"] - time.time()), 2)
        self.assertTrue(view["advisory"])
        self.assertNotIn("private", str(view))
        self.assertNotIn("rows", view)
        self.assertEqual(before, {p: p.read_bytes() for p in self.queue.iterdir()})
