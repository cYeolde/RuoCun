# 01 — 自动查证受管 Shell 和 Write/Edit

Type: task
Status: awaiting-user
Blocked by: none
Branch: codex/v241-crash-recovery
用户体验验收：pending

## 验收条件

- Windows 原生 runner 在写出签名终态后、更新状态镜像前被强杀，可从相同 run 取回结果，工作负载只启动一次。
- CLI 在文件写入后、保存工具结果前被强杀，恢复时可用只读核验登记目标已达成。发现不同文件版本则保留原文件，显示证据及处置选项。
- 同一前台回合只在可恢复、权限绑定一致且未取消时续跑。历史工具不重派。旧记录、结果冲突、被撤销的任务和变更后的权限不能触发自动续跑。

## 验证证据

- Windows 原生 MXC 故障注入基线上复现 `outcome-unconfirmed`，候选用相同 run 恢复。现有 n15 与 n17 回归共 12 项通过。
- 合成回环模型和独立会话验证 CLI 恢复，包括原生 Shell、正常对账、冲突、主动取消、权限变化、读取拒绝和恢复中二次崩溃。Windows 定向回归 54 项通过。
- Ruff、严格 mypy、wheel 构建、独立虚拟环境安装、`--version` 和 `pip check` 通过。
- 安装包全量 Windows 回归 718 通过、9 跳过。独立环境的 340 个产品文件与候选 wheel 逐字节一致。候选 wheel SHA-256 为 `5ab982ecba519665d65309bfaf32a543fbb69beb82d03747d3194898219620bf`。
- 真实 Windows Terminal 交互与缩放体验待验。故障注入覆盖进程退出，整机断电待独立验证。
