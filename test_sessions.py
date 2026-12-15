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
    def on_connect(self, conn):
        self.conn = conn

    async def initialize(self, **kw):
        caps = schema.SessionCapabilities(resume={}, close={})
        return schema.InitializeResponse(
            protocol_version=1, agent_capabilities=schema.AgentCapabilities(session_capabilities=caps)
        )

    def options(self):
        return [
            schema.SessionConfigOptionSelect(
                id="model",
                category="model",
                type="select",
                name="Model",
                current_value=self.model,
                options=[schema.SessionConfigSelectOption(name=m, value=m) for m in ("m1", "m2")],
            )
        ]

    async def new_session(self, **kw):
        self.model, self.value = "m1", "empty"
        return schema.NewSessionResponse(session_id="test", config_options=self.options())

    async def resume_session(self, session_id, **kw):
        assert session_id == "test"
        self.model, self.value = "m2", Path("value").read_text()
        return schema.ResumeSessionResponse(config_options=self.options())

    async def set_config_option(self, config_id, value, **kw):
        assert config_id == "model"
        self.model = value
        return schema.SetSessionConfigOptionResponse(config_options=self.options())

    async def close_session(self, **kw):
        return schema.CloseSessionResponse()

    async def cancel(self, **kw):
        self.cancelled.set()

    async def prompt(self, session_id, prompt, **kw):
        text = prompt[0].text
        if text == "Reply only OK. No tools.":
            self.cancelled = asyncio.Event()
            await asyncio.wait_for(self.cancelled.wait(), 6)
            return schema.PromptResponse(stop_reason="cancelled")
        if text == "fail":
            return schema.PromptResponse(stop_reason="refusal")
        if text == "switch":
            self.model = "m2"
            update = schema.ConfigOptionUpdate(
                session_update="config_option_update", config_options=self.options()
            )
            await self.conn.session_update(session_id=session_id, update=update)
        elif text.startswith("Read only test.txt "):
            update = acp.start_tool_call("read", "Read fixture", kind="read", status="in_progress")
            await self.conn.session_update(session_id=session_id, update=update)
            self.value = Path("test.txt").read_text()
            Path("value").write_text(self.value)
            await asyncio.sleep(0.5)  # Keep the child live for list/steer.
            update = acp.update_tool_call("read", status="completed")
            await self.conn.session_update(session_id=session_id, update=update)
        elif text != "recall" and not text.startswith("Without using tools "):
            self.value = text
            Path("value").write_text(text)
        answer = acp.update_agent_message_text(f"{self.model}:{self.value}")
        await self.conn.session_update(session_id=session_id, update=answer)
        return schema.PromptResponse(stop_reason="end_turn")


async def check(home):
    from hermes_cli.plugins_state import PluginState

    from plugin import Bridge, BridgeError, claim_session

    agent = {"command": [sys.executable, str(Path(__file__).resolve()), "peer"]}
    settings = {"agents": {"test": agent}}
    config = {"plugins": {"entries": {"acp-delegation": {"settings": settings}}}}
    (home / "config.yaml").write_text(json.dumps(config))
    a, b = Bridge(), Bridge()
    state = PluginState("acp-delegation")

    async def turn(bridge, message, first=False, key="child"):
        route = "test/m1"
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
    if sys.argv[1:] == ["peer"]:
        # ponytail: this peer only implements the ACP methods exercised above.
        asyncio.run(acp.run_agent(cast(acp.Agent, Peer()), use_unstable_protocol=True))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["HERMES_HOME"] = tmp
            asyncio.run(check(Path(tmp)))
            print("PASS model pinning, revision checks, failed continuations and live-only state")
