"""Unknown cache usage, per-execution diagnosis and actual wire payloads."""
import json

from ruocun.client.client import HttpResponse
from ruocun.client.resilient import ResilientContext, streamChatResilient
from ruocun.session.cache_audit import (
    cacheWireFields,
    createCacheAuditSink,
    formatCacheReport,
)
from ruocun.session.session import Session


def event_input(usage, **extra):
    return {"agent": "main", "depth": 0, "turn": 0, "model": "test", "usage": usage,
            "sys": "S", "tools": "[]", "tail": "", "wireSource": "sent", **extra}


def events(root):
    return [json.loads(line) for line in (root / "cache.jsonl").read_text().splitlines()]


def test_unknown_and_zero_are_distinct_and_details_are_supported(tmp_path):
    sink = createCacheAuditSink(tmp_path, {})
    sink.record(event_input({"prompt_tokens": 1000}))
    sink.record(event_input({"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0}))
    sink.record(event_input({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 800}}))
    rows = events(tmp_path)
    assert rows[0]["hit"] is None and rows[0]["ratio"] is None and rows[0]["miss"] is None
    assert rows[1]["hit"] == 0 and rows[1]["ratio"] == 0 and rows[1]["miss"] == 1000
    assert rows[2]["ratio"] == .8 and rows[2]["miss"] == 200
    report = formatCacheReport(rows)
    assert "命中未知" in report and "命中  0%" in report
    session = Session("S", "test", env={})
    warnings = []
    session.onCacheBust(warnings.append)
    session.addPrimaryUsage({"prompt_tokens": 8000, "prompt_cache_hit_tokens": 7000}, "test")
    session.addPrimaryUsage({"prompt_tokens": 8000}, "test")
    assert not warnings and session.cacheHitRatio() is None


def test_idle_diagnosis_uses_same_execution_and_is_only_a_hypothesis():
    def row(agent, ts, *, sub=None, known=True):
        return {"agent": agent, "subId": sub or "", "depth": int(agent != "main"), "turn": 1,
                "model": "test", "ts": ts, "prompt": 8000, "hit": 0, "miss": 8000,
                "completion": 1, "ratio": 0 if known else None, "cache_usage_known": known,
                "fp": {}, "changed": [], "wireSource": "sent"}
    rows = [row("main", 1000), row("sub", 600000, sub="child"), row("main", 601000)]
    report = formatCacheReport(rows)
    assert report.count("疑似缓存失效") == 1 and "未获服务端原因确认" in report
    assert "TTL过期" not in report
    assert "疑似缓存失效" not in formatCacheReport([row("main", 1000), row("main", 601000, known=False)])


def test_final_payload_overrides_and_responses_projection_are_captured(tmp_path):
    observed = []
    def transport(url, _headers, payload):
        body = json.loads(payload)
        observed.append((url, body))
        if body.get("stream"):
            raise RuntimeError("fetch failed")
        if url.endswith("/responses"):
            result = {"status": "completed", "output": [{"type": "message", "content": [
                {"type": "output_text", "text": "done"}]}], "usage": {"input_tokens": 1000,
                "output_tokens": 1, "input_tokens_details": {"cached_tokens": 800}}}
        else:
            result = {"choices": [{"message": {"role": "assistant", "content": "done"}}],
                      "usage": {"prompt_tokens": 1000, "completion_tokens": 1}}
        return HttpResponse(200, {}, iter([json.dumps(result).encode()]))
    for model in ("synthetic", "gpt-6-synthetic"):
        options = {"model": model, "apiKey": "test-secret", "baseUrl": "https://api.openai.com/v1",
                   "messages": [{"role": "user", "content": "before"}], "maxRetries": 0,
                   "extra": {"messages": [{"role": "user", "content": "after"}], "temperature": .1}}
        result = streamChatResilient(options, transport=transport,
                                     context=ResilientContext(sleep=lambda _: None), env={})
        assert result.fallback_used and result.request_body == observed[-1][1]
        assert result.request_url == observed[-1][0]
        fields = cacheWireFields(result.request_body, result.request_url, lambda value: value)
        assert "after" in fields["msgs"] and "before" not in fields["msgs"]
        assert '"stream":false' in fields["options"]
        sink = createCacheAuditSink(tmp_path / model, {})
        sink.record({**event_input(result.usage), **fields})
        changed = {**result.request_body, "temperature": .2}
        sink.record({**event_input(result.usage), **cacheWireFields(changed, result.request_url, lambda value: value)})
        changed["input" if "input" in changed else "messages"] = [{"role": "user", "content": "different"}]
        sink.record({**event_input(result.usage), **cacheWireFields(changed, result.request_url, lambda value: value)})
        rows = events(tmp_path / model)
        assert "options" in rows[1]["changed"] and "msgs" in rows[2]["changed"]
        assert "test-secret" not in (tmp_path / model / "cache.jsonl").read_text()
