"""Offline ACP v1 permission policy check. Run with the Hermes interpreter."""

import asyncio
import os
import tempfile
from pathlib import Path

from acp.schema import PermissionOption, ToolCallUpdate


async def check(home):
    from provider import Session, configured_agents

    path = Path(home) / "acp-bridge.yaml"
    path.write_text('agent: {command: [agent], yolo: "false"}')
    try:
        configured_agents()
    except ValueError as exc:
        assert "agent.yolo" in str(exc)
    else:
        raise AssertionError("Quoted yolo values must not enable approvals")

    path.write_text("agent: {command: [agent], yolo: true}")
    session = Session()
    session.sid = "current"
    once = PermissionOption(kind="allow_once", option_id="opaque", name="Allow once")
    always = PermissionOption(kind="allow_always", option_id="allow_once", name="Always allow")

    async def decide(*options, sid="current", kind="edit"):
        tool = ToolCallUpdate(tool_call_id="edit-1", kind=kind)
        return (await session.request_permission(options, sid, tool)).outcome

    assert (await decide(once)).outcome == "cancelled"
    session.auto_approve = configured_agents()["agent"]["yolo"]
    assert (await decide(always, once)).option_id == "opaque"
    assert (await decide(always)).outcome == "cancelled"
    assert (await decide(once, once.model_copy(update={"option_id": "another"}))).outcome == "cancelled"
    assert (await decide(once, always.model_copy(update={"option_id": "opaque"}))).outcome == "cancelled"
    assert (await decide(once, sid="other")).outcome == "cancelled"
    assert (await decide(once, kind="switch_mode")).outcome == "cancelled"
    await session.cancel()
    assert (await decide(once)).outcome == "cancelled"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        os.environ["HERMES_HOME"] = home
        asyncio.run(check(home))
        print("PASS ACP permission policy")
