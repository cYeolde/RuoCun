# 一条旧经验怎样帮到新任务

> 当前项目整合说明（2026-12-09）：工程摘录／历史原文提供带授权和版本的证据；受控提炼同时冻结 Markdown 目标与所引用工程记录，再做结构化约束和后续任务复验。`verified` 工程摘录不等于 `validated` 经验；后者才能提出 Skill 候选，并经过外部三组验收后发布。引用来源撤回会阻断派生经验和 Skill 的继续采用。见[融合设计与验证范围](../study/UPSTREAM-SYNC-2026-12-09.md)。

上一次调分页接口，程序遇到空页就提前返回，但接口约定只要还有下一页游标就必须继续。下一次修类似功能时，有用的记忆能说清哪种条件会触发旧错、应该怎么做、测哪个用例才能确认修好了。若存把这类经验写成可读的项目 Markdown。

## 启动时给背景，接到任务后再挑经验

1. **加载启动记忆。** 普通 CLI 默认走 `startup`。若存按作用域、来源和预算加载启动快照。记录较多时，高价值条目进全文，其余可进短索引，模型可以用 `MemoryRead` 查详情。[启动注入](../src/ruocun/memory/inject.py#L122) · [读取工具](../src/ruocun/tools/memory_read.py#L22)
2. **选出少量旧经验。** 在交互会话显式开启受控学习后，若存按任务中的中英文词项和代码标识符匹配知识与操作经验，最多选两条，补充段总计不超过 2400 字符。启动时已加载同版全文的条目只补引用和定位，来源文件变化时提示核对。[召回与去重](../src/ruocun/memory/retrieval.py#L108) · [来源校验](../src/ruocun/memory/validate.py)
3. **回到当前代码验证。** 执行模型先核对当前接口。如果仍以游标为准，就在现有待办里加入「空页但仍有游标」的检查，并用最后一次相关修改后的工具结果确认。缺少证据时报告未验证。这是交给执行模型的核对约定，实际依据来自源码和工具结果。[旧错检查约定](../src/ruocun/memory/retrieval.py#L31)

## 好经验从哪里来

普通 CLI 的自动学习默认是 `off`。受控学习使用 `--memory-learning controlled` 显式开启，先从当前项目中的明确纠错、稳定约定和验证过的做法选候选。技术经验包含「适用条件、做法、证据」，写入之前还要核对所引用的文件版本。历史桌面启动配置曾显式开启受控学习，仍按启动参数决定 CLI 行为。选择 `--memory-strategy task` 也能为任务补充相关历史记录，自动提炼仍由学习开关控制。[CLI 默认值](../src/ruocun/agent/runtime.py#L283) · [经验提炼](../src/ruocun/agent/controlled_learning.py#L295) · [写入前校验](../src/ruocun/agent/controlled_learning.py#L426)

## 跨会话工程记忆

在目标工作区启动交互 CLI，执行 `/memory project enable`。新会话沿用本地开启状态。原生 Markdown、锁定项与兼容来源仍按既有规则读取。开启后，新任务可按原文、代码符号和当前可用的语义模型召回工程摘录。任务自动补充合计最多两条、2400 字符。批处理可读取适用的项目经验，只有显式指定当前目标才允许积累，例如 `ruocun --cwd D:/work/api --project-memory-write D:/work/api "检查导出"`。

| 要做的事 | 在交互 CLI 中输入 |
| --- | --- |
| 查看当前库与一条记录 | `/memory project status`、`/memory project list`、`/memory project show <ID>` |
| 让当前 B 读取 A 的摘录 | `/memory project link "D:/work/A"`。取消用 `unlink` |
| 把本库核实的单条记录发布给 B | `/memory project publish <ID> "D:/work/B"` |
| 更正、撤回 | `/memory project correct <ID> 新规则`、`/memory project forget <ID>`。也可直接说“请忘记工程记忆 <ID>” |
| 选定旧材料 | `/memory project backfill session <会话ID> [其他ID]` 或 `/memory project backfill range <开始UTC毫秒> <结束UTC毫秒>`，时间范围左闭右开 |
| 设置本库内容配额 | `/memory project quota <字节>`，默认 8 MiB |
| 配置、检查本地语义检索 | `/memory project vectors local "D:/models/multilingual-e5-small"`、`/memory project vectors status`、`/memory project vectors rebuild` |
| 显式使用外部向量服务 | `/memory project vectors remote <HTTPS embeddings端点> <模型> [密钥环境变量名]`。该服务会收到查询和已授权的候选摘录。用 `vectors off` 切回纯词法 |

本地 E5 需要可选依赖 `ruocun[semantic]` 和预先放在指定目录的 `tokenizer.json`、`model.onnx`。本地也支持有词数、维度文件头的文本 `.vec`。模型缺失或超时时，若存继续用原文及符号检索。开启项目无须下载权重。使用 `MemoryRead` 时，工程 ID 可精确读取，`project: 查询词` 可搜索获准的项目摘录。手动按名管理 Markdown 仍使用原入口。

更正和撤回以存储提交为界。下一次外发请求重新核对原条目、共享授权、启动片段、工具回执及压缩摘要。旧会话原文继续由会话归档管理。工作区关联只授权短摘录，原会话与工具日志仍按执行范围访问。[项目存储](../src/ruocun/memory/project_store.py) · [发送前投影](../src/ruocun/memory/project_projection.py)

## 搜索主会话历史原文

在要建立历史索引的工作区输入 `/memory project history enable`。若存从开启时刻起纳入获准、已脱敏的主会话文本，包括用户消息、可见答复、工具调用和输出、交回主会话的子代理报告。需要过去的日志时，可在开启时加 `all`，也可日后选择会话或时间段。同一段原文补录多次只纳入一次。

例如，上一次分页测试的第四条诊断是 `expected cursor=51, got 50`，可以用 `/memory project history search "expected cursor=51"` 查到日志。结果标注工作区、会话、消息、角色和字符区间，复制其中的 `hr-` 引用可继续读取附近的原文。命中只显示一部分时，也会标出实际展示区间。模型通过 `MemoryRead` 的 `mode=history` 搜索或读取引用。日常自动提示只取当前工作区的历史证据，和工程摘录共用两条、2400 字符的预算。

| 要做的事 | 在交互 CLI 中输入 |
| --- | --- |
| 查看开启状态、授权与帮助 | `/memory project history status` 或 `/memory project history help` |
| 补录历史 | `/memory project history backfill all`、`backfill session <会话ID…>` 或 `backfill range <起始UTC毫秒> <结束UTC毫秒>`。时间范围左闭右开 |
| 搜索本工作区或指定来源 | `/memory project history search <查询>` 或 `/memory project history search --source "D:/work/A" <查询>` |
| 读取命中附近的文字 | `/memory project history read <hr-引用> [上下文字符数]`。两侧默认各读取 250 字符 |
| 允许 B 主动查 A 的原文 | 在 A 输入 `/memory project history grant "D:/work/B"`。取消用 `revoke` |
| 忘记原文区间或会话 | `/memory project history forget <hr-引用>` 或 `/memory project history forget session <会话ID>` |
| 单独允许当前服务生成原文向量 | 在来源工作区先设置 `/memory project vectors remote …`，再执行 `/memory project history cloud on`。关闭用 `cloud off`，服务变更后需重新允许 |
| 补齐历史向量 | `/memory project history rebuild`。本地模型也可沿用 `/memory project vectors local` 配置 |

工程摘录的 `link` 和 `publish` 只适用于摘录。历史原文授权从来源指向读方，查找和打开已有引用都按当时的权限重新确认。更正工程规则后，主动查询可回顾带替代记录的旧讨论。忘记的区间从检索、附近原文和后续模型请求移除，原会话依然可在会话列表打开。历史文本由来源工作区的授权约束，读方的云向量开关无法扩大外发范围。无网络或模型不可用时仍可按原文及代码标识符检索。

从会话内进入受管 worktree，历史仍归该会话启动时的工作区。直接在另一个 worktree 启动若存则建立独立范围。批处理写入使用 `--project-memory-write` 显式指定当前工作区。更正一条规则后，同回合记录可主动回顾。由历史搜索产生的本地结论附带来源，源证据撤回时，这些派生内容也退出检索。模型看过跨工作区历史后的后续向量查询使用本地检索，防止将读到的原文转发给读方的向量服务。

## 工程与论文参考

| 来源 | 对照阅读 |
| --- | --- |
| Claude Code 的记忆文档 | 启动加载短索引，按需读取主题详情。[官方说明](https://code.claude.com/docs/en/memory#how-it-works) |
| ReasoningBank | 从历史经历提炼可复用策略，再按任务召回。[论文](https://arxiv.org/abs/2509.25140v2) |
| Memory Transfer Learning | 从具体编码任务中提炼可迁移的做法。[论文](https://aclanthology.org/2026.emnlp-main.2666/) |
| MUSE | 启动背景与执行时的选择性补充分工。[论文](https://arxiv.org/abs/2610.38332v1) |
| MemDev-Bench | 在随时间演进的仓库里评估历史经验的相关性与作用。[论文](https://arxiv.org/abs/2610.27524v1) |
| LCM | 用压缩后的视图续作，同时保留回查完整历史的入口。[论文](https://arxiv.org/abs/2605.04050v1) |

继续读 [第 17 章 · 经验怎样用到当前任务](learning/17-经验怎样用到当前任务.html) 和 [第 18 章 · 新经验怎样产生](learning/18-新经验怎样产生.html)。
