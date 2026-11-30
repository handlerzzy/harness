# Aster Harness

**一个可嵌入 Python 应用的轻量 Agent Harness。**

围绕“模型响应 → 工具执行 → 结果回填 → 再次推理”的循环，提供流式事件、工具调度、会话管理和上下文处理能力。应用通过 `create_harness()` 组装模型和工具，也可以使用底层运行时构建自己的 Agent。

项目基于 [pi-agent-core-py](https://github.com/wesleyzhangwq/pi-agent-core-py) 继续开发，以 [Pi](https://github.com/earendil-works/pi) 为架构参考。

## 当前能力

| 层次 | 已实现能力 |
| --- | --- |
| 模型接入 | OpenAI-compatible Chat Completions、HTTP/SSE 流式解析、文本与工具调用生成、可选 reasoning 与 usage |
| Agent Loop | 多轮模型与工具闭环、参数预处理和 Schema 校验、工具前后 hooks、并行／串行工具批 |
| 运行控制 | steering、follow-up、协作式取消、生命周期事件与订阅 |
| SDK | `create_harness()`、`create_session()` / `open_session()`、显式 skills/提示模板、自定义工具、可选内置 `read` / `write` / `edit` / `bash` |
| 请求可靠性 | 有界请求重试、超时、取消传播、流式中断处理；已执行的工具不会因 HTTP 重试而重跑 |
| 会话与资源基础 | 树形 Session、JSONL 存储、分支与上下文重建、Skills、提示模板、摘要压缩 |

当前 SDK 默认使用内存 Session，也可通过 `create_session(cwd=".", sessions_root=".sessions")` 新建自动保存的 JSONL 会话，再用 `open_session(path)` 显式打开并继续提问。可用 `await harness.compact()` 手动压缩；SDK 默认也会在请求前按显式模型限制检查并自动压缩，缺少 usage 时使用估算。摘要和近期消息进入后续请求及重新打开的 Session；失败或压缩后仍超限会明确结束。策略默认值与配置见 [上下文压缩](docs/sdk.md#上下文压缩)。当前直接接入的模型协议为 Chat Completions，其他协议可通过模型层扩展。

DeepSeek 请求支持显式 thinking、缓存字段归一和历史参数原文回放；仓库任务使用稳定编码提示词、有预算的根目录 AGENTS.md 上下文和可复用前缀的摘要请求。SDK 可用 `coding_prompt=True` 启用编码规程与技能目录。配置变化、缓存覆盖率与评测口径见[上下文工程与 DeepSeek 评测](docs/context-engineering.md)。

## 快速开始

需要 **Python 3.11+**。在仓库根目录安装：

```bash
git clone https://github.com/handlerzzy/harness.git
cd harness
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Windows PowerShell 使用 `.venv\Scripts\Activate.ps1` 激活环境。

配置一个支持 Chat Completions 的模型服务，模型名与窗口参数按实际后端填写：

```bash
export MODEL_API_KEY="your-api-key"
export MODEL_BASE_URL="https://your-endpoint.example/v1"
export MODEL_ID="your-model-id"
export MODEL_CONTEXT_WINDOW="128000"
export MODEL_MAX_TOKENS="2048"
```

`MODEL_BASE_URL` 是 API 根地址，不包含 `/chat/completions`。示例从环境变量读取配置，不会自动加载 `.env`。

```bash
python examples/chat.py "请用一句话介绍你自己"
```

在自己的测试工作区启用编码工具：

```bash
python examples/chat.py --tools --cwd /path/to/workspace "读取 README.md，说明项目的入口与主要模块"
```

运行可检查文件结果的完整任务（使用上面的真实模型配置，可能产生服务费用）：

```bash
python examples/coding_task.py --cwd /tmp/new-aster-task --report /tmp/aster-live-report.json
```

示例会创建错误文件，让模型读取、修复、执行验证，再重新打开 JSONL Session 继续提问。
它根据真实工具结果、实际文件和独立验证命令判定成功。目录须没有已有任务文件；不指定
`--cwd` 时创建临时目录。命令行也支持 `--sessions-root` 保存和 `--session` 重开，详见
[示例配置](docs/sdk.md#安装与可运行示例)和[验收记录](docs/acceptance.md)。

启用工具后，Agent 可以访问文件并执行 Shell 命令。`cwd` 是路径解析基准；进程隔离和执行权限由宿主应用提供。

## 受限仓库任务

Linux 上安装发行包后，可使用 Docker 和 Git 在一次性任务副本中运行仓库任务。镜像必须预装项目依赖并以本机固定的 `sha256:` 镜像 ID 指定；容器禁网，模型请求由宿主发出。任务目录必须位于源仓库之外。

```bash
export ASTER_API_KEY="your-api-key"
aster-task --repository /path/to/repo --output /path/to/task-results \
  --image sha256:IMAGE_ID --goal '修改代码并运行项目测试' \
  --base-url https://your-endpoint.example/v1 --model your-model-id \
  --context-window 128000 --max-tokens 2048 --verify 'python -m pytest'
```

启动时选定的仓库内容（包括未提交和未跟踪文件，排除根目录 `.git`）保存在 `baseline.tar`；源仓库不被修改。每次任务在产物目录下创建独立子目录，保存 `report.json`、`events.jsonl`、Session、工作区、命令日志和相对于该基线的 `changes.patch`。Git 补丁无法表示空目录或特殊文件；遇到此类情况会保留可导出的工作区并报告补丁不可用。取消时尽力保存运行中快照，并将对应补丁标记为不完整。可用 `aster-task --help` 查看输出和工作区限额。

任务默认限时 1800 秒、最多派发 40 次模型 HTTP 请求、总预算 200000 个估算 token，可分别用 `--task-timeout`、`--max-model-attempts` 和 `--token-budget` 配置。普通请求、重试和压缩共享预算；每次派发前预留输入与输出额度，并以实际用量结算。任务输入预算按请求 JSON 的 UTF-8 字节数估算，上下文使用每四字节约一个 token 的估算；缺失的用量部分保留对应预留作为估算消耗，并计入未知用量次数。报告和轨迹区分已知用量、估算消耗、停止原因及资源释放状态；这些数字不是供应商账单或费用硬上限。

默认 `autonomous` 策略允许主 Agent 在上述固定容器限制内执行工具。加上 `--policy interactive` 后，Shell 和 `--verify` 命令每次执行前都需要输入提示中的 `approve <请求 ID>`；可重复使用 `--approve-tool write` 等选项让其他工具也需要审批。每次请求和决定写入任务目录的 `approvals.jsonl`，审批默认五分钟内有效，任务取消或截止时间会终止等待。无回答、拒绝、审批渠道或记录失败均不执行对应操作。

Python 应用可向 `TaskConfig` 传入 `policy="interactive"` 和异步 `approval_handler`；处理函数接收包含任务、运行、工具调用 ID 与实际参数的字典，只能返回 `True` 批准该次调用。工具审批不改变容器隔离和资源限制。

主 Agent 可用 `delegate` 发起最多两个并行的后台只读调查；同时活动的子任务共享同一快照，容量在清理完成前保持占用。启动结果包含任务、Agent、父 Agent、运行 ID 和快照版本，`child_started`、`child_start_failed`、`child_completed` 事件区分启动和最终结局。子 Agent 使用独立 Session，只能用 `read_snapshot` 读取快照中的相对路径，并可用 `send_parent` 向父 Agent 发消息；结果包含结论、已读证据、未解决问题及终止原因。快照在工具顺序执行的安全边界创建，包含任务副本中的未提交和未跟踪文件；创建时若发现其他容器进程则拒绝。主工具以无特权 UID 1000 运行；归档存于只有内部快照操作可访问的容器 `/snapshots` 限额空间，子读取还会验证内容摘要。快照生成时的临时文件计入工作区限额，最终归档计入 `TaskConfig.snapshot_bytes`（默认 64 MiB）；空间不足时调查启动失败。

主 Agent 可用 `send_child` 向指定子 Agent 发送消息，并用 `wait_child` 等待新的消息或完成通知；超时返回 `timeout`，不是子任务完成。Python 调用方可以在收到 `child_waiting` 事件后调用 `task.cancel_wait()`，取消当前等待而不停止子任务；`task.cancel()` 则停止整个任务。脚本回放使用 `main`、`child-1`、`child-2` 等启动顺序身份及各自的请求序号，实际 Agent 与运行 ID 记录在事件中。

子调查完成后，主 Agent 的写入、编辑及任意 Shell 操作会保守地要求先以 `verify_evidence` 读取每个子 Agent 实际读取过的路径。该工具返回当前文件内容，或明确标记文件不存在或不是普通文件；实际写入前会再次核对当前状态。任何写操作后都须重新验证，避免推测 Shell 命令的影响范围。`verify_evidence` 遵守配置的 read 审批策略。父子请求、重试、压缩和 Session 存储共享任务预算；取消会停止子工作并等待清理。子结果在限制内保存到 `child-results.jsonl`，保存失败通过任务结果和子完成事件明确报告。子结果作为不可信证据，不能替代审批或独立验收。

报告分别记录 Agent 终止原因、普通 Shell 命令结果和产物可用性；`--verify` 指定任务副本中的普通验证命令，其通过不代表独立验收通过。CLI 在任务完成、补丁非空且完整、Session 完整、验证命令及所有其他命令成功时返回 0；取消返回 130，其余情况返回非零值。产物保留在本地，可能包含仓库内容和任务输出，应按本地数据管理。

任务默认允许额外 2 次流式响应恢复和最多 2 轮验证修复，可通过 `--stream-max-retries`、`--max-verification-repairs` 配置为 0 关闭。失败响应单独保存，后续尝试重新开始，不拼接残片或重放已完成工具。验证命令非零退出时，宿主把有界失败证据交回 Agent 修复，再运行同一验证命令；最终验证失败会将任务标为失败。修复期间没有修改尝试且验证证据不变时提前停止。审批拒绝、执行环境故障、取消和预算耗尽不会触发修复；所有恢复继续共享原有请求、token 和时间预算。

任务默认在连续 3 次相同工具执行失败后停止，可通过 `--max-repeated-tool-failures` 调整（0 关闭）；成功结果会重置计数。请求退避带抖动并支持有上限的 Retry-After，重试、压缩恢复和验证修复事件写入轨迹。CLI 以最终验证结果判断修复是否成功，仍保留之前失败的验证记录。该机制限于当前进程，不自动重启任务或重放结果未知的工具。

每个子 Agent 的 Session 单独保存到任务目录的 `child-sessions`，`report.json` 中的 `child_sessions` 关联 Agent、父 Agent、运行和文件路径；保存失败会明确记录错误。主子 Session 共用存储额度，子 Session 同样可能包含原始内容。任务及评估报告的 `approval_wait_seconds` 单列审批等待总秒数，授权决定记录每次等待，事件包含时间戳和任务内经过时间；自主模式没有审批等待时为零。

发行安装、可复现演示、实测安全证据和限制见 [发行验收与安全证据](docs/release-acceptance.md)。

## Python SDK

```python
import asyncio
import os

from aster_harness import create_harness


async def main():
    harness = create_harness(
        api_key=os.environ["MODEL_API_KEY"],
        base_url=os.environ["MODEL_BASE_URL"],
        model_id=os.environ["MODEL_ID"],
        context_window=int(os.environ["MODEL_CONTEXT_WINDOW"]),
        max_tokens=int(os.environ["MODEL_MAX_TOKENS"]),
        system_prompt="你是一个简洁的代码助手，根据工具结果回答。",
        cwd=".",
        builtin_tools=True,
    )

    def on_event(event):
        if event["type"] == "message_update":
            update = event["assistantMessageEvent"]
            if update["type"] == "text_delta":
                print(update["delta"], end="", flush=True)

    unsubscribe = harness.subscribe(on_event)
    try:
        result = await harness.prompt("读取 README.md，概括项目的主要能力。")
        print("\n结束状态：", result["stopReason"])
    finally:
        unsubscribe()


asyncio.run(main())
```

同一个 Harness 会复用会话历史。`prompt()` 的结果包含 `stopReason`，调用方应处理 `stop`、`length`、`error` 和 `aborted`；错误信息位于 `errorMessage`。

自定义工具使用 `AgentTool` 声明参数约束与执行函数，再通过 `tools=[...]` 传入。模型生成工具调用的事件与真实工具执行事件相互独立：完整参数通过校验后，运行时才会执行工具。

更多工具示例、请求 hooks、重试边界、取消语义、[Session 保存与继续](docs/sdk.md#session-保存与继续)及[显式资源调用](docs/sdk.md#显式-skills-与提示模板)见 SDK 使用参考。

## 设计主线

```mermaid
flowchart TD
    App[Python 应用 / 命令行示例] --> Factory[create_harness]
    Factory --> Harness[AgentHarness]
    Harness --> Loop[Agent Loop]
    Harness --> Session[Session / JSONL / 资源]
    Session --> Context[上下文投影与压缩]
    Context --> Loop
    Loop --> Models[Models / 统一模型协议]
    Models --> Provider[Chat Completions / HTTP SSE]
    Loop --> Tools[参数校验 / hooks / 工具调度]
    Tools --> Env[文件系统 / Shell / 自定义能力]
    Env --> Loop
    Loop --> Events[生命周期与增量事件]
    Events --> App
```

- **模型层负责协议转换。** 供应商响应转换成统一的消息和模型事件，上层循环消费统一协议。
- **工具执行有明确边界。** 参数预处理、校验、前置 hook、执行和后置 hook 串联；工具失败作为结果返回给模型。
- **并行执行与历史顺序分别处理。** 工具完成事件及时发出，结果消息按模型原始调用顺序回填；内置编码工具将整批设为串行，保证写入、编辑和验证的顺序。
- **历史与上下文分离。** Session 保存分支历史，模型请求使用投影后的上下文，压缩围绕保留近期消息与生成摘要展开。
- **观察与控制通过事件和 hooks 接入。** 界面可以消费增量事件，应用可以在执行边界加入自己的策略。

## 代码导航

```text
src/aster_harness/
├── sdk.py                   # 应用组装入口
├── models.py                # 模型访问与统一调用
├── providers/               # Chat Completions 适配器
├── agent.py                 # 有状态 Agent 与控制队列
├── agent_loop.py            # 模型、工具和下一轮的核心循环
├── coding_tools.py          # read / write / edit / bash
├── event_stream.py          # 异步事件流
└── harness/
    ├── agent_harness.py     # 会话、hooks 与生命周期协调
    ├── session/             # 会话树与存储
    ├── compaction/          # 摘要与安全切点
    ├── env/                 # 本地执行环境
    ├── skills.py            # Skill 发现与加载
    └── prompt_templates.py  # 提示模板
examples/chat.py             # 真实模型的命令行调用示例
examples/coding_task.py      # 修复、验证及重开会话的真实任务
scripts/wheel_smoke.py       # 独立 wheel 安装后的公开 SDK 验收
tests/                       # 运行时、协议和工具回归
```

建议按 `sdk.py → agent_loop.py → coding_tools.py → harness/session/ → harness/compaction/` 阅读。`Agent` 和 `AgentHarness` 是使用底层循环的不同入口，应用组装通常从 `create_harness()` 开始。

## 开发与验证

使用 uv 时，也可以按锁文件安装：

```bash
uv sync --locked --extra dev
uv run ruff format --check src tests examples scripts
uv run ruff check src tests examples scripts
uv run mypy src examples scripts
uv run pytest -q
uv build
```

测试涵盖事件顺序、工具调度、参数校验、控制队列、Chat Completions 流式协议、取消与请求重试、工具输出处理、会话存储和压缩。普通测试只在 HTTP 边界替换模型，组合验收使用真实工具、文件及 JSONL，不需要凭据或付费请求。CI 配置了 Python 3.11 / 3.12 / 3.13 的检查和独立 wheel 行为验收。

真实服务验收需要显式运行 `uv run pytest --run-live -m live -s`，或直接运行上述任务示例。
配置缺失时记录为未运行；普通测试通过不能代替真实服务验证。执行范围、结果与独立安装
命令见 [验收记录](docs/acceptance.md)。

## 开发方向

- 在更多真实 Chat Completions 服务上验证首版范围。

当前定位是单进程可嵌入 SDK。会话恢复用于重建历史，工具副作用的撤销、外部操作的恰好一次执行和多租户隔离需要应用另行设计。

## 来源与文档

- [SDK 使用参考](docs/sdk.md)
- [命名迁移说明](docs/migration.md)：发行包名 `aster-harness`，导入名 `aster_harness`。
- [NOTICE](NOTICE.md)：原始项目与衍生关系。
- [UPSTREAM](UPSTREAM.md)：Pi `0.80.10` 的固定源码参考。
- [PARITY](PARITY.md)：继承的运行时实现与上游模块对应关系。

本项目采用 [MIT License](LICENSE)，保留 Mario Zechner 与 Wesley Zhang 的原始版权声明。

### 可选 Langfuse 观测

默认不连接外部观测服务。显式设置 `LANGFUSE_PUBLIC_KEY` 和 `LANGFUSE_SECRET_KEY`，并向 `aster-task` 添加 `--langfuse-url https://cloud.langfuse.com` 才会启用 Langfuse 的 OTLP/HTTP 导出；自托管实例可提供自己的地址。最终 JSON 报告的 `observability` 包含 `enabled`、`sent`、`failed`、`dropped`、`pending` 和 `root_sent` 状态；`sent` 仅统计接收端确认的任务事件，`root_sent` 单独标记根轨迹是否被接收端确认。确认表示接收端接受了导出请求，并不保证平台后续展示或存储成功。队列、单次请求与结束时刷新均有上限；平台不可用不会改变任务结果。审批的本地审计仍是执行门禁。

默认仅导出事件类型、随机任务/Agent/run 标识、有限的数值预算和允许的状态等元数据，不发送提示词、代码、命令、工具输出或自由文本错误。模型提供的工具调用 ID 通过 SHA-256 摘要关联，避免其携带的自由文本泄露。`--langfuse-raw-content` 会显式允许上传经过凭据筛选的事件内容；请仅在信任接收平台时使用。该选项不上传本地 Session 或产物文件，也不删除它们。

SDK 可通过 `TaskConfig(observability=LangfuseConfig(...))` 启用，`LangfuseConfig` 的 `include_raw_content` 默认为 `False`；运行中可调用 `task.observability_status()` 查看计数，结果对象同样包含计数及 `agent_id`、`run_id`。传入自定义 `http_client` 时由调用方负责关闭。原文过滤会移除配置的模型与 Langfuse 凭据、敏感字段和错误字段，但原文中仍可能包含其他机密，应谨慎启用。

本地通用 worker 的默认入口、权限与产物说明见 [Local repository workers](docs/local-workers.md)。显式传入固定 Docker image 仍选择原有容器流程。
