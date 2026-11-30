# Local repository workers

`start_task(TaskConfig(...))` uses local execution when `image` is omitted.
The source must be the root of an existing Git worktree with a commit. The main
Agent works in a retained detached worktree under `storage_dir`, outside the
source repository. Preparing it does not change the source branch, index,
staged changes, unstaged changes, or untracked files.

```python
from pathlib import Path
from aster_harness import TaskConfig, start_task

config = TaskConfig(
    repository=Path("/path/to/repository"),
    storage_dir=Path("/path/to/task-artifacts"),
    goal="Delegate the independent investigation, then implement the fix",
    api_key="...",
    base_url="https://your-provider.example/v1",
    model_id="your-model",
    context_window=32768,
    max_tokens=4096,
    verification_command="python3 -m pytest -q",
    worker_include_paths=(".local-config",),  # explicit ignored paths, if needed
)
task = await start_task(config)
result = await task.result()
```

The CLI uses the same default. Supply the usual repository, output, goal, model
and verification arguments; `--worker-include PATH` can be repeated. Supplying
`--image sha256:...` (or `TaskConfig(image="sha256:...")`) explicitly selects the
existing Docker workflow and its read-only investigator tools. An invalid Docker
image never falls back to local execution. Omitting `image` (or passing `None`) selects local execution. Explicit empty or
malformed image values fail validation, including an empty `--image` argument.
Existing positional `TaskConfig` arguments retain their order.

The main Agent's `subagent` tool accepts a self-contained `task` and optional
`context_mode` (`fresh`, the default, or `fork`). It immediately returns a host
worker ID, run ID and workspace path. The worker has the same coding tools,
ordinary workflow instructions and execution policy as the main Agent, and can
search with shell tools, summarize files, edit code and execute verification.
It has no delegation tool. Each restricted operation requests its own approval;
a parent's one-time approval does not authorize a worker operation. Project
instructions are read through the same policy.

Fresh workers receive project guidance and their task without ordinary parent
history. Fork workers receive the parent's effective completed context, including
existing compaction summaries; the current incomplete tool batch is excluded.
The worker's final response can be ordinary text. It is delivered separately from
the startup receipt, during the main Agent's work or after its current response
ends. `send_parent` sends intermediate notices; `wait_child` waits for a notice.
Ending one main response does not cancel a running worker.

To continue the same worker, call `subagent` with its `worker_id` and a new
`task`. An idle worker starts a new run with its existing Session and worktree;
a running worker accepts the task as steering, consumed after the current tool
batch. Each run has its own `run_id`, report and patch; steering receipts have
a `message_id`. A message left unprocessed by cancellation or failure is
reported as `child_message_unprocessed` and as a `message_unprocessed`
notification, with that ID. Reusing an identity with `context_mode` is invalid.
Neither ordinary continuation nor steering copies the parent's later files.

`cancel_worker` stops the current worker run and waits for it to stop. It keeps
the Session, worktree and partial artifacts, and the parent may explicitly
continue the worker in the same task process. `close_worker` stops a running
worker if necessary and closes its identity; its worktree and artifacts remain
at the returned path, including unintegrated changes. An unknown or closed ID
is rejected. If stopping cannot be confirmed, the operation fails and the
worker remains unavailable rather than deleting its worktree or reporting a
successful stop. Waiting for notifications, including a timeout or
`task.cancel_wait()`, does not cancel a worker.
If a steered request is cancelled before the worker produces a model response,
the host reports it as unprocessed and omits it from later model contexts; the
saved Session remains an audit of what happened. To dispose of retained work
explicitly, call `discard_worker` with a **closed** worker's ID. This deletes
its retained workspace, per-run worker artifacts and saved worker Session;
report records and task traces remain and may refer to paths that no longer
exist. Integration is a separate action from completion. A completed delivery
remains available for explicit integration after `close_worker`, until the closed
worker is discarded.

Each worker has an independent worktree seeded from the main Agent's **actual
working content** at delegation: tracked modifications and deletions, and new
non-ignored files. Explicit `worker_include_paths` add ignored files or directory
contents. Tracked files remain included even if ignore patterns match them.
Captures compare file contents, metadata, index, HEAD and selected paths to detect
source changes and fail explicitly; retry the delegation after external writers
stop. Only Git executable bits are represented; ordinary file and directory
permissions in copies are normalized to 644/755. The source permissions remain
unchanged. Symlinks, hard links, special files, submodules, unmerged indexes,
sparse checkouts, nested repositories and non-Git directories are rejected.

Artifacts remain under `<storage>/<task>/workers/<worker>/`: `baseline.tar`,
`baseline.json`, `workspace/`, per-run `delivery-<run_id>/` and
`changes-<run_id>.patch`, and command logs.
`child-results.jsonl` links the worker/run identity, baseline digest, actual
patch, command exit results and saved child session. The patch applies to the
recorded baseline and contains only changes made after delegation. Parent
changes made later do not enter that worktree. Completion means that the worker
finished its response; it does not mean its patch was integrated or independently
accepted. The main task's patch contains its own workspace changes. A run whose
host patch or report record cannot be retained is reported with an error and is
not offered for integration.

Set `TaskConfig.worker_capacity` (or CLI `--worker-capacity`) to a non-negative
integer; the default is 2 and 0 rejects new worker runs. Capacity counts runs
being prepared, executed or finalized, and stops whose resource release has not
been confirmed. Idle workers do not occupy a slot. Continuing a running worker
does not use another slot; starting a new turn on an idle worker requires one.
The main Agent and every worker share the task-wide model attempt and token
budget and deadline. Exhaustion stops the whole task and retains worker artifacts.
`collaboration=False` removes delegation entirely. The existing explicit Docker
delegation path retains its separate two-child limit.

The main Agent can call `integrate_worker` with the host-issued `worker_id` and
completed `run_id`. The host compares captured file contents, modes and deletions
against the worker's last accepted delivery (or its initial baseline), and merges
them with the current main worktree. Integration is serialized with main workspace
mutations. A conflicting delivery is left untouched and reports the affected paths
and retained worker artifacts; the main Agent may resolve it or continue that worker
with revision instructions. After reviewing those paths and editing the main
workspace as needed, the main Agent may repeat the integration with
`resolve_conflicts: true`. Conflicting paths then keep the current main workspace
content, non-conflicting changes are applied, and the run is recorded as accepted;
the receipt lists `conflicts_resolved`, and later runs are compared with this
delivery. Without that explicit option, no part of a conflicting delivery is
applied. Repeating an accepted run or submitting an older run returns
`already_integrated`; a later run contributes only changes since the last accepted
run. Permission checks still apply to each affected path. Each integrated path is
authorized as a host-side write under the main Agent's write policy; the approval
subject contains the resulting path, content or deletion, mode, digest, worker ID
and run ID. One-time approvals remain one-time.

Integration records include the worker and run, the initial baseline digest, the
actual comparison base digest and its run (when the base is a previous delivery),
the delivery digest, and the resulting workspace digest. Host verification executes
on the combined main workspace; its result records the workspace digest and is
incomplete if the workspace changes while the command runs or before final export.
Applied files are
recorded before the version is captured. If capture fails, the tool returns
`integrated_unverified` with the reason; a retry reports that prior state without
applying the delivery again. Multi-file changes are staged first; if a later write
fails, the host attempts to restore earlier paths and reports any paths it could not
restore. A worker finishing, an integration succeeding, and combined verification
passing are distinct outcomes. Outside processes are not isolated from the worktree.

Pass `sync_workspace: true` with an existing idle worker and a new `task` to
merge the current main workspace into its worktree before continuing. Ordinary
follow-ups retain the previous worktree, and a running worker cannot be synced.
Synchronization keeps unintegrated worker changes and returns `conflict` with
the paths and worker workspace if the changes cannot be merged; no new worker
run starts until the conflict is addressed. The worker keeps its conversation
history and is told to recheck observations of files after a sync. Its next
patch and integration use the synchronized main content as the comparison
baseline, so main changes are not redelivered as worker contributions. A
cancelled preparation leaves both workspaces intact.
Cancelling the whole task stops active
model/tool execution and retains partial worker files, patches and sessions.

Local execution requires Git and a usable shell. It runs native processes with
the user's environment, filesystem and network access. Worktrees separate code
copies; they are not OS sandboxes. Docker CPU/memory/PID/network limits apply only
to the explicitly selected Docker workflow. Local command timeout, captured-output
limit, model budget and task deadline still apply. Current-environment acceptance
does not establish macOS or Windows support.
