# 50 题评测准备（2026-12-04）

## 50 题结果（2026-12-06）

完整报告见 [results-20261206.md](results-20261206.md)。50 题均取得官方 verifier 评分：44 通过、6 未通过；已知用量费用估算 14.085624 元，另有 1 次未知 usage。逐题结果与原始产物入口以该报告和 `outputs/metrics-20261204/` 为准。

[tasks-20261204.json](tasks-20261204.json) 固定了 SWE-bench Pro V2 提交 `66f92766bba642462d4bbe5479e83f91f9211862` 的 50 题和执行顺序。种子 20261204；按仓库及任务 ID 的 Python 字符串顺序排列，使用同一个 `random.Random`：每仓库依次抽 4 题，再从有剩余题目的仓库中抽 6 个，将选中仓库排序后各抽 1 题，最后按仓库和任务 ID 排序作为执行顺序。11 个仓库各 4 或 5 题；tutao/tutanota 恰有 4 题，不参与额外抽取。没有不足配额的仓库。题目身份来自固定 Git 树目录名，未用参考解法或隐藏测试选题。抽取实现依赖 Python 的 `random.Random.sample`；校验时使用 Python 3.11。

## 运行设置

本批沿用 [Harbor 入口和独立评分说明](../harbor/README.md)，单题一次尝试，初始 4 并发、稳定后 8 并发；解题与评分可分阶段执行。按批估算模型费用，接近 30 元暂停启动下一批；在途和未知用量意味着不是账单硬上限。不调用模型的本次准备中，首题预检通过，模型 ID 为 `deepseek-flash`，Harbor 0.22.0。50 个任务均声明 `/app`、3000 秒 Harbor Agent 超时及镜像 tag；2700 秒任务超时留有 300 秒余量。`agent-config.json` 是通用起点：不捕获额外 ignored 依赖，不执行额外本地验证。如任务环境存在必需的 ignored 依赖，应按既有入口在任务对应配置里显式指定；不要把参考解法或隐藏测试传给 Agent。

实际源码以每题预检生成的 `source_commit`、`source_sha256` 和运行产物 `source.tar` 为准；准备时 HEAD 为 `35f77f0d7f35c265258309ad3f063d069dc80890`，工作区已有未提交更改，运行前必须重新生成预检，不能沿用本次临时预检。源码或配置不同的运行须分别记录。固定价估算可采用 2026-12-04 核对的高峰人民币价格（每百万 token：缓存输入 0.04、未缓存输入 2、输出 8），输入总量已包含缓存；价格与费用均为估算，不是账单。

运行环境需分别提供 Harbor 和容器 Agent 依赖：Harbor 0.22.0 要求 `pathspec>=1.0.3`，项目要求 `<1`，故使用独立 site-packages。当前恢复路径为 `/tmp/aster-harbor312`（Harbor）、`/tmp/aster-agent312/lib/python3.12/site-packages`（项目依赖）、`/home/handler/.local/share/uv/python/cpython-3.12.13-linux-x86_64-gnu`（可复制解释器）和 `/tmp/aster-swe-pro`（固定提交检出）。这些临时路径不保证跨会话保留，运行前重新检查；Agent 镜像内实际安装检查仍由现有入口执行。切勿把密钥写入这些配置或日志。

每题以清单的 `task_id` 创建唯一位置；下例为单题参数模板，批量执行时按清单顺序传入 `TASK_ID`，每题用独立 `RUN`，不得覆盖已有尝试。`SOURCE` 指仓库根目录，`DATASET` 指固定提交的干净检出，`BATCH` 指新批次的绝对路径。使用环境变量提供既有模型配置，下面不会启动模型，直到执行 `harbor run`：

```sh
set -eu
export SOURCE=/home/handler/project/pi-agent-core-py
export DATASET=/tmp/aster-swe-pro
export BATCH="$SOURCE/outputs/metrics-20261204"
export PYTHON_ROOT=/home/handler/.local/share/uv/python/cpython-3.12.13-linux-x86_64-gnu
export SITE_PACKAGES=/tmp/aster-agent312/lib/python3.12/site-packages
export PATH="/tmp/aster-harbor312/bin:$PATH"
export PYTHONPATH="$SOURCE/src:$SOURCE/evaluation/harbor"
# Set ASTER_API_KEY, ASTER_MODEL_ID and ASTER_BASE_URL in the environment.
export TASK="$DATASET/v2/tasks/$TASK_ID"
export RUN="$BATCH/$TASK_ID"
mkdir -p "$RUN"
MODEL_HOST=$(python -c 'import os; from urllib.parse import urlsplit; print(urlsplit(os.environ["ASTER_BASE_URL"]).hostname)')
python -m aster_harness.harbor_preflight --task "$TASK" --output "$RUN/run" \
  --context-window 128000 --max-tokens 8192 --workspace-bytes 2000000000 \
  --snapshot-bytes 2000000000 --output-bytes 10000000 --trace-bytes 268435456 \
  --command-timeout 600 --task-timeout 2700 --max-model-attempts 200 \
  --token-budget 2000000 --worker-capacity 2 > "$RUN/input.json"
# Resolve and retain the task tag before running; stop if no unique digest exists.
IMAGE=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["image"])' "$RUN/input.json")
docker pull "$IMAGE" > "$RUN/image-pull.txt"
docker image inspect "$IMAGE" > "$RUN/image-inspect.json"
python - "$RUN/input.json" "$RUN/image-inspect.json" <<'PY'
import json, pathlib, re, sys
manifest_path, inspect_path = map(pathlib.Path, sys.argv[1:])
manifest = json.loads(manifest_path.read_text())
inspect = json.loads(inspect_path.read_text())
repository = manifest['image'].rsplit(':', 1)[0]
digests = [d for d in inspect[0].get('RepoDigests', [])
           if re.fullmatch(re.escape(repository) + r'@sha256:[0-9a-f]{64}', d)]
if len(digests) != 1:
    raise SystemExit('No unique repository digest; do not start the attempt')
manifest_path.with_name('input-preflight-original.json').write_text(manifest_path.read_text())
manifest['image_digest'] = digests[0]
manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
PY
harbor run -p "$TASK" -e docker -n 1 -a aster_agent:AsterAgent -m "$ASTER_MODEL_ID" \
  --allow-agent-host "$MODEL_HOST" --ak input_manifest="$RUN/input.json" \
  --ak agent_config="$SOURCE/evaluation/agent-engineering-metrics/agent-config.json" \
  --ak python_root="$PYTHON_ROOT" --ak site_packages="$SITE_PACKAGES" \
  -o "$RUN/run" --job-name single-task --disable-verification -y || echo 'Harbor run failed; retain its artifacts and inspect the failure' >&2
docker image inspect "$IMAGE" > "$RUN/image-inspect-after.json"
python - "$RUN/input.json" "$RUN/image-inspect-after.json" <<'PY'
import json, pathlib, sys
manifest = json.loads(pathlib.Path(sys.argv[1]).read_text())
images = json.loads(pathlib.Path(sys.argv[2]).read_text())
if manifest['image_digest'] not in images[0].get('RepoDigests', []):
    raise SystemExit('Image digest changed; cannot reliably grade this attempt')
PY
# Set ATTEMPT to the resulting trial directory inside "$RUN/run/single-task".
python -m aster_harness.harbor_regrade --task "$TASK" --attempt "$ATTEMPT" --output "$RUN/regrade"
```

官方任务镜像使用可变 tag，预检 `image_digest` 为 null，而独立评分入口要求不可变 digest。上述步骤保存原始预检、拉取与 inspect 证据，并把运行前解析的摘要写入输入清单，以供既有评分入口使用。避免其他进程在运行期间更改同一镜像 tag；执行后在评分前再次检查摘要。运行前后 tag 一致仍不能独立证明容器实际镜像身份，报告须说明这一限制，不能声称已确认二者一致。摘要无法取得或前后不一致时保留证据并标记无法可靠评分，不重新调用模型掩盖。运行失败时先检查是否存在有效补丁，再决定是否评分；不存在则记录无法评分。

## 已有三题数据来源

历史证据在 `.scratch/agent-capability-evaluation/pilot-installed-20261202/`，包括 `retry-path-fix`、`second-submodule-fix`、`third-run` 三个 trial，以及对应 `regrade-path-fix`、`regrade-second`、`regrade-third`。汇总见 [试跑记录](../harbor/pilot-results-2026-12-02.md)。三个 `regrade.json` 各有 `status`、`reward`、`phase_seconds`、补丁摘要和完整性；trial 的 Harbor `result.json` 提供阶段时间，`agent/aster-result.json` 提供补丁、导出和停止信息，`agent/report.json` 提供 `reason`、`error`、`stop_reason`、轨迹完整性、资源状态与 `budget`。`budget` 有输入、输出、缓存读取、未缓存输入、已知/未知尝试，`budget_breakdown.by_agent` 和 `.by_retry` 是同一用量的不同划分，不能相加。三题总量是 119 请求、输入 3,021,607（含缓存 2,949,376）、输出 56,191；详情及成本估算见 `.scratch/agent-engineering-metrics/pilot-cost-estimate.md`。

`agent/events.jsonl`、`session.json`、命令日志及可能存在的子会话是工具、响应和协作的来源；轨迹截断时只能统计可见部分。三题没有 worker 样本，不能确认子工具错误、并发与集成统计的实际覆盖；压缩样本及按压缩拆分的费用也不足。Session 中的压缩记录可提供已有字段，不能把缺失当零。响应延迟、工具调用配对、重试退避和失败阶段仅在原始记录实际存在时统计；尚不能证明全部可提取。未为填满这些指标改造生命周期或增加事件，也未调用真实模型。

### 离线工程指标汇总

在保留原始产物的环境中重算（不调用模型或 verifier）：

```bash
python evaluation/agent-engineering-metrics/summarize.py outputs/metrics-20261204/live-results.json \
  --json /tmp/metrics-detail.json --report /tmp/metrics-report.md
```

生成的 [明细](metrics-20261206.json) 和 [报告](metrics-20261206.md) 是本批快照；原始路径在逐次尝试中保留，第 1–23 题位于原始可视化目录，不随 Git 提交。计算基于已有汇总中的预算及评分记录，并读取各次运行的 Session 和事件。完整费用因一次未知 usage 无法给出；报告同时列出已知费用部分。不同尝试和历史三题不合并；原始输出缺失时数据覆盖会下降。

历史三题离线核对：使用 `retry-path-fix`、`second-submodule-fix`、`third-run` 各自 `agent/report.json` 和对应的 `regrade.json`，按记录中的任务 ID 关联。三个评分均通过；合计输入 3,021,607、缓存读取 2,949,376、输出 56,191 token，与试跑记录一致。以本批价格仅作计算核对，得到 0.71196504 元，不代表历史账单；历史实际费用未知。
