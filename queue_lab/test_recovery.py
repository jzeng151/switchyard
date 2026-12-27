"""Exercise opt-in recovery with real hosts and disposable Windows workers."""

import _winapi
import os
import signal
import socket
import sqlite3
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing, contextmanager
from multiprocessing import get_context
from pathlib import Path
from unittest.mock import patch

from queue_lab import SharedQueue, SubmissionUncertain
from queue_lab.recovery import Journal


def _serve(pipe, previous):
    with pipe, ExitStack() as stack:
        try:
            host = stack.enter_context(SharedQueue(recovery="crash"))
        except Exception as exc:
            pipe.send(exc)
            pipe.poll(5)
            return
        pipe.send(host.reconnect(previous) if previous else host.client())
        if not pipe.poll(20):
            raise TimeoutError("missing test driver")
        pipe.recv()


def _crash_before_workspace(pipe):
    with SharedQueue(recovery="edge") as host:
        owner = host.client()
        pipe.send(owner)

        def on_event(event, args):
            if event == "os.mkdir" and Path(args[0]).name == "0":
                os._exit(39)

        sys.addaudithook(on_event)
        owner.submit("A", "pass")
        pipe.poll(5)


@contextmanager
def remote_host(previous=None):
    ctx = get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=_serve, args=(child, previous))
    process.start()
    child.close()
    try:
        if not parent.poll(8):
            raise TimeoutError("test host did not start")
        client = parent.recv()
        if isinstance(client, Exception):
            raise client
        yield client
    finally:
        if process.is_alive():
            process.terminate()
        process.join(5)
        parent.close()
        code = process.exitcode
        process.close()
        if code != -signal.SIGTERM:
            raise AssertionError(f"test host exit: {code}")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.environ["QUEUE_LAB_SCRATCH"])
        self.assertTrue(base.is_absolute() and not base.drive.startswith("\\\\"))
        base.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(tempfile.TemporaryDirectory(dir=base))
        stack.enter_context(patch.dict(os.environ, QUEUE_LAB_SCRATCH=root))

    def test_named_queue_uses_wal_and_full_sync_on_each_writer(self):
        connect = sqlite3.connect
        writers = []

        def open_writer(*args, **kwargs):
            db = connect(*args, **kwargs)
            # Prove the queue sets the connection-local policy on every open.
            db.execute("PRAGMA synchronous=NORMAL")
            writers.append(db)
            return db

        with patch.object(sqlite3, "connect", open_writer):
            with SharedQueue() as transient:
                self.assertEqual(transient.client().tickets(), [])
            self.assertEqual(writers, [])
            for attempt in range(2):
                with SharedQueue(recovery="wal") as host:
                    self.assertEqual(len(writers), attempt + 1)
                    writer = writers[-1]
                    self.assertEqual(
                        writer.execute("PRAGMA journal_mode").fetchone()[0], "wal"
                    )
                    self.assertEqual(
                        writer.execute("PRAGMA synchronous").fetchone()[0], 2
                    )
                    self.assertEqual(
                        writer.execute("PRAGMA foreign_keys").fetchone()[0], 1
                    )
                    client = host.client()
                    self.assertEqual(
                        client.wait(client.submit("A", "pass"))["state"], "succeeded"
                    )

    def test_silently_ignored_storage_setting_refuses_start_then_retries(self):
        connect = sqlite3.connect

        def ignore_setting(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.execute("PRAGMA synchronous=NORMAL")

            def authorize(action, key, value, *_):
                if (
                    action == sqlite3.SQLITE_PRAGMA
                    and key == setting
                    and value is not None
                ):
                    return sqlite3.SQLITE_IGNORE
                return sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
            return db

        for setting in ("journal_mode", "synchronous"):
            with self.subTest(setting=setting):
                with patch.object(sqlite3, "connect", ignore_setting):
                    with self.assertRaisesRegex(RuntimeError, "WAL.*retry"):
                        with SharedQueue(recovery=setting):
                            self.fail("accepted unconfirmed storage settings")
                with SharedQueue(recovery=setting) as host:
                    owner = host.client()
                    self.assertEqual(
                        owner.wait(owner.submit("A", "pass"))["exit_code"], 0
                    )

    def test_blocked_wal_upgrade_preserves_history_until_same_queue_reopens(self):
        self.check_blocked_start(upgrade=True)

    def test_locked_wal_restart_preserves_history_until_same_queue_reopens(self):
        self.check_blocked_start(upgrade=False)

    def check_blocked_start(self, *, upgrade):
        with remote_host() as owner:
            done = owner.submit("A", "fail", request_id="past")
            saved = owner.wait(done)
            active = owner.submit("A", "tree")
            owner.ready(active)
            pending = owner.submit("A", "pass", request_id="next")
        path = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-crash" / "jobs.db"
        with closing(sqlite3.connect(path, isolation_level=None)) as reader:
            if upgrade:
                # A reader prevents switching a pre-WAL store to WAL.
                self.assertEqual(
                    reader.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete"
                )
                reader.execute("BEGIN")
            else:
                # A writer prevents recovery of outstanding claims in WAL.
                reader.execute("BEGIN IMMEDIATE")
            records = "SELECT * FROM jobs ORDER BY seq"
            before = reader.execute(records).fetchall()
            with self.assertRaisesRegex(RuntimeError, "WAL.*retry"):
                with SharedQueue(recovery="crash"):
                    self.fail("started without WAL")
            reader.execute("ROLLBACK")
            self.assertEqual(reader.execute(records).fetchall(), before)
        with SharedQueue(recovery="crash") as host:
            client = host.reconnect(owner)
            self.assertEqual(client.wait(done), saved)
            self.assertEqual(client.wait(active)["state"], "interrupted")
            self.assertEqual(client.wait(pending)["state"], "succeeded")
            self.assertEqual(client.submit("A", "pass", request_id="next"), pending)
            self.assertEqual(client.tickets(), [done, active, pending])
            with closing(sqlite3.connect(path)) as reader:
                self.assertEqual(
                    reader.execute("PRAGMA journal_mode").fetchone()[0], "wal"
                )

    def test_storage_path_collisions_explain_retry_and_preserve_the_blocker(self):
        base = Path(os.environ["QUEUE_LAB_SCRATCH"])
        for name, item in (("history", ""), ("lock", "host.lock"), ("jobs", "work")):
            with self.subTest(name=name):
                path = base / f"queue-state-{name}" / item
                path.parent.mkdir(exist_ok=True)
                if item == "host.lock":
                    path.mkdir()
                else:
                    path.write_bytes(b"not queue data")
                for _ in range(2):
                    with self.assertRaisesRegex(RuntimeError, "folder.*retry") as error:
                        with SharedQueue(recovery=name):
                            self.fail("accepted an occupied storage path")
                    self.assertIsInstance(error.exception.__cause__, OSError)
                if item == "host.lock":
                    path.rmdir()
                else:
                    self.assertEqual(path.read_bytes(), b"not queue data")
                    path.unlink()
                with SharedQueue(recovery=name) as host:
                    client = host.client()
                    self.assertEqual(
                        client.wait(client.submit("A", "pass"))["exit_code"], 0
                    )

    def test_wal_sidecar_directory_is_refused_before_creating_a_database(self):
        root = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-files"
        for suffix in ("-wal", "-shm"):
            with self.subTest(suffix=suffix):
                occupied = root / ("jobs.db" + suffix)
                occupied.mkdir(parents=True)
                with self.assertRaisesRegex(RuntimeError, "WAL.*retry"):
                    with SharedQueue(recovery="files"):
                        self.fail("unsafe sidecar")
                self.assertFalse((root / "jobs.db").exists())
                occupied.rmdir()
        # An empty main file with no sidecars is a valid new store.
        sqlite3.connect(root / "jobs.db").close()
        with SharedQueue(recovery="files") as host:
            self.assertEqual(host.client().tickets(), [])

    def test_missing_database_does_not_discard_uncheckpointed_history(self):
        with remote_host() as owner:
            ticket = owner.submit("A", "pass", request_id="saved")
            saved = owner.wait(ticket)
        root = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-crash"
        wal = root / "jobs.db-wal"
        history = wal.read_bytes()
        self.assertTrue(history)
        database = root / "jobs.db"
        parked = database.rename(root / "saved.db")
        try:
            with self.assertRaisesRegex(RuntimeError, "WAL.*retry"):
                with SharedQueue(recovery="crash"):
                    self.fail("opened a new database over orphaned history")
            self.assertFalse(database.exists())
            self.assertEqual(wal.read_bytes(), history)
            # Even an inspection tool opening the missing path can leave an
            # empty placeholder. SQLite must not initialize it over this WAL.
            sqlite3.connect(database).close()
            self.assertEqual(database.stat().st_size, 0)
            with self.assertRaisesRegex(RuntimeError, "WAL.*retry"):
                with SharedQueue(recovery="crash"):
                    self.fail("accepted an empty replacement database")
            self.assertEqual(database.stat().st_size, 0)
            self.assertEqual(wal.read_bytes(), history)
        finally:
            parked.replace(database)
        with SharedQueue(recovery="crash") as host:
            client = host.reconnect(owner)
            self.assertEqual(client.wait(ticket), saved)
            self.assertEqual(client.submit("A", "pass", request_id="saved"), ticket)

    def test_uncertain_insert_and_unavailable_readback_require_recovery(self):
        accept = Journal.accept

        def lose_confirmation(journal, job):
            accept(journal, job)
            raise RuntimeError("confirmation lost")

        with self.assertRaisesRegex(RuntimeError, "coordinator stopped"):
            with SharedQueue(recovery="unreadable") as host:
                owner = host.client()
                with (
                    patch.object(Journal, "accept", lose_confirmation),
                    patch.object(
                        Journal, "accepted", side_effect=OSError("read failed")
                    ),
                    self.assertRaises(SubmissionUncertain) as lost,
                ):
                    owner.submit("test", "pass")
                with self.assertRaisesRegex(RuntimeError, "coordinator stopped"):
                    owner.submit("test", "pass", request_id=lost.exception.request_id)
        with SharedQueue(recovery="unreadable") as host:
            client = host.reconnect(owner)
            (original,) = client.tickets()
            self.assertEqual(
                client.submit("test", "pass", request_id=lost.exception.request_id),
                original,
            )
            self.assertEqual(client.wait(original)["state"], "succeeded")
            self.assertEqual(client.tickets(), [original])

    def test_lost_commit_confirmation_keeps_one_accepted_ticket(self):
        accept = Journal.accept

        def lose_confirmation(journal, job):
            accept(journal, job)
            raise RuntimeError("confirmation lost after SQLite committed")

        with SharedQueue(recovery="confirm") as host:
            a = host.client()
            with patch.object(Journal, "accept", lose_confirmation):
                original = a.submit("A", "hold", request_id="first")
            a.ready(original)
            self.assertEqual(a.submit("A", "hold", request_id="first"), original)
            second = a.submit("A", "pass", request_id="second")
            a.release(original)
            self.assertEqual(a.wait(second)["state"], "succeeded")
        with SharedQueue(recovery="confirm") as host:
            b = host.reconnect(a)
            self.assertEqual(b.tickets(), [original, second])
            self.assertEqual(b.submit("A", "hold", request_id="first"), original)

    def test_submission_ids_survive_repeated_recovery_without_restarting_jobs(self):
        with remote_host() as owner:
            done = owner.submit("A", "fail", request_id="done")
            result = owner.wait(done)
            active = owner.submit("A", "tree", request_id="active")
            owner.ready(active)
            waiting = owner.submit("A", "hold", request_id="waiting")
            pending = owner.submit("A", "pass", request_id="pending")
        with self.assertRaises(SubmissionUncertain) as lost:
            owner.submit("A", "pass")
        with remote_host(owner) as again:
            again.ready(waiting)
            self.assertEqual(again.submit("A", "fail", request_id="done"), done)
            self.assertEqual(again.wait(done), result)
            self.assertEqual(again.submit("A", "tree", request_id="active"), active)
            self.assertEqual(again.status(active)["state"], "interrupted")
            self.assertEqual(again.submit("A", "hold", request_id="waiting"), waiting)
            self.assertEqual(again.submit("A", "pass", request_id="pending"), pending)
            self.assertEqual(again.status(pending)["state"], "queued")
            fresh = again.submit("A", "pass", request_id=lost.exception.request_id)
            self.assertEqual(again.tickets(), [done, active, waiting, pending, fresh])
        with SharedQueue(recovery="crash") as host:
            client = host.reconnect(owner)
            self.assertEqual(client.wait(fresh)["state"], "succeeded")
            self.assertEqual(
                client.submit("A", "pass", request_id=lost.exception.request_id), fresh
            )
            with self.assertRaisesRegex(ValueError, "different"):
                client.submit("A", "tree", timeout=1, request_id="active")
            self.assertEqual(client.tickets(), [done, active, waiting, pending, fresh])
            self.assertEqual(client.wait(waiting)["state"], "interrupted")
            self.assertEqual(client.wait(pending)["state"], "succeeded")

    def test_crash_after_claim_without_receipt_or_workspace_never_replays(self):
        ctx = get_context("spawn")
        with ExitStack() as stack:
            reader, writer = ctx.Pipe()
            stack.callback(reader.close)
            stack.callback(writer.close)
            process = ctx.Process(target=_crash_before_workspace, args=(writer,))
            process.start()
            try:
                self.assertTrue(reader.poll(5))
                owner = reader.recv()
                process.join(8)
                self.assertEqual(process.exitcode, 39)
            finally:
                if process.is_alive():
                    process.terminate()
                    process.join(5)
                process.close()
        with SharedQueue(recovery="edge") as host:
            client = host.reconnect(owner)
            (ticket,) = client.tickets()
            lost = client.wait(ticket, 0)
            self.assertEqual(lost["state"], "interrupted")
            self.assertIsNone(lost["started"])
            self.assertIsNone(lost["exit_code"])
            self.assertEqual(
                client.wait(client.submit("A", "pass"))["state"], "succeeded"
            )

    def test_damaged_pending_record_blocks_dispatch_until_repaired(self):
        with remote_host() as client:
            first = client.submit("A", "hold")
            client.ready(first)
            pending = client.submit("A", "pass")
        db = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-crash" / "jobs.db"
        with closing(sqlite3.connect(db, isolation_level=None)) as storage:
            storage.execute(
                "UPDATE jobs SET fixture='other' WHERE ticket=?", (pending,)
            )
            with self.assertRaisesRegex(RuntimeError, "recovery record"):
                with SharedQueue(recovery="crash"):
                    self.fail("invalid fixture accepted from disk")
            storage.execute("UPDATE jobs SET fixture='pass' WHERE ticket=?", (pending,))
        with SharedQueue(recovery="crash") as host:
            self.assertEqual(host.reconnect(client).wait(pending)["exit_code"], 0)

    def test_failed_listener_start_does_not_consume_pending_work(self):
        with remote_host() as client:
            first = client.submit("A", "hold")
            client.ready(first)
            pending = client.submit("A", "pass")
        with patch.object(socket.socket, "bind", side_effect=OSError("no listener")):
            with self.assertRaisesRegex(OSError, "no listener"):
                with SharedQueue(recovery="crash"):
                    self.fail("unexpected listener")
        with SharedQueue(recovery="crash") as host:
            owner = host.reconnect(client)
            self.assertEqual(owner.wait(first)["state"], "interrupted")
            self.assertEqual(owner.wait(pending)["state"], "succeeded")

    def test_failed_result_write_never_publishes_or_replays_success(self):
        db = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-save" / "jobs.db"
        with self.assertRaisesRegex(RuntimeError, "coordinator stopped"):
            with SharedQueue(recovery="save") as host:
                client = host.client()
                job = client.submit("alpha", "hold")
                client.ready(job)
                with closing(sqlite3.connect(db)) as storage:
                    storage.execute("""CREATE TRIGGER fail_result BEFORE UPDATE OF finished ON jobs
                        BEGIN SELECT RAISE(ABORT, 'forced failure'); END""")
                client.release(job)
                with (
                    self.subTest("result"),
                    self.assertRaisesRegex(RuntimeError, "coordinator stopped"),
                ):
                    client.wait(job, 5)
        with closing(sqlite3.connect(db)) as storage:
            storage.execute("DROP TRIGGER fail_result")
        with SharedQueue(recovery="save") as host:
            owner = host.reconnect(client)
            self.assertEqual(owner.wait(job)["state"], "interrupted")
            self.assertEqual(owner.wait(owner.submit("alpha", "pass"))["exit_code"], 0)

    def test_failed_shutdown_write_does_not_launch_behind_closed_listener(self):
        db = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-stop" / "jobs.db"
        with self.assertRaises(RuntimeError) as stopped:
            with SharedQueue(recovery="stop") as host:
                owner = host.client()
                blocker = owner.submit("A", "hold", timeout=1)
                owner.ready(blocker)
                first = owner.submit("A", "hold")
                second = owner.submit("A", "pass")
                with closing(sqlite3.connect(db)) as storage:
                    storage.execute("""CREATE TRIGGER fail_stop BEFORE UPDATE ON jobs
                        WHEN new.state='cancelled' AND old.seq=3
                        BEGIN SELECT RAISE(ABORT, 'forced failure'); END""")
        with closing(sqlite3.connect(db)) as storage:
            storage.execute("DROP TRIGGER fail_stop")
        with SharedQueue(recovery="stop") as host:
            client = host.reconnect(owner)
            self.assertEqual(client.wait(blocker)["state"], "interrupted")
            client.ready(first)
            self.assertEqual(client.status(second)["state"], "queued")
            client.release(first)
            self.assertEqual(client.wait(second)["state"], "succeeded")
        self.assertIn("coordinator stopped", str(stopped.exception))

    def test_recovery_never_removes_unrecognized_workspaces(self):
        root = Path(os.environ["QUEUE_LAB_SCRATCH"]) / "queue-state-other"
        marker = root / "work" / "0" / "pid"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(b"not ours")
        with self.assertRaisesRegex(RuntimeError, "workspace"):
            with SharedQueue(recovery="other"):
                self.fail("used unrecognized directory")
        self.assertEqual(marker.read_bytes(), b"not ours")

    def test_reconnect_restores_published_results_and_owner_scope(self):
        with SharedQueue(recovery="history") as host:
            owner, other = host.client(), host.client()
            failed = owner.submit("東京", "fail")
            result = owner.wait(failed)
            self.assertEqual(result["exit_code"], 7)
            running = owner.submit("B", "tree")
            owner.ready(running)
            queued = other.submit("B", "pass")
        with SharedQueue(recovery="history") as host:
            a, b = host.reconnect(owner), host.reconnect(other)
            self.assertEqual(a.tickets(), [failed, running])
            self.assertEqual(b.tickets(), [queued])
            self.assertEqual(a.wait(failed), result)
            self.assertEqual(a.wait(running)["state"], "cancelled")
            self.assertIsNone(b.wait(queued)["started"])
            self.assertEqual(b.status(queued)["state"], "cancelled")
            with self.assertRaises(ValueError):
                b.status(failed)
            fresh = a.submit("東京", "pass")
            self.assertEqual(host.reconnect(owner).wait(fresh)["exit_code"], 0)
        with SharedQueue(recovery="unrelated") as host:
            with self.assertRaises(ValueError):
                host.reconnect(owner)

    def test_only_one_host_can_open_a_named_queue(self):
        with SharedQueue(recovery="run") as first:
            client = first.client()
            with self.assertRaisesRegex(RuntimeError, "already open"):
                with SharedQueue(recovery="run"):
                    self.fail("second host took over a live queue")
            self.assertEqual(client.wait(client.submit("test", "pass"))["exit_code"], 0)
        with SharedQueue(recovery="run") as replacement:
            self.assertEqual(replacement.client().tickets(), [])

    def test_two_real_crashes_resume_only_unstarted_jobs_in_order(self):
        with remote_host() as a:
            done = a.submit("A", "pass")
            success = a.wait(done)
            active = a.submit("A", "tree")
            leaf = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, a.ready(active))
            self.addCleanup(_winapi.CloseHandle, leaf)
            self.assertEqual(_winapi.WaitForSingleObject(leaf, 0), _winapi.WAIT_TIMEOUT)
            next_job = a.submit("A", "hold")
            cancelled = a.submit("A", "pass")
            self.assertTrue(a.cancel(cancelled))
            last = a.submit("A", "fail")
            self.assertEqual(a.status(next_job)["state"], "queued")
            with self.assertRaisesRegex(RuntimeError, "already open"):
                with SharedQueue(recovery="crash"):
                    self.fail("competing host")
        with remote_host(a) as b:
            b.ready(next_job)
            self.assertEqual(
                _winapi.WaitForSingleObject(leaf, 0), _winapi.WAIT_OBJECT_0
            )
            lost = b.wait(active, 0)
            self.assertEqual(lost["state"], "interrupted")
            self.assertIsNone(lost["exit_code"])
            self.assertEqual(b.status(last)["state"], "queued")
        with SharedQueue(recovery="crash") as host:
            c = host.reconnect(a)
            self.assertEqual(c.tickets(), [done, active, next_job, cancelled, last])
            self.assertEqual(c.wait(done), success)
            self.assertEqual(c.wait(active), lost)
            self.assertEqual(c.wait(next_job)["state"], "interrupted")
            self.assertEqual(c.wait(cancelled)["state"], "cancelled")
            self.assertEqual(c.wait(last)["exit_code"], 7)
            self.assertFalse(c.cancel(active))
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                c.ready(active)
            retry = c.submit("A", "pass")
            self.assertEqual(c.wait(retry)["exit_code"], 0)
            self.assertNotEqual(retry, active)
        root = Path(os.environ["QUEUE_LAB_SCRATCH"])
        self.assertEqual([p.name for p in root.iterdir()], ["queue-state-crash"])
        self.assertFalse(list(root.rglob("ready")))
