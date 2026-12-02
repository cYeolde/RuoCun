"""把本轮已完成与进行中的步骤放在可滚动的临时面板里。"""

from prompt_toolkit.utils import get_cwidth

from ...i18n.i18n import getLang, t
from .app import App, clean_text, panel_line
from .types import TranscriptItem


def _wrap(text: str, columns: int) -> list[str]:
    rows: list[str] = []
    for line in clean_text(text).expandtabs(4).splitlines():
        start = used = 0
        for index, char in enumerate(line):
            width = get_cwidth(char)
            if used and used + width > columns:
                rows.append(line[start:index])
                start, used = index, 0
            used += width
        rows.append(line[start:])
    return rows


class TurnDetailsPanel:
    def __init__(self, view: App) -> None:
        self.view = view
        self.offset = 0
        self._start: TranscriptItem | None = None
        self._width = self._next = self._maximum = 0
        self._lang = ""
        self._completed: list[str] = []
        self._live_key: tuple[str, str, tuple[str, ...], str] | None = None
        self._live: list[str] = []

    def handle(self, key: str, rows: int) -> None:
        page = max(1, rows - 9)
        delta = {"up": -1, "down": 1, "pageup": -page, "pagedown": page}.get(key, 0)
        self.offset = max(0, min(self._maximum, self.offset + delta))

    def render(self, columns: int, rows: int) -> str:
        width = max(1, columns - 4)
        start = self.view.turn_start
        items = self.view.items
        first = items[start] if start < len(items) else None
        if self._start is not first or self._width != width or self._lang != getLang():
            if self._start is not first:
                self.offset = 0
            self._start, self._width, self._lang = first, width, getLang()
            self._next = start
            self._completed.clear()
            self._live_key = None
        for item in items[self._next:]:
            if item.kind != "user":
                self._completed.extend(_wrap(self.view.render_item(item, expanded=True).strip(), width))
        self._next = len(items)
        live = self.view.live
        key = (live.reasoning, live.content, tuple(live.tools), live.shell_tail)
        if key != self._live_key:
            self._live_key = key
            details: list[str] = []
            if live.reasoning:
                details.extend((t("ui.reasoning.label"), live.reasoning))
            if live.content:
                details.extend((t("ui.activity.replying"), live.content))
            if live.tools:
                details.append(self.view.live_text(columns, rows))
            if live.shell_tail:
                details.extend((t("ui.turn.shellTail"), live.shell_tail))
            self._live = _wrap("\n".join(details), width)
        length = len(self._completed) + len(self._live)
        page = max(1, rows - 9)
        self._maximum = max(0, length - page)
        self.offset = min(self.offset, self._maximum)
        end = min(length, self.offset + page)
        visible = self._completed[self.offset:end]
        if end > len(self._completed):
            visible.extend(self._live[max(0, self.offset - len(self._completed)):end - len(self._completed)])
        count = f" · {self.offset + 1}–{end}/{length}" if length > page else ""
        return "\n".join([panel_line(t("ui.turn.details") + count, columns),
                          *(visible or [t("ui.turn.empty")]), panel_line(t("ui.turn.navigation"), columns)])
