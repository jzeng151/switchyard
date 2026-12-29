"""Switchyard: one explicitly approved, local, session-owned test recipe."""

import json
import shlex
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hermes_sdk import Plugin, ToolCall, hooks

from . import duplicates, panel, registry, runner

plugin = Plugin()


def require_local(services):
    if (
        sys.platform != "win32"
        or services.host_settings.get("terminal.backend") != "local"
    ):
        raise ValueError("Switchyard requires a local Windows terminal")


def resolve_project(services, project, recipe, *, advisory=False):
    require_local(services)
    path, name = registry.select(services.settings, project, recipe)
    try:
        root = path.resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(
            "Cannot open the project directory. Check the configured path and access permissions."
        ) from exc
    if (project is not None or advisory) and root != path:
        raise ValueError("Choose a direct worktree path, not a redirected directory")
    if root.drive.startswith("\\\\"):
        raise ValueError("Expected a local project")
    if services.policy.check_read(root) or services.policy.check_write(root):
        raise ValueError("Hermes policy rejected this worktree")
    # Match Hermes terminal workdir support before asking for a one-shot grant.
    if not all(ch.isalnum() or ch in r"/\:_-.~ +@=," for ch in root.as_posix()):
        raise ValueError(
            "Unsupported character in the worktree path. Configure a checkout "
            "using letters, numbers, spaces, hyphens or underscores for folder names."
        )
    seconds = services.settings.get("timeout_seconds", 300)
    timeout_error = "Set timeout_seconds to a whole number from 1 to 3600."
    if isinstance(seconds, str):
        try:
            seconds = int(seconds)
        except ValueError as exc:
            raise ValueError(timeout_error) from exc
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError(timeout_error)
    identity = runner.worktree_identity(root, name)
    executable = services.settings.get("node_executable", "")
    if advisory:
        duplicates.check_recipe_reads(root, name, executable, services.policy)
    plan = runner.resolve(root, name, executable)
    if plan.preview and services.redaction.redact(plan.preview) != plan.preview:
        raise ValueError(
            "Remove sensitive values from npm scripts before requesting approval."
        )
    return root, seconds, plan, identity


@dataclass
class Launch:
    job: Path
    session: str
    root: Path
    seconds: int
    plan: runner.Recipe
    identity: list
    hints: duplicates.Hints
    project: str | None
    warn_other_chat: Callable | None = None
    approved_sample: tuple[float, str | None] | None = None

    def current(self, services):
        try:
            recipe = self.plan.name if self.project is not None else None
            return resolve_project(services, self.project, recipe) == (
                self.root,
                self.seconds,
                self.plan,
                self.identity,
            )
        except (OSError, ValueError, TypeError, RuntimeError):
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
    label = f"{launch.project} / " if launch.project else ""
    reason = (
        f"Switchyard {label}{launch.plan.name}: {launch.plan.preview} "
        f"run {shlex.join(launch.plan.argv)} in {launch.root} "
        f"(executes project code; {launch.seconds}s). One run only."
    )
    if launch.warn_other_chat and launch.warn_other_chat(ctx.services):
        reason = (
            "Possible duplicate: another chat was running this recipe with matching "
            "sampled inputs. Approving starts a separate run.\n" + reason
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


def _observe(call, operation="overview", **options):
    # Desktop RpcContext has an authorized session but no model turn to interrupt.
    if not call.session_id or getattr(call, "interrupted", False):
        return {"error": "No active session"}
    try:
        require_local(call.services)
    except Exception:
        return {"error": "Switchyard requires a local Windows terminal"}
    from . import history, observer

    if operation == "history":
        return history.query(call.services, **options)

    # A wait can return a sample taken before a mid-call opt-in. record() rechecks.
    opted_in = history.recording_enabled(call.services)
    started = time.perf_counter()
    if operation == "wait":
        result, rows = observer.wait(call, **options)
    else:
        view = observer.snapshot(call.services)
        rows = view.rows
        if operation == "dashboard":
            result = {**view.capacity(), "rows": rows}
        elif operation == "capacity":
            result = view.capacity()
        elif operation in ("workloads", "blockers"):
            result = view.page(**options)
        else:
            result = view.overview
    if opted_in and "error" not in result:
        history.record(call, operation, result, rows, time.perf_counter() - started)
    return result


def _local_chat(call):
    # A local terminal may also serve messaging platforms. Use host-bound
    # session facts, not a model argument or the spelling of a chat ID.
    context = call.session
    local = ("local", "cli", "tui", "desktop")
    return (
        context.session_id == call.session_id
        and context.platform in local
        and context.surface in local
        and context.origin is None
        and context.cron is None
    )


def _direct_report(call, report, selection=None):
    try:
        require_local(call.services)
        session = call.session_id
        if not isinstance(session, str) or not session.strip() or call.interrupted:
            return {"error": "No active session"}
        if not _local_chat(call):
            return {"status": "unavailable"}
        from . import direct

        if selection is not None:
            try:
                direct.check_kind(*selection)
            except ValueError:
                return {
                    "error": "Choose a Switchyard recipe or a terminal workload kind for the selected source."
                }
        folder = call.services.data_dir

        def stopped():
            return (
                call.interrupted
                or call.session_id != session
                or call.services.data_dir != folder
                or call.services.host_settings.get("terminal.backend") != "local"
            )

        if report == "shadow":
            from . import shadow_window

            return shadow_window.read(
                folder,
                call.services.policy,
                stopped=lambda: stopped() or not _local_chat(call),
            )
        view = direct.observe(folder, call.services.policy, stopped=stopped)
        if selection is None:
            from .direct_view import summarize

            result = summarize(view)
        else:
            from .prediction import predict

            result = predict(view, *selection)
        if stopped() or not _local_chat(call):
            return {"error": "Direct activity read interrupted"}
        return result
    except Exception:
        return {"status": "unavailable"}


@plugin.tool
def switchyard_direct(call: ToolCall):
    """Read this profile's opt-in resource totals for direct Switchyard checks and explicitly wrapped terminal workloads. Does not inspect other processes, start work or provide job controls."""
    return _direct_report(call, "direct")


@plugin.tool
def switchyard_predict(call: ToolCall, source: str, kind: str):
    """Estimate workload resource ranges from this profile's opted-in successes. Use source switchyard with kind unittest, npm-test, npm-build, vitest or playwright; or terminal with test, build, browser, install, render or other. Read-only, not approval or a reservation."""
    return _direct_report(call, "predict", (source, kind))


@plugin.tool
def switchyard_shadow(call: ToolCall):
    """Read the last explicit Windows shadow window: hypothetical waits vs pressure during direct work. No sampling, execution, reservations or queue changes."""
    return _direct_report(call, "shadow")


@plugin.tool
def switchyard_overview(call: ToolCall):
    """Read shared Windows heavy-queue occupancy. Free slots are not permission to run."""
    return _observe(call)


@plugin.tool
def switchyard_workloads(
    call: ToolCall,
    state: str | None = None,
    project: str | None = None,
    limit: int = 20,
):
    """List heavy-queue rows. Filter by running/waiting or configured alias; limit 1–50. IDs cannot control jobs."""
    return _observe(call, "workloads", state=state, project=project, limit=limit)


@plugin.tool
def switchyard_blockers(call: ToolCall, project: str | None = None, limit: int = 20):
    """Infer why heavy-queue tickets may be waiting. Not scheduler decisions or ETAs. Optional alias and limit 1–50."""
    return _observe(call, "blockers", state="waiting", project=project, limit=limit)


@plugin.tool
def switchyard_capacity(call: ToolCall):
    """Read Windows memory, commit headroom, CPU and busiest GPU engine. Null means unmeasured. Free slots do not guarantee capacity."""
    return _observe(call, "capacity")


@plugin.tool
def switchyard_compare(call: ToolCall):
    """Compare Windows capacity with the latest imported CachyMain snapshot. Stale or unavailable is not idle. Does not contact the peer or move jobs."""
    local = _observe(call, "capacity")
    if "error" in local:
        return local
    from . import peer

    result = peer.compare(call.services, local)
    if call.interrupted or not call.session_id:
        return {"error": "No active session"}
    return result


@plugin.tool
def switchyard_wait(call: ToolCall, token: str, timeout_seconds: float = 5):
    """Wait for the switchyard_overview token to change (0–30 seconds). Zero scans once. In-flight reads may overrun; late changes are ignored. No reservation."""
    return _observe(call, "wait", token=token, timeout_seconds=timeout_seconds)


@plugin.tool
def switchyard_history(call: ToolCall, hours: int = 24):
    """Read opt-in Windows queue history over 1–720 hours. Compare dashboard and tool reads, CPU and GPU samples, and memory headroom. Not continuous monitoring or job completions."""
    return _observe(call, "history", hours=hours)


@plugin.tool
def switchyard_projects(call: ToolCall):
    """List configured project names and allowed recipes without opening projects or running checks."""
    if not call.session_id or call.interrupted:
        return {"error": "No active session"}
    try:
        require_local(call.services)
        mode, projects = registry.load(call.services.settings)
    except ValueError as exc:
        return {"error": str(exc)}
    return {
        "mode": mode,
        "projects": [{"name": p.name, "recipes": list(p.recipes)} for p in projects],
    }


def preflight(call, project, recipe, *, advisory=False):
    if not call.session_id or call.interrupted:
        raise ValueError("No active session")
    try:
        return resolve_project(call.services, project, recipe, advisory=advisory)
    except (OSError, RuntimeError, TypeError, UnicodeError) as exc:
        # Raw filesystem and decoding errors can include private paths or data.
        raise ValueError(
            "Check the project settings, file permissions and local dependencies."
        ) from exc


@plugin.tool
def switchyard_check(
    call: ToolCall, project: str | None = None, recipe: str | None = None
):
    """Check local prerequisites without approval or execution. Use both names from switchyard_projects in registry mode; omit both in single-project mode. Readiness is not a test result."""
    try:
        _, _, plan, _ = preflight(call, project, recipe)
    except ValueError as exc:
        return {"ready": False, "error": str(exc)}
    return {"ready": True, "project": project, "recipe": plan.name}


@plugin.tool
def switchyard_placement(
    call: ToolCall, project: str | None = None, recipe: str | None = None
):
    """Suggest Windows, waiting or checking CachyMain from measured headroom. No execution or transfer. Use both registry names or neither for a single project. Includes this chat's Windows timing estimate if history is enabled."""
    try:
        session = call.session_id
        if not isinstance(session, str) or not session.strip() or call.interrupted:
            return {"error": "No active session"}
        selected = preflight(call, project, recipe, advisory=True)
        from . import history, peer, placement, queue_windows

        folder = jobs(call.services)
        enabled = history.recording_enabled(call.services)

        def changed():
            return (
                call.interrupted
                or call.session_id != session
                or jobs(call.services) != folder
                or history.recording_enabled(call.services) != enabled
            )

        timing = {"status": "disabled"}
        if enabled:
            timing = _timing(call, folder, project, selected, session, changed)
        if changed():
            return {"error": "Selection changed; check again."}
        started = time.monotonic()
        local = queue_windows.headroom()
        if changed():
            return {"error": "Selection changed; check again."}
        remote = peer.snapshot(call.services)
        if preflight(call, project, recipe, advisory=True) != selected or changed():
            return {"error": "Selection changed; check again."}
        return {
            "project": project,
            "recipe": selected[2].name,
            "windows_timing": timing,
            **placement.advise(local, remote, started),
        }
    except Exception:
        return {
            "error": "Cannot advise on this selection. Verify it with switchyard_check."
        }


@plugin.tool
def switchyard_estimate(
    call: ToolCall, project: str | None = None, recipe: str | None = None
):
    """Estimate post-approval startup and execution seconds from this chat's comparable successful Windows checks. Requires history. Not queue time or a deadline. Use both registry names or neither in single-project mode."""
    from . import history

    try:
        session = call.session_id
        if not isinstance(session, str) or not session.strip() or call.interrupted:
            return {"error": "No active session"}
        require_local(call.services)
        if not history.recording_enabled(call.services):
            return {"status": "disabled"}
        selected = preflight(call, project, recipe, advisory=True)
        folder = jobs(call.services)

        def stopped():
            return (
                call.interrupted
                or call.session_id != session
                or jobs(call.services) != folder
                or not history.recording_enabled(call.services)
            )

        timing = _timing(call, folder, project, selected, session, stopped)
        if preflight(call, project, recipe, advisory=True) != selected or stopped():
            return {"error": "Selection changed; check again."}
        return timing
    except Exception:
        return {
            "error": "Cannot estimate this selection. Verify it with switchyard_check."
        }


def _timing(call, folder, project, selected, session, stopped):
    from . import estimates, timing_evidence

    pairs, limited = timing_evidence.collect(
        folder, session, project, selected, call.services.policy, stopped=stopped
    )
    return {
        "project": project,
        "recipe": selected[2].name,
        "window_days": 30,
        "queue_wait": "not_applicable",
        "advisory": "Matching Windows successes in this chat only. Wait begins at approval, not submission. Past times are not deadlines.",
        **estimates.summarize(pairs, limited=limited),
    }


@plugin.tool
def switchyard_duplicates(
    call: ToolCall, project: str | None = None, recipe: str | None = None
):
    """Before requesting a run, count possible running matches across chats in this profile. Use both names from switchyard_projects or neither in single-project mode. Read-only; no match does not prove uniqueness."""
    try:
        session = call.session_id
        if not isinstance(session, str) or not session.strip() or call.interrupted:
            return {"error": "No active session"}
        selected = preflight(call, project, recipe, advisory=True)
        folder = jobs(call.services)
        view = duplicates.survey(folder, session, selected, call.services.policy)
        if (
            preflight(call, project, recipe, advisory=True) != selected
            or jobs(call.services) != folder
            or call.session_id != session
            or call.interrupted
        ):
            return {"error": "Selection changed; check again."}
    except Exception:
        return {
            "error": "Cannot check this selection. Verify it with switchyard_check."
        }
    status = "unknown" if view.limited else "no_match_observed"
    if view.hints.matches or view.other_chats:
        status = "possible"
    return {
        "project": project,
        "recipe": selected[2].name,
        "status": status,
        "this_chat": len(view.hints.matches),
        "other_chats": view.other_chats,
        "limited": view.limited,
    }


@plugin.tool
def switchyard_run(
    call: ToolCall, project: str | None = None, recipe: str | None = None
):
    """Request one approved Windows check. Supply both name and recipe from switchyard_projects in registry mode; omit both in single-project mode."""
    try:
        selected = preflight(call, project, recipe)
    except ValueError as exc:
        return {"error": str(exc)}
    root, seconds, plan, identity = selected
    session = call.session_id
    folder = jobs(call.services)

    def shareable(services):
        # A legacy single-project launch may resolve an alias. Sharing may not.
        # The hook supplies current settings; only the tool call knows about Stop.
        try:
            return (
                isinstance(session, str)
                and bool(session.strip())
                and resolve_project(services, project, recipe, advisory=True)
                == selected
                and jobs(services) == folder == jobs(call.services)
                and call.session_id == session
                and not call.interrupted
            )
        except Exception:
            return False  # A failed comparison must not block a valid launch.

    advisory = duplicates.survey(
        folder,
        session,
        selected,
        call.services.policy,
        for_run=True,
        include_others=shareable(call.services),
    )
    hints = advisory.hints
    job = folder / uuid.uuid4().hex
    job.mkdir(parents=True)
    labels = {"project": project, "recipe": plan.name}
    runner.publish(
        job / "session.json",
        {"session": session, "key": call.session.key, **labels},
    )
    argv = runner.command(job, root, seconds, plan)
    command = shlex.join([part.replace("\\", "/") for part in argv])
    launch = Launch(
        job,
        session,
        root,
        seconds,
        plan,
        identity,
        hints,
        project,
        warn_other_chat=shareable if advisory.other_chats else None,
    )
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
                return {**labels, **refusal}
        detail = str(reply)
        if len(detail) > 500:
            # A long approval preview can push Hermes' stop instruction off the end.
            suffix = "... Do NOT retry automatically."
            detail = detail[: 500 - len(suffix)] + suffix
        return {"error": "Hermes did not confirm launch", "detail": detail}
    if not (job / "grant.json").exists():
        return {
            "error": "No matching approval for the current project; no test authorized"
        }
    if call.interrupted:
        (job / "cancel").touch()
    return {
        "job_id": job.name,
        **labels,
        "possible_duplicates": hints.matches,
        "recent_approvals": hints.recent,
        "process": reply["session_id"],
        "notification_requested": True,
        "notification_armed": reply.get("notify_on_complete", False),
    }


@plugin.tool
def switchyard_status(call: ToolCall, job_id: str):
    """Read state, resource metrics, input evidence and cleanup for a job in this session."""
    job, metadata = panel.owned(call, job_id)
    if not job:
        return {"error": "Unknown job"}
    return {
        k: v
        for k, v in panel.labeled_status(job, metadata).items()
        if k not in ("stdout", "stderr")
    }


@plugin.tool
def switchyard_logs(call: ToolCall, job_id: str):
    """Read labeled, redacted stdout and stderr tails for this session's run."""
    job, _ = panel.owned(call, job_id)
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
    job, _ = panel.owned(call, job_id)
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
@plugin.rpc("workloads")
def shared_workloads(ctx, params):
    return _observe(ctx, "dashboard")


@plugin.rpc("history")
def shared_history(ctx, params):
    return _observe(ctx, "history", hours=params.get("hours", 24))


@plugin.rpc("list")
def list_jobs(ctx, params):
    return panel.page(jobs(ctx.services), ctx.session_id)


@plugin.rpc("logs")
def read_logs(ctx, params):
    return switchyard_logs(ctx, params.get("job_id"))


@plugin.rpc("cancel")
def stop_job(ctx, params):
    return switchyard_cancel(ctx, params.get("job_id"))
