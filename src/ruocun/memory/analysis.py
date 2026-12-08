"""Freeze a complete target catalog before inference; compare aliases under the write lease."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def freezeCatalog(entries: Sequence[Any]) -> list[dict[str, Any]]:
    from .store import dedupKey
    return sorted(({"name": entry.memory.name, "key": dedupKey(entry.memory),
                    "file": entry.path.name, "revision": entry.memory.revision,
                    "digest": entry.contentDigest} for entry in entries), key=lambda row: (row["file"], row["name"]))


def targetCatalog(catalog: list[dict[str, Any]], name: str, key: str) -> list[dict[str, Any]]:
    return [row for row in catalog if row["name"] == name or row["key"] == key]
