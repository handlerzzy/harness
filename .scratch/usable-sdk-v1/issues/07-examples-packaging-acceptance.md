# 07: 交付示例、可安装 SDK 和完整验收

**What to build:** 开发者能够从构建产物安装 SDK，按文档运行 Python 示例和简单命令行示例，完成读取、修改、执行验证并继续会话的任务。维护者能重复运行确定性验收，并独立验证真实 Chat Completions 服务的实际可用性。

**Blocked by:** 04：使用内置编码工具完成修改与验证闭环；06：手动与自动压缩上下文后继续任务。

**Status:** ready-for-agent

**Upstream reference:** 开始实现前，按[固定上游参照与本票模块映射](../../../UPSTREAM.md#sdk-implementation-reference)阅读对应源码及行为测试，并在 Comments 记录参照来源和必要取舍。

**Spec coverage:** 1, 44-49.

- [x] 提供真实任务 Python 示例和简单命令行示例，接受运行环境中的模型、地址、凭据、工作目录和会话配置，使用正式公开 SDK 入口。
- [x] 示例能读取临时项目中的错误文件、修改内容、执行验证命令、消费实际结果后给出结论，并能重新打开 Session 继续提问；不以固定模拟回复代替真实服务模式。
- [x] 普通确定性验收只在 HTTP 服务边界替换模型，使用真实四个工具和 JSONL Session；验证实际文件、命令结果、后续请求及必要事件，包含多轮和多个调用。
- [x] 文档覆盖安装、模型及上下文配置、事件订阅、自定义工具、四个内置工具、错误、取消、有限重试、Session 继续、资源接入和手动/自动压缩，并与各票已完成说明保持一致。
- [x] 文档说明 Pi 是参考架构，允许主动取舍；清楚列出本项目继承、扩展和不承诺的兼容范围，有公开 API 变化时提供迁移说明。
- [x] 提供显式选择的真实 Chat Completions 验收入口，普通测试无需凭据或付费请求；真实验收依据文件和验证命令结果判定，不断言固定模型措辞。
- [x] 真实 endpoint、模型和凭据由验收环境提供；记录实际执行结果及服务范围，配置缺失时明确记录未运行，不能把确定性测试通过当作真实服务验收通过。
- [x] 构建 wheel，在独立环境安装、导入并运行最小公开 SDK 用例；最小用例可通过可控 HTTP 验证，不依赖源码目录的隐式导入或开发环境依赖。
- [x] 完成现有测试、严格类型、格式与 lint 检查，按当前 Python 支持声明和 CI 矩阵验证；完整验收覆盖代理 EOF、取消、重试、会话重开和压缩相关回归。
- [x] 交付说明区分已验证行为、实际真实服务验收结果与首版范围外事项；未执行的检查和受环境限制的验收如实记录，不宣称全部通过。

## Comments

- 2026-11-03：对应原十一张方案的 11。每张前置票都须自带相关测试和说明，本票负责组合验收与发行收尾。依赖 04、06 已传递覆盖其余全部票；真实凭据不阻塞编写验收入口，但没有实际执行就不能宣称真实服务验收通过。

- 2026-11-04：已核对本地上游 checkout `/tmp/pi-sdk05-upstream` 的 HEAD 为 `3da591ab74ab9ab407e72ed882600b2c851fae21`。阅读 `packages/coding-agent/src/core/sdk.ts`（显式模型、cwd、工具、Session/资源组装）、`packages/coding-agent/docs/sdk.md`（安装、事件、工具、会话及压缩）、`packages/coding-agent/test/sdk-session-manager.test.ts`（内存/持久会话及 cwd）、`packages/coding-agent/test/sdk-skills.test.ts`（默认发现、空资源及显式资源）。
- Python 适配与取舍：继续复用正式 `create_harness/create_session/open_session` 与现有 Harness/JSONL 生命周期；只提供环境变量驱动的 Python/命令行示例，不移植上游 ModelRuntime、自动模型选择、全局配置目录、隐式资源发现或另一套 AgentSessionRuntime。本票不改变公开 SDK 参数和 Session 格式；命名迁移说明继续适用。
- 交付 `examples/coding_task.py`：在可配置工作目录或保留的临时目录中创建错误文件，由模型通过真实 read/edit/write/bash 修复、写说明并验证；后续请求实际消费成功命令结果，宿主独立断言文件行为后重开 Session 继续提问。仅配置服务，不内置模拟回复；报告区分 passed/failed/not-run，记录 endpoint/模型范围及实际验证输出、退出码、工具与重开结果。每个 prompt 有界超时并取消活动任务；不重置已有任务文件。
- 扩充 `examples/chat.py`：`--sessions-root` 显式新建 JSONL、`--session` 显式重开，新进程重新提供连接、cwd 和工具；支持 MODEL_CWD/MODEL_SESSIONS_ROOT/MODEL_SESSION。两个示例共用环境配置校验和事件展示；模型窗口必须大于输出限制。
- 公开边界验证：`tests/test_examples.py` 通过 loopback Chat Completions SSE 和独立示例进程驱动四个真实工具及 JSONL；检查错误文件读取、多调用批次的真实编辑/写入/命令结果、后续 HTTP 请求配对、重开历史、不落盘凭据、非法模型限制，以及无工具证据时不接受模型成功声明。保留全部代理 EOF、取消、有限重试、Session 和压缩相关回归。
- 打包与 CI：构建 wheel/源码包，确认源码包含示例、共享配置及 wheel 验收脚本、wheel 含 py.typed。独立 Python 3.11 环境只安装 wheel 和运行依赖，从 `/tmp` 使用 `python -I` 验证公开 SDK、可控 HTTP、真实 read、JSONL 和重开；3.12/3.13 独立环境重复通过。CI 构建安装与完整测试均覆盖 3.11/3.12/3.13，格式/lint 增加 scripts，严格类型增加 examples/scripts。
- 完整本地回归：Python 3.11.16、3.12.3、3.13.13 均 **332 passed、1 skipped**；三个版本的格式/lint 与严格 mypy 均通过（65 格式文件、43 类型文件）。3.12/3.13 使用安装后的 wheel 运行；仅 live 验收因未显式启用而跳过。当前环境最新 pytest-asyncio 在 3.12/3.13 提示默认 fixture loop scope 的弃用预告，不影响结果。
- 真实服务实际结果：显式运行 `pytest --run-live -m live -s -q`，因 MODEL_API_KEY/MODEL_BASE_URL/MODEL_ID/MODEL_CONTEXT_WINDOW/MODEL_MAX_TOKENS 均缺失，实际为 **not-run / 1 skipped**，没有连接任何真实 endpoint 或付费模型，不能宣称真实服务通过。原始报告见 `docs/acceptance-live.json`，范围与复现步骤见 `docs/acceptance.md`。依照验收标准将“缺配置明确记录未运行”视为交付完成，不把离线通过冒充真实通过。
- 归档复核修正：检查实际 sdist 成员发现 Hatch 默认包含无关的未跟踪工作目录；在 pyproject 中显式列出 SDK、测试、示例、脚本、文档和本功能规格等交付文件，重建后确认无关目录已排除，不修改用户目录内容。

- 审查修复与最终验证：Spec 代理发现 P2，旧验收只按 bash 输出标记识别验证，可能把 `echo verified` 当作指定验证命令。先在公开 HTTP/示例进程边界复现旧实现误报 PASS，再关联实际 `tool_execution_start` 的 command、成功结果的 call ID 和后续请求中的对应结果；只有指定宿主命令成功且被消费才认可。报告新增 validation_command，回归同时覆盖真正执行三组输入的成功路径和伪造标记的失败路径；单文件 **7 passed**，最终全矩阵 **332 passed、1 skipped**（3.11/3.12/3.13 分别 12.49/12.63/12.37 秒），严格类型、格式、lint 和 diff 检查通过。

### Standards

以用户确认的 `3c4b01565930756126ad8ca88170e22fa327649f` 为基点，由独立子代理审查 `fe0d2ef` 并复核 `fd39a9f` 的归档清单和 `4b94121` 的验证命令修复。未发现需要修复的 Standards 问题：**文档规范违反 0，代码气味判断项 0**。固定上游参照及 Python 取舍记录充分；共享环境配置与事件显示，未引入不必要抽象。命令开始、成功结果及后续请求按调用 ID 关联，符合模型事件与实际工具执行分层；测试保留独立预期值。

### Spec

另一独立子代理初审发现 **1 项 P2**：模型正确修改文件后仅执行 `echo verified`，旧验收仍会因输出标记与宿主后续独立验证而错误通过，未证明模型运行并消费指定验证命令的真实结果，违反本票“执行验证命令、消费实际结果后给出结论”。修复按真实工具参数及调用标识关联指定验证命令、成功结果和后续消费，并添加先红后绿的假阳性回归；代理复核 `fd39a9f..4b94121` 确认解决，**0 项未解决发现**。sdist 清单、文档、CI 和真实服务 not-run 记录均无新增规格偏差或范围扩张。

审查汇总：Standards 0 项发现；Spec 初审 1 项 P2，已修复并复核，最终 0 项遗留。
