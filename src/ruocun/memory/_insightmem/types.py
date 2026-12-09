# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""The chunk and evidence records passed between the adapted retrieval stages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict


class Chunk(TypedDict):
    chunk_id: str
    message_id: str
    start_char: int
    end_char: int
    raw_content: str
    ordinal: int
    message_index: int
    ingest_seq: int
    role: str
    kind: str
    timestamp_ms: int | None


Span = tuple[str, int, int]


@dataclass(frozen=True)
class MemoryHit:
    id: str
    content: str
    score: float
    created_at: str | None
