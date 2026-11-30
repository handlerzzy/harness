# Aster Harness SDK 使用参考

本文保留详细的 SDK 行为、工具协议和故障处理说明。项目概览与快速开始见 [README](../README.md)。

## 安装与可运行示例

需要 Python 3.11+。开发时可在源码目录运行 `python -m pip install -e ".[dev]"`。
发行产物使用 `uv build` 构建，部署环境只需安装 wheel：

```bash
python -m venv /tmp/aster-app
/tmp/aster-app/bin/python -m pip install /absolute/path/to/aster_harness-0.1.0-py3-none-any.whl
```

wheel 包含 SDK 和类型标记，不依赖开发工具。示例保存在源码发行包的 `examples/`，
运行时保持 `_common.py` 与两个脚本在同一目录；可把整个目录复制到应用环境。
SDK 调用本身只需要 `from aster_harness import create_harness, create_session, open_session`。

两个示例都从运行环境读取以下变量，不隐式加载 `.env`：

| 变量 | 含义 |
| --- | --- |
| `MODEL_API_KEY` | 服务凭据；不写入 Session 或验收报告 |
| `MODEL_BASE_URL` | Chat Completions API 根地址，不含 `/chat/completions` |
| `MODEL_ID` | 实际服务提供的模型标识 |
| `MODEL_CONTEXT_WINDOW` | 模型总上下文窗口，正整数且大于输出限制 |
| `MODEL_MAX_TOKENS` | 每次生成的输出限制，正整数 |
| `MODEL_CWD` | 可选工作目录；`--cwd` 优先 |
| `MODEL_SESSIONS_ROOT` | 可选的新建 JSONL 目录；`--sessions-root` 优先 |
| `MODEL_SESSION` | `chat.py` 可选的现有 JSONL 路径；`--session` 优先 |

简单命令行示例显示文本增量和实际工具启动事件；默认使用内存 Session。
通过 `--tools` 启用四个编码工具，通过 `--sessions-root` 新建持久 Session：

```bash
python examples/chat.py --tools --cwd /tmp/my-project --sessions-root .sessions "读取项目，运行验证命令并按结果回答"
# 从 stderr 的 Session: 行复制准确路径，在新进程中继续：
python examples/chat.py --tools --cwd /tmp/my-project --session /absolute/path/to/session.jsonl "刚才验证的结果是什么？"
```

新建目录与现有 Session 是互斥配置，使用 `--session` 前应取消 `MODEL_SESSIONS_ROOT`。
相对 JSONL 目录以工作目录为基准；现有 Session 路径以进程目录为基准。
模型连接、工具开关和工作目录均由当前进程显式提供。

真实任务 Python 示例同时也是显式选择的真实服务验收入口：

```bash
python examples/coding_task.py --cwd /tmp/new-disposable-project --sessions-root .sessions --report /tmp/aster-live-report.json
```

它在新目录创建错误的 `calculator.py`，让真实模型依次读取、编辑、写入修复说明、
执行验证并根据工具结果作结论，再用 `open_session()` 重新组装 Harness 继续提问。
未指定 cwd 时创建并保留一个临时目录，供检查文件和后续继续；已存在任务文件时拒绝重置。
示例没有模拟回复，也不会把模型声称成功当作通过：需要四个成功工具的事件、模型消费
指定验证命令结果的后续请求（按工具调用参数及标识关联，`echo verified` 不算验证）、
实际文件修改及独立验证命令的零退出码。独立验证使用宿主提供的
断言，不使用模型可修改的测试文件，不断言模型的固定措辞。
每次 prompt 默认限时 180 秒，可通过 `--timeout` 调整；到期会取消活动 Harness。

报告区分 `passed`、`failed` 和配置缺失或模型限制非法时的 `not-run`，记录时间、去除凭据和查询参数的
endpoint、模型、工具、验证输出/退出码和 Session 路径。退出码分别为 0、1、2；Ctrl-C 为 130。
真实结果与复现步骤见 [验收记录](acceptance.md)。

## Pi 参考与兼容范围

Pi `0.80.10` 对应的固定完整提交是架构参照，按 [ADR 0004](adr/0004-pi-as-reference-with-deliberate-scope.md)
主动取舍，不承诺逐字段或最新版兼容。

| 范围 | 本项目约定 |
| --- | --- |
| 继承 | Agent 循环、统一模型事件语义、工具 hooks/队列、树形 Session、JSONL、资源加载及摘要切分 |
| 扩展与适配 | Python 公共组装入口、Chat Completions 连接、四个编码工具、显式模型预算、缺省 usage 的压缩估算、有界请求重试、EOF 结算、独立安装验收 |
| 不承诺 | 全量 Pi API/默认值、厂商扩展、完整模型目录、其他模型协议的现成适配、OAuth/TUI/MCP/RPC/插件系统、隐式资源配置、崩溃后自动重放和跨进程并发写会话 |

本票不改变既有公开 SDK 参数或 Session 格式。历史发行名/导入名变化见
[迁移说明](migration.md)；继承模块对应见 [PARITY](../PARITY.md)。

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
为缺失结果补入 `TOOL_OUTCOME_UNKNOWN` 并提示先检查实际状态，已保存的真实结果保持原样，Session 中不会补写
成功或虚构执行记录。失败/取消的 assistant 消息保留在历史中，发送请求时省略。
缺失结果无法证明外部副作用是否发生；应用应检查历史及实际状态后显式继续提问。
这不提供崩溃后的执行接续、回滚、恰好一次执行或多个进程同时写入同一会话的保证。

## 上下文压缩

公开手动入口保持为 `await harness.compact(custom_instructions=None)`，仅在 Harness
空闲时调用。它通过 `Models.complete_simple()` 复用同一流式最终结果生成摘要，返回
`summary`、`firstKeptEntryId`、`tokensBefore` 和 `details`。JSONL Session 自动保存
compaction 记录，完整历史仍留在会话树中；后续请求及 `open_session(path)` 使用
“最新摘要 + 保留消息 + 压缩后的新消息”的上下文。内存 Session 使用相同规则。

```python
# harness 已按上文配置，且已有对话历史
checkpoint = await harness.compact("保留目标、关键决定和未完成的工作")
await harness.prompt("继续刚才的任务")
```

`create_harness()` 默认启用自动压缩。每次模型请求前检查上下文，包括新用户消息、
system prompt、工具声明和已完成的工具结果。检查发生在初始请求前，或一批工具全部
结束并保存之后；自动路径使用内部协调方法，保持运行中的 Harness 忙碌，不调用仅允许
idle 的公开 `compact()`。切点不以 toolResult 开始，保留的工具调用与结果一起进入请求。

设 `W = context_window`、`O = max_tokens`，有效输入预算为 `B = W - O`，必须为正。
默认参数随显式模型限制缩放：

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `enabled` | `True` | 启用自动压缩；手动入口始终可用 |
| `reserveTokens` | `O + min(16384, max(1, B // 5))` | 输入量超过 `W - reserveTokens` 时触发 |
| `keepRecentTokens` | `min(20000, max(1, B // 4))` | 按现有切分规则近似保留近期消息 |

例如 W=4096、O=256 时，B=3840，reserveTokens=1024，触发阈值为 3072，
keepRecentTokens=960。切分遵守消息边界，所以实际保留量可能超过目标；一个无法缩小的
近期消息或工具结果可能导致压缩后仍超限。摘要输出上限沿用已有策略，为 reserveTokens
的 80%（拆分轮次前缀摘要为 50%），且不超过模型的 O；拆分轮次最多生成两份摘要。

可通过 SDK 的 `compaction_settings` 或直接 Harness 的 `compactionSettings` 配置：

```python
harness = create_harness(
    **connection,  # 上文的显式模型连接、限制及 cwd
    session=session,
    compaction_settings={"enabled": True, "reserveTokens": 4096, "keepRecentTokens": 6000},
)
```

`reserve_tokens`、`keep_recent_tokens` 也可用；两个 token 设置必须为正整数，
并满足 `O <= reserveTokens < W`。配置需要匹配当前模型限制。
关闭自动压缩（`enabled=False`）仍会阻止已知超过输入预算的请求。
旧的直接 Harness 注入模型若没有显式窗口/输出限制，会保留原来的手动能力，自动检查
不生效；SDK 调用应始终提供两个有效限制。

上下文用量优先参考当前模型的最新有效 usage：totalTokens，或 input + output +
cacheRead + cacheWrite，加上其后的估算消息。Chat Completions 的 input 已扣除显式
cached_tokens，因此不会重复计算缓存输入。失败/取消消息、仅有部分计数的 usage、
其他模型和最新压缩前保留消息的 usage 不作为当前用量依据。显式零计数仍为零，未知
usage 不伪造为零。请求估算会作为保守下限，因此零计数也不会绕过上下文管理。

估算复用现有每 4 个 UTF-16 字符约 1 token 的规则，计入转换后的摘要包装、
system prompt、序列化工具声明，并为每条消息及请求增加 4 token 的 framing 余量。
它是近似值，不是供应商 tokenizer；不能保证捕获服务端的所有超限情况。
持久化 `details.contextUsage` 标明 `source`（`estimate` 或 `usage+estimate`）、
`usageTokens`（未知为 None）、`estimatedTokens`、`trailingTokens` 等，
`details.reason` 和 `details.settings` 记录触发原因与当时策略。不会把估算写成模型 usage。

每次请求前的检查最多压缩一次，再对压缩上下文检查 B；不要求压回触发阈值。
摘要请求本身也检查输入预算。摘要 HTTP/协议失败、空摘要、长度截断、取消或压缩后
仍超过 B 时，停止这次操作，不进入压缩循环，不发送已知仍超限的继续请求。
HTTP 瞬时失败仍遵循模型访问层已有的有界重试，不重放已完成工具。
手动失败抛 `AgentHarnessError(code="compaction")`；运行中自动失败返回
`stopReason="error"` 与 `errorMessage`，并正常结算 Agent 事件和 `settled`。
使用 `await harness.abort()` 可取消手动或自动摘要；自动路径返回 `aborted`。
摘要已保存但仍超限时，记录保留供检查；应用可显式调整限制、保留策略或历史后再继续。

订阅者可观察 `compaction_start` 与 `compaction_end`，reason 为 `manual` 或
`threshold`。成功保存时还发出既有 `session_compact`；end 的 `result` 表示成功，
`errorMessage` 与 `aborted` 表示失败/取消。`session_before_compact` hook 继续可用，
提供的摘要也会持久化并接受压缩后预算检查。

## 显式 skills 与提示模板

可选 `coding_prompt=True` 将已加载 skills 的名称、描述与位置目录和实际工具的编码规程追加到稳定 system prompt；全文仍按需读取。默认显式调用和资源发现契约保持不变。DeepSeek 的 `thinking_level`、网关 `provider`、分页读取、保留项目指令与压缩/缓存评测口径见[上下文工程](context-engineering.md)。注意 SDK 默认 `off` 现在会真正关闭 DeepSeek thinking；仓库任务和评测入口默认为显式 `high`。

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

Chat Completions retries at most twice before streaming starts, with 100 ms
and 200 ms exponential waits and ±10% jitter by default. Only HTTP 408, 429, 500, 502, 503, 504, timeouts, network
failures, and remote protocol disconnects are eligible, and only before any model
event (including `start`) has been published. Credential/configuration errors,
other HTTP statuses, malformed model responses, and cancellation are not retried.
By default the SDK preserves an interrupted response with `stopReason="error"`.
Opt into stream recovery using `create_harness(stream_max_retries=2)` or the
`streamMaxRetries` stream option. Each abandoned response is saved as a separate
failed message, followed by a fresh response; incomplete tool calls are never executed.
It never joins a second attempt onto the abandoned deltas. Retries
repeat the current request with its completed tool results, never the Agent task
or its already executed tools. This does not promise deduplication of work inside
the remote model service.

Configure this through the existing Harness options:

```python
await harness.set_stream_options({
    "maxRetries": 1, "streamMaxRetries": 2,
    "retryBaseDelayMs": 500, "maxRetryDelayMs": 10_000,
})
# Set both retry limits to 0 to disable retries.
```

`Models.stream_simple` and `complete_simple` accept the same options directly.
`maxRetries` is a non-negative integer; `maxRetryDelayMs` is a finite non-negative
cap on waits (default: 1,000 ms); `retryBaseDelayMs` defaults to 100 ms.
Valid `Retry-After` (seconds or HTTP date) and `retry-after-ms` replace local waits.
If the server's required wait exceeds the cap, recovery stops with
`errorCode="retry_after_exceeds_limit"`, instead of retrying too early or waiting indefinitely.
Quota/authentication failures and `x-should-retry: false` are not retried.
Request and stream retry counts are additive, not multiplied. Each HTTP attempt
has its own `timeoutMs` deadline, including heartbeat-only streams; cancellation
interrupts both requests and backoff. RepositoryTask also enforces its shared task budget.

Model streams emit `retry` events; Harness subscribers receive `model_retry` with
`attempt`, `retryKind`, `errorCode`, and `delayMs`. Interrupted attempts include their
failed message. Consumers should display separate attempts, not concatenate every
text delta across retries. Error messages include `errorCode` and `retryable`, plus
`httpStatus` when known. A retryable error can still end because its retry budget was exhausted.

When a provider explicitly reports a context overflow, Harness can compact and
repeat that model request once if automatic compaction is enabled. It retains the
failed attempt, preserves tool/result pairing, and stops if compaction fails or
the replacement request overflows again. This does not replay completed tools.

`create_harness(max_repeated_tool_failures=3)` enables a conservative loop guard:
three consecutive identical tool execution failures (name, arguments, failure output and exit code)
emit `loop_stalled` and stop further model rounds. Successful or changed results
reset the streak, so successful polling is unaffected. Unstarted sequential calls
are blocked after the guard fires; already running parallel calls may settle.
The SDK default is 0 (disabled); RepositoryTask enables it by default. The guard
does not replace request, time, or token budgets.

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

The SDK supports text, built-in and custom tool calls/results, optional thinking,
and manual/automatic context compaction using explicit model limits. Images and
additional provider-specific extensions are outside this entry point's current scope.
A premature EOF without a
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

`create_coding_tools(env)` retains its local SDK defaults. Applications that need
bounded task previews can explicitly pass `preview_bytes=4096` and
`capture_digest=True`; these are tool options, not hidden requirements on an
`ExecutionEnv` implementation. Failed Shell calls retain their structured
`details.exitCode` in error tool results. Custom tools may raise
`ToolExecutionError(message, result)` to preserve structured failure details;
ordinary exceptions continue to become text error results.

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

## Isolated repository tasks

`aster_harness.start_task` starts an explicit Linux/Docker task; the existing SDK
continues to use its local execution environment. The daemon must be local and
accessible, with cgroup v2 resource controls available. Select a prebuilt image
by its full `sha256:` image ID. The image must contain Python, `/bin/sh`, and
`tar`; dependencies must already be installed. Runtime networking is disabled.
The container's seccomp policy must permit a process to trace its own children
and the host kernel must support `PTRACE_GET_SYSCALL_INFO`; commands fail closed
when this monitor is unavailable. Monitoring system calls adds execution
overhead and means that a command cannot independently trace the same process.
An `ENOSPC` or `EDQUOT` in any task filesystem is treated as a task storage
failure. A traced `SIGBUS` is also treated conservatively as a possible storage
failure, even though signals caused by other faults can produce a false alarm.

```python
from pathlib import Path
from aster_harness import TaskConfig, start_task

config = TaskConfig(
    repository=Path('/path/to/source'),
    storage_dir=Path('/path/to/task-results'),
    image='sha256:' + '...',  # full 64-digit local image ID
    goal='Fix the failing test',
    api_key='your-model-api-key',
    base_url='https://model.example/v1',
    model_id='model-name',
    context_window=8192,
    max_tokens=1024,
)
task = await start_task(config)
unsubscribe = task.subscribe(lambda event: print(event['type'], event['task_id']))
result = await task.result()
unsubscribe()
print(result.reason, result.workspace, result.trace, result.error)
# During a run, task.cancel_wait() cancels a pending child wait only.
# Await task.cancel() to stop the entire task.
```

The source is copied, excluding its root `.git`; storage must be outside the
source. A literal occurrence of the configured API key in that copy is rejected.
Use a separate task storage directory and remove retained exports when no longer
needed. A task returns `completed`, `failed`, `cancelled`, or `cleanup_error`.
An unavailable export is represented by `workspace=None`; cancellation or a
failure can make the export unavailable. `completed` means the model run ended
normally, not that independent acceptance passed.

Defaults are two CPUs, 2 GiB memory, 128 processes, a 64 MiB workspace tmpfs,
a 64 MiB reserved snapshot tmpfs, 2 MiB per-command transfer/output limit and a
60-second command limit. These can be configured on `TaskConfig`. The temporary
filesystem is also charged against container memory. Snapshot delegation and
snapshot lifecycle are coordinated internally. Up to two overlapping child
investigations share a read-only snapshot. The parent can send messages to a
specific child and wait for child messages or completion notices; a wait timeout
or `cancel_wait()` does not stop child work. Events identify each child and run.
Exports are limited by the
workspace limit plus bounded tar metadata overhead. The container root is
read-only, networking is disabled and no host repository or Docker socket is
mounted. Required cgroup settings are checked inside the container. Docker or
constraint failures do not fall back to host execution.

Events have task, agent, parent-agent, run and (where applicable) tool-call IDs.
The local JSONL trace at `result.trace` records these identities and the end
reason without model content. It has a configurable 2 MiB limit;
`result.trace_complete` is false if recording fails or reaches that limit.
Subscribe immediately after starting. Model requests run on the host and are
never configured with the container's environment. The task's file tools confine
paths to `/workspace`; shell commands run inside the same container boundary.
