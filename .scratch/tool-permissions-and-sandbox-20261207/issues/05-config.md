# 项目规则信任与用户入口

Type: task

Status: awaiting-user

Blocked by: none

[规格及验收表](../spec.md)。项目免审批规则的批量认可以及配置与文档。

自动证据：合成工作区下从实际 REPL 检查默认值、显式开关、会话切换、诊断和发给模型的状态，并在 Write 工具与运行时上验证子目录起步、外部单文件和项目权限批量认可。未认可前保持既有授权，接受时核验显示过的变更指纹。四个测试文件共 32 项通过（configinteractive）。用户体验验收：pending。

受信项目的已有 Default 在升级后仍生效。用户撤回一条免审规则并收紧模式时，两项变更会同时应用。[项目规则回归](../../../tests/test_project_rule_review.py)

由 `d8c8bf39` 的 wheel 全新安装后，在真实 Windows Terminal 中通过键盘处理器依次执行 `/sandbox`、`/mode default`、`/sandbox on` 和 `/plan`。窗口从 112×35 缩至 77×21 后，再用 `/plan` 恢复 Default，确认沙箱保持开启，随后关闭沙箱并退出。输入、输出都接到真实 TTY；测试使用合成配置。机器回执为 `tool-permissions-qa/terminal-final/receipt.json`。

最终安装包 `eb1446d0` 重复通过上述终端场景。缩放后继续使用同一真实终端，通过方向键读完一张长宿主审批卡，核对了命令末尾和输出文件名。按 `a` 仍等待决策，按 `y` 仅授权一次。机器回执为 `tool-permissions-qa/delivery-dialog/receipt.json`。
