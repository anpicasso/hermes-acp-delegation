"""Offline checks for ACP v1 settings, permissions and progress. Run with the Hermes interpreter."""

import asyncio
import os
import tempfile
from pathlib import Path

from acp import start_tool_call, update_tool_call
from acp.schema import AgentPlanUpdate, PermissionOption, PlanEntry, ToolCallUpdate


async def check(home):
    from plugin import Session, configured_agents

    path = Path(home) / "config.yaml"
    prefix = "plugins:\n  entries:\n    acp-delegation:\n      settings:\n        agents:\n"
    path.write_text(prefix + '          agent: {command: [agent], yolo: "false"}')
    try:
        configured_agents()
    except ValueError as exc:
        assert "agent.yolo" in str(exc)
    else:
        raise AssertionError("Quoted yolo values must not enable approvals")

    path.write_text(
        prefix + "          agent: {command: [agent]}\n"
        "          trusted: {command: [agent], yolo: true}\n"
        "          restricted: {command: [agent], yolo: false}\n"
    )
    agents = configured_agents()
    assert agents["trusted"]["yolo"] is True
    session = Session()
    session.sid = "current"
    once = PermissionOption(kind="allow_once", option_id="opaque", name="Allow once")
    always = PermissionOption(kind="allow_always", option_id="allow_once", name="Always allow")

    async def decide(*options, sid="current", kind="edit", key="edit-1"):
        tool = ToolCallUpdate(tool_call_id=key, kind=kind)
        return (await session.request_permission(options, sid, tool)).outcome

    session.auto_approve = agents["trusted"]["yolo"]
    assert (await decide(once)).outcome == "cancelled"  # outside a prompt
    session.in_prompt = True
    for alias in ("agent", "restricted"):
        session.auto_approve = agents[alias]["yolo"]
        assert session.auto_approve is False
        assert (await decide(once)).outcome == "cancelled"
    session.auto_approve = agents["trusted"]["yolo"]
    assert (await decide(always, once)).option_id == "opaque"
    assert (await decide(always)).outcome == "cancelled"
    assert (await decide(once, once.model_copy(update={"option_id": "another"}))).outcome == "cancelled"
    assert (await decide(once, always.model_copy(update={"option_id": "opaque"}))).outcome == "cancelled"
    assert (await decide(once, sid="other")).outcome == "cancelled"
    assert (await decide(once, kind="switch_mode", key="direct")).outcome == "cancelled"
    assert (await decide(once, kind=None, key="unknown")).outcome == "cancelled"
    await session.session_update("current", start_tool_call("mode", "Change", kind="switch_mode"))
    assert (await decide(once, kind=None, key="mode")).outcome == "cancelled"
    assert (await decide(once, key="mode")).outcome == "cancelled"
    await session.session_update("current", start_tool_call("file", "Write", kind="edit"))
    assert (await decide(once, kind=None, key="file")).option_id == "opaque"
    await session.session_update("current", update_tool_call("file", kind="switch_mode"))
    assert (await decide(once, key="file")).outcome == "cancelled"
    previews = []
    session.progress = lambda event, name, preview, _: previews.append(preview)
    plan = AgentPlanUpdate(
        session_update="plan",
        entries=[
            PlanEntry(content="Read", priority="medium", status="completed"),
            PlanEntry(content="Fix", priority="high", status="in_progress"),
            PlanEntry(content="Check", priority="low", status="pending"),
        ],
    )
    for sid in ("other", "current", "current"):
        await session.session_update(sid, plan)
    await session.session_update("current", AgentPlanUpdate(session_update="plan", entries=[]))
    assert [p.strip() for p in previews] == ["[ACP Plan 1/3] ✓ Read | → Fix | ○ Check", "[ACP Plan 0/0]"]
    assert session.plan == [] and not session.text
    await session.cancel()
    assert (await decide(once)).outcome == "cancelled"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        os.environ["HERMES_HOME"] = home
        asyncio.run(check(home))
        print("PASS ACP settings, permission policy and plan snapshots")
