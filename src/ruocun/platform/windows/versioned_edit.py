"""提交已核对的单文件改动，文件系统不支持隔离提交时保留现状。"""

from __future__ import annotations

import ctypes as C
import os
import stat
from collections.abc import Callable
from contextlib import ExitStack
from ctypes import wintypes as W
from pathlib import Path

from .durable_file import _kernel, _open_directory_pin, local_path

_INVALID_HANDLE = C.c_void_p(-1).value
_FILE_READ_ATTRIBUTES = 0x80
_GENERIC_READ_WRITE = 0xC0000000
_FILE_SHARE_READ = 0x1
_OPEN_EXISTING = 3
_OPEN_REPARSE_POINT = 0x00200000


class EditVersionChanged(ValueError):
    """待提交的文件版本或授权已变化。"""


def replaceVersionedFile(path: Path, identity: tuple[int, int], expected: bytes, replacement: bytes,
                         still_allowed: Callable[[], bool]) -> None:
    """在同一 NTFS 事务里读当前版本并写回，提交前阻止其他写入者。"""
    if os.name != "nt":
        raise OSError("此平台无法提供恢复合并的版本保护。")

    import msvcrt

    kernel = _kernel()
    try:
        ktm = C.WinDLL("ktmw32", use_last_error=True)
        create_tx, commit_tx = ktm.CreateTransaction, ktm.CommitTransaction
        open_transacted = kernel.CreateFileTransactedW
    except (AttributeError, OSError) as error:
        raise OSError("系统未提供恢复合并需要的文件事务。") from error
    create_tx.argtypes = [C.c_void_p, C.c_void_p, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.LPWSTR]
    create_tx.restype = W.HANDLE
    commit_tx.argtypes = [W.HANDLE]
    commit_tx.restype = W.BOOL
    open_transacted.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, C.c_void_p, W.DWORD, W.DWORD,
                               W.HANDLE, W.HANDLE, C.c_void_p, C.c_void_p]
    open_transacted.restype = W.HANDLE

    target = local_path(path)
    with ExitStack() as resources:
        for parent in reversed(target.parents):
            resources.callback(kernel.CloseHandle, _open_directory_pin(parent))
        # TxF 隔离落盘，普通句柄的共享限制保护事务外的编辑器写入。
        guard = kernel.CreateFileW(str(target), _FILE_READ_ATTRIBUTES, _FILE_SHARE_READ, None, _OPEN_EXISTING,
                                   _OPEN_REPARSE_POINT, None)
        if guard in (None, _INVALID_HANDLE):
            raise C.WinError(C.get_last_error())
        resources.callback(kernel.CloseHandle, guard)
        tx = create_tx(None, None, 0, 0, 0, 0, None)
        if tx in (None, _INVALID_HANDLE):
            raise C.WinError(C.get_last_error())
        # 最后一个事务句柄关闭时，未提交的文件改动由系统回滚。
        resources.callback(kernel.CloseHandle, tx)
        handle = open_transacted(str(target), _GENERIC_READ_WRITE, _FILE_SHARE_READ, None, _OPEN_EXISTING,
                                 _OPEN_REPARSE_POINT, None, tx, None, None)
        if handle in (None, _INVALID_HANDLE):
            raise C.WinError(C.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
        except OSError:
            kernel.CloseHandle(handle)
            raise
        with os.fdopen(fd, "r+b") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (info.st_dev, info.st_ino) != identity or info.st_size != len(expected)
                    or stream.read(len(expected) + 1) != expected or not still_allowed()):
                raise EditVersionChanged("文件或授权已变化，未写入恢复合并。")
            stream.seek(0)
            stream.write(replacement)
            stream.truncate()
        if not still_allowed():
            raise EditVersionChanged("授权已变化，未提交恢复合并。")
        if not commit_tx(tx):
            raise C.WinError(C.get_last_error())
