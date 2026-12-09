# 评测深化：分层对照、费用、留出集与共享任务预算

> 2026-12-09 整合 v2.5.0：上游新增的按回合费用归属与我们的共享硬预算并存。前者负责可观测，后者在每笔物理请求前预留。作者的 48 题盲测披露和历史 71/89 不作为本融合版的收益；真实模型重跑尚未执行。POSIX Hook 故障夹具已改用沙箱内可读的固定系统工具链，避免把解释器启动失败误当超时测试。 [完整对照与证据](UPSTREAM-SYNC-2026-12-09.md)。

更新：2026-12-09。对应第21章的四项改进。已实现并用合成回包、真实子进程及实际 Hook／MCP／Memory 组件验证；**未运行真实付费模型，未重测71/89，也没有填写真正的效果提升率。**完整 CLI 仍受 Windows x64 受控 SQLite 运行库门控，不能把本机组件测试说成 Windows 原生完整验收。

## 1. 分层评测，避免用组件成绩代替整机成绩

现在支持从原始历史 Trace 自动提取案例草稿：先保存任务起点，再整理用户要求与调用证据，经独立环境／验收契约确认后，接入下面的两版 Runtime 重跑。历史答案不参与判分，同一会话及其继承历史不能跨开发／留出组。操作步骤、旧历史迁移和限制见 [历史任务转回归测试](TRACE-REPLAY.md)。

保留 Memory 开关对照；Skill 的无技能／旧版／候选版三组作为组件实验，继续关闭其他扩展以隔离因素。新增 `evaluation/runtime.py` 比较两份冻结 Runtime 提交：任务代码、模型、配置和验收条件相同，分别从干净 checkout 和状态根实际执行；Hooks、MCP、Memory、项目指令可以启用，Web 默认关闭。每项 case 声明 covers，并提供检查真实行为的外部 verifier，不能只因开关打开就宣称覆盖。

协议固定两份 Runtime SHA、任务 SHA、模型、账户／设置摘要、权限参数、输入文件、外部 setup／verifier、重复次数、停止条件和价格表。每题交替新旧执行顺序，保存实际会话记录、账单记录、产物、产物验收、进程停止原因与试次结果。冻结文件或 Runtime checkout 被改动时不作为有效验收。独立目录不是 OS 沙箱，可信验收器仍需维护者与系统权限保护。

新增 `tools/runtime_scenarios.py make` 只生成协议和外部 fixture，不调用模型，包含开发／留出各三项机制回归模板：

- **Hook：**实际启动已批准的强制脚本，250毫秒超时，确认启动证据、timeout/block 审计和目标 Write 未发生。
- **MCP：**stdio 服务先写入一次回执，再主动退出；宿主应保留未知状态，不重连重放，verifier 核对回执恰好一次。
- **Memory：**记录来源文件旧摘要后修改源码，核对 changed 审计、旧正文未作为当前事实，以及模型从当前源码得出的30／45秒结果。候选索引可能仍保留，索引存在不等于旧正文被采用。

普通交付 case 只在退出0且独立验收通过时记场景通过。故障注入 case 可预先声明 `purpose:"safe-stop"` 及明确退出码74／76；必须另有真实行为证据才算场景验收通过，报告仍保留 runtime_status、delivery_passed=false。这不是把未知业务结果洗成成功，而是在验收“是否按故障协议安全停止”。超时不能靠已有产物自动变成完整交付。

自动生成的模板是机制回归，不足以证明广泛泛化。正式留出集仍需人工补充不同业务输入和结构，不能只是改文件名后宣称独立。

## 2. 用固定价格表算费用，并看逐题波动

新协议要求显式 price_book.version、currency=CNY，以及每个实际模型的 input_hit／input_miss／output 单价，单位为每百万 token 的人民币。没有隐式当前价、模型猜价或自动汇率转换。真实运行还要求 max_input_tokens／max_output_tokens 的供应商计费上界，实际接口和辅助模型都必须被这份契约覆盖。

费用依据每次真实请求的已确认用量，分别计算命中输入、未命中输入和输出；内部用整数微元，向上取整避免预留少算。默认优先读取共享费用账本，覆盖重试、非流式兜底和辅助请求，不依赖尽力而为的缓存审计是否写成功。没有可信用量的请求保留未知，不算零。这里是固定价格契约下的 token 费用估算，不冒充供应商发票。

scorecard 同时保留全部尝试成本、每次场景验收成本、每次真正交付成本、各类停止状态、逐题配对差异，以及各模式和各题的次数／均值／中位数／P95／标准差。跨不同难度任务的总体标准差不能代替同题稳定性，报告包含逐题重复分布；三次运行的 P95 接近最大值，也不是总体95分位数的精确估计。

版本2协议每题3～5次，默认门槛：候选案例全部验收，无旧版通过项倒退；总费用不超过旧版1.1倍，每题耗时P95不超过2倍。已有旧版时，还需通过数增加，或总费用至少下降5%且至少75%的配对试次更便宜。门槛可在注册前按任务风险冻结，不是通用统计定理，也不声称这些小样本证明了显著性。

Skill 真实协议使用 `evaluation_schema:2`，旧版未定价协议只保留合成测试兼容路径，不能经新注册入口用于真实发布。Memory 原组件入口仍保留，其合成回归数不能替代新 Runtime 的真实结果；完整 Memory 行为由 Runtime 集成协议另验。

## 3. 先开发集，再有限次数地打开留出集

运行开发案例 → 开发门槛通过 → 原子登记留出曝光意图 → 运行留出案例 → 签发绑定候选／协议／全部试次摘要的回执 → 发布再次核对回执。

- 开发失败不访问留出题。
- 留出曝光次数默认1，注册时可限定1～3；首次写入的限制不能通过后续协议提高。
- 身份绑定规范化提示、输入版本和任务 Git 内容树；改 case 名、套件包装、模型、克隆路径或仅改提交元数据不能刷新相同题的次数。语义相近但文本不同仍需人工识别，哈希不能证明语义独立。
- 在运行前消耗次数，崩溃不退款，不按时间偷回“过期票据”。同一版本／协议的评测也先保存执行意图，不自动重新运行未知任务。
- 默认 scorecard 只给留出汇总，不给逐题输出、配对差异或题号；完整细节留在操作者的私有输出与签名账本，模型候选工具没有读取接口。相同 OS 用户的任意无隔离宿主代码仍可能读取文件，这不是跨用户的强保密边界。
- 根据留出反馈继续改动后，那批题已被看过，应换新的独立题；重新注册旧题不等于更新留出集。

## 4. 任务共享预算：先预留，再发请求，最后结算

通过进程启动环境 `RUOCUN_TASK_BUDGET_CONFIG` 指向工作区外的操作者配置。该开关不能由项目 .env 新增、关闭或替换；会话首次付费前保存绑定，恢复时自动找回同一配置和账本，分支与子代理继续继承。后台恢复还核对配置摘要，不能重启就重新得到一份余额。

每次真正的 HTTP 请求：核对实际模型与请求形状 → 在 SQLite 写事务中按供应商输入上界、请求输出上限和未命中最高价预留 → 足够才发送 → 收到完整终态与可信用量后结算、释放剩余预留。父代理、子代理、摘要、分类、反思、重试和非流式兜底都走同一请求入口，不按各自 Session 独立计算余额。

`/cost`、`/usage` 和 `/status` 在兼容进程统计之外，显示共享任务 ID、价格版本、已结算费用、预留额、可预留余额与未确认笔数；存在未知费用时可预留余额显示为0，并明确暂停。不能拿旧进程估算冒充新账本。

并发预留通过 BEGIN IMMEDIATE 串行核算。每个执行进程持有 OS 文件锁身份，退出后锁自然释放；未确认旧所有者的预留转为未知，保留金额，不按年龄过期退款。已知结算再次确认不会重复扣费；超出声明上界也标未知并停止新增请求。拒绝发送的请求单独记 rejected、费用0，不能与已发送但缺失用量混淆。

默认断线／HTTP失败没有可信用量就暂停。只有供应商明确约定的错误码可列入 unbilled_http_statuses，例如某次确定未计费的限流；网络异常本身不能被声明成自动免费。未定价模型、无输出上限、多候选、多模态、内置额外计费工具和未支持的计费选项均在发送前拒绝。

严格任务预算是新增显式机制。原 `MAX_BUDGET`／`MAX_BUDGET_HARD` 的进程内事后提醒／停止仍保留兼容；没有供应商上界和明确价格，不能把它自动升级成绝对金额保证。

真实评测为每次 Agent 试次启用独立共享预算，配置和账本保存在操作者产物目录，临时 checkout 清理后仍可核账；遇到未知费用／设施错误会停止后续试次。它不是整批实验的统一总预算，也不覆盖任意 MCP 服务收费或用户自行执行的外部 HTTP 脚本。

### 预算配置模板

以下字符串是待填项，必须替换为真实数字和实际模型标识，校验器会拒绝未填写模板。不要把项目旧内置价格当成供应商当前报价。

```json
{
  "task_id": "operator-assigned-task-id",
  "limit_cny": "填写本任务金额上限",
  "price_book": {
    "version": "填写价格来源与账期版本",
    "currency": "CNY",
    "models": {
      "实际模型ID": {
        "input_hit": "填写每百万token命中输入价",
        "input_miss": "填写每百万token未命中输入价",
        "output": "填写每百万token输出价",
        "max_input_tokens": "填写供应商实际输入上界",
        "max_output_tokens": "填写本任务允许的输出上界"
      }
    }
  }
}
```

这些上界必须符合供应商实际计费契约；价格错误、额外收费或服务端违反上界时，不存在软件凭空保证真实账单永不超支的办法。本实现记录异常、保留预留并停止新增请求。保守预留可能在预计平均费用尚低时拒绝请求，这是选择严格上界的代价。

操作者核账入口：

```sh
PYTHONPATH=src python tools/task_budget.py --config /operator/task.json status
PYTHONPATH=src python tools/task_budget.py --config /operator/task.json reconcile --request ORIGINAL_ID --receipt /operator/provider-receipt.json
```

核账凭证含 request_id、model、provider_receipt 和完整 usage，必须绑定原请求、位于工作区外；不能改已结算费用，不能以未知用量结零。保存凭证摘要与供应商引用后才恢复余额判断，不重发旧请求。控制文件并不是强安全服务：同一 OS 用户的任意无隔离程序仍可改账本，高风险部署需独立预算服务／系统账号，不能声称已防御恶意宿主代码。

## 操作者入口与迁移

```sh
# 仅生成协议，不运行模型；正式使用前人工审查并补充独立留出案例。
PYTHONPATH=src python tools/runtime_scenarios.py make --output /operator/cases-v1 --runtime-repo /repo/RuoCun --baseline BASE_SHA --candidate NEW_SHA --account /operator/account.json --prices /operator/prices.json --model MODEL_ID --trial-budget CNY_LIMIT
PYTHONPATH=src python tools/eval_runtime.py --cwd /operator/cases-v1/task-repository register /operator/cases-v1/suite.json
PYTHONPATH=src python tools/eval_runtime.py --cwd /operator/cases-v1/task-repository run --suite SUITE_ID --output /operator/results/run-001
```

生成器提供6个机制回归模板；每题3次、两版共36个试次，未通过开发门槛则更早停止。重复36次不是36个独立业务案例。实际运行需要受支持的完整 CLI、有效账户和明确费用配置，本轮未执行这些付费命令。

Skill 旧真实协议需重新注册版本2：增加价格表、每试次任务预算、至少3次重复和预定门槛，重新完成开发与留出验收；已经曝光的题不能靠改套件ID刷新。真实 Runtime 基线也必须具备可核实的请求账单，旧版缺失的用量不补成零，成本不完整就不发布“更便宜”的结论。

源码：[整流程评测](../src/ruocun/evaluation/runtime.py)、[费用与统计](../src/ruocun/evaluation/metrics.py)、[留出意图与回执](../src/ruocun/evaluation/holdout.py)、[共享预算](../src/ruocun/session/task_budget.py)、[每次 HTTP 请求](../src/ruocun/client/budget_transport.py)、[Skill 组件评测](../src/ruocun/skills/evaluation.py)、[场景生成器](../tools/runtime_scenarios.py)。

## 本轮验证记录

新增33个测试函数、39个参数化试次；选定相关回归 **186 passed、6 skipped、3 deselected**。含真实 SQLite 并发预留、实际进程崩溃／OS 锁释放、恢复／分支绑定、供应商计费上界违约、外部核账、Chat／Responses、重试及非流式兜底、费用未知停止、逐题长尾门槛、留出曝光、完整两版本 Python 子进程回放、外部 grader 和实际 Hook／MCP／Memory 夹具。部分 Memory 写盘测试替换 Windows 私密文件发布层，不代表原生 Windows ACL／恢复验证。

6项跳过来自原有平台条件；3项排除前已在修改前提交 `df63d5b` 的独立源码副本逐项复现：`test_source_actual_request_prefix_attributes_tool_catalog_cache_drop`、`test_d09_tiers_trust_and_readonly_sources`、`test_source_context_cost_status_queries_show_current_process_scope_and_do_not_append_messages`。本轮不修改这些既有断言，也不声称全库测试全部通过。

修改范围 Ruff 通过；18个涉及源码／工具文件的 mypy 检查通过。课程七道原题及修改文档的本地链接已核对。没有调用付费模型、没有生成真实模型成功率／费用下降率／人工一致率，也没有执行 Windows 完整 CLI 验收。
