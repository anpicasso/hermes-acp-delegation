"""One local ACP process and session per delegated child."""

import asyncio
import logging
import os
from contextlib import AsyncExitStack, suppress

import acp
from acp import schema

log = logging.getLogger(__name__)


def model_option(options):
    return next(
        (o for o in options or () if o.type == "select" and (o.category == "model" or o.id == "model")), None
    )


def choices(option):
    return [item.value for group in option.options for item in getattr(group, "options", [group])]


class Session(acp.Client):
    def __init__(self):
        self.stack = AsyncExitStack()
        self.sid = self.progress = self.running = self.timer = None
        self.text = []
        self.auto_approve = False
        self.denied = False

    async def request(self, call):
        # The SDK stops reading on EOF but may leave an outstanding request unresolved.
        reply = asyncio.create_task(call)
        exited = asyncio.create_task(self.proc.wait())
        try:
            await asyncio.wait((reply, exited), return_when=asyncio.FIRST_COMPLETED)
            if not reply.done():
                raise ConnectionError(f"ACP process exited with status {exited.result()}")
            return reply.result()
        finally:
            exited.cancel()
            reply.cancel()
            await asyncio.gather(reply, exited, return_exceptions=True)

    async def open(self, command, cwd, model="default"):
        # SDK inherits a small OS allowlist, not the parent's API keys or Hermes environment.
        env = {
            k: os.environ[k]
            for k in (
                "TMPDIR",
                "LANG",
                "XDG_CONFIG_HOME",
                "XDG_DATA_HOME",
                "XDG_CACHE_HOME",
                "XDG_STATE_HOME",
                "XDG_RUNTIME_DIR",
                "DBUS_SESSION_BUS_ADDRESS",
            )
            if k in os.environ
        }
        self.conn, self.proc = await self.stack.enter_async_context(
            acp.spawn_agent_process(
                self,
                *command,
                cwd=cwd,
                env=env,
                transport_kwargs={"stderr": asyncio.subprocess.DEVNULL, "limit": 16 << 20},
            )
        )
        hello = await self.request(
            self.conn.initialize(protocol_version=1, client_capabilities=schema.ClientCapabilities())
        )
        if hello.protocol_version != 1:
            raise ValueError("Server did not negotiate ACP v1")
        # No client filesystem, terminal, injected servers, tools or system messages.
        session = await self.request(self.conn.new_session(cwd=cwd, mcp_servers=[]))
        self.sid = session.session_id
        option = model_option(session.config_options)
        available = choices(option) if option else []
        if model != "default":
            if not option or model not in available:
                raise ValueError("Model not advertised by this session; use an exact ID or /default")
            if model != option.current_value:
                response = await self.request(
                    self.conn.set_config_option(config_id=option.id, session_id=self.sid, value=model)
                )
                if getattr(model_option(response.config_options), "current_value", None) != model:
                    raise ValueError("ACP did not confirm the requested model")
        return available

    def emit(self, event, name=None, preview=None, **kw):
        if self.progress:
            try:
                self.progress(event, name, preview, None, **kw)
            except Exception:
                log.warning("Hermes progress callback failed")

    async def session_update(self, session_id, update, **kw):
        if session_id != self.sid or not self.running:
            return
        kind = update.session_update
        if kind == "agent_message_chunk" and update.content.type == "text":
            self.text.append(update.content.text)
            self.emit("subagent.text", preview=update.content.text)
        elif kind in ("tool_call", "tool_call_update"):
            name = "acp." + (update.kind or "tool")
            if kind == "tool_call":
                self.emit("tool.started", name, update.status or "started")
            if update.status in ("completed", "failed"):
                self.emit("tool.completed", name, update.status, is_error=update.status == "failed")
        elif kind == "usage_update":
            self.emit("subagent.text", preview=f" [ACP context {update.used}/{update.size}] ")

    async def request_permission(self, options, session_id, tool_call, **kw):
        # Only an unambiguous one-shot grant. Never remember consent or change modes.
        if not self.sid or session_id != self.sid:
            return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))
        if self.auto_approve and tool_call.kind != "switch_mode":
            once = [o.option_id for o in options if o.kind == "allow_once"]
            if len(once) == 1 and once[0].strip() and sum(o.option_id == once[0] for o in options) == 1:
                self.emit("subagent.text", preview=" [ACP yolo: allow_once] ")
                return schema.RequestPermissionResponse(
                    outcome=schema.AllowedOutcome(outcome="selected", option_id=once[0])
                )
        self.denied = True
        self.emit("subagent.text", preview=" [ACP permission required; not granted] ")
        return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))

    async def prompt(self, text):
        if not self.sid:
            raise ValueError("Missing ACP session")
        self.text.clear()
        self.denied = False
        try:
            result = await self.request(self.conn.prompt(session_id=self.sid, prompt=[acp.text_block(text)]))
        finally:
            self.auto_approve = False
        answer = "".join(self.text).strip()
        if result.stop_reason != "end_turn" or not answer:
            raise ValueError(f"ACP stopped: {result.stop_reason} ({len(answer)} text characters)")
        if self.denied:
            answer = "[ACP permission request denied] " + answer
        return answer, result.usage

    async def cancel(self):
        self.auto_approve = False
        running = self.running
        if self.sid and running:
            with suppress(Exception):
                await asyncio.wait_for(self.conn.cancel(session_id=self.sid), 2)
            asyncio.get_running_loop().call_later(3, running.cancel)
        elif running:
            running.cancel()

    async def close(self):
        self.auto_approve = False
        if self.timer:
            self.timer.cancel()
        try:
            await self.stack.aclose()
        except Exception as exc:
            # SDK close can race a server closing its own message queue at EOF.
            log.warning("ACP shutdown: %s", type(exc).__name__)
