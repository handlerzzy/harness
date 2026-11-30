# Context engineering and DeepSeek evaluation

The coding application keeps a stable system prompt and tool catalog, appends task
facts to Session, and preserves bounded repository instructions across compaction.
These choices improve eligibility for DeepSeek's automatic prefix cache. Actual
cache hits remain a provider measurement, not a guarantee made by the SDK.

## Configuration and compatibility

`create_harness` accepts `thinking_level`, `provider`, and `coding_prompt`:

```python
harness = create_harness(
    api_key=api_key,
    base_url="https://api.deepseek.com",
    model_id="deepseek-flash",
    context_window=128_000,
    max_tokens=4096,
    cwd=repository,
    builtin_tools=True,
    thinking_level="high",
    coding_prompt=True,
)
```

Use `provider="deepseek"` explicitly for a gateway implementing the DeepSeek Chat
Completions contract. Official DeepSeek hosts are detected automatically; a model
name alone does not change a gateway's protocol. Generic providers retain their
existing output parameter and tool ordering. DeepSeek uses `max_tokens`, explicit
thinking controls, and stable ordering of tool definitions/schema properties.
Levels minimal/low map to low, medium/high/xhigh to high, and max to max.

**Behavior change:** the SDK/Harness default `off` now actually disables DeepSeek
thinking, including subsequent tool turns. Previously the option was ignored by the HTTP adapter. Repository tasks
default to explicit `high`, matching the official provider default previously used
by those tasks; their main and child Agents share this configuration. Both
`aster-task` and `aster-evaluate` expose `--thinking-level` and `--provider` and the
evaluation report records them. Direct `Models` calls without a reasoning option
retain provider defaults. Choose an output limit that covers reasoning and final
output; 4096 above is an example, not an optimum established by evaluation.

Assistant reasoning is preserved across tool loops, new user turns, Session
reconstruction, and retained compaction tails. DeepSeek tool-call argument JSON is
also retained verbatim when it still describes the current arguments. This avoids
gratuitous formatting changes when replaying the provider's earlier output.

## Stable coding instructions and bounded repository context

The repository-task application composes workflow rules from its actual tools.
The SDK opts in with `coding_prompt=True`; otherwise its supplied system prompt
and explicit resource contract remain unchanged. Loaded skills contribute only
their catalog, sorted by name, with full contents loaded on demand. Dates, task
IDs, progress and changing budgets are not inserted into the system prefix.

Repository tasks load a regular root `AGENTS.md` once from the immutable input
archive, with at most `min(16384, output_bytes, max(256, context_window-max_tokens))`
raw bytes. They do not follow links or read host ancestor directories. Ingestion
uses the normal read authorization, including interactive approval when configured;
denial stops the task before a model request. Truncation is explicit. This does not
silently bypass read approval to make an evaluation faster.

The selected content, source, size, digest and truncation status are saved as a
`repository_instructions` custom message. Session projection keeps the latest
such message before the checkpoint, verbatim, after compaction. It counts toward
the input budget. Root instructions are not continually rediscovered or rewritten
on every step. The workflow directs the main Agent to read applicable subdirectory
rules and changed files through its tools; this is not a recursive instruction
watcher. Children keep their separate read-only snapshot context.

The `read` tool supports a 1-based line `offset` and positive `limit`. A page reports
the next offset when more lines remain. Existing byte/line output caps and task
evidence references still apply; long single lines may need evidence byte ranges.
All file reads still use the configured execution environment and authorization.

## Cache-aware compaction

Before each model request, Harness considers system, tools, messages, output
reserve and framing. For a DeepSeek request whose projected history begins with
the Session prefix selected for summarization, compaction:

1. Reuses the current system and tool definitions and the exact selected message
   prefix, including earlier checkpoints, reasoning and tool call/result pairs.
2. Appends a summary instruction at the end, with `tool_choice=none`. This request
   does not execute tools; unexpected tool calls, errors, cancellation, empty output
   and truncated summaries are rejected.
3. Requests retention of goals, constraints, current work, failures and exact evidence references.
   It rejects a checkpoint that is not smaller than the replaced content, accounting
   for framing and instructions retained separately.
4. Records `summaryStrategy=prefix` and `summaryUsage` in checkpoint details, then
   rebuilds the model context from pinned repository rules, checkpoint and recent
   messages. Original Session entries remain available for audit.

When a context hook changes the selected prefix, or for another provider, the
existing serialized-summary path remains available. The prefix eligibility check
is not a promise of a server cache hit. Compaction replaces historical content, so
subsequent requests must rebuild part of their cached context. The implementation
does not repeatedly prune already-small task results, add cache-warming calls,
or retry arbitrary provider errors as context overflow. It retains the existing
bounded failure behavior. Char-based estimates remain approximate.

## Evaluation measurements

Usage supports both `prompt_tokens_details.cached_tokens` and the official
DeepSeek `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens`. They normalize to
uncached `input`, `cacheRead`, and `output`; simultaneous aliases are not counted
twice, invalid negative counts are ignored, and absent cache counts stay unknown.

Task-wide budget counters include main, child, retry and compaction requests:
`cache_read_tokens`, `cache_miss_tokens`, and `cache_usage_attempts`.
`evaluation.json.cache` reports the token-weighted hit ratio over cache-reported
input, reported/unreported attempts, and known input without cache details. Zero
reported input yields a null ratio. A high ratio with poor coverage is not evidence
of a high task-wide ratio. Cached input still occupies context and resource budget.

Successful assistant messages store `timeToFirstTokenMs` and `durationMs` from
the HTTP attempt. First-token timing includes reasoning or tool-call deltas, not
only visible answer text. It excludes earlier retry/backoff attempts; it is not an
end-to-end task latency. Session persists the values and filtered Langfuse metadata
can export them without uploading message content.

The evaluator accepts an optional `--cached-input-price-per-million` alongside the
existing input/output prices and currency. Known cache reads use that price; known
input without cache details uses the ordinary input price. Unknown or estimated
usage remains excluded and visible. Without a cache price, the existing conservative
single-input-price estimate remains. The report records all configured prices;
this is an estimate, not a provider invoice.

Before a new quality evaluation, calibrate on development tasks, freeze the source
digest, model alias, thinking level, output/context limits, task budgets, policy and
prices, then run the held-out schedule without tuning on its failures. Historical
results from the earlier prompt/profile are a separate baseline. Include long tasks
that actually trigger multiple compactions and compare retained constraints,
evidence recovery, success, cost, cache coverage and latency. The offline regressions
verify these mechanisms; they do not establish a percentage improvement in live
DeepSeek cache hits or task quality.

## Sources and deliberate adaptations

- Baseline remains [UPSTREAM.md](../UPSTREAM.md), Pi `3da591ab74ab9ab407e72ed882600b2c851fae21`:
  agent Harness, compaction source/tests, coding-agent tools, and ai Chat Completions
  adapter/behavior tests were consulted. The baseline already has DeepSeek thinking
  controls and official cache-field fallback; this corrects local omissions.
- Supplemental Pi `fb0fe823539f6d04850f6e34748c01f01f212e1f`: structured coding prompt
  and tool/schema stability; no switch to Pi 1.x storage or pi-durable.
- Supplemental DSH `841f76d3c51966375ebed9b25512ebce4ac02079`: prefix-replaying
  summarizer, shrink validation, and bounded durable instructions. The Python
  adaptation retains Session's tree format and Chat Completions, with no Cordis,
  Messages adapter or deferred tools migration.
- DeepSeek [thinking protocol](https://api-docs.deepseek.com/guides/thinking_mode/)
  and [cache semantics](https://api-docs.deepseek.com/guides/kv_cache/), checked on
  2026-11-29. Dynamic provider behavior should be rechecked before future changes.
