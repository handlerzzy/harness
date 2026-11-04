# 05: 创建、保存并继续带资源的 Session

**What to build:** 开发者通过公开入口选择内存或 JSONL Session，显式传入 skills 和提示模板，完成任务后在新进程打开历史继续提问。会话继续恢复对话依据，不自动接续或重放中断工具。

**Blocked by:** 02：通过自定义工具完成多轮 Agent 任务。

**Status:** ready-for-agent

**Upstream reference:** 开始实现前，按[固定上游参照与本票模块映射](../../../UPSTREAM.md#sdk-implementation-reference)阅读对应源码及行为测试，并在 Comments 记录参照来源和必要取舍。

**Spec coverage:** 5, 34-38, 43, 45-47.

- [x] 公开入口支持显式新建内存或 JSONL Session，以及打开已保存的 Session；可与模型、system prompt、工作目录和自定义工具共同配置。
- [x] 对话、工具调用、工具结果和必要的相关配置历史沿用现有存储能力保存；API key 等凭据不写入 Session。
- [x] 跨实例及新进程打开 Session 后，后续 HTTP 请求实际携带恢复的历史和正确匹配的工具结果，不仅验证 JSONL 能被读取。
- [x] 中断或失败的执行不会被记录为成功或在重开时自动重放；已保存历史可供判断后继续提问，不承诺 durable 执行恢复。
- [x] 保留已有树形 Session、分支和 JSONL 存储契约，公开组装入口沿用已有 Harness/Session 生命周期，不另建一套会话协调层。
- [x] 显式传入 skills 和提示模板后，可通过现有调用能力执行实际对话任务；验证资源内容或模板参数确实影响模型请求。
- [x] 资源接入复用已有加载能力；本票不扩展隐式配置继承、自动发现和热重载，资源选择由调用者明确提供。
- [x] 主测试使用真实内存/JSONL Session、临时目录、真实自定义工具与可控 HTTP；包含新进程重开，并保留现有仓库、分支和资源测试。
- [x] 提供新建、保存、显式打开、继续对话及资源注入的使用说明，说明凭据来源与会话历史恢复的边界。

## Comments

- 2026-11-03：合并原十一张方案的 07 与 08。此票仅依赖模型工具闭环，可以在 03、04 尚未完成时推进；中断历史行为可使用受控失败的自定义工具验证。

- 2026-11-04：实现公开 async `create_session(cwd=..., sessions_root=None)` / `open_session(path)`，分别沿用 InMemorySessionRepo 与 JsonlSessionRepo。指定 sessions_root 新建自动追加保存的 JSONL 会话；显式 path 打开历史。返回既有 Session，继续由 create_harness(session=...) 和原有 Harness 处理生命周期、保存点与树形历史，不增加另一套协调层。模型、system prompt、cwd、工具及凭据由当前调用者配置；已有配置变更历史保留，但不覆盖当前显式配置。
- 公开 `create_harness(skills=..., prompt_templates=...)` 接受已有加载器结果或 Skill/PromptTemplate 实例，传给 Harness resources，由既有 skill()/prompt_from_template() 执行实际对话；不自动发现、继承或热重载，也不自动改变 system prompt。docs/sdk.md 与 README 已补充内存/JSONL 新建、自动保存、跨进程显式打开及继续、加载器 diagnostics、资源参数和凭据来源说明。
- 固定上游来源：`/tmp/pi-sdk05-upstream` 已检出并核对完整 HEAD `3da591ab74ab9ab407e72ed882600b2c851fae21`。参考 `packages/agent/src/harness/session/{session,jsonl-repo,jsonl-storage,memory-repo}.ts`、`skills.ts`、`prompt-templates.ts`、`agent-harness.ts` 的历史投影、仓库创建/打开、资源加载和调用、消息保存点。行为测试参考 `packages/agent/test/harness/{repo,storage,session,skills,prompt-templates,agent-harness}.test.ts` 的 JSONL 重开、叶节点恢复、分支选择、配置变更、资源内容与参数、失败消息保存和保存点刷新。
- 中断恢复补充参照：同一固定提交的 `packages/ai/src/api/{transform-messages,openai-completions}.ts` 及 `packages/ai/test/transform-messages-copilot-openai-to-anthropic.test.ts` 的 trailing orphan calls / missing sibling results 行为。公开 SDK 测试先复现“调用已保存但结果缺失”导致后续 HTTP 无匹配结果，再在适配器请求投影中补 `No result provided`，仅补缺失结果，保留真实结果，不修改 Session、不伪造成功或重放工具。失败/取消的 assistant 仍只在 HTTP 投影中省略。Python 首版不移植上游跨模型签名、调用 ID 规范化或图像转换等无关能力。
- 验证：新增 `tests/test_sdk_sessions.py` 的 11 项公开 SDK/Harness + HTTP 行为测试，使用真实内存/JSONL Session、临时文件及自定义工具；新 Python 进程显式打开后捕获实际模型请求，覆盖成功工具历史、新配置与旧历史组合、全部/部分结果缺失、已发生副作用不重放、工具失败/取消不变成功、已选分支及资源正文/模板参数。先确认缺少公开入口、资源参数以及缺失匹配工具结果的失败，再实现对应行为。受影响回归 **123 passed**；`ruff format --check src tests examples`、`ruff check src tests examples`、严格 mypy 与 `git diff --check` 通过。沙箱内已有 asyncio.to_thread 唤醒限制，相关测试在沙箱外运行；未连接付费或真实模型服务。

- 审查阶段补充：资源参数的公开类型接受任意 Mapping，但既有格式化器只识别 dict 或属性对象。先用 MappingProxyType 在公开 HTTP 边界复现失败，再在 SDK 入口将 Mapping 规范化为 dict；Skill/PromptTemplate 实例保持原样。参数化测试覆盖加载器字典、只读 Mapping 与公开资源类三种形式。
- 最终验证：Python 3.11.16 完整离线 `pytest -q` 为 **305 passed**（8.78 秒）；`ruff format --check src tests examples`（58 files）、`ruff check src tests examples`、严格 `mypy src`（39 source files）、`git diff --check` 全通过。README 与 SDK 文档本地链接已检查。其他 Python 版本未在本环境运行。

### Standards

以本轮实施前提交 `0a418eaf56b8ed2cf7ebb665a21876d32a1ac1b0` 为基点，由独立子代理审查实现及资源 Mapping 修正：未发现遗留问题（0 项）。沿用既有 Session/Harness 分层、领域术语、公开 API 与存储契约；ticket 已记录固定上游及取舍。SDK 边界规范化符合资源类型约定，公开资源类保持不变。未发现值得报告的基线代码异味；未重复报告工具已覆盖的格式、lint 和类型规则。

### Spec

由另一独立子代理审查：未发现遗留问题（0 项）。显式内存/JSONL 会话、新进程 HTTP 历史及工具结果、失败/取消状态、分支选择、凭据边界和资源内容/模板参数均符合本票。缺失结果仅在请求投影补齐，与固定上游一致，无自动重放或伪造成功记录。Mapping 修正经复核，无需求遗漏或范围扩张。

审查汇总：Standards 0 项，Spec 0 项；两轴均无待修复问题。最终仅补充完成、验证和审查记录，运行时代码及测试未再修改。
