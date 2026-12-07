"""Seatbelt 授权期间固定进程组，保留组长身份直到内核确认组内工作结束。"""

from __future__ import annotations

import ctypes
import os
import signal
import time

# posix_spawn 自身也能设置新会话/进程组。普通 fork/exec 仍继承本组。
GROUP_POLICY = ("(deny syscall-unix (syscall-number SYS_setsid) (syscall-number SYS_setpgid) "
                "(syscall-number SYS_posix_spawn)) (deny job-creation)")

# 只在同组子进程上重申它当前的进程组，不改变系统状态。若策略未生效，
# 在打开输出文件和启动工作负载前停止。-f 关闭 Perl 的 sitecustomize。
GROUP_CHECK = """\
my $probe = fork();
defined $probe or die "Seatbelt process group check could not start\n";
if ($probe == 0) {
    my $group = getpgrp(0);
    exit 1 if $group <= 0 || setpgrp(0, $group);
    exit ((0+$! == 1 || 0+$! == 13) ? 0 : 1);
}
waitpid($probe, 0) == $probe && $? == 0
    or die "Seatbelt could not enforce the process group policy; command was not started\n";
exec { $ARGV[0] } @ARGV;
exit 126;
"""


class _Siginfo(ctypes.Structure):
    # Darwin <sys/signal.h> siginfo_t，使用本机指针/long 宽度。
    _fields_ = [("signo", ctypes.c_int), ("error", ctypes.c_int), ("code", ctypes.c_int),
                ("pid", ctypes.c_int), ("uid", ctypes.c_uint), ("status", ctypes.c_int),
                ("address", ctypes.c_void_p), ("value", ctypes.c_void_p), ("band", ctypes.c_long),
                ("reserved", ctypes.c_ulong * 7)]


class DarwinProcessGroup:
    def __init__(self) -> None:
        system = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self._waitid = system.waitid
        self._waitid.argtypes = (ctypes.c_int, ctypes.c_uint, ctypes.POINTER(_Siginfo), ctypes.c_int)
        self._waitid.restype = ctypes.c_int
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self._listpids = libproc.proc_listpids
        self._listpids.argtypes = (ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_int), ctypes.c_int)
        self._listpids.restype = ctypes.c_int

    def leader_exited(self, pid: int) -> bool:
        # Python 3.11 在 macOS 未暴露 os.waitid。WNOWAIT 将此子进程的 PID 保留给监管者。
        info = _Siginfo()
        if self._waitid(1, pid, ctypes.byref(info), 0x01 | 0x04 | 0x20) != 0:  # P_PID, WNOHANG|WEXITED|WNOWAIT
            raise OSError(ctypes.get_errno(), "无法核实 Seatbelt 子进程的退出状态。")
        observed = int(info.pid)
        if observed not in (0, pid):
            raise RuntimeError("Seatbelt 子进程退出身份未确认。")
        return observed == pid

    def stop(self, pid: int) -> None:
        deadline = time.monotonic() + 5
        # 只需区分无人、仅组长和还有其他成员，两个 PID 的缓冲已足够。
        members = (ctypes.c_int * 2)()
        while True:
            # 若另一等待者已回收组长，waitid 将失败，此时不能再向数字组号发信号。
            exited = self.leader_exited(pid)
            try:
                getattr(os, "killpg")(pid, getattr(signal, "SIGKILL"))
            except (ProcessLookupError, PermissionError):
                # Darwin 在只剩僵尸时也可能返回 EPERM；只接受下面独立的内核查询。
                pass
            if exited:
                ctypes.set_errno(0)
                count = self._listpids(2, pid, members, ctypes.sizeof(members))  # PROC_PGRP_ONLY，按字节返回
                if count < 0 or (count == 0 and ctypes.get_errno()) or count % ctypes.sizeof(ctypes.c_int):
                    raise OSError(ctypes.get_errno(), "无法核实 Seatbelt 进程组的剩余成员。")
                if count == 0 or count == ctypes.sizeof(ctypes.c_int) and members[0] == pid:
                    return
            if time.monotonic() >= deadline:
                raise RuntimeError("Seatbelt 进程组回收未确认。")
            time.sleep(.02)
