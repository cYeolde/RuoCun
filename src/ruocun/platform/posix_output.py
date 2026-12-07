"""原生 POSIX 前台导出：绑定目录身份，并在启动用户 Shell 前排他创建输出。"""
from __future__ import annotations

import os
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from .sandbox_policy import _private_name, canonical

if TYPE_CHECKING:
    from .shell_plan import ShellExecutionPlan

if sys.platform not in {"linux", "darwin"}:
    raise ImportError("此后端仅支持原生 Linux 和 macOS。")

# 仅在已启用的内核策略中运行。控制回执走原 stdout，用户进程只继承新文件。
_PYTHON = """\
import errno, os, sys
token, directory, leaf, dev, ino = sys.argv[1:6]
def stop(status):
    os.write(1, (token + status).encode("ascii"))
    sys.exit(1)
try:
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(parent)
    if (info.st_dev, info.st_ino) != (int(dev), int(ino)):
        stop("X")
    target = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
except OSError as error:
    stop("D" if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT) else "X")
control = os.dup(1)
os.dup2(target, 1)
os.close(target)
os.close(parent)
os.write(control, (token + "S").encode("ascii"))
os.close(control)
os.execv(sys.argv[6], sys.argv[6:])
"""

# 系统 Perl 的内建操作足够，无需从 @INC 或项目中加载模块。标志与 errno
# 来自运行本后端的同一系统。fchdir 使排他创建绑定在已核验的目录描述符上。
_PERL = """\
my ($token, $directory, $leaf, $dev, $ino, $dirs, $flags, $denials) = splice(@ARGV, 0, 8);
sub stop { syswrite(STDOUT, $token . $_[0]); exit 1 }
sub refused { my $code = 0+$!; stop(grep($_ == $code, split(/,/, $denials)) ? "D" : "X") }
sysopen(my $cwd, ".", $dirs) or stop("X");
sysopen(my $parent, $directory, $dirs) or refused();
my @info = stat($parent);
@info && $info[0] == $dev && $info[1] == $ino or stop("X");
chdir($parent) or stop("X");
sysopen(my $target, $leaf, $flags, 0600) or refused();
chdir($cwd) or stop("X");
close($cwd); close($parent);
open(my $control, ">&", \\*STDOUT) or stop("X");
open(STDOUT, ">&", $target) or stop("X");
close($target);
syswrite($control, $token . "S"); close($control);
exec { $ARGV[0] } @ARGV;
exit 126;
"""


def _protected(plan: ShellExecutionPlan, target: Path) -> bool:
    from .sandbox import _LINUX_TOOLCHAIN, _MAC_TOOLCHAIN
    system = _MAC_TOOLCHAIN if sys.platform == "darwin" else _LINUX_TOOLCHAIN
    return (any(_private_name(part) or part.casefold() == ".git" for part in target.parts)
            or any(target.is_relative_to(Path(root).resolve()) for root in
                   (*plan.protectedSettings, *system, "/etc", "/dev", "/proc", "/sys", "/boot",
                    "/root", "/run", "/System", "/Library", sys.prefix, sys.base_prefix)))


@contextmanager
def pinParent(plan: ShellExecutionPlan) -> Iterator[int]:
    target = Path(plan.stdoutFile or "")
    if (sys.platform not in {"linux", "darwin"} or plan.wslDistribution or not target.is_absolute()
            or str(target) != canonical(target) or target == target.parent or _protected(plan, target)):
        raise ValueError("标准输出路径或执行后端不可用。")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open("/", flags)
    try:
        for component in target.parent.parts[1:]:
            child = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        info = os.fstat(parent)
        if (info.st_dev, info.st_ino) != plan.stdoutParentIdentity or not missing(parent, target.name):
            raise ValueError("标准输出目录身份已变化或目标已存在。")
        yield parent
    finally:
        os.close(parent)


def missing(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def createOutput(parent: int, name: str) -> BinaryIO:
    return open(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600, dir_fd=parent), "wb")


def sandboxOutput(plan: ShellExecutionPlan) -> tuple[list[str], tuple[bytes, ...]]:
    import errno

    from .sandbox import sandboxExecutionPlan
    # 仅采用当前平台后端重新计算可复核的执行计划。普通 Shell、未知包装器或
    # 发生变化的目录策略都无法生成一条可信的沙箱控制回执。
    expected = ("/bin/sh", "-c", plan.command)
    if plan.argv[-3:] != expected or sandboxExecutionPlan(replace(plan, argv=expected)) != plan:
        raise ValueError("标准输出没有绑定到当前原生沙箱计划。")
    target = Path(plan.stdoutFile or "")
    assert plan.stdoutParentIdentity is not None
    token = secrets.token_hex(24)
    args = [token, str(target.parent), target.name, *map(str, plan.stdoutParentIdentity)]
    if sys.platform == "linux":
        helper = ["/usr/bin/python3", "-I", "-S", "-c", _PYTHON, *args]
    else:
        denied = ",".join(map(str, (errno.EACCES, errno.EPERM, errno.EROFS, errno.ENOENT)))
        helper = ["/usr/bin/perl", "-f", "-e", _PERL, "--", *args,
                  str(os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW),
                  str(os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW), denied]
    markers = tuple((token + status).encode("ascii") for status in ("S", "X", "D"))
    return [*plan.argv[:-3], *helper, *expected], markers


def policyBlocked(plan: ShellExecutionPlan, parent: int) -> bool:
    target = Path(plan.stdoutFile or "")
    roots = (plan.workspaceRoot or plan.cwd, *plan.additionalWriteDirectories)
    if (any(target.is_relative_to(root) for root in roots) or _protected(plan, target)
            or os.fstatvfs(parent).f_flag & os.ST_RDONLY):
        return False
    # 即使沙箱屏蔽了父目录，也必须核实宿主实际允许创建，并复核名称、目录身份。
    with pinParent(plan):
        return os.access(target.parent, os.W_OK | os.X_OK) and missing(parent, target.name)
