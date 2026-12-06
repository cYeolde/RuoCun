"""Keep original session evidence while live memories still cite it."""

from __future__ import annotations

import json
from pathlib import Path

from ..config.compat import DEFAULT_COMPATIBILITY
from .store import MemoryStore, _readSnapshot


def referencedSessions(workspace: Path, userRoot: Path) -> set[str]:
    store = MemoryStore(workspace, userRoot, DEFAULT_COMPATIBILITY)
    memories = [entry.memory for entry in store._load(store.allowedScopes, False, strictNative=True)]
    sessions = {proof.session.partition("/")[0] for memory in memories for proof in memory.evidence if proof.session}
    count = 0
    for root in (store.projectRoot / ".ruocun" / "agents" / "memory",
                 userRoot / "agents" / "memory", userRoot / "agent-local"):
        for file in root.rglob("*.md"):
            count += 1
            if count > 4096:
                raise ValueError("Memory evidence scan incomplete; preserve old sessions")
            snapshot = _readSnapshot(file)
            if snapshot is not None and snapshot[0].status == "active":
                memories.append(snapshot[0])
        for file in root.rglob(".events/*/*.json"):
            event = json.loads(file.read_text(encoding="utf-8"))
            if event.get("session"):
                sessions.add(event["session"].partition("/")[0])
    for directory in store._native.values():
        for file in (directory / ".events").glob("*/*.json"):
            event = json.loads(file.read_text(encoding="utf-8"))
            if event.get("session"):
                sessions.add(event["session"].partition("/")[0])
    return sessions | {proof.session.partition("/")[0] for memory in memories for proof in memory.evidence if proof.session}
