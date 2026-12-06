"""按代理身份和作用域组织记忆目录，并把相应目录挂到若存的原生状态根下。"""
from pathlib import Path, PureWindowsPath

from ..memory.identity import agentDirectory

_NOTES = {
    "user": "- 用户范围。只留在其它项目中也成立的事实。",
    "project": "- 项目范围。文件由版本控制共享，内容限于本项目。",
    "local": "- 本地范围。内容只用于当前检出，不进入版本控制。",
}


def agentMemoryPrompt(agent_type: str, scope: str, workspace: Path, user_root: Path) -> str:
    name = agent_type.replace(":", "-")
    if (not name or name in {".", ".."} or name.rstrip(". ") != name
            or any(ord(char) < 32 or char in '/\\<>"|?*' for char in name) or PureWindowsPath(name).is_reserved()):
        raise ValueError("代理名称无法安全用作记忆目录。")
    if scope not in _NOTES:
        raise ValueError("代理记忆范围无效，应为 user、project 或 local。")
    directory = agentDirectory(workspace, user_root, name, scope)
    return f"""## 子代理长期记录

记录目录为 {directory / 'records'}。使用 MemoryRead、MemoryWrite、MemoryFeedback，
复用范围过滤、来源检查、忘记标记与独立验证统计。旧 memory.md 不会自动导入。

每行留一条将来可用的发现，例如稳定的目录约定、决定的理由、复现后确认的修复或用户明确的偏好。省去临时进度和从当前文件一眼可查的内容。
{_NOTES[scope]}"""
