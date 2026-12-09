"""提供进入计划模式和请求批准计划的两个工具。实际模式由当前回合提供的入口切换。"""
from typing import Any

from .schema import objectSchema
from .types import Tool, ToolContext


async def _enter(_args: dict[str, Any], ctx: ToolContext) -> str:
    if ctx.setMode is None:
        return "当前环境不支持模式切换。"
    if ctx.headless:
        return "无人值守（headless）会话无法接收退出规划所需的用户确认。本次未切换模式，请在已有授权内推进并说明结果。"
    ctx.setMode("plan")
    return "已进入规划模式(只读)。探索代码库、设计方案,完成后用 ExitPlanMode 退出。"


async def _exit(_args: dict[str, Any], ctx: ToolContext) -> str:
    if ctx.setMode is None:
        return "当前环境不支持模式切换。"
    if ctx.headless or ctx.askChoice is None or ctx.planExitMode is None:
        return "退出只读规划需要用户批准。当前会话继续保持规划模式。"
    mode = ctx.planExitMode()
    label = "全权放行（bypassPermissions）" if mode == "bypassPermissions" else mode
    approve = f"批准，以 {label} 模式开始实施"
    answer = await ctx.askChoice("是否批准当前方案？", [approve, "继续讨论"])
    if answer != approve:
        return f"用户选择继续规划（{answer}）。"
    ctx.setMode("normal")
    return f"已批准方案，当前实施模式为 {label}。"


enterPlanModeTool = Tool(
    name="EnterPlanMode",
    description=(
        "进入只读规划模式，先了解项目、确定改动范围并写好可验收的方案。方案完成时用 ExitPlanMode 提交给用户，获准后开始实现。"
    ),
    descriptionEn=(
        "Start read-only planning. Inspect the project and prepare an actionable plan with "
        "verification steps. Submit it with ExitPlanMode and wait for approval before "
        "implementation."
    ),
    capability="plan", shouldDefer=True,
    schema=objectSchema({}, []), handler=_enter,
)

exitPlanModeTool = Tool(
    name="ExitPlanMode",
    description="在交互会话中提交当前规划，获准后退出规划模式。",
    descriptionEn="Submit the current plan for approval in an interactive session and leave planning mode when approved.",
    capability="plan", shouldDefer=True,
    schema=objectSchema({}, []), handler=_exit,
)
