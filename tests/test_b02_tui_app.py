"""验证当前终端视图的展示行为。"""

import pytest


def test_tail_source_visual_rows() -> None:
    from ruocun.tui.app.app import tail
    assert tail("a\nb\nc", 5, 80) == "a\nb\nc"
    assert tail("a\nb\nc\nd", 2, 80) == "…\nc\nd"
    assert tail("0" * 25, 2, 10).startswith("…\n")
    assert tail("a" * 12 + "\n" + "b" * 12, 3, 10) == "…\n" + "b" * 12
    assert tail("a" * 12 + "\n" + "b" * 12, 3, 80) == "a" * 12 + "\n" + "b" * 12
    assert tail("道" * 5 + "\n" + "道" * 5, 2, 10) == "道" * 5 + "\n" + "道" * 5
    assert tail("道" * 5 + "\n" + "道" * 5, 1, 10) == "…\n" + "道" * 5


def test_replayed_history_displays_saved_win32_surrogate_pairs_without_mutating_messages() -> None:
    from ruocun.tui.app.app import App
    from ruocun.tui.capabilities import Capabilities

    writes = []
    app = App(writes.append, caps=Capabilities("truecolor", True, 80))
    original = "验收\ud83d\ude42"
    saved = [{"role": "user", "content": original}]
    app.restore_history(saved)
    assert "验收🙂" in "".join(writes) and "验收🙂" in app.replay()
    assert saved[0]["content"] == original


def test_app_source_reasoning_tools_diff_todo_expand() -> None:
    import json

    from ruocun.i18n.i18n import setLang
    from ruocun.tui.app.app import App
    from ruocun.tui.app.turn_details import TurnDetailsPanel
    from ruocun.tui.capabilities import Capabilities
    setLang("zh")
    writes = []
    app = App(writes.append, caps=Capabilities("none", True, 80))
    assert app.live_text(80, 24) == ""
    app.userMessage("上一轮任务")
    app.assistantDone({"content": "上一轮答复", "reasoning_content": "上一轮细节"})
    app.userMessage("本轮任务")
    app.reasoning("先看下结构\nThen check the response.")
    assert app.live_text(80, 24, tick=0).endswith("⠋ 正在思考…")
    assert len(app.live_text(80, 24).splitlines()) == 1
    panel = TurnDetailsPanel(app)
    assert "Then check the response." in panel.render(80, 24) and "上一轮" not in panel.render(80, 24)
    assert app.live_text(80, 24, tick=21).endswith("⠙ 正在思考…")
    app.content("好了")
    assert app.live_text(80, 24).endswith("⠋ 正在回复…")
    app.assistantDone({"role": "assistant", "content": "好了"})
    assert app.live_text(80, 24) == ""
    out = "".join(writes)
    assert "先看下结构" not in out and "若存 · 回复\n好了" in out
    def call(name, args):
        return {"id": "c1", "function": {"name": name, "arguments": json.dumps(args)}}
    def message(content):
        return {"role": "tool", "tool_call_id": "c1", "content": content}
    app.toolResult(call("Edit", {"path": "a.ts", "old_string": "旧行", "new_string": "新行A\n新行B"}), message("已编辑 a.ts"))
    out = "".join(writes)
    assert "a.ts (-1 +2)" in out and "+ 新行A" not in out
    app.toolStart({"name": "Read", "index": 0})
    app.toolStart({"name": "Read", "index": 1})
    assert app.live_text(80, 24).endswith("⠋ 正在读取…")
    app.toolResult(call("Read", {"path": "b.ts"}), message("B1"))
    assert app.live_text(80, 24).endswith("⠋ 正在读取…")
    app.toolResult(call("Read", {"path": "a.ts"}), message("L1\nL2\nL3"))
    assert app.live_text(80, 24) == ""
    assert "L2" not in writes[-1] and "3 行" in writes[-1]
    details = panel.render(80, 80)
    assert all(value in details for value in ("先看下结构", "- 旧行", "+ 新行A", "+ 新行B", "B1", "L2"))
    assert "上一轮" not in details
    app.toolStart({"name": "Bash", "index": 0})
    app.emit("shell_output", stream="stdout", text="".join(f"合成行-{index}\n" for index in range(45)))
    app.emit("shell_output", stream="stderr", text="合成进度")
    assert "合成进度" not in app.live_text(80, 30) and "合成进度" not in "".join(writes)
    live_details = panel.render(80, 120)
    assert "合成行-44" in live_details and "合成行-2\n" not in live_details and "[stderr] 合成进度" in live_details
    app.emit("shell_output", stream="stderr", text="开始标记" + "a" * 4600 + "结束标记")
    assert len(app.live.shell_tail) == 4096 and "开始标记" not in app.live.shell_tail
    assert app.live.shell_tail.endswith("结束标记")
    app.toolResult(call("Bash", {"command": "echo hi"}), message("hi\n[exit 0]"))
    assert "hi" in writes[-1] and "[exit 0]" not in writes[-1]
    assert "最近命令输出" not in panel.render(80, 100) and "合成进度" not in panel.render(80, 100)
    app.emit("error", text="合成运行错误")
    assert "执行失败 · 合成运行错误" in writes[-1] and "合成运行错误" in panel.render(80, 100)
    app.toolResult(call("Bash", {"command": "false"}), message("[exit 1]"))
    assert "执行失败" in writes[-1] and "[exit 1]" in writes[-1]
    app.toolResult(call("Bash", {"command": "example"}), message("[exit 7]\n[exit 0,运行 1s]"))
    assert "执行失败" not in writes[-1]
    app.toolResult(call("TodoWrite", {}), message("随便一句\n☑ 读代码\n▶ 写实现\n☐ 测试"))
    assert "1/3 已完成" in writes[-1]
    todo_view = panel.render(80, 80)
    assert all(value in todo_view for value in ("☑ 读代码", "▶ 写实现", "☐ 测试"))
    assert "随便一句" not in todo_view
    app.toolResult(call("TodoWrite", {}), message("(任务清单已清空)"))
    assert "任务清单" in writes[-1] and all(icon not in writes[-1] for icon in "☑▶☐")

    app.toolResult(call("Grep", {"pattern": "synthetic"}), message("\n".join(f"回包行 {i}" for i in range(1, 11))))
    assert len(writes[-1].splitlines()) == 1 and "回包行" not in writes[-1]
    assert "回包行 10" in panel.render(80, 100)
    panel.render(30, 14)
    for _ in range(25):
        panel.handle("pagedown", 14)
    assert "回包行 10" in panel.render(30, 14)
    app.userMessage("下一轮任务")
    assert "本轮暂无步骤" in panel.render(80, 24)
    assert "读代码" not in panel.render(80, 24)


@pytest.mark.parametrize("owned", [False, True])
def test_source_resize_replays_only_owned_and_keeps_draft(owned) -> None:
    import asyncio
    from types import SimpleNamespace

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from ruocun.agent.input_broker import InputBroker

    class Output(DummyOutput):
        columns = 80
        def __init__(self):
            self.parts = []
            self.up = 0
            self.erasures = []
            self.cursor_x = 15  # Border, input prefix, then the 12-character draft.
        def get_size(self):
            return Size(rows=30, columns=self.columns)
        def write(self, data):
            self.parts.append(data)
        def write_raw(self, data):
            self.parts.append(data)
        def cursor_up(self, amount):
            self.up += amount
        def erase_down(self):
            self.erasures.append((self.columns, self.up))
            self.up = 0
        def get_win32_screen_buffer_info(self):
            return SimpleNamespace(dwCursorPosition=SimpleNamespace(X=self.cursor_x, Y=20),
                                   srWindow=SimpleNamespace(Top=5))

    async def scenario():
        output = Output()
        async def pause():
            pass
        with create_pipe_input() as pipe:
            broker = InputBroker(on_pause=pause, input=pipe, output=output)
            broker.configure_terminal({"WT_SESSION": "synthetic"}, owned_viewport=owned)
            draft_painted = asyncio.Event()

            def after_render(app):
                screen = app.renderer.last_rendered_screen
                if (screen is not None and broker.buffer.text == "queued draft"
                        and screen.get_cursor_position(app.layout.current_window).x == 15):
                    draft_painted.set()

            broker.app.after_render += after_render
            await broker.start()
            try:
                await broker.write("startup ", end="")
                await broker.write("display")
                broker.emit_event("assistant_done", message={"role": "assistant", "content": "completed history"})
                await broker.drain_render()
                broker.post_notification("notification between turns")
                broker.emit_event("assistant_done", message={"role": "assistant", "content": "next completed answer"})
                await broker.drain_render()
                broker.emit_event("content", text="in-flight response")
                pipe.send_text("queued draft")
                async with asyncio.timeout(3):
                    # Fake Win32 X describes the painted draft cursor, not the buffer during input processing.
                    await draft_painted.wait()
                    cursor = broker.buffer.cursor_position
                    for columns in (40, 56, 36):
                        draft_painted.clear()
                        output.up = 0
                        if columns == 36:
                            output.cursor_x = 0  # Unmatched host geometry leaves the ordinary renderer in charge.
                        output.columns = columns
                        broker.app.invalidate()
                        if owned:
                            await asyncio.sleep(.03)  # Keep the resize events in the same debounce window.
                        else:
                            await draft_painted.wait()
                if owned:
                    await asyncio.sleep(.3)
                assert broker.buffer.text == "queued draft" and broker.buffer.cursor_position == cursor
                frame = "".join(output.parts)
                assert "completed history" in frame and "in-flight response" not in frame
                assert ("\x1b[3J" in frame) is owned
                if owned:
                    assert frame.count("\x1b[3J") == 1
                    rebuilt = frame.split("\x1b[3J", 1)[1]
                    expected = ("startup display", "completed history", "notification between turns", "next completed answer")
                    assert all(rebuilt.count(item) == 1 for item in expected)
                    assert [rebuilt.index(item) for item in expected] == sorted(rebuilt.index(item) for item in expected)
                    await broker.replace_history([{"role": "assistant", "content": "replacement history"}])
                    rebuilt = "".join(output.parts).rsplit("\x1b[3J", 1)[1]
                    assert "replacement history" in rebuilt and all(item not in rebuilt for item in expected)
                    assert broker.buffer.text == "queued draft" and broker.buffer.cursor_position == cursor
                else:
                    # At 40 columns the previous 80-cell frame border becomes two physical rows.
                    # A single activity row and the border precede the draft cursor.
                    assert next(up for columns, up in output.erasures if columns == 40) == 3
                    assert next(up for columns, up in output.erasures if columns == 36) == 2
            finally:
                await broker.close()
    asyncio.run(scenario())


def test_source_background_same_reader_and_preserved_input() -> None:
    import asyncio

    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from ruocun.agent.input_broker import InputBroker
    from ruocun.tui.background import bgFromEnv
    assert bgFromEnv({"RUOCUN_THEME": "light", "COLORFGBG": "15;0"}) == "light"
    assert bgFromEnv({"RUOCUN_THEME": "dark", "COLORFGBG": "0;15"}) == "dark"
    assert [bgFromEnv({"COLORFGBG": value}) for value in ("0;15", "0;7", "15;0")] == ["light", "light", "dark"]
    assert bgFromEnv({}) is None
    async def scenario():
        with create_pipe_input() as pipe:
            class Output(DummyOutput):
                def write_raw(self, value):
                    if "\x1b]11;?\x07" in value:
                        asyncio.get_running_loop().call_soon(pipe.send_text, "\x1b]11;rgb:ffff/ffff/")
                        asyncio.get_running_loop().call_later(.01, pipe.send_text, "ffff\x07合成草稿")
            async def pause():
                pass
            broker = InputBroker(on_pause=pause, input=pipe, output=Output())
            broker.configure_terminal({})
            await broker.start()
            try:
                assert broker.background == "light"
                async with asyncio.timeout(2):
                    while broker.buffer.text != "合成草稿":
                        await asyncio.sleep(.01)
            finally:
                await broker.close()
    asyncio.run(scenario())


def test_ctrl_o_opens_only_this_turn_and_yields_to_approval() -> None:
    import asyncio

    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from ruocun.agent.input_broker import InputBroker
    from ruocun.i18n.i18n import setLang

    async def wait_for(condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(.01)

    async def scenario():
        setLang("zh")
        async def pause():
            pass
        with create_pipe_input() as pipe:
            broker = InputBroker(on_pause=pause, input=pipe, output=DummyOutput())
            broker.configure_terminal({"RUOCUN_THEME": "dark"})
            await broker.start()
            try:
                broker.emit_event("user_message", text="历史输入")
                broker.emit_event("assistant_done", message={"content": "历史答复"})
                broker.emit_event("user_message", text="当前输入")
                broker.emit_event("reasoning", text="合成步骤")
                await broker.drain_render()
                pipe.send_text("draft\x0f")
                await wait_for(broker._panel_active)
                assert "合成步骤" in broker._panel_text() and "历史" not in broker._panel_text()
                answer = asyncio.create_task(broker.approval_prompt([{
                    "id": "example", "toolName": "Write", "summary": "合成文件", "capability": "write",
                }]))
                await wait_for(lambda: broker._approval is not None)
                assert "等待你的批准" == broker._status_text() and "合成文件" in broker._dialog_text()
                pipe.send_text("n")
                assert await asyncio.wait_for(answer, 3) == {"example": "deny"}
                assert broker._panel_active()
                pipe.send_text("\x0f")
                await wait_for(lambda: not broker._panel_active())
                assert broker.buffer.text == "draft" and broker._submissions.empty()
            finally:
                await broker.close()
    asyncio.run(scenario())


def test_host_approval_keyboard_can_review_full_command_and_destination_before_allowing_once() -> None:
    import asyncio

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from ruocun.agent.input_broker import InputBroker
    from ruocun.i18n.i18n import setLang

    class Output(DummyOutput):
        def get_size(self):
            return Size(rows=21, columns=51)

    async def wait_for(condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(.01)

    async def scenario():
        setLang("zh")
        command = "python report.py " + " ".join(f"--column=field_{n:03}" for n in range(70))
        summary = ("仅本次在宿主执行，子进程将使用当前系统用户权限。\n任务 export-a\n工作目录 D:\\project\n"
                   f"$ {command}\n标准输出新文件：D:\\报告\\逐项核对\\result.json")
        expected = summary.replace("\n", "")
        with create_pipe_input() as pipe:
            broker = InputBroker(on_pause=lambda: asyncio.sleep(0), input=pipe, output=Output())
            broker.configure_terminal({"RUOCUN_THEME": "dark"})
            await broker.start()
            try:
                approval = asyncio.create_task(broker.approval_prompt([{
                    "id": "report", "toolName": "Bash", "summary": summary, "capability": "exec",
                    "noPersist": True, "onceOnly": True,
                }]))
                await wait_for(lambda: broker._approval is not None)
                first = broker._dialog_text()
                assert "当前系统用户权限" in first and "PgUp/PgDn" in first and "[a]" not in first
                pipe.send_text("a\x1b[B")
                await wait_for(lambda: broker._dialog_text() != first)
                assert not approval.done()
                pipe.send_text("\x1b[A")
                await wait_for(lambda: broker._dialog_text() == first)
                covered = 0
                while covered < len(expected):
                    current = broker._dialog_text()
                    content = "".join(line[2:] for line in current.splitlines() if line.startswith("  "))
                    start = expected.index(content)
                    assert start <= covered < start + len(content)
                    covered = start + len(content)
                    if covered < len(expected):
                        pipe.send_text("\x1b[6~")
                        await wait_for(lambda: broker._dialog_text() != current)
                assert "result.json" in content and not approval.done()
                pipe.send_text("\x1b[5~")
                await wait_for(lambda: broker._dialog_text() != current)
                pipe.send_text("y")
                assert await asyncio.wait_for(approval, 3) == {"report": "once"}
            finally:
                await broker.close()

    asyncio.run(scenario())


def test_usage_footer_preserves_scope_precision_and_coverage_at_narrow_widths() -> None:
    from ruocun.i18n.i18n import setLang
    from ruocun.tui.app.status import render_status
    from ruocun.tui.width import displayWidth

    setLang("zh")
    info = {"model": "gateway/example", "contextUsed": 500, "contextWindow": 1000, "branch": "synthetic"}
    def footer(session, turn, width):
        return "".join(value for _, value in render_status({**info, "usageSession": session, "usageTurn": turn}, width))

    assert "会话缓存命中 — · 本轮估算 —" in footer({"requestCount": 0}, None, 100)
    assert "¥" not in footer({"unavailable": True}, {"unavailable": True}, 80)
    assert "统计不可用" in footer({"unavailable": True}, {"unavailable": True}, 80)
    partial = {"requestCount": 3, "knownCacheRequests": 2, "cachePercent": 87.432}
    cost = {"requestCount": 3, "costCNY": 0.000000028, "pendingRequests": 1, "settling": True}
    narrow = footer(partial, cost, 38)
    assert "87.43% 部分 2/3" in narrow and "¥0.000000028 已知小计 结算中" in narrow
    assert "example" not in narrow and all(displayWidth(line) <= 38 for line in narrow.splitlines())
    zero = footer({"requestCount": 1, "knownCacheRequests": 1, "cachePercent": 0.0},
                  {"requestCount": 1, "costCNY": 0.0}, 80)
    assert "0%" in zero and "¥0.00" in zero and "部分" not in zero
    assert "未上报" in footer({"requestCount": 1, "knownCacheRequests": 0}, None, 80)
    assert "待回报" in footer({"requestCount": 1, "pendingRequests": 1}, None, 80)
    shared_only = footer(None, {"requestCount": 0, "costCNY": 0.0, "sharedCostRequests": 1}, 80)
    assert "另有共用费用" in shared_only and "¥0" not in shared_only
    assert "¥0.14 已知小计 另有共用费用" in footer(None, {"requestCount": 2, "costCNY": .14, "sharedCostRequests": 1}, 80)
    assert "100%" not in footer({"requestCount": 1, "knownCacheRequests": 1, "cachePercent": 99.9999}, None, 80)
    fallback = "".join(value for _, value in render_status({**info, "costCNY": .5}, 160))
    assert "本轮估算 —" in fallback and "会话估算 ¥0.50" in fallback
