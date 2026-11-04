# 首版 SDK 验收记录

本记录对应 ticket [07：交付示例、可安装 SDK 和完整验收](../.scratch/usable-sdk-v1/issues/07-examples-packaging-acceptance.md)。
参考 Pi 固定提交 `3da591ab74ab9ab407e72ed882600b2c851fae21` 的 SDK 组装、文档、
`sdk-session-manager.test.ts` 和 `sdk-skills.test.ts`，沿用本项目的 Harness/Session。
完整使用方法及兼容取舍见 [SDK 文档](sdk.md)。

## 确定性验收

```bash
uv sync --locked --extra dev
uv run ruff format --check src tests examples scripts
uv run ruff check src tests examples scripts
uv run mypy src examples scripts
uv run pytest -q
```

普通测试不访问外部模型。`tests/test_examples.py` 在 loopback HTTP 边界提供 SSE，
以独立进程运行实际示例，用真实 read/edit/write/bash、临时项目和 JSONL 完成任务。
验证实际文件、命令输出及退出码、后续请求中的工具结果、重新打开的会话历史；
一轮包含多个工具调用，模型仅声称成功或执行 `echo verified` 伪造验证输出不会通过验收；
只有实际工具命令与宿主指定的验证命令匹配，其成功结果才作为模型消费验证结果的证据。
现有 SDK/Harness、代理 EOF、取消、有限重试、Session 分支/新进程重开和手动/自动压缩
回归保留在完整测试中。普通 pytest 跳过 `live` 测试，即使机器已有凭据也不发起付费请求。

## wheel 独立安装

从源码根目录执行（无需模型凭据）：

```bash
uv build
SDK_CHECK_DIR=$(mktemp -d)
python -m venv "$SDK_CHECK_DIR/venv"
"$SDK_CHECK_DIR/venv/bin/python" -m pip install "$PWD"/dist/*.whl
cp scripts/wheel_smoke.py "$SDK_CHECK_DIR/wheel_smoke.py"
cp -r examples "$SDK_CHECK_DIR/examples"
cd "$SDK_CHECK_DIR"
./venv/bin/python -I wheel_smoke.py
./venv/bin/python examples/chat.py --help
./venv/bin/python examples/coding_task.py --help
```

独立环境只安装 wheel 及其运行依赖。`-I` 禁用当前目录、用户 site-packages 和
`PYTHONPATH` 的隐式导入，脚本还检查实际模块位于当前虚拟环境，版本元数据与 `py.typed`
存在。验收调用正式 SDK，经 `httpx.MockTransport` 的 HTTP 边界执行真实 read 工具，
把工具结果返回给模型，保存 JSONL，再打开后继续对话；不只是验证 import。
源码包包含 `examples/`、共享配置文件及 `scripts/wheel_smoke.py`。
sdist 在 `pyproject.toml` 中显式列出项目交付目录与文件，避免把无关工作区内容带入源码归档。
CI 对 Linux 上 Python 3.11 / 3.12 / 3.13 分别运行测试、类型/格式/lint、构建及安装验收。

## 显式真实服务验收

先按 [模型环境配置](sdk.md#安装与可运行示例)提供实际 endpoint、模型、凭据及两个限制，
然后显式选择以下任一入口：

```bash
python examples/coding_task.py --report /tmp/aster-live-report.json
# 或使用 pytest 包装入口；报告路径为可选配置：
MODEL_ACCEPTANCE_REPORT=/tmp/aster-live-report.json uv run pytest --run-live -m live -s
```

此入口会调用实际服务并可能产生费用。示例本身没有替代模型的固定回复；它要求模型
实际使用工具，并通过独立验证命令的退出码、文件状态和后续请求中的真实工具结果
判定通过，不要求固定模型措辞。每个 prompt 默认限时 180 秒，验证命令限时 10 秒，
pytest 包装整个进程限时 400 秒。

JSON 报告记录 `passed` / `failed` / `not-run`、时间、endpoint/模型范围、项目与 Session
路径、成功工具、模型消费验证结果的标记、独立验证输出/退出码和重开结果。
配置缺失或模型限制非法时示例返回 2、写入 `not-run`，pytest 包装标为 skipped；
任务/服务失败返回 1，成功返回 0。报告不记录 key，endpoint 去除认证信息和查询参数。
JSONL 保留任务与工具结果供审查。重新执行请使用新的任务目录，或用 `chat.py --session`
显式继续；示例不会重置已有任务文件。临时项目保留，检查完成后由调用者删除。

## 2026-11-04 实际执行范围

| 检查 | 本轮结果 |
| --- | --- |
| Python 3.11.16 完整测试 | 332 passed、1 skipped（12.49 秒） |
| Python 3.12.3 完整测试 | 332 passed、1 skipped（12.63 秒），使用独立环境安装的 wheel |
| Python 3.13.13 完整测试 | 332 passed、1 skipped（12.37 秒），使用独立环境安装的 wheel |
| 格式、lint、严格类型 | 三个版本均通过，覆盖 src/tests/examples/scripts（mypy 不含 tests），65 个格式文件、43 个类型检查文件 |
| wheel 与源码包 | Python 3.11 构建；独立 3.11/3.12/3.13 环境均从 /tmp 以 -I 完成 HTTP/工具/JSONL/重开验收；3.11 环境只安装运行依赖 |
| 独立代码审查 | Standards 0 项；Spec 的 1 项 P2 验收假阳性已修复并复核，0 项遗留 |
| 真实 Chat Completions 服务 | **未运行**，五项 MODEL 配置均缺失；显式入口实际返回 not-run / skipped |

真实服务缺失配置的原始报告保存在 [acceptance-live.json](acceptance-live.json)。
没有 endpoint 或模型通过真实服务验收；确定性通过只证明受控 HTTP 范围的行为。
本轮验证以 Linux 为基线，不声称已验证 Windows/macOS。其他 API 协议、厂商扩展、
多模态、完整应用界面、隐式资源发现、跨进程并发写会话及崩溃后自动重放均在首版范围外。
