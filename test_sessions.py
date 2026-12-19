"""Offline continuation regressions using the real ACP SDK and temporary Hermes state."""

import asyncio
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import acp
from acp import schema


class Peer:
    effort = "low"

    def on_connect(self, conn):
        self.conn = conn

    def simulate_startup_failure(self):
        attempts = Path(self.mode)
        with attempts.open("a") as f:
            f.write("x")
        print("discard-me" + "!" * 200000, file=sys.stderr)
        print("password=peer-secret", file=sys.stderr)
        print("Authorization: Bearer " "peer-secret\nImportError: missing module", file=sys.stderr, flush=True)
        if self.mode != "recover" or attempts.stat().st_size == 1:
            os._exit(1 if self.mode == "fatal" else 75)

    async def initialize(self, **kw):
        caps = schema.SessionCapabilities(resume={}, close={})
        self.mode = sys.argv[2] if len(sys.argv) > 2 else ""
        if self.mode in ("fatal", "temporary", "recover"):
            await asyncio.to_thread(self.simulate_startup_failure)
        self.correction = asyncio.Future()
        info = meta = agent_meta = None
        if self.mode == "extension":
            meta = {"steering": {"supported": True}}
        elif self.mode == "kiro":
            agent_meta = {"kiro": {"extensionMethods": ["_session/steer"]}}
        elif self.mode == "agy":
            info = schema.Implementation(name="Antigravity ACP Server", version="1.5.0")
        return schema.InitializeResponse(
            protocol_version=2 if self.mode == "v2" else 1,
            agent_info=info,
            field_meta=meta,
            agent_capabilities=schema.AgentCapabilities(session_capabilities=caps, field_meta=agent_meta),
        )

    def options(self):
        options = [
            schema.SessionConfigOptionSelect(
                id="model",
                category="model",
                type="select",
                name="Model",
                current_value=self.model,
                options=[schema.SessionConfigSelectOption(name=m, value=m) for m in ("m1", "m2")],
            )
        ]
        if self.model == "m1":
            options.append(
                schema.SessionConfigOptionSelect(
                    id="thinking",
                    category="thought_level",
                    type="select",
                    name="Effort",
                    current_value=self.effort,
                    options=[schema.SessionConfigSelectOption(name=e, value=e) for e in ("low", "max")],
                )
            )
        return options

    async def new_session(self, **kw):
        if self.mode == "env":
            assert "PARENT_SECRET" not in os.environ
        if self.mode in ("agy", "generic"):
            update = schema.AvailableCommandsUpdate(
                session_update="available_commands_update",
                available_commands=[schema.AvailableCommand(name="usage", description="Quota")],
            )
            await self.conn.session_update(session_id="test", update=update)
        self.model, self.value = "m1", "empty"
        if self.mode == "defaults":
            options = self.options()
            for option in options:
                option.current_value = "default"
                option.options = [schema.SessionConfigSelectOption(name="Default", value="default")]
            return schema.NewSessionResponse(session_id="test", config_options=options)
        if self.mode == "legacy":
            models = schema.SessionModelState(current_model_id="legacy-model", available_models=[])
            return schema.NewSessionResponse(session_id="test", models=models)
        return schema.NewSessionResponse(session_id="test", config_options=self.options())

    async def resume_session(self, session_id, **kw):
        assert session_id == "test"
        self.model, self.value = "m2", Path("value").read_text()
        return schema.ResumeSessionResponse(config_options=self.options())

    async def set_config_option(self, config_id, value, **kw):
        if config_id == "model":
            self.model, self.effort = value, "low"
        else:
            assert config_id == "thinking" and self.model == "m1" and value in ("low", "max")
            self.effort = value
        return schema.SetSessionConfigOptionResponse(config_options=self.options())

    async def close_session(self, **kw):
        return schema.CloseSessionResponse()

    async def cancel(self, **kw):
        self.cancelled.set()

    async def ext_method(self, method, params):
        if method == "kiro/account/getUsage":
            assert self.mode == "kiro" and params == {}
            return {"success": True, "data": {
                "billingCycleReset": "2027-01-01", "planName": "private",
                "usageBreakdowns": [{"resourceType": "CREDIT", "used": 1.25, "limit": 10}],
            }}
        assert params["sessionId"] == "test"
        if self.mode == "kiro":
            assert method == "session/steer" and set(params) == {"sessionId", "message"}
            if params["message"] == "invalid receipt":
                return {"queued": True, "messageId": " "}
            self.correction.set_result(params["message"])
            return {"queued": True, "messageId": "first"}
        assert self.mode == "extension" and method == "session/steering"
        assert params["_meta"] == {"steering": {"idleBehavior": "promptRequired"}}
        message = params["prompt"][0]["text"]
        if message == "idle":
            return {"outcome": "promptRequired", "reason": "noRunningTurn"}
        if message == "missing":
            raise acp.RequestError.method_not_found(method)
        if message == "timeout":
            await asyncio.sleep(10)
        self.correction.set_result(message)
        return {"outcome": "injected"}

    async def prompt(self, session_id, prompt, **kw):
        text = prompt[0].text
        if text == "/usage" and self.mode == "generic":
            self.value = "private\nDaily Limit Used: 12%\nContext: 42%"
        elif text == "/usage":
            assert self.mode == "agy"
            self.value = "private\n- Context: 123 tokens (4%)\n  - Weekly Limit Remaining: 87% (resets 2026-12-22 08:43 UTC)"
        elif text.startswith("wait for correction"):
            if text.endswith((" A", " B")):
                # Same remote IDs, different inputs. Like Claude, send details after the pending event.
                command = "git status --short" if text.endswith(" A") else "pytest -q"
                pending = acp.start_tool_call("cmd", "Terminal", kind="execute", status="pending")
                detail = acp.update_tool_call("cmd", raw_input={"command": command})
                for update in (pending, detail):
                    await self.conn.session_update(session_id=session_id, update=update)
            self.value = await asyncio.wait_for(self.correction, 12)
            if self.mode == "agy":
                return schema.PromptResponse(stop_reason="end_turn")
        elif self.mode == "agy":
            self.correction.set_result(text)
            await asyncio.sleep(0.1)  # Final output after the original prompt returns.
            self.value = text
        elif text == "Reply only OK. No tools.":
            self.cancelled = asyncio.Event()
            await asyncio.wait_for(self.cancelled.wait(), 6)
            return schema.PromptResponse(stop_reason="cancelled")
        elif text == "Read progress fixtures":
            self.cancelled = asyncio.Event()
            total = 0
            for i in range(40):
                if self.cancelled.is_set():
                    return schema.PromptResponse(stop_reason="cancelled")
                path = Path(f"fixture-{i}.txt")
                path.write_text(str(i))
                await self.conn.session_update(
                    session_id=session_id, update=acp.start_read_tool_call(str(i), "Reading", str(path))
                )
                total += int(path.read_text())
                await asyncio.sleep(0.1)
                await self.conn.session_update(
                    session_id=session_id, update=acp.update_tool_call(str(i), status="completed")
                )
            self.value = str(total)
        elif text == "crash":
            print("peer-only diagnostic", file=sys.stderr, flush=True)
            os._exit(75)
        elif text == "fail":
            return schema.PromptResponse(stop_reason="refusal")
        elif text == "effort":
            self.value = self.effort
            Path("value").write_text(self.value)
        elif text in ("switch", "reset"):
            if text == "switch":
                self.model = "m2"
            self.effort = "low"
            update = schema.ConfigOptionUpdate(
                session_update="config_option_update", config_options=self.options()
            )
            await self.conn.session_update(session_id=session_id, update=update)
        elif text.startswith("Read only test.txt "):
            update = acp.start_tool_call(
                "read",
                "Read fixture",
                kind="read",
                status="in_progress",
                locations=[schema.ToolCallLocation(path=str(Path("test.txt").absolute()))],
            )
            await self.conn.session_update(session_id=session_id, update=update)
            self.value = Path("test.txt").read_text()
            Path("value").write_text(self.value)
            if self.mode == "extension":
                self.value += ":" + await asyncio.wait_for(self.correction, 12)
            else:
                await asyncio.sleep(0.5)  # Keep the child live for list/steer.
            update = acp.update_tool_call("read", status="completed")
            await self.conn.session_update(session_id=session_id, update=update)
        elif text != "recall" and not text.startswith("Without using tools "):
            self.value = text
            Path("value").write_text(text)
        answer = acp.update_agent_message_text(f"{self.model}:{self.value}")
        await self.conn.session_update(session_id=session_id, update=answer)
        return schema.PromptResponse(stop_reason="end_turn")


async def check_steering(home):
    from unittest.mock import patch

    from plugin import custom
    from plugin.session import Session

    for mode in ("v2", "", "extension", "kiro", "agy"):
        session = Session()
        try:
            try:
                await session.open([sys.executable, str(Path(__file__).resolve()), "peer", mode], str(home))
            except ValueError as exc:
                assert mode == "v2" and "negotiate ACP v1" in str(exc)
                continue
            assert mode != "v2" and session.steer_target is None
            if not mode:
                assert session.steering is None
                assert (await session.steer(None, "ignored"))["status"] == "unsupported"
                try:
                    await session.write_text_file(
                        content="unexpected", path=str(home / "unused"), session_id="test"
                    )
                except acp.RequestError as exc:
                    assert exc.code == -32601
                else:
                    raise AssertionError("Unadvertised client write was acknowledged")
                continue
            job = asyncio.create_task(session.prompt("wait for correction", yolo=False))
            await asyncio.sleep(0)
            target = session.steer_target
            assert target is not None
            if mode == "extension":
                call = acp.start_read_tool_call("open", "Read", "unfinished.txt")
                await session.session_update("test", call)
                assert session.activity == ("acp.read", "unfinished.txt")
                assert (await session.steer(target, "idle"))["status"] == "not_injected"
                assert (await session.steer(target, "missing"))["status"] == "unsupported"
                assert session.steer_target is None
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
                assert session.activity == (None, None) and not session.active_tools
                continue
            if mode == "kiro":
                assert (await session.steer(target, "invalid receipt"))["status"] == "unknown"
            reply = await session.steer(target, "only here")
            assert reply["status"] == ("queued" if mode == "kiro" else "submitted"), reply
            if mode == "agy":
                assert session.steer_target is None
            assert (await job)[0] == "m1:only here"
            assert (await session.steer(target, "late"))["status"] == "unsupported"
            if mode == "agy":
                # End the turn between scheduling and actually sending the second prompt.
                loop = asyncio.get_running_loop()
                session.prompt_task = loop.create_future()
                loop.call_soon(session.prompt_task.set_result, None)
                assert (await session.steer(session.prompt_task, "late"))["status"] == "not_injected"
                await session.adapter.cleanup()

                async def pending(**kw):
                    await asyncio.Event().wait()

                with patch.object(session.conn, "prompt", pending):
                    job = asyncio.create_task(session.prompt("wait", yolo=True))
                    await asyncio.sleep(0)
                    assert (await session.steer(session.steer_target, "once"))["status"] == "submitted"
                    extra = session.adapter.extra
                    await session.cancel()
                    job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
                    assert job.cancelled() and extra.cancelled() and session.adapter.extra is None
                    assert session.steering is None and not session.auto_approve
        finally:
            await session.close()

    hello = schema.InitializeResponse(protocol_version=1, field_meta={"steering": {"supported": "false"}})
    assert custom.adapter_for(hello, ["agy", "acp"]).steering_for(hello) is None
    hello.agent_info = schema.Implementation(name="Antigravity ACP Server", version="1.4.9")
    assert custom.adapter_for(hello, []).steering_for(hello) is None
    hello.agent_info = None
    hello.agent_capabilities = schema.AgentCapabilities(field_meta={"kiro": {}})
    assert custom.adapter_for(hello, []).steering_for(hello) is None
    kiro = custom.adapter_for(hello, ["--agent-engine=v3"])
    assert kiro.steering_for(hello) == kiro.queue
    hello.field_meta = {"steering": {"supported": True}}
    assert kiro.steering_for(hello) == kiro.shared_steer
    print("PASS ACP v1 guard, unsupported, idle, missing method, Kiro queue and Antigravity late output")

    class Example(custom.Adapter):
        @classmethod
        def detect(cls, hello, command):
            return cls() if command[-1] == "extension" else None

        def command(self, args):
            return args.get("script")

    session = Session()
    try:
        with patch.object(custom, "ADAPTERS", (*custom.ADAPTERS, Example)):
            await session.open([sys.executable, str(Path(__file__).resolve()), "peer", "extension"], str(home))
        assert session.steering == session.adapter.shared_steer
        call = acp.start_tool_call("x", "Run", kind="execute", raw_input={"script": "git status private"})
        session.tool_update(call)
        assert session.activity == ("acp.execute", "git status …")
    finally:
        await session.close()
    print("PASS custom tool input alongside shared ACP steering and preview filtering")


async def check_startup(command, home):
    from unittest import TestCase

    from plugin.session import ProcessExited, Session

    for mode, expected in (("fatal", "x"), ("temporary", "xx"), ("recover", "xx")):
        session = Session()
        with TestCase().assertLogs("plugin.session") as logs:
            try:
                await asyncio.wait_for(session.open([*command, mode], str(home)), 10)
                assert mode == "recover" and session.resolved_model == "m1"
            except ProcessExited as exc:
                assert mode != "recover" and exc.status == (1 if mode == "fatal" else 75)
            finally:
                await session.close()
        assert (home / mode).read_text() == expected
        output = "".join(logs.output)
        assert output.count("ImportError: missing module") == (2 if mode == "temporary" else 1), output
        assert not any(marker in output for marker in ("peer-secret", "discard-me", "!!!"))
        assert session.stderr_task is None and not session.stderr_tail
    session = Session()
    try:
        await session.open([*command, "legacy"], str(home))
        assert session.resolved_model == "legacy-model" and session.model is None
    finally:
        await session.close()
    print("PASS bounded redacted stderr, transient startup retry only and legacy model reporting")


async def check_discovery(command, home):
    from unittest.mock import AsyncMock, patch

    from plugin import discover
    from plugin.session import Session

    with patch.dict(os.environ, PARENT_SECRET="not inherited"):
        result = await discover([*command, "env"], str(home))
        assert result["quota"] is None and result["default"] == "m1@low"

    assert (await discover([*command, "defaults"], str(home)))["default"] == "default"
    for mode, meter in (
        ("generic", {"meterId": "daily", "window": "P1D", "usedPercent": 12}),
        ("kiro", {"meterId": "credits", "unit": "credits", "used": 1.25, "limit": 10, "resetsAt": "2027-01-01"}),
        ("agy", {"meterId": "weekly", "window": "P7D", "remainingPercent": 87, "resetsAt": "2026-12-22T08:43:00Z"}),
    ):
        result = await discover([*command, mode], str(home))
        assert result["quota"]["pools"][0]["meters"] == [meter]
        assert "private" not in json.dumps(result)

    session = Session()
    session.sid = "current"
    session.commands_ready = asyncio.Event()
    session.commands_ready.set()
    session.prompt = AsyncMock()
    for session.commands in (("other", {"usage"}), ("current", {"usage-report"}), ("current", set())):
        assert await session.adapter.quota(session, False) is None
    session.commands = ("current", {"usage"})
    send = AsyncMock(return_value={"pools": [{"poolId": "plan", "label": "private", "meters": [
        {"meterId": "balance", "remaining": 0, "used": True, "unit": "private@example.com"},
    ]}]})
    session.proc = cast(asyncio.subprocess.Process, SimpleNamespace(wait=asyncio.Event().wait))
    session.conn = SimpleNamespace(_conn=SimpleNamespace(send_request=send))
    assert await session.adapter.quota(session, True) == {"pools": [
        {"poolId": "plan", "meters": [{"meterId": "balance", "remaining": 0}]}
    ]}
    send.assert_awaited_once_with("quota/status", {})
    send.side_effect = TimeoutError
    assert await session.adapter.quota(session, True) is None
    session.prompt.assert_not_awaited()
    session.commands = ("current", {"/usage"})
    session.prompt.return_value = (json.dumps(send.return_value), None)
    assert (await session.adapter.quota(session, False))["pools"][0]["meters"] == [
        {"meterId": "balance", "remaining": 0}
    ]
    session.prompt.assert_awaited_once_with("/usage", yolo=False)
    session.prompt.return_value = ("Context: 18%\nMonthly Limit Remaining: 101%", None)
    assert await session.adapter.quota(session, False) is None
    print("PASS parent secret excluded, shared quota precedence, filtering, Kiro and advertised /usage only")


async def check(home):
    from agent.delegation_provider import DelegationRouteError
    from agent.subagent_lifecycle import bind_subagent_parent
    from hermes_cli.plugins_state import PluginState

    from plugin import (
        Bridge,
        BridgeError,
        claim_session,
        classify_error,
        split_selection,
    )

    assert classify_error(ConnectionError()) is None
    assert classify_error(BridgeError()) == {
        "reason": "incomplete_response", "retryable": False, "should_fallback": False,
    }

    agent = {"command": [sys.executable, str(Path(__file__).resolve()), "peer"]}
    settings = {"agents": {"test": agent}}
    config = {"plugins": {"entries": {"acp-delegation": {"settings": settings}}}}
    (home / "config.yaml").write_text(json.dumps(config))
    await check_startup(agent["command"], home)
    await check_steering(home)
    await check_discovery(agent["command"], home)
    a, b = Bridge(), Bridge()
    assert not a.discovery_clients()
    assert split_selection("org/m@v", ["org/m@v"]) == ("org/m@v", None)
    assert split_selection("org/m@v@max", ["org/m@v"]) == ("org/m@v", "max")
    routes = {"deep": "test/m1@max"}
    cfg = {"backend": "acp", "backends": {"acp": {"routes": routes}}}
    (home / "config.yaml").write_text(json.dumps({**config, "delegation": cfg}))
    assert not a.discovery_clients() and a.task_parameters(cfg)["option"]["enum"] == ["deep"]
    assert a.route_task({"option": "deep"}, cfg)["model"] == "test/m1@max"
    try:
        a.route_task({"option": "test/m2"}, cfg)
    except DelegationRouteError:
        pass
    else:
        raise AssertionError("A named route exposed other models")
    routes.clear()
    assert not a.task_parameters(cfg)
    (home / "config.yaml").write_text(json.dumps({**config, "delegation": {"backend": "acp"}}))
    a.agents["test"]["models"] = ["org/m@v"]
    args = {"client": "test"}
    with bind_subagent_parent(SimpleNamespace(_delegation_backend="model_map")):
        assert "error" in json.loads(a.discover(args))
    assert "error" in json.loads(a.discover({**args, "command": []}))
    assert json.loads(a.discover(args))["quota"] is None
    assert json.loads(a.discover(args))["models"] == [{"ids": ["org/m@v"], "efforts": None}]
    assert a.loop is None
    print("PASS named routes, session backend, static discovery and literal model IDs")
    state = PluginState("acp-delegation")

    async def turn(bridge, message, first=False, key="child", route="test/m1", cwd=home, worktree=None):
        args = ("task", route, str(cwd), message, first, "owner", state, worktree)
        answer, _ = await bridge.run(
            SimpleNamespace(is_interrupted=False, tool_progress_callback=None), key, route, args
        )
        return answer

    def claim(_):
        try:
            return claim_session(state, "race", "m1")["sid"]
        except BridgeError:
            return None

    state.set("old", {"sid": "original", "model": "m1"})
    legacy = ("old", str(home))
    state.set("blocked", None)
    try:
        claim_session(state, "blocked", "m1", legacy=legacy)
    except BridgeError:
        pass
    else:
        raise AssertionError("Invalidated state fell back to a legacy record")
    assert claim_session(state, "new", "m1", legacy=legacy)["cwd"] == str(home.resolve())
    assert state.get("old") is None
    state.set("race", {"sid": "one", "model": "m1", "cwd": str(home.resolve())})
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(claim, range(2))).count("one") == 1

    try:
        for invalid in ("test/m2@max", "test/m1@invalid", "test/missing@low"):
            try:
                await turn(a, "forbidden", True, "invalid", invalid)
            except ValueError as exc:
                assert "unavailable" in str(exc) or "not advertised" in str(exc)
            else:
                raise AssertionError("Unsupported model or effort silently accepted")
            assert not (home / "value").exists()
        pin = {"key": "pin", "route": "test/default@max"}
        assert await turn(a, "effort", True, **pin) == "m1:max"
        await turn(a, "reset", **pin)
        assert await turn(a, "effort", **pin) == "m1:max"
        assert await turn(b, "effort", **pin) == "m1:max"
        print("PASS unsupported selections blocked before prompt; live and resumed effort pinned")
        moved = home / "moved"
        moved.mkdir()
        assert await turn(a, "alpha", True) == "m1:alpha"
        for bridge in (a, b):
            try:
                await turn(bridge, "forbidden", cwd=moved, worktree=str(moved.resolve()))
            except BridgeError:
                pass
            else:
                raise AssertionError("Cross-worktree continuation accepted")
        assert await turn(a, "switch", cwd=moved) == "m2:alpha"
        assert await turn(a, "recall") == "m1:alpha"
        assert await turn(b, "beta", cwd=moved) == "m1:beta"
        assert await turn(a, "recall") == "m1:beta"
        try:
            await turn(b, "fail")
        except ValueError as exc:
            assert "refusal" in str(exc)
        else:
            raise AssertionError("Expected refusal")
        try:
            await turn(a, "recall")
        except BridgeError as exc:
            assert "No matching" in str(exc)
        else:
            raise AssertionError("Reused invalidated state")

        assert await turn(a, "durable", True, "saved") == "m1:durable"
        state.path.write_text("invalid JSON")
        try:
            await turn(a, "recall", key="saved")
        except BridgeError as exc:
            assert "Cannot verify" in str(exc)
        else:
            raise AssertionError("Reused unverified state")
        assert await turn(a, "local", True, "unsaved") == "m1:local"
        assert await turn(a, "recall", key="unsaved", cwd=moved) == "m1:local"
    finally:
        for bridge in (a, b):
            for key in list(bridge.sessions):
                await bridge.drop(key)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O to enable checks")
    if sys.argv[1:2] == ["peer"]:
        # ponytail: this peer only implements the ACP methods exercised above.
        asyncio.run(acp.run_agent(cast(acp.Agent, Peer()), use_unstable_protocol=True))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["HERMES_HOME"] = tmp
            asyncio.run(check(Path(tmp)))
            print("PASS model pinning, revision checks, failed continuations and live-only state")
