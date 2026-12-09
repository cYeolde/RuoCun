"""通过调用方提供的终端输入接口逐项询问审批。

危险操作和禁止持久化的操作只能批准一次。非交互模式下直接拒绝。
"""
import asyncio
import os
import sys
import threading
from typing import Awaitable, Callable

from .types import ApprovalDecision, ApprovalPrompt, ApprovalRequest


def makeApprovalPrompt(ask: Callable[[str], Awaitable[str]], isInteractive: bool) -> ApprovalPrompt:
    async def prompt(requests: list[ApprovalRequest]) -> dict[str, ApprovalDecision]:
        out: dict[str, ApprovalDecision] = {}
        for request in requests:
            if not isInteractive:
                out[request["id"]] = "deny"
                continue
            once_only = request.get("dangerous") or request.get("noPersist")
            if once_only:
                hint = "[y]是(仅本次) [n]否"
            else:
                hint = "[y]仅本次允许 [a]记住此授权范围 [n]拒绝"
            answer = (await ask(f"\n需要批准:{request['summary']}\n  {hint} > ")).strip().lower()
            decision: ApprovalDecision = "once" if answer == "y" else "always" if answer == "a" and not once_only else "deny"
            out[request["id"]] = decision
        return out
    return prompt


def currentTerminalApproval(render: Callable[[str], str], cancelled: Callable[[], bool]) -> ApprovalPrompt:
    terminal = asyncio.Lock()

    async def ask(question: str) -> str:
        async with terminal:
            if cancelled() or not sys.stdin.isatty():
                return ""
            print(render(question), file=sys.stderr, flush=True, end="")
            ready = threading.Event()
            answer = ""

            def read_line() -> None:
                nonlocal answer
                try:
                    # 独立描述符使一次性进程在取消时无需等待仍阻塞的控制台读取。
                    with os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as stream:
                        answer = stream.readline().decode("ascii", errors="replace")
                except (OSError, ValueError):
                    pass
                finally:
                    ready.set()

            threading.Thread(target=read_line, daemon=True, name="ruocun-approval-stdin").start()
            while not ready.is_set() and not cancelled():
                await asyncio.sleep(0.05)
            return "" if cancelled() else answer

    return makeApprovalPrompt(ask, True)
