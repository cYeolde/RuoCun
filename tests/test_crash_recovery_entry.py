import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.mark.parametrize("recovery_case", [
    "matching", "conflict", "canceled", "permissions_changed", "double_crash", "double_conflict", "read_denied",
    pytest.param("native_shell", marks=(pytest.mark.native_mxc, pytest.mark.skipif(
        sys.platform != "win32", reason="Windows native Shell recovery",
    ))),
])
def test_reopen_cli_after_effect_before_result_registration(tmp_path, recovery_case):
    home, workspace = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    workspace.mkdir()
    target = workspace / "result.txt"
    shell = recovery_case == "native_shell"
    if shell:
        (workspace / "main.py").write_text(
            "with open('result.txt', 'a', encoding='utf-8') as output:\n    output.write('expected version')\n",
            encoding="utf-8",
        )
    tool, parameters = ("Bash", {"command": f'\"{sys.executable}\" \"main.py\"', "description": "合成文件生成"}) if shell else (
        "Write", {"path": str(target), "content": "expected version"},
    )
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(requests) == 1:
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "write-once", "type": "function", "function": {
                        "name": tool, "arguments": json.dumps(parameters),
                    },
                }]}
                finish = "tool_calls"
            else:
                delta, finish = {"role": "assistant", "content": "resumed from saved result"}, "stop"
            frames = [{"choices": [{"delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": finish}]}]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
                              + "data: [DONE]\n\n").encode())

    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT") if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ProgramData=str(home / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path), RUOCUN_LANG="zh")
    if shell:
        env["RUOCUN_MXC_EXEC"] = os.environ["RUOCUN_MXC_EXEC"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        config = home / "config.json"
        config.write_text(json.dumps({"version": 2, "activeProfile": "synthetic", "profiles": {"synthetic": {
            "provider": "deepseek", "model": "synthetic-recovery", "key": "synthetic-crash-recovery-key",
            "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
        }}}), encoding="utf-8")
        args = ["--config", str(config), "--cwd", str(workspace), "--no-memory", "--no-skills", "--no-hooks",
                "--no-mcp", "--permission-mode", "bypassPermissions"]
        base = [sys.executable, "-I", "-X", "utf8"]
        crash = """
import os, runpy, signal
from ruocun.session.conversation import Conversation
save_result = Conversation.result
async def kill_after_write(self, call_id, text, image_data=None):
    if call_id == 'write-once':
        if os.environ.get('SYNTHETIC_CANCEL_BEFORE_CRASH') == '1':
            signal.raise_signal(signal.SIGINT)
        os._exit(37)
    await save_result(self, call_id, text, image_data)
Conversation.result = kill_after_write
runpy.run_module('ruocun', run_name='__main__')
"""
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            first_env = {**env, "SYNTHETIC_CANCEL_BEFORE_CRASH": str(int(recovery_case == "canceled"))}
            first = subprocess.run([*base, "-c", crash, *args], input="写入 result.txt\n", cwd=workspace, env=first_env,
                                   capture_output=True, encoding="utf-8", timeout=35)
            assert first.returncode == 37, first.stdout + first.stderr
            assert target.read_text(encoding="utf-8").strip() == "expected version"
            session, = (home / ".ruocun" / "sessions").glob("*/*/session.db")
            if recovery_case == "conflict":
                target.write_text("another editor's version", encoding="utf-8")
            if recovery_case == "permissions_changed":
                args[-1] = "default"
            if recovery_case == "read_denied":
                args.extend(["--deny", "Read"])
            if recovery_case in {"double_crash", "double_conflict"}:
                during_startup = """
import os, runpy
from ruocun.agent.session_scheduler import SessionScheduler
recover = SessionScheduler.recover
async def crash_during_recovery(self, state, *, resume_turn=False):
    if resume_turn:
        os._exit(38)
    await recover(self, state, resume_turn=resume_turn)
SessionScheduler.recover = crash_during_recovery
runpy.run_module('ruocun', run_name='__main__')
"""
                again = subprocess.run([*base, "-c", during_startup, *args, "--continue", session.parent.name],
                                       input="/exit\n", cwd=workspace, env=env,
                                       capture_output=True, encoding="utf-8", timeout=35)
                assert again.returncode == 38, again.stdout + again.stderr
            if recovery_case == "double_conflict":
                target.write_text("another editor's version", encoding="utf-8")
            saved_file = target.stat()
            reopened = subprocess.run([*base, "-m", "ruocun", *args, "--continue", session.parent.name],
                                      input="/exit\n", cwd=workspace, env=env,
                                      capture_output=True, encoding="utf-8", timeout=35)
        finally:
            server.shutdown()
            serving.join(timeout=5)

    assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
    if recovery_case in {"conflict", "double_conflict"}:
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "与原状态及预期结果均不一致" in reopened.stdout
        assert "/recovery resolve main write-once" in reopened.stdout
        assert target.read_text(encoding="utf-8") == "another editor's version"
        assert len(requests) == 1
    elif recovery_case == "read_denied":
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "当前读取权限不允许自动核验目标" in reopened.stdout
        assert "当前 SHA-256" not in reopened.stdout
        assert len(requests) == 1
    elif recovery_case in {"matching", "native_shell", "double_crash"}:
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "resumed from saved result" in reopened.stdout
        assert len(requests) == 2
        recovered_tool, = [message for message in requests[-1]["messages"] if message.get("role") == "tool"]
        assert recovered_tool["tool_call_id"] == "write-once"
        assert ("退出码 0" if shell else "目标文件内容已核验") in recovered_tool["content"]
    else:
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert len(requests) == 1
