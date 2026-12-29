# Disposable Windows queue lab

From the worktree root, use native Windows CPython 3.10+ on Windows 10/11 for the fixed fixtures below. They require no installation. Set `QUEUE_LAB_SCRATCH` to a dedicated, trusted **absolute local** scratch directory (not a project or live queue). Example in Git Bash; replace the example path:

```bash
export QUEUE_LAB_SCRATCH='C:/scratch/queue-lab'
python -B -m queue_lab.demo
python -B -m queue_lab.shared_demo
python -B -m queue_lab.recovery_demo
python -B -m unittest queue_lab.test_queue queue_lab.test_shared queue_lab.test_recovery queue_lab.test_submissions queue_lab.test_supervision -v
```

## Interactive scheduling pilot (0.7.0)

Use a native Windows terminal with the Hermes Python environment from the main README, Node with bundled npm, and `QUEUE_LAB_SCRATCH` set as above. Run `python -B -X utf8 -m queue_lab.pilot --disposable`. Redirected input or output is refused. This creates a new lab with generated projects, not a service, a plugin upgrade or a change to your usual commands. No dependencies are installed. Do not use untrusted scratch or let other users modify it.

Try these **one at a time**:

1. `submit first api unittest`, `submit second api unittest`, then `submit build web npm-build`. `jobs` shows this console's requests. The two different projects can hold slots together, but `second` waits for `first` to drain.
2. `review second` while queued only reports its state. `review first` shows the actual Switchyard request once the slot is ready. Type the exact displayed `once` line for that request or type `deny`. Any other answer denies. The 60-second approval window starts when the worker publishes the prompt, not when you review it. A decision sent is not confirmation of execution.
3. `wait first`, then `review second` and `review build` separately. `wait` reports the latest state after up to ten seconds and returns early for a decision or terminal result; `review` can wait up to 15 seconds for preparation. Neither a caller timeout nor a repeated submission approves anything. Use `jobs` to check again. A different submission needs a new name. Names are case-sensitive request IDs (1–128 ASCII letters, digits, `_`, `.`, `:` or `-`).
4. To try cancellation, `submit tree slow unittest 15`, `review tree`, then `stop tree` and `wait tree`. A stop request is not proof of cleanup. Terminal `queue` measures submission to dispatcher start (including launch setup). A ticket cancelled before admission instead shows `queued_until_cancel`, measured until cancellation. `execution` is the supervisor's measured runtime, not approval time. `n/a` means no measurement. `quit`, EOF or Ctrl+C at a prompt closes the standalone host, cancels unfinished work and drains its trees.

**Sharing:** The CLI owns one `RecipeHost` and one client. For multiple trusted participants, create one `RecipeHost()` in a parent process and pass a separate `host.client()` to each participant's `queue_lab.pilot.run_console(client)` with its own terminal. Keep the parent context open until all clients are done. Each console knows only the names submitted there; repeat the exact `submit` with the original client handle on the same host to recover a ticket after a lost reply. Leaving an embedded console does not stop the host. A separate CLI invocation has separate projects and cannot recover earlier work. Never print, persist or share handles between owners. The local broker is for trusted processes only. The host alone admits work; no approval is carried to a new run. See below for revalidation, mutable source and failure limits.

## Resource-aware admission (0.8.0)

Run `python -B -X utf8 -m queue_lab.pilot --disposable --adaptive` with the same prerequisites and `psutil`, or create `RecipeHost(adaptive=True)`. Without that flag the pilot keeps its fixed two slots and does not sample the machine.

The host picks the oldest eligible request as before. Queued `status` and `jobs` show `waiting_turn` when the project, occupied slots or queue order prevent selection. For the selected request the host samples system CPU over 100 ms and reads available physical RAM. These are experimental thresholds for the small generated checks, not workload predictions:

| Headroom | Condition, in priority order | Limit on occupied slots for new admissions |
| --- | --- | --- |
| `sampling` or `unknown` | No fresh sample, invalid reading or unavailable sensor | 0 |
| `pressure` | CPU at least 95% or less than 2 GiB available | 0 |
| `one_slot` | CPU at least 80% or less than 4 GiB available | 1 |
| `two_slots` | Otherwise | 2 |

A sample must start at or after submission and be at most one second old. Each new dispatcher consumes a separate sample. The sampler waits at least 400 ms between readings and runs outside the queue locks. A request can remain queued indefinitely under pressure or if `psutil` is missing. Use `stop NAME` or quit; no automatic fallback to fixed mode. Recovery can bring up a **new prompt**, not an automatic approval. `jobs` does not trigger a sample or reveal other owners' tickets.

The limit applies when reserving a slot, not during review or execution. A change in load does not revoke a slot, suspend a worker, extend a deadline or prevent cancellation. Approval still requires the existing checks before execution. Samples are not stored on disk. The pilot cannot reserve system memory or control other processes.

### Compare direct, fixed and adaptive runs

From a trusted checkout with the same dedicated scratch directory, run `python -B -X utf8 -m queue_lab.benchmark --disposable --rounds 3`. Unlike the console, **this runs code with scripted decisions on generated projects only**. It accepts no custom commands or projects, needs no Vitest install and doesn't contact a live queue. Use one to five rounds (default one); the first mode rotates each round. Run without competing benchmarks.

Each mode submits a Python unittest and npm test concurrently, then runs a separate cancellation trial. Adaptive admission can serialize the two checks. `direct` runs the generated commands in Windows Job Objects without queuing or Hermes. `fixed` and `adaptive` each use a fresh host, one dispatcher per check, and an immediate scripted `once` only for an exact matching prompt. That comparison includes dispatcher startup, approval handling and result collection. It does not time a human or measure the cost of the admission policy alone.

The `trials` JSON reports milliseconds. `first_feedback_ms` and `batch_ms` measure from batch submission until the caller sees the first and last terminal results. Host setup and teardown are excluded. `overhead_ms` is the signed difference from that round's direct batch. `cancellation_ms` starts at Stop after observing the slow check's live child and ends after checking its terminal state and that same child's exit. Compare successful trials only: require zero `errors`, `tree_empty: true`, a measured cancellation and exit code 0. A failed check or an aborted trial stops the comparison with exit 1. A false cleanup flag can mean missing proof; don't treat it as proof of a surviving process. The generated workload tests behavior, not throughput on a real project.

Interrupting a batch closes admission and requests cancellation before joining the benchmark clients. `host.stop()` does this for an embedded recipe lab too. It's a one-way stop for that host; still exit its context to drain and remove projects. A decision already accepted may have started work. If a sensor stays stuck for more than two seconds during shutdown, the lab reports a sampler error after attempting workload cleanup. The sampler thread may remain until the sensor returns.

## Rehearse a routing change (0.9.0)

Run `python -B -X utf8 -m queue_lab.rehearsal --disposable` with the pilot's Windows environment and dedicated trusted scratch. Add `--adaptive` to test headroom checks instead of the fixed pilot. This command runs generated Python tests with one scripted pilot decision. There is no install, live destination, transfer or `--apply` option. It does not read or change a real routing configuration.

Use a short, writable, absolute `QUEUE_LAB_SCRATCH` path (such as `C:/scratch/queue-lab`). The lab uses the on-disk case of a direct scratch directory so approval text still matches exactly. The rehearsal rejects redirected paths, `..`, roots longer than 239 UTF-16 code units and characters outside the runner's workdir alphabet: Unicode letters and numbers, ordinary spaces and `/\:_-.~+@=,`. This leaves room for the generated working directory. Use a shorter path if nested files hit a system limit. A setup failure includes guidance, not your path.

1. **Baseline:** Create private, synthetic routing settings in a new temporary directory. Check a generated project directly in a Windows Job Object. The host only supplies fixtures in direct mode.
2. **Stage:** Verify a byte-for-byte backup and a candidate route, then replace the temporary settings. Run the same type of check in a fresh lab, with an exact prompt match before approval. Keep one more prompt open and another ticket queued behind it.
3. **Stop and restore:** Close admission. Require both unresolved tickets to be cancelled without another grant, and the queued ticket never to have started. Missing worker homes or a failed grant scan block verification. Exit the host, verify workspace removal and restore the original settings byte for byte.
4. **Recheck:** Start a new direct check with new fixtures. This is not a retry of a pilot ticket. Discard the rehearsal files on exit.

Look for exit code 0 and `phase: verified`. Exit 1 identifies a failed phase. `restored` describes settings only: `null` if no rollback attempted, `false` if unverified, `true` after exact readback. A pilot failure or interrupt still attempts rollback but skips the direct recheck. A failed rollback never starts a fallback workload. Exit 2 means invalid options. A forced process kill can leave temporary files; there is no recovery service or automatic replay.

**Decision boundary:** Passing this exercise shows functional recovery on disposable data, not performance parity or readiness for a machine-wide change. Keep ordinary commands direct. Before considering a real migration, compare representative workloads, review any pending or active work with its owner, and agree on an explicit stop and rollback plan. Never copy pending tickets or reuse approvals across hosts.

## Real recipes in disposable projects (opt in)

`RecipeHost` is a separate, transient lab mode. It uses the same two-slot scheduler, worktree ordering, broker, request IDs and Windows process containment as the fixtures. Each slot starts an isolated CLI process that loads the Switchyard plugin from this checkout. Nothing is installed into Hermes. There is no connection to the live queue or your existing projects. Use trusted local scratch only: a Job Object controls lifetime, not access to your account.

Use the Windows Hermes Python environment from the main README, Git Bash and Node with its bundled npm. The following commands run actual checks with **scripted decisions for generated projects only**, not a live approval card. Both use `RecipeHost(vitest=True)`, which installs Vitest 4.1.12, Vite 8.4.3 and Rolldown 1.4.0 into a temporary project from the local npm cache, offline with install scripts disabled. Missing cache entries fail setup; there is no network fallback. Run these commands under your usual heavy-job wrapper on shared machines.

```bash
python -B -X utf8 -m queue_lab.recipe_demo
python -B -X utf8 -m unittest -v queue_lab.recipe_checks
```

For a single interactive check with no dependency installation, use this from the worktree root with `QUEUE_LAB_SCRATCH` set:

```python
from queue_lab.recipes import RecipeHost

with RecipeHost() as host:
    client = host.client()
    ticket = client.submit("api", "unittest", timeout=10)
    print(client.approval(ticket))
    answer = input("Type once to run: ")
    client.decide(ticket, "once" if answer == "once" else "deny")
    print(client.wait(ticket, seconds=60))
```

- The generated projects are `api` (Python `unittest`), `slow` (`unittest` with a sleeping child for cancellation or timeout), and `web` (`npm-test`, `npm-build`, and optionally `vitest`). No custom paths, commands, arguments or environment variables are accepted. `host.projects` is temporary; do not put personal files there.
- Only the submitting client handle can inspect, decide or cancel its ticket. Wait for `approval(ticket, seconds=60)` to return the actual prompt. It can time out while the job is still queued. No approval is requested until a slot is free. `preparing` loads the isolated host, `awaiting_approval` holds the slot for up to 60 seconds, `deciding` processes the choice and `running` means the supervisor reported a running check. Decisions are `once` or `deny`, never automatic on retry. Switchyard checks the worktree and recipe again at approval and before execution. It samples inputs while processing approval, not at the instant `decide` returns. Source files are not frozen.
- If a launch reply is lost, `reconciling` looks for the single matching approved job in that ticket's isolated session. The queue follows its status and logs without launching again. If the outcome cannot be verified, `unconfirmed` does not mean refusal. You can still request cancellation while the tree is active. Retry the same submission with its original request ID to retrieve its ticket, rather than submitting a second check.
- The dispatcher retries unavailable history, status and log reads for up to two seconds each. These retries never repeat a launch or approval. If status remains unavailable, the queue reports `unconfirmed`. Missing logs do not erase a verified outcome.
- `inputs` compares a sample, not the whole worktree. For `unittest` the sample covers only `.py` files under `tests/`; changes to imported code outside that folder can affect a test even when the sample is `unchanged`. For web checks it covers selected source and configuration files, excluding dependencies and generated outputs such as `node_modules` and `dist`.
- Use `wait` for a terminal record. The `fixture` field names the recipe. `started` and `finished` measure the whole occupied slot, including startup and approval. The supervisor's **execution** budget is 1–15 whole seconds, separate from the 180-second wrapper watchdog. For confirmed checks, `check` includes the Switchyard job ID, tree cleanup, metrics, input comparison and the last 400 characters of each redacted log stream. `output_complete` measures pipe EOF, not whether those excerpts contain the whole log.
- Cancelling a queued job never creates a prompt. For an approved job the host asks Switchyard to cancel, with Windows tree termination as a fallback. A cancelled wrapper alone is not evidence that code never ran. A crashed dispatcher or absent result is not success. After a host crash start a **new** lab; there is no SQLite replay of real workloads or approvals. The fixture-only recovery protocol below remains separate.

## One-process API

The original demo waits for real worker markers, prints overlapping PIDs, cancels queued and active work, holds one job longer than its execution budget **before** launch, then shows timeout, exit 7 and recovery. A failed check exits nonzero. Tests also hold live child process handles across cancellation and timeout.

- `with Queue() as q:` owns one in-memory queue and a new temporary subdirectory. `q.submit(submitter, project, fixture, timeout=10)` returns a ticket. Labels are exact, case-sensitive strings, not paths, identities or permissions. Submitters share two slots. The oldest eligible ticket goes first, skipping busy projects without reordering their own jobs.
- Only `pass`, `fail`, `hold` and `tree` are accepted. The last two use `ticket.ready()` and `ticket.release()`; `tree` runs an additional child. Launch creates a numbered workspace and runs isolated Python with the existing `switchyard/native.py` Job Object primitive and its environment allowlist. It does not import the plugin. There is no command, environment or working-directory input for a job.
- `q.status(ticket)` reports queued, running (including drain), or a final state. `q.wait(ticket, seconds=30)` limits the caller's wait only. Monotonic execution time starts at launch, including interpreter startup; the budget is positive and at most 15 seconds. Checks poll about every 10 ms, not in real time. Final timing includes drain.
- `q.cancel(ticket)` removes pending work without creating a workspace, or requests termination of the active tree. A stop accepted before result publication wins the completion race. Slots stay held until root exit **and** zero active Job Object members. Context exit cancels unfinished work and deletes the run directory. A launcher or cleanup verification error stops the coordinator rather than recycling an uncertain slot.

### Ticket and failure behavior

- Use the original ticket with its issuing queue. `status`, `wait` and `cancel` immediately raise `ValueError` for unknown tickets, including tickets from another run. A completed ticket still returns its result and repeat cancellation returns `False`.
- `ready()` can wait up to five seconds for the fixture marker. Cancellation wakes that wait. `pid()` and `release()` reject queued jobs immediately. Marker operations raise `RuntimeError` for cancelled or timed-out jobs, or when the workspace is no longer available. A cancellation request may still be draining: use `q.wait(ticket)` to confirm completion.
- A fatal coordinator error stops launches and terminates all active trees, including those for other projects. Before scratch cleanup, the supervisor waits up to five seconds total for root exits and empty Windows Job Objects. If it cannot verify this, it closes the handles as a fallback and reports the uncertainty on context exit. Context exit, new submissions and operations on unresolved tickets raise `RuntimeError` with the original exception as `__cause__`. This is not proof of cleanup. Already published results remain readable, including after context exit. If Windows also blocks scratch cleanup, the exit error names both failures and retains the cleanup exception as `__context__`. A cleanup failure on its own remains an `OSError`. Release any open scratch files before removing the affected run directory. Start a new `Queue` to retry.

## Share one queue across client processes

`python -B -m queue_lab.shared_demo` runs the scheduler in the host and uses separate Windows processes as clients. One client exits with a running job and a second job waiting. A different client cannot cancel either job. A replacement process gets the first client's handle, recovers both tickets, cancels the active tree and observes the waiting job succeed. The other project keeps running.

```python
from concurrent.futures import ProcessPoolExecutor
from queue_lab import SharedQueue

if __name__ == "__main__":
    with SharedQueue() as host:
        owner = host.client()
        with ProcessPoolExecutor(1) as sender:
            ticket = sender.submit(owner.submit, "alpha", "hold").result()
        with ProcessPoolExecutor(1) as replacement:
            assert ticket in replacement.submit(owner.tickets).result()
            replacement.submit(owner.cancel, ticket).result()
            print(replacement.submit(owner.wait, ticket).result())
```

Save the example in a Python file under the worktree root and run it with the same scratch setting. The process pool here only passes calls to trusted Windows processes. It is not the scheduler.

- **One host, two slots.** All clients of this `SharedQueue` share project ordering and execution budgets. The host holds the job handles. A second host is a separate experiment, not another way to attach to this one.
- **Identity follows the handle.** `host.client()` issues a new private `Client` each time. Pass it only to trusted processes acting for that owner. A PID, project name or ticket ID alone cannot recover a job. Never log the handle's fields, pass them on the command line or save them to a shared file. By default each host starts empty.
- **Calls.** `client.submit(project, fixture, timeout=10)` returns an opaque ID. `tickets()` lists this owner's IDs in acceptance order. `status(id)` returns project, fixture, state and monotonic submission time; terminal results add `started`, `finished` and `exit_code`. `wait(id, seconds=30)` returns the terminal record. `ready(id, seconds=5)` returns the fixture's marker PID, not proof it is still alive. `release(id)` signals the fixture. `cancel(id)` returns whether the request was accepted; wait for a final result to confirm drain. An unknown or foreign ID raises `ValueError` without identifying its owner.
- **Submissions.** Use a nonblank string for the project, a fixed fixture name and an `int` or `float` timeout in `(0, 15]` seconds. Invalid arguments raise `ValueError` without creating a ticket. You can retry with the same client.
- **Disconnects.** Even abrupt client exit leaves accepted jobs alone. There are no automatic retries. A lost reply or an early empty `tickets()` list does not prove the job failed to start. Retry with the same request ID as shown below. A caller wait timeout does not cancel a job.
- **Host exit.** Before closing the listener, the scheduler stops accepting submissions, cancels queued jobs without launching them and requests cancellation of running jobs. The host waits for handlers and process trees to drain before scratch cleanup. After a fatal coordinator error, restart the `SharedQueue` host. A dead host cannot confirm outcomes.
- **Lab limits.** Only the four fixed fixtures are available. Use a small number of trusted clients on one Windows machine. Each owner can submit up to 256 jobs per queue history; project labels are case-sensitive and at most 128 characters. Only shared queues open a local socket (ephemeral port on `127.0.0.1`, one bounded JSON request per connection). The private handle authorizes the caller; this is not encrypted transport, Windows account isolation, or a service for untrusted local users. There is no remote listener, real project execution, Hermes integration or change to the machine's shared queue. Forced host exit can leave scratch files; Windows Job Objects use kill-on-close.

### What happens during a slow recovery write

The supervisor checks deadlines, handles active cancellation and drains Windows process trees without waiting for SQLite. `status()` and `tickets()` read the last confirmed in-memory history. A newly submitted ticket is not visible until its insert commits. Registration, new submissions, launch claims, queued cancellation and a clean shutdown can still wait for storage.

After a tree drains, `finishing` means its slot is still reserved while the result is saved. It has no published exit code yet. `cancel()` returns `False` at this point; `wait()` waits for confirmation. The recorded duration ends at drain, not at the later commit. If the host crashes before the result commits, the next host reports `interrupted` instead of guessing the outcome. In-memory queues publish immediately without this intermediate state.

### When another writer holds the database lock

A temporary SQLite lock no longer stops unrelated workers when a launch claim or result takes more than five seconds to save. The scheduler retries the write while the host is open. A job waiting for its claim stays `queued` without using its execution budget. A drained job stays `finishing` until its result commits. Other running jobs still respond to release, cancellation and their own deadlines. A non-lock error saving a launch claim or drained result still stops the coordinator.

The two-second client reply deadline is unchanged. Submissions, registration and queued cancellations can wait behind other writers; once they have the writer, their own lock wait is limited to five seconds. Shutdown can shorten that wait but never extend it. A missing reply is not proof of failure. For a submission, reuse the same request ID. For a cancellation, check the ticket again: if saving a queued cancellation fails, the job can still run.

Closing the host stops launches and requests active cancellation immediately. All outstanding writes share a two-second grace period for lock contention, not two seconds per ticket. This limits lock retries, not Windows process cleanup, disk flushes or listener shutdown. If results or cancellations cannot be saved, close raises `RuntimeError`. Release the competing lock and reopen the same named queue with the original client handle. Check its tickets before submitting more work: unconfirmed claims become `interrupted`, and queued jobs whose cancellations never committed can resume.

## Retry a shared submission without creating a second job

Generate a request ID once per intended run. If the connection fails, send the same request again with that ID and the same owner. The scheduler returns the original ticket if it already accepted the request. If the original never arrived, the retry creates it. Concurrent copies share one ticket.

```python
from uuid import uuid4
from queue_lab import SharedQueue, SubmissionUncertain

with SharedQueue() as host:
    client = host.client()
    run_id = uuid4().hex
    try:
        ticket = client.submit("alpha", "pass", request_id=run_id)
    except SubmissionUncertain as error:
        ticket = client.submit("alpha", "pass", request_id=error.request_id)
    print(client.wait(ticket))
```

- Omit `request_id` or pass `None` for a fresh ID per call. `SubmissionUncertain` is a `ConnectionError`; its `.request_id` works even for generated IDs. A second timeout is also uncertain. If the client process itself may exit, retain your own ID outside it **before** submitting.
- IDs are case-sensitive strings of 1–128 ASCII letters, digits or `_.:-`. They are not credentials. Named queues store them in SQLite; do not use secrets. Within one owner's queue history, changing the project, fixture or numeric timeout for an accepted ID raises `ValueError`. Invalid requests reserve nothing. Other owners can independently use the same ID.
- A retry does not change queue position, reset the deadline or spend another ticket, even at the 256-ticket limit. It returns the same ticket for finished, cancelled and interrupted jobs too. **Use a new ID for a deliberate rerun.**
- The mapping lasts for the host lifetime by default. In recovery mode, reconnect to the same named queue with the previous owner handle before retrying after a crash. Old records without request IDs stay readable but cannot be matched by their inputs. A different queue or a new owner means a new request.

## Opt in to scheduler crash recovery

Named queues use SQLite write-ahead logging (WAL). On each open the host verifies WAL and `synchronous=FULL` on its writer before resuming jobs. Existing histories switch to WAL in place. If setup fails, the host stops without launching work. Close other database users, check that the local folder is writable and reopen the same queue. **Keep the files together:** `jobs.db-wal` can contain committed results not yet in `jobs.db`. Do not delete the `-wal` or `-shm` files or copy `jobs.db` alone. SQLite manages checkpointing. The default in-memory queue does not open a database.

Run `python -B -m queue_lab.recovery_demo` to crash a real fixture host and recover in another process. The demo uses and removes its own temporary store.

Start the original host with `SharedQueue(recovery="trial")` and keep its `owner = host.client()` handle in a separate trusted process. After a crash, start a replacement using the same name and `QUEUE_LAB_SCRATCH` on the same Windows boot:

```python
with SharedQueue(recovery="trial") as replacement:
    client = replacement.reconnect(owner)
    for ticket in client.tickets():
        print(ticket, client.status(ticket)["state"])
    # Keep this context open until work finishes. Normal exit cancels unfinished work.
```

Opening the replacement resumes work immediately, even before clients reconnect. The host is not restarted automatically. A new `client()` cannot take over old tickets. `reconnect` gives the same owner a fresh connection; losing every copy of the original identity means losing access to that history.

| Last saved state | Replacement behavior |
| --- | --- |
| Waiting, no launch claimed | Resume in original acceptance order, with the full execution budget and the same ticket. |
| Launch claimed, no final result | Report `interrupted`. Never replay automatically. `started` and `exit_code` are unknown; `finished` records when recovery classified the job. Submit a new ticket to retry. |
| Final result, including cancellation | Preserve it unchanged. A stop request alone is not a final result. |

The scheduler commits each submission before acknowledgement, records its claim **before** creating a workspace and commits results before publishing them. A crash between the claim and process creation can therefore interrupt a job that never actually ran. This favors avoiding duplicates over guessing. Inspect `tickets()` after a lost reply. Normal close stops admission under the scheduler lock; a dispatch already holding it may finish launching before cancellation.

Use a dedicated trusted local folder and a name of 1–48 lowercase ASCII letters, digits, `_` or `-`. One host can hold the Windows lock for that name at a time. The `queue-state-` folder retains SQLite history, including labels and owner fingerprints, not client keys. Do not edit, copy back or move the store during use. If old workspaces are locked or storage is unavailable, correct the problem and reopen the same queue. Remove its dedicated folder only when all hosts are stopped and you intend to discard the history. This lab does not cover machine reboot, disk loss or malicious storage changes.
