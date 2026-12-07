"""Use the pinned retrieval core's float32 representation without NumPy."""

from __future__ import annotations

import math
from collections.abc import Sequence
from struct import Struct

_FLOAT32 = Struct("<f")


def f32(value: float) -> float:
    return _FLOAT32.unpack(_FLOAT32.pack(value))[0]  # type: ignore[no-any-return]


def unit_vector(values: Sequence[float]) -> list[float]:
    """Use InsightMem's float32 input and output with a float64 norm."""
    vector = [f32(value) for value in values]
    scale = math.sqrt(math.fsum(value * value for value in vector))
    if not scale or not math.isfinite(scale):
        return []
    return [f32(value / scale) for value in vector]


def cosine(unit_a: Sequence[float], unit_b: Sequence[float]) -> float:
    return f32(math.fsum(a * b for a, b in zip(unit_a, unit_b, strict=True)))
