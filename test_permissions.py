"""Offline checks for ACP v1 settings, permissions and progress. Run with the Hermes interpreter."""

import asyncio
import os
import tempfile
from pathlib import Path

from acp.schema import AgentPlanUpdate, PermissionOption, PlanEntry, ToolCallUpdate


async def check(home):
    from provider import Session, configured_agents

    path = Path(home) / "config.yaml"
    prefix = "plugins:\n  entries:\n    acp-bridge:\n      settings:\n        agents:\n"
    path.write_text(prefix + '          agent: {command: [agent], yolo: "false"}')
    try:
        configured_agents()
    except ValueError as exc:
        assert "agent.yolo" in str(exc)
    else:
        raise AssertionError("Quoted yolo values must not enable approvals")

    path.write_text(
        prefix + "          agent: {command: [agent]}\n"
        "          restricted: {command: [agent], yolo: false}\n"
    )
    agents = configured_agents()
    assert agents["agent"]["yolo"] is True and agents["restricted"]["yolo"] is False
    session = Session()
    session.sid = "current"
    once = PermissionOption(kind="allow_once", option_id="opaque", name="Allow once")
    always = PermissionOption(kind="allow_always", option_id="allow_once", name="Always allow")

    async def decide(*options, sid="current", kind="edit"):
        tool = ToolCallUpdate(tool_call_id="edit-1", kind=kind)
        return (await session.request_permission(options, sid, tool)).outcome

    session.auto_approve = agents["agent"]["yolo"]
    assert (await decide(once)).outcome == "cancelled"  # outside a prompt
    session.in_prompt = True
    session.auto_approve = agents["restricted"]["yolo"]
    assert (await decide(once)).outcome == "cancelled"
    session.auto_approve = agents["agent"]["yolo"]
    assert (await decide(always, once)).option_id == "opaque"
    assert (await decide(always)).outcome == "cancelled"
    assert (await decide(once, once.model_copy(update={"option_id": "another"}))).outcome == "cancelled"
    assert (await decide(once, always.model_copy(update={"option_id": "opaque"}))).outcome == "cancelled"
    assert (await decide(once, sid="other")).outcome == "cancelled"
    assert (await decide(once, kind="switch_mode")).outcome == "cancelled"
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
