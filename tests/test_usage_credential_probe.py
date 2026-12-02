"""账户验证的模型调用记入独立维护，公开模型列表不产生模型用量。"""

import asyncio
import json
from unittest.mock import patch

from ruocun.config.validate_key import validateCredential
from ruocun.session.usage_scope import SessionUsage, isolated_usage, task_usage_owners


def test_validation_charges_only_model_probes_and_restores_the_user_turn(tmp_path):
    async def exercise():
        with isolated_usage():
            tracking = SessionUsage(tmp_path / "usage.sqlite3", has_history=False)
            tracking.accept("turn")
            basic = {"baseUrl": "https://api.deepseek.com", "provider": "deepseek", "key": "synthetic"}
            flash = {**basic, "model": "deepseek-flash"}

            async def fixture(url, _headers, body):
                if url.endswith("/models"):
                    assert body is None and task_usage_owners() == ("turn",)
                    return 200, b'{"data":[]}'
                assert url.endswith("/chat/completions") and body["max_tokens"] == 1 and task_usage_owners() == ()
                data = {"model": "deepseek-flash", "created": 1796090400,
                        "usage": {"prompt_tokens": 3, "prompt_cache_miss_tokens": 3,
                                  "prompt_cache_hit_tokens": 0, "completion_tokens": 1}}
                return 200, json.dumps(data).encode()

            assert await validateCredential(basic, fixture) == {"ok": True}
            assert tracking.summary(None)["requestCount"] == 0
            assert await validateCredential(flash, fixture) == {"ok": True}
            assert task_usage_owners() == ("turn",)

            async def rejected(*_args):
                return 401, b""

            assert await validateCredential(flash, rejected) == {"ok": False, "reason": "invalid"}
            assert task_usage_owners() == ("turn",)
            maintenance = tracking.ledger.maintenance_summary()
            assert maintenance["requestCount"] == maintenance["rejectedRequests"] == maintenance["knownCacheRequests"] == 1
            assert maintenance["costCNY"] == .000014 and maintenance["cachePercent"] == 0
            assert tracking.summary("turn")["requestCount"] == 0

    with patch("ruocun.session.turn_usage.time", return_value=1796090400):
        asyncio.run(exercise())
