import os

import pytest

from ruocun.tools.file_recovery import readRecoveryText


def test_recovery_read_is_limited_to_permitted_workspace_text(tmp_path):
    workspace = (tmp_path / "work").resolve()
    workspace.mkdir()
    external = tmp_path / "private.txt"
    external.write_text("outside", encoding="utf-8")
    os.link(external, workspace / "hardlink.txt")
    (workspace / ".env").write_text("SYNTHETIC_PRIVATE=1", encoding="utf-8")
    (workspace / "denied.txt").write_text("denied", encoding="utf-8")
    (workspace / "binary.bin").write_bytes(b"\x89\0\x88")

    def permitted(path):
        return path != "denied.txt"

    for path in (str(external), "../private.txt", "hardlink.txt", ".env", "denied.txt", "binary.bin"):
        with pytest.raises(ValueError):
            readRecoveryText(path, workspace, permitted, 100)


def test_recovery_read_truncates_text_without_splitting_multibyte_character(tmp_path):
    workspace = tmp_path.resolve()
    (workspace / "result.txt").write_text("结果", encoding="utf-8")
    (workspace / "powershell.txt").write_text("检查完成", encoding="utf-16")

    assert readRecoveryText("result.txt", workspace, lambda _: True, 4) == "结\n[文件较大，只显示开头]"
    assert readRecoveryText("powershell.txt", workspace, lambda _: True, 100) == "检查完成"
