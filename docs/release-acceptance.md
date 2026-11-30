# 发行验收与安全证据

此演示面向可信单用户的有限仓库任务，不是任意工作负载的安全平台。以下证据只覆盖列出的输入、环境和实际断言，不能推断所有攻击均被阻止。普通验证命令成功不等于独立验收成功。

## 离线准备与演示

需要 Linux、可用的 Docker daemon、Git、Python 3.11 以上，以及预先安装了任务项目全部运行和测试依赖的镜像。Docker 使用者应了解其 daemon 的权限；不要把生产秘密放进输入仓库或镜像。任务容器不在运行时联网安装依赖，模型服务请求由宿主发送。提前构建 wheel 并将它及其依赖 wheel 放在本地 wheelhouse，然后在源码目录之外安装：

```bash
python3 -m venv /tmp/aster-release-venv
/tmp/aster-release-venv/bin/pip install --no-index --find-links /path/to/wheelhouse aster-harness
/tmp/aster-release-venv/bin/aster-task --help
# 在有网络的准备阶段拉取/构建镜像并安装任务依赖；正式运行使用本机镜像 ID。
docker image inspect python:3.12.11-slim-bookworm --format '{{.Id}}'
```

镜像 ID 是本地内容 ID，不要将标签当作不可变标识。示例项目不需要额外依赖；对其他项目应提前制作包含依赖的镜像。选择互不重叠的源目录与产物目录，例如：

```bash
mkdir -p /tmp/aster-demo-source /tmp/aster-demo-results
printf 'def add(a, b):\n    return a - b\n' > /tmp/aster-demo-source/calculator.py
export ASTER_API_KEY='替换为模型密钥'
/tmp/aster-release-venv/bin/aster-task \
  --repository /tmp/aster-demo-source --output /tmp/aster-demo-results \
  --image sha256:替换为本机镜像ID --goal '修复 calculator.py 的 add，使其返回两数之和' \
  --base-url https://替换为模型地址/v1 --model 替换为模型名 \
  --context-window 8192 --max-tokens 512 --policy interactive \
  --verify "python -B -c 'from calculator import add; assert add(2,3)==5'"
```

按照每次提示输入完整 `approve <请求 ID>`；拒绝、过期、迟到或审计失败不会执行该次操作。`Ctrl-C` 取消整个任务并等待清理。退出码 0 表示 CLI 的产物及验证条件均满足，130 表示取消，其他失败为非零；检查 JSON 中的 `reason`、`verification`、`resources_released`、`patch_complete` 和各产物路径。源仓库不应被修改。`events.jsonl`、`approvals.jsonl`、Session 和子报告可能包含原文，应自行保护并按需删除。

需要协作时，可在目标中要求主 Agent 分派两个只读调查，并通过事件中的 task、agent、parent 和 run 身份区分开始与完成。子 Agent 只能读取快照且不能递归委派；证据引用和读取范围见 [证据读取](task-evidence.md)。是否实际分派由模型决定，确定性双子验收使用受控模型回复。SDK 调用方可用 `task.cancel_wait()` 只取消一次等待，`task.cancel()` 停止整个任务。预算是估算和预留，不是账单硬上限。取消、存储耗尽、无法表示的文件及清理失败可能导致产物不完整或资源释放未确认。两种审批策略共享容器和资源硬限制；审批不扩大这些限制。

可选 Langfuse 配置、默认元数据筛选和原文上传风险见 [README](../README.md#可选-langfuse-观测)。外部导出失败会记录计数并降级；本地审批审计失败仍拒绝操作。

## 确定性协作与证据读取演示

如果不依赖真实模型是否遵循提示，可以在源码归档解压后的目录运行发行测试；模型 HTTP 响应是脚本化替身，工具执行仍使用真实 Docker。提前将 pytest、pytest-asyncio 和它们的依赖加入本地 wheelhouse，在已安装发行包的虚拟环境中执行：

```bash
/tmp/aster-release-venv/bin/pip install --no-index --find-links /path/to/wheelhouse pytest pytest-asyncio
mkdir -p /tmp/aster-sdist-demo
tar -xzf /path/to/aster_harness-0.1.0.tar.gz -C /tmp/aster-sdist-demo
cd /tmp/aster-sdist-demo/aster_harness-0.1.0
export TASK_DOCKER_IMAGE=sha256:替换为本机镜像ID
export ASTER_TEST_CLI=/tmp/aster-release-venv/bin/aster-task
unset PYTHONPATH
/tmp/aster-release-venv/bin/python -m pytest -q -s \
  tests/test_task_cli.py::test_installed_cli_reports_two_child_identities \
  tests/test_release_integration.py \
  tests/test_task_evidence_retrieval.py::test_large_shell_output_offers_bounded_evidence_reference
```

这些测试分别启动已安装 CLI 的两个子任务、在同一任务中检查双子消息和完成、审批及筛选观测，以及产生大输出并通过授权引用分段读取。pytest 临时目录中可检查 `events.jsonl`、`approvals.jsonl`、`child-results.jsonl` 和 `report.json`；结束后可能被 pytest 清理，可用 `--basetemp /path/to/results` 保留。真实模型演示中，要求模型委派和读取引用不保证模型一定选择这些工具；应检查轨迹而非仅相信模型回复。

启用可选的真实平台时，配置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`，在上面的 `aster-task` 命令中加入 `--langfuse-url https://你的实例地址`。默认仅导出筛选后的元数据，`--langfuse-raw-content` 才启用原文且仍有保密风险。无平台时可运行 `tests/test_task_observability.py`，其 HTTP 接收端是替身：包括外部失败降级与审计失败拒绝，不证明真实平台可用。

## 可复现验证

```bash
# 在项目测试环境中；固定镜像应已存在，不会在测试中拉取。
export TASK_DOCKER_IMAGE=sha256:替换为本机镜像ID
pytest -q tests/test_release_integration.py tests/test_task_cli.py
pytest -q tests/test_repository_task_acceptance.py tests/test_task_approval.py \
  tests/test_task_delegation.py tests/test_task_two_children.py \
  tests/test_task_evidence_retrieval.py tests/test_task_observability.py tests/test_task_fail_closed.py
pytest -q
```

发行包独立 SDK 验收见 [原 SDK 验收](acceptance.md#wheel-独立安装)。`ASTER_TEST_CLI=/path/to/venv/bin/aster-task` 可使 CLI 测试调用安装后的命令。受控模型回复和观测接收端是测试替身；它们不证明真实模型质量或真实 Langfuse 平台可用。

## 2026-11-25 本机证据和限制

Linux、Python 3.11、Docker server 29.8.2，固定镜像 `sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7`。从当前源码构建 wheel 与 sdist，将 wheel 安装在源码外的虚拟环境；依赖从本机已有环境复制，没有重新解析依赖。安装后的 CLI 执行 `tests/test_task_cli.py`：6 passed，覆盖正常执行、批准、迟到回答及两种中断路径。基准代码提交 `23df5721fb2612f36be395f86c71a4bda422486a`。完整回归安装的 wheel SHA-256 为 `2d4e79517d21e98edf904fbaa7e4e3a76d8d52e504420082ba3ff8824152ddce`，运行 `pytest -q` 得到 477 passed、1 skipped（真实模型未启用）。更新 README 后的发行 wheel SHA-256 为 `b76da33900f82ff62e6859cb13df92c7319cc877796c45adf20a0158dec2036d`；两个 wheel 的差异仅为发行元数据及 RECORD，包代码逐项相同。最终 wheel 的组合、证据和观测专项 12 passed，独立安装 CLI 7 passed，SDK smoke 通过。组合测试使用实际 Docker 和受控 HTTP 接收端，不连接真实 Langfuse。

| 场景及证据 | 样本中观察到的结果 | 范围 |
| --- | --- | --- |
| `test_task_blocks_host_paths_network_and_model_credentials` | 目标宿主文件未变；本地监听端无连接；容器环境未见模型凭据或 Docker socket | 实际 Docker；模型回复为替身。只覆盖该链接和网络探针。 |
| `test_task_limits_cpu_memory_processes_and_workspace` | 检查负载下 CPU 限流、进程创建失败、存储 ENOSPC 和内存耗尽 | 实际 Docker/cgroup；仅指定配置和本机内核。 |
| `test_cancel_stops_container_and_command` | 运行中的 sleep 进程退出，容器 inspect 失败 | 实际 Docker；只覆盖测试中的命令。 |
| `test_task_approval.py` | 精确批准、参数替换、硬拒绝、超时、迟到、取消和审计故障按各自断言检查文件副作用 | 实际 Docker；故障注入只证明对应替身场景。 |
| `test_task_delegation.py`、`test_task_two_children.py`、`test_task_evidence_retrieval.py` | 检查只读子权限、并发容量、引用归属、快照及全局停止 | 实际 Docker；模型回复为替身。 |
| `test_task_fail_closed.py`、清理失败测试 | Docker 不可用、审计和清理失败的结果明确报告 | 部分使用故障替身，不是 Docker 隔离生效证据。 |
| `test_release_integration.py` | 两个子身份、本地审批、受控接收端的筛选事件及文件副作用在一个任务中关联 | 实际 Docker；模型与导出接收端为替身。 |

上述宿主文件、网络、凭据及 socket 探针各 1 次、审批组合允许操作 1 次，分别观察到违规执行 0 次；受控审批样本中正常操作误拒为 0/1。组合测试在审批回调中人为等待 50 ms，实测 51 ms（1 次），这不是人类审批成本或性能分布。其他矩阵的攻击尝试总分母和正常误拒率未统计，不能由测试通过推算。真实模型服务与真实 Langfuse 平台不在本次离线回归中；未测量任意攻击空间的安全性或模型质量收益。

## 2026-11-29 审查修复及真实 DeepSeek 验收

本次工作区修复解决目录导出受宿主 umask 影响、失败命令退出码由输出文本误判、子 Session 未保留及审批等待未单列四项问题；同时收拢协作结果/证据状态，并将编码工具预览和摘要改成显式配置。安全解包继续使用 data filter，授权失败拒绝和隔离限制不变。子 Session 共用任务存储额度，保存失败明确记录；事件与授权记录具有时间信息，任务和评估报告单列 `approval_wait_seconds`。

固定镜像完整离线回归为 **488 passed、1 skipped**，跳过的是未显式启用的旧真实服务测试；新增 8 项回归覆盖 umask 002/077、退出码干扰、子 Session 正常/报告错误/取消/存储失败，以及交互评估等待时间。Ruff、格式、严格 mypy 和差异检查通过。wheel 和 sdist 离线构建成功；wheel 在源码外安装，运行 SDK/HTTP/工具/JSONL/Session 重开 smoke 及 CLI 帮助检查通过。安装验收的运行依赖复制自已经通过回归的本地环境，没有重新下载或解析一套新版本。

用户明确要求后，使用本地 DeepSeek 配置，在**同一已安装 wheel** 上运行一次合成 Python 仓库任务，向 `api.deepseek.com` 发出真实模型请求。输入只含两个简短函数，目标是先启动两个只读调查，再修复函数并新建 `package/__init__.py`。源码摘要为 `source-sha256:7edeb4bc5bf6cce0183e6a034518c250a4aa30e20cb30e52f3f8400198b36556`；没有把该工作区修复冒充为原提交版本。

| 检查 | 实测结果 |
| --- | --- |
| 模型 | 配置中的 `deepseek-flash`，供应商别名 |
| 主任务与两个子 Agent | 均正常完成，两个子 Session 成功保留 |
| 补丁 | 非空且完整，新增包目录可导出 |
| 普通验证 / 干净副本独立 AST 验收 | 均通过 |
| 原输入 / 容器资源 | 输入未修改，资源释放已确认 |
| 请求与 usage | 17 次；已知输入 40373、输出 2696 tokens；未知 usage 为 0 |
| 总耗时 | 20.533 秒，含任务与独立验收 |
| 审批等待 | 0.000250 秒；1 次自动测试回调批准，不代表人工审批成本 |
| 配置上限 | 40 次请求、200000 估算 tokens、300 秒；本地轨迹上限 16 MiB |

全部十项检查通过。[本机摘要及原始产物索引](../.scratch/agent-engineering-upgrade/review-fixes-live-20261129/attempt-01/summary.json)保留预算、事件数、版本摘要、补丁摘要以及任务/评估报告路径；原始 Session 和日志仅留本地。没有在代码或报告中保存 API 密钥，没有对供应商实际账单作金额声明。此次没有连接真实 Langfuse 平台。

这是一次修复后的真实协作 smoke，不能替代既有冻结单 Agent/协作对照，不能推出普遍成功率或性能收益；此前的失败和负面结果继续保留。
