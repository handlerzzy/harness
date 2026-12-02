# Installed Agent 评测记录（2026-12-02）

固定清单、源码、命令及模型预算见 [本地评测产物](../../.scratch/agent-capability-evaluation/pilot-installed-20261202/) 和 [固定清单](../../.scratch/agent-capability-evaluation/pilot-20261201.json)。这些原始产物位于 Git 忽略的 `.scratch` 目录，需保留本地副本才能访问。实际 API model ID：`deepseek-flash`。首题失败尝试与路径修复后的新尝试均保留，未覆盖。

| 任务与尝试 | 结果 | 停止或失败原因 | 耗时 | 模型用量 | 产物 |
| --- | --- | --- | --- | --- | --- |
| 第 1 题首次 | 无法评分 | 直接修改源仓库，导出前一致性检查失败；预算停止，轨迹截断；补丁未保存 | Harbor 4分07秒 | 56 次请求；输入 1,734,132（缓存 1,694,208），输出 20,574；费用未知 | `first-run/single-task/instance_element-hq__element-web__gsExUuL/` |
| 第 1 题路径修复后重试 | 官方 verifier 1.0 | 预算停止；轨迹截断；补丁完整 | Harbor 5分12秒；独立评分约 2分15秒 | 54 次请求；输入 1,714,458（缓存 1,681,024），输出 32,865；费用未知 | `retry-path-fix/single-task/instance_element-hq__element-web__qtAVQcA/`；评分 `regrade-path-fix/` |
| 第 2 题首次启动 | 未执行模型 | 官方 GHCR 返回 denied，镜像未缓存 | 7秒 | 无模型调用 | `second-run/` |
| 第 2 题第二次启动 | 未执行模型 | 官方仓库含未初始化的 Git submodule，原工作副本捕获器拒绝 | 39秒 | 无模型调用 | `second-run-retry/` |
| 第 2 题兼容修复后 | 官方 verifier 1.0 | 正常完成；轨迹完整 | Harbor 6分06秒；独立评分约 4分52秒 | 14 次请求；输入 126,660（缓存 115,840），输出 4,815；费用未知 | `second-submodule-fix/single-task/instance_future-architect__vuls__8sJ6xNj/`；评分 `regrade-second/` |
| 第 3 题 | 官方 verifier 1.0 | 轨迹超限，运行失败；补丁完整、轨迹截断 | Harbor 8分36秒；独立评分约 1分47秒 | 51 次请求；输入 1,180,489（缓存 1,152,512），输出 18,511；费用未知 | `third-run/single-task/instance_element-hq__element-web__6xJ6ZVU/`；评分 `regrade-third/` |

首题评分补丁 SHA-256：`179c7deb7bae75fc20d45c615e121ae82e0fb8023ca872879da20f89f1aef663`。评分使用运行后从本机任务镜像标签查询的 digest；原始清单为未知，保留 `.original` 副本。运行时镜像身份未独立记录，不能完全证明运行和评分镜像一致。任务原文中的 `/app` 与实际工作副本冲突，因此新尝试仅将题目开头仓库位置描述改为当前工作目录；其余任务要求未改。第二题镜像随后成功通过匿名拉取，另建尝试执行。费用由于缺少计费价格为未知；上述 token 缓存值是输入 token 的组成部分，不应相加。

第二题为解决其空且未初始化的 submodule 启动阻塞，启用了评测入口限定的兼容处理，因此源码快照与首题不同；普通工作副本仍默认拒绝 submodule。其官方评分镜像摘要在运行中从本机标签检查并由运行前的匿名拉取记录支持，但未独立捕获容器的镜像身份。第二题补丁 SHA-256：`68a6423d71ebe1852acc9df9f36ba12f85f658bf4007d48d944dde6318a586ec`。

第三题补丁 SHA-256：`837b51895371a74d41369cfdeffcb72b8d8dfdcf4db6271d60a0b502b9d1e34d`。其评分镜像摘要由运行前匿名拉取和运行中本机标签检查补录，容器运行时身份未独立捕获。第三题与第二题的运行源码 SHA-256 一致，首题因后续空 submodule 接入修复而不同。运行完成后代码复核发现空 submodule 的 gitlink 在执行期间改变时未包含在旧一致性检查中；已修复并测试，但本次第二、三题使用修复前源码，无法从现有摘要独立排除 gitlink 变化。第三题是否含 gitlink 的补充 Docker 检查因自动审批服务额度限制未执行。

## 任务对应关系

1. `instance_element-hq__element-web-776ffa47641c7ec6d142ab4a47691c30ebf83c2e`
2. `instance_future-architect__vuls-2923cbc645fbc7a37d50398eb2ab8febda8c3264`
3. `instance_element-hq__element-web-a692fe21811f88d92e8f7047fc615e4f1f986b0f-vnan`
4. `instance_flipt-io__flipt-e594593dae52badf80ffd27878d2275c7f0b20e9`（未运行）
5. `instance_flipt-io__flipt-5ffba3406a7993d97ced4cc13658bee66150fcca`（未运行）

表中产物路径相对于上述本地评测产物目录。

## 初步汇总

固定清单 5 题，本轮目标先完成 3 题：3 题执行过模型、3 题有可评分尝试且均获得 1.0；按尝试计，4 次模型执行中有 3 次通过、1 次无法评分。首题首次尝试无法评分，后续重试的通过结果不能替代它。首题在此之前有 1 次因源仓库被修改而无法导出补丁的真实模型尝试；第二题有 2 次启动设施失败（均未调用模型）。第 4、5 题未运行；已达到 3 题试跑目标，当前磁盘空间有限。不能以这个小样本推断数据集整体能力或榜单排名。

四次实际模型尝试合计输入 4,755,739 tokens、输出 76,765 tokens，缓存读取包含在输入中；费用未知。四次 Harbor 任务总耗时约 24 分 01 秒，三次独立评分约 8 分 54 秒，合计约 32 分 55 秒；不含镜像下载、其他准备、两次启动失败和人工处理。按三个可评分尝试估算，每题 Harbor 加评分平均约 9 分 36 秒，输入约 100.7 万 tokens、输出约 1.87 万 tokens；不包括镜像准备与失败重试。下一批 3 题粗估约 29 分钟及相应 302 万输入、5.6 万输出 tokens，实际费用因价格未知而未知，任务差异可能很大。
