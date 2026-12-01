# Harbor 单题运行

本入口调用 `RepositoryTask`，并保留其主子 Agent、上下文、重试、共享预算和集成逻辑。任务容器全程禁网，模型请求通过宿主文件中转发送；模型密钥只配置在 Harbor 宿主环境，不传入任务容器。该入口针对单容器、预构建镜像的任务；不支持任务自带 compose 或额外服务。受控测试不能证明真实模型能力或任务得分。

需要 Docker、Git、Harbor 0.22.0（Python 3.12）、含本项目运行依赖的 Python 3.12 环境、可复制的 Python 3.12 发行目录，以及本地已有且带 registry digest 的任务镜像。项目要求的 Python 依赖版本见 `pyproject.toml`；复制的运行时和 site-packages 必须互相兼容且能在任务镜像中运行。为任务使用干净的固定版本数据集 checkout，准备独立的输出目录。Git 忽略的任务文件只有显式指定才会进入工作副本；显式依赖会分别复制到主、子工作副本并计入工作区限制，不进入交付补丁。

设置环境变量 `ASTER_API_KEY`、`ASTER_MODEL_ID`、`ASTER_BASE_URL`；model ID 必须从服务配置确认，不从展示名推断。运行以下命令前替换路径与所有限制值。预检仅检查输入并输出 JSON，不代表任务环境已经就绪；任务环境、网络、依赖和 Git 在 Harbor 启动后继续检查。

```sh
export TASK=/path/to/dataset/v2/tasks/TASK
export OUTPUT=/path/to/new-output-directory
export PYTHON_ROOT=/path/to/portable-python-3.12
export SITE_PACKAGES=/path/to/python-3.12/site-packages
export PYTHONPATH="$PWD/src:$PWD/evaluation/harbor"
python -m aster_harness.harbor_preflight --task "$TASK" --output "$OUTPUT" \
  --context-window 131072 --max-tokens 4096 \
  --workspace-bytes 2000000000 --snapshot-bytes 2000000000 \
  --output-bytes 10000000 --trace-bytes 10000000 \
  --command-timeout 600 --task-timeout 2700 --max-model-attempts 200 \
  --token-budget 2000000 --worker-capacity 2 > /tmp/aster-input.json
```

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
harbor run -p "$TASK" -e offline_docker:OfflineDockerEnvironment -n 1 \
  -a aster_agent:AsterAgent -m "$ASTER_MODEL_ID" \
  --ak input_manifest=/tmp/aster-input.json --ak agent_config=/tmp/aster-agent.json \
  --ak python_root="$PYTHON_ROOT" --ak site_packages="$SITE_PACKAGES" \
  -o "$OUTPUT" --job-name single-task --disable-verification -y
```

此后端只支持禁网 Agent 阶段，必须禁用 Harbor verifier；要求联网的后续阶段会明确失败。不要使用 `--ae`、额外挂载或任务环境变量，后端会拒绝它们；也不能保留容器。如果仓库位于 `/testbed`，需要同时在 Agent 配置中设置 `repository` 并在 Harbor 命令中添加 `--ek repository=/testbed`。`task-timeout` 必须比任务的 Harbor Agent 超时至少短 120 秒，并确保 Harbor 的超时覆盖设置不会缩短这一余量。正式评分与模型自述完成分开解释；这张 ticket 不执行真实模型试跑。Harbor 的 agent 目录包含 `source.tar`（包含当次未提交源码）、`aster-manifest.json`、`model.patch`、事件、主子会话、命令日志及完整性报告。源码包和任务产物应按项目数据敏感度保护。重新运行前先重新生成预检清单，避免源码、数据集或镜像变更造成配置漂移。

可重复运行真实镜像的受控验收（任务必须包含上述 `package.json` 和 `node_modules`）：

```sh
ASTER_HARBOR_TEST_TASK="$TASK" \
ASTER_HARBOR_TEST_PYTHON="$PWD/.venv/bin/python" \
ASTER_HARBOR_TEST_PYTHON_ROOT="$PYTHON_ROOT" \
ASTER_HARBOR_TEST_SITE_PACKAGES="$SITE_PACKAGES" \
  .venv/bin/pytest -q tests/test_harbor_e2e.py
```

`aster-result.json` 中的 `patch_sha256` 是导出的 `model.patch` 的 SHA-256；没有完整导出时为 `null`。

后端使用只读容器根文件系统和多个有大小限制的临时文件系统。任务镜像的仓库会先复制到有界空间，Harbor 日志不绑定到宿主；清单的 `storage_limits_mb` 记录各空间的上限。`workspace_bytes` 仍只限制初始快照与依赖捕获。临时文件系统占用容器内存，因此即使尚未用完磁盘配额，也可能先达到任务的内存限制；各目录之间也不能共享未用配额。这与官方磁盘型环境不同，不能据此声称榜单可比。环境要求任务显式配置内存和至少 2128 MiB 存储，且只支持预构建的单容器镜像。

日志空间固定为 16 MiB，单次文件或目录归档导出上限为 64 MiB；超出时会失败而不会覆盖已有宿主产物。任务仓库和 `/tmp` 允许运行程序，其余临时挂载禁止执行；任务仓库之外的根文件系统只读。
