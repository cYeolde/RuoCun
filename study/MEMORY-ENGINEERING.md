# Memory 工程说明与面试复习

更新：2026-12-07。以下区分实际实现、验证范围和设计来源；不把测试夹具当真实模型成绩。

## 先用一句话理解

会话记录负责留证，长期记忆负责提醒。找到一条经验、决定采用它、实际检查通过，是三件不同的事。

时序：输入 → 按项目和有效性过滤 → 在预算内读索引或正文 → 核对当前入口 → 登记采用 → 执行检查 → 依据本轮配对回执登记通过/失败/未验证 → 异步提炼候选 → 在配对边界按版本发布、后台定期归并。

## 分开存什么

- 会话原始记录仍是每会话独立 SQLite；模型可见的是可压缩的投影，归档保留原文。Memory 通过文件读入请求，不改变模型权重。
- 项目经验放在仓库公共根的 `.ruocun/memory/`。`identity.py` 识别标准 Git worktree 的公共根，从子目录启动共享项目库；当前检出的来源文件仍在当前 checkout 校验。项目 ID 首次写入 `.ruocun/project-id`，同名独立仓库分开，保留该标记后移动仓库仍使用原身份。
- 用户库默认 `~/.ruocun/memory/`，知识库默认 `~/.ruocun/knowledge/`。全局目录不等于所有内容都跨项目使用：知识按 origin 过滤，锁定也不能跨项目绕过；旧目录名 origin 不自动猜测迁移。
- 默认 user/feedback 也留在项目，procedural 进入带项目归属的 knowledge。显式 user 范围要引用当前用户明确跨项目意图的原文；“这个项目每次……”不能因此变成全局习惯。session 范围不持久化。项目中有效、明确的同名偏好可覆盖全局同维度偏好。
- 子代理声明 user/project/local 后绑定自己的 MemoryStore，使用同样的读取、版本、忘记和事件机制。local 存在用户状态根 `agent-local/<repo-id>/<checkout-id>/<agent>/records/`，位于工作区之外；project 共享仓库公共根，user 位于 `agents/memory/<agent>/records/`。不会把父代理的证据回调交给子代理，也不会把父代理派发文本冒充用户全局偏好。
- `RUOCUN_STATE_ROOT` 可指定独立状态根，默认仍是 `~/.ruocun`。这便于评测隔离状态，避免改变系统 HOME；账户配置仍由现有 `--config` 等机制选择。

身份采用当前库、scope、项目归属与记录名组合。同一范围更新保留名称并增加 revision，更新来源指纹；不会因其它范围同名就复制元数据。knowledge 物理文件撞名时加项目后缀。兼容库仍只读。

## 如何读取，如何判断能不能用

`policy.memoryViews` 统一服务启动、任务召回与 MemoryRead。先过滤归属、有效期及被取代项，再选择正文；historical 仅作显式历史审计，不把历史条目当当前事实。同名时用 `scope/name` 消歧。

来源状态有五种：ok 只表示保存的文件指纹匹配；changed 表示至少一个来源变了；stale 表示过期、已取代或来源不存在；unchecked 表示缺少可比较来源；unsupported 表示来源超出支持范围。任何状态都不是业务正确性的保证。

记忆带 applicability、trust、evidence、fingerprints、parents、revision。trust 分 candidate、explicit、evidenced，分别表示候选、明确声明、有已核对来源的局部经验；后者不等于所有场景都成立。证据引用包括会话、消息内容摘要、tool_call_id 和有限原文摘录。

启动只优先展开稳定明确偏好或锁定项，默认正文预算 2048、总预算 4096，其余给带 scope 的标题索引。`memoryTokens` 用 UTF-8 字节数作为保守上界预算，不声称等于供应商实际 token。锁定项也不能突破预算。单文件读取/写入另有 256 KiB 上限。

任务召回仍是本地词项检索：中文双字词项、英文拆词、标题加权。普通 task 和 controlled 都感知启动正文版本，更新过的同名正文会重新提供。默认任务层最多 2 条、2400 字符，同时受 4096 保守预算约束。没有加入未经评测证明有收益的向量数据库。

## 经验怎样产生，怎样避免假成功

`--memory-learning controlled` 默认关闭。开启后，回合结束后异步分析快照，最多 6 次分析/次启动、每次最多 2 条；没有用户纠错/约定或配对验证结果，不发起学习。暂停、取消、调度代次改变会阻止旧分析写回。

这里保留了一个有意的取舍：controlled 会在本轮配对边界等待候选收尾，再让下一轮进入，UI 仍可接收输入或取消；不是任意后台回调都能改当前会话检查点。全局归并才完全走后台。这样避免新工具调用已保存、反思却用旧消息覆盖检查点的竞态；若后续要求完全脱离前台，应再做独立持久作业队列，不能简单删掉等待。

技术经验要引用配对工具结果与文件证据，验证晚于相关修改，并在工具结果保存时记录文件快照。发布前再比较来源；配置或依赖等已观察文件也保存指纹，期间任一文件改变则不发布旧候选。候选暂存于现有会话检查点，写入沿现有持久意图/回执边界进行。

统一整理沿用现有范围阈值和约 3 天间隔，后台模型调用持有独立非阻塞进程锁，不占文件修改锁。真正发布时用原文摘要比较。整理计划携带其输入记录快照；受控学习当前只比较准备发布时取得的目标快照，尚未冻结分析开始的基线，不能声称覆盖分析期间全部并发修改，详见 [第 17 章](chapters/17-experience-learning.md)。只归并实际输入中的来源，保留证据和父记录，不凭模型空计划新增事实，不因合并增加成功计数。不确定写入不自动重试。

MemoryFeedback 的 adopted 与 verify 分开。verify 只接受当前回合的实际工具 ID，核对配对结果、验证时文件快照、当前文件与后续编辑，程序据此登记 passed/failed/unverified；模型不能直接填 passed。passed 的含义是“该版本上的指定检查成功退出”，不表示断言覆盖充分或所有业务都通过。

事件不改经验正文或置信度，按会话、引用、经验版本等键去重；历史 uses 不再增加，也不冒充通过次数。`/memory stats` 查看独立事件；`/memory export` 导出带范围元数据的脱敏内容。

## 保存多久，忘记后会怎样

- 普通已结束会话默认以 30 天为清理门槛，活跃所有者、依赖和来源保护优先；存在有效 Memory 引用或仍保留的验证事件时，源会话不能提前清理。实际清理依然由程序触发，不是定时到点删除。
- 明确用户偏好不强制短 TTL，可修改或忘记；未明确的新版用户/反馈候选有默认 7 天窗口，episodic 默认有效期 7 天。普通低重要度经验仍按留存规则衰减。valid_until 可显式指定，过期立即退出自动使用，物理清理另有宽限；locked 保留。
- 事件默认保留 90 天，由 `RUOCUN_MEMORY_EVENT_DAYS` 调整；统计带观察窗口，不能当无限期累计成绩。忘记标记不按该窗口清理，避免旧证据复活。
- `/memory delete project/<name>` 或 MemoryWrite delete 先核对当前版本，再写忘记标记、删除笔记、派生归并记录及关联事件/可识别备份；范围不唯一时拒绝猜测。来源引用的摘要也参与标记，同一旧证据改名或改写仍不能重新发布。共享同一证据的候选可能被一起隔离，这是保守的遗忘边界。
- `remember_again` 要引用当前用户明确要求才能恢复；它不是模型自行撤销忘记的开关。
- 下一安全边界刷新启动记忆、移除旧召回补充并遮蔽模型可见的旧 MemoryRead 正文，工具调用与回包仍配对。专门的 prefix 改写为遮蔽结果记录 prune 来源，原始回执保留在归档，不伪造一次新执行。
- 忘记长期记忆不等于删除原始聊天或保证语义级安全擦除。原始会话有自己的生命周期；直接手工改笔记或事件文件也不在工具回执核验保证内。

来源保护的代价是磁盘占用：不能同时承诺“原文固定 30 天强删”和“经验永远能查到原始证据”。当前选择保留仍被引用的来源，忘记或清理经验后再释放引用。

旧格式仍可解析，保留 schemaVersion=1，不因缺新元数据就冒充已验证或直接套用新版候选期限。旧全局推断及旧 knowledge 归属需要明确复核；旧子代理 memory.md 不自动导入。

旧子目录或 worktree 的私有项目库也不会自动搬到公共根，迁移前应导出、复核再导入。证据引用能定位来源会话，当前 ArchiveRead 仍限于所绑定会话/执行范围；跨会话查原文需进入来源会话或离线审计，不声称已经实现全局原文搜索。

## 怎样验证记忆有没有用

入口：`tools/eval_memory.py`。每例固定 40 位 Git 提交，独立克隆与独立状态根；按同一模型、回合预算、输出预算，分别运行 memory off/on。偶数/奇数重复交替先后次序。关闭组不注入种子记忆，也移除内置 Memory 工具；开启组使用冻结种子。

当前 Runtime 根据原任务重新决策执行，保存新的会话记录、runner 回执、受限 diff 及显式指定的文件产物。外部 verifier 检查最终状态，运行前后核对可识别验收脚本文件指纹；不读助手的“成功”措辞作为判定，也不注入历史成功回包。历史 Trace 可作为 source_trace 留摘要关联。

scorecard 分别报告全部启动/有效试验通过率、环境错误、超时、耗时与已知用量；Runtime 明确报告的异常、结果未知、上下文终止和取消单列状态，不冒充通过。缺用量保持 null。独立人工标签按 trial_id 导入后才计算一致率，并报告标签覆盖、正负类数量；没标签就是未知。

示例 manifest（替换路径、提交和有权限使用的模型；不得把凭据填进文件）：

```json
{
  "model": "填入当前可用且固定的模型ID",
  "runner": ["python", "-m", "ruocun", "--config", "C:/private/account.json"],
  "max_turns": 40,
  "max_output_tokens": 4096,
  "repeats": 3,
  "cases": [{
    "id": "expired-captcha",
    "repository": "C:/projects/login-demo",
    "commit": "替换为40位小写Git提交SHA",
    "prompt": "修复过期验证码仍能登录的问题，并验证实际登录入口。",
    "timeout_seconds": 300,
    "memories": [{"scope": "project", "file": "fixtures/captcha-memory.md"}],
    "verifiers": [["python", "{case_dir}/verifiers/check_login.py", "{workspace}"]],
    "artifacts": ["src/login.py"]
  }]
}
```

```sh
PYTHONPATH=src python tools/eval_memory.py cases.json --output results/memory-ab
# 可选：--human-labels human-labels.json；内容例如 {"0":"failed","1":"passed"}
```

验收器要覆盖真实需求和保留功能，放在 Agent 工作区之外；不能只让 Agent 自改测试后自报通过。运行工具需要对应 Windows Runtime 与账户；本次没有启动真实付费模型，也没有取得业务效果提升百分比。

## 设计参考，哪些是自己的工程取舍

- [Claude Code Memory](https://code.claude.com/docs/en/memory)：参考按仓库组织记忆、worktree 共享、索引与主题笔记按需读取、规则与自动经验分开。没有声称复制其完整内部实现。
- [Codex 本地记忆](https://learn.chatgpt.com/docs/customization/memories)与[开源管线](https://github.com/openai/codex/blob/main/codex-rs/memories/README.md)：参考按会话提炼、统一整理、后台作业协调、来源材料与整理结果分层。运行时仍复用若存原有反思检查点和发布边界；不是照搬其目录或参数。
- [Anthropic Agent 评测](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)：参考隔离环境、最终产物验收、优先确定性检查与独立人工校准。
- 针对若存实际发现的问题设计了统一过滤、项目身份、双版本检查、多文件证据、独立事件统计、来源会话保护及忘记传播；这些是本项目的工程实现，不能说成 Claude/Codex 官方都采用的具体方案。

面试重点不是“用了谁的 Memory”，而是能解释：为什么这样分范围，哪种证据允许发布，什么时候经验会失效，删除如何传播，以及怎样证明它实际改善了任务结果。

## 本次验证边界

临时 macOS arm64 Python 3.11.18，新增 26 个测试函数覆盖生命周期与对照评测。POSIX 测试只替换 Windows 私密文件发布层，其余筛选、版本、锁、事件、证据与评测逻辑实际运行；SQLite 归档用内存数据库验证，A/B runner 是明确标记 synthetic 的确定性夹具。

本次选定回归集结果：157 passed、5 skipped、2 deselected。5 项平台跳过和 2 项显式未运行项涉及 Windows 原生文件发布/GC；不是已通过的检查。改动相关 Ruff 检查通过，33 个源码文件的严格 mypy 检查通过（依赖使用 follow-imports=silent），git diff --check 通过。

核心复现命令（Python 3.11，需 pytest）：

```sh
PYTHONPATH=src python -m pytest -q tests/test_memory_lifecycle_v2.py tests/test_memory_evaluation.py tests/test_controlled_learning_runtime.py tests/test_archive_query.py
```

Windows ACL、原生持久化/恢复和真实模型端到端效果仍需目标平台验收。合成试验结果不写成项目实际成功率，测试函数数也不当作真实回放案例数。
