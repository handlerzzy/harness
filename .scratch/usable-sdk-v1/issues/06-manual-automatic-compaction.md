# 06: 手动与自动压缩上下文后继续任务

**What to build:** 使用者能够主动压缩已保存会话，也能在上下文接近显式模型限制时自动压缩并继续任务。摘要、保留消息和工具关系形成有效的新上下文；摘要失败或压缩后仍超限时明确结束。

**Blocked by:** 05：创建、保存并继续带资源的 Session。

**Status:** ready-for-agent

**Upstream reference:** 开始实现前，按[固定上游参照与本票模块映射](../../../UPSTREAM.md#sdk-implementation-reference)阅读对应源码及行为测试，并在 Comments 记录参照来源和必要取舍。

**Spec coverage:** 4, 39-42, 46-47.

- [x] 手动压缩通过统一模型访问层生成摘要，一次性摘要调用复用流式最终结果；复用已有 token 估算、切分和摘要能力。
- [x] 使用显式上下文窗口和输出限制确定有效输入预算；自动压缩阈值、保留策略等具体默认值有界、清楚且有文档说明。
- [x] usage 可用时按其语义使用，缺少时使用明确标明的估算；未知 usage 不按真实零用量处理，也不能导致完全跳过上下文管理。
- [x] 自动压缩发生在模型请求前或已完成交互的安全边界，不拆开必须成对保留的工具调用和结果，也不通过调用仅允许 idle 的接口破坏运行状态。
- [x] 手动与自动压缩均保存摘要记录及必要元数据；后续请求和重新打开的 Session 实际使用压缩上下文，近期必要消息及工具关联有效。
- [x] 摘要请求失败或压缩后仍无法满足上下文限制时，公开调用和事件给出明确结局；不会反复压缩、无限重试或发送已知仍超限的请求。
- [x] 使用公开 SDK/Harness、真实 JSONL Session、显式小上下文和可控摘要 HTTP 响应，分别触发手动和自动压缩；检查实际后续请求与重新打开后的上下文。
- [x] 同一边界覆盖缺省 usage、工具交互后的压缩、摘要失败和压缩后仍超限；沿用现有切分、估算、分支摘要与生成失败回归测试。
- [x] 文档说明调用方式、自动触发条件、估算依据、默认值及失败处理，保持当前公开手动压缩能力可用。

## Comments

- 2026-11-03：合并原十一张方案的 09 与 10，手动和自动入口共享摘要及持久化行为。自定义工具足够验证安全边界，因此不依赖内置编码工具票。

- 2026-11-04：参照固定 checkout `/tmp/pi-sdk05-upstream`，已核对 HEAD 为 `3da591ab74ab9ab407e72ed882600b2c851fae21`。阅读 `packages/agent/src/harness/compaction/compaction.ts`、`agent-harness.ts` 的 prepare/cut/summary、手动入口及 Session 保存；阅读 `packages/agent/test/harness/compaction.test.ts` 的估算、切点、保留上下文、拆分轮次、文件操作元数据、摘要失败与输出上限测试。补充阅读同一提交 `packages/coding-agent/src/core/agent-session.ts` 的 `_checkCompaction` / `_runAutoCompaction` 与 `packages/coding-agent/test/{agent-session-compaction,agent-session-auto-compaction-queue}.test.ts` 的持久化、事件及陈旧 usage 行为。
- Python 适配与取舍：沿用现有 Harness/Session 生命周期及树形投影、token 估算、切分、摘要与统一 Models 完成路径；不移植 coding-agent 的另一套 Session 协调、厂商错误识别或 overflow 自动重试。自动检查安排在每次模型请求之前（包括工具批次保存后的继续请求），内部共享压缩路径保持 turn 忙碌，手动入口仍要求 idle。补上上游 baseline 缺失 usage 时直接跳过管理的缺口，以估算兜底；保留消息的压缩前 usage 仅留作历史，不用来重复触发。真实零值与未知 usage 区分。
- 显式预算与有界策略：输入预算 W-O；默认 reserveTokens=O+min(16384,max(1,(W-O)//5))、keepRecentTokens=min(20000,max(1,(W-O)//4))；SDK 提供 compaction_settings。每次检查最多压缩一次，检查摘要请求本身与压缩后的请求大小；空/截断/失败摘要及仍超限均明确结束。每条摘要记录增加 contextUsage（来源、估算与实际计数）、reason、settings，后续及 JSONL 重开请求实际使用摘要上下文。文档列出默认值、估算依据、调用方式和失败/取消语义。
- 公开行为验证：`tests/test_sdk_compaction.py` 新增 20 项用例，以显式 W=4096/O=256、小窗口 SDK/Harness、受控摘要 SSE/HTTP 和真实 JSONL Session 覆盖手动/自动摘要、后续与重开请求、缺失/空/部分/真实零 usage、缓存输入语义、保留 usage 失效、多工具配对、空/截断/HTTP 失败/超大摘要、摘要请求本身超限、取消与关闭自动压缩后的硬预算。另用一个持续八次工具调用的任务验证拆分轮次压缩后的配对与完成。估算、切分、分支摘要、生成失败、Session 和生命周期已有回归继续保留。
- 审查修复：普通摘要和轮次前缀摘要共用内部响应校验，消除重复逻辑；公开回归先复现“最新工具结果大于 keepRecentTokens，但当前调用/结果仍可放入窗口”时回退保留全部历史导致失败，再将无后续安全切点时的 fallback 改为最近有效切点，保留完整当前工具批次并删除旧历史。固定上游存在同样 fallback，本地按可继续任务的验收标准修正并记录差异。
- 完整测试首次发现 6 个已有长 shell 输出 fixture 的命令参数与结果超出其旧 8192 窗口，触发新启用的压缩。仅为这些工具输出用例显式提供 128000 窗口，保留完整日志、实际请求结果、非零退出、超时和取消断言；小窗口压缩与超限由新测试覆盖。
- 最终验证：Python 3.11.16 完整离线 `pytest -q` **325 passed**（9.04 秒）；`ruff format --check src tests examples`（59 files）、`ruff check src tests examples`、严格 `mypy src`（39 source files）、`git diff --check` 及文档本地目标链接检查通过。沙箱内 asyncio.to_thread 唤醒受限，运行测试时使用沙箱外执行；未连接真实或付费模型服务。其他 Python 版本本轮未运行。

### Standards

以用户确认的 `a4c7bb787581b32bdd0b266b502618b0fee6ba8a` 为审查基点，由独立子代理执行。未发现仓库规范硬性违规；初审发现摘要响应校验重复这一项代码气味判断，提取共享校验后复核解决。切点修正及工具测试窗口调整经复核，无新增问题。最终 **0 项硬性违规、0 项未解决判断项**。

### Spec

另一独立子代理按本票与 accepted spec 审查。发现一项 P2：超出保留目标的最新工具结果导致切点回退、阻碍本可继续的任务。经公开 HTTP/真实 JSONL Session 回归复现并修正，复核确认当前工具调用与结果完整、仅执行一次、后续请求实际消费完整结果并可重开继续。工具输出 fixture 的显式窗口调整符合测试范围。无其他缺失需求、错误实现或范围扩张，最终 **0 项遗留问题**。

审查汇总：Standards 0 项遗留；Spec 0 项遗留；两轴发现的问题均已修复并复核。

### 2026-11-04：共享摘要完成路径的内存修复

- 手动/自动摘要及分支摘要均复用 `Models.complete_simple()`，本次累计快照内存修复自动覆盖这些调用，最终结果、错误及取消契约不变。根因、固定上游源码与行为测试参照、Python 取舍和公开内存回归详见 [票据 01 的本次修复记录](01-streaming-text-sdk.md#2026-11-04一次性完成的累计快照内存修复)。
- 完整离线回归 **334 passed, 1 skipped**，其中包含本票的持久化摘要、重新打开后继续、自动触发、摘要失败及取消测试；真实模型服务未运行。
