# 并行调查对照：续跑结果

2026-11-28，用户要求继续执行后，原补充方案中尚未启动的第 4–12 项全部按原顺序运行。此前的第 1–3 项未重跑；第一次冻结方案因未知 usage 停止的记录仍保留在[原报告](RESULTS.md)。本续跑是**已接触任务的补充证据**，不是全新、未接触的保留集。

## 方案与限制

- 任务内容、参考规则、模型 `deepseek-flash`、代码 `eb8db4c3f5da744368dbfdbcc8156531d8a51d32`、固定镜像、资源和每次 8 请求／20000 预算 token 均沿用[原冻结方案](parallel-heldout/freeze.json)，两组仅切换协作工具。此前使用条件委派提示；只能评价明确提示条件下的结果。
- 续跑前单独提交[续跑冻结方案](parallel-heldout/continuation.json)：保留原停止记录，允许未知 usage 后继续，并在每次前后检查服务商人民币余额；余额低于 3 元、观察到账户扣减超过 3 元或余额接口不可用则停止。余额快照可能延迟、舍入或包含其他活动，不保证账单封顶；与原计划“未知 usage 即停止”不同，分析时应保留这一中断及规则变更。
- 每次使用新任务副本、干净副本上的同一独立验收；规则严格匹配整个文件集和 Python AST，只证明规则接受，可能误拒语义等价修复。样本高度相似且模型名是可能变化的供应商别名。

## 12 次补充任务结果

| 指标 | 单 Agent | 协作开启 |
| --- | ---: | ---: |
| 已运行尝试 | 6 | 6 |
| 独立验收通过 | 5/6 | 0/6 |
| 独立验收未运行 | 1 | 6 |
| 执行正常结束 | 5 | 0 |
| 预算终止 | 1 | 6 |
| 总耗时（秒，含独立验收） | 64.148 | 41.573 |
| 已知输入／输出 tokens | 53571 / 6628 | 37535 / 5834 |
| 请求数 | 35 | 39 |
| 已知用量费用估算（元） | 0.160166 | 0.121742 |
| 有子 Agent 启动的尝试／子 Agent 数 | 0 / 0 | 6 / 12 |
| 未知 usage 的请求／预留估算 tokens | 0 / 0 | 8 / 51788 |

0/6 是以全部启动尝试为分母的“规则通过”结果；六次协作尝试的验收均**未运行**，并不是规则断言失败。协作组每次均启动两个子 Agent，随后预算终止。单 Agent 未验收的第 8 次运行在工作区写出了参考修复，但 `__pycache__` 目录权限使完整补丁无法导出，故不能视为独立验收通过。其余六次未验收的工作区仍是原始错误内容；没有验收规则拒绝语义等价补丁的样本。所有 12 次资源释放均已确认。

该小样本是负面观察：在共同的委派提示和相同总预算下，实际协作未产生可独立验收的修复。样本不大，存在中途停止和续跑，且模型版本无法锁定；不应把结果外推为一般仓库任务的质量或性能结论。

## 支出、等待与回归

- 补充集 12 次已知输入与输出按 DeepSeek 高峰、输入全缓存未命中假设估算为 0.281908 元；其中续跑九次为 0.217428 元。协作组另有 8 次未知 usage，账本预留估算合计 51788 tokens；这不是服务商确认的用量，也不在上述费用中。原冻结集已知费用估算 0.827544 元，两个集合合计 **1.109452 元已知用量估算**；先前开发试跑的已知用量约另加 0.017624 元。真实账单、未知消耗以及缓存折扣尚须向服务商核对。
- 续跑九次的余额检查均完成，最后一次快照相对续跑前显示余额减少 `0.00` 元。记录只保存计算出的差额与阈值结果，没有保存原始余额及查询时间，不能独立重算该结论。余额可能因舍入或延迟未体现请求，不代表调用免费；之前没有记录数值余额，不能从该差额还原前次未知消耗。200 元为整个实验的目标支出，而非硬账单封顶。
- 策略为 autonomous，12 次轨迹均无人工审批等待事件；总耗时包括任务和验收。固定源码此前完整离线回归 479 passed、1 skipped，协作与安全专项 43 passed；离线结果与真实模型质量分开报告。

## 全部补充尝试

每项链接到本地 `evaluation.json`，同目录可查看轨迹、资源清理、补丁及验收原因。续跑项的上级目录另有 `balance-check.json`；本地轨迹可能包含模型原文。可移植的[最小脱敏结果账本](attempt-ledger.json)包含全部 50 次开发与对照尝试的状态、用量、事件计数和原始记录摘要；摘要可与本机保留的原件比对，但本身不能独立证明观察结果。

| 原序号 | 任务／重复 | 组 | 阶段 | 执行 | 独立验收 | 本地记录 |
| ---: | --- | --- | --- | --- | --- | --- |
| 1 | inventory / 1 | 单 Agent | 原运行 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/01-inventory-r1-single/output/207df4f1c6af4a77a9caee0d1868f8ed/evaluation.json) |
| 2 | inventory / 1 | 协作 | 原运行 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/02-inventory-r1-collaboration/output/764f6c1238c84e0f9ba33e72cc3396de/evaluation.json) |
| 3 | invoice / 1 | 协作 | 原运行 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/03-invoice-r1-collaboration/output/8b24a00774714a4db639a64c466fa252/evaluation.json) |
| 4 | invoice / 1 | 单 Agent | 续跑 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/04-invoice-r1-single/output/91ad20f44a11499aa1b683016c38e161/evaluation.json) |
| 5 | order / 1 | 单 Agent | 续跑 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/05-order-r1-single/output/05e8d818961c4e2684de2052870f9c4a/evaluation.json) |
| 6 | order / 1 | 协作 | 续跑 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/06-order-r1-collaboration/output/30cbc254f3994d29bfbbe7aad9ef4b1c/evaluation.json) |
| 7 | order / 2 | 协作 | 续跑 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/07-order-r2-collaboration/output/8b351756363a4bb3b92df45258fca4e2/evaluation.json) |
| 8 | order / 2 | 单 Agent | 续跑 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/08-order-r2-single/output/434c411e8e8e4b19ae27010dbb28d22c/evaluation.json) |
| 9 | shipment / 1 | 协作 | 续跑 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/09-shipment-r1-collaboration/output/cbc780e57d0b4b678849cbe3a0bed3e8/evaluation.json) |
| 10 | shipment / 1 | 单 Agent | 续跑 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/10-shipment-r1-single/output/323ec09f1abd4409a0c6e8ae814602a3/evaluation.json) |
| 11 | subscription / 1 | 单 Agent | 续跑 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/11-subscription-r1-single/output/b3e09c0310274b9c8810bc9fe6bf1124/evaluation.json) |
| 12 | subscription / 1 | 协作 | 续跑 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/12-subscription-r1-collaboration/output/0dcee78ed82e4b26afba593656fa25b6/evaluation.json) |

原冻结集的 36 项及更早开发试跑见[原报告](RESULTS.md)，保留原始执行结果，不挑选最佳尝试。
