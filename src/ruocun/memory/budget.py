"""Conservative UTF-8 byte budget, not a claim of provider token counts."""

from __future__ import annotations


def memoryTokens(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def fitsMemoryBudget(text: str, tokens: int, chars: int | None = None) -> bool:
    return memoryTokens(text) <= tokens and (chars is None or len(text) <= chars)

