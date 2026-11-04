# Aster Harness SDK 使用参考

本文保留详细的 SDK 行为、工具协议和故障处理说明。项目概览与快速开始见 [README](../README.md)。

## Quick start

Configure a Chat Completions endpoint and use the public SDK entry point:

```python
import asyncio
import os

from aster_harness import create_harness


async def main():
    harness = create_harness(
        api_key=os.environ["MODEL_API_KEY"],
        base_url="https://api.openai.com/v1",  # API root, without /chat/completions
        model_id="gpt-4o-mini",
        context_window=128_000,
        max_tokens=2048,
        system_prompt="You are a helpful assistant.",
        cwd=".",
        temperature=0.2,  # optional; omitted by default
        timeout_ms=60_000,
    )

    def on_event(event):
        if event["type"] == "message_update":
            update = event["assistantMessageEvent"]
            if update["type"] == "text_delta":
                print(update["delta"], end="", flush=True)

    unsubscribe = harness.subscribe(on_event)
    result = await harness.prompt("Hello!")
    print("\n", result["stopReason"])
    await harness.prompt("What did I just say?")  # reuses the in-memory Session
    unsubscribe()


asyncio.run(main())
```

`prompt()` returns an assistant message, including on provider failure. Inspect
`stopReason`: `stop` is normal completion, `length` is the output limit, `error`
includes `errorMessage`, and `aborted` is cancellation. Agent subscribers observe
`message_update` events carrying shared model events, followed by `message_end`,
`turn_end`, `agent_end`, and Harness `settled`. Incremental `partial` messages are
snapshots; concatenated text deltas match the final text. Establishment failures
can produce an error without a model `start` event.

The adapter recognizes optional `reasoning_content`, response ID, routed
model ID, and token usage. Absent fields stay absent. In particular, missing
`usage` means unknown, while explicit zero counts mean zero; individual unknown
counts and costs are not filled with zeros. `usage.input` excludes explicitly
reported cached tokens, and `usage.totalTokens` retains the provider's count.
No pricing or synthetic thinking is added.

`harness.models.stream_simple(model, context, options)` returns an
`AssistantMessageEventStream`; await `stream.result()` for its final message.
`harness.models.complete_simple(...)` obtains the result from the same streaming
implementation. For example, summary callers can use:

```python
result = await harness.models.complete_simple(
    harness.get_model(),
    {"systemPrompt": "Summarize briefly.", "messages": [{"role": "user", "content": "..."}]},
    {"maxTokens": 256, "temperature": 0},
)
```

The model access class `Models` is also exported for explicit assembly with an
existing Agent or Harness. Existing injected `stream_fn`, `stream_proxy`, and
Harness APIs continue to work. Model dictionaries, messages, and stream option
mappings retain the existing camelCase field names. There is no API migration.

Pass `session=await create_session(...)` or `session=await open_session(path)`
to select a Session explicitly; existing `Session(...)` instances remain supported.
Otherwise history stays in memory. API keys stay on the model access object,
not in the model dictionary or Session. Pass `http_client=httpx.AsyncClient(...)`
to control the HTTP transport, including offline tests. The caller owns that
client and must close it; without one the adapter closes its own client per
model call. The 60-second default bounds each HTTP attempt, including response
reading; `timeout_ms` overrides it and must be finite and positive.

## Session 保存与继续

`create_session(cwd=..., sessions_root=None)` 显式新建内存 Session；指定
`sessions_root` 则复用已有 JSONL 仓库创建新文件，按工作目录归档。相对的
`sessions_root` 以 `cwd` 为基准，返回的 metadata 包含绝对 `path`。
每次创建得到独立会话，不会隐式查找或继续最近会话。

```python
import os
from aster_harness import create_harness, create_session, open_session

# 以下代码在应用的 async 函数内执行。
model_options = dict(
    api_key=os.environ["MODEL_API_KEY"],
    base_url=os.environ["MODEL_BASE_URL"],
    model_id=os.environ["MODEL_ID"],
    context_window=int(os.environ["MODEL_CONTEXT_WINDOW"]),
    max_tokens=int(os.environ["MODEL_MAX_TOKENS"]),
)
session = await create_session(cwd=".", sessions_root=".sessions")
# 不落盘时改用：session = await create_session(cwd=".")
harness = create_harness(
    **model_options, cwd=".", session=session,
    system_prompt="根据工具结果回答。", builtin_tools=True,
)
result = await harness.prompt("读取 README.md，记录项目的主要功能。")
metadata = await session.get_metadata()
print(result["stopReason"], metadata["path"])
```

Harness 在 `message_end` 时追加消息，配置变更沿用已有保存点机制；
等待 `prompt()` 完成即可，无需另调 `save()`。JSONL 保存对话、工具调用与结果、
模型/思考级别/启用工具的变更历史，保留现有 Session 树、分支、仓库和存储格式。

在另一个实例或新进程内，使用上一步输出的准确路径：

```python
# 在新进程重新构造上面的 model_options，凭据仍从运行环境读取。
session = await open_session("/absolute/path/from/metadata.jsonl")
metadata = await session.get_metadata()
harness = create_harness(
    **model_options, cwd=metadata["cwd"], session=session,
    system_prompt="根据工具结果回答。", builtin_tools=True,
)
result = await harness.prompt("刚才读到的主要功能是什么？")
```

`open_session(path)` 的相对路径以当前进程工作目录为基准；文件缺失或非法时
抛出 `SessionError`，不会新建会话。它重建已选分支，后续 HTTP 请求实际使用该分支的
对话及对应工具结果。旧分支仍保存在文件中，可继续通过现有 `Session.move_to()`、
Harness `navigate_tree()` 或仓库 `fork()` 操作。

打开会话只恢复历史依据。模型连接、API key、system prompt、工作目录、工具实现和
资源由当前调用者显式提供；配置历史可通过 `session.build_context()` 检查，不会覆盖
当前 Harness 配置。SDK 不把 API key、请求 headers 或整个连接配置写入 Session；
应用仍需自行管理写入对话、工具结果和自定义 metadata 的内容。

失败/取消的结果保留原有错误状态，不会记录为成功。重新打开不会自动执行已保存的
工具调用。若中断发生在调用已保存而结果尚未保存之间，适配器仅在后续 HTTP 请求中
为缺失结果补入 `No result provided`，已保存的真实结果保持原样，Session 中不会补写
成功或虚构执行记录。失败/取消的 assistant 消息保留在历史中，发送请求时省略。
缺失结果无法证明外部副作用是否发生；应用应检查历史及实际状态后显式继续提问。
这不提供崩溃后的执行接续、回滚、恰好一次执行或多个进程同时写入同一会话的保证。

## 显式 skills 与提示模板

通过已有加载器读取调用者指定的目录或文件，检查 diagnostics 后，将结果显式传给
`create_harness(skills=..., prompt_templates=...)`：

```python
from aster_harness import NodeExecutionEnv, load_prompt_templates, load_skills

env = NodeExecutionEnv(cwd="/path/to/project")
skills = await load_skills(env, ["resources/skills"])
templates = await load_prompt_templates(env, ["resources/prompts/review.md"])
if skills["diagnostics"] or templates["diagnostics"]:
    raise RuntimeError((skills["diagnostics"], templates["diagnostics"]))

harness = create_harness(
    **model_options, cwd=env.cwd, session=session,
    skills=skills["skills"], prompt_templates=templates["promptTemplates"],
    builtin_tools=True,
)
await harness.skill("review", "检查 src/ 下的错误处理。")
await harness.prompt_from_template("review", ["src/main.py", "错误处理"])
```

这里假定 skills 目录内有名为 `review` 的 SKILL.md；模板文件例如
`请检查 $1，重点关注 $2。完整参数：$ARGUMENTS`。`skill()` 将 skill 正文、来源路径
和附加指令组成实际用户消息；`prompt_from_template()` 替换 `$1`、`$2`、`$ARGUMENTS`
等参数后发起真实对话。两者使用同一模型、工具循环和 Session。也可直接传入已有的
`Skill` / `PromptTemplate` 实例或对应 mappings。

传入资源不会自动执行 skill、修改 system prompt 或发现额外配置；
`disable-model-invocation` 的 skill 仍可由应用显式调用。已有加载器的目录遍历、
忽略规则和模板参数语义保持不变。本入口不增加隐式配置继承、自动发现或热重载。
Session 保存调用后的消息，打开时如需再次按名称调用资源，应重新显式加载并传入。

## 请求与运行控制

Chat Completions retries at most twice (three attempts total), waiting 100 ms
and 200 ms by default. Only HTTP 408, 429, 500, 502, 503, 504, timeouts, network
failures, and remote protocol disconnects are eligible, and only before any model
event (including `start`) has been published. Credential/configuration errors,
other HTTP statuses, malformed model responses, and cancellation are not retried.
Once generation starts, a failure preserves the partial content with
`stopReason="error"`; it never joins a second attempt onto those deltas. Retries
repeat the current request with its completed tool results, never the Agent task
or its already executed tools. This does not promise deduplication of work inside
the remote model service.

Configure this through the existing Harness options:

```python
await harness.set_stream_options({"maxRetries": 1, "maxRetryDelayMs": 500})
# Set maxRetries to 0 to disable retries.
```

`Models.stream_simple` and `complete_simple` accept the same options directly.
`maxRetries` is a non-negative integer; `maxRetryDelayMs` is a finite non-negative
cap on exponential waits starting at 100 ms (default cap: 1,000 ms). Server
`Retry-After` headers do not extend these waits. Timeouts apply per attempt, so
the default HTTP work for one model call is bounded by approximately 180.3 seconds
including retries; cancellation also interrupts the backoff wait.

For concurrent cancellation, run `prompt()` in an asyncio task, then
`await harness.abort()` from another task; await the prompt task to obtain the
`aborted` result. Cancelling a subscriber alone does not cancel the provider.
For direct model calls, pass an `AbortController().signal` in options and call
that controller's `abort()`. Custom tools receive the same active `signal`:
check `signal.throw_if_aborted()` before work and between awaitable steps, or
use `signal.wait()` / `signal.add_callback(...)` to interrupt pending work. Release
resources in `finally`; synchronous blocking callbacks cannot be interrupted by
the event loop. Cancellation starts no further requests or tool callbacks.
Unstarted calls receive error tool results to keep history paired, and the final
assistant result is `aborted`. Request failures use assistant `stopReason="error"`;
ordinary tool failures use tool-result / `tool_execution_end.isError=True` and
can be handled by a subsequent model turn.

The SDK supports text, built-in and custom tool calls/results, and optional thinking.
Images, additional provider-specific extensions, and automatic context management
are outside this entry point's current scope; `context_window` records the
explicit model limit for later context management. A premature EOF without a
legal `finish_reason` is an error, even after a `[DONE]` marker. A legal finish
followed by EOF is accepted. Malformed JSON, HTTP failures, and timeouts terminate
both event iteration and result waiting.
The existing proxy likewise reports EOF without a terminal event as an error;
it closes the response after a terminal event and settles both waiters, including
on cancellation. It does not add proxy retries or a proxy server.

Provider request, payload, response, context, and lifecycle hooks use the existing
Harness paths. For compatible endpoints needing `max_tokens` instead of the
default `max_completion_tokens`, adapt the payload at that boundary:

```python
def legacy_token_limit(event):
    payload = event["payload"]
    payload["max_tokens"] = payload.pop("max_completion_tokens")
    return {"payload": payload}


harness.on("before_provider_payload", legacy_token_limit)
```

## 自定义模型与工具

### Injected provider example

For custom protocols, inject a `stream_fn`, attach one to the model as
`stream_fn`/`stream`, or use `stream_proxy`:

```python
import asyncio

from aster_harness import Agent, AssistantMessageEventStream


MODEL = {
    "id": "demo",
    "name": "Demo",
    "api": "custom",
    "provider": "custom",
    "baseUrl": "",
    "reasoning": False,
    "input": ["text"],
    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    "contextWindow": 8192,
    "maxTokens": 2048,
}


def stream_fn(model, context, options):
    stream = AssistantMessageEventStream()
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": "Hello from Python"}],
        "api": model["api"],
        "provider": model["provider"],
        "model": model["id"],
        "usage": {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "totalTokens": 0,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
        },
        "stopReason": "stop",
        "timestamp": 0,
    }
    asyncio.get_running_loop().call_soon(
        stream.push,
        {"type": "done", "reason": "stop", "message": message},
    )
    return stream


async def main():
    agent = Agent(initial_state={"model": MODEL}, stream_fn=stream_fn)
    agent.subscribe(lambda event: print(event["type"]))
    await agent.prompt("Say hello")
    print(agent.state.messages[-1]["content"][0]["text"])


asyncio.run(main())
```

Tools use the same call/result contract as the TypeScript runtime:

```python
from aster_harness import AgentTool


async def calculate(call_id, arguments, signal, on_update):
    return {
        "content": [{"type": "text", "text": str(arguments["a"] + arguments["b"])}],
        "details": {},
    }


calculator = AgentTool(
    name="calculate",
    label="Calculate",
    description="Add two numbers",
    parameters={
        "type": "object",
        "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        "required": ["a", "b"],
        "additionalProperties": False,
    },
    execute=calculate,
)
```

Pass `tools=[calculator]` to `create_harness(...)`, then call
`await harness.prompt("Use calculate to add 2 and 3")`. Tools can also be mappings
with the same fields. The Harness uses the existing Agent loop to execute calls,
send their results back to the model, and continue until the task ends. Existing
`set_tools`, active-tool selection, scheduling, and `tool_call` / `tool_result`
hooks remain available on the Harness.

### Built-in coding tools

Pass `builtin_tools=True` to `create_harness(...)` to enable `read`, `write`,
`edit`, and `bash`. They use the same `AgentTool` contract as custom tools and
can be combined with `tools=[calculator]`. Tool names must be unique; a collision
raises `ValueError` during SDK creation. Built-ins are disabled by default.
For an explicitly assembled Harness, use
`create_coding_tools(NodeExecutionEnv(cwd="/path/to/project"))` and pass the
returned tools to its existing `tools` option.

| Tool | Input | Behavior |
| --- | --- | --- |
| `read` | `path` | Read UTF-8 text; invalid bytes are replaced. |
| `write` | `path`, `content` | Create or overwrite a UTF-8 file, creating parent directories. |
| `edit` | `path`, `oldText`, `newText` | Replace one exact occurrence in a UTF-8 file. `oldText` must be nonempty and unique, including overlapping occurrences. |
| `bash` | `command`, optional `timeout` | Run a real shell command; timeout is a finite positive number of seconds. No command timeout is applied when omitted. |

Relative file paths and commands use the configured `cwd`; absolute file paths
are accepted. The working directory is a resolution base, not a filesystem
sandbox. Built-ins request sequential execution of a tool batch, preserving
model call order so an edit or verification command observes earlier writes.
Write/edit operations from the same tool set also share a mutation lock.
This does not coordinate other processes or independently created tool sets.

Missing/unreadable files, invalid inputs, and failed commands become readable
error tool results for the next model turn (`tool_execution_end.isError=True`).
Missing or ambiguous edit matches leave the file unchanged. Edit preserves
untouched bytes, including CRLF line endings and the UTF-8 BOM; matching is
literal, without fuzzy matching, newline normalization, or multi-edit extensions.

Bash returns combined stdout/stderr and an explicit `Exit code: N` in the model
result; successful results also expose `exitCode` in `details`. Nonzero exits
are tool errors, retaining their output and exit code in the error text. On
Linux, signal termination uses the shell convention `128 + signal number`.
This is opt-in via the execution environment's `signalExitCode` option; the
existing direct `NodeExecutionEnv.exec()` default remains unchanged.
`await harness.abort()` and command timeouts kill the command's process group,
including children still holding pipes after the main shell exits. The tool
waits for process/output cleanup before settling. Remaining background jobs in
that group are also terminated when the command completes; these tools do not
provide persistent background jobs. Agent cancellation skips later tools and
model requests. HTTP request retries reuse completed tool results, without
repeating file mutations or shell commands.

Model-visible read output keeps the first 2,000 lines or 50 KiB, whichever is
reached first, and points to the original full file. Bash keeps the last 2,000
lines or 50 KiB and saves full captured output to an absolute temporary log path.
Truncation is explicitly marked with `Full output: ...`; successful results
also expose `truncated` and `fullOutputPath` in `details`. Logs are fully flushed
before returning, including on timeout, cancellation, or nonzero exit; their
paths remain in error text. Captured shell text uses UTF-8 replacement decoding
and the existing sanitizer (removes binary control characters and carriage
returns). Logs persist for inspection; the application may delete them when
finished. Use `read` or targeted `bash` commands to inspect the reported path.

Observe generation separately from execution:

```python
def on_tool_event(event):
    if event["type"] == "message_update":
        update = event["assistantMessageEvent"]
        if update["type"] == "toolcall_delta":
            print("Generating arguments:", update["contentIndex"], update["delta"])
        elif update["type"] == "toolcall_end":
            print("Generated call:", update["toolCall"])
    elif event["type"] == "tool_execution_start":
        print("Processing call:", event["toolCallId"], event["toolName"])
    elif event["type"] == "tool_execution_end":
        print("Failed" if event["isError"] else "Succeeded", event["toolCallId"], event["result"])


unsubscribe = harness.subscribe(on_tool_event)
```

Model `toolcall_start`, `toolcall_delta`, and `toolcall_end` events describe
generation; they do not execute tools. `contentIndex` identifies each content
block, including interleaved calls. Argument deltas are raw JSON fragments;
`partial.content[*].arguments` stays empty until final parsing. A successful
`toolcall_end` contains the complete call. Direct `Models` access returns
`stopReason="toolUse"` and never executes tools itself.

The Agent processes calls only after a model response finishes. A normal
`tool_calls` finish maps to `toolUse`; arguments must parse as complete JSON and
pass the tool's schema before its callback runs. Existing schema coercion applies
(for example, a number may become a string when the schema requires a string).
`tool_execution_start` marks a processing attempt; validation, unknown-tool, or
hook rejection can end it with `isError=True` without invoking the callback.
Raise an exception from `execute` for a recoverable execution failure. These
failures become readable tool results for the model to correct and retry with
a new call. Inspect each execution event's `isError`; the final `prompt()` result
may still succeed after a corrected call.

A length-truncated response executes no tools, even if its arguments happen to
parse. The loop sends failure results so the model can reissue complete calls;
unparseable truncated previews remain empty. Invalid JSON on a normal tool finish,
missing/conflicting call identities, and calls with an unsupported finish reason
fail the model response (`stopReason="error"`) and execute none of its calls.
Failed/aborted assistant responses remain in the Session but are omitted from
subsequent HTTP history so incomplete calls are not replayed. Completed calls and
their results retain their IDs, names, arguments, and source order across turns.

## API layers

- `Agent` is the stateful runtime wrapper with subscriptions, abort support,
  steering, follow-up queues, and mutable configuration.
- `agent_loop` / `run_agent_loop` expose the low-level loop and event stream.
- `AgentHarness` adds persistent sessions, resource snapshots, hooks,
  compaction, branch navigation, and save-point events.
- `Session`, `InMemorySessionStorage`, `JsonlSessionStorage`, and both session
  repositories implement the upstream tree and persistence contracts.
- `NodeExecutionEnv` provides file, shell, temporary-file, cancellation, and
  streamed-output operations.
- `stream_proxy` reconstructs assistant message state from the upstream proxy
  SSE protocol.

Pythonic `snake_case` names and upstream-compatible `camelCase` aliases are
both available. Because `continue` is a Python keyword, call
`await agent.continue_()`; the exact upstream member is also reachable with
`await getattr(agent, "continue")()`.

## Verification

The repository checks formatting and linting with Ruff, the package with
strict mypy, and runtime behavior with pytest on Python 3.11, 3.12, and 3.13.
The regression suite covers event ordering, queue semantics, concurrent tool
settlement, schema coercion, JavaScript-compatible serialization and numeric
formatting, proxy partial JSON, compaction, session persistence, resource
loading, Unicode truncation, process cancellation, and isolated wheel import.

## License

MIT. The upstream project is also MIT-licensed; see [LICENSE](../LICENSE).
