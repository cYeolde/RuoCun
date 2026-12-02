"""根据账户的端点选择网页提取模型，让辅助提取兼容当前的服务商。"""

import json
from dataclasses import dataclass
from typing import Literal

from ..config.model_selection import defaultAuxiliaryModel, getAgentModel
from ..config.profiles import Provider


def resolveExtractModel(envOverride: str | None, provider: Provider, sessionModel: str,
                        baseUrl: str | None = None) -> str:
    model = defaultAuxiliaryModel({"model": sessionModel, "provider": provider, "baseUrl": baseUrl}) if baseUrl else sessionModel
    return getAgentModel(model, sessionModel, envOverride)


@dataclass(frozen=True)
class PageExtraction:
    status: Literal["found", "not_found", "unconfirmed"]
    text: str

    @classmethod
    def from_reply(cls, reply: str) -> "PageExtraction":
        text = reply.strip()
        if text.startswith("```") and text.endswith("```"):
            text = text.partition("\n")[2][:-3].strip()
        try:
            data = json.loads(text)
        except ValueError:
            return cls("unconfirmed", "")
        if isinstance(data, dict) and isinstance(data.get("content"), str):
            content = data["content"].strip()
            if data.get("status") == "found" and content:
                return cls("found", content)
            if data.get("status") == "not_found":
                return cls("not_found", content)
        return cls("unconfirmed", "")
