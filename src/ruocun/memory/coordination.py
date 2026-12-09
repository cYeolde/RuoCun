"""OS-owned locks release on process exit; lock files are never stolen by age."""

from __future__ import annotations

import importlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..platform.windows.durable_file import PrivateDirectory, ensure_private_dir
from ..tools.types import ToolRejected


@contextmanager
def memoryLease(directory: Path, name: str = ".mutation.lock", *, blocking: bool = True) -> Iterator[None]:
    ensure_private_dir(directory)
    with PrivateDirectory(directory):
        path = directory / name
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "r+b", buffering=0) as stream:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ToolRejected("记忆锁文件身份异常，未修改。")
            try:
                if os.name == "nt":
                    msvcrt = importlib.import_module("msvcrt")
                    if os.fstat(stream.fileno()).st_size == 0:
                        stream.write(b"0")
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
                else:
                    fcntl = importlib.import_module("fcntl")
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except OSError as exc:
                raise ToolRejected("记忆维护正在由另一个进程执行，请稍后重试。") from exc
            try:
                yield
            finally:
                if os.name == "nt":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

