"""The same eligibility and source validation rules serve every read path."""

from __future__ import annotations

from dataclasses import dataclass

from .store import MemoryEntry, MemoryStore, dedupKey, keepKnowledgeForProject
from .validate import Verdict, validateMemory


@dataclass(frozen=True)
class MemoryView:
    entry: MemoryEntry
    verdict: Verdict
    stage: str = "pending"


async def memoryViews(store: MemoryStore, *, historical: bool = False,
                      statistics: dict[str, int] | None = None) -> list[MemoryView]:
    counts = statistics if statistics is not None else {}
    result: list[MemoryView] = []
    seen: set[tuple[str, str]] = set()
    entries = await store.load(includeSuperseded=historical)
    for entry in entries:
        identity = entry.scope, entry.memory.name
        if identity in seen:
            continue
        seen.add(identity)
        if entry.scope == "knowledge" and not keepKnowledgeForProject(entry.memory, store.projectId):
            counts["foreign"] = counts.get("foreign", 0) + 1
            continue
        if (entry.scope == "user" and entry.memory.type in {"user", "feedback"}
                and entry.memory.trust != "explicit" and entry.memory.origin != store.projectId):
            continue  # Legacy inferred global preferences require explicit review.
        import asyncio

        from .engineering_provenance import eligible
        if not await asyncio.to_thread(eligible, store, entry.memory):
            counts["stale"] = counts.get("stale", 0) + 1
            continue
        verdict = await validateMemory(entry.memory, store.cwd, store.today())
        counts[verdict] = counts.get(verdict, 0) + 1
        if not historical and (verdict == "stale" or entry.memory.status != "active"):
            continue
        stage = await store.learningState(entry)
        if not historical and stage == "quarantined":
            continue
        result.append(MemoryView(entry, verdict, "stale" if verdict in {"changed", "stale"} else stage))
    overridden = {dedupKey(view.entry.memory) for view in result if view.entry.scope == "project"
                  and view.entry.memory.type in {"user", "feedback"} and view.entry.memory.trust == "explicit"
                  and view.verdict != "stale"}
    return [view for view in result if historical or view.entry.scope != "user"
            or dedupKey(view.entry.memory) not in overridden]

