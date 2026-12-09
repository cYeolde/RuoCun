# Shell 位置、授权和生命周期

Type: task

Status: awaiting-user

Blocked by: none

[规格及验收表](../spec.md)

入口一、二均已由规格确认。已注册 Bash、Monitor、TaskStop 和 Write 使用进程侧可观察的文件结果。Bash 的 writeScope 取 once、task 或 background，后者须显式启动后台运行。任务内的第二次请求可复用同一已批准目录，进程和运行器按任务结束信号回收，调用方等待退出后才完成该任务。向当前任务借用权限的独立 Windows runner 同时监督原控制器的进程身份。Host 和 Sandbox 的执行位置记入已签名的运行清单，历史宿主进程沿用旧退役规则。

### 自动证据

在 tools/run.py 的合成 HOME、配置和 PATH 环境下，用固定的 Microsoft MXC 1.1.0 进行 Windows 验证。Windows 原生 shell-routing-red/green 捕获宿主开关错误，timeout-red/green 捕获时限参数缺失、确认 100ms 后进程树退出且下一次调用正常。scope-red、scope-green2 先复现 server 子目录写入同工作区兄弟路径被拒，修正后目录授权与既有 Monitor 相关 20 项通过。file-root-red/green 核对内置 Write 和受管 Shell 使用相同边界。lifetime-monitor 验证一个任务级 Monitor 和另一个独立后台授权的 Monitor 同时持续写入获批目录，任务结束后仅后者继续，TaskStop 后两份文件均停止增长。detached-scope 验证 Windows Bash 后台受管进程在任务结束后写入停止，终态为 canceled。

指定的额外目录使用独立审批目标 SandboxWriteDirectory。请求记录实际命令、项目和启动目录、用途、任务、目标目录及持续范围。Default 询问用户，Auto 使用独立分类器，显式 ask 强制交给用户，全权免确认，显式 deny 和保护路径仍然有效，Plan 禁止扩写。扩大到独立后台运行时重新决定，未从原任务审批继承。人工入口仅接受当前展示的范围。持久背景运行仍依既有平台能力提供，Windows 支持 Bash 受管 runner 和 Monitor，Linux/macOS 支持 Monitor。

mode-dir-red 记录了原逐次人工路径与四模式的差异，mode-dir-green1 的六种实际注册 Bash 调用通过。host-resume 通过真实 Windows runner 和持久化会话确认，用户关闭沙箱后显式启动的后台 Bash 可重连，旧宿主执行的退役语义保留。scope-final-verified 在固定 Git 与 MXC 的合成环境中完整运行 85 项，全部通过。scope-final-lint 通过，scope-final-types 对 313 个源码文件的严格 mypy 检查通过。宽回归中 Git 专项需将固定 Git 工具路径加入合成环境白名单，补充后推送与动作规则专项均通过。

三平台策略、WSL2 以及回环验收见平台任务。用户体验验收待进行。

### Windows 单次宿主执行

注册 Bash 的原生前台生成器可用 `stdoutFile` 指定新的标准输出文件。MXC 桥用拒绝重解析的独占创建打开该文件。若被策略拒绝，若存核实原程序尚未启动、获批的父目录身份仍然匹配、宿主拥有创建权，才返回与原命令、参数、工作目录和当前任务绑定的一次性凭据。已启动的命令产生普通失败时按原结果返回。Windows 独立 runner 将预启动拒绝写入绑定执行计划摘要的签名收据。宿主运行是另一个已登记的工具调用。

真实 Windows MXC 合成验收的记录位于 `tool-permissions-qa/retry-state/raw`。试验 `retry-capture-target` 的操作系统审计只有两项无关事件，未提供目标文件拒绝，故不能用审计事件数触发重试。`retry-red` 暴露原注册工具缺少输出契约，`retry-green-1` 验证生成器在沙箱内零次启动、独立获准后在宿主启动一次并写出报告，下一条命令回到沙箱。`retry-journal` 验证真实独立 runner 为拒绝、宿主执行和随后普通命令分别保留运行记录。`retry-declined-red/green` 核对先前拒绝的目录不会经新请求获得写入权。

综合复验 retry-integration-green 共 58 项通过，涵盖四种模式、任务和参数变更、后端缺失、普通测试失败和既有目录授权。retry-batch-entry 另从实际工具批处理入口验证报告交付后原目标再次空闲时，旧凭据仍不能重放。

用户确认三种原生后端均按当前模式独立审批一次宿主请求。Linux 与 macOS 复用 Windows 的审批入口，在原生沙箱确认用户程序未启动、目标位于可写范围外、宿主仍有创建权、父目录身份与新文件名未变化后接受新请求。工具批处理用例检查 Default 向用户询问，Auto 单独同意与拒绝，全权遵守硬性约束，Plan 拒绝。每次运行记录生成器实际启动次数、报告内容和后续命令在沙箱中的文件结果。[原生验收用例](../../../tests/test_posix_shell_output.py)
