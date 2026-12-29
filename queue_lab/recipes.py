"""Opt-in transient lab: only built-in recipes on generated projects."""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from .admission import Headroom
from .coordinator import HERE, Queue, Result, Running, _launch_worker, native
from .shared import Client, SharedQueue, _Broker


class RecipeClient(Client):
    def submit(self, project, recipe, *, timeout=10, request_id=None):
        return super().submit(project, recipe, timeout=timeout, request_id=request_id)

    def approval(self, ticket, seconds=60):
        return self._poll("approval", ticket, seconds)

    def decide(self, ticket, choice):
        if choice not in ("once", "deny"):
            raise ValueError("Choose once or deny")
        return self._call(choice, ticket)


class _RecipeBroker(_Broker):
    client_type = RecipeClient

    def _ticket(self, op, job):
        if op in ("cancel", "result"):
            return super()._ticket(op, job)
        if op not in ("status", "approval", "once", "deny"):
            raise ValueError("Not a recipe operation")
        with self.queue._changed:
            prompt = job.workspace / "prompt.json"
            decision = job.workspace / "decision"
            if op == "status":
                row = super()._ticket(op, job)
                if row["state"] == "queued" and self.queue.headroom is not None:
                    row["admission"] = self.queue.admission_hint(job)
                if row["state"] == "running":
                    if self.queue._active[job].reason:
                        row["state"] = "stopping"
                    elif (job.workspace / "launched.json").exists():
                        row["state"] = "running"
                    elif (job.workspace / "reconciling").exists():
                        row["state"] = "reconciling"
                    elif decision.exists():
                        row["state"] = "deciding"
                    elif prompt.exists():
                        row["state"] = "awaiting_approval"
                    else:
                        row["state"] = "preparing"
                return row
            self.queue._check_open()
            state = self.queue.status(job)
            if state == "queued" and op == "approval":
                return None
            if state == "running" and self.queue._active[job].reason:
                state = "stopping"
            if state != "running":
                raise RuntimeError(f"No pending approval: {state}")
            if decision.exists():
                raise RuntimeError("Already decided")
            if not prompt.is_file():
                if op == "approval":
                    return None
                raise RuntimeError("Not awaiting approval")
            request = json.loads(prompt.read_text(encoding="utf8"))
            if monotonic() >= request["until"]:
                raise RuntimeError("Approval expired")
            if op == "approval":
                return request["text"]
            tmp = job.workspace / "decision.tmp"
            tmp.write_text(op, encoding="ascii")
            tmp.rename(decision)
            return True


@dataclass(frozen=True)
class _Result(Result):
    check: dict


class _Check(Running):
    cancel_until = None

    def poll(self, timeout):
        if self.reason == "cancelled" and (self.folder / "decision").exists():
            # Prefer Switchyard's cancel tool and final evidence. A lost or
            # wedged host still has the outer kill-on-close process tree.
            if self.cancel_until is None:
                try:
                    (self.folder / "stop").touch()
                    self.cancel_until = monotonic() + 5
                except OSError:
                    self.cancel_until = 0
            if monotonic() < self.cancel_until and native.poll(self.process, 0) is None:
                return None
        # The supervisor, not the queue's wrapper clock, owns the approved
        # execution budget. Bound even a wedged dispatcher separately.
        outer = super().poll(180)
        if not outer:
            return outer
        try:
            if outer.exit_code == 0:
                check = json.loads(
                    (self.folder / "check.json").read_text(encoding="utf8")
                )
                # A late cancel cannot overwrite an already recorded check.
                if not self.reason or "job_id" in check:
                    return _Result(
                        check["state"],
                        check.get("exit_code"),
                        self.started,
                        outer.finished,
                        check,
                    )
        except (OSError, KeyError, TypeError, ValueError):
            pass
        return Result(
            self.reason or "dispatch_failed", None, self.started, outer.finished
        )


class _RecipeQueue(Queue):
    headroom = None

    def admission_hint(self, job):
        if super()._next() is not job:
            return "waiting_turn"
        return self.headroom.limit(job.submitted)[1]

    def _next(self):
        job = super()._next()
        if job is None or job in self._drained or self.headroom is None:
            return job
        if self.headroom.permits(job.submitted, len(self._active)):
            return job

    def _start(self, job):
        # This transient queue has no journal. Recheck and consume the sample
        # under the selection lock so it cannot authorize a second dispatcher.
        if self.headroom is None:
            return super()._start(job)
        with self._changed:
            if self._next() is job:
                self.headroom.consumed()
                super()._start(job)

    def __exit__(self, *exc):
        try:
            super().__exit__(*exc)
        finally:
            if self.headroom is not None:
                self.headroom.close()

    def _stop_active(self, job):
        # A dispatcher can exit without resolving a live descendant. Only
        # a confirmed result or a definitive non-launch closes the stop path.
        try:
            check = json.loads(
                (job.workspace / "check.json").read_text(encoding="utf8")
            )
        except (OSError, ValueError):
            check = {}
        if check.get("tree_empty") is True or check.get("state") in (
            "denied",
            "refused",
            "approval_expired",
        ):
            return False
        return super()._stop_active(job)

    def _validate_submission(self, submitter, project, recipe, timeout):
        if (
            type(project) is not str
            or type(recipe) is not str
            or recipe not in self.allowed.get(project, ())
        ):
            raise ValueError("Choose an enabled lab project and recipe")
        if type(timeout) is not int or not 1 <= timeout <= 15:
            raise ValueError("Choose 1-15 whole seconds")

    def _launch_job(self, job):
        # No client-supplied paths, shell strings, flags, or environments.
        argv = [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(HERE / "dispatch.py"),
            job.project,
            job.fixture,
            str(job.timeout),
        ]
        run = _launch_worker(job, argv, _Check)
        run.folder = job.workspace
        return run


def _web(root, vitest):
    root.mkdir()
    package = {
        "name": "lab-checkout",
        "private": True,
        "scripts": {"test": "node test.cjs", "build": "node build.cjs"},
    }
    (root / "package.json").write_text(json.dumps(package), encoding="utf8")
    (root / "total.cjs").write_text(
        "module.exports = xs => xs.reduce((a,b) => a+b, 0);"
    )
    (root / "test.cjs").write_text(
        'require("node:assert/strict").equal(require("./total.cjs")([17,25]),42); console.log("npm total: 42");'
    )
    (root / "build.cjs").write_text(
        'const fs=require("node:fs"); fs.mkdirSync("dist",{recursive:true}); fs.writeFileSync("dist/total.txt",String(require("./total.cjs")([17,25]))); console.log("built total");'
    )
    if not vitest:
        return ("npm-test", "npm-build")
    (root / "total.test.mjs").write_text(
        'import {test,expect} from "vitest"; import total from "./total.cjs"; test("checkout",()=>expect(total([17,25])).toBe(42));'
    )
    # Opt-in, offline, no package lifecycle scripts, fixed CLI and destination.
    node = shutil.which("node.exe")
    if not node:
        raise RuntimeError("Vitest lab requires Node and the npm cache")
    cli = Path(node).parent / "node_modules/npm/bin/npm-cli.js"
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATH",
            "PATHEXT",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
        }
    }
    env.update(HOME=str(root), USERPROFILE=str(root), APPDATA=str(root))
    subprocess.run(
        [
            node,
            str(cli),
            "--prefix",
            str(root),
            "install",
            "--offline",
            "--ignore-scripts",
            "--no-save",
            "--no-package-lock",
            "--no-audit",
            "--no-fund",
            "--workspaces=false",
            "vitest@4.1.12",
            "vite@8.4.3",
            "rolldown@1.4.0",
        ],
        cwd=root,
        env=env,
        check=True,
        timeout=90,
    )
    return ("npm-test", "npm-build", "vitest")


class RecipeHost(SharedQueue):
    """Every context owns its own disposable worktrees. Never resume a grant."""

    _queue_type = _RecipeQueue
    _broker_type = _RecipeBroker

    def __init__(self, *, vitest=False, adaptive=False):
        super().__init__()
        if type(adaptive) is not bool:
            raise ValueError("Use adaptive=True to enable headroom checks")
        self.adaptive = adaptive
        if type(vitest) is not bool:
            raise ValueError("Use vitest=True to enable offline Vitest setup")
        self.vitest = vitest

    def stop(self):
        """Close this lab to new work and request cancellation before joining clients."""
        if self._broker is not None:
            self._broker.queue._request_stop()

    def __enter__(self):
        super().__enter__()
        try:
            queue = self._broker.queue
            self.projects = Path(queue._temp.name)
            tests = self.projects / "api" / "tests"
            tests.mkdir(parents=True)
            (tests / "test_total.py").write_text(
                "import unittest\nclass Checkout(unittest.TestCase):\n"
                '    def test_total(self):\n        self.assertEqual(sum([17, 25]), 42)\n        print("checkout total: 42")\n',
                encoding="utf8",
            )
            slow = self.projects / "slow"
            (slow / "tests").mkdir(parents=True)
            (slow / "tests/test_tree.py").write_text(
                "import unittest, subprocess, sys\nclass Tree(unittest.TestCase):\n"
                '    def test_child(self):\n        subprocess.run([sys.executable, "-I", "child.py"], check=True)\n'
            )
            (slow / "child.py").write_text(
                "import os, time\nfrom pathlib import Path\n"
                'Path("pid.tmp").write_text(str(os.getpid()))\nos.replace("pid.tmp", "child.pid")\ntime.sleep(30)\n'
            )
            queue.allowed = {
                "api": ("unittest",),
                "slow": ("unittest",),
                "web": _web(self.projects / "web", self.vitest),
            }
            if self.adaptive:
                with queue._changed:
                    queue.headroom = Headroom(queue._changed)
            return self
        except BaseException:
            super().__exit__(*sys.exc_info())
            raise
