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
`baseline.json`, `workspace/`, `delivery/`, `changes.patch`, and command logs.
`child-results.jsonl` links the worker/run identity, baseline digest, actual
patch, command exit results and saved child session. The patch applies to the
recorded baseline and contains only changes made after delegation. Parent
changes made later do not enter that worktree. Completion means that the worker
finished its response; it does not mean its patch was integrated or independently
accepted. The main task's patch contains its own workspace changes.

This first ticket supports creation and one worker round. Requests with
`worker_id` or `sync_workspace: true` fail explicitly: persistent continuation,
steering, worker-level cancel/close, configurable capacity, integration and
workspace synchronization are delivered by the following tickets. The existing
capacity of two active workers and task-wide model budget/deadline apply.
`collaboration=False` removes delegation. Cancelling the whole task stops active
model/tool execution and retains partial worker files, patches and sessions.

Local execution requires Git and a usable shell. It runs native processes with
the user's environment, filesystem and network access. Worktrees separate code
copies; they are not OS sandboxes. Docker CPU/memory/PID/network limits apply only
to the explicitly selected Docker workflow. Local command timeout, captured-output
limit, model budget and task deadline still apply. Current-environment acceptance
does not establish macOS or Windows support.
