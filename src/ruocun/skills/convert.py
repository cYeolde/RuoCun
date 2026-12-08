"""Deterministic compatibility notes preserve the original skill byte-for-byte.

No model rewrites constraints, namespaces or procedures during loading. Explicit
semantic changes must become a versioned candidate and pass external acceptance.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from collections.abc import Set as AbstractSet
from pathlib import Path

from .adapt import isForeignSkill

FlashCall = Callable[[str, str], Awaitable[str]]
_ALIASES = {"read_file": "Read", "ReadFile": "Read", "write_file": "Write", "WriteFile": "Write",
            "edit_file": "Edit", "run_shell_command": "Bash", "execute_command": "Bash",
            "search_files": "Grep", "list_directory": "ListDir"}


def makeSkillAdapter(
    *, toolNames: AbstractSet[str], catalog: str, callFlash: FlashCall, userRoot: Path,
) -> Callable[[str], Awaitable[str]]:
    # Keep the constructor compatible; loading never invokes callFlash or trusts
    # the old model-generated adaptation cache.
    async def adapt(body: str) -> str:
        if not isForeignSkill(body, toolNames):
            return body
        mappings = [f"{old} → {new}" for old, new in _ALIASES.items() if old in body and new in toolNames]
        notes = ("[确定性适配 literal-map-v1]\n原始正文完整保留；以下仅说明已知工具名称对应，不改变步骤、否定或权限。\n"
                 + ("；".join(mappings) if mappings else "没有可确认的名称映射。")
                 + "\n未提供的工具不能调用；命名空间引用保留原名并核对当前目录，不自动去掉前缀。"
                 "子代理／模型切换仍须由实际工具及当前授权支持。\n\n[原始技能正文]\n")
        return notes + body
    return adapt
