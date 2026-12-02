"""通过一个全新 CLI 进程验证模型的网页提取状态，Windows 可正常加载随包 SQLite。"""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import httpx

import ruocun
from ruocun.cli import main
from ruocun.client import client

PAGE = "https://extract.example.org/press"


def run_case(work, model_reply):
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        os.environ[name] = str(work)
    os.environ.update(RUOCUN_DECK="0", RUOCUN_USE_KEYCHAIN="0", RUOCUN_LANG="zh")
    profile = work / "profile.json"
    profile.write_text(json.dumps({"version": 2, "activeProfile": "test", "onboardingComplete": True,
                                   "profiles": {"test": {"provider": "deepseek", "model": "deepseek-flash",
                                                         "key": "synthetic", "baseUrl": "https://api.example.org"}}}))
    observed = []

    async def public_page(self, url, **kwargs):
        return httpx.Response(200, text="<p>合成资料</p>", request=httpx.Request("GET", url))

    def transport(url, headers, raw, **kwargs):
        messages = json.loads(raw)["messages"]
        if len(messages) == 1 and "<提取要求>" in messages[0]["content"]:
            delta = {"content": model_reply}
        elif messages[-1]["role"] == "tool":
            observed.append(messages[-1]["content"])
            delta = {"content": "完成"}
        else:
            call = {"index": 0, "id": "web", "type": "function", "function": {
                "name": "WebFetch", "arguments": json.dumps({"url": PAGE, "prompt": "请找发布会消息"})}}
            delta = {"tool_calls": [call]}
        reason = "tool_calls" if "tool_calls" in delta else "stop"
        part = {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        return client.HttpResponse(200, {}, [("data: " + json.dumps(part) + "\n\ndata: [DONE]\n\n").encode()])

    with patch.object(httpx.AsyncClient, "get", public_page), patch.object(client, "urllib_transport", transport), \
            patch.object(sys, "stdin", io.StringIO("请查新闻\n/exit\n")):
        rc = main(["--config", str(profile), "--cwd", str(work), "--permission-mode", "plan",
                   "--allow", "WebFetch", "--no-project-instructions", "--no-memory", "--no-mcp", "--no-skills", "--no-hooks"])
    (work / "observed.json").write_text(json.dumps(observed), encoding="utf-8")
    return rc


@skipUnless(sys.platform == "win32", "桌面 CLI 使用随包的 Windows SQLite 运行库")
def test_cli_reports_whether_the_requested_information_was_found(tmp_path):
    source = str(Path(ruocun.__file__).resolve().parents[1])
    bootstrap = "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_path(sys.argv[1],run_name='__main__')"
    for index, (model_reply, expected, success) in enumerate([
        ('{"status":"not_found","content":"页面只有联系方式"}', "未找到所需信息", False),
        ('{"status":"found","content":"合成发布会将于周四召开"}', "合成发布会将于周四召开", True),
        ("无法解读的响应格式", "无法确认提取结果", False),
    ]):
        work = tmp_path / str(index)
        work.mkdir()
        process = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", bootstrap, source, __file__,
                                  str(work), model_reply], capture_output=True, timeout=35)
        assert process.returncode == 0, process.stderr.decode("utf-8", "replace")
        observed = json.loads((work / "observed.json").read_text("utf-8"))
        assert len(observed) == 1
        result = observed[0]
        assert (not result.startswith("Error:")) == success
        assert expected in result and PAGE in result and "HTTP 200" in result
        assert '"status"' not in result


if __name__ == "__main__":
    raise SystemExit(run_case(Path(sys.argv[-2]), sys.argv[-1]))
