"""维护当前进程内的模型上下文、对话配置和 token 用量。

运行时通过 Session 读取并更新对话，检查点由会话存储层提交。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Literal, TypedDict

from ..client.types import ChatMessage, Usage
from .cost import estimateCostByModel
from .turn_usage import cache_counts

Mode = Literal["normal", "plan"]


class UsageTotals(TypedDict):
    promptTokens: int
    completionTokens: int
    cacheHitTokens: int
    cacheMissTokens: int


CacheBustInfo = TypedDict("CacheBustInfo", {
    "from": float, "to": float, "promptTokens": int, "changed": list[str],
})


def _emptyUsage() -> UsageTotals:
    return {"promptTokens": 0, "completionTokens": 0, "cacheHitTokens": 0, "cacheMissTokens": 0}


def _tokens(value: object) -> int:
    return value if type(value) is int and 0 <= value < 2 ** 63 else 0


class Session:
    def __init__(
        self, systemPrompt: str, model: str, *, env: Mapping[str, str] | None = None,
    ) -> None:
        self._env = env
        self.model = model
        self.mode: Mode = "normal"
        self.messages: list[ChatMessage] = [{"role": "system", "content": systemPrompt}]
        self.usage = _emptyUsage()
        self._modelUsage: dict[str, UsageTotals] = {}
        self._known_cache_input = 0
        self._known_cache_hits = 0
        self.lastPromptTokens: int | None = None
        self.lastSentLength = 0
        self.budgetCNY: float | None = None
        self.process_cost: Callable[[], float] | None = None
        self._lastCacheRatio: float | None = None
        self._cacheBustWarner: Callable[[CacheBustInfo], None] | None = None
        self._prevFp: dict[str, str] | None = None
        self._curFp: dict[str, str] | None = None

    def onCacheBust(self, fn: Callable[[CacheBustInfo], None]) -> None:
        self._cacheBustWarner = fn

    def notePrefix(self, fp: dict[str, str]) -> None:
        self._prevFp = self._curFp
        self._curFp = fp

    def addUsage(self, u: Usage, model: str | None = None) -> None:
        """累加本次模型调用的 token 和费用依据。"""
        selected = self.model if model is None else model
        completion = _tokens(u.get("completion_tokens"))
        counts = cache_counts(u)
        hit, cache_input = counts if counts is not None else (0, 0)
        prompt = cache_input if counts is not None else _tokens(u.get("prompt_tokens"))
        miss = cache_input - hit
        self._known_cache_input += cache_input
        self._known_cache_hits += hit
        bucket = self._modelUsage.setdefault(selected, _emptyUsage())
        for totals in (self.usage, bucket):
            totals["promptTokens"] += prompt
            totals["completionTokens"] += completion
            totals["cacheHitTokens"] += hit
            totals["cacheMissTokens"] += miss

    def addPrimaryUsage(self, u: Usage, model: str) -> None:
        """登记工具循环的模型调用，并更新该循环的上下文和缓存诊断。"""
        self.addUsage(u, model)
        prompt = u.get("prompt_tokens", 0) or 0
        if model == self.model and prompt:
            self.lastPromptTokens = prompt
        counts = cache_counts(u)
        if counts is None:
            self._lastCacheRatio = None
        elif counts[1] >= 4000:
            ratio = counts[0] / counts[1]
            if (self._lastCacheRatio is not None and self._lastCacheRatio >= .5
                    and self._lastCacheRatio - ratio >= .5 and self._cacheBustWarner is not None):
                self._cacheBustWarner({
                    "from": self._lastCacheRatio, "to": ratio, "promptTokens": prompt,
                    "changed": self._changedDims(),
                })
            self._lastCacheRatio = ratio

    def _changedDims(self) -> list[str]:
        if self._prevFp is None or self._curFp is None:
            return []
        keys = dict.fromkeys([*self._prevFp, *self._curFp])
        return [key for key in keys if self._prevFp.get(key) != self._curFp.get(key)]

    def knownCacheTokens(self) -> tuple[int, int]:
        """旧检查点只有累计数。命中、未命中能对齐全部输入时才采用它的完整分母。"""
        prior_prompt = self.usage["promptTokens"] - sum(row["promptTokens"] for row in self._modelUsage.values())
        prior_hits = self.usage["cacheHitTokens"] - self._known_cache_hits
        prior_misses = self.usage["cacheMissTokens"] - (self._known_cache_input - self._known_cache_hits)
        if prior_prompt > 0 and prior_hits >= 0 and prior_misses >= 0 and prior_hits + prior_misses == prior_prompt:
            return self._known_cache_hits + prior_hits, self._known_cache_input + prior_prompt
        return self._known_cache_hits, self._known_cache_input

    def cacheHitRatio(self) -> float | None:
        hits, prompt = self.knownCacheTokens()
        return hits / prompt if prompt and prompt == self.usage["promptTokens"] else None

    def hasHistoricalUsage(self) -> bool:
        return (self.usage["promptTokens"] > sum(row["promptTokens"] for row in self._modelUsage.values()) or
                self.usage["completionTokens"] > sum(row["completionTokens"] for row in self._modelUsage.values()))

    def costCNY(self) -> float:
        if self.process_cost is not None:
            return self.process_cost()
        return self.reference_cost()

    def reference_cost(self) -> float:
        return estimateCostByModel(self._modelUsage, self._env)

    def overBudget(self) -> bool:
        return self.budgetCNY is not None and self.costCNY() >= self.budgetCNY

    def setModel(self, model: str) -> None:
        self.model = model
