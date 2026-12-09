"""Keep certified experiences dependent on the engineering evidence they actually cite."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .project_store import ProjectMemory, ProjectRecord
    from .store import MemoryStore
    from .types import Memory


def stamp(row: ProjectRecord) -> str:
    return hashlib.sha256(json.dumps(asdict(row), sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def freeze(project: ProjectMemory) -> list[dict[str, Any]]:
    # Freeze before inference, including withdrawn rows: delayed reflection must not
    # turn a tombstoned engineering source into an unbound Markdown experience.
    if not project.enabled:
        return []
    with project._connection() as db:
        rows = list(db.execute("SELECT * FROM records WHERE owner=?", (project.workspace_key,)))
    if len(rows) > 4096:
        raise ValueError("Engineering provenance exceeds the bounded analysis catalog")
    from .project_store import ProjectRecord
    return [{"id": row["id"], "version": str(row["version"]), "source": row["source"],
             "text": row["text"], "kind": row["kind"], "source_id": row["source_id"],
             "file": str(project.cwd / row["source"]),
             "stamp": stamp(ProjectRecord(row["id"], row["text"], row["kind"], row["source"],
                 row["source_hash"], row["condition"], row["version"], row["source_id"], str(project.cwd)))}
            for row in rows]


def dependencies(record: dict[str, Any], catalog: list[dict[str, Any]], cwd: Path,
                 sources: Mapping[str, str] | None = None) -> list[dict[str, str]]:
    from .identity import checkoutRoot
    source = record["memory"].get("source", "")
    file = str(checkoutRoot(cwd) / source)
    citations = record.get("citations", [])
    result = []
    for row in catalog:
        matched = any((sources is None or sources.get(item["evidence"]["id"]) == row["source_id"])
                      and ((item["evidence"]["kind"] == "user" and row["kind"] == "rule"
                       and item["quote"] in row["text"])
                      or (item["evidence"]["kind"] == "validation"
                          and row["file"] == file
                          and item["evidence"].get("command", "\0") in row["text"]))
                      for item in citations)
        if matched:
            result.append({key: row[key] for key in ("id", "version", "stamp")})
    return result


def current(store: MemoryStore, references: list[dict[str, str]]) -> bool:
    if not references:
        return True
    from .project_store import ProjectMemory
    project = ProjectMemory(store.userRoot, store.cwd)
    for ref in references:
        row = project.get(ref["id"])
        if row is None or str(row.version) != ref["version"] or stamp(row) != ref["stamp"]:
            return False
    return True


def eligible(store: MemoryStore, memory: Memory) -> bool:
    refs = [{"id": proof.message, "version": proof.toolCallId, "stamp": proof.excerpt}
            for proof in memory.evidence if proof.kind == "engineering"]
    return current(store, refs)
