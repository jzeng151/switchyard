"""Explicit opt-in tests: avoid installing dependencies during test discovery."""

import _winapi
import msvcrt
import subprocess
import sys
import unittest
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import patch

from queue_lab import recipes
from queue_lab.recipes import RecipeHost


# Test-only child shim. Discard just the reply, after real checked dispatch.
LOSE_RECEIPT = """
import json, runpy, sys
from pathlib import Path
worker = runpy.run_path(sys.argv[1])
worker["isolate"]()
import tools.calls
real = tools.calls.handle_function_call
def drop(name, *args, **kwargs):
    reply = real(name, *args, **kwargs)
    mode = Path(sys.argv[0]).name
    if mode in ("provisional.py", "provisional_lost.py"):
        marker = Path("provisional.seen")
        if name == "switchyard_status" and not marker.exists():
            status = json.loads(reply) if isinstance(reply, str) else reply
            marker.write_text(args[0]["job_id"])
            return dict(project=status["project"], recipe=status["recipe"],
                        state="cleanup_unverified", exit_code=None, tree_empty=None)
        if mode == "provisional.py":
            return reply
    if mode == "lose_read.py":
        marker = Path(name + ".seen")
        if name in ("switchyard_status", "switchyard_logs") and not marker.exists():
            marker.touch()
            if name == "switchyard_status":
                return {}
            raise TimeoutError("lost logs")
        return reply
    if name == "switchyard_run" and "job_id" in reply:
        Path("receipt_seen").touch(exist_ok=False)
        if sys.argv[2] == "api":
            raise TimeoutError("lost reply")
        return {}
    return reply
tools.calls.handle_function_call = drop
worker["publish"]("check.json", worker["dispatch"](*sys.argv[2:]))
"""


class RecipeTests(unittest.TestCase):
    def lose_reply(self, host, filename):
        launch = recipes._launch_worker
        shim = host.projects / filename
        shim.write_text(LOSE_RECEIPT, encoding="utf8")

        def with_loss(job, argv, running):
            return launch(job, [*argv[:5], str(shim), *argv[5:]], running)

        return patch.object(recipes, "_launch_worker", with_loss)

    def test_provisional_cleanup_follows_original_job_to_completion(self):
        for shim, state, code, stream, text in (
            ("provisional.py", "succeeded", 0, "stdout", "checkout total: 42"),
            ("provisional_lost.py", "failed", 1, "stderr", "AssertionError"),
        ):
            with (
                self.subTest(shim=shim),
                RecipeHost() as host,
                self.lose_reply(host, shim),
            ):
                if code:
                    source = host.projects / "api/tests/test_total.py"
                    source.write_text(source.read_text().replace("17, 25", "17, 26"))
                c = host.client()
                ticket = c.submit("api", "unittest", request_id="provisional")
                c.approval(ticket)
                c.decide(ticket, "once")
                row = c.wait(ticket)
                job_id = (host.projects / "0/provisional.seen").read_text()
                self.assertEqual(
                    (host.projects / "0/receipt_seen").exists(),
                    shim == "provisional_lost.py",
                )
                self.assertEqual((row["state"], row["exit_code"]), (state, code), row)
                check = row["check"]
                self.assertEqual(check["job_id"], job_id)
                self.assertTrue(check["tree_empty"] and check["output_complete"])
                self.assertIn(text, check[stream])
                self.assertEqual(
                    c.submit("api", "unittest", request_id="provisional"), ticket
                )
                self.assertEqual(c.tickets(), [ticket])
                self.assertEqual(
                    [p.parent.name for p in host.projects.rglob("grant.json")], [job_id]
                )
                self.assertEqual(c.status(ticket), row)

    def test_transient_status_and_log_loss_preserve_failure_without_relaunch(self):
        with RecipeHost() as host, self.lose_reply(host, "lose_read.py"):
            source = host.projects / "api/tests/test_total.py"
            source.write_text(source.read_text().replace("17, 25", "17, 26"))
            c = host.client()
            ticket = c.submit("api", "unittest", request_id="lost-read")
            c.approval(ticket)
            c.decide(ticket, "once")
            row = c.wait(ticket)
            self.assertTrue((host.projects / "0/switchyard_status.seen").is_file())
            self.assertEqual((row["state"], row["exit_code"]), ("failed", 1), row)
            self.assertTrue((host.projects / "0/switchyard_logs.seen").is_file())
            self.assertIn("AssertionError", row["check"]["stderr"])
            self.assertEqual(
                c.submit("api", "unittest", request_id="lost-read"), ticket
            )
            self.assertEqual(len(list(host.projects.rglob("grant.json"))), 1)
            self.assertEqual(c.status(ticket), row)

    def test_lost_launch_receipt_recovers_results_and_keeps_stop_available(self):
        with RecipeHost() as host:
            with self.lose_reply(host, "lose_receipt.py"):
                c = host.client()
                api = c.submit("api", "unittest", request_id="checkout")
                slow = c.submit("slow", "unittest", timeout=15)
                for ticket in (api, slow):
                    c.approval(ticket)
                    c.decide(ticket, "once")
                result = c.wait(api)
                handle = self.live_child(host)
                self.assertTrue((host.projects / "0/receipt_seen").exists())
                self.assertTrue((host.projects / "1/receipt_seen").exists())
                with self.subTest("complete"):
                    self.assertEqual(result["state"], "succeeded", result)
                    self.assertIn("checkout total: 42", result["check"]["stdout"])
                    self.assertEqual(
                        c.submit("api", "unittest", request_id="checkout"), api
                    )
                    self.assertEqual(c.tickets(), [api, slow])
                with self.subTest("stop"):
                    self.assertTrue(c.cancel(slow))
                    stopped = c.wait(slow)
                    self.assertEqual(stopped["state"], "cancelled", stopped)
                    self.assertTrue(stopped["check"]["tree_empty"])
                    self.assertEqual(
                        _winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_OBJECT_0
                    )

    def test_deny_while_decision_temporarily_locked(self):
        rename = Path.rename

        def lock_decision(src, dst):
            path = rename(src, dst)
            if path.name == "decision":
                with path.open("r+b") as stream:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    sleep(0.3)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            return path

        with RecipeHost() as host:
            client = host.client()
            ticket = client.submit("api", "unittest")
            client.approval(ticket)
            with patch.object(Path, "rename", lock_decision):
                self.assertTrue(client.decide(ticket, "deny"))
            self.assertEqual(client.wait(ticket)["state"], "denied")
            self.assertFalse(list(host.projects.rglob("grant.json")))

    def test_two_approvals_use_both_slots_failure_and_fresh_retry(self):
        with RecipeHost() as host:
            c = host.client()
            a = c.submit("api", "unittest")
            b = c.submit("slow", "unittest")
            third = c.submit("web", "npm-test")
            c.approval(a)
            c.approval(b)
            self.assertEqual(c.status(a)["state"], "awaiting_approval")
            self.assertEqual(c.status(b)["state"], "awaiting_approval")
            self.assertEqual(c.status(third)["state"], "queued")
            with self.assertRaises(TimeoutError):
                c.approval(third, seconds=0)
            self.assertTrue(c.cancel(b))
            self.assertEqual(c.wait(b)["state"], "cancelled")
            self.assertFalse((host.projects / "slow/child.pid").exists())
            with self.assertRaises(RuntimeError):
                c.decide(b, "once")
            c.decide(a, "deny")
            self.assertEqual(c.wait(a)["state"], "denied")
            c.approval(third)
            c.decide(third, "deny")
            self.assertEqual(c.wait(third)["state"], "denied")
            source = host.projects / "api/tests/test_total.py"
            good = source.read_text()
            source.write_text(good.replace("17, 25", "17, 26"))
            failure = c.submit("api", "unittest")
            c.approval(failure)
            c.decide(failure, "once")
            with self.assertRaises(RuntimeError):
                c.decide(failure, "once")
            result = c.wait(failure)
            self.assertEqual((result["state"], result["exit_code"]), ("failed", 1))
            self.assertIn("AssertionError", result["check"]["stderr"])
            source.write_text(good)
            fresh = c.submit("api", "unittest")
            c.approval(fresh)
            c.decide(fresh, "once")
            self.assertEqual(c.wait(fresh)["state"], "succeeded")

    def live_child(self, host):
        marker = host.projects / "slow/child.pid"
        stop = monotonic() + 15
        while not marker.exists() and monotonic() < stop:
            sleep(0.02)
        handle = _winapi.OpenProcess(
            _winapi.SYNCHRONIZE, False, int(marker.read_text())
        )
        self.addCleanup(_winapi.CloseHandle, handle)
        self.assertEqual(_winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_TIMEOUT)
        return handle

    def test_cancel_real_tree_and_timeout(self):
        with RecipeHost() as host:
            owner = host.client()
            slow = owner.submit("slow", "unittest", timeout=15)
            owner.approval(slow)
            owner.decide(slow, "once")
            handle = self.live_child(host)
            next_check = owner.submit("slow", "unittest", timeout=2)
            self.assertEqual(owner.status(next_check)["state"], "queued")
            self.assertTrue(owner.cancel(slow))
            result = owner.wait(slow)
            self.assertEqual(result["state"], "cancelled", result)
            self.assertEqual(
                _winapi.WaitForSingleObject(handle, 0), _winapi.WAIT_OBJECT_0
            )
            self.assertTrue(result["check"]["tree_empty"])
            owner.approval(next_check)
            owner.decide(next_check, "once")
            expired = owner.wait(next_check)
            self.assertEqual(expired["state"], "timed_out", expired)
            self.assertTrue(expired["check"]["tree_empty"])

    def test_stale_recipe_and_retry(self):
        with RecipeHost() as host:
            c = host.client()
            for project, recipe in [
                ("../api", "unittest"),
                ("api", "hold"),
                ("web", "vitest"),
                ("api", "npm-test"),
            ]:
                with self.assertRaises(ValueError):
                    c.submit(project, recipe)
            self.assertEqual(c.tickets(), [])
            manifest = host.projects / "web/package.json"
            old = manifest.read_text()
            ticket = c.submit("web", "npm-test")
            c.approval(ticket)
            manifest.write_text(old.replace("node test.cjs", "node build.cjs"))
            c.decide(ticket, "once")
            self.assertEqual(c.wait(ticket)["state"], "refused")
            self.assertFalse((host.projects / "web/dist").exists())
            manifest.write_text(old)
            retry = c.submit("web", "npm-test")
            c.approval(retry)
            c.decide(retry, "once")
            self.assertEqual(c.wait(retry)["state"], "succeeded")

    def test_real_web_recipes_and_denial(self):
        with RecipeHost(vitest=True) as host:
            client = host.client()
            denied = client.submit("web", "npm-build")
            self.assertIn("node build.cjs", client.approval(denied))
            self.assertTrue(client.decide(denied, "deny"))
            self.assertEqual(client.wait(denied)["state"], "denied")
            self.assertFalse((host.projects / "web/dist/total.txt").exists())
            for recipe, expected in [
                ("vitest", "passed"),
                ("npm-test", "npm total"),
                ("npm-build", "built total"),
            ]:
                with self.subTest(recipe=recipe):
                    ticket = client.submit("web", recipe, timeout=15)
                    self.assertIn(recipe, client.approval(ticket))
                    client.decide(ticket, "once")
                    result = client.wait(ticket, 45)
                    self.assertEqual(result["state"], "succeeded", result)
                    check = result["check"]
                    self.assertIn(expected, check["stdout"])
                    self.assertTrue(check["tree_empty"] and check["output_complete"])
                    self.assertGreaterEqual(check["metrics"]["total_processes"], 2)
            self.assertEqual((host.projects / "web/dist/total.txt").read_text(), "42")

    def test_slot_before_approval_and_real_python(self):
        with RecipeHost() as host:
            owner, other = host.client(), host.client()
            first = owner.submit("api", "unittest", timeout=2, request_id="first")
            queued = other.submit("api", "unittest", timeout=2)
            prompt = owner.approval(first)
            self.assertIn("unittest", prompt)
            self.assertIn("api", prompt)
            self.assertEqual(other.status(queued)["state"], "queued")
            with self.assertRaises(ValueError):
                other.decide(first, "once")
            with self.assertRaises(RuntimeError):
                other.decide(queued, "once")
            self.assertTrue(other.cancel(queued))
            self.assertIsNone(other.wait(queued)["started"])
            self.assertTrue(owner.decide(first, "once"))
            result = owner.wait(first)
            self.assertEqual(result["state"], "succeeded", result)
            self.assertEqual(result["exit_code"], 0)
            self.assertTrue(result["check"]["tree_empty"])
            self.assertIn("Ran 1 test", result["check"]["stderr"])
            self.assertIn("checkout total", result["check"]["stdout"])
            self.assertEqual(
                owner.submit("api", "unittest", timeout=2, request_id="first"), first
            )
            self.assertEqual(owner.tickets(), [first])


class PilotTests(unittest.TestCase):
    def test_native_null_handles_do_not_start_a_host(self):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "queue_lab.pilot",
                "--disposable",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(b"interactive terminal", result.stderr)

    def test_stop_during_review_and_wait_for_pending_prompt(self):
        from queue_lab.pilot import run_console

        with RecipeHost() as host:
            client = host.client()
            lines = []

            def dialogue():
                yield "submit a api unittest"
                (ticket,) = client.tickets()
                client.approval(ticket)
                yield "wait a"
                with self.subTest("prompt needs a decision"):
                    self.assertIn("review a", lines[-1])
                yield "review a"
                answer = "once a " + lines[-1].split()[-1]
                self.assertTrue(client.cancel(ticket))
                yield answer
                self.assertRegex(lines[-1], "stopping|cancelled")
                yield "quit"

            commands = dialogue()
            run_console(client, read=lambda _: next(commands), write=lines.append)
            self.assertEqual(client.wait(client.tickets()[0])["state"], "cancelled")
            self.assertFalse(list(host.projects.rglob("grant.json")))

    def test_console_requires_opt_in_and_visible_terminal(self):
        from queue_lab import pilot

        with (
            patch.object(pilot, "RecipeHost") as host,
            patch.object(pilot.sys, "stderr"),
        ):
            with self.assertRaises(SystemExit):
                pilot.main([])
            for keyboard, screen in [(False, True), (True, False)]:
                with (
                    patch.object(pilot.sys.stdin, "isatty", return_value=keyboard),
                    patch.object(pilot.sys.stdout, "isatty", return_value=screen),
                    self.assertRaises(SystemExit),
                ):
                    pilot.main(["--disposable"])
            host.assert_not_called()

    def test_two_owners_share_admission_not_approvals(self):
        from queue_lab.pilot import run_console

        with RecipeHost() as host:
            first, other = host.client(), host.client()
            held = first.submit("api", "unittest", request_id="test")
            first.approval(held)
            lines = []

            def dialogue():
                yield "submit test api unittest"
                yield "review test"
                self.assertIn("queued", lines[-1])
                self.assertNotIn("Switchyard api / unittest:", "\n".join(lines))
                yield "submit test slow unittest"
                yield "jobs"
                (ticket,) = other.tickets()
                self.assertEqual(other.status(ticket)["project"], "api")
                with self.assertRaises(ValueError):
                    first.cancel(ticket)
                first.decide(held, "deny")
                self.assertEqual(first.wait(held)["state"], "denied")
                other.approval(ticket)
                yield "review test"
                self.assertIn("Switchyard api / unittest:", "\n".join(lines))
                yield "once test"
                self.assertEqual(other.wait(ticket)["state"], "denied")
                yield "submit test api unittest"
                self.assertEqual(other.tickets(), [ticket])
                yield "submit retry api unittest"
                fresh = other.tickets()[-1]
                other.approval(fresh)
                yield "review retry"
                yield "once retry " + lines[-1].split()[-1]
                result = other.wait(fresh)
                self.assertEqual(result["state"], "succeeded", result)
                self.assertTrue(result["check"]["tree_empty"])
                yield "wait retry"
                delay = result["started"] - result["submitted"]
                elapsed = result["check"]["metrics"]["elapsed_seconds"]
                self.assertIn(f"queue={delay:.3f}s", lines[-1])
                self.assertIn(f"execution={elapsed:.3f}s", lines[-1])
                yield "review retry"
                yield "quit"

            commands = dialogue()
            run_console(other, read=lambda _: next(commands), write=lines.append)
            self.assertEqual(len(other.tickets()), 2)
            self.assertEqual(len(list(host.projects.rglob("grant.json"))), 1)
            for private in [held, "checkout total", "test_total.py"]:
                self.assertNotIn(private, "\n".join(lines))

    def test_cancel_and_disconnect_do_not_approve(self):
        from queue_lab.pilot import run_console

        with RecipeHost() as host:
            client = host.client()
            commands = iter(
                [
                    "submit bad ../api unittest",
                    "submit x api unittest 16",
                    "submit a api unittest",
                    "submit b api unittest",
                    "stop b",
                    "wait b",
                    "review a",
                ]
            )
            lines = []

            def read(_):
                command = next(commands, None)
                if command is None:
                    raise EOFError
                return command

            run_console(client, read=read, write=lines.append)
            a, b = client.tickets()
            self.assertIsNone(client.wait(b)["started"])
            cancelled = client.wait(b)
            duration = cancelled["finished"] - cancelled["submitted"]
            self.assertTrue(
                any(f"queued_until_cancel={duration:.3f}s" in line for line in lines)
            )
            self.assertEqual(client.status(a)["state"], "awaiting_approval")
            self.assertFalse(list(host.projects.rglob("grant.json")))
        self.assertFalse(host.projects.exists())
