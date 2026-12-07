# 规则、模式与实际工具审批

Type: task

Status: awaiting-user

Assignee: codex/tool-permissions-approval

Blocked by: none

[规格及验收表](../spec.md)。本票负责四层裁决、分类器原因与故障、动作规则、MCP、Plan 和子代理。项目免审批规则认可由配置任务覆盖。

## 实施与自动证据

- 用户可通过 `/permissions add deny Action(git.push)` 禁止专用工具和能够静态识别的 Shell 推送。工具规则 `PushBranch` 只绑定专用工具。动作 ask 优先于现有 allow。动作 allow 在 Shell 仅覆盖单个、识别为常规 Git 程序的普通推送；复合命令和改变 Git 执行配置的选项另行审批。
- Auto 的第二阶段明确拒绝随当前工具结果返回，后续任务操作可继续。服务超时、未配置、无法完成判断时，交互用户可单次接手；无人值守收到原因。分类器保留已接纳的用户原文和本次具体参数。真实 stdio MCP 合成服务分别变更服务、工具、参数，四个调用只有获准的第一个进入服务。在审批期间重新连接的工具必须按新定义重审。
- 空闲交互会话的 `/mode` 菜单、Shift+Tab、Deck 和 `/plan` 均可进入规划。ExitPlanMode 的批准选项标出将恢复的模式；直接以 Plan 启动时返回 Auto。子代理继承父权限，可收窄为 Default、Auto 或 Plan。角色、当前父模式、派发上限和父 deny 共同约束运行中的子代理。Plan 和子代理不能通过写 Config 扩大自身权限。
- 注册工具及会话入口的红绿用例见 [权限模式回归](../../../tests/test_tool_permission_modes.py)。集中回归覆盖上述场景、旧权限运行时、分类器、MCP 子代理、Deck、审计、Shell 计划和主工具循环。Windows 合成 HOME/配置/临时目录，显式 worktree src 和 Git 程序目录，由 `tools/run.py` 执行。最终 `approval-delivery-final` 得到 **121 passed, 3 deselected**。筛出的三个用例标有 `native_mxc`，本票没有用此结果认定系统隔离有效。Ruff 通过，7 个权限及子代理源文件的定向严格 mypy 通过。没有请求真实模型或推送到远端。
- Windows Terminal 中的按钮、切换手感与真实模型判断质量留待体验验收；本票对按钮的验证来自真实 ExitPlanMode 工具和受控交互输入。

用户体验验收：pending。
