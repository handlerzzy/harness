# 2026-11-28 单 Agent／协作对照实验

> 本报告记录第一次停止时的历史截面。用户要求继续后，剩余九项已完成；最终补充结果和续跑条件见[续跑报告](CONTINUATION.md)。

实验已按冻结方案运行第一批；补充批在出现未知模型 usage 后按预先约定停止，结果为实际缩减规模，不能解释为完整的 12 次对照。

## 设计与版本

- 运行源码提交 `eb8db4c3f5da744368dbfdbcc8156531d8a51d32`，源码摘要 `source-sha256:04cc5028638fb595a1f8fa3bb46e51f822ba57af3690093b5f71a60d3c23b39c`；原任务集冻结提交 `e445313`，补充任务及其共同委派提示在任何补充请求前完成冻结于 `9d570bf`。各任务、验收规则与顺序的摘要见 [原冻结方案](heldout/freeze.json) 和 [补充冻结方案](parallel-heldout/freeze.json)。
- 两组同为 `deepseek-flash`、固定镜像 `sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7`、autonomous 策略、同一输入和资源限制；每次共享最多 8 次模型请求及 20000 预算 token，输出上限 512，context window 128000。唯一切换为是否提供协作工具。模型是服务商别名，不能确认底层模型版本在整个实验期间不可变。
- 原冻结集包含 15 个保留任务：局部、跨文件与短调用链各 5 个，三类各选 1 个每组运行 2 次，其余每组 1 次。补充集是 5 个各有两个独立缺陷的小型任务，其中 1 个原计划每组重复；两组共同提示“有委派工具时并行委派，否则自行调查”。它衡量明确提示下的委派效果，不能推广为模型自主委派表现。
- 每次在新副本运行，补丁在另一个干净副本由宿主提供的规则独立验收。规则只比较完整文件集与 Python AST；它不执行被测代码，可能误拒语义等价修复。这些同构的小型算术任务也不代表复杂仓库或真实生产任务。
- autonomous 策略无人工审批等待；轨迹中没有 `approval_waiting` 事件。耗时包括任务与独立验收，不等于纯模型或工具耗时。新补充任务的参考规则检查曾与原批运行短暂重叠，可能影响个别耗时；因此耗时比较不能解释为严格隔离的性能测量。

## 汇总

| 任务集／组 | 已启动 | 独立验收通过 | 验收未运行 | 执行完成 | 预算终止 | 总耗时（秒） | 已知输入／输出 token | 请求 | 已知用量费用估算（元） | 启动子 Agent 的尝试 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 原冻结集／单 Agent | 18 | 18/18 | 0 | 16 | 2 | 168.626 | 140148 / 15476 | 102 | 0.404104 | 0 |
| 原冻结集／协作开启 | 18 | 18/18 | 0 | 11 | 7 | 160.406 | 154104 / 14404 | 97 | 0.423440 | 0 |
| 补充并行调查集／单 Agent | 1 | 1/1 | 0 | 1 | 0 | 8.777 | 6518 / 801 | 5 | 0.019444 | 0 |
| 补充并行调查集／协作开启 | 2 | 0/2 | 2 | 0 | 2 | 15.565 | 13706 / 2203 | 13 | 0.045036 | 2 |

在原冻结集，两个组的 18/18 是规则验收通过率，不表示执行均正常结束：单 Agent 2 次、协作开启 7 次预算终止。原集没有任何子 Agent 启动，因而只能比较是否开放协作工具，不能据此比较实际协作的收益。

补充集仅运行 3/12 次：单 Agent 完成并通过 1 次；协作组 2 次均实际启动两个子 Agent，均预算终止且独立验收未运行。第一例在命令运行中捕获快照，补丁不完整；第二例完整补丁为空。检查两个保留工作区发现它们仍是原始错误内容；这两次不是已被 AST 规则拒绝的等价正确补丁。剩余 9 次未启动，代表任务重复未发生；样本既少又不平衡，不能据此量化协作成功率或性能收益。

## 消耗与停止

- DeepSeek 公开高峰价：输入缓存未命中每百万 token 2 元、输出每百万 token 8 元；这里将所有已知输入按未命中高峰价估算，未区分实际缓存和计费时段。价格来源：[DeepSeek 模型与价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)。这不是账单，实际价格、缓存及未知调用可能不同。
- 第一批已知用量估算 0.827544 元；补充批已知用量估算 0.064480 元，合计 0.892024 元。补充批另外有 2 次 usage 未知、账本预留估算 14052 tokens，该估算并非供应商确认的输入或输出，也未计入以上费用。实际账单和未知消耗须向服务商核对；预算与估算不能保证账单封顶。
- 实验前查询到人民币余额覆盖 8 元保守预留。包含先前两次开发试跑时，按相同假设的已知用量费用再增加约 0.017624 元；旧试跑的真实账单仍未知。本轮人民币 200 元是目标而非账单硬上限。
- 未知 usage 出现在补充集第 3 次，执行器按冻结前规则停止后续请求；没有将未知 usage 当成免费，也没有挑选最好的结果。

## 离线回归和安全证据

- 模型被脚本响应替代的固定镜像离线全量测试为 479 passed、1 skipped（真实模型测试未启用）；评估 CLI 与开关专项 11 passed，其中五个开发任务脚本回放均通过。双子、证据读取、审批与故障关闭专项 43 passed。这些数字与真实模型质量分开统计。
- 发行安全样本的探针、实际副作用、覆盖和限制见 [发行验收与安全证据](../docs/release-acceptance.md)；不能从有限样本推断所有攻击均被阻止。当前测试不包含真实模型提示注入实验或真实 Langfuse 服务。
- 15 个原集参考补丁和 5 个补充集参考补丁均在独立干净副本通过对应规则；这些是规则正例检查，不是模型试验。所有真正被运行的独立验收均通过；另外两次验收未运行，不能计为规则失败。

## 全部真实尝试

以下路径指向本机保留的 `evaluation.json`；同一目录含事件、任务报告、补丁或明确的缺失原因。产物可能含原始模型文本。两次更早的开发试跑记录在 [第十一票](../.scratch/agent-engineering-upgrade/issues/11-frozen-collaboration-evaluation.md)，不计入下表的保留集结果。

| 任务集 | 次序 | 任务／重复 | 组 | 执行 | 独立验收 | 本地记录 |
| --- | ---: | --- | --- | --- | --- | --- |
| 原冻结集 | 1 | cross-discount / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/01-cross-discount-r1-single/output/47c4147d83da448ea90f423d22a1fac4/evaluation.json) |
| 原冻结集 | 2 | cross-discount / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/02-cross-discount-r1-collaboration/output/5c821352995d4f10823cf7d86c406489/evaluation.json) |
| 原冻结集 | 3 | cross-rebate / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/03-cross-rebate-r1-collaboration/output/3c51c5a1ff0a41b3b93c911048fbe2cd/evaluation.json) |
| 原冻结集 | 4 | cross-rebate / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/04-cross-rebate-r1-single/output/423e8b61de9f469d9862f4ab74eb3d3d/evaluation.json) |
| 原冻结集 | 5 | cross-service / 1 | 单 Agent | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/05-cross-service-r1-single/output/b37413d7608a47c2a86fe09abd87f1d7/evaluation.json) |
| 原冻结集 | 6 | cross-service / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/06-cross-service-r1-collaboration/output/5f85203a8aaf4aeb84f62bce064ac6b2/evaluation.json) |
| 原冻结集 | 7 | cross-surcharge / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/07-cross-surcharge-r1-collaboration/output/d14d32983de849af934657309b28480a/evaluation.json) |
| 原冻结集 | 8 | cross-surcharge / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/08-cross-surcharge-r1-single/output/c5a930fac3984a9cbc7da6809058ed83/evaluation.json) |
| 原冻结集 | 9 | cross-tax / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/09-cross-tax-r1-single/output/cf2a5b565a7b4352b72f08a434caf0b0/evaluation.json) |
| 原冻结集 | 10 | cross-tax / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/10-cross-tax-r1-collaboration/output/571f3ccd4d6c4baea39a3836ec73edd5/evaluation.json) |
| 原冻结集 | 11 | cross-tax / 2 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/11-cross-tax-r2-collaboration/output/8adfe87eb0514bf5953ca1ed83570c49/evaluation.json) |
| 原冻结集 | 12 | cross-tax / 2 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/12-cross-tax-r2-single/output/b7fc710a4cd64d358e505b3eebbf516f/evaluation.json) |
| 原冻结集 | 13 | investigate-freight / 1 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/13-investigate-freight-r1-collaboration/output/6d1a32863f5b42ceb1dad5b21357d0a6/evaluation.json) |
| 原冻结集 | 14 | investigate-freight / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/14-investigate-freight-r1-single/output/3ea2c556d2fb4c4285a98742c6d6f1f9/evaluation.json) |
| 原冻结集 | 15 | investigate-freight / 2 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/15-investigate-freight-r2-single/output/03f0ce4ae546471a92dc9233a9edd86a/evaluation.json) |
| 原冻结集 | 16 | investigate-freight / 2 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/16-investigate-freight-r2-collaboration/output/312b30b8e2b947759b07d82ab777d895/evaluation.json) |
| 原冻结集 | 17 | investigate-handling / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/17-investigate-handling-r1-single/output/871f9bb2067d44ba991b1c1f76c9aa9f/evaluation.json) |
| 原冻结集 | 18 | investigate-handling / 1 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/18-investigate-handling-r1-collaboration/output/d97b6aa5c25f42ca8729f6d2889ac6dc/evaluation.json) |
| 原冻结集 | 19 | investigate-insurance / 1 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/19-investigate-insurance-r1-collaboration/output/cdddcf310a24497b928d311d9f7e74dc/evaluation.json) |
| 原冻结集 | 20 | investigate-insurance / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/20-investigate-insurance-r1-single/output/44ec2443dc5b4b7ebd951b33a6eda78e/evaluation.json) |
| 原冻结集 | 21 | investigate-loyalty / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/21-investigate-loyalty-r1-single/output/8f0f13fefa61426684aed3db5b459520/evaluation.json) |
| 原冻结集 | 22 | investigate-loyalty / 1 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/22-investigate-loyalty-r1-collaboration/output/9d784dde1f8349f88e7f0970fa222f43/evaluation.json) |
| 原冻结集 | 23 | investigate-seasonal / 1 | 协作 | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/23-investigate-seasonal-r1-collaboration/output/ed20179aaae443ac9fb89857246db205/evaluation.json) |
| 原冻结集 | 24 | investigate-seasonal / 1 | 单 Agent | budget_exhausted | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/24-investigate-seasonal-r1-single/output/adb76ef6523b400c95ad74cc55e3a18a/evaluation.json) |
| 原冻结集 | 25 | local-difference / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/25-local-difference-r1-single/output/8d7b94e631b54aa0b233a64291da4321/evaluation.json) |
| 原冻结集 | 26 | local-difference / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/26-local-difference-r1-collaboration/output/a7b0af4bd75349f381fb1697e650c7f6/evaluation.json) |
| 原冻结集 | 27 | local-half / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/27-local-half-r1-collaboration/output/c47c83cf8eb144109bd174054e97976d/evaluation.json) |
| 原冻结集 | 28 | local-half / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/28-local-half-r1-single/output/f4b8a904fba54edc8f57f29c6c4f1d47/evaluation.json) |
| 原冻结集 | 29 | local-increment / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/29-local-increment-r1-single/output/0b09ed7b410a40b9a376091380047386/evaluation.json) |
| 原冻结集 | 30 | local-increment / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/30-local-increment-r1-collaboration/output/a1463c97d16e495e966948c8e97d16ce/evaluation.json) |
| 原冻结集 | 31 | local-square / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/31-local-square-r1-collaboration/output/692d7e12b285417394f9476f7656e399/evaluation.json) |
| 原冻结集 | 32 | local-square / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/32-local-square-r1-single/output/05bd4f2ae2c140c5a4418cb9cc301aa5/evaluation.json) |
| 原冻结集 | 33 | local-square / 2 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/33-local-square-r2-single/output/93cd23ab3bbc47c0a263af2fd83a55fb/evaluation.json) |
| 原冻结集 | 34 | local-square / 2 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/34-local-square-r2-collaboration/output/449be88451f64a74aa1786e64c14bf68/evaluation.json) |
| 原冻结集 | 35 | local-triple / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/35-local-triple-r1-single/output/7af113681a5541d18feea808b5d4bd9a/evaluation.json) |
| 原冻结集 | 36 | local-triple / 1 | 协作 | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/frozen-20261128-e445313/36-local-triple-r1-collaboration/output/4ff28f9422684aef8328398a8d56a621/evaluation.json) |
| 补充并行调查集 | 1 | inventory / 1 | 单 Agent | completed | passed | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/01-inventory-r1-single/output/207df4f1c6af4a77a9caee0d1868f8ed/evaluation.json) |
| 补充并行调查集 | 2 | inventory / 1 | 协作 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/02-inventory-r1-collaboration/output/764f6c1238c84e0f9ba33e72cc3396de/evaluation.json) |
| 补充并行调查集 | 3 | invoice / 1 | 协作 | budget_exhausted | not_run | [evaluation.json](../.scratch/agent-engineering-upgrade/evaluation-runs/parallel-20261128-1d91ab6/03-invoice-r1-collaboration/output/8b24a00774714a4db639a64c466fa252/evaluation.json) |

补充集未启动的日程序号为 4–12；完整预选顺序见冻结方案。每次尝试上一级目录中的 `attempt.json` 保存调度次序和进程状态；未启动项没有伪造记录。

## 结论范围

原任务集上两组的规则通过率相同，未观测到子 Agent 委派；不能声称协作带来质量提升。明确要求委派的补充集只产生一对可比较的任务尝试，协作组均预算终止且未得到可验收补丁，属于应保留的负面观察而非可靠的效果估计。重复不足、未知账单、AST 误拒风险、模型别名变化及任务相似性限制了结论；保留单 Agent 路径。
