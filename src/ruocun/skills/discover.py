"""根据会话访问的文件发现附近技能，并激活路径条件命中的候选。

prepare 先生成候选目录和提示，调用方确认提示已能随会话使用后，confirm 再写入扫描记录与激活状态。
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path

from ..tools.glob import globToRegExp
from .skills import loadSkills, skillCatalogLines
from .types import Skill


@dataclass(frozen=True, slots=True)
class DiscoveryCandidate:
    directories: tuple[Path, ...] = ()
    discovered: tuple[Skill, ...] = ()
    activated: tuple[Skill, ...] = ()
    catalog_messages: tuple[str, ...] = ()
    pending: tuple[Skill, ...] = ()
    removed: tuple[str, ...] = ()
    accessed: tuple[str, ...] = ()


def _fileKeys(skills: Iterable[Skill]) -> set[Path]:
    keys: set[Path] = set()
    for skill in skills:
        if file := skill.get("file"):
            path = Path(file)
            try:
                path = path.resolve(strict=True)
            except (OSError, RuntimeError):
                pass
            keys.add(path)
    return keys


class SkillDiscovery:
    """维护会话内待激活技能和已确认扫描的目录。"""

    def __init__(self, cwd: Path, *, disk_enabled: bool) -> None:
        self.cwd = cwd.resolve()
        self.disk_enabled = disk_enabled
        self._checked_dirs: set[Path] = set()
        self._pending: dict[str, tuple[Skill, list[re.Pattern[str]]]] = {}
        self._accessed: set[str] = set()

    def disable_disk(self) -> None:
        self.disk_enabled = False
        self._pending.clear()

    def initConditionalPool(self, skills: Iterable[Skill]) -> list[Skill]:
        self._pending.clear()
        if not self.disk_enabled:
            return list(skills)
        active = []
        for skill in skills:
            if (patterns := skill.get("paths")) and not skill.get("activated"):
                self._pending[skill["name"]] = (skill, [globToRegExp(pattern) for pattern in patterns])
            else:
                active.append(skill)
        return active

    def _scan(self, paths: tuple[str, ...], checked: set[Path]) -> tuple[tuple[Path, ...], tuple[Path, ...], list[str]]:
        found: dict[Path, Path] = {}
        relative_paths: list[str] = []
        for path in paths:
            file = Path(os.path.abspath(self.cwd / path))
            try:
                relative = file.relative_to(self.cwd)
                if not relative.parts or not file.resolve().is_relative_to(self.cwd):
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            relative_paths.append(relative.as_posix())
            parent = file.parent
            while parent != self.cwd:
                native = parent / ".ruocun" / "skills"
                if "node_modules" not in str(parent) and native not in checked and native not in found:
                    try:
                        physical = native.resolve(strict=True)
                        if physical.is_dir() and physical.is_relative_to(self.cwd):
                            found[native] = physical
                    except (OSError, RuntimeError):
                        pass  # 缺失目录仍可在后续访问时重新发现。
                parent = parent.parent
        directories = tuple(sorted(found, key=lambda item: -len(item.parts)))
        return directories, tuple(found.values()), relative_paths

    async def prepare(
        self, paths: Iterable[str], active: list[Skill], *, disabled: AbstractSet[str],
        incoming: Iterable[Skill] = (), reconcileManaged: bool = False,
    ) -> DiscoveryCandidate:
        if not self.disk_enabled:
            return DiscoveryCandidate()
        access = tuple(paths)
        # 先用状态快照做文件扫描，调用方确认候选后才更新待激活项和目录记录。
        snapshot = tuple(active)
        pending = tuple(self._pending.items())
        blocked = frozenset(name.lower() for name in disabled)
        directories, roots, relative_paths = await asyncio.to_thread(
            self._scan, access, self._checked_dirs.copy(),
        )
        known_paths = self._accessed | set(relative_paths)
        managed = tuple(incoming)
        managed_names = {skill["name"].lower() for skill in managed if skill.get("managed")}
        removed: set[str] = set()
        pool: dict[str, Skill] = {name.lower(): skill for name, (skill, _) in pending}
        replacements: list[Skill] = []
        # Reload known files into candidates only. The active list is untouched until
        # the new catalog has durably entered the conversation.
        for original in (*snapshot, *(item[0] for _, item in pending)):
            name = original["name"].lower()
            if name in blocked or original.get("managed") and reconcileManaged and name not in managed_names:
                removed.add(original["name"])
                pool.pop(name, None)
                continue
            if not original.get("file") or original.get("managed"):
                continue
            file = Path(original["file"])
            try:
                loaded = await loadSkills(file.parent, allowed_roots=(file.parent.resolve(strict=True),))
                updated = next((item for item in loaded if Path(item["file"]) == file), None)
            except (OSError, ValueError):
                updated = None
            if updated is None:
                removed.add(original["name"])
                pool.pop(name, None)
            elif updated.get("version") != original.get("version"):
                removed.add(original["name"])
                pool.pop(name, None)
                if original in snapshot and original.get("paths") == updated.get("paths"):
                    updated["activated"] = True
                replacements.append(updated)
        names = {skill["name"].lower() for skill in snapshot if skill["name"] not in removed}
        found: list[Skill] = []
        if directories:
            try:
                known_files = await asyncio.to_thread(_fileKeys, (*snapshot, *(item[0] for _, item in pending)))
                # 扫描顺序从深到浅。合并时后加载的目录覆盖前面的同名项。
                for skill in await loadSkills(*directories, allowed_roots=roots):
                    name = skill["name"]
                    if name.lower() in blocked or name.lower() in names or Path(skill["file"]) in known_files:
                        continue
                    found.append(skill)
            except (OSError, RuntimeError):
                found.clear()  # 一批目录读取失败后，路径条件匹配仍可独立完成。
        for skill in managed:
            old = next((item for item in snapshot if item["name"].lower() == skill["name"].lower()), None)
            same = (old is not None and {key: value for key, value in old.items() if key != "activated"}
                    == {key: value for key, value in skill.items() if key != "activated"})
            if old and old.get("managed") and not same:
                removed.add(old["name"])
                names.discard(old["name"].lower())
                if old.get("paths") == skill.get("paths"):
                    skill = skill.copy()
                    skill["activated"] = True
                    replacements.append(skill)
        discovered: list[Skill] = []
        for skill in (*replacements, *found, *managed):
            name = skill["name"].lower()
            if name in blocked or name in names:
                continue
            patterns = [globToRegExp(pattern) for pattern in skill.get("paths", [])]
            if patterns and not skill.get("activated") and not any(pattern.search(path) for pattern in patterns for path in known_paths):
                pool[name] = skill
                continue
            pool.pop(name, None)
            discovered.append(skill)
            names.add(name)
        activated: list[Skill] = []
        for name, skill in list(pool.items()):
            if name in blocked:
                continue
            patterns = [globToRegExp(pattern) for pattern in skill.get("paths", [])]
            if not patterns or any(pattern.search(path) for path in known_paths for pattern in patterns):
                activated.append(skill)
                pool.pop(name)
        messages = []
        if removed:
            messages.append("技能目录已更新／撤回：" + ", ".join(sorted(removed))
                            + "。旧正文仅供历史追溯，执行当前流程须重新调用 Skill 取得已公布版本。")
        for items, header in (
            (discovered, "动态发现 skill(本次会话已加载,匹配任务时先用 skill 工具加载其正文)"),
            (activated, "条件 skill 已激活(路径匹配,本次会话已加载)"),
        ):
            if lines := skillCatalogLines(items):
                messages.append(f"\n# {header}\n{lines}")
        return DiscoveryCandidate(directories, tuple(discovered), tuple(activated), tuple(messages),
                                  tuple(pool.values()), tuple(sorted(removed)), tuple(relative_paths))

    def confirm(self, candidate: DiscoveryCandidate, active: list[Skill]) -> None:
        """在调用方确认候选生效后，记下目录并激活匹配的技能。"""
        self._checked_dirs.update(candidate.directories)
        self._accessed.update(candidate.accessed)
        self._pending = {skill["name"]: (skill, [globToRegExp(pattern) for pattern in skill.get("paths", [])])
                         for skill in candidate.pending}
        active[:] = [skill for skill in active if skill["name"] not in candidate.removed]
        active.extend(candidate.discovered)
        active.extend(candidate.activated)
