"""一次原生输出拒绝只能为原任务的同一条前台命令产生一次新的审批请求。"""
from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..platform.sandbox_policy import canonical
from ..platform.shell_lifetime import ShellTaskLifetime
from ..platform.shell_plan import ShellExecutionPlan, supportsShellOutput
from ..tools.types import ToolRejected
from .engine import credentialFile


def outputTarget(args: dict[str, Any]) -> Path:
    value = args.get("stdoutFile")
    if (not supportsShellOutput(args.get("shell", "native")) or not isinstance(value, str) or not value or
            args.get("background") or
            args.get("additionalWriteDirectories") or args.get("privateLoopback") or
            args.get("writeScope", "once") != "once"):
        raise ToolRejected("当前 Shell 后端或请求组合不支持前台标准输出文件。")
    path = Path(value)
    invalid_windows = os.name == "nt" and (
        len(path.drive) != 2 or path.drive[1] != ":" or any(
            part.endswith((" ", ".")) or any(c in part for c in ':*?"<>|') or Path(part).is_reserved()
            for part in path.parts[1:]))
    if (invalid_windows or not path.is_absolute() or path == path.parent or ".." in path.parts
            or any(part.casefold() in {".git", ".ruocun", ".ssh", ".aws", ".gnupg", ".kube", ".azure", ".docker"}
                   for part in path.parts) or credentialFile(path)):
        raise ToolRejected("stdoutFile 需要普通本地绝对文件路径，凭据和配置不能作输出。")
    try:
        if (os.path.normcase(str(path)) != canonical(path) or not path.parent.is_dir()
                or os.path.lexists(path)):
            raise ValueError
    except (OSError, ValueError) as error:
        raise ToolRejected("stdoutFile 必须是现有普通目录下的新文件；原命令未启动。") from error
    return path


@dataclass(frozen=True)
class HostRequest:
    task: ShellTaskLifetime
    plan: ShellExecutionPlan
    args: str
    parent: tuple[int, int]


def _arguments(args: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in args.items() if k != "hostRetry"}, sort_keys=True, ensure_ascii=False)


class HostRetry:
    def __init__(self, task: Callable[[], ShellTaskLifetime],
                 allowed: Callable[[ShellExecutionPlan, Path], bool],
                 policy: Callable[[], str]) -> None:
        self._task, self._allowed, self._policy = task, allowed, policy
        self._requests: dict[str, HostRequest] = {}
        self._grants: dict[str, tuple[HostRequest, str]] = {}

    def clear(self) -> None:
        self._requests.clear()
        self._grants.clear()

    def _current(self, request: HostRequest, args: dict[str, Any], plan: ShellExecutionPlan) -> bool:
        if (request.task is not self._task() or request.task.closed or request.plan != plan
                or request.args != _arguments(args)):
            return False
        try:
            path = outputTarget(args)
            parent = path.parent.stat()
            return request.parent == (parent.st_dev, parent.st_ino) and self._allowed(plan, path)
        except (OSError, ValueError):
            return False

    def record(self, args: dict[str, Any], plan: ShellExecutionPlan, task: ShellTaskLifetime,
               parent: tuple[int, int]) -> str | None:
        request = HostRequest(task, plan, _arguments(args), parent)
        if not self._current(request, args, plan):
            return None
        if len(self._requests) >= 32:
            self._requests.pop(next(iter(self._requests)))
        token = secrets.token_hex(16)
        self._requests[token] = request
        return token

    def take(self, args: dict[str, Any], plan: ShellExecutionPlan) -> HostRequest | None:
        token = args.get("hostRetry")
        request = self._requests.pop(token, None) if isinstance(token, str) else None
        return request if request and self._current(request, args, plan) else None

    def grant(self, token: str, request: HostRequest, policy: str) -> None:
        if len(self._grants) >= 32:
            self._grants.pop(next(iter(self._grants)))
        self._grants[token] = (request, policy)

    def consume(self, args: dict[str, Any], plan: ShellExecutionPlan) -> HostRequest:
        approved = self._grants.pop(args["hostRetry"], None)
        if (not approved or approved[1] != self._policy()
                or not self._current(approved[0], args, plan)):
            raise ToolRejected("宿主重试凭据已使用、上下文已改变或尚未获得本次审批。")
        return approved[0]
