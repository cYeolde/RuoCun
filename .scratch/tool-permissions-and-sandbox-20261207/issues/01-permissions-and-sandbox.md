# 实施与验收四层工具权限及跨平台 Shell 沙箱

Type: task

Status: awaiting-user

Blocked by: 02-approval.md, 03-execution.md, 04-backends.md, 05-config.md

## 规格

[若存工具权限与跨平台 Shell 沙箱规格](../spec.md)。用户已确认产品设计和两个验收入口。实施以正式 v2.4.2 为对照基线。

## 验收条件

- 通过真实工具调用验证四种模式、规则优先级、AI 拒绝与故障处理、MCP 单次授权、Plan 切换和子代理权限收窄。
- 通过原生子进程验证工作区和额外目录、授权生命周期、隔网与可选私有回环；分别记录 Linux、macOS、Windows 原生和 Windows 显式 WSL2 的可验证范围。
- 按规格验收沙箱启停、策略受阻后的单次宿主执行、后端不可用时停止 Shell，以及一致的工具时限。逐场景的预期结果以规格内验收表为准。

## 验证证据

实现位于 `codex/tool-permissions-integration`，以正式 v2.4.2 为基线。用户确认由四种模式独立处理一次宿主请求。注册工具的审批和原生子进程的文件、网络效果均已单独核验。

| 验收入口 | 已验证的行为 |
| --- | --- |
| 工具调用与会话 | Default、Auto、全权放行及 Plan，显式 deny/ask、动作规则、MCP 逐次审批、子代理权限收窄、项目规则认可及已有 Default 的迁移。[审批记录](02-approval.md) · [项目与会话](05-config.md) |
| 前台和后台命令 | 工作区与启动目录、单次和任务目录授权、独立后台授权、进程回收、调用时限和单次宿主审批。[执行记录](03-execution.md) |
| 原生沙箱 | Windows MXC、Linux Bubblewrap、macOS Seatbelt 的文件与网络边界。Windows 发起的 WSL2 路线另有实测。私有 TCP 回环适用于 Linux 和显式 WSL2。MXC 与 Seatbelt 在启动前报告能力限制。[平台记录](04-backends.md) |
| 终端 | 使用安装后的 Windows wheel，在真实 Windows Terminal 的两种窗口尺寸切换沙箱及 Plan，退出 Plan 后恢复 Default。[终端记录](05-config.md) |

Linux 和 macOS 验收运行的是源码适配器及已注册工具。可安装的 wheel 面向 Windows x64 / CPython 3.11。Auto 的允许、拒绝和服务故障使用受控模型响应，人工体验验收为 pending。

## Comments

2026-12-07：收录用户确认的设计。真实工具调用入口负责审批结果，真实沙箱子进程负责文件和网络效果。
