"""Check actual Git versions and distinguish report completeness from acceptance."""

import json
import os
import subprocess

from ruocun.agent.subagent_report import buildAgentReport, observeVersion


def test_report_does_not_accept_bare_success_or_invent_evidence():
    version = {"directory": "/review", "commit": "abc", "dirty": False}
    incomplete = json.loads(buildAgentReport("测试通过", version, "run-1"))
    assert incomplete["report_status"] == "incomplete"
    assert incomplete["report"]["raw_output"] == "测试通过"
    assert incomplete["missing"]
    report = {"conclusion": "找到登录入口", "checks": [
        {"entry": "login.py:20", "result": "页面走验证码接口", "source": "Read-call-7"}
    ], "unresolved": ["未执行登录测试"]}
    complete = json.loads(buildAgentReport(json.dumps(report), version, "run-1"))
    assert complete["report_status"] == "complete"
    assert complete["report"]["unresolved"] == ["未执行登录测试"]
    assert "不等于任务验收通过" in complete["acceptance"]
    report["checks"][0].pop("source")
    assert json.loads(buildAgentReport(json.dumps(report), version, "run-1"))["report_status"] == "incomplete"


def test_worktree_snapshot_exposes_uncommitted_parent_change(tmp_path):
    repo, review = tmp_path / "parent", tmp_path / "review"
    repo.mkdir()
    env = dict(os.environ)
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    git("init")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (repo / "price.txt").write_text("100")
    git("add", "price.txt")
    git("commit", "-m", "baseline")
    (repo / "price.txt").write_text("90")
    git("worktree", "add", "--detach", str(review), "HEAD")
    parent, child = observeVersion(str(repo), env), observeVersion(str(review), env)
    assert parent["commit"] == child["commit"]
    assert parent["dirty"] is True and child["dirty"] is False
    assert (review / "price.txt").read_text() == "100"
    result = json.loads(buildAgentReport("{}", child, "run-review", {"parent": parent, "child": child}))
    assert result["dispatch_context"]["parent"]["dirty"] is True
    assert result["observed_version"]["directory"] == str(review.resolve())


def test_unknown_git_version_is_not_reported_as_complete(tmp_path):
    version = observeVersion(str(tmp_path), dict(os.environ))
    assert version["commit"] is None and version["dirty"] is None
    report = {"conclusion": "未能验证", "checks": [], "unresolved": ["需要确认仓库"]}
    result = json.loads(buildAgentReport(json.dumps(report), version, "run-1"))
    assert result["report_status"] == "incomplete"
