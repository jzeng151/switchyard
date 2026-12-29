"""Hermes test host. Run in a new process with disposable home, not your own profile."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "switchyard"


class Hermes(unittest.TestCase):
    def test_checked_dispatch_in_isolated_home(self):
        self.run_isolated("fixture")

    def test_project_registry_in_isolated_home(self):
        self.run_isolated("registry")

    def test_readiness_in_isolated_home(self):
        self.run_isolated("readiness")

    def test_shared_duplicates_in_isolated_home(self):
        self.run_isolated("duplicates")

    def test_observer_in_isolated_home(self):
        self.run_isolated("observe")

    def test_history_rpc_in_isolated_home(self):
        self.run_isolated("history")

    def test_timing_estimate_in_isolated_home(self):
        self.run_isolated("estimate")

    def test_direct_activity_in_isolated_home(self):
        self.run_isolated("direct")

    def run_isolated(self, scenario):
        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, prefix="sy-") as wd:
            env = {
                k: v
                for k, v in os.environ.items()
                if k.upper()
                in {
                    "SYSTEMDRIVE",
                    "SYSTEMROOT",
                    "WINDIR",
                    "COMSPEC",
                    "PATHEXT",
                    "PATH",
                    "NUMBER_OF_PROCESSORS",
                    "PROCESSOR_ARCHITECTURE",
                }
            }
            for k in (
                "HERMES_HOME",
                "HOME",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
                "TEMP",
                "TMP",
                "TMPDIR",
            ):
                folder = Path(wd) / k
                folder.mkdir()
                env[k] = str(folder)
            if scenario == "duplicates":
                queue = Path(wd) / "queue"
                queue.mkdir()
                env["HEAVY_QUEUE_DIR"] = str(queue)
            env.update(
                HERMES_DISABLE_LAZY_INSTALLS="1",
                PYTHONUTF8="1",
                PYTHONDONTWRITEBYTECODE="1",
                HERMES_INTERACTIVE="1",
                MSYS2_ARG_CONV_EXCL="*",
            )
            p = subprocess.run(
                [sys.executable, "-B", __file__, scenario],
                cwd=wd,
                env=env,
                timeout=110,
                text=True,
                capture_output=True,
                encoding="utf8",
                errors="replace",
            )
            self.assertEqual(p.returncode, 0, (p.stdout[-1800:], p.stderr[-1900:]))
            self.assertIn("integration OK", p.stdout)
            print(
                "\n".join(
                    line
                    for line in p.stdout.splitlines()
                    if line.startswith(
                        (
                            "registered",
                            "no terminal",
                            "received",
                            "cancel result",
                            "stop result",
                            "close result",
                            "kill result",
                            "desktop-stop result",
                            "panel:",
                            "duplicates:",
                            "direct:",
                            "estimate:",
                            "npm:",
                            "nonlocal",
                            "integration OK",
                        )
                    )
                )
            )


def panel(session, method, **params):
    from hermes_cli.plugin_rpc import plugin_rpc_handler

    handler = plugin_rpc_handler("plugin.switchyard." + method)
    assert handler, f"Missing Desktop method {method}"
    return handler(params, session_id=session)


def exercise_moved_project(root, call, session):
    from unittest.mock import patch

    home = Path(os.environ["HERMES_HOME"])
    moved = root.with_name("moved")
    replace = os.replace
    grants = []

    def after_publish(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        path = Path(dst)
        if path.name == "grant.json" and path.is_relative_to(home):
            grants.append(path)
            root.rename(moved)

    try:
        with patch.object(os, "replace", after_publish):
            reply = call("run")
        assert moved.is_dir() and not root.exists()
        (grant,) = grants
        job = grant.parent
        assert reply.get("job_id") == job.name and "process" not in reply, reply
        info = call("status", job_id=job.name)
        assert reply["state"] == info["state"] == "startup_failed", info
        assert (
            info["tree_empty"] and info["exit_code"] is None and "metrics" not in info
        )
        assert info["error"] == reply["error"] and "worktree" in info["error"]
        logs = call("logs", job_id=job.name)
        assert logs["stderr"] == info["error"] and not logs["stdout"]
        assert not logs["output_complete"] and root.name not in str((reply, info, logs))
        (row,) = panel(session, "list")["jobs"]
        assert row["job_id"] == job.name and row["state"] == info["state"]
        assert panel(session, "logs", job_id=job.name) == logs
        assert (job / "owner").is_file() and not (moved / "launched").exists()
        result = (job / "result.json").read_bytes()
    finally:
        if moved.exists():
            moved.rename(root)

    replay = subprocess.run(
        json.loads(grant.read_bytes())["command"],
        cwd=root,
        capture_output=True,
        timeout=10,
    )
    assert replay.returncode == 64 and not (root / "launched").exists()
    assert (job / "result.json").read_bytes() == result
    print("panel: approved workdir moved, startup_failed, replay refused", flush=True)
    return job.name


def check_history(session, ident, info, logs, refused):
    page = panel(session, "list")
    assert not page["limited"]
    rows = {j["job_id"]: j for j in page["jobs"]}
    assert set(rows) == {ident, refused} and rows[refused]["state"] == "startup_failed"
    row = rows[ident]
    assert row["job_id"] == ident and row["recipe"] == "unittest"
    assert row["metrics"] == info["metrics"] and row["state"] == "succeeded"
    assert (
        info["inputs_before_launch"] == row.get("inputs_before_launch") == "unchanged"
    ), row
    assert row.get("leftovers_ended") is False
    assert "approval_fingerprint" not in row
    assert row["submitted_at_unix_s"] > 0 and row["possible_duplicates"] == []
    assert not {"stdout", "stderr", "command", "session", "key"}.intersection(row)
    assert panel(session, "logs", job_id=ident) == logs
    assert panel(session, "cancel", job_id=ident)["state"] == "succeeded"
    assert panel("other", "list", session_id=session)["jobs"] == []
    assert panel(None, "list", session_id=session).get("error")
    for method in ("logs", "cancel"):
        assert panel("other", method, job_id=ident, session_id=session).get("error")
        for bad in (None, 3, {}, "../bad", "f" * 32):
            assert panel(session, method, job_id=bad).get("error")
    print("panel: history and session checks passed", flush=True)


def exercise_duplicates(root, source, call, session, prompts, wait_for, status):
    from terminal_backends.process_registry import process_registry

    gate = root / "release-pair"
    source.write_text(
        "import time,unittest,os\nfrom pathlib import Path\n"
        "class Pair(unittest.TestCase):\n def test_it(self):\n"
        '  print("held",flush=True)\n'
        '  Path(str(os.getpid())+".pair").touch()\n'
        "  until=time.monotonic()+20\n"
        '  while not Path("release-pair").exists() and time.monotonic()<until: time.sleep(.03)\n'
    )
    created = []

    def start():
        reply = call("run")
        assert "job_id" in reply, reply
        created.append(reply)
        wait_for(lambda: len(list(root.glob("*.pair"))) == len(created))
        return reply["job_id"]

    try:
        first = start()
        assert "Possible duplicate" not in prompts[-1]
        second = start()
        assert "Possible duplicate" in prompts[-1] and first[:8] in prompts[-1], (
            prompts[-1]
        )
        assert first != second
        assert first in created[-1]["possible_duplicates"]
        rows = {j["job_id"]: j for j in panel(session, "list")["jobs"]}
        assert rows[first]["possible_duplicates"] == [second] and rows[second][
            "possible_duplicates"
        ] == [first], rows
        assert panel("other", "cancel", job_id=first, session_id=session).get("error")
        assert panel(session, "cancel", job_id=second)["state"] in (
            "stopping",
            "cancelled",
        )
        assert status(second, ["cancelled"])["tree_empty"]
        survivor = next(
            j for j in panel(session, "list")["jobs"] if j["job_id"] == first
        )
        assert survivor["state"] == "running" and survivor["possible_duplicates"] == []
        source.write_text(source.read_text() + "# edited between requests\n")
        third = start()
        assert "Possible duplicate" not in prompts[-1] and not created[-1].get(
            "possible_duplicates"
        )
        assert not any(
            row["possible_duplicates"] for row in panel(session, "list")["jobs"]
        )
        gate.touch()
        assert status(first, ["succeeded"])["inputs"] == "changed"
        assert status(third, ["succeeded"])["inputs"] == "unchanged"
        print(
            "panel: matching checks both launched, one cancelled, edit distinguished",
            flush=True,
        )
    finally:
        gate.touch(exist_ok=True)
        for launch in created:
            process_registry.wait(launch["process"], timeout=8)


def exercise_shared_duplicates(root, source, call, session, prompts, configure):
    from terminal_backends.process_registry import process_registry
    from tools.terminal_tool import set_approval_callback

    peer = "second-private-chat"
    jobs = Path(os.environ["HERMES_HOME"]) / "plugin-data/switchyard/jobs"
    empty = dict(
        project=None,
        recipe="unittest",
        status="no_match_observed",
        this_chat=0,
        other_chats=0,
        limited=False,
    )
    assert call("duplicates") == empty
    selection = dict(project="api", recipe="unittest")
    assert call("duplicates", **selection).get("error")
    configure(
        "plugins.entries.switchyard.settings.projects",
        json.dumps([dict(name="api", path=root.as_posix(), recipes=["unittest"])]),
    )
    for bad in ({}, {"project": "api"}, dict(selection, project="private")):
        assert call("duplicates", **bad).get("error")
    empty.update(selection)
    assert call("duplicates", **selection) == empty
    assert not jobs.exists() and not prompts and not (root / "launched").exists()

    source.write_text(
        "import os, time, unittest\nfrom pathlib import Path\n"
        "class Held(unittest.TestCase):\n def test_check(self):\n"
        "  Path(f'{os.getpid()}.ready').touch()\n"
        "  print('private output', flush=True)\n"
        "  until = time.monotonic() + 60\n"
        "  while not Path('release').exists():\n"
        "   assert time.monotonic() < until\n   time.sleep(.03)\n"
    )
    decision = "once"

    def answer(command, desc, **kwargs):
        prompts.append(desc)
        return decision

    set_approval_callback(answer)
    launched = []

    def start(chat):
        reply = call("run", chat=chat, **selection)
        assert "process" in reply, reply
        launched.append((chat, reply))
        until = time.monotonic() + 10
        while len(list(root.glob("*.ready"))) != len(launched):
            assert time.monotonic() < until, reply
            time.sleep(0.03)
        return reply

    try:
        first = start(session)
        job = first["job_id"]
        assert len(prompts) == 1 and "Possible duplicate" not in prompts[-1]
        possible = dict(empty, status="possible")
        foreign = dict(possible, other_chats=1)
        local = dict(possible, this_chat=1)
        assert call("duplicates", chat=peer, **selection) == foreign
        assert call("duplicates", chat=session, **selection) == local
        assert len(prompts) == 1 and list(jobs.iterdir()) == [jobs / job]
        for op in ("status", "logs", "cancel"):
            assert call(op, chat=peer, job_id=job) == {"error": "Unknown job"}
        assert not panel(peer, "list")["jobs"]
        assert call("status", chat=session, job_id=job)["state"] == "running"

        def private(reply):
            assert "Possible duplicate" in prompts[-1] and "another chat" in prompts[-1]
            for secret in (job[:8], first["process"], session, "private output"):
                assert secret not in str((prompts[-1], reply))

        decision = "deny"
        denied = call("run", chat=peer, **selection)
        assert "error" in denied and len(prompts) == 2
        private(denied)
        assert list(jobs.glob("*/grant.json")) == [jobs / job / "grant.json"]
        assert not panel(peer, "list")["jobs"] and len(list(root.glob("*.ready"))) == 1
        assert call("duplicates", chat=peer, **selection) == foreign
        decision = "once"
        second = start(peer)
        assert len(prompts) == 3 and job != second["job_id"]
        private(second)
        assert not second["possible_duplicates"] and not second["recent_approvals"]
        assert call("duplicates", chat=peer, **selection) == dict(
            possible, this_chat=1, other_chats=1
        )
        for chat, reply in launched:
            (row,) = panel(chat, "list")["jobs"]
            assert row["job_id"] == reply["job_id"] and row["possible_duplicates"] == []

        decision = "deny"
        denied = call("run", chat=peer, **selection)
        assert "error" in denied and len(prompts) == 4
        private(denied)
        assert "Do NOT retry" in denied["detail"] and len(denied["detail"]) <= 500
        assert second["job_id"][:8] in prompts[-1] and "in this chat" in prompts[-1]
        assert len(list(jobs.glob("*/grant.json"))) == 2

        # The legacy launch sample covers this source; shared comparisons must not.
        link = root / "outside-tests.py"
        link.hardlink_to(source)
        assert call("duplicates", chat=peer, **selection) == dict(
            empty, status="unknown", limited=True
        )
        decision = "once"
        third = start(peer)
        assert "another chat" not in prompts[-1] and second["job_id"][:8] in prompts[-1]
        assert third["possible_duplicates"] == [second["job_id"]]
        link.unlink()
    finally:
        (root / "release").touch()
        for _, reply in launched:
            event = process_registry.wait(reply["process"], timeout=10)
            assert event["exit_code"] == 0, event
    for chat, reply in launched:
        info = call("status", chat=chat, job_id=reply["job_id"])
        assert info["state"] == "succeeded" and info["tree_empty"]
        assert call("duplicates", chat=chat, **selection) == empty
    print("duplicates: anonymous warning, denial, fresh run, ownership OK", flush=True)


def exercise_npm(root, call, prompts, status, configure):
    import shutil
    from tools.terminal_tool import set_approval_callback

    config = "plugins.entries.switchyard.settings."
    configure(config + "node_executable", Path(shutil.which("node.exe")).as_posix())
    configure(config + "recipe", "npm-test")
    manifest = root / "package.json"
    scripts = {
        "pretest": "node before.cjs",
        "test": "node check.cjs",
        "posttest": "node after.cjs",
    }
    text = json.dumps({"name": "local-case", "private": True, "scripts": scripts})
    manifest.write_text(text)
    for file in ("before", "check", "after"):
        (root / (file + ".cjs")).write_text(
            f'console.log("{file}-ran");require("fs").appendFileSync("order", "{file} ")'
        )
    with (root / "check.cjs").open("a") as out:
        out.write(';console.log("x".repeat(90000)+"check-ran");console.error("brief")')
    order = root / "order"

    def replace_script(command, desc, **kwargs):
        prompts.append(desc)
        manifest.write_text(text.replace("node before.cjs", "node after.cjs"))
        return "once"

    set_approval_callback(replace_script)
    rejected = call("run")
    assert all(cmd in prompts[-1] for cmd in scripts.values()), prompts[-1]
    assert "error" in rejected and not order.exists(), rejected
    manifest.write_text(text)
    set_approval_callback(lambda *a, **kw: "once")
    accepted = call("run")
    assert "job_id" in accepted, accepted
    result = status(accepted["job_id"], ["succeeded", "failed"])
    logs = call("logs", job_id=accepted["job_id"])
    assert result["state"] == "succeeded" and result["tree_empty"], logs
    assert order.read_text() == "before check after " and "check-ran" in logs["stdout"]
    assert result["recipe"] == "npm-test"
    assert result["metrics"]["total_processes"] >= 4
    assert result["stdout_truncated"] and not result["stderr_truncated"]
    assert (
        logs.get("stdout_truncated") is True and logs.get("stderr_truncated") is False
    ), "missing log truncation metadata"
    assert logs.get("output_complete") is True and "brief" in logs["stderr"]
    print("npm: refused edited lifecycle, fresh approval ran in order", flush=True)


def exercise_registry(root, call, session, prompts, status, configure, deny):
    from tools.terminal_tool import set_approval_callback
    from terminal_backends.process_registry import process_registry
    import shutil

    def approve(command, desc, **kwargs):
        prompts.append(desc)
        return "once"

    key = "plugins.entries.switchyard.settings.projects"
    unsupported = root.with_name("Lee's 雪") / "service"
    other = root.with_name("Lees 雪") / "service"
    shutil.copytree(root, unsupported)
    set_approval_callback(approve)
    assert call("run", project="api", recipe="unittest").get("error")
    configure("plugins.entries.switchyard.settings.project", unsupported.as_posix())
    assert call("projects") == {
        "mode": "single",
        "projects": [{"name": None, "recipes": ["unittest"]}],
    }
    single = [call("run") for _ in range(2)]
    configure("plugins.entries.switchyard.settings.project", root.as_posix())
    projects = [
        {"name": "api", "path": root.as_posix(), "recipes": ["unittest", "vitest"]},
        {"name": "web", "path": other.as_posix(), "recipes": ["unittest"]},
    ]
    with_unsupported = [projects[0], dict(projects[1], path=unsupported.as_posix())]
    configure(key, json.dumps(with_unsupported))
    visible = call("projects")
    assert visible == {
        "mode": "registry",
        "projects": [
            {"name": entry["name"], "recipes": entry["recipes"]} for entry in projects
        ],
    }, visible
    registry = [call("run", project="web", recipe="unittest") for _ in range(2)]
    history = panel(session, "list")["jobs"]
    assert not prompts and not history, (len(prompts), history, single, registry)
    assert not any(Path(os.environ["HERMES_HOME"]).glob("**/jobs/*/session.json"))
    assert not (unsupported / "launched").exists()
    for reply in single + registry:
        assert "worktree path" in reply.get("error", ""), reply
        assert "Lee" not in str(reply)

    set_approval_callback(deny)
    configure(key, json.dumps(projects))
    assert (
        call("projects") == visible
    )  # The corrected checkout need not exist to list it.
    shutil.copytree(unsupported, other)
    configure(
        "plugins.entries.switchyard.settings.node_executable",
        Path(shutil.which("node.exe")).as_posix(),
    )
    (root / "package.json").write_text("{}")
    cli = root / "node_modules/vitest/vitest.mjs"
    cli.parent.mkdir(parents=True)
    cli.write_text('console.log("fixture vitest", ...process.argv.slice(2))')
    for args in (
        {},
        {"project": "api"},
        {"recipe": "unittest"},
        {"project": root.as_posix(), "recipe": "unittest"},
        {"project": "web", "recipe": "vitest"},
        {"project": "api", "recipe": "unittest", "command": "ignored"},
    ):
        assert call("run", **args).get("error"), args
    assert not prompts
    request = {"project": "api", "recipe": "unittest"}
    assert call("run", **request).get("error") and "api" in prompts[-1]
    assert not panel(session, "list")["jobs"]

    for altered in (
        [],
        [projects[1]],
        [dict(projects[0], path=other.as_posix())],
        [dict(projects[0], recipes=["vitest"])],
    ):
        configure(key, json.dumps(projects))

        def edit(command, desc, **kwargs):
            prompts.append(desc)
            configure(key, json.dumps(altered))
            return "once"

        set_approval_callback(edit)
        before = len(prompts)
        refused = call("run", **request)
        assert "error" in refused and len(prompts) == before + 1, refused
        assert not panel(session, "list")["jobs"]
        assert not any((p / "launched").exists() for p in (root, other))

    set_approval_callback(approve)
    configure(key, json.dumps(with_unsupported))
    receipts = []
    for name, recipe, path in (
        ("api", "unittest", root),
        ("web", "unittest", other),
        ("api", "vitest", root),
    ):
        if name == "web":
            configure(key, json.dumps(projects))
        before = len(prompts)
        reply = call("run", project=name, recipe=recipe)
        assert reply.get("project") == name and reply.get("recipe") == recipe, reply
        assert len(prompts) == before + 1 and f"{name} / {recipe}" in prompts[-1]
        assert path.name in prompts[-1] and not reply["possible_duplicates"]
        job = reply["job_id"]
        assert process_registry.wait(reply["process"], timeout=12)["exit_code"] == 0
        info = status(job, ["succeeded"])
        assert (
            info["project"] == name and info["recipe"] == recipe and info["tree_empty"]
        )
        if recipe == "unittest":
            assert (path / "launched").exists()
            (path / "launched").unlink()
        else:
            assert (
                "fixture vitest run --maxWorkers=2"
                in call("logs", job_id=job)["stdout"]
            )
        receipts.append((job, name, recipe))
    configure(key, "[]")
    assert call("projects") == {"mode": "registry", "projects": []}
    assert call("run").get("error") and call("run", **request).get("error")
    rows = panel(session, "list")["jobs"]
    assert sorted((j["job_id"], j["project"], j["recipe"]) for j in rows) == sorted(
        receipts
    )
    assert not panel("other", "list")["jobs"]
    assert call("status", job_id=job)["project"] == "api"
    assert call("cancel", job_id=job)["project"] == "api"
    configure(key, json.dumps([projects[0]]))
    assert call("run").get("error")
    assert len(prompts) == before + 1
    configure(key, json.dumps(projects))
    exercise_registry_overlap(root, other, call, session, status)


def exercise_registry_overlap(root, other, call, session, status):
    from terminal_backends.process_registry import process_registry

    for path in (root, other):
        (path / "tests/test_case.py").write_text(
            "import time, unittest\nfrom pathlib import Path\n"
            "class Held(unittest.TestCase):\n def test_held(self):\n"
            "  Path('ready').touch()\n  until=time.monotonic()+20\n"
            "  while not Path('release').exists() and time.monotonic()<until: time.sleep(.03)\n"
        )
    started = []
    try:
        for project, path in (("api", root), ("web", other)):
            reply = call("run", project=project, recipe="unittest")
            started.append(reply)
            assert not reply["possible_duplicates"] and not reply["recent_approvals"]
            until = time.monotonic() + 10
            while not (path / "ready").exists():
                assert time.monotonic() < until, reply
                time.sleep(0.05)
        first, second = [item["job_id"] for item in started]
        rows = {j["job_id"]: j for j in panel(session, "list")["jobs"]}
        for job in (first, second):
            assert (
                rows[job]["state"] == "running" and not rows[job]["possible_duplicates"]
            )
        assert panel(session, "cancel", job_id=second)["project"] == "web"
        assert status(second, ["cancelled"])["tree_empty"]
        assert call("status", job_id=first)["state"] == "running"
        (root / "release").touch()
        assert status(first, ["succeeded"])["project"] == "api"
    finally:
        for path in (root, other):
            (path / "release").touch(exist_ok=True)
        for item in started:
            if "process" in item:
                process_registry.wait(item["process"], timeout=8)


def exercise_readiness(root, call, session, prompts, configure):
    import msvcrt
    import shutil
    from terminal_backends.process_registry import process_registry
    from tools.terminal_tool import set_approval_callback

    prefix = "plugins.entries.switchyard.settings."
    configure(prefix + "recipe", "vitest")
    failed = call("run")
    assert (
        "node_executable" in failed.get("error", "") and "node.exe" in failed["error"]
    ), failed
    result = call("check")
    assert result == {"ready": False, **failed}, result
    configure(prefix + "recipe", "unittest")
    assert call("check") == {"ready": True, "project": None, "recipe": "unittest"}

    def blocked(fragment, **args):
        result = call("check", **args)
        assert result.get("ready") is False and fragment in result.get("error", ""), (
            result
        )
        assert call("run", **args) == {"error": result["error"]}, result
        assert "trusted project" not in str(result) and "private" not in str(result), (
            result
        )

    blocked("without arguments", project="api", recipe="unittest")
    missing = root.with_name("private-missing")
    entries = [
        dict(
            name="api",
            path=root.as_posix(),
            recipes=["unittest", "vitest", "playwright", "npm-test", "npm-build"],
        ),
        dict(name="other", path=missing.as_posix(), recipes=["unittest"]),
    ]
    configure(prefix + "projects", json.dumps(entries))
    assert len(call("projects")["projects"]) == 2
    blocked("switchyard_projects")
    blocked("switchyard_projects", project="other", recipe="vitest")
    api = dict(project="api", recipe="unittest")
    assert call("check", **api) == {"ready": True, **api}
    blocked("project directory", project="other", recipe="unittest")
    (root / "tests").rename(root / "away")
    blocked("tests/", **api)
    (root / "away").rename(root / "tests")
    assert call("check", **api)["ready"]
    unsupported = root.with_name("private's checkout")
    unsupported.mkdir()
    configure(
        prefix + "projects",
        json.dumps([entries[0], dict(entries[1], path=unsupported.as_posix())]),
    )
    blocked("worktree path", project="other", recipe="unittest")
    configure(prefix + "timeout_seconds", "0")
    blocked("timeout_seconds", **api)
    configure(prefix + "timeout_seconds", "300")

    vitest = dict(project="api", recipe="vitest")
    node = Path(shutil.which("node.exe"))
    for path in ("node.exe", (missing / "node.exe").as_posix(), sys.executable):
        configure(prefix + "node_executable", path)
        blocked("node_executable", **vitest)
    configure(prefix + "node_executable", node.as_posix())
    blocked("package.json", **vitest)
    package = root / "package.json"
    package.write_text("{}")
    blocked("node_modules/vitest/vitest.mjs", **vitest)
    playwright = dict(project="api", recipe="playwright")
    blocked("node_modules/@playwright/test/cli.js", **playwright)
    cli = root / "node_modules/vitest/vitest.mjs"
    cli.parent.mkdir(parents=True)
    cli.write_text('console.log("private script")')
    assert call("check", **vitest) == {"ready": True, **vitest}
    cli.unlink()
    blocked("vitest.mjs", **vitest)
    npm = dict(project="api", recipe="npm-test")
    for data in (
        b'{"invalid":NaN}',
        b"private",
        b"[]",
        b"\xff",
        b"[" * 1200 + b"]" * 1200,
    ):
        package.write_bytes(data)
        blocked("package.json", **npm)
        blocked("package.json", **vitest)
    package.write_text("{}")
    blocked("scripts.test", **npm)
    package.write_text(json.dumps({"scripts": {"test": "echo private", "pretest": 42}}))
    blocked("scripts.pretest", **npm)
    package.write_text(json.dumps({"scripts": {"test": "echo private"}}))
    blocked("scripts.build", project="api", recipe="npm-build")
    assert call("check", **npm) == {"ready": True, **npm}
    (root / ".npmrc").touch()
    blocked(".npmrc", **npm)
    (root / ".npmrc").unlink()
    isolated_node = root / "node.exe"
    isolated_node.touch()
    configure(prefix + "node_executable", isolated_node.as_posix())
    blocked("npm-cli.js", **npm)
    configure(prefix + "node_executable", node.as_posix())

    with package.open("r+b") as handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        blocked("package.json", **npm)
    cli.write_text('console.log("private script")')
    with cli.open("r+b") as handle:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        blocked("vitest.mjs", **vitest)
    configure("terminal.backend", "ssh")
    blocked("local Windows terminal", **api)
    configure("terminal.backend", "local")
    assert call("check", **vitest) == {"ready": True, **vitest}
    assert not prompts and not panel(session, "list")["jobs"]
    assert not (root / "launched").exists()
    assert not any(Path(os.environ["HERMES_HOME"]).glob("**/jobs/*/session.json"))

    # Readiness never authorizes a launch. The corrected selection needs a new decision.
    assert call("run", **vitest).get("error") and len(prompts) == 1
    assert not panel(session, "list")["jobs"]

    def approve(command, desc, **kwargs):
        prompts.append(desc)
        return "once"

    set_approval_callback(approve)
    receipt = call("run", **vitest)
    assert len(prompts) == 2 and "api / vitest" in prompts[-1], receipt
    assert process_registry.wait(receipt["process"], timeout=12)["exit_code"] == 0
    job = receipt["job_id"]
    assert call("status", job_id=job)["state"] == "succeeded"
    assert "private script" in call("logs", job_id=job)["stdout"]
    assert [row["job_id"] for row in panel(session, "list")["jobs"]] == [job]


OVERVIEW_FIELDS = {
    "health",
    "token",
    "sampled_at_unix_s",
    "slot_ceiling",
    "busy",
    "free",
    "waiting",
    "advisory",
}
CAPACITY_FIELDS = OVERVIEW_FIELDS | {
    "cpu_percent",
    "gpu_percent",
    "available_ram_bytes",
    "available_commit_bytes",
}


def exercise_queue_panel(queue, record, row, session, configure):
    from unittest.mock import patch

    # Exercise the SDK handler, including its RpcContext (not a ToolCall).
    assert "error" in panel(None, "workloads", session_id=session, owner=session)
    extra = []
    try:
        stamp = time.time_ns() - 128
        for index in range(127):
            path = queue / f"{stamp + index:020}-{os.getpid()}.json"
            values = (
                dict(record, running=time.time())
                if index == 0
                else dict(record, repo="PRIVATE-other")
            )
            with path.open("xb") as ticket:
                ticket.write(json.dumps(values).encode())
            extra.append(path)
        with patch.object(os, "scandir", wraps=os.scandir) as scans:
            data = panel(
                session,
                "workloads",
                path="PRIVATE-path",
                owner="PRIVATE-owner",
                limit=1,
                state="running",
                job_id=row["id"],
            )
        scanned = [args[0] for args, _ in scans.call_args_list if args]
        assert scanned.count(queue.resolve()) == 1
        assert data["health"] == "ok" and data["slot_ceiling"] == 4
        assert (data["busy"], data["free"], data["waiting"]) == (1, 3, 127)
        assert data["sampled_at_unix_s"] >= record["since"]
        resources = {
            "cpu_percent",
            "gpu_percent",
            "available_ram_bytes",
            "available_commit_bytes",
        }
        assert resources <= set(data)
        assert set(data) == CAPACITY_FIELDS | {"rows"}
        rows = {item["id"]: item for item in data["rows"]}
        assert len(rows) == len(data["rows"]) == 128
        assert rows[row["id"]]["inferred_blocker"] == "repo_conflict"
        assert sum(item["project"] is None for item in rows.values()) == 126
        for item in rows.values():
            fields = {"id", "state", "project", "elapsed_seconds"}
            if item["state"] == "waiting":
                fields.add("inferred_blocker")
            assert set(item) == fields
        for text in (session, "PRIVATE", record["repo"], extra[0].name):
            assert text not in str(data)
        assert not panel(session, "list")["jobs"]
        for action in ("logs", "cancel"):
            assert "error" in panel(session, action, job_id=row["id"])
        extra[-1].write_bytes(b"{")
        partial = panel(session, "workloads")
        assert partial["health"] == "partial" and partial["busy"] is None
        assert len(partial["rows"]) == 127
        assert all(
            item["inferred_blocker"] == "unknown"
            for item in partial["rows"]
            if item["state"] == "waiting"
        )
    finally:
        for path in extra:
            path.unlink()
    configure("plugins.entries.switchyard.settings.projects", "[]")
    retry = panel("another-session", "workloads")
    (anonymous,) = retry["rows"]
    assert anonymous["id"] == row["id"] and anonymous["project"] is None
    print("panel: one scan, 128 rows, partial read and anonymous retry")
    return [data["gpu_percent"], partial["gpu_percent"], retry["gpu_percent"]]


def exercise_observer(root, call, session, prompts, configure):
    queue = Path(os.environ["LOCALAPPDATA"]) / "heavy-queue"
    setting = "plugins.entries.switchyard.settings.history_enabled"
    data = Path(os.environ["HERMES_HOME"]) / "plugin-data/switchyard"
    assert call("history") == {"status": "disabled"}
    assert queue.parent == Path.cwd() / "LOCALAPPDATA" and not os.getenv(
        "HEAVY_QUEUE_DIR"
    )
    assert not queue.exists()
    missing = call("overview")
    assert missing["health"] == "unknown" and missing["busy"] is None, missing
    missing = panel(session, "workloads")
    assert missing["health"] == "unknown" and missing["waiting"] is None
    assert not queue.exists()
    queue.mkdir()
    empty = panel(session, "workloads")
    assert empty["health"] == "ok" and empty["waiting"] == 0 and not empty["rows"]
    assert not (data / "history.sqlite3").exists()
    # The comparison uses only this profile's optional summary. No SSH,
    # ticket changes, remote job handles or persisted peer history.
    comparison = call("compare")
    assert comparison["windows"]["health"] == "ok"
    assert comparison["cachymain"] == {"status": "unavailable"}
    assert "error" in call("compare", path="PRIVATE")
    data.mkdir(parents=True, exist_ok=True)
    peer = data / "cachymain.json"
    sample = dict(
        version=1,
        sampled_at_unix_s=int(time.time()),
        available_ram_bytes=9_000_000_000,
        cpu_percent=48.2,
        logical_cpus=16,
        heavy_busy=True,
    )
    peer.write_text(json.dumps(sample))
    comparison = call("compare")
    assert comparison["cachymain"]["status"] == "fresh", comparison
    assert comparison["cachymain"]["heavy_busy"] is True
    assert "rows" not in comparison["windows"] and not prompts
    peer.write_text(json.dumps(dict(sample, sampled_at_unix_s=int(time.time()) - 90)))
    stale = call("compare")["cachymain"]
    assert stale["status"] == "stale" and "heavy_busy" not in stale
    peer.write_text(json.dumps(dict(sample, notes="PRIVATE")))
    assert call("compare")["cachymain"] == {"status": "unavailable"}
    peer.unlink()
    assert not (data / "history.sqlite3").exists()
    configure(setting, "true")
    for args in ({"hours": 0}, {"hours": 721}, {"hours": True}, {"path": "PRIVATE"}):
        assert "error" in call("history", **args), args
    first = call("history")
    assert first["status"] == "empty" and first["hours"] == 24, first
    configure(
        "plugins.entries.switchyard.settings.projects",
        json.dumps([dict(name="app", path=root.as_posix(), recipes=["unittest"])]),
    )
    record = dict(
        what="PRIVATE-command",
        lane="PRIVATE-lane",
        repo=(root / ".git").as_posix().lower(),
        running=0,
        since=time.time(),
        exclusive=False,
        timeout=1200,
    )
    path = queue / f"{time.time_ns():020}-{os.getpid()}.json"
    with path.open("x+b", buffering=0) as ticket:
        ticket.write(json.dumps(record).encode())
        before = path.read_bytes()
        info = call("overview")
        assert info["health"] == "ok" and info["waiting"] == 1, info
        listing = call("workloads", project="app", state="waiting", limit=1)
        causes = call("blockers")
        capacity = call("capacity")
        waited = call("wait", token=info["token"], timeout_seconds=0.1)
        assert set(info) == OVERVIEW_FIELDS
        assert set(listing) == set(causes) == OVERVIEW_FIELDS | {"rows", "limited"}
        assert set(capacity) == CAPACITY_FIELDS
        assert set(waited) == OVERVIEW_FIELDS | {"outcome"}
        (row,) = listing["rows"]
        assert row["project"] == "app" and causes["rows"][0]["id"] == row["id"]
        assert capacity["slot_ceiling"] == 4 and waited["outcome"] == "timeout", waited
        results = str((info, listing, causes, capacity, waited))
        for text in (session, "PRIVATE", root.name, path.name):
            assert text not in results
        assert call("cancel", job_id=row["id"]).get("error")
        samples = [capacity["gpu_percent"]]
        samples.extend(exercise_queue_panel(queue, record, row, session, configure))
        measured = [gpu for gpu in samples if gpu is not None]
        for gpu in measured:
            assert type(gpu) is float and 0 <= gpu <= 100 and gpu == round(gpu, 1)
        assert "error" in call("workloads", limit=0)
        assert "error" in call("blockers", project="../PRIVATE")
        assert "error" in call("wait", token="PRIVATE")
        history = call("history", hours=720)
        assert history["status"] == "ok", history
        totals = history["totals"]
        assert totals["reads"] == 8 and totals["partial"] == 1, totals
        assert (totals["dashboard_reads"], totals["tool_reads"]) == (3, 5)
        for bucket in history["buckets"]:
            assert bucket["dashboard_reads"] + bucket["tool_reads"] == bucket["reads"]
        assert totals["max_waiting"] == 127 and totals["max_busy"] == 1
        assert totals["ram_samples"] == 4 and totals["commit_samples"] == 4
        assert totals["gpu_samples"] == len(measured)
        assert totals["max_gpu_percent"] == max(measured, default=None)
        if measured:
            mean = sum(measured) / len(measured)
            assert abs(totals["mean_gpu_percent"] - mean) <= 0.050000001
        else:
            assert totals["mean_gpu_percent"] is None
        operations = history["operations"]
        assert {key: value["reads"] for key, value in operations.items()} == {
            "overview": 1,
            "workloads": 1,
            "blockers": 1,
            "capacity": 1,
            "wait": 1,
            "dashboard": 3,
        }
        assert operations["wait"]["mean_latency_ms"] >= 90
        disk = (data / "history.sqlite3").read_bytes()
        private = (session, "PRIVATE", info["token"], row["id"], root.name, path.name)
        for value in private:
            assert value not in str(history) and value.encode() not in disk
        assert not (data / "jobs").exists()
        configure("terminal.backend", "ssh")
        assert "error" in panel(session, "workloads")
        tools = (
            "overview",
            "workloads",
            "blockers",
            "capacity",
            "wait",
            "history",
            "compare",
        )
        for tool in tools:
            args = (
                dict(token=info["token"], timeout_seconds=0) if tool == "wait" else {}
            )
            assert "error" in call(tool, **args)
        configure("terminal.backend", "local")
        assert call("history")["totals"] == totals
        configure(setting, "false")
        assert call("overview")["waiting"] == 1
        assert call("history") == {"status": "disabled"}
        assert (data / "history.sqlite3").read_bytes() == disk
        assert list(queue.iterdir()) == [path] and path.read_bytes() == before
    assert not prompts and not panel(session, "list")["jobs"]
    assert not (root / "launched").exists()


def exercise_history_panel(call, session, prompts, configure):
    from unittest.mock import patch

    queue = Path.cwd() / "private-queue"
    queue.mkdir()
    os.environ["HEAVY_QUEUE_DIR"] = str(queue)
    setting = "plugins.entries.switchyard.settings.history_enabled"
    data = Path(os.environ["HERMES_HOME"]) / "plugin-data/switchyard"
    store = data / "history.sqlite3"

    def compare(**params):
        expected = call("history", **params)
        reply = panel(session, "history", session_id=session, **params)
        if "as_of_unix_s" in expected:
            # The two reads have distinct query times, not distinct samples.
            assert reply["as_of_unix_s"] >= expected["as_of_unix_s"]
            expected["as_of_unix_s"] = reply["as_of_unix_s"]
        assert reply == expected, (reply, expected)
        return reply

    assert panel(session, "history", history_enabled=True) == {"status": "disabled"}
    assert compare() == {"status": "disabled"}
    assert not store.exists()
    configure(setting, "true")
    assert panel(None, "history", session_id=session) == {"error": "No active session"}
    invalid = {"error": "Use a whole number of hours from 1 to 720."}
    for hours in (0, 721):
        assert compare(hours=hours) == invalid
    for hours in (None, True, 1.0, "24", [], {}):
        assert panel(session, "history", hours=hours) == invalid, hours
    assert not store.exists()
    empty = compare()
    assert empty["status"] == "empty" and empty["hours"] == 24

    with patch.object(os, "scandir", wraps=os.scandir) as scans:
        assert call("overview")["health"] == "ok"
        assert panel(session, "workloads")["health"] == "ok"
        root = queue.resolve()
        scans.assert_any_call(root)
        scans.reset_mock()
        for hours in (1, 24, 168, 720):
            result = compare(hours=hours)
            assert result["status"] == "ok" and result["hours"] == hours
            totals = result["totals"]
            assert (totals["tool_reads"], totals["dashboard_reads"]) == (1, 1)
        assert not any(args == (root,) for args, _ in scans.call_args_list)

    configure("terminal.backend", "ssh")
    assert compare() == {"error": "Switchyard requires a local Windows terminal"}
    configure("terminal.backend", "local")
    sidecar = data / "history.sqlite3-wal"
    sidecar.touch(exist_ok=False)
    try:
        assert compare() == {
            "status": "unavailable",
            "error": "Observation history unavailable.",
        }
    finally:
        sidecar.unlink()
    assert compare()["totals"] == totals
    configure(setting, "false")
    assert compare() == {"status": "disabled"}
    assert not prompts and not (data / "jobs").exists()


def exercise():
    # Never run test-only configuration or approval callbacks in a live profile.
    tmp = Path.cwd()
    if (
        not tmp.name.startswith("sy-")
        or Path(os.environ["HERMES_HOME"]).resolve() != tmp / "HERMES_HOME"
        or Path.home() != tmp / "USERPROFILE"
        or any((tmp / "HERMES_HOME").iterdir())
    ):
        raise RuntimeError("This fixture requires an empty isolated test home")
    import model_tools  # noqa: F401 -- registers the real terminal tool
    from gateway.session_context import set_session_vars
    from hermes_cli.config import set_config_value
    from hermes_cli.plugins import get_plugin_manager, invoke_hook
    from hermes_cli.plugins_manifest import parse_manifest_file
    from tools.calls import handle_function_call
    from tools.registry import registry
    from tools.terminal_tool import set_approval_callback

    set_session_vars(
        platform="cli",
        session_key="sy-local-route",
        session_id="switchyard-local-check",
    )
    root = Path.cwd() / "trusted project"
    (root / "tests").mkdir(parents=True)
    source = root / "tests/test_case.py"
    source.write_text(
        'import unittest\nfrom pathlib import Path\nclass Case(unittest.TestCase):\n def test_it(self):\n  Path("launched").touch()\n  print("Hello from Hermes")\n'
    )
    set_config_value("plugins.entries.switchyard.settings.project", root.as_posix())
    set_config_value("terminal.backend", "local")
    mgr = get_plugin_manager()
    assert Path(mgr.scope_key).resolve() == Path(os.environ["HERMES_HOME"]).resolve()
    assert (PLUGIN / "plugin.yaml").exists(), "Missing Switchyard plugin manifest"
    manifest = parse_manifest_file(PLUGIN / "plugin.yaml", PLUGIN, "user", "")
    mgr._load_plugin(manifest)
    sy = [n for n in registry.get_all_tool_names() if n.startswith("switchyard_")]
    print("registered", sy, flush=True)
    assert "switchyard_run" in sy, [x.error for x in mgr.failed_loads()]
    assert sorted(sy) == [
        "switchyard_blockers",
        "switchyard_cancel",
        "switchyard_capacity",
        "switchyard_check",
        "switchyard_compare",
        "switchyard_direct",
        "switchyard_duplicates",
        "switchyard_estimate",
        "switchyard_history",
        "switchyard_logs",
        "switchyard_overview",
        "switchyard_placement",
        "switchyard_predict",
        "switchyard_projects",
        "switchyard_run",
        "switchyard_shadow",
        "switchyard_status",
        "switchyard_wait",
        "switchyard_workloads",
    ], sy
    session = "switchyard-local-check"

    def call(op, *, chat=None, **args):
        if chat is not None:
            set_session_vars(
                platform="cli", session_key="route-" + chat, session_id=chat
            )
        raw = handle_function_call(
            "switchyard_" + op,
            args,
            session_id=chat if chat is not None else session,
            task_id="sy-profile-test",
            tool_call_id=os.urandom(6).hex(),
            enabled_tools=sy + ["terminal", "process_manage"],
        )
        return json.loads(raw) if isinstance(raw, str) else raw

    prompts = []
    choice = "deny"

    def answer(command, desc, **kwargs):
        prompts.append(desc)
        print("approval", choice, desc[:185], flush=True)
        return choice

    set_approval_callback(answer)

    def status(job, states):
        until = time.monotonic() + 15
        while True:
            a = call("status", job_id=job)
            if a.get("state") in states:
                return a
            if "error" in a or time.monotonic() >= until:
                raise AssertionError(str(a)[:500])
            time.sleep(0.08)

    if sys.argv[1:] == ["direct"]:
        from terminal_backends.process_registry import process_registry

        cli = [sys.executable, "-I", "-B", str(PLUGIN / "track.py")]

        def operator(*args):
            return subprocess.run(
                cli + list(args), check=True, timeout=15, capture_output=True
            )

        assert call("direct") == {"status": "disabled"}
        assert call("shadow") == {"status": "disabled"}
        assert "error" in call("shadow", seconds=3)
        assert "error" in call("direct", command="invalid")
        selection = {"source": "terminal", "kind": "build"}
        assert call("predict", **selection) == {"status": "disabled"}
        assert "error" in call("predict", **selection, command="invalid")
        assert "error" in call("predict", kind="build")
        assert "error" in call("predict", source="switchyard", kind="build")
        operator("enable")
        assert call("direct")["groups"] == []
        assert call("shadow") == {"status": "empty"}
        window = subprocess.Popen(
            cli + ["shadow", "--seconds", "7"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        worker = None
        release = Path("release-shadow")
        try:
            assert (
                window.stderr.readline().strip()
                == b"Observing direct starts. No work will be delayed."
            )
            # Keep the measured worker alive through the closing snapshot. Its
            # final telemetry write is best effort and not a completion signal.
            worker = subprocess.Popen(
                cli
                + [
                    "run",
                    "--kind",
                    "render",
                    "--",
                    sys.executable,
                    "-I",
                    "-c",
                    "import time\nfrom pathlib import Path\n"
                    "end=time.monotonic()+28\n"
                    "while not Path('release-shadow').exists() and time.monotonic()<end:time.sleep(.04)\n"
                    "assert Path('release-shadow').exists()\n",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            until = time.monotonic() + 12
            while True:
                live = call("direct")
                if (
                    live.get("running") == 1
                    and live["groups"][0]["process_samples"] == 1
                ):
                    break
                assert (
                    time.monotonic() < until
                    and worker.poll() is None
                    and window.poll() is None
                ), live
                time.sleep(0.08)
            assert window.poll() is None, live
            output, errors = window.communicate(timeout=15)
            assert window.returncode == 0, errors
            assert worker.poll() is None
        finally:
            release.touch()
            if window.poll() is None:
                window.kill()
                window.wait(timeout=5)
            if worker is not None:
                _, stderr = worker.communicate(timeout=10)
                assert worker.returncode == 0, stderr
        shared = call("shadow", chat="peer-shadow")
        assert json.loads(output) == shared == json.loads(operator("shadow").stdout), (
            shared
        )
        assert (
            shared["excluded"] == 0
            and len(shared["groups"]) == 1
            and shared["groups"][0]["decision"] == "unknown"
            and shared["groups"][0]["count"] == 1
        ), shared
        assert call("shadow", chat=session) == shared and not prompts
        set_session_vars(platform="telegram", session_key="remote", session_id=session)
        assert call("shadow") == {"status": "unavailable"}
        assert call("shadow", chat=session) == shared
        operator("disable")
        operator("enable")
        assert call("shadow") == {"status": "empty"}
        assert "error" in call("run")  # No decision, no measurement.
        assert call("direct")["groups"] == []
        choice = "once"
        source.write_text(
            "import unittest,time\nfrom pathlib import Path\nclass Case(unittest.TestCase):\n"
            ' def test_it(self):\n  print("PRIVATE-OUTPUT")\n  Path("launched").touch()\n'
            '  end=time.monotonic()+25\n  while not Path("done").exists() and time.monotonic()<end:time.sleep(.03)\n'
        )
        receipt = call("run")
        job = receipt["job_id"]
        other = "direct-peer"
        try:
            until = time.monotonic() + 15
            while not (root / "launched").exists():
                assert time.monotonic() < until
                time.sleep(0.05)
            # The check and telemetry run independently after process creation.
            while True:
                seen = call("direct", chat=other)
                if seen.get("running") == 1 and not seen["limited"]:
                    break
                assert time.monotonic() < until, seen
                time.sleep(0.05)
            assert call("cancel", chat=other, job_id=job) == {"error": "Unknown job"}
            assert call("status", chat=other, job_id=job) == {"error": "Unknown job"}
            cmd = operator(
                "run",
                "--kind",
                "build",
                "--",
                sys.executable,
                "-I",
                "-c",
                "print('PRIVATE-COMMAND')",
            )
            assert cmd.stdout.strip() == b"PRIVATE-COMMAND"
            both = call("direct", chat=session)
            assert both["running"] == 1 and len(both["groups"]) == 2, both
        finally:
            (root / "done").touch()
            event = process_registry.wait(receipt["process"], timeout=12)
        assert event["exit_code"] == 0
        result = call("status", chat=session, job_id=job)
        assert result["tree_empty"] and result["state"] == "succeeded"
        final = call("direct", chat=other)
        assert final["running"] == 0 and not final["limited"], final
        groups = {g["source"]: g for g in final["groups"]}
        assert (
            groups["terminal"]["kind"] == "build"
            and groups["switchyard"]["kind"] == "unittest"
        )
        assert all(
            g["state"] == "succeeded" and g["count"] == 1 for g in groups.values()
        )
        assert (
            groups["switchyard"]["cpu_seconds_sum"] == result["metrics"]["cpu_seconds"]
        )
        assert (
            groups["switchyard"]["max_peak_commit_bytes"]
            == result["metrics"]["peak_commit_bytes"]
        )
        assert not any(
            s in str((seen, both, final))
            for s in (job, receipt["process"], root.name, session, other, "PRIVATE-")
        )
        assert len(prompts) == 2
        assert call("predict", chat=session, **selection)["samples"] == 1
        for _ in range(2):
            operator(
                "run",
                "--kind",
                "build",
                "--",
                sys.executable,
                "-I",
                "-c",
                "print('PRIVATE-SAMPLE')",
            )
        prediction = call("predict", chat=other, **selection)
        assert prediction["status"] == "estimated" and prediction["samples"] == 3, (
            prediction
        )
        assert prediction == json.loads(operator("predict", "--kind", "build").stdout)
        assert call("predict", source="switchyard", kind="unittest")["samples"] == 1
        assert not any(
            s in str(prediction)
            for s in (job, receipt["process"], session, other, root.name, "PRIVATE-")
        )
        final = call("direct", chat=session)
        for platform in (
            "telegram",
            "discord",
            "cron",
            "",
            "tui",
            "desktop",
            "local",
            "cli",
        ):
            set_session_vars(
                platform=platform, session_key="sy-local-route", session_id=session
            )
            report = call("direct")
            forecast = call("predict", **selection)
            if platform in ("cli", "local", "tui", "desktop"):
                assert report == final, (platform, report)
                assert forecast == prediction
            else:
                assert report == {"status": "unavailable"}, (platform, report)
                assert forecast == {"status": "unavailable"}
        operator("disable")
        assert call("direct") == {"status": "disabled"}
        assert call("predict", **selection) == {"status": "disabled"}
        operator("enable")
        assert call("direct")["groups"] == []
        assert call("predict", **selection)["samples"] == 0 and len(prompts) == 2
        assert call("status", chat=session, job_id=job) == result
        print(
            "direct: explicit opt-in, simultaneous sources, privacy, counters and opt-out OK"
        )
        print("integration OK")
        return
    if sys.argv[1:] == ["estimate"]:
        from terminal_backends.process_registry import process_registry

        setting = "plugins.entries.switchyard.settings.history_enabled"
        assert call("estimate") == {"status": "disabled"}
        assert call("placement")["windows_timing"] == {"status": "disabled"}
        assert "error" in call("placement", machine="auto")
        set_config_value(setting, "true")
        assert "error" in call("estimate", duration=1)
        empty = call("estimate")
        assert empty["samples"] == 0 and empty["status"] == "insufficient_history"
        assert not prompts and not (root / "launched").exists()
        choice = "once"
        durations, ids = [], []
        for count in range(1, 5):
            receipt = call("run")
            ids.append(receipt["job_id"])
            assert (
                process_registry.wait(receipt["process"], timeout=15)["exit_code"] == 0
            )
            metrics = status(ids[-1], ["succeeded"])["metrics"]
            durations.append(metrics["elapsed_seconds"])
            estimate = call("estimate")
            assert estimate["samples"] == count, estimate
            if count < 3:
                assert (
                    estimate["status"] == "insufficient_history"
                    and estimate["total_s"] is None
                )
        assert (
            estimate["status"] == "estimated"
            and estimate["queue_wait"] == "not_applicable"
        )
        assert estimate["execution_s"]["min"] == min(durations)
        assert estimate["execution_s"]["max"] == max(durations)
        assert estimate["startup_wait_s"]["min"] >= 0
        advice = call("placement")
        assert advice["windows_timing"] == estimate
        assert advice["recommendation"] in ("windows", "wait", "unknown")
        assert advice["cachymain"] == {"status": "unavailable"}
        assert not any(
            s in str(advice) for s in (*ids, session, root.name, "Hello from Hermes")
        )
        jobs = Path(os.environ["HERMES_HOME"]) / "plugin-data/switchyard/jobs"
        slow = jobs / ids[durations.index(max(durations))]
        grant = slow / "grant.json"
        saved = grant.read_bytes()
        grant.unlink()
        try:
            damaged = call("estimate")
            assert damaged["status"] == "incomplete" and damaged["samples"] == 3, (
                damaged
            )
            assert damaged["execution_s"] is None and damaged["total_s"] is None
            assert call("status", job_id=slow.name)["state"] == "succeeded"
        finally:
            grant.write_bytes(saved)
        assert call("estimate") == estimate
        choice = "deny"
        assert "error" in call("run")
        (declined,) = [p for p in jobs.iterdir() if p.name not in ids]
        meta = declined / "session.json"
        legacy = json.loads(meta.read_bytes())
        assert legacy.pop("project") is None
        meta.write_text(json.dumps(legacy), encoding="utf8")
        assert call("estimate") == estimate
        assert legacy.pop("recipe") == "unittest"
        meta.write_text(json.dumps(legacy), encoding="utf8")
        assert call("estimate") == estimate
        assert not any(
            s in str(estimate) for s in (*ids, session, root.name, "Hello from Hermes")
        )
        assert call("estimate") == estimate
        session = "different-session"
        assert call("estimate") == empty
        assert call("placement")["windows_timing"] == empty
        session = "switchyard-local-check"
        original = source.read_bytes()
        source.write_bytes(original + b"# edited\n")
        assert call("estimate") == empty
        assert call("placement")["windows_timing"] == empty
        source.write_bytes(original)
        assert call("estimate") == estimate
        assert call("placement")["windows_timing"] == estimate
        assert len(prompts) == 5 and len(panel(session, "list")["jobs"]) == 4
        assert call("history")["status"] == "empty"
        set_config_value(setting, "false")
        assert call("estimate") == {"status": "disabled"}
        print("estimate: measured ranges, privacy, edit and recovery OK")
        print("integration OK")
        return
    if sys.argv[1:] == ["duplicates"]:
        exercise_shared_duplicates(
            root, source, call, session, prompts, set_config_value
        )
        print("integration OK")
        return
    if sys.argv[1:] == ["observe"]:
        exercise_observer(root, call, session, prompts, set_config_value)
        print("integration OK")
        return
    if sys.argv[1:] == ["history"]:
        exercise_history_panel(call, session, prompts, set_config_value)
        print("integration OK")
        return
    if sys.argv[1:] == ["readiness"]:
        exercise_readiness(root, call, session, prompts, set_config_value)
        print("integration OK")
        return
    if sys.argv[1:] == ["registry"]:
        exercise_registry(
            root, call, session, prompts, status, set_config_value, answer
        )
        print("integration OK")
        return
    denied = call("run")
    print("denied", str(denied)[:240], flush=True)
    assert (
        "error" in denied
        and prompts
        and "unittest" in prompts[0]
        and str(root.name) in prompts[0]
        and not (root / "launched").exists()
    )
    assert "job_id" not in denied and not panel(session, "list")["jobs"]
    choice = "once"
    refused = exercise_moved_project(root, call, session)
    previous = len(prompts)
    choice = "always"
    accepted = call("run")
    print("accepted", str(accepted)[:550], flush=True)
    assert accepted["job_id"] != refused and len(prompts) > previous

    info = status(accepted["job_id"], ["succeeded"])
    print("normal", str(info)[:220], flush=True)
    assert info["tree_empty"] and (root / "launched").exists()
    assert info["metrics"]["elapsed_seconds"] > 0
    assert info["metrics"]["total_processes"] >= 1
    assert info["metrics"]["cpu_seconds"] >= 0
    assert info["metrics"]["peak_commit_bytes"] > 0
    assert "Hello from Hermes" in call("logs", job_id=accepted["job_id"])["stdout"]
    import psutil
    from terminal_backends.process_registry import process_registry

    notice = process_registry.completion_queue.get(timeout=12)
    assert (
        notice["session_id"] == accepted["process"]
        and notice["exit_code"] == 0
        and accepted["job_id"] in notice["output"]
    ), notice
    assert "metrics:" in notice["output"], notice
    assert json.loads(notice["output"].split("metrics:")[-1]) == info["metrics"]
    print("received Hermes completion event", flush=True)
    event = process_registry.wait(accepted["process"], timeout=12)
    print("process outcome", str(event)[:180], flush=True)
    assert event["exit_code"] == 0 and accepted["job_id"] in event["output"]
    assert call("status", job_id=accepted["job_id"]) == info
    assert call("logs", job_id="../bad").get("error")
    check_history(
        session,
        accepted["job_id"],
        info,
        call("logs", job_id=accepted["job_id"]),
        refused,
    )
    (root / "launched").unlink()
    choice = "deny"
    previous = len(prompts)
    set_config_value("plugins.entries.switchyard.settings.timeout_seconds", "45")
    assert call("run").get("error") and len(prompts) > previous and "45s" in prompts[-1]
    assert not (root / "launched").exists()
    choice = "once"
    session = "different-session"
    assert call("status", job_id=accepted["job_id"]) == {"error": "Unknown job"}
    assert call("logs", job_id=accepted["job_id"]).get("error")
    assert call("cancel", job_id=accepted["job_id"]).get("error")
    session = "switchyard-local-check"
    blocked = handle_function_call(
        "switchyard_run",
        {},
        session_id=session,
        task_id="sy-profile-test",
        enabled_tools=sy,
    )
    assert "error" in str(blocked) and not (root / "launched").exists(), blocked
    print("no terminal grant: denied", flush=True)

    def wait_for(pred):
        until = time.monotonic() + 12
        while not pred():
            if time.monotonic() > until:
                raise AssertionError("no event before deadline")
            time.sleep(0.03)

    exercise_duplicates(root, source, call, session, prompts, wait_for, status)
    worker = "import time,os,sys\nfrom pathlib import Path\np=Path(sys.argv[1]);p.with_suffix('.pid').write_text(str(os.getpid()))\nuntil=time.monotonic()+23\nwhile time.monotonic()<until:\n for suffix in ['ready','probe','beforestop']:\n  if Path(suffix).exists():p.with_suffix('.'+suffix).touch()\n time.sleep(.03)\n"
    (root / "worker.py").write_text(worker)
    source.write_text(
        'import unittest,sys,subprocess\nclass T(unittest.TestCase):\n def test_tree(self):\n  subprocess.run([sys.executable,"-I","worker.py","owned"],check=True)\n'
    )
    for action in ["cancel", "stop", "close", "kill", "desktop-stop"]:
        for old in [
            "owned.ready",
            "owned.beforestop",
            "beforestop",
            "other.ready",
            "probe",
            "other.probe",
            "owned.probe",
        ]:
            (root / old).unlink(missing_ok=True)
        (root / "ready").touch()
        control = subprocess.Popen(
            [sys.executable, "-I", "worker.py", "other"], cwd=root
        )
        try:
            a = call("run")
            print(action, "start", a, flush=True)
            ident = a["job_id"]
            wait_for(
                lambda: (
                    (root / "owned.ready").exists() and (root / "other.ready").exists()
                )
            )
            pid = int((root / "owned.pid").read_text())
            assert psutil.pid_exists(pid)
            if action == "cancel":
                call("cancel", job_id=ident)
                call("cancel", job_id=ident)
            elif action == "stop":
                invoke_hook(
                    "agent_loop_stopped",
                    session_key="sy-local-route",
                    platform="cli",
                    reason="stop",
                    invalidation_reason="stop",
                )
            elif action == "desktop-stop":
                # The canonical Desktop gateway can end an interrupted turn
                # without a separate agent_loop_stopped notification.
                from agent.turn_observer_lifecycle import (
                    mark_turn_started,
                    observe_turn_completion,
                )
                from types import SimpleNamespace

                def finish_interrupted(owner):
                    agent = SimpleNamespace(session_id=owner)
                    try:
                        with observe_turn_completion(agent):
                            mark_turn_started(
                                agent,
                                turn_id="pilot",
                                session_id=owner,
                                task_id="sy-local-route",
                                platform="desktop",
                            )
                            raise InterruptedError("test stop")
                    except InterruptedError:
                        pass

                finish_interrupted("unrelated-session")
                invoke_hook(
                    "on_session_end",
                    session_id=session,
                    platform="desktop",
                    turn_id="normal",
                    completed=True,
                    interrupted=False,
                    turn_exit_reason="completed",
                )
                (root / "beforestop").touch()
                wait_for(lambda: (root / "owned.beforestop").exists())
                assert call("status", job_id=ident)["state"] == "running"
                finish_interrupted(session)
                if call("status", job_id=ident)["state"] not in (
                    "stopping",
                    "cancelled",
                ):
                    call("cancel", job_id=ident)
                    process_registry.wait(a["process"], timeout=8)
                    raise AssertionError("interrupted turn left job running")
            elif action == "close":
                invoke_hook(
                    "on_session_finalize",
                    session_id=session,
                    platform="cli",
                    reason="shutdown",
                )
            else:
                print(
                    "kill",
                    str(process_registry.kill_process(a["process"]))[:220],
                    flush=True,
                )
            result = status(ident, ["cancelled", "cleanup_unverified"])
            wait_for(lambda: not psutil.pid_exists(pid))
            (root / "probe").touch()
            wait_for(lambda: (root / "other.probe").exists())
            assert not (root / "owned.probe").exists()
            print(
                action,
                "result",
                result["state"],
                result["tree_empty"],
                "control yes, owned gone",
                flush=True,
            )
            if action != "kill":
                assert result["state"] == "cancelled" and result["tree_empty"]
                assert result["metrics"]["total_processes"] >= 2
            process_registry.wait(a["process"], timeout=8)
        finally:
            control.kill()
            control.wait(5)
    exercise_npm(root, call, prompts, status, set_config_value)
    set_approval_callback(answer)
    count = len(prompts)
    set_config_value("terminal.backend", "ssh")
    response = call("run")
    print("nonlocal", str(response)[:180], flush=True)
    assert "error" in response and len(prompts) == count
    print("integration OK")


if __name__ == "__main__" and sys.argv[1:] in (
    ["fixture"],
    ["direct"],
    ["estimate"],
    ["duplicates"],
    ["registry"],
    ["readiness"],
    ["observe"],
    ["history"],
):
    exercise()
