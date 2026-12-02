"""用真实 Git 和合成接收仓库验证单分支推送及拒绝覆盖。"""
import asyncio
import json
import socket

from ruocun.agent.runtime import _registry
from ruocun.agent.worktree import GitCommand
from ruocun.config.compat import Compatibility
from ruocun.permissions.runtime import createPermissionRuntime
from ruocun.permissions.settings import emptyPermissions
from ruocun.session.session import Session
from ruocun.tools.types import ToolContext


def test_requested_branch_push_binds_remote_url_and_commit_without_force(tmp_path, monkeypatch):
    repo, receiver = tmp_path / "project", tmp_path / "fixture.git"
    repo.mkdir()
    git = GitCommand(isolated=True)
    git.run(tmp_path, ["init", "--bare", str(receiver)])
    git.run(repo, ["init", "-b", "topic"])
    (repo / "sample.txt").write_text("fixture", encoding="utf-8")
    git.run(repo, ["add", "sample.txt"])
    git.run(repo, ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture"])
    commit = git.read(repo, "rev-parse", "HEAD")
    url = "https://example.invalid/fixture.git"
    git.run(repo, ["remote", "add", "origin", url])

    # 测试的网络对端由本地裸仓库代替。其余校验、分支传输及回读均走 Git。
    original = GitCommand.run
    def local_peer(self, cwd, args, **kwargs):
        if url in args:
            args = ["-c", "protocol.file.allow=always", *(str(receiver) if part == url else part for part in args)]
            self.environment["GIT_ALLOW_PROTOCOL"] = "file"
        return original(self, cwd, args, **kwargs)

    monkeypatch.setattr(GitCommand, "run", local_peer)
    address = "93.184.216.34"
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
    ])
    async def scenario():
        nonlocal address
        prompts = []
        async def prompt(batch):
            prompts.extend(batch)
            return {r["id"]: "deny" for r in batch}
        runtime = await createPermissionRuntime(repo, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
                                                 emptyPermissions(), input, interactive=True, env={}, approvalPrompt=prompt)
        runtime.acceptUserInput("push-task", "把当前分支推送到 origin")
        registry = _registry()
        tool = registry.get("PushBranch")
        assert tool is not None
        args = {"remote": "origin", "url": url, "branch": "topic", "commit": commit}
        raw = json.dumps(args)
        assert await runtime.authorize(tool, raw)
        ctx = ToolContext(str(repo))
        assert "已推送" in await registry.dispatch(tool.name, raw, ctx)
        assert git.read(receiver, "rev-parse", "refs/heads/topic") == commit
        assert "已有" in await registry.dispatch(tool.name, raw, ctx)
        assert not prompts
        wrong = json.dumps({**args, "url": "https://elsewhere.invalid/different.git"})
        assert "Error:" in await registry.dispatch(tool.name, wrong, ctx)
        remote_ahead = git.read(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                "commit-tree", "HEAD^{tree}", "-p", commit, "-m", "receiver work")
        original(git, repo, ["push", str(receiver), f"{remote_ahead}:refs/heads/topic"])
        assert remote_ahead in await registry.dispatch(tool.name, raw, ctx)
        assert git.read(receiver, "rev-parse", "refs/heads/topic") == remote_ahead
        force = json.dumps({**args, "expectedRemoteCommit": remote_ahead})
        assert not await runtime.authorize(tool, force)
        runtime.acceptUserInput("accepted-overwrite", f"把当前分支强制推送到 origin，覆盖远端提交 {remote_ahead}")
        assert await runtime.authorize(tool, force)
        assert "已推送" in await registry.dispatch(tool.name, force, ctx)
        assert git.read(receiver, "rev-parse", "refs/heads/topic") == commit
        address = "127.0.0.1"
        assert "公网" in await registry.dispatch(tool.name, raw, ctx)

    asyncio.run(scenario())
