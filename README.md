# Switchyard · Windows runner 0.1.0

Development build for **one trusted local Hermes profile and one project**, not a queue. Run the isolated test below before considering a pilot. It does not install anything into your profile. Do not point it at untrusted code: all recipes execute project code under your Windows account. Job Objects manage lifetime, not security isolation.

## Try it without enabling it

Use a native Windows Hermes Python environment with `hermes_sdk`, `pywin32` (runner) and `psutil` (tests). Reference runtime: Hermes 1.1.0, Python 3.14.9, pywin32 311, Windows 11 x64, Git Bash terminal. From this folder with an active `HERMES_HOME`:

```bash
python -B -X utf8 -m unittest discover -s tests -v
```

For only the end-to-end Hermes exercise: `python -B -X utf8 -m unittest tests.test_hermes -v`. It creates its own temporary profile, loads the plugin through the installed manager, and uses a scripted CLI approval callback for a throwaway project. It does not contact a model. The Hermes Stop and close events are sent through the plugin dispatcher. This is not a click test of Desktop or proof a notice reached a user. Launch `unittest` as shown; the inner fixture is not a standalone command. Do not use Switchyard to run this project's own integration tests recursively.

## What it does

`switchyard_run` has no command parameter. Only the operator-configured project is eligible. It requests a fresh decision identifying the full interpreter, flags, worktree and limit. The default recipe is `python -I -B -X utf8 -m unittest discover -s tests`. Use an ordinary project whose tests can run with this isolated interpreter; it does not activate project virtual environments or install dependencies. Non-local backends and missing terminal grants are refused. The plugin expects an interactive approval-capable surface with an actual approval event. If the host silently skips approvals it will not authorize test execution. Choose **once** when prompted; any remembered approval is specific to that single submission.

- `switchyard_run()` requests a finite background terminal process and returns a job ID plus a Hermes process ID. A launch receipt is not success. New requests start separately, not in a queue. Do not resubmit to check progress.
- `switchyard_status(job_id)` reads execution state, exit code, output completeness, cleanup and input evidence. `starting`, `running` and `stopping` are not final. `cleanup_unverified` means do not assume success or retry automatically. Inspect the isolated process and activity before intervening. `inputs` compares the relative names and bytes of Python files under `tests` at the two endpoints only. It may be unknown; matching samples do not prove immutability, coverage of application code or that any tests were found.
- `switchyard_logs(job_id)` reads the last 64 KiB of each stream, decoded as UTF-8 with replacement and passed through Hermes redaction. `stdout_truncated` and `stderr_truncated` on logs and status are separate from pipe EOF (`output_complete`). Redaction cannot guarantee secret removal. Use non-sensitive tests. Raw bounded tails and run metadata stay on disk in the profile's `plugin-data/switchyard/jobs` directory until manually removed. Do not share that folder. Never remove an active job directory.
- `switchyard_cancel(job_id)` requests tree termination, not a graceful save. Check status for `tree_empty` and `cancelled`. Only the same session can inspect or cancel through these tools; the operating system account itself can read its files. A routed Stop event cancels matching session-key jobs. An interrupted turn-end event or finalization cancels matching session IDs. Normal turn completion does not cancel background work. When no active turn is available to interrupt, use `switchyard_cancel`. An idle window close without a session event is not a cancellation signal.

A dedicated Windows supervisor uses `PROC_THREAD_ATTRIBUTE_JOB_LIST` to attach the workload during `CreateProcessW`, passes only stdin/stdout/stderr handles, and keeps the kill-on-close job handle outside the workload. It never enumerates and kills by process name. If the root exits with active workers it allows a short grace period before terminating leftovers, preserving the root code and recording cleanup. If the supervisor itself dies the job handle closing is a backstop; missing durable evidence is reported conservatively. A held execution lease is distinct from a completed result. The execution limit and Cancel stay active during the grace period. The supervisor reports 124 for timeout or 130 for cancellation even if the original test process exited zero; status preserves the original code separately. An incomplete capture or unverified shutdown returns 125. Check the job result before interpreting a completion event.

## Manual pilot (not part of the isolated test)

In a **new disposable environment only**, with an independent root `HERMES_HOME` (not a named profile under the live installation) and independent `HERMES_DESKTOP_USER_DATA_DIR`, copy the `switchyard` folder (not `tests`) into that profile's `plugins` directory. With that profile selected:

```bash
hermes plugins validate switchyard --require-sdk  # from the source folder
hermes plugins doctor switchyard --ci
hermes config set plugins.entries.switchyard.settings.project 'C:/absolute/path/to/trusted-project'
hermes config set plugins.entries.switchyard.settings.timeout_seconds 300
hermes plugins enable switchyard
```

Do not launch a second Desktop or restart a gateway while other sessions are working. Confirm isolated paths before launch. Open a fresh local session with terminal access and ask: “Run the Switchyard check once. Tell me its job ID and read its final result when notified.” Deny first; check for no test side effects. Then approve once. Confirm both streams, close and interrupt in distinct runs, inspect the job directory after a hard stop and verify downstream worker exit independently. If the client cannot deliver a notification use Status on demand, not repeated model polling. To roll back, cancel any active job, verify the tree is empty, then `hermes plugins disable switchyard` in that profile. No power settings, global daemon, caching, offloading, upstream publication or other profiles are involved.