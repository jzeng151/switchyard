# Switchyard 1.3 · Windows runner

Run checks in **trusted local worktrees** from one Windows Hermes profile. Each run needs your approval. The runner starts checks directly. It does not queue or transfer them. Run the isolated test below before considering a pilot. It does not install anything into your profile. Do not point it at untrusted code: all recipes execute project code under your Windows account. Job Objects manage lifetime, not security isolation.

For the separate [scheduling pilot](queue_lab/README.md#interactive-scheduling-pilot-070), try multiple checks on generated projects in a disposable Windows console. The [0.8.0 headroom option](queue_lab/README.md#resource-aware-admission-080) can hold new requests when CPU or RAM is under pressure. Neither mode queues commands from the installed plugin.

The [0.9.0 migration rehearsal](queue_lab/README.md#rehearse-a-routing-change-090) stages and rolls back synthetic routing settings. It never switches the live runner.

## Try it without enabling it

Use a native Windows Hermes Python environment with `hermes_sdk` and `psutil` (tests). The supervisor uses Python’s standard library to call Windows Job Object APIs directly. It does not need `pywin32`, even if the gateway launches a different Python from the terminal. Reference runtime: Hermes 1.1.1, Python 3.14.9, Windows 11 x64, Git Bash terminal. From this folder with an active `HERMES_HOME`:

```bash
python -B -X utf8 -m unittest discover -s tests -v
```

For the pane tests, run `node --test tests/test_panel.mjs` with Node 24 and a Hermes Desktop source checkout with its test dependencies installed. Set `HERMES_DESKTOP_DIR` to the absolute `apps/desktop` folder if it is not in the default Windows installation. These component tests substitute the host boundary; the Python integration test separately invokes the registered RPC handlers.

For only the end-to-end Hermes exercise: `python -B -X utf8 -m unittest tests.test_hermes -v`. It creates its own temporary profile, loads the plugin through the installed manager, and uses a scripted CLI approval callback for a throwaway project. It does not contact a model. The Hermes Stop and close events are sent through the plugin dispatcher. This is not a click test of Desktop or proof a notice reached a user. Launch `unittest` as shown; the inner fixture is not a standalone command. Do not use Switchyard to run this project's own integration tests recursively.

## Continuous integration

[Switchyard CI](https://github.com/jzeng151/switchyard/actions/workflows/ci.yml) runs on pull requests, pushes to `main` and manual dispatch. A newer push to a PR cancels the older run. The workflow has read-only repository access and does not deploy or require model credentials.

- **Lint and Desktop panel** runs Ruff, the standalone capacity exporter tests and the Node 24 component tests on Linux. To use the same dependencies locally instead of a Desktop checkout, run `npm ci --prefix tests/panel --ignore-scripts` and set `HERMES_DESKTOP_DIR` to the absolute `tests/panel` directory before running `node --test tests/test_panel.mjs`.
- **Windows plugin and integration tests** uses the pinned Hermes 1.1.1 source and its lockfile with Python 3.14.9 and Node 24. It runs SDK validation, plugin doctor and the tests under `tests/` with a disposable `HERMES_HOME`. When `queue_lab/` is present, it also tests scheduling and recovery, primes the npm cache for the lab’s offline install, and runs the real recipes on generated projects. Keep the Vitest, Vite and Rolldown versions in the workflow aligned with the lab.

These checks do not test live Desktop approval cards or notification delivery. Use the manual pilot below for those.

## What is running outside the queue?

`switchyard_direct()` reports observed direct work in this Windows profile. **Off by default**, even when legacy queue history is enabled. It does not hook the shell, enumerate processes, change approvals, queue commands or add a new way to start work through Hermes. An ordinary command you don't wrap stays invisible.

To opt in as the operator, use a local terminal with `HERMES_HOME` pointing to the intended profile. From the repository root in PowerShell (or use the installed `switchyard/track.py`):

```powershell
python -I -B switchyard/track.py status
python -I -B switchyard/track.py enable
python -I -B switchyard/track.py run --kind test -- python.exe -I -c "print(6*7)"
```

Ask Hermes for `switchyard_direct()` while a check runs and again when it finishes. Use `python -I -B switchyard/track.py disable` to stop sharing. Check `status` for `{"enabled": false}`; if a file is busy, retry the setting change. Disabling does not stop workloads or erase stored files. Re-enabling starts a new series, not a continuation of old or in-flight measurements. This setting is independent of `history_enabled`; changing it does not change existing job results or logs.

Use a full, direct profile path on a fixed Windows drive, not a junction or short alias. A wrapped command inherits your environment and standard streams. Tracking uses a Windows Job Object: after the main process exits, descendants get half a second to finish before termination. Don't use this for work that must outlive its launcher. Ctrl+C requests cancellation (130). Otherwise the wrapper returns the program's exit code; bad arguments return 2, disabled tracking or failure to start returns 125 without an automatic fallback. A terminal entry covers the attempted launch, so a failed start can appear as `failed` with no processes.

`plugin-data/switchyard/direct` holds the series marker and one measurement per tracked invocation, including timestamps. A scan reads up to 1,024 entries, not necessarily the newest. `abandoned` means the tracking lease ended without a final measurement, not that cleanup succeeded. Counts are snapshots and may miss a launch or update; don't use them to decide whether a machine is idle. Completed and abandoned entries expire from the report after 30 days. Disk cleanup is best effort on later tracked finishes, sampling up to 32 entries within a bounded scan. Files can remain on disk longer, especially when disabled.

- **Switchyard:** New checks that actually launch contribute measurements automatically while enabled. Each still requires its own normal approval. Denials do not count. Measurement is best effort, never a reason to retry. Use the original receipt for the outcome and cleanup evidence.
- **Terminal:** Explicitly wrap a trusted, finite Windows executable, not a daemon or a batch file. The kind is your label: `test`, `build`, `browser`, `install`, `render` or `other`. The operator runs the command directly with their own permissions. This is not a sandbox or a way to approve an agent action. Wrap a workload once; nesting wrappers can count an overlapping tree more than once.
- **Visibility:** Only a local Hermes session (CLI, TUI or Desktop with a local Windows terminal) can request this report. Messaging sessions, cron jobs and missing session context do not qualify. The local profile shares counts by source, kind and state across its chats. `running` is the observed count, not all work on the machine. A disabled or unavailable view gives no count. `limited` means evidence is incomplete. The view never grants control over a job. No commands, paths, logs, PIDs, job IDs or chat names are stored in these measurements. Even a single workload can be inferred from its group, so enable only in a trusted profile.
- **Measures:** Elapsed seconds sum individual durations, including overlaps. CPU seconds count processor time across the tree, not a CPU percentage. The largest individual peak is committed memory, not physical RAM, current consumption or a simultaneous peak across jobs. Process counts include descendants, not just currently active processes. Check each sample count; unavailable counters aren't measured zeros. The window is up to 30 days, not continuous monitoring.

## What might the next workload need?

Ask for `switchyard_predict(source="switchyard", kind="vitest")` or `switchyard_predict(source="terminal", kind="build")`. Both fields are required. Use a Switchyard recipe (`unittest`, `npm-test`, `npm-build`, `vitest`, `playwright`) or a terminal label from the list above, respectively. For the same terminal prediction in a local shell:

```powershell
python -I -B switchyard/track.py predict --kind build
```

This reads only the current direct tracking series, including its existing 1.1 measurements. It does not enable tracking, inspect job results, start anything, reserve capacity or add a history observation. The same profile, local session and scan limits as `switchyard_direct()` apply. CLI users need the same explicit `HERMES_HOME` as for tracking. Read the JSON `status`, not just the command's exit code.

- **`estimated`:** Minimum, median and maximum over at least three successful measurements of that source and kind, completed in the past 30 days. `samples` counts eligible successes. `excluded` counts other observed outcomes by state; failed, timed-out, cancelled, running, abandoned and unverified work do not contribute. An expensive failure can therefore make these ranges optimistic.
- **`partial`:** A counter is missing from one or more eligible successes. Its range is `null` even if three other successes measured it. `coverage` shows how many supplied each metric. A measured zero still counts.
- **`insufficient_history` or `incomplete`:** No ranges. The first means fewer than three successes. The second means a limited scan or an invalid matching success interval. Execution needs distinct, ordered timestamps, no future finish, and at least one nanosecond elapsed, agreeing with wall time within 0.25 seconds. A disabled or unavailable store supplies no counts.

`average_cores` divides CPU seconds by elapsed seconds **for each run** before combining them. It is not a peak or percentage. `peak_commit_bytes` is peak committed memory, not physical RAM. `total_processes` includes descendants, not simultaneous workers. The ranges describe previous successes across local chats, not a guarantee or a confidence interval. They can mix different projects and input sizes. For time on **this** checkout with **these** inputs use `switchyard_estimate` instead.

## Would waiting have helped?

**Shadow mode observes; it never queues a job.** A separate foreground command collects a short Windows sample while you run work as usual. It uses the same explicit profile and direct tracking opt-in as above. There is no automatic observation, shell hook or change to approval. The launch, cancellation and timeout paths do not consult the observer or scan history.

```powershell
# With direct tracking already enabled in this profile:
python -I -B switchyard/track.py shadow --seconds 60
```

Wait for `Observing direct starts` on stderr. In another terminal with the same `HERMES_HOME`, use `track.py run` as above, or request an approved check in Hermes. Leave time for sampling before the window closes. Unwrapped commands are invisible. Use 2–3600 whole seconds. One observer per profile; Ctrl+C stops the observer, not your jobs. Scanning the tracking store before and after the window adds time to this command only.

Read the **last completed window** with `switchyard_shadow()` from a local chat or `python -I -B switchyard/track.py shadow` from a terminal. Neither starts sampling. Check `opened` and `closed` (Unix seconds, rounded down); a new window may still be running. The observer captures independent CPU pairs and memory snapshots roughly every 400 ms, not a continuous trace. `samples` includes `missing_samples`. Missing or stale readings do not mean idle.

1. At opening, use the existing resource predictions for each source and kind. Fewer than three successes or partial coverage gives `unknown`. A median of at least 10 seconds elapsed, one average CPU core **or** 512 MiB peak commit qualifies as expensive. Other measured types take the hypothetical `fast_path` even under pressure. A terminal success follows the root exit code, not proof every descendant completed.
2. For expensive starts, the last sample ending strictly before launch must be at most one second old. CPU at least 80%, available RAM below 4 GiB or commit headroom below 4 GiB gives `would_wait`; otherwise `would_start`. Missing data gives `unknown`. These are trial thresholds, not admission rules. If existing measurements are ahead of the observer's clock, capture stops without replacing the previous report. Check the system clock and retry once the timestamps have passed.
3. Each group's `pressure`, `clear` and `unknown` counts describe **later** samples entirely inside the first five seconds of measured execution, bounded by the window. Any observed pressure counts. Clear requires at least one usable reading without missing readings or gaps over one second. Brief jobs can have no later reading. `excluded` counts observed starts without a measured process or usable interval, including abandoned and unverified records. Failures, cancellations and timeouts with measured execution still count. Running work uses the last published elapsed time.
4. For `would_wait` only, `recovered` counts starts with a first clear follow-up before a gap or missing reading. `wait_ms_sum` sums milliseconds from launch to those readings only. Divide by `recovered`, **not** by all starts. No recovery means the wait is unknown, not zero. Overlapping jobs can share pressure readings. The numbers don't establish causation, savings or what would actually have happened had the jobs waited.

The observer keeps raw samples in memory. Only a successful window replaces `plugin-data/switchyard/direct/shadow.json` with aggregate counts, window times and a local series marker. No workload identifiers, commands, paths or logs are included. Reads return `disabled`, `empty` (no report for this series), `expired` (over 30 days) or `unavailable` instead of counts when appropriate. Disabling hides the result; re-enabling starts fresh. The old file can remain until the next successful capture. A limited direct scan, changed consent, concurrent observer or storage error refuses capture (125). Check the profile, direct tracking and file locks before retrying. A malformed report is not overwritten; move it aside manually after inspection. As with direct tracking, a missed or late publication can omit work. A quiet report cannot prove the machine was idle.

## Where should I run a check?

Call `switchyard_placement()` for a single project, or `switchyard_placement(project="web", recipe="vitest")` for a configured registry entry. It checks the local prerequisites and returns a recommendation, its reason and the readings behind it. It never requests approval, opens a remote connection, reserves resources or starts anything. Check `switchyard_duplicates` separately before requesting work.

| Recommendation | Interpretation |
|---|---|
| `windows` | Prefer the configured worktree. Windows CPU is below 80%, with at least 4 GiB each of available RAM and commit headroom. |
| `consider_cachymain` | Windows misses a threshold. A fresh [imported sample](#which-machine-has-room) shows CPU below 80%, at least 4 GiB available RAM and the Linux helper lock observed free. Verify Linux compatibility, checkout, dependencies and permission separately. |
| `wait` | Windows misses a threshold and the peer evidence does not establish an alternative. Recheck later. |
| `unknown` | A Windows measurement is missing or too old. Even a fresh peer sample cannot establish a local shortage. |

If the selection cannot be verified, there is no recommendation. Check `switchyard_projects` and `switchyard_check` and use a direct path. The thresholds are conservative rules of thumb for these checks, not measured workload requirements. Windows CPU comes from an independent pair of readings about 150 ms apart (accepted interval 0.1–1 second). Local readings older than five seconds at decision time are discarded. The Linux sample is optional and valid for 60 whole seconds. These are separate snapshots. They cannot predict the faster machine. No GPU demand or queue occupancy is inferred; direct work bypasses the legacy queue.

`windows_timing` gives the [same-chat estimate](#how-long-might-another-check-take) when enabled, otherwise `disabled`. Timing inputs are sampled before capacity, not atomically with it. If you edit files during a read, ask again once the checkout is stable. A peer already stale at import-file read time shows its age at that read; fresh samples are checked again at decision time. Past Windows times provide context, not a Linux forecast or a reason to change machines. Placement adds no history records. The anonymous history counts queue observations, not job status calls or ordinary direct commands. Assess changes in repeated polling only with separate comparable usage evidence; a blank interval is not evidence of lower demand.

## How long might another check take?

With [local history](#what-did-we-observe-over-time--optional-local-history) enabled, call `switchyard_estimate()` for a single project or `switchyard_estimate(project="web", recipe="vitest")` for a registry entry. It reads existing results in **this chat only**, including eligible runs saved before opt-in. It never requests approval, launches a check or adds data to the history database.

An estimate needs at least **three comparable successes** in the past 30 days. `samples` is the count used. For each range, `min`, `median` and `max` are observed seconds, not confidence limits. A future run can fall outside them. Failed, cancelled or timed-out checks aren't in these ranges, so don't use them to choose a hard timeout.

| Field | Interval |
|---|---|
| `startup_wait_s` | Approval sampling begins → Windows launch attempt. Includes input inspection and supervisor startup, not time spent deciding. |
| `execution_s` | Monotonic time from the launch attempt through process-tree cleanup, before final log and input checks. |
| `total_s` | Startup plus execution **for each run**, then summarized. Excludes delivery of the final response. |
| `queue_wait` | `not_applicable`: `switchyard_run` starts directly. No ticket age or free-slot count is used to predict a wait. |

`estimated` includes all three ranges. `insufficient_history` or `incomplete` returns `null` ranges: either too few runs matched or the evidence could not be checked completely. `disabled` means history is off. For a selection error, use `switchyard_check` first. Do not run extra checks just to populate an estimate.

The scan considers approvals from the past 30 days, up to 1,024 job-directory entries, 1,024 content reads and 8 MiB of job data. This includes a one-byte overflow check per record and one read of one byte per lease probe. The scan checks file presence first, so a denial or unclaimed approval uses no content reads. Metadata is capped at 16 KiB per file and results at 2 MiB. A duplicate execution interval, a limit reached before finishing, or unreadable evidence can make the scan incomplete. A verified success needs complete output, no terminated leftovers, an empty process tree and consistent clocks. Startup must fit the 60-second approval window; wall-clock and monotonic execution durations must agree within 0.25 seconds.

Checks must match the current worktree, selected recipe and timeout, recipe evidence and sampled inputs at approval, launch and completion. Restoring the sampled files can restore a match. Input sampling is a single pass, not an atomic snapshot: files can change during a read. Changes outside its scope, dependency updates, caching and background load may change the timing. The reader checks ownership before opening a result, which can contain log tails. No logs, paths, job IDs or source fingerprints appear in the reply.

Older single-project records without a project label stay separate from named projects. A denial without a launch doesn't count. If an older run has no recipe label and its approval is still in the window, Switchyard won't guess which recipe ran or report a range for a single-project selection. A missing grant alongside execution evidence, or an abandoned claim without a result, makes coverage incomplete. A running job with a verified lease is simply not finished yet. These checks can't detect a job folder removed altogether.

## Which machine has room?

Ask `switchyard_compare()` for Windows queue and resource measurements alongside the last **operator-imported** CachyMain sample. The tool takes no arguments. It never opens SSH, sends code, starts jobs or reserves a machine. It uses one Windows capacity read, recorded as `capacity` if local history is on. Peer data does not enter history.

| `cachymain.status` | What the scan knows |
|---|---|
| `fresh` | Sample age 0–60 whole seconds, available RAM in bytes, logical CPUs, CPU percentage and `heavy_busy`. A `null` measurement is unknown. |
| `stale` | Only the age is shown. Refresh before comparing. |
| `unavailable` | No readable, valid local sample. Check the import and clocks. This does **not** mean idle. |

`heavy_busy` concerns the Linux helper’s single `~/agent-work/lock`, not every process or the Windows queue. Run the exporter on the same host and in the same process namespace as the helper: the kernel’s lock table may hide holders outside that view. A matching inode on a different device (for example, a Btrfs subvolume) makes the lock reading unknown unless an exact holder is also visible. A free lock or low CPU percentage says nothing about project compatibility. These samples are taken at different times. Neither establishes which machine will finish first. Zero available RAM means no headroom, not missing data.

### Refresh the Linux sample (optional, operator only)

Use a trusted checkout on each machine. On Linux, run `python3 -I -B capacity/export_linux.py` as the user who runs the helper. The exporter writes one aggregate JSON line. Transfer that line through an authenticated channel. From the Windows checkout in a Hermes Python environment, check that `HERMES_HOME` names the intended profile and run `python -B -m capacity.import_windows < sample.json` in Git Bash. Do not import untrusted data: the format cannot prove where it came from.

For an existing trusted SSH alias and checkout, these steps can be combined. Replace the alias and directory with your own. The remote command runs only the installed sampler; Switchyard itself has no network access or login setup for this feature.

```bash
ssh -o BatchMode=yes -o StrictHostKeyChecking=yes my-linux-host \
  'python3 -I -B ~/switchyard/capacity/export_linux.py' | python -B -m capacity.import_windows
```

The importer validates a maximum of 1 KiB and replaces only `plugin-data/switchyard/cachymain.json` under the explicit profile. Invalid, stale, future-dated or older samples cannot replace a valid newer reading. For equal timestamps the last successful import wins. A simultaneous import may be refused; take a new sample if needed. A failed refresh is not proof the peer is offline. The file persists until replaced or removed. Use a private, direct local folder. To stop sharing, stop importing and remove only that file.

## Is the shared Windows queue busy?

These tools observe only **legacy `heavy.sh` queue tickets**. Direct commands and Switchyard’s own runs don't create tickets. If the helper is disabled, even a healthy-looking empty directory tells you nothing about actual load. Use Windows resource readings instead. The tools don’t start the helper, reserve a slot, request approval or change how `switchyard_run` works.

1. `switchyard_overview()` returns `health`, sample time, `busy`, `free`, `waiting` and a `token`. **Free means unoccupied, not permission to run.** Four is this helper’s ceiling, not a promise of four simultaneous jobs.
2. `switchyard_workloads(state="waiting", project="web", limit=10)` shows elapsed seconds and opaque IDs. Omit either filter or both; state is `running` or `waiting`. `switchyard_blockers(project="web")` focuses on waiters. Both default to 20 rows (1–50); `limited` means more matched. Counts always cover the whole queue.
3. `inferred_blocker` is a best guess, not a scheduler decision, position or ETA. A busy repository can hold up a writer while unrelated work passes it. An older eligible or conflicting waiter, exclusive work, the slot ceiling or a new job settling can also explain a wait. Settling uses the observer’s `HEAVY_SETTLE_S` (default 8 seconds). The helper’s own resource samples and per-job settings aren’t in its tickets.
4. `switchyard_capacity()` reports available RAM and commit headroom in bytes, plus `cpu_percent` and `gpu_percent` when Windows can measure them. Capacity calls and **Shared queue** refreshes in the same plugin process share the samplers. Each percentage needs two readings 0.1–30 seconds apart. The first read or a gap over 30 seconds sets a new baseline and returns `null`. A faster repeat (under 0.1 seconds) returns `null` without replacing the baseline. Neither sampler sleeps to get a reading.
5. `switchyard_wait(token=…, timeout_seconds=5)` returns an overview with `outcome` of `changed` or `timeout` (0–30 seconds). Zero makes one full scan without sleeping. Positive waits check the deadline and interruption between tickets and after each scan. A read already in progress can overrun the budget, but late results are discarded. A timeout keeps your token and the last matching overview from this wait, or `unknown` with `null` counts if no scan finished in time. Allow for per-ticket read time plus up to 400 ms between scans. Brief changes can be missed; elapsed time and resource fluctuations don’t trigger a change. IDs and tokens reset on plugin reload and cannot control jobs.

**What does GPU usage mean?** `gpu_percent` is the busiest observed GPU engine on this PC over the sample interval (0–100%, one decimal place). Switchyard combines processes using the same engine on the same physical GPU and adapter, then takes the highest engine reading. It doesn’t add unrelated engines or attribute usage to a queue job. For example, a video engine at 70% and a rendering engine at 40% give 70%, not 110%. Windows GPU Engine performance counters may be unavailable, and processes starting or stopping between reads can leave gaps or miss brief work. `null` means no reliable reading, not 0%. Counter names, process and adapter IDs aren’t returned or saved. Look for **GPU · busiest engine** in **Shared queue** and **History**.

Only active local Windows sessions can observe. Occupancy is shared across chats, not commands, paths or logs. A registry alias appears only when its configured directory plus `/.git` matches the recorded common Git directory; otherwise `project` is `null`. Alias matching ignores case and slash direction, but conflict checks compare recorded repository strings exactly, like the helper. An alias identifies a repository, not a particular worktree or owner.

For two nonexclusive tickets in the same repository, the observer infers separation only if both name different lanes, or if neither names a lane and both report distinct checkout roots **and** distinct Git admin directories. Missing, malformed or shared directory IDs don’t establish separation. The observer compares these private IDs without opening paths or returning the IDs.

The source is `%LOCALAPPDATA%\heavy-queue` or an operator-set `HEAVY_QUEUE_DIR` on a direct local fixed drive. Use a trusted directory. The observer checks ticket names, owner process lifetime and start time, not the owner’s identity. It allows up to 120 seconds of clock skew before process start for `since`, without capping queue or run time. Reads are bounded (128 directory entries, 16 KiB per ticket) and not atomic. Missing, inaccessible or oversized directories give `unknown`; stale, unreadable or malformed tickets give `partial`. In either case counts are `null`, **not idle**, and waiters’ blockers are `unknown`. Retry later; the observer never cleans up tickets.

**Try a fake queue** from this checkout in a Windows Hermes Python environment with a disposable `HERMES_HOME`: `python -B -X utf8 -m unittest -v tests.test_hermes.Hermes.test_observer_in_isolated_home`. It creates a private `LOCALAPPDATA`, holds a synthetic ticket open, calls all six observation tools and the history tool through Hermes and checks the registered Desktop RPC against up to 128 tickets. No helper installation, approval, workload launch or live queue needed. For the UI cases alone, use the pane test setup above and `node --test --test-name-pattern='shared queue' tests/test_panel.mjs`.

### What did we observe over time? · optional local history

History is **off by default**. In the intended profile, enable it with `hermes config set plugins.entries.switchyard.settings.history_enabled true`. Only the boolean `true` opts in. Open **History** in Desktop or use `switchyard_history()` for the last 24 hours or `switchyard_history(hours=720)` for up to 30 days (whole hours, 1–720). Both need an active local Windows session and read only this profile’s aggregates, shared across its chats. There is no background collector, external network request or extra queue scan.

Switchyard records a read only if `history_enabled` is `true` both **before the observation starts** and **when it finishes**, just before recording. It doesn’t monitor the setting between those checks. Enabling history during a wait won’t save that wait’s sample. If either check fails, the live view still works.

Each eligible observation contributes one read: `overview`, `workloads`, `blockers`, `capacity`, `wait` or a `dashboard` refresh. A wait counts once, not once per poll. Opening **Shared queue** can contribute many automatic refreshes. History queries, rejected requests and Switchyard job tools don’t count. The store and history reply contain no project labels, ticket or process IDs, tokens, commands, paths, chat/session text or logs.

- `status` is `disabled`, `empty` (no retained observations in this window), `ok` or `unavailable` (e.g. policy, storage or lock failure). An empty history does **not** mean an idle machine.
- `totals` reports reads, oldest/newest sample times in Unix seconds, distinct `sampled_slots` and measurement counts. `operations` breaks out read counts and mean/maximum latency in milliseconds. Latency covers the observation, including intentional waiting, not history storage or end-to-end model time. A wait uses its returned sample, not a later, discarded scan.
- In `totals` and each bucket, `dashboard_reads` counts Shared queue refreshes and `tool_reads` counts the six observation tools across five operation types (`compare` counts under `capacity`). They add up to `reads`. A spike in refreshes doesn’t mean more jobs ran.
- `max_busy` and `max_waiting` use only complete queue counts (`occupancy_samples`). `partial` and `unknown` count incomplete reads separately. Maximum observed running and waiting ages in seconds use all readable rows, even off-page or on partial scans. They are **not** completion times, final durations or counts of distinct jobs.
- Only capacity and dashboard reads provide Windows resources. RAM and commit show minimum available bytes. CPU and GPU means and peaks use measured samples only. In `totals` and each bucket, check `gpu_samples` alongside `mean_gpu_percent` and `max_gpu_percent`: with readings of 0%, `null` and 80%, the count is 2, the mean 40% and the peak 80%. With no samples both percentages are `null`. Each measurement has equal weight, regardless of the interval between reads. This is not continuous monitoring.
- `buckets` lists at most 13 nonempty intervals in time order. Starts are UTC Unix seconds aligned to `bucket_seconds`; the first and last intervals may be partial. Missing intervals are omitted, never filled or extrapolated. Storage combines reads per operation per 15-minute UTC slot (at most 17,286 rows including both edges). A row counts only if **all** its samples are in the requested window, endpoints inclusive. A mixed boundary row is omitted rather than estimated, so up to 15 minutes can be lost at the edge. Enabled reads and writes prune rows with any sample older than 30 days. If the clock moves backward, queries hide rows with future samples. The next successful observation write discards slots that still start in the future.

Each enabled access checks local file policy and uses a short SQLite transaction with a 100 ms lock timeout. This adds synchronous local I/O, not a scheduler lock. Writes are best effort: missed reads aren’t replayed, and a storage failure never changes the live view. An in-memory rollback journal avoids on-disk sidecars; a crash mid-write can damage this disposable history. Switchyard won’t delete or replace an unreadable store.

**Upgrade and rollback:** Update both the profile plugin and its Desktop half, then reload the plugins. Check for **History** in the pane. Upgrading from `0.5.1+resources.1` needs no database change. From `0.5.1`, the first enabled history read or write upgrades the database in place. The upgrade, normal 30-day pruning and that access share one transaction. Retained observations keep their values and contribute no GPU samples.

- Rolling back to `0.5.1+resources.1` keeps the history tool and recording usable. Its earlier pane has no **History** view or live GPU indicator.
- Rolling back to `0.5.1` leaves the upgraded file alone but reports history as `unavailable`. Live observations still work, but those reads won’t be saved. Reinstall `0.5.1+trends.1` in the same profile and reload to resume with the retained history. Don’t delete the file to fix a version mismatch.

To stop collection and queries, use `hermes config set plugins.entries.switchyard.settings.history_enabled false` in that profile. There is no pruning while disabled or idle; expiry is enforced on the next enabled access. To remove history, stop all Hermes processes using that profile, verify the file is the Switchyard history database and remove **only** `plugin-data/switchyard/history.sqlite3` under its `HERMES_HOME`. Do not remove the neighboring `jobs` directory. Re-enabling after removal starts empty.

## What it does

Keep the profile’s `plugin-data/switchyard/jobs` on direct local storage. A junction can prevent verification of an active job, so Desktop may show `cleanup_unverified` and hide Cancel. Use `switchyard_cancel(job_id)` in the owning chat and verify the final status. Don't move an active job.

`switchyard_run` has no command parameter. It accepts only the projects and recipes you configure. It requests a fresh decision identifying the full interpreter, flags, worktree and limit. The default recipe is `python -I -B -X utf8 -m unittest discover -s tests`. Use an ordinary project whose tests can run with this isolated interpreter; it does not activate project virtual environments or install dependencies. Non-local backends and missing terminal grants are refused. The plugin expects an interactive approval-capable surface with an actual approval event. If the host silently skips approvals it will not authorize test execution. Choose **once** when prompted; any remembered approval is specific to that single submission.

- `switchyard_projects()` lists the mode, project names and allowed recipes. It does not return paths, open worktrees or check dependencies. A listed recipe can still fail its launch checks.
- `switchyard_check(project="web", recipe="vitest")` checks the selected recipe's local prerequisites without requesting approval or running project code. Use `switchyard_check()` in single-project mode.
- `switchyard_duplicates(project="web", recipe="vitest")` looks for possible running matches in this profile’s chats. Call it **before** asking for a run. Use `switchyard_duplicates()` in single-project mode.
- `switchyard_run(project="web", recipe="vitest")` in registry mode, or `switchyard_run()` in single-project mode, requests a finite background terminal process. The receipt identifies the project, recipe, job ID and Hermes process ID. A launch receipt is not success. New requests start separately, not in a queue. Do not resubmit to check progress.
- `switchyard_status(job_id)` reads execution state, exit code, output completeness, cleanup and input evidence. `starting`, `running` and `stopping` are not final. The 60-second startup window starts at approval, not when you received the prompt. A supervisor that has already lost its lock gets no grace period. `cleanup_unverified` means do not assume success or retry automatically. Inspect the isolated process and activity before intervening. For Python, input samples cover relative names and bytes of Python files under `tests`, not all application code. See the Node scope below.
- `switchyard_logs(job_id)` reads the last 64 KiB of each stream, decoded as UTF-8 with replacement and passed through Hermes redaction. `stdout_truncated` and `stderr_truncated` on logs and status are separate from pipe EOF (`output_complete`). Redaction cannot guarantee secret removal. Use non-sensitive tests. Raw bounded tails and run metadata stay on disk in the profile's `plugin-data/switchyard/jobs` directory until manually removed. Do not share that folder. Never remove an active job directory.
- `switchyard_cancel(job_id)` requests tree termination, not a graceful save. Check status for `tree_empty` and `cancelled`. Only the same session can inspect or cancel through these tools; the operating system account itself can read its files. A routed Stop event cancels matching session-key jobs. An interrupted turn-end event or finalization cancels matching session IDs. Normal turn completion does not cancel background work. When no active turn is available to interrupt, use `switchyard_cancel`. An idle window close without a session event is not a cancellation signal.

### When a check cannot start

`startup_failed` means the workload never started. Check `error` in status or the startup diagnostic in Desktop and the `stderr` tail. There is no workload exit code, output capture or resource sample.

- If the approved project moves before launch, Hermes can refuse the working directory before starting the supervisor. When Hermes explicitly confirms it did not run the command and Switchyard consumes the matching approval, `switchyard_run` returns the error and job ID without a process ID.
- If the supervisor starts but finds a missing, redirected or replaced project or `unittest` tests directory, it reports the failure and exits 125. Other causes include a missing Windows runner, Job Object setup failure or Windows rejecting process creation.

Restoring the directory does not reactivate the approval. Correct the reported problem and request a new run. A missing launch reply alone is not evidence that nothing ran.

If the interpreter itself cannot start, the supervisor dies, or no trustworthy result can be saved, Switchyard cannot infer that nothing ran. Check the Hermes process output using the launch receipt’s `process` ID. The distinction from `cleanup_unverified` matters: do not assume the tree is empty in that state.

A dedicated Windows supervisor uses `PROC_THREAD_ATTRIBUTE_JOB_LIST` to attach the workload during `CreateProcessW`, passes only stdin/stdout/stderr handles, and keeps the kill-on-close job handle outside the workload. It never enumerates and kills by process name. If the root exits with active workers it allows a short grace period before terminating leftovers, preserving the root code and recording cleanup. If the supervisor itself dies the job handle closing is a backstop; missing durable evidence is reported conservatively. A held execution lease is distinct from a completed result. The execution limit and Cancel stay active during the grace period. The supervisor reports 124 for timeout or 130 for cancellation even if the original test process exited zero; status preserves the original code separately. An incomplete capture or unverified shutdown returns 125. Check the job result before interpreting a completion event.

## Did the files change before or during the run?

Switchyard samples source files when it processes a positive approval, just before launch, and after execution. A job can run the edited test even if you clicked Approve before the edit. The samples do not freeze the checkout.

| Status field | Desktop label | What it compares |
|---|---|---|
| `inputs_before_launch` | Approval → start | The approval handler’s sample and the supervisor’s launch sample |
| `inputs` | Start → finish | The launch and final samples, as in older versions |

For example, `changed` followed by `unchanged` means the samples differ before launch, but the last two agree. It does not mean you approved the exact bytes that ran. Edits between samples can go undetected. A missing sample means `unknown` for that interval. Jobs stopped before launch have no execution interval. Older results without a prelaunch comparison still open without one. A source edit does not change the exit code or allow a different recipe.

If a root exits but leaves workers behind, the pane reports when Switchyard had to stop them (`leftovers_ended`). An empty tree alone does not tell you whether the workers finished normally.

## Check for duplicate work

Ask “Is anyone already checking the API? Don’t start another run.” In an active local Windows session, use `switchyard_projects()` to find an allowed pair, then `switchyard_duplicates(project="api", recipe="unittest")`. In single-project mode omit both arguments. Unlike `switchyard_check`, this may read the selected project’s sampled inputs. It never prompts, creates a job, reserves a slot or records history.

```json
{"project":"api","recipe":"unittest","status":"possible","this_chat":0,"other_chats":1,"limited":false}
```

Here, one matching **run** was observed in another chat. Consider waiting or asking whether you need a separate check. The counts are jobs, not distinct people or chats. `project` is `null` in single-project mode. No IDs, paths, commands, samples, logs or chat details are shared.

- `possible` requires a running Switchyard job in **this profile**, a held supervisor lease, no stop or result, and a launch sample matching the selected worktree’s current sample. The direct directory identities, effective recipe, arguments, timeout and recipe evidence must also agree. The comparison ignores `heavy.sh` tickets: a busy repository alone says nothing about a recipe or its inputs.
- `no_match_observed` does **not** mean the run would be unique. `unknown` means no match could be confirmed and the read was incomplete. With `limited: true`, counts cover only confirmed matches, even when the status is `possible`. The shared check examines up to 1,024 job-directory entries and 16 KiB per metadata file. Missing, unreadable, redirected or changing evidence can prevent a comparison. Use direct paths on local fixed drives. Invalid or changed selections may return an error instead of counts.
- A stop request removes the job from match counts and approval hints, but it does not confirm cleanup. While a matching stop is unresolved, the scan reports `limited: true`: `unknown` if there are no other matches, or `possible` with the other matches counted. A completed cancellation clears that limitation.
- The scan never opens another chat’s output or result. Starting in 0.5.4, the supervisor leaves an empty `cleanup_unverified` marker before publishing an uncertain result so a pending stop can still limit the scan. Older results and results saved without this marker count as finished for duplicate checks. Only the owning chat’s status can confirm `tree_empty`.
- An approval that never started stops limiting the scan after its 60-second launch window expires. Only the verified session, approval and optional stop marker may be present. A supervisor claim or live output without a result still makes the scan incomplete when no launch sample is available. Running jobs can match long after approval expires. The scan never deletes records or retries a launch.
- A sample omits some dependencies, environment variables and other inputs. Edits between samples can go unnoticed. Two simultaneous requests can miss each other before launch, and a job may finish while you decide. A match is not proof of identical work or a reusable result.

**At approval**, a match in another chat adds an anonymous **Possible duplicate** warning. Use the full, direct worktree path for shared comparisons. A junction or Windows short (8.3) path may work for a single-project launch without qualifying for `switchyard_duplicates` or a cross-chat warning. A hardlinked source file or Node prerequisite (`package.json`, `node.exe` or the recipe’s CLI) also rules out a shared comparison, but a run can still warn about an unchanged sample in this chat when read policy permits.

For matches in this chat, the receipt lists full job IDs in `possible_duplicates`. For a rapid repeat, **Inputs not compared** and `recent_approvals` identify recent approvals in this chat only, never sampled matches. The prompt shows up to three short IDs per category. The Desktop pane still compares only this chat’s launch snapshots. Only the owner can inspect logs, check status or cancel a job through Switchyard.

Reject the new request to leave the original alone. Approve once to start a separate job. If Hermes doesn’t confirm a launch, **do not retry automatically**. Missing evidence can mean **no warning**. Switchyard never skips, joins, cancels or reuses a check or approval based on a match.

**Try the two-chat example** from this checkout in a Windows Hermes Python environment with a disposable `HERMES_HOME`: `python -B -X utf8 -m unittest -v tests.test_hermes.Hermes.test_shared_duplicates_in_isolated_home`. It uses separate session IDs, a generated Python test project and scripted decisions in a temporary profile. It checks the warning, denial, fresh launch and ownership through registered tools, not a live Desktop approval card.

## Inspect jobs, the shared queue and history in Hermes Desktop

Install the package with `desktop/plugin.js` inside `switchyard/` and enable the Python plugin in the same test profile as the chat (see the pilot below). In Desktop, turn on the **Switchyard** Desktop plugin under **Settings → Plugins → Manage plugins → Installed**. Reload Desktop plugins from the command palette if needed.

From a local chat, press **Ctrl+K** and choose **Open Switchyard** to show or restore the pane. On older versions without that command, use **Show right sidebar** and select the **Switchyard** tab if one appears. Look for **This chat**, **Shared queue** and **History** at the top. You don’t need to run a check to see the shared queue.

### Shared queue · read-only

Select **Shared queue** for the Windows `heavy.sh` queue across chats, separate from Switchyard runs. **As of** is the observation time. The pane refreshes about every five seconds while this view is open. Use **Refresh** to check again or retry a failed read. Switching chats or profiles returns to **This chat**. Leaving the chat view dismisses any unsubmitted cancellation confirmation.

- The four bars show observed slot use, not permission to start work. CPU, busiest GPU engine, available RAM and remaining commit are Windows measurements, not per-job metrics or the scheduler’s own samples. CPU and GPU can be **Unknown** on the first read.
- Scroll through **Running** and **Waiting** for elapsed time in that state, a short reference and a configured repository alias or **Anonymous**. Wait reasons are inferred, not a position or an ETA. **Partial view** shows readable tickets without totals or inferred wait reasons. **Occupancy unknown** is not an empty queue.
- `plugin.switchyard.workloads` uses the gateway’s authorized local session and no client-selected queue or owner. One bounded scan supplies the overview and all observed rows (up to 128), plus a Windows resource sample. It never returns commands, paths, process IDs, chat text or logs. Shared references cannot open logs, transfer ownership, cancel or launch work.

### History · read-only

Select **History** for the last **24h** by default. Choose **1h**, **7d** or **30d** to change the window. The pane calls `plugin.switchyard.history` on entry, a period change or **Refresh** only. It doesn’t poll, record another observation or turn collection on. With history enabled, open **Shared queue** for a few refreshes, then return to **History** to see the samples.

- Compare **Tool reads** with **Dashboard refreshes** on the same scale. These are reads, not jobs. A tool wait counts once, regardless of how long it waited. A burst of dashboard activity can mean someone left **Shared queue** open.
- Read each chart from left to right. Each column covers the same interval across charts. CPU and GPU bars show sampled means on a 0–100% scale. RAM bars show the lowest available memory per interval, scaled from zero to the largest of those lows. The numbers above each chart summarize the whole window, including sample counts and CPU/GPU peaks. A sampled 15-minute slot can represent just one read, not 15 minutes of sustained load.
- A blank column has no recorded reads. A dash means the resource wasn’t measured; **0** is an actual zero. Expand **Interval values** for the first and last reads, local times with UTC offsets, partial edges and numeric values without hovering. The first and last columns can cover less time than the others, so don’t compare counts as rates. Use Tab to move focus and Enter or Space to activate a control. The underline marks the selected view or period, not keyboard focus.

### This chat · default

- The pane lists the chat’s active jobs first and up to 20 recent results, ordered by when the result was saved. Denied requests have no grant and are not listed. It does not inventory other chats, projects on disk, or terminal jobs launched outside Switchyard.
- Select a run to inspect its state, resource use and separate output tails. A possible duplicate is another job, not a second viewer of this one. Check the short ID before confirming a cancellation. `stopping` is a request, not proof of cleanup.
- The panel uses the gateway’s session-scoped `plugin.switchyard.list`, `.logs` and `.cancel` RPCs. Ownership is checked against the session supplied by Hermes, not an owner claimed in the request body. There is no launch RPC. The Desktop pane does not need a model turn to refresh or to request cancellation.

## Read a run’s resource use

`switchyard_status(job_id)` includes `metrics` for the owned Windows Job Object, not the supervisor or other jobs. Live snapshots are best effort. The supervisor saves and prints a final sample after tree shutdown, including failures, timeouts and cancellations.

- `elapsed_seconds`: monotonic time from launch through the last tree check, including descendant cleanup but not approval, input scans or final log draining. This is not CPU time or a measure of time spent waiting for a model.
- `cpu_seconds`: [user plus kernel time](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_accounting_information) across the tree, including exited workers (10 million ticks per second). Parallel work can exceed elapsed time. `total_processes` counts all processes associated over the run, not simultaneous workers. Windows helper processes can count too.
- `peak_commit_bytes`: [PeakJobMemoryUsed](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information), the job-wide high-water mark of committed memory, not resident RAM or a sum of individual peaks.
- `started_at_unix_s` and `finished_at_unix_s`: UTC Unix seconds. Compare two completed runs in this session: an overlap is indicated when the later start precedes the earlier finish. These are supervisor observations; allow for polling, clock changes and system sleep. Overlap alone does not prove contention.

Zero is measured; `null` means unavailable. A missing finish means a partial sample, including a last live snapshot after supervisor loss. Older records and jobs stopped before launch may have no `metrics`. Use state and `tree_empty`, not counters, to judge completion.

## Configure trusted projects

In both modes, Switchyard requires the full resolved worktree path to use only Unicode letters and numbers, ordinary spaces and `/\:_-.~+@=,` for Hermes terminal compatibility. An apostrophe in a parent folder, for example, blocks that selection before approval. Configure a checkout under a supported path. Discovery and other projects are unaffected.

**Single project:** leave `plugins.entries.switchyard.settings.projects` absent. Switchyard uses `project` and `recipe` as before. Discovery returns mode `single` and an unnamed entry (`name: null`), or no entries if no project is set. Call `switchyard_run()` without arguments.

**Registry:** set `projects` to a list in the selected profile. For example, from Git Bash with two trusted checkouts, replace the paths below:

```bash
hermes config set plugins.entries.switchyard.settings.projects '[{"name":"api","path":"C:/work/api","recipes":["unittest"]},{"name":"web","path":"C:/work/web","recipes":["vitest","npm-build"]}]'
```

Ask “List my Switchyard projects, then request Vitest for web.” The agent can list and select, not edit this registry through Switchyard. It must supply **both** a name and an allowed recipe, even with one entry. It cannot pass a directory, command, flags or a custom recipe. Check the worktree and command in the approval prompt before approving once.

- Use a unique short name (1–48 lowercase ASCII letters, digits, `_` or `-`, starting with a letter), a distinct absolute local directory and a nonempty list of distinct built-in recipes. Use direct paths, not junctions, `..`, drive roots or network shares. Registry path validation uses Windows Python 3.13 or newer.
- A malformed entry blocks the registry. An empty list (`[]`) disables launches. Neither falls back to the legacy settings. **Removing the `projects` setting** restores single-project mode, including any previous `project` and `recipe` values. `timeout_seconds` and `node_executable` are shared across projects.
- Changing the selected path or withdrawing the selected recipe while approval is pending invalidates that request. List again and make a fresh request. Changing settings does not stop already approved runs. Use cancellation instead.
- Desktop shows the submitted name and recipe in the list, details and cancellation prompt. Renaming a project does not relabel history. Single-project and older jobs show only the recipe. The pane cannot edit settings or launch checks.

## Check readiness before a run

Ask “Is web ready for Vitest? Don’t run it.” Use `switchyard_projects()` to find the name and allowed recipes, then `switchyard_check(project="web", recipe="vitest")`. For example, if Node is not configured:

```json
{"ready": false, "error": "Set node_executable to the absolute path of a trusted local node.exe."}
```

Fix the first reported problem and check again. A successful check returns `{"ready": true, "project": "web", "recipe": "vitest"}`. The project is `null` in single-project mode. `switchyard_run` repeats the same checks, returns the same `error` for a blocker, and still requires a fresh approval to launch. A passing check does not reserve a job or authorize a later run.

The check validates the selected directory, terminal and worktree policy, timeout, and the prerequisites below. It reads local recipe files, not the whole project. It does not return absolute paths or script bodies, fingerprint source inputs, install packages, contact a registry, create a job or add a Desktop entry. It cannot prove that a binary works, tests exist, every transitive dependency or browser is installed, or an approval prompt will reach you.

## Built-in recipes

The operator chooses which checks to allow. For Node recipes, also set `plugins.entries.switchyard.settings.node_executable` to a trusted absolute path, e.g. `C:/Program Files/nodejs/node.exe`. All Node recipes require a UTF-8 `package.json` containing a JSON object (at most 2,000,000 bytes) and already-installed dependencies. Use a stable, standalone checkout, not a workspace package or a junction to another directory. No downloads or installation by the runner. A direct CLI must be a regular local file at the path shown; symlink-based installs are unsupported. The integration suite itself requires Node with its bundled npm on PATH in addition to the Python prerequisites.

| Setting | Actual workload |
|---|---|
| `unittest` (default) | Isolated Python discovery under `tests` |
| `npm-test` | Bundled npm CLI beside node.exe: root `npm run test` with pretest/posttest |
| `npm-build` | Same CLI: root `npm run build` with prebuild/postbuild. Review what your build does; production output depends on your project. |
| `vitest` | `node_modules/vitest/vitest.mjs run --maxWorkers=2` |
| `playwright` | `node_modules/@playwright/test/cli.js test --workers=1`, browsers already installed |

Node jobs receive `CI=1`, the configured Node directory first on PATH and `PLAYWRIGHT_BROWSERS_PATH` when available, plus the Windows essentials. npm uses `--prefix` for this root, workspaces off, lifecycle enabled and offline resolution. No local `.npmrc`, missing scripts, or oversized script previews. **These are not network or worker limits on arbitrary project code.** Scripts can read local files, load .env, start subprocesses and contact external systems. Only select non-sensitive projects where running the full script chain is safe. Do not use scripts that deploy, install dependencies or require interactive prompts.

The launcher compares project identity, arguments, recipe, timeout and, for Node, package.json bytes, CLI entry bytes and Node file metadata. It rechecks immediately before launch. A changed selection requires a fresh decision. `approval_changed` means the runner rejected the changed input without starting it. Never edit the approved scripts, toolchain or dependencies while a run starts or executes. The runner does not hold a filesystem lock or pin every transitive input. Windows checks a directory identity, not a project sandbox.

Node input fingerprints cover JS/TS (including JSX/TSX, MJS/CJS, MTS/CTS), HTML, CSS, JSON, Svelte and Vue files under the project except `.git`, `node_modules`, `dist`, `build`, `.next`, `coverage`, `test-results` and `playwright-report`. Switchyard streams the full contents in chunks of at most 256 KiB per read. The total limit is 256 MB for Node and 32 MB for Python (decimal). Larger samples, unreadable paths, detected redirects or a detected size change while reading return `unknown`, never a partial match. A match is not a release gate. Output snapshots are best effort, roughly every 400 ms; ask for logs after the completion notice for final tails.

## Manual pilot (not part of the isolated test)

In a **new disposable environment only**, with an independent root `HERMES_HOME` (not a named profile under the live installation) and independent `HERMES_DESKTOP_USER_DATA_DIR`, copy the `switchyard` folder (not `tests`) into that profile's `plugins` directory. With that profile selected:

```bash
hermes plugins validate switchyard --require-sdk  # from the source folder
hermes plugins doctor switchyard --ci
hermes config set plugins.entries.switchyard.settings.project 'C:/absolute/path/to/trusted-project'
hermes config set plugins.entries.switchyard.settings.timeout_seconds 300
# Optional, for a trusted standalone Node project instead of unittest:
# hermes config set plugins.entries.switchyard.settings.node_executable 'C:/Program Files/nodejs/node.exe'
# hermes config set plugins.entries.switchyard.settings.recipe vitest
hermes plugins enable switchyard
```

Do not launch a second Desktop or restart a gateway while other sessions are working. Confirm isolated paths before launch. Open a fresh local session with terminal access and ask: “Run the Switchyard check once. Tell me its job ID and read its final result when notified.” Deny first; check for no test side effects. Then approve once. Confirm both streams, close and interrupt in distinct runs, inspect the job directory after a hard stop and verify downstream worker exit independently. If the client cannot deliver a notification use Status on demand, not repeated model polling. To roll back, cancel any active job, verify the tree is empty, then `hermes plugins disable switchyard` in that profile. No power settings, global daemon, caching, offloading, upstream publication or other profiles are involved.