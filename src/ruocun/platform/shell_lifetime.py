"""让任务结束等待借用其目录授权的进程树真正退出。"""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable


class ShellLease(threading.Event):
    def __init__(self, owner: ShellTaskLifetime, parent: threading.Event) -> None:
        super().__init__()
        self.owner = owner
        self.parent = parent
        self.done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.transferred = False
        self.revoked = False
        self._stop: Callable[[], Awaitable[None]] | None = None
        self._reaper: asyncio.Task[None] | None = None

    def is_set(self) -> bool:
        return super().is_set() or self.parent.is_set()

    def revoke(self) -> None:
        self.revoked = True
        self.set()
        if self._stop is not None and self._reaper is None and not self.done.done():
            self._reaper = asyncio.create_task(self._reap(self._stop))

    async def _reap(self, stop: Callable[[], Awaitable[None]]) -> None:
        try:
            await stop()
        except Exception as error:
            self.fail(error)

    def transfer(self, stop: Callable[[], Awaitable[None]] | None = None) -> None:
        self.transferred = True
        self._stop = stop
        if super().is_set():
            self.revoke()

    def fail(self, error: Exception) -> None:
        if not self.done.done():
            self.done.set_exception(error)
            # The owner retains this lease so even a later revoke observes the failed stop.
            self.done.exception()

    def finish(self) -> None:
        if self.done.done() and self.done.exception() is not None:
            # A verified terminal receipt supersedes an earlier failed attempt to confirm exit.
            self.done = asyncio.get_running_loop().create_future()
        if not self.done.done():
            self.done.set_result(None)
        self.owner.leases.discard(self)


class ShellTaskLifetime:
    def __init__(self) -> None:
        self.closed = False
        self.leases: set[ShellLease] = set()

    def acquire(self, parent: threading.Event) -> ShellLease:
        if self.closed:
            raise ValueError("原任务已结束，目录授权已撤销。")
        lease = ShellLease(self, parent)
        self.leases.add(lease)
        return lease

    def revoke(self) -> tuple[asyncio.Future[None], ...]:
        self.closed = True
        leases = tuple(self.leases)
        for lease in leases:
            lease.revoke()
        return tuple(lease.done for lease in leases)
