"""Offline checks for ACP v1 settings, permissions and progress. Run with the Hermes interpreter."""

import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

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
    session.cwd = home
    await check_activity(session)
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
    session.child = SimpleNamespace(
        tool_progress_callback=lambda event, name, preview, _: previews.append(preview)
    )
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


async def check_activity(session):
    events = []
    session.in_prompt = True
    session.child = SimpleNamespace(
        _current_tool=None, tool_progress_callback=lambda *a, **kw: events.append((a, kw))
    )
    edit = start_tool_call("a", "private title", kind="edit", raw_input={"content": "private patch"})
    await session.session_update("other", edit)
    assert not events and session.activity == (None, None)
    await session.session_update("current", edit)
    await session.session_update("current", update_tool_call("a", raw_input={"filePath": "src/main.py"}))
    assert session.activity == ("acp.edit", "src/main.py") and "src/main.py" in events[-1][0][2]
    run = start_tool_call("b", "Run", kind="execute", raw_input={"cmd": ["git", "status", "--short"]})
    await session.session_update("current", run)
    await session.session_update("current", update_tool_call("b", status="in_progress"))
    assert session.activity == ("acp.execute", "git status --short")
    assert sum(args[0] == "tool.started" for args, _ in events) == 2
    assert session.child._current_tool == "acp.execute" and events[-1][0][2] == "git status --short"
    failed = update_tool_call("b", status="failed", raw_output="private error")
    await session.session_update("current", failed)
    assert events[-1][1]["is_error"] and session.child._current_tool == "acp.edit"
    assert session.activity == ("acp.edit", "src/main.py")
    await session.session_update("current", update_tool_call("a", status="completed"))
    assert events[-1][1]["result"] == "src/main.py" and session.child._current_tool is None
    await session.session_update("current", update_tool_call("a", raw_output="private output"))
    assert session.activity == (None, None) and len(events) == 5
    for kind, args, expected in (
        ("execute", {"CommandLine": "sleep 4", "toolSummary": "private"}, "sleep …"),
        ("read", {"Path": "/private/config.txt"}, "config.txt"),
    ):
        call = start_tool_call(kind, "private", kind=kind, raw_input=args)
        await session.session_update("current", call)
        assert session.activity == (f"acp.{kind}", expected)
        await session.session_update("current", update_tool_call(kind, status="completed"))
    for command in (
        "app --token private",
        "cargo login private",
        "git commit -m private",
        "echo private | app",
        "echo\nprivate",
        [None],
        "x" * 5000,
    ):
        call = start_tool_call("c", "private", kind="execute", raw_input={"command": command})
        await session.session_update("current", call)
        assert "private" not in str(session.activity) and len(session.activity[1] or "") <= 120
        await session.session_update("current", update_tool_call("c", status="completed"))
    assert "private" not in str(events)
    session.in_prompt = False
    session.child = None


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        os.environ["HERMES_HOME"] = home
        asyncio.run(check(home))
        print("PASS ACP settings, permission policy, plans, concurrent tools and preview filtering")
