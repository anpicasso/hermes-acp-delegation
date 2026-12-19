"""Hermes integration check. Uses the offline peer unless given config.yaml and routes."""

# ruff: noqa: E402 -- isolate HERMES_HOME before importing Hermes
import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import patch

import yaml

if __name__ != "__main__" or len(sys.argv) == 3 or not __debug__:
    raise SystemExit("python smoke.py [-|/path/to/advanced-delegation] [config.yaml alias/model ...]")

root = Path(__file__).resolve().parent
routes = sys.argv[3:]
if routes:
    config = yaml.safe_load(Path(sys.argv[2]).read_text())
    agents = config["plugins"]["entries"]["acp-delegation"]["settings"]["agents"]
else:
    routes = ["test/m1@max"]
    agents = {
        "test": {"command": [sys.executable, "-B", str(root / "test_sessions.py"), "peer", "extension"]}
    }
work = tempfile.TemporaryDirectory(prefix="acp-smoke-")
home = Path(work.name) / "hermes"
advanced = len(sys.argv) > 1 and sys.argv[1] != "-"
sources = {"acp-delegation": root / "plugin"}
if advanced:
    sources["advanced-delegation"] = Path(sys.argv[1])
for name, source in sources.items():
    shutil.copytree(source, home / "plugins" / name, ignore=shutil.ignore_patterns(".git", "__pycache__"))
options: list[dict[str, Any]] = [
    {
        "name": model.split("/", 1)[0],
        "description": "Read a test fixture",
        "api_mode": "acp_delegation",
        "base_url": "acp-delegation://local/v1",
        "provider": "acp-delegation-" + model.partition("/")[0],
        "model": model,
        "fallback_providers": [],
    }
    for model in routes
]
selected = {o["name"]: agents[o["name"]] for o in options}
mapped = options.copy()
if advanced and len(sys.argv) < 3:
    legacy = {**options[0], "name": "legacy", "api_key": "unused-local-acp"}
    del legacy["provider"]
    mapped.append(legacy)
(home / "config.yaml").write_text(
    yaml.safe_dump(
        {
            "model": {"provider": "openai", "default": "gpt-5"},
            "plugins": {
                "enabled": list(sources),
                "entries": {"acp-delegation": {"settings": {"agents": selected}}},
            },
            "delegation": {
                "backend": "model_map" if advanced else "acp",
                "gateway_mode": "inline",
                "max_iterations": 2,
                "backends": {"model_map": {"options": mapped}} if advanced else {},
            },
        }
    )
)
for key in list(os.environ):
    if key not in {
        "HOME",
        "PATH",
        "TMPDIR",
        "USER",
        "LOGNAME",
        "LANG",
        "SHELL",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
    }:
        del os.environ[key]
os.environ.update(HERMES_HOME=str(home), HERMES_DISABLE_LAZY_INSTALLS="1", OPENAI_API_KEY="offline-parent-only")
cwd = home.parent / "task"
cwd.mkdir()
os.chdir(cwd)

import acp
from agent.delegation_registry import get_active_provider
from agent.subagents.child_run import _ChildRun
from agent.subagents.registry import _active_subagents
from agent.subagents.routes import resolve_task_routes
from agent.subagents.spawn import delegate_task
from hermes_cli.plugins import get_plugin_manager
from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession, SessionId
from persistence_assembly import open_persistence, profile_scope
from providers import get_provider_profile
from run_agent import AIAgent
from tools.registry import registry

manager = get_plugin_manager()
manager.discover_and_load()
for option in options:
    profile = get_provider_profile(option["provider"])
    assert profile is not None and profile.hidden and profile.supports_streaming
    with patch("hermes_cli.auth.read_credential_pool", return_value=[{}]):
        assert not profile.listed() and not profile.supports_model_listing
bridge: Any = get_active_provider({"backend": "acp"})
assert bridge, [p for p in manager.list_plugins() if p.get("name", "").startswith("acp-")]

sid = SessionId("acp-check")
db = open_persistence(profile_scope())
db.sessions.create(NewSession(session_id=sid, source="cli"))
parent: Any = AIAgent(
    model="gpt-5",
    api_key="offline-parent-only",
    provider="openai",
    base_url="http://127.0.0.1:1/v1",
    session_id=sid,
    platform="cli",
    enabled_toolsets=["delegation"],
    session_db=db,
    persistence=db,
    skip_context_files=True,
    skip_memory=True,
    skip_background_review=True,
    quiet_mode=True,
)


tool = next(t["function"] for t in parent.tools if t["function"]["name"] == "delegate_task")
task = tool["parameters"]["properties"]["tasks"]["items"]
option_schema = task["properties"]["option"]
if advanced:
    assert set(option_schema["enum"]) == {o["name"] for o in mapped}, task
else:
    assert "enum" not in option_schema and "acp_discover" in option_schema["description"]
assert "option" not in task.get("required", []), task


def invoke(name, args):
    return json.loads(parent._invoke_tool(name, args, parent.session_id, tool_call_id=secrets.token_hex(6)))


def check_discovery(route):
    alias, _, selection = route.partition("/")
    args = {"client": alias}
    if "acp_discover" in parent.valid_tool_names:
        data = invoke("acp_discover", args)
    else:
        data = invoke("tool_call", {"calls": [{"name": "acp_discover", "arguments": args}]})
    assert data.get("client") == alias and "error" not in data, data
    if len(sys.argv) < 3:
        assert data["quota"] is None
        assert data["default"] == "m1@low" and data["capabilities"] == {"steer": True, "resume": True}
        assert data["models"] == [{"ids": ["m1"], "efforts": ["low", "max"]}, {"ids": ["m2"], "efforts": []}]
    if selection != "default":
        assert any(
            selection == model or selection in (f"{model}@{e}" for e in group["efforts"] or [])
            for group in data["models"]
            for model in group["ids"] + ["default"]
        ), route
    print(route, "PASS acp_discover", data["capabilities"], flush=True)


visible = {t["function"]["name"]: t["function"] for t in parent.tools}
if advanced:
    assert registry.get_entry("acp_discover") is None and "acp_discover" not in visible
    assert "error" in json.loads(bridge.discover({"client": options[0]["name"]}))
else:
    if "acp_discover" not in visible:  # Hermes can defer plugin tools.
        visible = invoke("tool_describe", {"names": ["acp_discover"]})["tools"]
    assert set(visible["acp_discover"]["parameters"]["properties"]["client"]["enum"]) == set(selected)
    for route in routes:
        check_discovery(route)
print("PASS delegation schema and backend-specific discovery registration")

cfg = yaml.safe_load((home / "config.yaml").read_text())["delegation"]
cfg["model"] = "gpt-5-mini"
cfg["fallback_providers"] = [{"provider": "openai", "model": "gpt-5"}]
if not advanced:
    default = get_active_provider({"backend": "default"})
    pinned = {**cfg, "provider": "openai", "service_tier": "priority"}
    assert bridge.route_task({}, pinned) == default.route_task({}, pinned)
resolved, err = resolve_task_routes(
    [
        {"goal": "native"},
        {"option": options[0]["name"] if advanced else routes[0], "goal": "external"},
        {"option": "<unknown>", "goal": "refused"},
    ],
    cfg,
    parent,
)
assert not err, err
native, external, refused = resolved
assert not native.error and not external.error and refused.error
assert native.creds.get("model") == (None if advanced else "gpt-5-mini"), native.creds.get("model")
assert external.creds.get("model") == routes[0] and external.routing_cfg["api_mode"] == "acp_delegation"
assert native.routing_cfg.get("fallback_providers") == cfg["fallback_providers"]
assert external.routing_cfg.get("fallback_providers") == []
assert external.creds["provider"] == options[0]["provider"]
print("PASS mixed native/ACP routes and unknown option rejection", cfg["backend"])


def control(action, **kw):
    return json.loads(
        parent._invoke_tool(
            "delegate_task", dict(action=action, **kw), parent.session_id, tool_call_id=secrets.token_hex(6)
        )
    )


def run(**kw):
    return json.loads(delegate_task(parent_agent=parent, background=False, **kw))


def check(alias):
    sent, caps = [], []
    started, cancelled = Event(), Event()

    def observe(event):
        if event.direction == "incoming":
            result = event.message.get("result")
            if isinstance(result, dict) and "protocolVersion" in result:
                caps.append((result.get("agentCapabilities") or {}).get("sessionCapabilities") or {})
        if event.direction == "outgoing" and "method" in event.message:
            method = event.message["method"]
            sent.append((method, event.message["params"]))
            if method == "session/prompt":
                started.set()
            elif method == "session/cancel":
                cancelled.set()

    # Only attach a wire observer. All traffic still goes to the real ACP server.
    spawn = partial(acp.spawn_agent_process, observers=[observe])
    with patch.object(acp, "spawn_agent_process", spawn):
        exercise(alias, sent, started, cancelled, caps)
        if len(sys.argv) < 3:
            sent.clear()
            failed = run(tasks=[{"option": alias, "goal": "fail"}])["results"][0]
            assert failed["status"] == "failed" and "refusal" in str(failed), failed
            assert sum(m == "session/prompt" for m, _ in sent) == 1
            print("PASS terminal refusal without replay")
            sent.clear()
            failed = run(tasks=[{"option": alias, "goal": "crash"}])["results"][0]
            assert failed["status"] == "failed" and "outcome unknown; do not replay" in str(failed), failed
            assert "ACP transport failure" in str(failed), failed
            assert not any(s in str(failed) for s in ("format_error", "HTTP 400", "peer-only diagnostic")), failed
            assert sum(m == "initialize" for m, _ in sent) == sum(m == "session/prompt" for m, _ in sent) == 1
            print("PASS process exit after prompt: transport failure without replay or stderr disclosure")
            sent.clear()
            current: Any = get_active_provider({"backend": "acp"})
            spec = current.agents[alias]
            with patch.dict(spec, command=[*spec["command"][:-1], "fatal"]):
                failed = run(tasks=[{"option": alias, "goal": "must not reach the peer"}])["results"][0]
            assert failed["status"] == "failed" and "no prompt sent" in str(failed), failed
            assert not any(s in str(failed) for s in ("format_error", "HTTP 400", "ImportError", "peer-secret")), failed
            assert [m for m, _ in sent] == ["initialize"], sent
            print("PASS fatal startup: no retry, prompt or stderr disclosure")


def exercise(alias, sent, started, cancelled, caps):
    route = next(o["model"] for o in options if o["name"] == alias)
    choice = alias if advanced else route
    token = secrets.token_hex(8)
    path = cwd / (alias + ".txt")
    path.write_text(token)
    goal = f"Read only {path.name} in the current directory with your own file tool. Reply with its exact line only. No edits."

    def check_steer(row):
        response = control("steer", subagent_id=row["subagent_id"], message="Do not deliver this.")
        assert response.get("status") == "unsupported", response
        assert not row["accepting_steer"] and row["protocol"] == "acp/1", row

    # Pause after Hermes publishes the child, before workspace setup or any LLM call.
    ready, release = Event(), Event()
    seed = _ChildRun.seed_workspace

    def pause(child_run):
        ready.set()
        assert release.wait(15)
        seed(child_run)

    with ThreadPoolExecutor(1) as pool:
        with patch.object(_ChildRun, "seed_workspace", pause):
            job = pool.submit(run, tasks=[{"option": choice, "goal": goal}])
            try:
                assert ready.wait(15) and not started.is_set()
                check_steer(control("list")["subagents"][0])
            finally:
                release.set()
        deadline = time.monotonic() + 65
        while not job.done() and time.monotonic() < deadline:
            rows = control("list").get("subagents", [])
            if rows and started.is_set() and (len(sys.argv) >= 3 or rows[0].get("current_tool")):
                break
            time.sleep(0.1)
        else:
            raise AssertionError(str(job.result())[:650])
        row = rows[0]
        child = row["subagent_id"]
        assert row["protocol"] == "acp/1", row
        if len(sys.argv) < 3:
            assert row["resolved_model"] == "m1" and row["accepting_steer"], row
            assert row["current_tool"] == "acp.read" and row["tool_preview"] == "test.txt", row
            agent = _active_subagents[child]["agent"]
            assert agent.get_activity_summary()["current_tool"] is None
            assert "acp.read(test.txt)" in Path(row["live_transcript"]).read_text()
            other = bridge.controls(
                "delegate_task",
                {"action": "list"},
                "other-session",
                lambda _: json.dumps({"subagents": [{"subagent_id": child}]}),
            )
            assert "tool_preview" not in other and "resolved_model" not in other
            print("PASS list and trace show acp.read(test.txt) without changing native tool state")
            marker = secrets.token_hex(12)
            args = {"action": "steer", "subagent_id": child, "message": marker}
            denied = bridge.controls("delegate_task", args, "other-session", lambda _: "{}")
            assert "error" in json.loads(denied)
            assert "error" in control("steer", subagent_id=child, message=" ")
            timed_out = control("steer", subagent_id=child, message="timeout")
            assert timed_out["status"] == "unknown", timed_out
            response = control(**args)
            assert response["status"] == "injected", response
            assert [
                params["prompt"][0]["text"] for method, params in sent if method == "_session/steering"
            ] == ["timeout", marker]
        result = job.result()
    entry = result["results"][0]
    assert entry["status"] == "completed" and token in entry["summary"], str(entry)[:760]
    trace = Path(row["live_transcript"]).read_text()
    assert "acp." in trace, trace[:550]
    assert "missed_steer" not in entry
    if len(sys.argv) < 3:
        assert entry["route"]["model"] == route and "resolved_model" not in entry["route"], entry
        assert marker in entry["summary"]
        print("PASS live steering, owner check, timeout without replay and receipt in original turn")
    assert sent[0] == ("initialize", {"protocolVersion": 1}), sent[0]
    assert sent[1] == ("session/new", {"cwd": str(cwd), "mcpServers": []}), sent[1]
    prompts = [params for method, params in sent if method == "session/prompt"]
    session = prompts[0]["sessionId"]
    assert prompts == [{"sessionId": session, "prompt": [{"type": "text", "text": goal}]}], prompts
    print(alias, "PASS ACP v1, isolated brief, native tool, list, trace, startup steer blocked", flush=True)
    path.unlink()
    rotated = SessionId(secrets.token_hex(12))
    db.lineage.publish_compression_child(
        parent.session_id,
        CompressionChild(rotated, "cli"),
        [NewMessage("user", "Conversation so far", compressed_summary=True)],
        require_compression_lease=False,
    )
    parent.session_id = rotated
    if len(sys.argv) < 3:
        os.chdir(home.parent)  # Parent moves between spawn and both live and cold continue.
    followup = "Without using tools repeat that exact line again. Nothing else."
    result = run(action="continue", subagent_id=child, message=followup)
    entry = result["results"][0]
    assert entry["status"] == "completed" and token in entry["summary"], str(entry)[:650]
    assert sent[-1] == (
        "session/prompt",
        {"sessionId": session, "prompt": [{"type": "text", "text": followup}]},
    ), sent[-1]
    print(alias, "PASS same-session continue in original workspace after removing file", flush=True)
    key, live = next((k, s) for k, s in bridge.sessions.items() if s.sid == session)
    assert caps and live.can_resume == (caps[0].get("resume") is not None)
    assert live.can_close == (caps[0].get("close") is not None)
    suffix = f"@{live.effort}" if live.effort else ""
    assert route.partition("/")[2] in ("default" + suffix, str(live.model) + suffix)
    if live.effort:
        assert any(
            (o.category or o.id) == "thought_level" and o.current_value == live.effort for o in live.options
        )
        print(route, "PASS effort confirmed by ACP", flush=True)
    if len(sys.argv) < 3:
        assert (
            "session/set_config_option",
            {"sessionId": session, "configId": "thinking", "value": "max"},
        ) in sent
    expected_prompts = 3
    if live.can_resume and live.model:

        async def expire():
            live.timer.cancel()
            bridge.expire(key, live)
            await bridge.closing[key]

        bridge.submit(expire()).result(12)
        assert live.proc.returncode is not None
        if live.can_close:
            assert ("session/close", {"sessionId": session}) in sent
        result = run(action="continue", subagent_id=child, message=followup)
        entry = result["results"][0]
        assert entry["status"] == "completed" and token in entry["summary"], str(entry)[:650]
        assert ("session/resume", {"sessionId": session, "cwd": str(cwd), "mcpServers": []}) in sent
        assert bridge.sessions[key].model == live.model
        assert bridge.sessions[key].effort == live.effort
        assert sent[-1] == (
            "session/prompt",
            {"sessionId": session, "prompt": [{"type": "text", "text": followup}]},
        )
        expected_prompts += 1
        print(alias, "PASS cold continue, same ID, workspace and model, marker recalled", flush=True)
        if len(sys.argv) < 3:
            proc = bridge.sessions[key].proc
            manager.discover_and_load(force=True)
            assert proc.returncode is not None and not bridge.sessions
            assert not bridge.thread.is_alive() and bridge.loop.is_closed()
            bridge.shutdown()  # A second cleanup must not recreate the loop.
            fresh = get_active_provider({"backend": "acp"})
            assert fresh is not None and fresh is not bridge
            print("PASS hot reload closed the previous process, thread and loop")
    else:
        print(alias, "No resumable model; live continue only", flush=True)
    os.chdir(cwd)
    started.clear()
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(run, action="continue", subagent_id=child, message="Reply only OK. No tools.")
        assert started.wait(15), str(job.result())[:650]
        response = control("stop", subagent_id=child)
        assert response.get("status") == "interrupt_requested", response
        assert cancelled.wait(6) and ("session/cancel", {"sessionId": session}) in sent, sent[-1]
        entry = job.result(timeout=15)["results"][0]
        assert entry["status"] == "interrupted", str(entry)[:650]
    assert sum(method == "session/new" for method, _ in sent) == 1
    assert sum(method == "session/prompt" for method, _ in sent) == expected_prompts
    print(alias, "PASS stop, session/cancel sent, no replay", flush=True)


def check_progress():
    from agent.subagents import child_run

    # Accelerate only the child's watchdog. The peer emits tool updates, no text until the end.
    with patch.object(child_run, "_HEARTBEAT_INTERVAL", 0.15):
        active = run(tasks=[{"option": "test", "goal": "Read progress fixtures"}])["results"][0]
        assert active["status"] == "completed" and active["summary"] == f"m1:{sum(range(40))}", active
        trace = Path(active["live_transcript"]).read_text()
        assert trace.count("-> acp.read(") == 40 and active["summary"] * 2 not in trace, trace[-500:]
        silent = run(tasks=[{"option": "test", "goal": "Reply only OK. No tools."}])["results"][0]
        assert silent["status"] == "timeout" and "heartbeat stale threshold" in silent["error"], silent
    print("PASS 40 ACP reads keep the child alive; silent peer times out under accelerated watchdog")
    profile = get_provider_profile("acp-delegation-test")
    assert profile is not None
    with patch.object(profile, "supports_streaming", False):
        plain = run(tasks=[{"option": "test", "goal": "nonstream"}])["results"][0]
        assert plain["status"] == "completed" and plain["summary"] == "m1:nonstream", plain
    print("PASS non-streaming fallback")
    if advanced:
        old = run(tasks=[{"option": "legacy", "goal": "effort"}])["results"][0]
        assert old["status"] == "completed" and old["summary"] == "m1:max", old
        assert old["route"]["provider"] == "custom", old
        print("PASS unchanged legacy model_map route uses local ACP")


def check_parallel():
    # Both peers deliberately return the same ACP session ID in different processes.
    goals = ["wait for correction A", "wait for correction B"]
    markers = {goal: secrets.token_hex(12) for goal in goals}
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(run, tasks=[{"option": "test", "goal": goal} for goal in goals])
        deadline = time.monotonic() + 10
        while not job.done() and time.monotonic() < deadline:
            rows = control("list")["subagents"]
            if len(rows) == 2 and all(row["accepting_steer"] and row.get("tool_preview") for row in rows):
                break
            time.sleep(0.05)
        else:
            raise AssertionError((rows, job.result()))
        for row in reversed(rows):
            command = "git status --short" if row["goal"] == goals[0] else "pytest -q"
            assert row["current_tool"] == "acp.execute" and row["tool_preview"] == command, row
            assert row["resolved_model"] == "m1", row
            reply = control("steer", subagent_id=row["subagent_id"], message=markers[row["goal"]])
            assert reply["status"] == "injected", reply
        entries = job.result()["results"]
        # Hermes can buffer text from late tool updates until the turn ends.
        for row in rows:
            trace = Path(row["live_transcript"]).read_text()
            assert row["tool_preview"] in trace and trace.count("-> acp.execute(") == 1, trace
        expected = "test/m1@max" if advanced else "test/default"
        for entry in entries:
            assert entry["route"]["model"] == expected and "resolved_model" not in entry["route"], entry
        assert [entry["summary"] for entry in entries] == ["m1:" + markers[goal] for goal in goals], entries
    print("PASS concurrent ACP children with identical remote IDs: isolated command previews and corrections")


try:
    for option in options:
        check(option["name"])
    if len(sys.argv) < 3:
        check_parallel()
        check_progress()
finally:
    parent.close()
    db.close()
    os.chdir(root)
