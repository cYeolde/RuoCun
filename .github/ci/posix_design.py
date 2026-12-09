"""Check the source adapters on POSIX without claiming a POSIX product install."""

import ast
import asyncio
import os
import sys
import threading
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "src"
sys.path.insert(0, str(SOURCE))


def main() -> int:
    from ruocun import __version__
    from ruocun.cli import main as cli
    from ruocun.platform.process_tree import run_foreground_plan
    from ruocun.platform.sandbox import sandboxSpawn
    from ruocun.platform.shell_plan import buildShellPlan
    from ruocun.tools.sandbox import prepareShellExecutionPlan
    from ruocun.tools.types import ToolContext, ToolRejected

    assert sys.platform in {"linux", "darwin"} and sys.version_info[:2] >= (3, 11)
    paths = sorted((SOURCE / "ruocun").rglob("*.py"))
    for path in paths:
        tree = ast.parse(path.read_bytes(), filename=str(path), feature_version=(3, 11))
        compile(tree, str(path), "exec")
    package = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))
    assert package["project"]["requires-python"] == "==3.11.*"
    assert '"py311-none-win_amd64"' in (REPO / "hatch_build.py").read_text("utf-8")
    assert cli(["--version"]) == cli(["--help"]) == 0
    with TemporaryDirectory(prefix=".shell-boundary-", dir=REPO) as tmp:
        root = Path(tmp).resolve()
        workspace = root / "project"
        workspace.mkdir()
        (root / "neighbor.txt").write_text("synthetic", encoding="utf-8")
        (workspace / ".env").write_text("fixture-private", encoding="utf-8")
        command = ("printf '合成 POSIX 🙂' > accepted.txt && printf ok > \"$TMPDIR/writable\" && "
                   "test -z \"$SYNTHETIC_API_KEY\" && "
                   "test -z \"$(cat .env 2>/dev/null)\" && ! cat ../neighbor.txt 2>/dev/null && "
                   "! (printf outside > ../blocked.txt) 2>/dev/null")
        plan = buildShellPlan(command, str(workspace), environ={"HOME": tmp, "PATH": "/usr/bin:/bin",
                                                               "SYNTHETIC_API_KEY": "fixture"})
        context = ToolContext(str(workspace), sandboxEnabled=True)
        if "error" in sandboxSpawn(command, str(workspace)):
            try:
                asyncio.run(prepareShellExecutionPlan(plan, context))
            except ToolRejected as error:
                raise SystemExit(f"Native acceptance requires a working system sandbox: {error}") from error
            else:
                raise AssertionError("Shell executed without the selected system backend")
        else:
            execution = asyncio.run(prepareShellExecutionPlan(plan, context))
            result = run_foreground_plan(execution, threading.Event())
            assert result.code == 0, (result.code, result.stderr)
            assert (workspace / "accepted.txt").read_text() == "合成 POSIX 🙂"
            assert not (root / "blocked.txt").exists()
            print("Native shell permitted project writes and hid private and neighboring inputs.")
    print(f"{sys.platform} / Python {sys.version.split()[0]}: {len(paths)} files passed Python 3.11 grammar and compile.")
    print(f"Source CLI {__version__}; POSIX sandbox routing checked.")
    print("Windows x64 wheel tag checked; POSIX package install and product runtime are outside this design check.")
    assert not os.environ.get("PYTHONPATH")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
