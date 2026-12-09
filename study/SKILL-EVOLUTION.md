# Memory 到 Skill 的受控自进化

> 2026-12-09 整合 v2.5.0：Skill 的来源检查现在也核对它依赖的工程记录身份、版本和摘要。检索到的工程 verified 摘录不自动等于经验 validated；仍须后续任务复验及独立发布验收。跨工作区授权只允许读取材料，不转移经验验证状态或发布权。 [完整对照与证据](UPSTREAM-SYNC-2026-12-09.md)。

更新：2026-12-09。学习口述见 [第18章](chapters/18-skills.md)，经验来源见 [第17章](chapters/17-experience-learning.md)。本文件说明已实现的接口、发布条件和验收边界。第21章已将真实协议升级为版本2，费用、有限留出及共享预算详见 [评测工程说明](RUNTIME-EVALUATION.md)。

## 一条经验怎样成为可用技能

真实用户纠错／配对工具结果 → Memory 候选 → 后续两个不同任务指纹复验 → MemoryFeedback 自动创建未发布技能草稿 → 可由 SkillEvolution 提出有基线的正文／资源修订 → 维护者预先登记独立验收套件 → worker 在干净工作区运行无技能／旧版／候选版 → 验收回执 → 比较发布版本及代次 → 下一安全边界公布目录 → Skill 再核对内容、来源和工具依赖后加载。

经验成为 validated 不会直接上线技能。只接受当前项目、evidenced、semantic／procedural、源码指纹匹配的技术经验；明确用户偏好不会被测试投票升级为技术结论。自动草稿不发起额外模型请求、不执行脚本、不发布。草稿失败只报告学习存储问题，已经确认的经验事件仍有效。

内置 `evolve-project-skill` 流程指导模型读取 MemoryRead 的 digest、查看 SkillEvolution 的 base_version／generation、提出小步候选。模型工具只开放 status 和 propose，没有注册验收、打分、发布或回滚动作。受控通道不覆盖同名人工技能。既有手写技能仍按原生配置加载，本机制不是对所有磁盘技能的全局签名门禁。

## 渐进式披露和执行版本

- 名称、简短用途和版本先进入目录；匹配任务再加载正文；引用的 references／scripts／assets 按需读取。自动草稿的入口很短，经验细节放在 references/experience.md，不把整段经历塞进所有请求。
- 包含正文及资源 SHA256 的快照形成内容版本，任何资源变化都会改变版本。最多 32 文件，每文件 256 KiB，整个包 1 MiB；候选正文输入最多 4000 字符，必要完整约束另行附加。当前模型候选资源为 UTF-8 文本，不是任意二进制上传器。
- 启动、动态发现、安装统一进入条件池。paths 相对当前工作区，未匹配先等待，匹配后仍先保存目录再确认激活。已确认激活不是每次切文件都停用；修改条件时会重新核对。启动匹配仍有 4000 文件扫描上限。
- 在工具／模型安全边界检查已知文件、根目录新增项及受控版本；`/skills refresh` 可明确刷新。保存目录失败不确认替换。Skill 加载前再校验文件和资源，不能悄悄返回过时缓存。
- requires-tools 声明实际工具名称；加载时检查当前可见依赖，缺失就说明缺什么，权限仍逐次裁决。外部 Skill 不再交给模型自由改写，只在原文前加可确认的名称映射，命名空间与否定原句保留，不读取旧的模型适配缓存。
- 主会话 Skill Trace 记录原版本、适配文本摘要、资源指纹、工具目录摘要及受控发布身份；工具回包也携带版本。手动命令记录用户参数与版本，受控技能手动调用仍走当前有效版本校验；子代理预载声明不再绕过 Skill 的核验入口。

## 验收标准由谁决定

验收套件由维护者从工作区之外登记，包含固定任务仓库提交、Runtime 提交、模型、预算、权限参数、外部验收器和输入版本。套件、运行器／解释器、验收脚本及输入文件的摘要在登记时冻结，不在候选产生之后临时重读并当作同一版标准。

至少四个案例，development 和 holdout 各有应触发／不应触发案例。规范化后的同一提示与相同输入版本不能同时充当开发集和留出集；这仍不是语义独立性的自动证明，案例质量由维护者负责。可用 inputs 为每例提供不同冻结文件；三组使用相同输入。模型侧工具不返回留出案例内容，完整结果保留给维护者审计。

每例／重复／组都重新克隆项目并创建状态根，轮换三组运行顺序。真实运行还克隆固定 Runtime，通过隔离配置副本取得账户；不改原账户文件。默认关闭 Memory、Hooks、MCP、Web 和项目指令，避免把其它能力混成技能收益；当前真实回放面向本地文件／命令流程，外部服务技能还需另配独立数据与权限夹具。

候选验收同时检查：

1. Skill Trace 中是否按预期加载了目标技能及其准确内容版本，涵盖误触发、漏触发和加载错版。这里统计模型的 Skill 工具加载，手动展开输入的版本另在入队记录中留证。
2. 工作区外 verifier 对最终产物的判断，不看助手“成功”措辞。
3. 所有候选案例通过，旧版通过项不回归；环境错误、超时、结果未知、上下文终止和取消不能充当失败样本来制造提升。
4. 版本2要求用量／价格已知，缺失阻止发布；默认总费用不超过旧组1.1倍，每题耗时P95不超过2倍，门槛在注册前冻结。每题3～5次，报告逐题分布，不能把小样本当统计证明。旧总 token 比例门槛仅保留在版本1合成测试兼容路径。
5. 已有旧版时，候选还须提高通过数，或费用至少下降5%且至少75%的配对试次更便宜；首次发布仍要求完整验收及预算合格，不冒称一定优于无技能。

版本2先过开发集才打开留出集，默认每题仅一次曝光，意图先持久化，崩溃不退款。身份绑定规范化提示、输入版本及任务内容树，改题号／克隆路径／套件名不能刷新。默认 scorecard 只返回留出汇总；发布重新核对候选、套件、全部试次与留出回执的绑定。公开题换个表述不一定语义独立，需维护者审查。

固定文件和播种到任务工作区的技能包在运行前后核对，真实 Runtime 的工作树修改也使结果无效；不会把测试中改写了自己的另一版流程算作原候选通过。临时输出应写在工作区，回放关闭 Python 字节码缓存写入。外部 verifier 的文件与命令由维护者选择；真实回放保留 fresh 会话、技能 Trace、各组状态和指定产物。synthetic 套件只验证机械链路，生产 worker／加载器拒绝合成结果启用；测试显式在临时库开放合成发布。

独立是生成入口、工作区、配置与验收职责的分离，**不是已经实现任意恶意代码的 OS 隔离**。实际防护仍依赖系统权限与启用的沙箱；同一宿主上不受限制的命令拥有宿主权限。外置数据库和 HMAC 不能替代进程权限边界。

## 发布、回滚和结果未知

权威库默认位于状态根 `skill-evolution/<project-id>/authority.sqlite3`；不可变包在 `skills/.versions/<project-id>/<content-id>/`。它们位于任务工作区之外，同项目 worktree 按项目 ID 共享、不同项目分开。不会把未验收包写进普通原生技能扫描目录。

候选、套件、报告和激活回执均可核对内容及 HMAC。发布重新计算门槛，比较 candidate、suite、经验 digest、当前源码、当前包及 base＋generation，随后以 SQLite 事务更换激活指针；仅有模型自写 JSON 不足以发布。A→B→A 也会改变 generation，过时候选不能借同一内容版本重放。已经提交的相同发布回执可查询复用，不再次发布。

worker 每次最多评估两项，默认一项。长任务锁与短数据库修改锁分离；评测前保存 job 意图，有回执时可恢复发布，只有意图却无回执时标 outcome_unknown，不自动重跑。拒绝项不会挡住后续候选。版本2显式 evaluate 也保存执行意图，同一候选／套件不能借换输出路径自动重跑；新协议与未曝光新题才构成新实验，不等于恢复旧执行。

rollback 要求当前版本、代次和原因。受控巡检 monitor 用独立套件重新跑三组，只有当前版本出现可确认失败才自动回滚；若旧版在同次巡检也失败、来源失效或包不可核对，则禁用而不是恢复坏旧版。回滚写撤回标记，旧验收不能直接重新发布该坏包，须修订成新内容版本。超时／环境错误或仅用量未知不自动判定技能错误。

来源经验被隔离、忘记、过期，或来源代码不匹配时，相关受控技能退出自动目录；后续 Skill 调用也会核对。回滚影响后续使用，不撤销已发生的文件／命令副作用。历史包和验收记录保留作审计，忘记 Memory 不等于彻底删除这些归档副本或原始聊天。

## 目标平台的最小运行方法

需要该项目支持的 Windows x64／Python 3.11 及有效账户。下面均为维护者显式操作，路径和提交须替换为实际值；本次未启动真实付费模型。

```sh
# 交互运行后，真实检查与 MemoryFeedback 可把已复验经验登记成候选。
PYTHONPATH=src python tools/evolve_skills.py --cwd C:/projects/app list
PYTHONPATH=src python tools/evolve_skills.py --cwd C:/projects/app register C:/acceptance/skill-suite.json

# 使用 register 返回的套件 ID。worker 合格后发布，不合格则保留旧版。
PYTHONPATH=src python tools/evolve_skills.py --cwd C:/projects/app worker --suite SUITE_ID --output C:/results/run-001 --max-candidates 1
PYTHONPATH=src python tools/evolve_skills.py --cwd C:/projects/app monitor --name SKILL_NAME --suite SUITE_ID --output C:/results/inspection-001
```

套件形状如下；四项均需填写外部 verifier。需要针对不同输入使用同一提示时，可增加 `inputs: [{"file":"C:/acceptance/input.csv","path":"export.csv"}]`，输入版本也会冻结。

```json
{
  "evaluation_schema": 2,
  "model": "填写实际模型ID",
  "trial_budget_cny": "填写本试次任务费用上限",
  "price_book": {
    "version": "填写供应商价格来源与账期",
    "currency": "CNY",
    "models": {
      "填写实际模型ID": {
        "input_hit": "填写每百万token价格",
        "input_miss": "填写每百万token价格",
        "output": "填写每百万token价格",
        "max_input_tokens": "填写供应商输入计费上界",
        "max_output_tokens": "填写输出上界"
      }
    }
  },
  "repository": "C:/projects/app",
  "commit": "填写40位Git提交",
  "runtime_repository": "C:/projects/RuoCun",
  "runtime_commit": "填写实现本机制的40位Git提交",
  "account_config": "C:/acceptance/account.json",
  "runner": ["C:/Python311/python.exe", "-m", "ruocun"],
  "permissions": ["--allow", "Read", "--allow", "Write"],
  "repeats": 3,
  "max_turns": 40,
  "max_output_tokens": 4096,
  "timeout_seconds": 300,
  "cases": [
    {"id":"dev-audit","split":"development","expected_skill":true,"prompt":"验收开发样本export-dev.csv","verifiers":[["C:/Python311/python.exe","C:/acceptance/check_dev.py","{workspace}"]]},
    {"id":"dev-other","split":"development","expected_skill":false,"prompt":"只修改开发样本的说明文字","verifiers":[["C:/Python311/python.exe","C:/acceptance/check_other_dev.py","{workspace}"]]},
    {"id":"holdout-audit","split":"holdout","expected_skill":true,"prompt":"验收留出样本export-holdout.csv","verifiers":[["C:/Python311/python.exe","C:/acceptance/check_holdout.py","{workspace}"]]},
    {"id":"holdout-other","split":"holdout","expected_skill":false,"prompt":"只修改另一份说明文字","verifiers":[["C:/Python311/python.exe","C:/acceptance/check_other_holdout.py","{workspace}"]]}
  ]
}
```

需要命令执行时由维护者在 permissions 明确配置窄范围 Bash 规则；不会自动添加 yolo。可通过 settings 指向工作区外的设置文件，为临时状态根复制所需沙箱策略。复制的账户／设置不进入结果归档。

示例中的金额、价格与上界字符串都是待填写模板，必须替换为实际数字，并列明所有辅助模型。真实试次自动启用任务共享预留预算，账本留在操作者结果目录；未知费用停止后续试次，临时 checkout 清理不删除待核账记录。未配置真实报价或平台不受支持时不会冒用内置旧价运行。

## RSI 的准确表述与参考

已实现的是证据驱动、可验收与回退的技能自进化通道。已发布的“改进流程 Skill”也能通过相同通道提出下一版，并用于后续改进，具有技能层递归改进的接口；尚未用真实任务证明这种递归带来持续收益，更不是无限加速的完整 RSI。Runtime、权限、验收标准与发布规则不由候选自行改写。

渐进披露参考 [Claude Code Skills](https://code.claude.com/docs/en/skills) 和 [官方 OpenAI Skills](https://learn.chatgpt.com/docs/build-skills)；触发与结果分开测参考 [OpenAI Skill Evals](https://developers.openai.com/blog/eval-skills)。[AutoSkill](https://arxiv.org/abs/2603.01145)提供交互经验到技能演化的研究方向，[SICA](https://arxiv.org/abs/2504.15228)提供修改 Agent 自身实现并评测的边界参照。本项目的门槛数值、事务协议、来源检查和回滚规则是自己的工程取舍，不声称复制这些系统完整实现。

## 验证边界

第18章阶段新增21个技能演进回归函数、22个试次；当时选定集218 passed、5 skipped、2 deselected，Ruff及55个源码文件的 mypy 检查通过。第21章另补版本2评测与共享预算验证，见评测工程说明；不同阶段集合不可直接相加。跳过和未运行项涉及 Windows 原生发布／GC，不算通过。

测试入口：`tests/test_skill_evolution.py`、`tests/test_n3_skill_discovery.py`，以及 Memory／Runtime 的选定回归集。真实启动本地子进程与外部脚本，使用标为 synthetic 的确定性 runner 验证候选、三组回放、回执、发布、回滚、并发冲突、未知结果、冻结文件、源失效和刷新流程；未调用付费模型。平台适配测试仅替换 Windows 私密文件发布层，不能充当 Windows ACL／原生恢复验收，也不能写成真实任务成功率或 RSI 效果数字。

源码：`skills/package.py`、`discover.py`、`evolution.py`、`evaluation.py`、`worker.py`、`tools/skill_evolve.py`、`tools/memory_feedback.py`、`tools/skill.py`、`agent/runtime.py`。维护入口：`tools/evolve_skills.py`。
