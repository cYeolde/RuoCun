# Hook 执行边界与配置迁移

更新：2026-12-09。本文对应当前实现；`learning/revised/hooks.html` 保留原课程版本，学习时以 [第20章复习卡](../study/chapters/20-hooks.md) 对照差异。

## 执行顺序

启动时核对操作者批准的强制项仍存在 → 模型调用 → Pre 事件意图 → 独立批准／资源版本校验 → 在批准的边界内执行 → 参数组合及冲突检测 → 最终 schema → Post 执行准入预检 → 最终目标权限 → 工具意图／执行／结果 → Post 独立意图／执行／结果 → 继续模型。

Hook 自己运行脚本，不能继承目标工具的批准。主代理和具名子代理的 Hook 都使用 `$RUOCUN_STATE_ROOT/hook-control/grants.json`，默认状态根为 `~/.ruocun`。配置项目受信任只是允许读取配置，不等于所有 Hook 命令均获批准。

## 1. 强制检查与失败策略

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": "^Write$",
      "hooks": [{
        "type": "command",
        "command": "/absolute/python /absolute/project/check_write.py",
        "required": true,
        "timeout": 30000,
        "failurePolicy": "block"
      }]
    }]
  }
}
```

- `required:true` 固定使用 block；不能配置成 ask／continue，加载时即拒绝。可选项 `required:false` 的 failurePolicy 支持 block／ask／continue，默认 continue，以保留原有可选提醒语义。
- 超时、输出超限、普通异常退出、结构化输出错误都按失败策略记录状态、原因和是否结果未知。退出码2明确拒绝；退出码0可无输出，普通文字是提示，JSON 控制输出必须是对象并符合字段类型。
- block 停止；ask 在 Pre 要求当前用户确认；continue 显式保留失败提示。非 Pre 没有“继续执行工具前再询问”的时点，ask 会停止，而不是忽略。
- 命令超时／取消／超限可能已经产生副作用。block／ask 遇到此类未知结果保存失败收据后停止核实，不能自动重试；可选 continue 是操作者明确接受检查失败后继续的策略，仍保留未知标记，不能说旧操作没发生。
- 默认超时30000毫秒，0表示无时间限制；输出上限4 MiB。当前仅同步 command，强制但不支持的类型不能被过滤成“没有 Hook”。无效 JSON／安全配置不能悄悄消失。

Post 强制失败也会停止流程。工具成功先留存，失败的 Post 另行核实；恢复命中工具缓存后仍检查 Post 收据，不能借缓存绕过验收。SessionStart／SessionEnd／UserPromptSubmit／SubagentStart／SubagentStop 也不能忽略阻止意见。后置日志是否成功与业务验收是否通过是不同结论；Post 附加上下文目前不自动注入模型指令。

当前沿用 Runtime 的保守停止通道：HookBlocked 也由 outcome_unknown 通道停止会话，失败收据的 outcomeUnknown 字段区分“检查已知失败”和“副作用结果未知”。这不把已经保存的 Write 成功改成未知，恢复仍须分别核对两份证据。

## 2. 参数更新

推荐只改顶层字段时使用：

```json
{"hookSpecificOutput":{"inputPatch":{"path":"reports/preview.md"}}}
```

`inputPatch` 顶层合并，保留未提及字段；不做递归合并，也不把 null 当删除。`updatedInput` 保留完整替换语义，但遗漏原字段会拦截；确需删除须使用 `removeInputFields:["field"]`，最后仍经过工具 schema，必填字段不能删。

多条 Hook 顺序读取前一条产生的完整参数。两条对同一字段产生不同改动默认报冲突；若设计上允许第二条覆盖，在第二条配置 `allowInputOverride:true`，重新 inspect／批准该完整配置版本。拒绝意见立即停止后续 Hook，ask 不被后续 allow 降低。

匹配集合仍按事件开始时的上下文确定，更新参数不会重新选择整组 Hook。原值／新值、删除声明及变更来源进入事件收据；审批展示脱敏说明，主界面也通知变更。最终 schema、实际资源和权限独立检查，Hook.allow 不能覆盖明确 deny 或用户拒绝。

## 3. 独立批准、版本与沙箱

批准清单必须在项目工作区外；POSIX 要求当前用户持有，文件和非 sticky 父目录不可被其他用户写入。项目传来的 allow 标记不能替代批准。宿主文件工具将 hook-control 加入只读控制根。

批准绑定**工作区绝对路径＋完整 Hook 配置摘要＋列明资源的 SHA256**，包括 required、失败策略和覆盖开关。启动时若已经批准的强制项从配置中消失／降级，直接报错，须操作者核实后更新清单。执行和缓存 Pre 复用前检查撤销与当前资源；事件收据还绑定批准内容指纹，新资源批准不能冒用旧版本的检查结果。

操作者可在仓库根目录先检查，再明确批准。例如 POSIX Shell：

```sh
PYTHONPATH=src python tools/authorize_hooks.py --cwd /absolute/project --hooks /absolute/project/.ruocun/hooks.json inspect
PYTHONPATH=src python tools/authorize_hooks.py --cwd /absolute/project --hooks /absolute/project/.ruocun/hooks.json grant --digest REVIEWED_DIGEST --resource /absolute/project/check_write.py
```

有其他脚本、配置、验收器依赖就重复 `--resource` 全部列明。工具不会自动发现任意命令的依赖，更不会自动批准它们。清单更新按单个操作者串行执行；撤销时由操作者从 grants 中删除对应摘要。已批准强制项更新时，要一起核实旧批准的撤销。子代理 Hook 可以用对应事件配置文件 inspect／grant，配置字段与实际 HookSpec、执行工作区必须一致；隔离工作树不自动继承其他路径的批准。

默认接入现有 macOS Seatbelt／Linux bwrap／Windows MXC 包装器，并禁网。即使内置工具没有全局启用沙箱，Hook 默认仍要求沙箱；不可用就失败，不降级。Hook 工作目录固定为本次执行工作区，环境仅保留基础 OS／临时目录／语言项及固定系统 PATH；不继承任意密钥、Shell 启动注入或项目 PATH。额外变量需 `--env-allow NAME`，仍经过全局敏感环境过滤，不能改变解释器或沙箱策略。

明确需要联网可在 grant 时加 `--allow-network`。完全关闭隔离需要同时显式指定 `--unsandboxed --allow-network`；不支持关闭系统沙箱却宣称网络仍被隔离。此类批准代表操作者信任宿主执行，不承诺文件／网络隔离。`--no-hooks` 仍是操作者整体禁用入口，要求强制 Hook 的部署不应使用它。

### 边界

- 系统沙箱的写入例外含平台临时目录，不是严格“只能写项目”；macOS／Linux 现有包装器也不承诺隐藏所有宿主可读文件。精简环境不等于禁止读取磁盘上的全部秘密。
- 仅清单里列出的资源会做版本校验，检查与执行之间也不是不可变快照。高风险部署应使用工作区外的只读脚本包、固定依赖和受保护的验收器。
- 同一 OS 用户／管理员及显式批准的无隔离程序仍可改控制文件，逻辑清单不是不同系统账号之间的强安全边界。MCP／LSP 不因此获得隔离。
- 收据仍按一次事件选中的命令集合保存，不是逐条命令事务；崩溃后没有可信集合收据就保留未决，不能盲目重跑已部分执行的命令。

源码：[Hook 运行](../src/ruocun/hooks/hooks.py)、[执行批准](../src/ruocun/hooks/policy.py)、[事件收据](../src/ruocun/hooks/journal.py)、[工具派发](../src/ruocun/tools/tool_batch.py)、[操作者工具](../tools/authorize_hooks.py)、[故障测试](../tests/test_hooks_safety.py)。

## 验证记录

Python 3.11 下新增23个测试函数、33个参数化试次，全部通过。覆盖强制失败、可选策略、参数遗漏／冲突／删除、最终路径拒绝、批准撤销、资源重新批准后的旧收据拒用、已完成工具与 Post 的独立恢复；包含真实进程 stdin／环境过滤和 macOS Seatbelt 原生写入／禁网验证。测试不调用付费模型，不是33个真实任务回放案例。

连同权限、主循环、Shell 计划和子代理报告相关选定回归：**78 passed，7 skipped，5 deselected**。7项跳过为平台／运行条件门控。5项排除前已在修改前 `b7759d5` 的独立源码副本中逐项复现失败，分别为 `test_d09_tiers_trust_and_readonly_sources`、`test_source_actual_request_prefix_attributes_tool_catalog_cache_drop`、`test_named_agent_mcp_uses_child_journal_and_rebuilds_closed_owner`、`test_streaming_full_export_rejects_a_scope_that_changes_during_read`、`test_source_session_commands_switch_branch_and_continue_through_normal_entry`；涉及既有断言、Windows 专属持久运行库及当前外层网络／文件限制。本章没有修改这些既有失败，也不声称全套测试通过。

修改范围 Ruff 通过，9个涉及源码／工具文件的 mypy 检查通过。课程七道原题逐字保留，本卡与工程文档的本地链接已检查。
