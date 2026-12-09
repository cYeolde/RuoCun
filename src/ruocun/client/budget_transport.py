"""Reserve/settle each physical request, including retries and non-stream fallback."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

from ..session.task_budget import TaskBudget
from . import client, responses
from .sse import SSEStreamParser


class BilledChunks(Iterator[bytes]):
    def __init__(self, response: client.HttpResponse, budget: TaskBudget, identity: str, streaming: bool) -> None:
        self.source = iter(response.chunks)
        self.budget, self.identity, self.streaming = budget, identity, streaming
        self.parser = SSEStreamParser()
        self.buffer = bytearray()
        self.usage: dict[str, Any] | None = None
        self.terminal = self.finished = self.closed = False

    def __iter__(self) -> BilledChunks:
        return self

    def observe(self, text: str) -> None:
        if text == "[DONE]":
            self.terminal = True
            return
        raw = json.loads(text)
        if not isinstance(raw, dict):
            return
        detail = raw.get("response", raw)
        if not isinstance(detail, dict):
            return
        value = detail.get("usage")
        if isinstance(value, dict):
            if "input_tokens" in value:
                value = responses.responsesUsage(value)
            self.usage = client.normalizeUsage(value)
        if raw.get("type") == "response.completed":
            self.terminal = True
        if any(isinstance(choice, dict) and choice.get("finish_reason") is not None for choice in raw.get("choices", [])):
            self.finished = True

    def __next__(self) -> bytes:
        try:
            chunk = next(self.source)
        except StopIteration:
            self.close(clean=True)
            raise
        except BaseException:
            self.close()
            raise
        try:
            if self.streaming:
                for text in self.parser.feed(chunk):
                    self.observe(text)
            else:
                self.buffer.extend(chunk)
                if len(self.buffer) > 16 * 1024 * 1024:
                    raise ValueError("non-stream accounting response too large")
        except (ValueError, UnicodeError):
            self.close()
            raise
        return chunk

    def close(self, *, clean: bool = False) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if clean:
                if self.streaming:
                    for text in self.parser.flush():
                        self.observe(text)
                    self.terminal |= self.finished
                else:
                    self.observe(self.buffer.decode("utf-8"))
                    self.terminal = True
        except (ValueError, UnicodeError):
            self.terminal = False
        finally:
            close = getattr(self.source, "close", None)
            try:
                if close is not None:
                    close()
            finally:
                self.budget.settle(self.identity, self.usage if self.terminal else None, "response-ended")


def budgetTransport(send: client.Transport, budget: TaskBudget) -> client.Transport:
    def guarded(url: str, headers: dict[str, str], body: bytes) -> client.HttpResponse:
        identity, frozen = budget.reserve(json.loads(body))
        try:
            response = send(url, headers, json.dumps(frozen, ensure_ascii=True, separators=(",", ":")).encode())
        except BaseException as error:
            status = getattr(error, "status", None)
            unbilled = status in budget.config.get("unbilled_http_statuses", [])
            budget.settle(identity, None, f"transport-error:{type(error).__name__}", unbilled=unbilled)
            raise
        if not 200 <= response.status < 300:
            close = getattr(response.chunks, "close", None)
            if close is not None:
                close()
            budget.settle(identity, None, f"http-{response.status}",
                          unbilled=response.status in budget.config.get("unbilled_http_statuses", []))
            raise client.ApiError(f"API error {response.status}", response.status, response.headers)
        return client.HttpResponse(response.status, response.headers, BilledChunks(response, budget, identity, frozen.get("stream") is True))
    return guarded
