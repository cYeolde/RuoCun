"""Memory audit, export, scoped forget, and independent usage statistics."""

import json
from dataclasses import asdict

from ..tools.types import ToolRejected
from .audit import formatAudit, gatherAudit
from .policy import memoryViews
from .secrets import redactSecrets
from .store import MemoryStore, isMemoryName

_DELETE = {"delete", "rm", "forget"}
_USAGE = "用法:/memory delete <名> [名…](名见 /memory 审核报告)"


def _validTarget(value: str) -> bool:
    prefix, slash, name = value.partition("/")
    return isMemoryName(name) and prefix in {"project", "user", "knowledge"} if slash else isMemoryName(value)


def _targets(text: str) -> list[str] | None:
    parts = text.split()
    if len(parts) >= 2 and parts[0] == "/memory" and parts[1] in _DELETE:
        return parts[2:]
    return None


def isMutatingMemoryCommand(text: str) -> bool:
    targets = _targets(text)
    return bool(targets and all(_validTarget(target) for target in targets))


async def memoryCommand(text: str, store: MemoryStore) -> str | None:
    parts = text.split()
    if not parts or parts[0] != "/memory":
        return None
    if parts[1:] == ["export"]:
        entries = await store.load(includeSuperseded=True)
        return redactSecrets(json.dumps({"version": 2, "project": store.projectId,
            "memories": [{"scope": entry.scope, "record": asdict(entry.memory)} for entry in entries]},
            ensure_ascii=False, indent=2))
    if parts[1:] == ["stats"]:
        rows = []
        for view in await memoryViews(store, historical=True):
            counts = await store.statistics(view.entry)
            rows.append({"id": f"{view.entry.scope}/{view.entry.memory.name}",
                         "revision": view.entry.memory.revision, "source_status": view.verdict,
                         "learning_state": view.stage, "events": counts})
        return json.dumps(rows, ensure_ascii=False, indent=2)
    targets = _targets(text)
    if targets is None:
        today = store.today()
        return formatAudit(await gatherAudit(store, today), today)
    if not targets or not all(_validTarget(target) for target in targets):
        return _USAGE
    done, missing, readonly, locked, foreign = [], [], [], [], []
    refusals = []
    for target in targets:
        try:
            result = await store.delete(target, exactName=True)
        except ToolRejected as exc:
            refusals.append(f"未删除:{target}。{exc}")
            continue
        if result.removed:
            done.append(target)
        elif result.readOnly:
            readonly.append(target)
        elif result.locked:
            locked.append(target)
        elif result.foreign:
            foreign.append(target)
        else:
            missing.append(target)
    groups = (("已删除", done), ("未找到", missing), ("只读兼容来源已保留", readonly),
              ("锁定记忆已保留", locked), ("其它项目或旧归属记录已保留", foreign))
    lines = [f"{label}:{', '.join(names)}" for label, names in groups if names]
    return "\n".join(lines + refusals) or "无操作"
