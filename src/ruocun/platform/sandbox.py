"""按实际平台封装受管 Shell 命令计划。

Windows 使用 MXC，macOS 使用 sandbox-exec，Linux 使用 bwrap。缺少后端或无法准备策略时拒绝启动。
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, TypedDict

from .sandbox_policy import linuxPrivateInputs, privateWorkspaceInputs

if TYPE_CHECKING:
    from .shell_plan import ShellExecutionPlan

_BINARY_DIRS = ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin")
_BYPASS_ERROR = "受管 Shell 沙箱不能整次绕过。"
_LINUX_TOOLCHAIN = (
    "/bin", "/sbin", "/lib", "/lib64", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/lib64",
    "/usr/libexec", "/usr/include", "/usr/local/bin", "/usr/local/lib", "/usr/local/include",
    "/etc/ld.so.cache", "/etc/alternatives", "/usr/share/git-core", "/usr/share/nodejs",
    "/usr/share/maven", "/usr/share/gradle", "/usr/share/locale", "/usr/share/zoneinfo",
)
_MAC_TOOLCHAIN = (
    "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec",
    "/usr/share/locale", "/usr/share/zoneinfo", "/System/Library", "/Library/Apple/System",
    "/Library/Developer/CommandLineTools", "/Applications/Xcode.app/Contents/Developer",
    "/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld",
    "/System/Cryptexes/OS/System/Library/dyld", "/private/preboot/Cryptexes/OS/System/Library/dyld",
    "/System/Volumes/Preboot/Cryptexes/OS/usr", "/opt/homebrew/bin", "/opt/homebrew/Cellar",
    "/opt/homebrew/opt", "/usr/local/bin", "/usr/local/Cellar", "/usr/local/opt",
)


class SandboxUnavailable(RuntimeError):
    """请求的操作系统沙箱无法准备，命令未启动。"""


class SpawnSpec(TypedDict):
    file: str
    args: list[str]


class SandboxError(TypedDict):
    error: str


def sandboxNoNet(environ: Mapping[str, str] | None = None) -> bool:
    """普通 Shell 的网络与宿主隔离；旧环境开关不能为命令授予网络。"""
    return True


def _binary(name: str, exists: Callable[[str], bool]) -> str | None:
    return next((f"{directory}/{name}" for directory in _BINARY_DIRS if exists(f"{directory}/{name}")), None)


def _posix_environment(environ: Mapping[str, str], temporary: str) -> dict[str, str]:
    values = {name: value for name, value in environ.items()
              if name in {"PATH", "LANG", "LC_CTYPE", "LC_ALL", "TZ"}}
    values.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    values.update(HOME=temporary, TMPDIR=temporary, XDG_CACHE_HOME=temporary,
                  PIP_CACHE_DIR=temporary + "/pip", npm_config_cache=temporary + "/npm",
                  GRADLE_USER_HOME=temporary + "/gradle", GIT_TERMINAL_PROMPT="0")
    return values


def _seatbelt_path(path: str, kind: str = "subpath") -> str:
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return f'({kind} "{escaped}")'


def _mac_temporary(cwd: str) -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        raise SandboxUnavailable("当前系统无法验证项目临时目录的所有者。")
    uid = getuid()
    root = Path(tempfile.gettempdir()).resolve() / f"ruocun-{uid}"
    project = root / hashlib.sha256(os.fsencode(cwd)).hexdigest()[:24]
    try:
        for directory in (root, project):
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
                raise SandboxUnavailable("项目临时目录的所有者或权限无法验证，命令未执行。")
    except OSError as error:
        raise SandboxUnavailable("无法准备项目临时目录，命令未执行。") from error
    return str(project)


def _seatbelt(cwd: str, private_inputs: tuple[Path, ...], temporary: str | None) -> str:
    writable = (cwd, temporary) if temporary else (cwd,)
    workspace = " ".join(_seatbelt_path(path) for path in writable)
    toolchain = " ".join(_seatbelt_path(path) for path in _MAC_TOOLCHAIN)
    parents = {str(parent) for path in (*_MAC_TOOLCHAIN, *writable) for parent in PurePosixPath(path).parents}
    ancestors = " ".join(_seatbelt_path(path, "literal") for path in sorted(parents))
    devices = " ".join(_seatbelt_path("/dev/" + name, "literal")
                       for name in ("null", "stdin", "stdout", "stderr", "dtracehelper"))
    profile = (f"(version 1) (allow default) (deny file-read*) (deny file-write*) (deny network*) "
            f"(allow file-read-metadata {ancestors}) (allow file-read* {workspace} {toolchain} "
            f'{devices} (literal "/dev/urandom") (literal "/dev/random")) (allow file-write* {workspace} {devices})')
    if private_inputs:
        patterns = " ".join(_seatbelt_path(str(path)) for path in private_inputs)
        profile += f" (deny file-read* file-write* {patterns})"
    return profile


def linuxSandboxArgs(cwd: str, command: str, environ: Mapping[str, str],
                     private_inputs: list[tuple[str, bool]]) -> list[str]:
    # 从空的挂载命名空间开始，进程表和回环接口也只属于本次运行。
    args = ["--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL"]
    for path in _LINUX_TOOLCHAIN:
        args.extend(("--ro-bind-try", path, path))
    args.extend(("--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev", "--bind", cwd, cwd,
                 "--chdir", cwd, "--clearenv"))
    for path, directory in private_inputs:
        if directory:
            args.extend(("--tmpfs", path, "--remount-ro", path))
        else:
            args.extend(("--ro-bind", "/dev/null", path))
    # 仅冻结容纳各挂载点的根文件系统，项目和 /tmp 仍由各自的可写挂载提供。
    args.extend(("--remount-ro", "/"))
    for name, value in _posix_environment(environ, "/tmp").items():
        args.extend(("--setenv", name, value))
    return [*args, "/bin/sh", "-c", command]


def sandboxSpawn(command: str, cwd: str, disableSandbox: bool = False, *,
                 environ: Mapping[str, str] | None = None, platform: str | None = None, temporary: str | None = None,
                 protectedSettings: tuple[str, ...] = (),
                 exists: Callable[[str], bool] = os.path.exists) -> SpawnSpec | SandboxError:
    """为 POSIX 沙箱组装启动参数。Windows 需要完整的原生命令计划。"""
    if disableSandbox:
        return {"error": _BYPASS_ERROR}
    current = sys.platform if platform is None else platform
    shell = ["/bin/sh", "-c", command]
    if current in ("linux", "darwin"):
        root = PurePosixPath(cwd)
        if (not root.is_absolute() or root == root.parent or ".." in root.parts or
                str(root) in {"/tmp", "/private/tmp", "/var/tmp", "/home", "/Users"} or
                len(root.parts) == 3 and root.parts[1] == "mnt" and len(root.name) == 1 or
                any(ord(char) < 32 for char in cwd)):
            return {"error": "需要明确的项目目录，不能把系统根或共享临时目录作为沙箱工作区。"}
    if current == "darwin":
        binary = _binary("sandbox-exec", exists)
        if binary is None:
            return {"error": "找不到 sandbox-exec，受管 Shell 命令未执行。"}
        private_inputs = privateWorkspaceInputs(Path(cwd)) if current == sys.platform else ()
        if any(path.is_symlink() for path in private_inputs):
            return {"error": "项目凭据入口包含符号链接，无法冻结遮蔽目标，命令未执行。"}
        private_inputs += tuple(Path(item) for item in protectedSettings)
        return {"file": binary, "args": ["-p", _seatbelt(cwd, private_inputs, temporary), *shell]}
    if current == "linux":
        geteuid = getattr(os, "geteuid", None)
        if current == sys.platform and (geteuid is None or geteuid() == 0):
            return {"error": "Linux 项目沙箱要求普通用户，不能以 root 身份启动命令。"}
        binary = _binary("bwrap", exists)
        if binary is None:
            return {"error": "找不到 bwrap(请装 bubblewrap)，受管 Shell 命令未执行。"}
        try:
            masks = linuxPrivateInputs(Path(cwd), protectedSettings) if current == sys.platform else {}
        except (ValueError, OSError) as error:
            return {"error": f"无法保护项目凭据或规则文件，命令未执行：{error}"}
        private = [(str(path), directory) for path, directory in masks.items()]
        return {"file": binary, "args": linuxSandboxArgs(cwd, command, os.environ if environ is None else environ, private)}
    if current == "win32":
        return {"error": "Windows MXC 沙箱需要原生 Shell 执行计划。"}
    return {"error": "当前平台不支持受管 Shell 沙箱，命令未执行。"}


def sandboxExecutionPlan(plan: ShellExecutionPlan, disableSandbox: bool = False) -> ShellExecutionPlan:
    """用本平台的沙箱包装已审批命令，保留计划中的原命令与工作目录。"""
    if disableSandbox:
        raise SandboxUnavailable(_BYPASS_ERROR)
    if plan.wslDistribution is not None:
        from .windows.wsl import sandboxWslPlan
        return sandboxWslPlan(plan)
    if sys.platform == "win32":
        from .sandbox_policy import canonical, createSandboxPolicy, sandboxEnvironment
        from .windows.sandbox import (
            WindowsSandboxError,
            validateWindowsSandbox,
            windowsSandboxExecutionPlan,
        )
        try:
            policy = plan.sandbox or createSandboxPolicy(plan.cwd, dict(plan.environment))
            if policy is None:
                raise SandboxUnavailable("Windows MXC 沙箱缺少执行策略，命令未执行。")
            if plan.sandbox is not None and plan.argv and plan.commandLine is None and canonical(plan.argv[0]) == policy.executable:
                validateWindowsSandbox(policy.executable)
                return plan
            environment = sandboxEnvironment(dict(plan.environment), policy)
            frozen = replace(plan, environment=tuple(sorted(environment.items())), sandbox=policy)
            return windowsSandboxExecutionPlan(
                frozen, executable=policy.executable, stateRoot=policy.stateRoot,
                writableRoots=policy.writableRoots, tempRoot=policy.tempRoot, cacheRoot=policy.cacheRoot,
                protectedRoots=policy.protectedRoots, noNet=sandboxNoNet(environment),
            )
        except (OSError, ValueError, WindowsSandboxError) as error:
            raise SandboxUnavailable(f"Windows MXC 沙箱启动准备失败，命令未执行：{error}") from error
    temporary = _mac_temporary(plan.cwd) if sys.platform == "darwin" else "/tmp"
    spec = sandboxSpawn(plan.command, plan.cwd, environ=dict(plan.environment), temporary=temporary,
                        protectedSettings=plan.protectedSettings)
    if "error" in spec:
        raise SandboxUnavailable(spec["error"])
    argv = (spec["file"], *spec["args"])
    if plan.argv == argv and plan.commandLine is None:
        return plan
    environment = _posix_environment(dict(plan.environment), temporary)
    return replace(plan, argv=argv, commandLine=None, environment=tuple(sorted(environment.items())))
