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

    async def initialize(self, **kw):
        caps = schema.SessionCapabilities(resume={}, close={})
        self.mode = sys.argv[2] if len(sys.argv) > 2 else ""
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
        self.model, self.value = "m1", "empty"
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
        assert params["sessionId"] == "test"
        if self.mode == "kiro":
            assert method == "session/steer" and set(params) == {"sessionId", "message"}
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
        if text.startswith("wait for correction"):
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
    from plugin.session import Session, steering_mode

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
                session.child = SimpleNamespace(_current_tool=None, tool_progress_callback=None)
                call = acp.start_read_tool_call("open", "Read", "unfinished.txt")
                await session.session_update("test", call)
                assert session.child._current_tool == "acp.read"
                assert (await session.steer(target, "idle"))["status"] == "not_injected"
                assert (await session.steer(target, "missing"))["status"] == "unsupported"
                assert session.steer_target is None
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
                assert session.child._current_tool is None and session.activity == (None, None)
                continue
            reply = await session.steer(target, "only here")
            assert reply["status"] == ("queued" if mode == "kiro" else "submitted"), reply
            assert (await job)[0] == "m1:only here"
            assert (await session.steer(target, "late"))["status"] == "unsupported"
            if mode == "agy":
                # End the turn between scheduling and actually sending the second prompt.
                loop = asyncio.get_running_loop()
                session.prompt_task = loop.create_future()
                loop.call_soon(session.prompt_task.set_result, None)
                assert (await session.steer(session.prompt_task, "late"))["status"] == "not_injected"
        finally:
            await session.close()
    hello = schema.InitializeResponse(protocol_version=1, field_meta={"steering": {"supported": "false"}})
    assert steering_mode(hello, ["agy", "acp"]) is None
    hello.agent_info = schema.Implementation(name="Antigravity ACP Server", version="1.4.9")
    assert steering_mode(hello, []) is None
    hello.agent_capabilities = schema.AgentCapabilities(field_meta={"kiro": {}})
    assert steering_mode(hello, []) is None and steering_mode(hello, ["--agent-engine=v3"]) == "kiro"
    print("PASS ACP v1 guard, unsupported, idle, missing method, Kiro queue and Antigravity late output")


async def check(home):
    from agent.delegation_provider import DelegationRouteError
    from agent.subagent_lifecycle import bind_subagent_parent
    from hermes_cli.plugins_state import PluginState

    from plugin import Bridge, BridgeError, claim_session, split_selection

    agent = {"command": [sys.executable, str(Path(__file__).resolve()), "peer"]}
    settings = {"agents": {"test": agent}}
    config = {"plugins": {"entries": {"acp-delegation": {"settings": settings}}}}
    (home / "config.yaml").write_text(json.dumps(config))
    await check_steering(home)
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
    assert json.loads(a.discover(args))["models"] == [{"ids": ["org/m@v"], "efforts": None}]
    assert a.loop is None
    print("PASS named routes, session backend, static discovery and literal model IDs")
    state = PluginState("acp-delegation")

    async def turn(bridge, message, first=False, key="child", route="test/m1"):
        args = ("task", route, str(home), message, first, "owner", state)
        answer, _ = await bridge.run(
            SimpleNamespace(is_interrupted=False, tool_progress_callback=None), key, route, args
        )
        return answer

    def claim(_):
        try:
            return claim_session(state, "race", "m1")["sid"]
        except BridgeError:
            return None

    state.set("race", {"sid": "one", "model": "m1"})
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
        assert await turn(a, "alpha", True) == "m1:alpha"
        assert await turn(a, "switch") == "m2:alpha"
        assert await turn(a, "recall") == "m1:alpha"
        assert await turn(b, "beta") == "m1:beta"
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
        assert await turn(a, "recall", key="unsaved") == "m1:local"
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
