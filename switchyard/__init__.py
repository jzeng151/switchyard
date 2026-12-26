"""Switchyard: one explicitly approved, local, session-owned test recipe."""

import json
import shlex
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from hermes_sdk import Plugin, ToolCall, hooks

from . import duplicates, panel, runner

plugin = Plugin()


def project(services):
    if (
        sys.platform != "win32"
        or services.host_settings.get("terminal.backend") != "local"
    ):
        raise ValueError("Switchyard requires a local Windows terminal")
    path = Path(services.settings.get("project", "") or "")
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError("Configure one absolute local project first")
    root = path.resolve(strict=True)
    if root.drive.startswith("\\\\"):
        raise ValueError("Expected a local project")
    if services.policy.check_read(root) or services.policy.check_write(root):
        raise ValueError("Hermes policy rejected this worktree")
    seconds = int(services.settings.get("timeout_seconds", 300))
    if not 1 <= seconds <= 3600:
        raise ValueError("Invalid timeout")
    plan = runner.resolve(
        root,
        services.settings.get("recipe", "unittest"),
        services.settings.get("node_executable", ""),
    )
    if plan.preview and services.redaction.redact(plan.preview) != plan.preview:
        raise ValueError("Refusing to display sensitive scripts for approval")
    return root, seconds, plan, runner.worktree_identity(root, plan.name)


@dataclass
class Launch:
    job: Path
    session: str
    root: Path
    seconds: int
    plan: runner.Recipe
    identity: list
    hints: duplicates.Hints
    approved_sample: tuple[float, str | None] | None = None

    def current(self, services):
        try:
            return project(services) == (
                self.root,
                self.seconds,
                self.plan,
                self.identity,
            )
        except (OSError, ValueError, TypeError):
            return False


_pending = {}
_lock = threading.Lock()


@plugin.on(hooks.tool.before_call)
def check(ctx, event):
    if event.tool_name != "terminal":
        return
    with _lock:
        launch = _pending.get(event.args.get("command"))
    if not launch:
        return
    if launch.session != event.session_id or not launch.current(ctx.services):
        return hooks.ToolBlock("Worktree, recipe or owner changed; submit a new run")
    reason = (
        f"Switchyard {launch.plan.name}: {launch.plan.preview} "
        f"run {shlex.join(launch.plan.argv)} in {launch.root} "
        f"(executes project code; {launch.seconds}s). One run only."
    )
    if launch.hints.recent:
        prior = ", ".join(j[:8] for j in launch.hints.recent[:3])
        reason = (
            f"Possible duplicate: recent approval in this chat for the same recipe ({prior}). "
            "Inputs not compared. Approving starts a separate run.\n" + reason
        )
    if launch.hints.matches:
        prior = ", ".join(j[:8] for j in launch.hints.matches[:3])
        reason = (
            f"Possible duplicate: {prior} in this chat. "
            "Same recipe and sampled inputs. Approving starts a separate run.\n"
            + reason
        )
    return hooks.RequestApproval(
        message=reason, rule_key="switchyard:" + launch.job.name
    )


@plugin.on(hooks.approval.resolved)
def decided(ctx, event):
    # Require an actual, correlated decision, not just absence of a denial.
    if not (event.pattern_key or "").startswith("plugin_rule:switchyard:"):
        return
    if event.choice not in ("once", "session", "always"):
        return
    with _lock:
        launch = next(
            (
                item
                for item in _pending.values()
                if event.pattern_key == "plugin_rule:switchyard:" + item.job.name
            ),
            None,
        )
    if (
        not launch
        or event.session_id != launch.session
        or not launch.current(ctx.services)
    ):
        return
    # Never hold the shared pending-launch lock during a source scan. The
    # terminal call may have ended or its settings may have changed meanwhile.
    sample = runner.approval_sample(launch.root, launch.plan.name)
    with _lock:
        if not any(item is launch for item in _pending.values()) or not launch.current(
            ctx.services
        ):
            return
        if not (launch.job / "grant.json").exists():
            runner.authorize(
                launch.job,
                launch.root,
                launch.seconds,
                launch.plan,
                launch.identity,
                sample=sample,
            )
            launch.approved_sample = sample


def record_refusal(launch, argv):
    # The terminal refused before spawning a supervisor. Only consume the
    # grant we issued for this call, without reopening the approved worktree.
    job = launch.job
    if launch.approved_sample is None or not panel.owner(job, launch.session):
        return None
    issued, fingerprint = launch.approved_sample
    result = job / "result.json"
    message = "Hermes did not start the check. Check the approved worktree and request a new run."
    try:
        grant = runner.read_metadata(job / "grant.json")
        if not runner.grant_is_current(grant) or grant != {
            "command": argv,
            "identity": launch.identity,
            "evidence": launch.plan.evidence,
            "issued": issued,
            "approval_fingerprint": fingerprint,
        }:
            return None
        # The supervisor uses the same permanent, exclusive one-shot claim.
        if result.exists():
            return None
        with (job / "owner").open("xb"):
            if result.exists():
                return None
            runner.publish(
                result,
                dict(
                    recipe=launch.plan.name,
                    state="startup_failed",
                    error=message,
                    stderr=message,
                    exit_code=None,
                    tree_empty=True,
                    output_complete=False,
                    inputs_before_launch="unknown",
                    inputs="unknown",
                ),
            )
    except (OSError, ValueError, RecursionError):
        return None
    return {"job_id": job.name, "state": "startup_failed", "error": message}


def jobs(services):
    return services.data_dir / "jobs"


@plugin.tool
def switchyard_run(call: ToolCall):
    """Request a single approved Windows check for the configured trusted project."""
    if not call.session_id or call.interrupted:
        return {"error": "No active session"}
    try:
        root, seconds, plan, identity = project(call.services)
    except (OSError, ValueError, TypeError) as exc:
        return {"error": str(exc)}
    folder = jobs(call.services)
    hints = duplicates.find(folder, call.session_id, root, seconds, plan, identity)
    job = folder / uuid.uuid4().hex
    job.mkdir(parents=True)
    runner.publish(
        job / "session.json",
        {"session": call.session_id, "key": call.session.key, "recipe": plan.name},
    )
    argv = runner.command(job, root, seconds, plan)
    command = shlex.join([part.replace("\\", "/") for part in argv])
    launch = Launch(job, call.session_id, root, seconds, plan, identity, hints)
    with _lock:
        _pending[command] = launch
    try:
        reply = call.services.tools.call(
            "terminal",
            {
                "command": command,
                "workdir": root.as_posix(),
                "background": True,
                "notify": True,
            },
        )
    finally:
        with _lock:
            _pending.pop(command, None)
    if not isinstance(reply, dict) or not reply.get("session_id"):
        if (
            isinstance(reply, dict)
            and reply.get("executed") is False
            and "session_id" not in reply
        ):
            refusal = record_refusal(launch, argv)
            if refusal:
                return refusal
        return {"error": "Hermes did not confirm launch", "detail": str(reply)[:500]}
    if not (job / "grant.json").exists():
        return {
            "error": "No matching approval for the current project; no test authorized"
        }
    if call.interrupted:
        (job / "cancel").touch()
    return {
        "job_id": job.name,
        "possible_duplicates": hints.matches,
        "recent_approvals": hints.recent,
        "process": reply["session_id"],
        "notification_requested": True,
        "notification_armed": reply.get("notify_on_complete", False),
    }


@plugin.tool
def switchyard_status(call: ToolCall, job_id: str):
    """Read state, resource metrics, input evidence and cleanup for a job in this session."""
    job = panel.owned(call, job_id)
    if not job:
        return {"error": "Unknown job"}
    return {
        k: v for k, v in runner.status(job).items() if k not in ("stdout", "stderr")
    }


@plugin.tool
def switchyard_logs(call: ToolCall, job_id: str):
    """Read labeled, redacted stdout and stderr tails for this session's run."""
    job = panel.owned(call, job_id)
    if not job:
        return {"error": "Unknown job"}
    result = runner.status(job)
    logs = {
        k: call.services.redaction.redact(result.get(k, ""))
        for k in ("stdout", "stderr")
    }
    for key in ("stdout_truncated", "stderr_truncated", "output_complete"):
        logs[key] = result.get(key)
    return logs


@plugin.tool
def switchyard_cancel(call: ToolCall, job_id: str):
    """Request cancellation. A stopping response is not confirmation that cleanup finished."""
    job = panel.owned(call, job_id)
    if not job:
        return {"error": "Unknown job"}
    if not (job / "result.json").exists():
        (job / "cancel").touch()
    return switchyard_status(call, job_id)


def cancel_matching(services, field, value):
    if not value:
        return
    for file in jobs(services).glob("*/session.json"):
        try:
            if (
                not (file.parent / "result.json").exists()
                and json.loads(file.read_text()).get(field) == value
            ):
                (file.parent / "cancel").touch()
        except (OSError, ValueError):
            continue


@plugin.on(hooks.session.close)
def finalize(ctx, event):
    cancel_matching(ctx.services, "session", event.session_id)


@plugin.on(hooks.turn.interrupted)
def interrupt(ctx, event):
    cancel_matching(ctx.services, "key", event.session_key)


@plugin.on(hooks.turn.end)
def interrupted_turn(ctx, event):
    # The canonical Desktop gateway can finish an interrupted turn without
    # dispatching agent_loop_stopped. Normal turns leave background jobs alone.
    if event.interrupted is True:
        cancel_matching(ctx.services, "session", event.session_id)


# The gateway supplies the authorized session. Never accept an owner, path,
# command or launch request from Desktop parameters.
@plugin.rpc("list")
def list_jobs(ctx, params):
    return panel.page(jobs(ctx.services), ctx.session_id)


@plugin.rpc("logs")
def read_logs(ctx, params):
    return switchyard_logs(ctx, params.get("job_id"))


@plugin.rpc("cancel")
def stop_job(ctx, params):
    return switchyard_cancel(ctx, params.get("job_id"))
