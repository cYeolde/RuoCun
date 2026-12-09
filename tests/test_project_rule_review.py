import asyncio
import json

from ruocun.config.compat import Compatibility
from ruocun.permissions.runtime import createPermissionRuntime
from ruocun.permissions.settings import emptyPermissions
from ruocun.session.session import Session
from ruocun.tools.write_file import writeFileTool


def test_only_the_displayed_project_grants_can_approve_a_tool_call(tmp_path):
    async def scenario():
        root = tmp_path / "project"
        settings = root / ".ruocun" / "settings.json"
        settings.parent.mkdir(parents=True)

        async def decline(_):
            return "n"

        async def start():
            return await createPermissionRuntime(
                root, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
                {**emptyPermissions(), "defaultMode": "default"}, decline,
                interactive=False, projectTrusted=True, env={"ProgramData": str(tmp_path / "program")},
            )

        def edit(rules):
            settings.write_text(json.dumps({"permissions": {"allow": rules}}), encoding="utf-8")

        edit(["Write(one.txt)"])
        runtime = await start()
        assert not await runtime.authorize(writeFileTool, '{"path":"one.txt","content":"synthetic"}')
        review = await runtime.command("/permissions review")
        assert "Write(one.txt)" in review
        approve = review.splitlines()[-1]
        edit(["Write(one.txt)", "Write(two.txt)"])
        assert "变更" in await runtime.command(approve)
        assert not await runtime.authorize(writeFileTool, '{"path":"two.txt","content":"synthetic"}')
        review = await runtime.command("/permissions review")
        await runtime.command(review.splitlines()[-1])
        resumed = await start()
        assert await resumed.authorize(writeFileTool, '{"path":"one.txt","content":"synthetic"}')
        edit(["Write(*)"])
        changed = await start()
        assert await changed.authorize(writeFileTool, '{"path":"one.txt","content":"synthetic"}')
        assert not await changed.authorize(writeFileTool, '{"path":"three.txt","content":"synthetic"}')

    asyncio.run(scenario())


def test_trusted_projects_restore_manual_mode_but_cannot_relax_plan_without_review(tmp_path):
    async def scenario():
        root = tmp_path / "project"
        project = root / ".ruocun/settings.json"
        local = root / ".ruocun/settings.local.json"
        project.parent.mkdir(parents=True)
        def mode(path, value):
            path.write_text(json.dumps({"permissions": {"defaultMode": value}}), encoding="utf-8")
        async def start():
            return await createPermissionRuntime(root, tmp_path / "user", Compatibility(1, ()),
                Session("", "fixture", env={}), emptyPermissions(), input, interactive=False,
                projectTrusted=True, env={"ProgramData": str(tmp_path / "program")})
        mode(project, "plan")
        mode(local, "default")
        runtime = await start()
        assert runtime.getMode() == "plan"
        project.unlink()
        local.unlink()
        await runtime.command((await runtime.command("/permissions review")).splitlines()[-1])
        mode(local, "default")
        assert (await start()).getMode() == "default"
        mode(project, "plan")
        local.unlink()
        assert (await start()).getMode() == "plan"
        mode(project, "default")
        runtime = await start()
        assert runtime.getMode() == "plan"
        await runtime.command((await runtime.command("/permissions review")).splitlines()[-1])
        assert (await start()).getMode() == "default"
        mode(project, "bypassPermissions")
        runtime = await start()
        assert runtime.getMode() == "default"
        await runtime.command((await runtime.command("/permissions review")).splitlines()[-1])
        assert (await start()).getMode() == "bypassPermissions"
        mode(project, "default")
        assert (await start()).getMode() == "default"
    asyncio.run(scenario())


def test_project_tightening_revokes_removed_allow_in_the_same_change(tmp_path):
    async def scenario():
        root = tmp_path / "project"
        config = root / ".ruocun/settings.json"
        config.parent.mkdir(parents=True)
        async def start():
            return await createPermissionRuntime(root, tmp_path / "user", Compatibility(1, ()),
                Session("", "fixture", env={}), emptyPermissions(), input, interactive=False,
                projectTrusted=True, env={"ProgramData": str(tmp_path / "program")})
        def set_config(mode, allow):
            config.write_text(json.dumps({"permissions": {"defaultMode": mode, "allow": allow}}), encoding="utf-8")
        set_config("bypassPermissions", ["Write(report.txt)"])
        runtime = await start()
        await runtime.command((await runtime.command("/permissions review")).splitlines()[-1])
        set_config("auto", ["Write(report.txt)"])
        assert (await start()).getMode() == "auto"
        set_config("default", [])
        runtime = await start()
        assert runtime.getMode() == "default"
        assert not await runtime.authorize(writeFileTool, '{"path":"report.txt","content":"fixture"}')
    asyncio.run(scenario())
