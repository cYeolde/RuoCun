# Adapted from InsightMem b34b7c00f1994ea042b83bee318d2a1b33f6cdec; see NOTICE.md.
"""InsightMem coding/service.py ranking over a RuoCun history read snapshot."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence

from .config import CodingConfig, stable_id
from .content import typed_factor
from .evidence import candidate_order, prepare_sources
from .filter import low_information
from .lexical import LexicalFeatureCache
from .numeric import cosine
from .parse import code_tokens
from .selection import select
from .types import Chunk, MemoryHit, Span


def message_behavior(role: str, text: str) -> tuple[bool, float]:
    return role == "assistant" and low_information(text), typed_factor(text)


def rank_sources(
    chunks: Sequence[Chunk],
    query: str,
    top_k: int,
    config: CodingConfig,
    *,
    text_behavior: Mapping[str, tuple[bool, float]],
    vectors: Mapping[str, Sequence[float]],
    query_vector: Sequence[float],
    dense_threshold: float,
) -> list[tuple[MemoryHit, Span]]:
    depth = min(config.leg_max, max(50, 2 * top_k))
    scores: defaultdict[str, float] = defaultdict(float)
    best: defaultdict[str, int] = defaultdict(lambda: 10**9)
    chunk_by_id = {chunk["chunk_id"]: chunk for chunk in chunks}

    def fuse(ranked: Sequence[str]) -> None:
        unique: set[tuple[str, str, str]] = set()
        for rank, chunk_id in enumerate(ranked[: min(config.leg_max, depth * 4)], 1):
            scores[chunk_id] += 1 / (config.rrf_k + rank)
            best[chunk_id] = min(best[chunk_id], rank)
            chunk = chunk_by_id[chunk_id]
            unique.add((chunk["role"], chunk["kind"], chunk["raw_content"]))
            if len(unique) >= depth:
                break

    # Each retrieval view names its own source chunk. In the upstream service
    # the generic view-to-overlapping-chunk map also includes adjacent chunks.
    by_message: defaultdict[str, list[Chunk]] = defaultdict(list)
    for chunk in chunks:
        by_message[chunk["message_id"]].append(chunk)
    view_ids = {
        chunk["chunk_id"]: stable_id("source-view", chunk["chunk_id"])
        for chunk in chunks
    }
    views = sorted(chunks, key=lambda chunk: view_ids[chunk["chunk_id"]])

    # Reuse corpus-wide BM25 statistics within the snapshot. Original text from
    # this snapshot is released when rank_sources returns.
    lexical_cache = LexicalFeatureCache(max_entries=0)
    raw = lexical_cache.score("raw", [chunk["raw_content"] for chunk in chunks], query)
    by_raw = {
        chunk["chunk_id"]: value for chunk, value in zip(chunks, raw, strict=True)
    }

    fuse(
        [
            chunks[i]["chunk_id"]
            for i in sorted(range(len(chunks)), key=lambda i: (-raw[i], i))
            if raw[i] > 0
        ]
    )
    expanded = lexical_cache.score(
        "views",
        [" ".join(code_tokens(view["raw_content"])) for view in views],
        " ".join(code_tokens(query)),
    )
    view_chunks = {
        view["chunk_id"]: [
            chunk
            for chunk in by_message[view["message_id"]]
            if chunk["start_char"] < view["end_char"]
            and view["start_char"] < chunk["end_char"]
        ]
        for view in views
    }

    def fuse_views(ranked: Sequence[Sequence[str]]) -> None:
        seen: set[str] = set()
        unique: set[tuple[str, str, str]] = set()
        rank = 0
        scan_limit = min(config.leg_max, depth * 4)
        for ids in ranked:
            fresh = [identity for identity in ids if identity not in seen]
            if not fresh:
                continue
            rank += 1
            for identity in fresh:
                scores[identity] += 1 / (config.rrf_k + rank)
                best[identity] = min(best[identity], rank)
                seen.add(identity)
                chunk = chunk_by_id[identity]
                unique.add((chunk["role"], chunk["kind"], chunk["raw_content"]))
                if len(seen) >= scan_limit or len(unique) >= depth:
                    return

    def code_order(c: Chunk) -> tuple[float, int, int]:
        return -by_raw[c["chunk_id"]], c["message_index"], c["ordinal"]

    fuse_views(
        [
            [
                c["chunk_id"]
                for c in sorted(view_chunks[views[i]["chunk_id"]], key=code_order)
            ]
            for i in sorted(
                range(len(views)),
                key=lambda i: (-expanded[i], view_ids[views[i]["chunk_id"]]),
            )
            if expanded[i] > 0
        ]
    )
    if query_vector:
        dense = {
            identity: cosine(vector, query_vector)
            for identity, vector in vectors.items()
            if len(vector) == len(query_vector) and identity in view_chunks
        }
        fuse_views(
            [
                sorted(chunk["chunk_id"] for chunk in view_chunks[identity])
                for identity in sorted(dense, key=lambda i: (-dense[i], view_ids[i]))
                if dense[identity] >= dense_threshold
            ]
        )

    def order(identity: str) -> tuple[float, int, int, int, int, str]:
        chunk = chunk_by_id[identity]
        return (
            -scores[identity],
            best[identity],
            chunk["ingest_seq"],
            chunk["message_index"],
            chunk["ordinal"],
            identity,
        )

    ranked = candidate_order(sorted(scores, key=order), chunk_by_id)
    ranked = [
        identity
        for identity in ranked
        if not text_behavior[chunk_by_id[identity]["message_id"]][0]
    ]
    pool, provenance, bundles = prepare_sources(ranked[:depth], chunks, scores, config)
    type_factors = {
        hit.id: max(text_behavior[span[0]][1] for span in provenance[hit.id])
        for hit in pool
    }
    return [
        (hit, provenance[hit.id][0])
        for hit in select(query, pool, top_k, provenance, bundles, type_factors)
    ]
