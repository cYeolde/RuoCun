"""读取 Hook 配置，按事件选择并执行相应命令。

这里处理命令输入、输出和取消。journal 模块负责记录执行意图，并在结果不明时保留现场。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast

from ..config.compat import resolve_env
from ..permissions.engine import matchesIfClause
from ..permissions.secrets import redactSecrets
from ..platform.file_contract import AtomicFileError
from ..platform.process_tree import ForegroundResult, run_foreground_argv
from ..platform.sandbox import SandboxUnavailable
from ..platform.windows.durable_file import atomic_publish, local_path
from .policy import HookExecutionPolicy, HookNotAuthorized

HookDecision = Literal["allow", "ask", "deny"]
_STRENGTH: dict[HookDecision, int] = {"allow": 0, "ask": 1, "deny": 2}
_MAX_OUTPUT = 4 * 1024 * 1024
_EVENTS = {"PreToolUse", "PostToolUse", "UserPromptSubmit", "SessionStart", "SessionEnd", "SubagentStart", "SubagentStop"}


@dataclass(frozen=True)
class HookFileRef:
    path: Path
    plugin_root: str | None = None


@dataclass(frozen=True)
class HookSpec:
    event: str
    matcher: str | None = None
    if_clause: str | None = None
    type: str = "command"
    command: str | None = None
    url: str | None = None
    prompt: str | None = None
    async_: bool = False
    timeout: float | None = None
    plugin_root: str | None = None
    required: bool = False
    failure_policy: Literal["block", "ask", "continue"] = "continue"
    allow_input_override: bool = False


@dataclass(frozen=True)
class HookOutcome:
    block: bool = False
    reason: str = ""
    additional_context: str = ""
    permission_decision: HookDecision | None = None
    updated_input: dict[str, Any] | list[Any] | None = None
    input_patch: dict[str, Any] | None = None
    remove_input_fields: list[str] = field(default_factory=list)
    input_changes: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)


class HookProtocolError(ValueError):
    """Hook output cannot safely be applied."""


@dataclass(frozen=True)
class RunCtx:
    cwd: str
    tool_name: str | None = None
    args_json: str | None = None
    source: str | None = None
    payload: Any = None


def _string(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
        "utf-8", errors="backslashreplace")


def parseHookOutput(stdout: str, stderr: str, code: int) -> HookOutcome:
    if code == 2:
        return HookOutcome(block=True, reason=(stderr or stdout).strip())
    text = stdout.strip()
    if code != 0 or not text:
        return HookOutcome()
    try:
        raw = json.loads(text, parse_constant=_invalid_constant)
    except ValueError as error:
        if text.startswith(("{", "[")):
            raise HookProtocolError("Hook 返回了无法解析的结构化输出。") from error
        return HookOutcome(additional_context=text)
    if raw is None:
        return HookOutcome(additional_context=text)
    if not isinstance(raw, dict):
        raise HookProtocolError("Hook 结构化输出必须是对象。")
    nested = raw.get("hookSpecificOutput")
    if nested is not None and not isinstance(nested, dict):
        raise HookProtocolError("hookSpecificOutput 必须是对象。")
    detail = nested if isinstance(nested, dict) else {}
    context = next((value for value in (detail.get("additionalContext"), raw.get("additionalContext"),
                                        raw.get("additional_context")) if value is not None), None)
    decision = detail.get("permissionDecision")
    updated = detail.get("updatedInput")
    if updated is None:
        updated = raw.get("updatedInput")
    patch = detail.get("inputPatch", raw.get("inputPatch"))
    removed = detail.get("removeInputFields", raw.get("removeInputFields", []))
    if (updated is not None and not isinstance(updated, dict)
            or patch is not None and not isinstance(patch, dict)
            or updated is not None and patch is not None
            or not isinstance(removed, list) or not all(isinstance(name, str) for name in removed)
            or decision is not None and decision not in ("allow", "ask", "deny")
            or context is not None and not isinstance(context, str)):
        raise HookProtocolError("Hook 决定、参数更新或字段删除声明无效。")
    return HookOutcome(
        additional_context=_string(context) or "",
        permission_decision=cast(HookDecision, decision) if decision in ("allow", "ask", "deny") else None,
        updated_input=updated if isinstance(updated, (dict, list)) else None,
        input_patch=patch,
        remove_input_fields=removed,
    )


def loadHooks(refs: Sequence[HookFileRef]) -> list[HookSpec]:
    specs: list[HookSpec] = []
    for ref in refs:
        try:
            raw = json.loads(ref.path.read_text("utf-8"), parse_constant=_invalid_constant)
        except FileNotFoundError:
            continue
        if not isinstance(raw, dict):
            raise ValueError(f"Hook 配置必须是对象：{ref.path}")
        if "hooks" in raw and not isinstance(raw["hooks"], dict):
            raise ValueError("hooks 必须是事件对象。")
        events = raw["hooks"] if "hooks" in raw else raw
        for event, groups in events.items():
            if not isinstance(groups, list):
                raise ValueError("Hook 事件内容必须是数组。")
            for group in groups:
                if not isinstance(group, dict):
                    raise ValueError("Hook 分组必须是对象。")
                if "hooks" in group and not isinstance(group["hooks"], list):
                    raise ValueError("Hook 分组的 hooks 必须是数组。")
                inner = group["hooks"] if isinstance(group.get("hooks"), list) else [group]
                for entry in inner:
                    if not isinstance(entry, dict):
                        raise ValueError("Hook 条目必须是对象。")
                    timeout = entry.get("timeout")
                    kind = entry.get("type")
                    required = entry.get("required", False)
                    failure = entry.get("failurePolicy", "block" if required else "continue")
                    override = entry.get("allowInputOverride", False)
                    if (type(required) is not bool or type(override) is not bool
                            or failure not in ("block", "ask", "continue")
                            or required and failure != "block"
                            or required and event not in _EVENTS
                            or timeout is not None and (type(timeout) not in (int, float)
                                                       or not math.isfinite(timeout) or timeout < 0)):
                        raise ValueError("Hook required／failurePolicy／timeout／allowInputOverride 配置无效。")
                    specs.append(HookSpec(
                        event=event, matcher=_string(group.get("matcher")),
                        if_clause=_string(entry.get("if")) if isinstance(entry.get("if"), str) else _string(group.get("if")),
                        type="command" if kind is None else kind if isinstance(kind, str) else "unsupported",
                        command=_string(entry.get("command")), url=_string(entry.get("url")),
                        prompt=_string(entry.get("prompt")), async_=entry.get("async") is True,
                        timeout=timeout if type(timeout) in (int, float) else None, plugin_root=ref.plugin_root,
                        required=required, failure_policy=cast(Literal["block", "ask", "continue"], failure),
                        allow_input_override=override,
                    ))
    return specs


def selectHooks(
    specs: Sequence[HookSpec], event: str, *, tool_name: str | None = None,
    args_json: str | None = None, source: str | None = None,
) -> list[HookSpec]:
    selected = []
    target = source if event == "SessionStart" else tool_name
    for spec in specs:
        if spec.event != event:
            continue
        if spec.matcher:
            if not target:
                continue
            # 把 JavaScript 正则的命名分组转换为 Python 写法，并沿用 ASCII 字符类。
            pattern = re.sub(r"\(\?<([A-Za-z_]\w*)>", r"(?P<\1>", spec.matcher)
            pattern = re.sub(r"\\k<([A-Za-z_]\w*)>", r"(?P=\1)", pattern)
            try:
                if re.search(pattern, target, re.ASCII) is None:
                    continue
            except re.error as error:
                raise ValueError("Hook matcher 无效或当前正则端口不支持。") from error
        if spec.if_clause and tool_name and not matchesIfClause(spec.if_clause, tool_name, args_json or "{}"):
            continue
        selected.append(spec)
    return selected


def hooksReport(specs: Sequence[HookSpec]) -> str:
    if not specs:
        return ("未配置 hooks。可在用户目录的 ~/.ruocun/hooks.json 或项目的 .ruocun/hooks.json 注册处理程序。"
                "支持 PreToolUse、PostToolUse、UserPromptSubmit、SessionStart 和 SessionEnd。")
    rows = [f"  {s.event}{f'[{s.matcher}]' if s.matcher else ''}: {s.command if s.type == 'command' else s.type}"
            f" [required={s.required}, failure={'block' if s.required else s.failure_policy}; 独立批准后执行]"
            for s in specs]
    return redactSecrets("已配置 hooks:\n" + "\n".join(rows))


class _HookSignal(threading.Event):
    def __init__(self, parent: threading.Event, timeout: float | None) -> None:
        super().__init__()
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("Hook timeout 必须是有限非负毫秒数。")
        self.parent = parent
        self.deadline = None if timeout == 0 else time.monotonic() + (30000 if timeout is None else timeout) / 1000

    def is_set(self) -> bool:
        return (super().is_set() or self.parent.is_set()
                or self.deadline is not None and time.monotonic() >= self.deadline)


class HookRuntime:
    def __init__(
        self, specs: Sequence[HookSpec], env: Mapping[str, str], *,
        audit_dir: Path | None = None, redact: Callable[[str], str] | None = None,
        execution_policy: HookExecutionPolicy | None = None,
    ) -> None:
        self.specs = tuple(specs)
        self.env = env
        self._audit_dir = audit_dir if resolve_env("AUDIT", env) != "0" else None
        self._redact = redact if redact is not None else str
        self.execution_policy = execution_policy

    def redacted(self, value: str) -> str:
        return redactSecrets(self._redact(value))

    def matching(self, event: str, ctx: RunCtx) -> tuple[HookSpec, ...]:
        return tuple(spec for spec in selectHooks(self.specs, event, tool_name=ctx.tool_name,
                                                  args_json=ctx.args_json, source=ctx.source)
                     if spec.required or spec.type == "command" and spec.command)

    async def check_execution(self, selected: Sequence[HookSpec], ctx: RunCtx) -> None:
        if self.execution_policy is None:
            raise HookNotAuthorized("Hook 缺少独立执行批准清单，命令未启动。")
        for spec in selected:
            try:
                if spec.type != "command" or not spec.command or spec.async_:
                    raise HookNotAuthorized("当前只支持同步 command Hook。")
                await asyncio.to_thread(self.execution_policy.prepare, spec, ctx, self.env)
            except Exception as error:
                raise HookNotAuthorized(f"Hook 执行准入失败，命令未启动：{error}") from error

    async def audit(self, event: str, tool: str, args: str, status: str) -> None:
        if self._audit_dir is None:
            return
        payload = {"ts": time.time_ns() // 1_000_000, "event": event, "tool": self.redacted(tool),
                   "args": self.redacted(args)[:2048], "status": status}
        directory = self._audit_dir / "hook-audit"
        file = directory / f"{time.time_ns()}-{uuid.uuid4().hex}.json"

        def write() -> None:
            data = _json_bytes(payload) + b"\n"
            if os.name == "nt":
                atomic_publish(local_path(file), data, require_durability=False)
            else:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if directory.is_symlink() or directory.stat().st_mode & 0o077:
                    return
                fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)

        try:
            await asyncio.to_thread(write)
        except (OSError, AtomicFileError):
            pass  # Hook 的观察失败与工具执行结果分开记录，已持久化的工具收据仍可使用。

    async def _command(self, spec: HookSpec, event: str, ctx: RunCtx, signal: threading.Event) -> ForegroundResult:
        if self.execution_policy is None:
            raise HookNotAuthorized("Hook 缺少独立执行批准清单，命令未启动。")
        plan = await asyncio.to_thread(self.execution_policy.prepare, spec, ctx, self.env)
        process_signal = _HookSignal(signal, spec.timeout)
        task = asyncio.create_task(asyncio.to_thread(
            run_foreground_argv, list(plan.argv), plan.cwd, process_signal, environ=dict(plan.environment),
            commandLine=plan.commandLine, codec="utf-8", stdinData=_json_bytes(ctx.payload if ctx.payload is not None else {}),
            outputLimit=_MAX_OUTPUT,
        ))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            process_signal.set()
            await asyncio.shield(task)
            raise

    async def run(
        self, event: str, ctx: RunCtx, signal: threading.Event, *, selected: Sequence[HookSpec] | None = None,
    ) -> HookOutcome:
        reasons, contexts = [], []
        block = False
        decision: HookDecision | None = None
        updated: dict[str, Any] | list[Any] | None = None
        changes: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        touched: dict[str, Any] = {}
        current_ctx = ctx
        for spec in self.matching(event, ctx) if selected is None else selected:
            if signal.is_set():
                break
            status, error_text, force_block, uncertain = "", "", False, False
            returned = False
            try:
                if spec.type != "command" or not spec.command or spec.async_:
                    raise HookNotAuthorized("当前只支持同步 command Hook，所需 Hook 未执行。")
                result = await self._command(spec, event, current_ctx, signal)
                returned = True
                status = "cancelled" if signal.is_set() else "timeout" if result.aborted else (
                    "output-limit" if result.outputCapped else f"exit-{result.code}")
                if result.aborted or result.outputCapped:
                    uncertain = True
                    raise RuntimeError("Hook 超时／取消／输出超限，可能已有副作用，不能自动重试。")
                if result.code not in (0, 2):
                    raise RuntimeError(f"Hook 返回非成功退出码 {result.code}：{result.stderr[:1024]}")
                parsed = parseHookOutput(result.stdout, result.stderr, result.code)
                if parsed.updated_input is not None or parsed.input_patch is not None or parsed.remove_input_fields:
                    try:
                        baseline = json.loads(current_ctx.args_json or "{}", parse_constant=_invalid_constant)
                        if event != "PreToolUse" or not isinstance(baseline, dict):
                            raise HookProtocolError("只有 PreToolUse 能修改对象参数。")
                        replacement = parsed.updated_input
                        candidate = dict(replacement) if isinstance(replacement, dict) else dict(baseline)
                        candidate.update(parsed.input_patch or {})
                        for name in parsed.remove_input_fields:
                            candidate.pop(name, None)
                        missing = set(baseline) - set(candidate) - set(parsed.remove_input_fields)
                        if missing:
                            raise HookProtocolError("整参替换遗漏字段：" + ", ".join(sorted(missing)) + "；请用 inputPatch 局部修改。")
                        delta = sorted(name for name in set(baseline) | set(candidate)
                                       if name not in baseline or name not in candidate or baseline[name] != candidate[name])
                        for name in delta:
                            signature = {"present": name in candidate, "value": candidate.get(name)}
                            if name in touched and touched[name] != signature and not spec.allow_input_override:
                                raise HookProtocolError(f"多条 Hook 对字段 {name} 的改动冲突；需要显式 allowInputOverride。")
                        for name in delta:
                            touched[name] = {"present": name in candidate, "value": candidate.get(name)}
                            changes.append({"field": name, "before": baseline.get(name), "after": candidate.get(name),
                                            "removed": name not in candidate, "hook": spec.command})
                        updated = candidate
                        raw = _json_bytes(candidate).decode("utf-8")
                        payload = {**current_ctx.payload, "args": raw} if isinstance(current_ctx.payload, dict) else current_ctx.payload
                        current_ctx = replace(current_ctx, args_json=raw, payload=payload)
                    except (ValueError, TypeError) as error:
                        force_block = True
                        raise HookProtocolError(str(error)) from error
            except Exception as error:
                uncertain |= not returned and not isinstance(error, (HookNotAuthorized, SandboxUnavailable))
                force_block = force_block or isinstance(error, HookNotAuthorized)
                status = status or ("not-authorized" if force_block else "error")
                error_text = self.redacted(str(error))
                policy = "block" if spec.required or force_block else spec.failure_policy
                failures.append({"status": status, "reason": error_text, "required": spec.required,
                                 "policy": policy, "outcomeUnknown": uncertain})
                contexts.append(f"[Hook 失败/{policy}] {error_text}")
                await self.audit(event, ctx.tool_name or "", current_ctx.args_json or "", f"{status}/{policy}")
                if policy == "block":
                    block = True
                    reasons.append(error_text)
                    decision = "deny"
                    break
                if policy == "ask" and decision != "deny":
                    decision = "ask"
                continue
            await self.audit(event, ctx.tool_name or "", current_ctx.args_json or "", status)
            block |= parsed.block
            if parsed.reason:
                reasons.append(parsed.reason)
            if parsed.additional_context:
                contexts.append(parsed.additional_context)
            current = parsed.permission_decision
            if current is not None and (decision is None or _STRENGTH[current] > _STRENGTH[decision]):
                decision = current
            if parsed.block or decision == "deny":
                break
        if changes:
            contexts.append("[Hook 参数变更] " + json.dumps(changes, ensure_ascii=False, allow_nan=False))
        return HookOutcome(block, "\n".join(reasons), "\n".join(contexts), decision, updated,
                           input_changes=changes, failures=failures)
