"""Operator-owned grants for Hook processes; project configuration cannot grant itself execution."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..platform.sandbox import sandboxExecutionPlan
from ..platform.shell_plan import ShellExecutionPlan, buildShellPlan

if TYPE_CHECKING:
    from .hooks import HookSpec, RunCtx


class HookNotAuthorized(ValueError):
    """The Hook process was not started."""


def specDigest(spec: HookSpec, workspace: Path) -> str:
    payload = {"workspace": str(workspace.resolve()), "spec": asdict(spec)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                                     allow_nan=False).encode()).hexdigest()


def _private_file(path: Path, workspace: Path) -> None:
    if path.is_symlink() or path.resolve().is_relative_to(workspace.resolve()):
        raise HookNotAuthorized("Hook 批准清单必须是工作区外的普通文件，不能使用符号链接。")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise HookNotAuthorized("Hook 批准清单不是普通文件。")
    if os.name != "nt":
        if info.st_uid != getattr(os, "getuid")() or info.st_mode & 0o022:
            raise HookNotAuthorized("Hook 批准清单必须由当前用户拥有且不可被组／其他用户写入。")
        for parent in path.resolve().parents:
            mode = parent.stat().st_mode
            if mode & 0o022 and not mode & stat.S_ISVTX:
                raise HookNotAuthorized("Hook 批准清单的父目录可被其他用户改写。")


def _hash_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise HookNotAuthorized("Hook 绑定资源必须是普通文件，不能使用符号链接。")
    return hashlib.sha256(path.read_bytes()).hexdigest()


_ENV_BASE = {"HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
_ENV_DENY = {"PATH", "COMSPEC", "SHELL", "ENV", "BASH_ENV", "PYTHONPATH", "PYTHONHOME", "NODE_OPTIONS"}


def _allow_env(name: str) -> bool:
    return (name.isascii() and name.replace("_", "").isalnum() and not name[0].isdigit()
            and name.upper() not in _ENV_DENY
            and not name.upper().startswith(("LD_", "DYLD_", "RUOCUN_", "CLAUDE_")))


@dataclass(frozen=True)
class HookExecutionPolicy:
    file: Path

    def _read(self, workspace: Path) -> dict[str, Any]:
        try:
            _private_file(self.file, workspace)
            raw = json.loads(self.file.read_text("utf-8"))
            if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("grants"), dict):
                raise ValueError("invalid grant catalog")
            return raw
        except (OSError, ValueError) as error:
            raise HookNotAuthorized(f"Hook 批准清单不可用，命令未启动：{error}") from error

    def validate_required(self, specs: Sequence[HookSpec], workspace: Path) -> None:
        """A project edit cannot delete/downgrade an operator-approved mandatory check."""
        if not self.file.exists() and not self.file.is_symlink():
            return
        raw = self._read(workspace)
        present = {specDigest(spec, workspace) for spec in specs}
        for digest, grant in raw["grants"].items():
            if (isinstance(grant, dict) and grant.get("workspace") == str(workspace.resolve())
                    and isinstance(grant.get("spec"), dict) and grant["spec"].get("required") is True
                    and digest not in present):
                raise HookNotAuthorized("已批准的强制 Hook 在当前配置中缺失或变化；请由操作者核实并更新批准清单。")

    def fingerprint(self, specs: Sequence[HookSpec], workspace: Path, values: Mapping[str, str]) -> str:
        try:
            raw = self._read(workspace)
            grants = [raw["grants"].get(specDigest(spec, workspace)) for spec in specs]
            names = set(_ENV_BASE) | {"RUOCUN_MXC_EXEC"}
            for grant in grants:
                if isinstance(grant, dict) and isinstance(grant.get("envAllow"), list):
                    names.update(name for name in grant["envAllow"] if isinstance(name, str))
            snapshot: Any = {"grants": grants, "environment": {k: v for k, v in values.items() if k in names}}
        except HookNotAuthorized as error:
            snapshot = {"unavailable": str(error)}
        return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=True).encode()).hexdigest()

    def prepare(self, spec: HookSpec, ctx: RunCtx, values: Mapping[str, str]) -> ShellExecutionPlan:
        workspace = Path(ctx.cwd).resolve()
        raw = self._read(workspace)  # Re-read for revocation; never accept a project-provided allow flag.
        grant = raw["grants"].get(specDigest(spec, workspace))
        if not isinstance(grant, dict):
            raise HookNotAuthorized("Hook 配置／工作区未获独立批准，命令未启动。")
        resources = grant.get("resources")
        allow_env = grant.get("envAllow", [])
        if (not isinstance(resources, dict) or not resources or len(resources) > 64
                or not isinstance(allow_env, list) or not all(isinstance(n, str) and n and _allow_env(n) for n in allow_env)
                or type(grant.get("sandbox")) is not bool or type(grant.get("noNetwork")) is not bool):
            raise HookNotAuthorized("Hook 批准项缺少有效的资源版本或执行边界。")
        for name, digest in resources.items():
            if not isinstance(name, str) or not Path(name).is_absolute() or not isinstance(digest, str):
                raise HookNotAuthorized("Hook 资源清单无效。")
            try:
                matches = _hash_file(Path(name)) == digest
            except OSError as error:
                raise HookNotAuthorized("Hook 绑定资源不可读，命令未启动。") from error
            if not matches:
                raise HookNotAuthorized("Hook 脚本／验收资源版本已变化，需要重新批准，命令未启动。")
        # Do not inherit API credentials, shell startup injection, or a project-modified PATH.
        env = {key: value for key, value in values.items() if key.upper() in _ENV_BASE or key in allow_env}
        if os.name == "nt":
            system = values.get("SYSTEMROOT", values.get("SystemRoot", r"C:\Windows"))
            env.update(SYSTEMROOT=system, COMSPEC=str(Path(system) / "System32/cmd.exe"),
                       PATH=os.pathsep.join((str(Path(system) / "System32"), system)))
        else:
            env["PATH"] = "/usr/bin:/bin"
        env.update(RUOCUN_HOOK_EVENT=spec.event, CLAUDE_PROJECT_DIR=str(workspace))
        if ctx.tool_name:
            env["RUOCUN_TOOL_NAME"] = ctx.tool_name
        if spec.plugin_root:
            env.update(CLAUDE_PLUGIN_ROOT=spec.plugin_root, RUOCUN_PLUGIN_ROOT=spec.plugin_root)
        if grant["sandbox"]:
            env.update(RUOCUN_SANDBOX="1", RUOCUN_SANDBOX_NO_NET="1" if grant["noNetwork"] else "0")
        elif grant["noNetwork"]:
            raise HookNotAuthorized("禁网要求依赖系统沙箱，不能在关闭沙箱时承诺禁网。")
        plan = buildShellPlan(spec.command or "", str(workspace), analyze=False, environ=env)
        if os.name == "nt" and grant["sandbox"]:
            from ..platform.sandbox_policy import createSandboxPolicy
            bounds = createSandboxPolicy(workspace, {**env, **({"RUOCUN_MXC_EXEC": values["RUOCUN_MXC_EXEC"]}
                                                            if values.get("RUOCUN_MXC_EXEC") else {})})
            assert bounds is not None
            plan = replace(plan, sandbox=replace(bounds, protectedRoots=(*bounds.protectedRoots,
                                                                         str(self.file.parent.resolve()))))
        plan = replace(plan, workspaceRoot=str(workspace),
                       protectedSettings=(str(self.file.parent.resolve()),))
        if not grant["sandbox"]:
            return plan
        wrapped = sandboxExecutionPlan(plan)
        # The Shell sandbox deliberately drops inherited credentials. Restore only the
        # operator-approved names and Hook protocol fields, never HOME/PATH overrides.
        preserved = {name: value for name, value in env.items() if name in allow_env or name in {
            "RUOCUN_HOOK_EVENT", "RUOCUN_TOOL_NAME", "CLAUDE_PROJECT_DIR", "CLAUDE_PLUGIN_ROOT", "RUOCUN_PLUGIN_ROOT"}}
        return replace(wrapped, environment=tuple(sorted({**dict(wrapped.environment), **preserved}.items())))


def grantHook(
    policy: HookExecutionPolicy, spec: HookSpec, workspace: Path, resources: Sequence[Path], *,
    env_allow: Sequence[str] = (), sandbox: bool = True, no_network: bool = True,
) -> str:
    """Explicit operator action; no model tool invokes this helper automatically."""
    workspace = workspace.resolve(strict=True)
    if (not resources or len(resources) > 64 or any(not name or not _allow_env(name) for name in env_allow)
            or not sandbox and no_network):
        raise ValueError("批准需要资源版本；禁网需要沙箱；环境变量不能改变解释器或沙箱策略。")
    file = policy.file
    if file.is_symlink() or file.resolve().is_relative_to(workspace):
        raise ValueError("批准清单必须保存在 Agent 工作区外。")
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw: dict[str, Any] = policy._read(workspace) if file.exists() else {"version": 1, "grants": {}}
    key = specDigest(spec, workspace)
    raw["grants"][key] = {"resources": {str(path.absolute()): _hash_file(path.absolute()) for path in resources},
                          "envAllow": list(env_allow), "sandbox": sandbox, "noNetwork": no_network,
                          "spec": asdict(spec), "workspace": str(workspace)}
    # Exclusive temporary publication; the operator CLI must not be run concurrently.
    fd, temporary = tempfile.mkstemp(prefix=".hook-grant-", dir=file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(raw, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, file)
        _private_file(file, workspace)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return key
