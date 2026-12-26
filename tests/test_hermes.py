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
            env.update(
                PYTHONUTF8="1",
                PYTHONDONTWRITEBYTECODE="1",
                HERMES_INTERACTIVE="1",
                MSYS2_ARG_CONV_EXCL="*",
            )
            p = subprocess.run(
                [sys.executable, "-B", __file__, "fixture"],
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
    session = "switchyard-local-check"

    def call(op, **args):
        raw = handle_function_call(
            "switchyard_" + op,
            args,
            session_id=session,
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

    def status(job, states):
        until = time.monotonic() + 15
        while True:
            a = call("status", job_id=job)
            if a.get("state") in states:
                return a
            if "error" in a or time.monotonic() >= until:
                raise AssertionError(str(a)[:500])
            time.sleep(0.08)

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


if __name__ == "__main__" and sys.argv[1:] == ["fixture"]:
    exercise()
