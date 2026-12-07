# 平台沙箱策略与网络能力

Type: task

Status: awaiting-user

负责人：`codex/tool-permissions-backends`，起点 `d7654abf`。从真实子进程观察文件读写、启动目录和连接结果。

Blocked by: none

[规格及验收表](../spec.md)。项目根与启动目录、平台额外目录、凭据和私有回环。

## 实施与证据

- `ShellExecutionPlan` 固定项目根、实际 cwd、已批准的额外目录和私有回环选择。MXC、Seatbelt 和 Bubblewrap 使用项目根及已批准目录构建写策略，扫描每个写根的原有凭据和生效规则。WSL2 使用 `/workspace` 与按请求顺序排列的 `/grants/N`。
- 同次运行私有 TCP 通过 Bubblewrap 独立网络命名空间提供。普通模式额外限制创建套接字；显式私有回环只允许 IPv4/IPv6。MXC 和 Seatbelt 对显式私有回环在启动前返回各自的能力限制。
- 新的真实子进程用例首先在两个 Windows 入口因缺少项目根字段而失败。修复后证实二者从 `server` 写同级 `client` 及唯一获批的区外目录成功。凭据与自定义规则保持隐藏且不可写，未获批的相邻目录保持原样。新增默认 TCP 用例揭示 WSL2 仍可连接本次服务，安装继承型网络过滤器后，新用例通过。
- Windows 11 + 固定 MXC 1.1.0，以及 Windows 显式 WSL2 + Ubuntu 24.04 + 固定 Bubblewrap 上运行 `tests/test_shell_backend_boundaries.py`，共 9 项通过。MXC 拒绝访问测试前已实际连通的宿主回环和非回环 IPv4 监听。WSL2 显式私有回环仅连接同次运行服务，拒绝宿主回环、另一沙箱服务、宿主非回环受控端点。两条路线分别用真实子进程持续写获批目录，取消后文件大小停止增长。
- 另从该 WSL2 内核以普通用户、只读系统工具链和固定 Bubblewrap 启动 Linux 原生适配器。Python 3.12.3 实测 4 项通过，2 个仅适用其他平台的用例跳过。该结果与 Windows 发起 WSL2 的入口分开记录。Windows 既有范围回归加本票为 47 项通过，1 个依赖任务 03 接入的新工具参数用例留待集成回归。所改平台源码通过 Ruff 与 mypy。
- macOS Seatbelt 已接入额外目录、规则遮蔽和私有回环拒绝，并将真实子进程用例接入原生 macOS/Ubuntu CI。当前宿主没有 macOS 系统，本地没有原生 Seatbelt 执行结果。原生边界 CI 遇后端缺失会报错。

用户体验验收：pending。

## macOS 原生复验

- 首轮 [macOS CI](https://github.com/hmmgotit/RuoCun/actions/runs/47795739440/job/146548921699) 的系统 Shell 冒烟通过，边界组为 1 passed、3 failed、2 skipped。文件与网络用例在工作负载内执行前即遇到 `/usr/bin/python3` 的 Xcode 选择器读取被拒。持续写入用例未观察到第三次写入。
- 分支 `codex/tool-permissions-macos` 改用系统 Shell 验证工作区、导出和子进程取消。TCP 程序由宿主编译，在宿主及 Seatbelt 下使用相同二进制。宿主先证明同次运行可以收发连接且可以连接外部的测试监听；沙箱必须由相应套接字系统调用返回 EPERM 或 EACCES。编译、启动、计时或一般连接失败均导致该用例失败。
- 本地合成环境实测 Windows 发起 WSL2 的两个共用 Shell 工作负载，2 passed，项目固定版本 Ruff 通过。原生 macOS 结果以接续 CI 为准。
- [第二轮 macOS CI](https://github.com/hmmgotit/RuoCun/actions/runs/47796886721/job/146552778519) 实测 3 passed、1 failed、2 skipped。写入、网络以及私有回环启动拒绝通过。取消组成功发出第一次 SIGKILL 并回收父进程，随后向同一组第二次发信号时收到 EPERM。前台 POSIX 监管现统一在退出循环时发一次组信号，然后等待子进程及输出管道关闭，保留组信号本身的错误检查。

### 原生 POSIX 前台标准输出文件

Linux Bubblewrap 与 macOS Seatbelt 内的固定启动程序使用冻结的父目录身份，独占创建用户指定的新文件，再将标准输出交给生成器。后端确认用户程序尚未启动并复核宿主创建条件后，可按当前权限模式单独审批一次宿主请求。明确关闭会话沙箱时，前台命令可以将标准输出写入经校验的新文件。Windows 显式 WSL2 请求继续拒绝这项跨路径语义的参数。

本地 Ubuntu 24.04 WSL2 的 Linux 内核以普通 UID 1000 运行原生 Bubblewrap，合成 HOME 和临时区中的 `tests/test_posix_shell_output.py` 六项通过。覆盖已注册 Bash 导出、拒绝前启动标记不存在、普通程序返回非零及其 stderr、已有目标、链接、父目录替换和受保护路径。macOS 实机结果以相同用例的公开 CI 为准。

### macOS 临时目录授权的收回

额外目录、显式时限、前台输出文件和 Monitor 使用 Seatbelt 系统调用限制，将整个授权进程树保留在本次独立进程组中。固定的启动检查只对同组子进程重申原有组号，检查通过后才执行用户程序。在这些调用中，依赖原生 `posix_spawn` 的工具会遇到权限拒绝；普通项目命令可继续使用它。系统不支持此约束时拒绝启动受影响的调用。[Chromium 的 Seatbelt 策略语法](https://chromium.googlesource.com/chromium/src/sandbox/+/4d9db17ade30297bd91c98dbd594eb007c68d342/mac/README.md) · [XNU 的进程启动属性实现](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_exec.c)

监管者保留组长的可等待身份直至本组结束。它只对本组发信号，通过内核进程组清单核验退出。查询失败时，受管工具报告回收未确认，任务保留目录租约的失败状态。[XNU 进程组清单](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/proc_info.c)

集成提交 `81043b06` 的 macOS 实机使用 Python 3.11.9，目录和网络边界及标准输出测试 11 passed、2 skipped。系统 Shell 从项目子目录写入同级项目和一个获批目录成功；取消后同组写入停止。固定的无副作用子程序经原生 spawn 在普通沙箱内成功，在临时授权沙箱内收到权限拒绝。该轮 Ubuntu 原生任务亦通过。人工体验待验。[macOS CI](https://github.com/hmmgotit/RuoCun/actions/runs/47802000475/job/146570156053) · [Ubuntu CI](https://github.com/hmmgotit/RuoCun/actions/runs/47802000475/job/146570156108)

Windows 原生 MXC 已将所有预检纳入调用方的取消和时限。原生命令尚未启动就超时时，持久化 runner 和 Bash 工具都报告本次超时。两项回归先红后绿，合成环境测试组 20 passed、9 skipped（本次环境未配置 Git 和 WSL）。补充的回收失败及策略选择回归 4 passed。七个修改的产品模块通过严格 mypy，产品与测试改动通过项目固定版本 Ruff。

交付提交 `eb1446d0` 在 macOS Seatbelt 实机为 16 passed、2 skipped，Ubuntu Bubblewrap 实机为 15 passed、3 skipped，跳过项对应其他平台的能力检查。两端均经过注册 Bash 和权限运行时，检查单独审批并成功导出、拒绝后零次启动、重复使用凭据失败以及下一条命令受沙箱约束。[macOS 任务](https://github.com/hmmgotit/RuoCun/actions/runs/47804602109/job/146579156874) · [Ubuntu 任务](https://github.com/hmmgotit/RuoCun/actions/runs/47804602109/job/146579156915)
