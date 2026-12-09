# 历史任务怎样变成回归测试

以前查 Trace，是出了问题再翻记录。现在可以把这次问题留下来：**保存任务起点，自动整理案例草稿，补上独立验收，再让新旧 Runtime 各做一遍。**以后改程序，就能检查老问题有没有回来。

## 先记住这个顺序

```text
打开 --record-replay
→ 消费用户任务前，保存初始 Git 提交、已有修改、新文件、删除记录和工作子目录
→ 正常执行任务
→ 从 SQLite 原始归档读取用户要求、调用和回包，自动生成案例草稿
→ 操作者确认环境、选择开发集或留出集、登记独立验收器
→ 核验并冻结来源、初始输入及验收文件
→ 新旧 Runtime 在各自干净工作区重新做题
→ 生成 fresh 运行记录、产物和 scorecard
```

**自动提取的边界是“草稿”。**它能整理“用户要什么、从什么文件状态开始、过去调用过什么工具、可能产生哪些文件”，但不能替用户决定“做成什么样才合格”。历史回答说“完成了”，不会成为判分依据；旧工具输出、旧命令也不会被注入新运行冒充真实结果。

比如历史任务要求修复会员价，模型声称修好了，实际却算错。提取器留下用户要求和文件起点，验收器独立运行价格测试。新版本必须自己找文件、修改、执行检查；测试通过才算通过。

## 自动保存什么

运行入口：`ruocun --record-replay --cwd <任务目录> <用户要求>`。默认关闭，不为提取额外调用模型。采集在本轮 `UserPromptSubmit` Hook 之前开始；采集失败会提示，正常任务继续，该历史不能冒充完整回放来源。

材料位于用户状态根的 `replay-sources/<session>/<input摘要>/`，在任务工作区外，并加入内置工具的只读保护范围：

- `capture.json`：输入身份、原要求摘要、初始材料引用及采集错误。
- `initial/baseline.json`：Git 提交／内容树、工作子目录、文件摘要、执行权限位、初始删除项。
- `initial/inputs/`：提交之外已有修改和新文件的冻结字节。最终答案不会事后补进初始输入。
- `trace.json`：完整主会话原始归档、输入对应关系与采集绑定。
- `drafts.json`：每轮用户要求对应的案例草稿、证据引用、建议产物及未解决缺口。

只根据原始用户要求补齐先前约束，不把旧助手答案拼进新提示。工作区绝对路径能明确对应初始仓库时改为 `{workspace}`，重跑时替换成新目录；无法对应的本机绝对路径保留为阻塞项，不猜测映射。目录提示不当作新任务；分支继承的父会话要求保留为约束，并记录父会话归属。

恢复时沿用原输入的采集绑定，不用修改后的文件重新采集。若已经保存 Trace、尚未写出草稿就退出，下次仅从原 Trace 补出草稿。

## 怎样使用

以下工具需要 Python 3.11 能导入 `src/ruocun`，例如在源码根设置 `PYTHONPATH=src`。**单独提取和整理材料可以在 macOS 使用；完整持久会话仍要求 Windows x64、CPython 3.11 和受控 SQLite。**没有绕过产品平台门控。

已有 `--record-replay` 输出的 `drafts.json`，直接生成待填契约：

```bash
python tools/replay_cases.py contracts --drafts /operator/source-a/drafts.json /operator/source-b/drafts.json --output /operator/contracts.json
```

也支持先导出完整历史（`/export --json`，不能是 `--context`）再提取：

```bash
python tools/replay_cases.py extract --trace /operator/full-trace.json --output /operator/drafts.json
```

旧导出若没有任务开始前的状态，会得到 `missing_initial_state`，不会读取当前最终文件冒充起点。若独立保存过当时初始环境，可以使用 `baseline` 整理那份复原工作树，再明确登记人工重建说明：

```bash
python tools/replay_cases.py baseline --cwd /restored/pre-task-repo --output /operator/initial
```

这条命令只证明**命令运行时**的文件状态。它不能证明某个旧任务当时也长这样；旧历史必须显式附 `historical_initial_state`，包含 `baseline_file`、其 SHA-256、对应 `user_record` 和 `attestation` 说明，并记为 `operator_attested`，与自动事前采集区分。

契约每项至少填写：

```json
{
  "draft_file": "/operator/source-a/drafts.json",
  "draft_id": "填提取器生成的完整ID",
  "split": "development",
  "covers": ["tools"],
  "verifiers": [["/absolute/python3.11", "/operator/verify_price.py"]],
  "artifacts": ["src/price.py"],
  "environment_acknowledgements": [],
  "environment_review": "已独立核实初始文件、依赖和运行目录；本任务无需未收录的服务或忽略文件。"
}
```

文件外层为 `{"schema":"ruocun-replay-contracts-v1","cases":[...]}`；生成器默认留空验收器、环境说明，分组为 `REVIEW`，不会产生可直接执行的默认验收。

`verifiers` 必须是操作者在工作区外准备的独立脚本。环境需初始化时，通过 `prepare` 登记外置脚本的参数列表；它与验收器一起冻结。需要外部服务或历史扩展状态的任务，必须明确确认依赖并提供准备脚本。网络隔离、权限与服务收费仍按原有配置治理，工作区独立不等于操作系统沙箱。

选择至少四个案例，包含开发和独立留出会话，准备原有 Runtime 评测模板（任务仓库、新旧 Runtime 提交、模型、价格、账户配置、权限、重复次数和预算）。模板的旧 `cases` 会被契约生成的案例替换：

```bash
python tools/replay_cases.py assemble --template /operator/runtime-template.json --contracts /operator/contracts.json --output /operator/history-suite.json
python tools/eval_runtime.py --cwd /task/repo register /operator/history-suite.json
python tools/eval_runtime.py --cwd /task/repo run --suite <登记返回的suite-ID> --output /operator/results
```

`assemble` 只核验和生成协议，不发送模型请求；`run` 才实际重跑，真实模式需要有效账户和明确预算。每题三至五次，新旧 Runtime 分别执行。具体模板与费用规则见 [评测工程说明](RUNTIME-EVALUATION.md)。

## 哪些情况不会直接放行

- **原文不完整或被改过。**拒绝上下文摘要、归档历史缺口、原文与记录不一致、记录摘要不符。
- **缺少起点或结果未确认。**草稿保留缺口。历史未知结果只能登记为有独立故障夹具的 `safe-stop` 场景，并明确确认未知状态；场景通过仍为 `delivery_passed=false`。
- **依赖不完整。**Git 不包含忽略文件、机器环境和远端服务；必须独立核实。检测到采集时存在后台任务，也先阻塞，避免把正在变化的现场当确定起点。
- **开发题泄漏成留出题。**同一会话或共享父会话的案例不能跨两组；不能把一次任务拆成两题就声称互相独立。现有留出曝光计数继续绑定任务内容、初始输入及内容树，换题号或 Trace 路径不刷新次数。
- **登记后改材料。**重新提取核对来源，再冻结 Trace、草稿、初始清单、输入、契约、准备脚本与验收器；运行前、后继续核验。内容摘要用于发现变更，不是任意文件都不可伪造的身份证明。
- **内容超限或疑似凭据。**单文件最多 1 MiB、初始文件最多 4096 个、总文件内容最多 32 MiB；JSON 来源也受 32 MiB 限制。拒绝链接、子模块、控制目录和凭据路径，内容命中已有密钥规则也拒绝。凭据相关的普通源码模块仍做内容检查。规则可能漏报或误报，复制历史前仍需确认其中的私人数据。

初始采集进行两次稳定读取；它不是全盘原子快照，也没有复制完整机器。JSON 来源和输入保存为工作区外私有材料，不自动提交 Git、不自动清理；会话归档与这些额外副本需分别管理，保存时间由操作者决定。超预算的大仓库、并发写入或复杂外部环境，应整理独立夹具后再加入案例库。

## 面试怎样口述

“我把历史问题变成了回归题。任务开始前先保存文件起点，结束后从原始 Trace 自动整理用户要求和执行证据；但旧答案不能当标准答案，所以要绑定工作区外的独立验收器，再让新旧 Runtime 在干净目录重新执行，生成新的记录和成绩单。还限制同一会话跨开发集和留出集，避免拿同一段历史反复刷分。”

**为什么不直接重放旧工具调用？**旧命令可能重复写文件或触发外部副作用；而且照抄旧步骤测不出新 Runtime 的决策能力。重跑的是用户任务，工具由新一轮重新选择。

**为什么不全自动生成判分器？**模型可能把原来的错误一起写成检查条件。提取器整理材料，验收器独立定义合格标准。以后可以自动建议断言，但不能直接取得发布裁决权。

实现入口：[事前状态](../src/ruocun/evaluation/replay_baseline.py)、[采集](../src/ruocun/evaluation/replay_capture.py)、[提取与契约](../src/ruocun/evaluation/replay_extract.py)、[原始归档读取](../src/ruocun/session/conversation.py)、[整理工具](../tools/replay_cases.py)、[回归测试](../tests/test_replay_extraction.py)。没有用本轮合成检查生成真实模型成功率或费用改善指标。
