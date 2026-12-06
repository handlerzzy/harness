# Harbor 单题运行

采用 Harbor 官方推荐的 Installed Agent：`AsterAgent` 继承 `BaseInstalledAgent`，在任务环境内安装并启动完整 `RepositoryTask`，保留主子 Agent、上下文、重试、共享预算和集成逻辑。容器内编码助手直接连接 Chat Completions 模型服务；密钥通过 Harbor 标准执行环境变量传入，不写入配置快照或日志。没有自建模型中转，也不需要迁移工作副本和 worker 到宿主。受控测试不能证明真实模型能力或任务得分。

接入方式见 [Harbor 自定义 Agent 文档](https://docs.harborframework.com/agents/custom-agents)。SWE-bench Pro V2 的[官方示例](https://github.com/scaleapi/SWE-bench_Pro-os/blob/66f92766bba642462d4bbe5479e83f91f9211862/v2/README.md)使用 `--allow-agent-host` 仅放行模型端点；任务中的 `no-network` 基线不妨碍使用这项运行参数。

使用 Harbor 官方环境后端，镜像、容器、网络和环境资源由 Harbor 管理。本项目不提供自建 Docker 后端、磁盘硬配额、只读根文件系统或 tmpfs 配置。下面以官方 `docker` 后端为例；使用该后端需要本机 Docker，其他官方后端按各自安装要求准备。

Agent 接入需要 Git、Harbor 0.22.0（Python 3.12）、含本项目运行依赖的 Python 3.12 环境及可复制的 Python 3.12 发行目录。项目要求的 Python 依赖版本见 `pyproject.toml`；复制的运行时和 site-packages 必须互相兼容且能在任务环境中运行。为任务使用干净的固定版本数据集 checkout，准备独立的输出目录。Git 忽略的任务文件只有显式指定才会进入工作副本；显式依赖会分别复制到主、子工作副本并计入工作区限制，不进入交付补丁。

设置环境变量 `ASTER_API_KEY`、`ASTER_MODEL_ID`、`ASTER_BASE_URL`；model ID 必须从服务配置确认，不从展示名推断。运行以下命令前替换路径与所有限制值。预检仅检查输入并输出 JSON，不查询或配置本机 Docker；任务环境由 Harbor 启动。 对数据集给出的仓库目录提示，适配器将开头的源目录说明改为当前工作副本，避免任务直接修改原始仓库；其余题目原文保留。评测入口忽略 Git submodule 的内容（无论是否已初始化），只把超级项目中的 gitlink 当作不支持提交的工作区内容；子模块内的改动不会进入补丁，交付补丁仍须能应用于原始任务仓库。镜像已在任务配置中固定为 digest 时记录该值；使用 tag 时 `image_digest` 为未知，不能假称镜像内容已固定。独立复验要求已知的不可变镜像 digest，后续由评测接入记录补齐，不能用可变 tag 伪装该证据。

```sh
export TASK=/path/to/dataset/v2/tasks/TASK
export OUTPUT=/path/to/new-output-directory
export PYTHON_ROOT=/path/to/portable-python-3.12
export SITE_PACKAGES=/path/to/python-3.12/site-packages
export PYTHONPATH="$PWD/src:$PWD/evaluation/harbor"
# ASTER_BASE_URL is the API base URL as reachable from the task container.
# Permit its hostname, without scheme, path or port, using Harbor's official flag.
export MODEL_HOST=$(python -c 'import os; from urllib.parse import urlsplit; print(urlsplit(os.environ["ASTER_BASE_URL"]).hostname)')
python -m aster_harness.harbor_preflight --task "$TASK" --output "$OUTPUT" \
  --context-window 128000 --max-tokens 8192 \
  --workspace-bytes 2000000000 --snapshot-bytes 2000000000 \
  --output-bytes 10000000 --trace-bytes 268435456 \
  --command-timeout 600 --task-timeout 2700 --max-model-attempts 200 \
  --token-budget 2000000 --worker-capacity 2 > /tmp/aster-input.json
```

后续真实评测将 `trace_bytes` 固定为 256 MiB（268435456 字节），避免首轮 10 MB 轨迹上限过早打断任务；模型 token、请求次数和执行时间预算保持不变。该容量仍是有限上限，不保证永远不会截断。已完成试跑继续保留原配置与成绩；使用当前源码和上述新值生成新的 manifest，作为下一批配置记录，不修改旧清单。

根据任务创建独立的 JSON 配置文件；下例仅供理解字段，路径和验证命令应按任务配置。`worker_include_paths` 用于捕获工作副本需要的 ignored 文件；`runtime_dependency_paths` 用于不进入补丁的大型 ignored 依赖目录，两者不可重叠。`verification_command` 为 `null` 时不执行额外验证。不要将密钥写入此文件。

```json
{
  "provider": "openai-compatible",
  "thinking_level": "high",
  "stream_max_retries": 2,
  "max_verification_repairs": 2,
  "max_repeated_tool_failures": 3,
  "worker_include_paths": ["package.json"],
  "runtime_dependency_paths": ["node_modules"],
  "verification_command": "test -f package.json && test -d node_modules",
  "request_timeout": 120,
  "repository": "/app"
}
```

保存为 `/tmp/aster-agent.json`，运行：

```sh
harbor run -p "$TASK" -e docker -n 1 \
  -a aster_agent:AsterAgent -m "$ASTER_MODEL_ID" \
  --allow-agent-host "$MODEL_HOST" \
  --ak input_manifest=/tmp/aster-input.json --ak agent_config=/tmp/aster-agent.json \
  --ak python_root="$PYTHON_ROOT" --ak site_packages="$SITE_PACKAGES" \
  -o "$OUTPUT" --job-name single-task --disable-verification -y
```

本例关闭同次 verifier，以便将保存补丁交给独立复验；适配器不强制关闭 Harbor verifier。运行时通过 Harbor 的 `exec_as_agent(..., env=...)` 提供模型密钥。使用 `--allow-agent-host` 只放行模型端点，准备和验收阶段沿用任务及后端配置；有效 Agent 网络策略保存在 `effective_agent_network_policy`，不将其声明为本项目独立验证的隔离保证。如果仓库位于 `/testbed`，仅在 Agent 配置中设置 `repository`，无需环境后端专用参数。`task-timeout` 必须比任务的 Harbor Agent 超时至少短 120 秒，并确保 Harbor 的超时覆盖设置不会缩短这一余量。正式评分与模型自述完成分开解释。Harbor 的 agent 目录包含 `source.tar`（包含当次未提交源码）、`aster-manifest.json`、`model.patch`、事件、主子会话、命令日志及完整性报告。源码包和任务产物应按项目数据敏感度保护。重新运行前先重新生成预检清单，避免源码、数据集或镜像变更造成配置漂移。

可重复运行真实镜像的受控验收（任务必须包含上述 `package.json` 和 `node_modules`）：

```sh
# Set the host IP/name that the task container can reach (not host loopback).
ASTER_HARBOR_TEST_MODEL_HOST="$MODEL_TEST_HOST" \
ASTER_HARBOR_TEST_TASK="$TASK" \
ASTER_HARBOR_TEST_PYTHON="$PWD/.venv/bin/python" \
ASTER_HARBOR_TEST_PYTHON_ROOT="$PYTHON_ROOT" \
ASTER_HARBOR_TEST_SITE_PACKAGES="$SITE_PACKAGES" \
  .venv/bin/pytest -q tests/test_harbor_e2e.py
```

`aster-result.json` 中的 `patch_sha256` 是已保存的 `model.patch` 的 SHA-256；文件缺失时为 `null`。是否完整另看 `patch_complete`，不完整但已保存的补丁也有摘要。

补丁导出先保存工作副本的 `workspace.patch`。若模型直接修改了原始 `/app` 或 `/testbed`，额外保存 `source.patch` 和实际 `baseline.tar`，将两处修改按共同基线合并为 `model.patch`；无冲突时才更新原始任务仓库供同次 verifier 使用。冲突或导出错误写入 `aster-result.json` 的 `export_error` / `patch_error`，保留 Agent 原有停止原因及已经保存的补丁。冲突时没有可代表全部修改的 `model.patch`，因此无法评分；不任意选择一边作为成绩。原始 `report.json` 仍描述编码助手工作副本，最终评分补丁及其完整性以 `aster-result.json` 为准。

清单中的 `environment_resources` 记录任务声明的环境配置，是否强制执行由 Harbor 官方后端决定，不作本项目已验证硬配额的承诺。`workspace_bytes` 仍只限制编码助手自身的快照与依赖捕获。此前自建后端的日志 16 MiB 限制、分区配额、挂载检查和文件导出配额均已撤销，不再作为评测前置条件。

对已保存尝试进行独立复验时，先确保 `TASK` 指向原数据集提交中的干净任务，并将 `ATTEMPT` 指向该任务的 Harbor trial 目录（其中包含 `result.json` 和 `agent/`）。复验需要 Harbor、Docker 和任务镜像；无需模型密钥，也不会调用模型：

```sh
python -m aster_harness.harbor_regrade --task "$TASK" \
  --attempt "$ATTEMPT" --output /path/to/new-regrade-directory
```

入口核对尝试 ID、任务、数据集提交及补丁摘要，从固定 Git 提交导出任务文件并固定原镜像 digest，随后在新的 Docker 环境中应用补丁和运行官方 verifier。输出保留原始结果、manifest、补丁、副本任务、Harbor 原始结果和 `regrade.json`。每次重评分使用新的输出目录，同一尝试和补丁的摘要保持不变；重评分不会生成新的模型尝试。补丁标为不完整但文件存在且摘要一致时，仍会复验并在结果中保留完整性标记。补丁缺失、摘要不符或应用失败时不得生成有效分数；verifier 报错或结果证据不足也会单独标记。原始 Agent 停止原因、普通仓库验证与独立 verifier 结果分别保存，0 分的具体原因未知时不自动归类为解题失败。

默认复验沿用任务的网络配置；本机 Docker 若无法构建 Harbor 的网络隔离辅助镜像，该阶段会报告设施错误。`--public-replay` 可显式把仅应用补丁的重放阶段改成公开网络，验收阶段仍按任务配置；结果中的 `replay_network` 会记录此偏差，此模式不能声称完整符合官方网络协议。复验后会检查对应 Docker Compose 项目的容器、网络和卷；无法确认清理时记录 `graded_cleanup_unconfirmed`，而不是报告完整收尾。

发生取消时，适配器向容器内任务发送终止信号并等待它尽力导出产物；trial 目录中的 `aster-cancellation.json` 记录进程退出是否确认。任务产生的 `aster-result.json` 和 `report.json` 分别保留停止原因、导出完整性、错误、资源释放及共享预算；无产物或无法确认时不能推断任务成功。模型用量的共享预算汇总位于 `report.json`，`budget_breakdown` 按 Agent 及首次请求/重试分别提供用量视图；两个视图是同一预算的不同划分，不能相加。压缩用量尚不能可靠拆分，应视为未知，不应填零。

HTTP 502 或 504 仍不能单凭状态码确定根因，因此保守记录为 `unknown` 并保留原始任务错误。旧文件中转已删除，其错误吞并和架构迁移不再构成本入口的待办。历史中转运行保留原记录，不与 Installed Agent 配置混成同一批成绩。
