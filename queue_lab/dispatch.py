"""One queue slot, one disposable Hermes process. Invoked by RecipeHost only."""

import json
import os
import shutil
import sys
from pathlib import Path
from time import monotonic, sleep


SLOT = Path.cwd()
PLUGIN = Path(__file__).resolve().parents[1] / "switchyard"


def publish(name, value):
    tmp = SLOT / (name + ".tmp")
    tmp.write_text(json.dumps(value), encoding="utf8")
    tmp.replace(SLOT / name)


def isolate():
    # Native launch already strips caller credentials and profile variables.
    # Isolate all remaining user state before importing any Hermes modules.
    for key in (
        "HERMES_HOME",
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "TMP",
        "TEMP",
        "TMPDIR",
    ):
        folder = SLOT / key
        folder.mkdir()
        os.environ[key] = str(folder)
    os.environ.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        HERMES_INTERACTIVE="1",
        MSYS2_ARG_CONV_EXCL="*",
    )


def read_evidence(read, *required):
    """Retry only observations, never a launch, decision or cancellation."""
    until = monotonic() + 2
    while True:
        try:
            row = read()
        except Exception:
            # A tool can raise on transport loss or return an error record
            # when Windows temporarily prevents the ownership check.
            row = None
        if isinstance(row, dict) and all(key in row for key in required):
            return row
        if monotonic() >= until:
            return {}
        sleep(0.06)


def recover_receipt(session, project, recipe):
    # Each worker owns a fresh home and one session. Never select the newest
    # job, retry a launch, or infer execution from an approval alone.
    from hermes_cli.plugin_rpc import plugin_rpc_handler

    listing = plugin_rpc_handler("plugin.switchyard.list")
    page = listing({}, session_id=session)
    if page.get("limited") is False and len(page["jobs"]) == 1:
        job = page["jobs"][0]
        if job.get("project") == project and job.get("recipe") == recipe:
            return job


def dispatch(project, recipe, seconds):
    if os.environ.get("HERMES_HOME") != str(SLOT / "HERMES_HOME"):
        raise RuntimeError("Expected an isolated home")
    from gateway.session_context import set_session_vars
    from hermes_cli.config import set_config_value
    from hermes_cli.plugins import get_plugin_manager
    from hermes_cli.plugins_manifest import parse_manifest_file
    from tools.calls import handle_function_call
    from tools.registry import registry
    from tools.terminal_tool import set_approval_callback
    from terminal_backends.process_registry import process_registry

    session = "queue-lab-" + os.urandom(8).hex()
    set_session_vars(platform="cli", session_key=session, session_id=session)
    root = SLOT.parent / project
    set_config_value("terminal.backend", "local")
    prefix = "plugins.entries.switchyard.settings."
    set_config_value(
        prefix + "projects",
        json.dumps([dict(name=project, path=root.as_posix(), recipes=[recipe])]),
    )
    set_config_value(prefix + "timeout_seconds", seconds)
    if recipe != "unittest":
        set_config_value(
            prefix + "node_executable", Path(shutil.which("node.exe")).as_posix()
        )
    manager = get_plugin_manager()
    if Path(manager.scope_key).resolve() != (SLOT / "HERMES_HOME").resolve():
        raise RuntimeError("Expected an isolated home")
    manager._load_plugin(
        parse_manifest_file(PLUGIN / "plugin.yaml", PLUGIN, "user", "")
    )
    enabled = [
        name for name in registry.get_all_tool_names() if name.startswith("switchyard_")
    ]

    def call(op, **args):
        raw = handle_function_call(
            "switchyard_" + op,
            args,
            session_id=session,
            task_id=session,
            tool_call_id=os.urandom(6).hex(),
            enabled_tools=enabled + ["terminal", "process_manage"],
        )
        return json.loads(raw) if isinstance(raw, str) else raw

    choice = None

    def answer(command, desc, **kwargs):
        nonlocal choice
        if (
            choice is not None
            or f"Switchyard {project} / {recipe}:" not in desc
            or str(root) not in desc
        ):
            return "deny"
        deadline = monotonic() + 60
        publish("prompt.json", {"text": desc, "until": deadline})
        while monotonic() < deadline:
            if (SLOT / "stop").exists():
                choice = "deny"
                return choice
            try:
                action = (SLOT / "decision").read_text(encoding="ascii")
            except (FileNotFoundError, PermissionError):
                # A newly renamed file can still be locked on Windows.
                action = ""
            if action in ("once", "deny"):
                choice = action
                return action
            sleep(0.025)
        choice = "expired"
        return "deny"

    set_approval_callback(answer)
    try:
        receipt = call("run", project=project, recipe=recipe)
    except Exception:
        if choice != "once":
            raise
        receipt = None
    if choice != "once":
        return {
            "state": {"deny": "denied", "expired": "approval_expired"}.get(
                choice, "refused"
            )
        }
    receipt = receipt if isinstance(receipt, dict) else {}
    job_id = receipt.get("job_id")
    if not job_id:
        (SLOT / "reconciling").touch()
        recovered = read_evidence(
            lambda: recover_receipt(session, project, recipe), "job_id"
        )
        job_id = recovered.get("job_id")
        if not job_id:
            if (
                receipt.get("error")
                == "No matching approval for the current project; no test authorized"
            ):
                return {"state": "refused"}
            return {"state": "unconfirmed"}

    # A recovered job need not have a terminal process receipt. Follow the
    # same status and cancellation path either way, until a final record.
    started = monotonic()
    stopping = False
    process = receipt.get("process")
    unverified_until = None
    while monotonic() < started + 40:
        info = read_evidence(
            lambda: call("status", job_id=job_id), "project", "recipe", "state"
        )
        if (
            info.get("job_id", job_id) != job_id
            or info.get("project") != project
            or info.get("recipe") != recipe
            or not info.get("state")
        ):
            return {"state": "unconfirmed"}
        # A grant without a supervisor is not proof of launch. Don't hold
        # the dispatcher for the grant's entire lifetime on an early exit.
        if info.get("state") == "starting" and monotonic() >= started + 8:
            return {"state": "unconfirmed"}
        # An unreadable grant before the supervisor takes its lease looks
        # like a lost supervisor. Only the same job can settle that ambiguity.
        provisional = (
            info["state"] == "cleanup_unverified"
            and info.get("exit_code") is None
            and info.get("tree_empty") is None
            and info.get("output_complete") is None
        )
        if provisional:
            if not process:
                if unverified_until is None:
                    unverified_until = monotonic() + 2
                elif monotonic() >= unverified_until:
                    break
        elif info["state"] not in ("starting", "running", "stopping"):
            break
        else:
            unverified_until = None
        if info["state"] == "running" and not (SLOT / "launched.json").exists():
            publish("launched.json", job_id)
        if not stopping and (SLOT / "stop").exists():
            call("cancel", job_id=job_id)
            stopping = True
        if provisional and process:
            # Keep Stop responsive and read status again even after exit.
            if process_registry.wait(process, timeout=1).get("status") != "timeout":
                process = None
        else:
            sleep(0.06)
    else:
        return {"state": "unconfirmed"}
    if process:
        process_registry.wait(process, timeout=8)
    logs = read_evidence(lambda: call("logs", job_id=job_id), "stdout", "stderr")
    return dict(
        job_id=job_id,
        state=info["state"],
        exit_code=info.get("exit_code"),
        tree_empty=info.get("tree_empty"),
        metrics=info.get("metrics"),
        inputs_before_launch=info.get("inputs_before_launch"),
        inputs=info.get("inputs"),
        output_complete=logs.get("output_complete"),
        stdout=logs.get("stdout", "")[-400:],
        stderr=logs.get("stderr", "")[-400:],
    )


if __name__ == "__main__":
    # Avoid creating a profile or writing a result in the caller's checkout
    # if this helper is accidentally run instead of the demo.
    if (
        not sys.flags.isolated
        or not SLOT.name.isdecimal()
        or not SLOT.parent.name.startswith("queue-")
        or len(sys.argv) != 4
        or sys.argv[1] not in ("api", "slow", "web")
        or any(SLOT.iterdir())
    ):
        sys.exit("Use python -m queue_lab.recipe_demo from the worktree root")
    try:
        isolate()
        publish("check.json", dispatch(*sys.argv[1:]))
    except Exception as exc:
        publish("check.json", {"state": "dispatch_failed", "error": type(exc).__name__})
