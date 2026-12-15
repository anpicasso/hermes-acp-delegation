"""One local ACP process and session per delegated child."""

import asyncio
import logging
import os
import re
import shlex
from contextlib import AsyncExitStack, suppress

import acp
from acp import schema
from agent.redact import redact_sensitive_text

log = logging.getLogger(__name__)


def selector(options, category):
    return next((o for o in options or () if o.type == "select" and (o.category or o.id) == category), None)


def choices(option):
    if not option:
        return []
    return [item.value for group in option.options for item in getattr(group, "options", [group])]


def split_selection(value, known_models):
    # Prefer exact IDs (including literal @) and preserve provider/model paths.
    if "@" not in value or value in known_models:
        return value, None
    model, _, effort = value.rpartition("@")
    if not model.strip() or not effort.strip():
        raise ValueError("Expected model@reasoning with a nonempty model and effort")
    return model, effort


def steering_mode(hello, command):
    # ACP v1 has no standard steer. Prefer the advertised extension over agent-specific paths.
    steering = (hello.field_meta or {}).get("steering")
    if isinstance(steering, dict) and steering.get("supported") is True:
        return "extension"
    meta = getattr(hello.agent_capabilities, "field_meta", None) or {}
    kiro = meta.get("kiro")
    if isinstance(kiro, dict):
        methods = kiro.get("extensionMethods")
        if (isinstance(methods, list) and "_session/steer" in methods) or "--agent-engine=v3" in command:
            return "kiro"
    info = hello.agent_info
    if (
        info
        and info.name == "Antigravity ACP Server"
        and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", info.version)
        and tuple(map(int, info.version.split("."))) >= (1, 5, 0)
    ):
        return "antigravity"
    return None


def tool_preview(call, kind, cwd):
    # Only selected structured fields. Titles, patches, output and arbitrary arguments are not previews.
    args = call.raw_input if isinstance(call.raw_input, dict) else {}
    if kind == "execute":
        command = args.get("command") or args.get("cmd") or args.get("CommandLine")
        if isinstance(command, list):
            if len(command) > 64 or not all(isinstance(s, str) and len(s) <= 4096 for s in command):
                return None
            if (
                len(command) == 3
                and os.path.basename(command[0]) in ("sh", "bash", "zsh")
                and command[1] in ("-c", "-lc")
            ):
                command = command[2]
            else:
                command = shlex.join(command)
        if not isinstance(command, str) or len(command) > 4096:
            return None
        # ponytail: show an executable, common subcommand and safe flags; omit arbitrary operands.
        value = command.strip()
        prefix = re.match(
            r"[\w./-]+(?: (?:-m pytest|status|diff|log|show|add|commit|push|pull|checkout|reset|"
            r"install|run|build|test|check|lint|format|update|publish|login))?"
            r"(?: (?:-[qvfr]+|--short|--stat|--cached|--staged|--check|--dry-run|--force))*(?= |$)",
            value,
        )
        if not prefix:
            return None
        value = prefix.group() + (" …" if prefix.end() < len(value) else "")
    elif kind in ("read", "edit", "delete", "move", "search"):
        path = args.get("path") or args.get("file_path") or args.get("filePath") or args.get("Path")
        if call.locations:
            path = call.locations[0].path
        if not isinstance(path, str) or not path or len(path) > 4096:
            return None
        value = os.path.normpath(path.replace("\\", "/"))
        if cwd and os.path.isabs(value) and value.startswith(os.path.join(cwd, "")):
            value = os.path.relpath(value, cwd)
        elif os.path.isabs(value) or value.startswith("../") or ":" in value:
            value = os.path.basename(value)
    else:
        return None
    if not value or not value.isprintable():
        return None
    return redact_sensitive_text(value, force=True)[:120]


class Session(acp.Client):
    def __init__(self):
        self.stack = AsyncExitStack()
        self.identity = None
        self.sid = self.child = self.running = self.timer = self.cwd = None
        self.steering = self.prompt_task = self.extra = None
        self.text = []
        self.model = self.effort = self.options = self.plan = self.checkpoint = None
        self.tool_kinds = {}
        self.active_tools = {}
        self.activity = (None, None)
        self.can_resume = self.can_close = self.in_prompt = False
        self.auto_approve = False
        self.denied = False

    # The SDK's protocol stubs return None, which can look like a successful write.
    async def _unsupported(self, *args, **kwargs):
        raise acp.RequestError.method_not_found("Unsupported ACP client operation")

    read_text_file = write_text_file = ext_method = _unsupported
    create_terminal = terminal_output = release_terminal = _unsupported
    wait_for_terminal_exit = kill_terminal = _unsupported

    def on_connect(self, conn):
        self.conn = conn

    async def ext_notification(self, method, params):
        pass

    async def request(self, call):
        # The SDK stops reading on EOF but may leave an outstanding request unresolved.
        reply = asyncio.ensure_future(call)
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

    async def open(self, command, cwd, selection="default", *, resume_id=None, resume_model=None):
        self.cwd = cwd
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
        self.steering = steering_mode(hello, command)
        caps = getattr(hello.agent_capabilities, "session_capabilities", None)
        self.can_close = getattr(caps, "close", None) is not None
        self.can_resume = getattr(caps, "resume", None) is not None
        # No client filesystem, terminal, injected servers, tools or system messages.
        if resume_id is None:
            session = await self.request(self.conn.new_session(cwd=cwd, mcp_servers=[]))
            self.sid = session.session_id
        else:
            if not self.can_resume:
                raise ValueError("Agent no longer supports session/resume")
            session = await self.request(
                self.conn.resume_session(cwd=cwd, session_id=resume_id, mcp_servers=[])
            )
            self.sid = resume_id
        self.options = session.config_options
        option = selector(self.options, "model")
        available = choices(option)
        model, self.effort = split_selection(selection, [resume_model] if resume_id else available)
        # A resumed agent can silently reset its model, even on a /default route.
        if resume_id is not None:
            if resume_model not in available:
                raise ValueError(
                    "Original model unavailable on resume; no prompt sent. Start a new delegation."
                )
            self.model = resume_model
        elif model == "default":
            self.model = option.current_value if option else None
        elif model in available:
            self.model = model
        else:
            raise ValueError("Model not advertised by this session; use an exact ID or /default")
        await self.ensure_selection()
        return available

    async def select(self, category, value):
        previous = self.options
        option = selector(previous, category)
        if value is None:
            return
        if option and option.current_value == value and (category == "model" or value in choices(option)):
            return
        if not self.sid or not option or value not in choices(option):
            raise ValueError(f"ACP {category} unavailable for this route. No prompt sent")
        response = await self.request(
            self.conn.set_config_option(config_id=option.id, session_id=self.sid, value=value)
        )
        if self.options is previous:
            self.options = response.config_options
        for options in (response.config_options, self.options):
            confirmed = selector(options, category)
            if not confirmed or confirmed.current_value != value:
                raise ValueError(f"ACP did not confirm the requested {category}")

    async def ensure_selection(self):
        # The model determines the available thought levels. Never silently downgrade a pin.
        await self.select("model", self.model)
        await self.select("thought_level", self.effort)
        option = selector(self.options, "model")
        if self.model and (not option or option.current_value != self.model):
            raise ValueError("ACP model changed during selection; no prompt sent")

    async def discover(self, command, cwd):
        models = await self.open(command, cwd)
        level = selector(self.options, "thought_level")
        default = self.model or "default"
        if level and level.current_value:
            default += "@" + level.current_value
        groups = {}
        # ACP v1 returns a fresh set of options after each model change, not a global matrix.
        for model in dict.fromkeys(models or ["default"]):
            try:
                await self.select("model", self.model if model == "default" else model)
                efforts = tuple(choices(selector(self.options, "thought_level")))
            except (acp.RequestError, ValueError):
                efforts = None  # Advertised, but not confirmed for this session.
            groups.setdefault(efforts, []).append(model)
        # Some clients remember the last selection across sessions.
        with suppress(acp.RequestError, ValueError):
            await self.select("model", self.model)
            if level and level.current_value:
                await self.select("thought_level", level.current_value)
        return {
            "default": default,
            "capabilities": {"steer": self.steering is not None, "resume": self.can_resume},
            "models": [{"ids": ids, "efforts": efforts} for efforts, ids in groups.items()],
        }

    def tool_kind(self, call):
        # Permission requests may contain only the ID of a previously announced call.
        key = call.tool_call_id
        if not key.strip():
            return None
        if call.kind is not None and self.tool_kinds.setdefault(key, call.kind) != call.kind:
            self.tool_kinds[key] = None  # Conflicting kinds stay ambiguous for the whole turn.
        return self.tool_kinds.get(key)

    def emit(self, event, name=None, preview=None, *, flush=False, **kw):
        callback = getattr(self.child, "tool_progress_callback", None)
        if callback:
            try:
                callback(event, name, preview, None, **kw)
                if flush and callable(getattr(callback, "_flush", None)):
                    callback._flush()
            except Exception:  # noqa: BLE001 - trace failures must not interrupt the agent
                log.warning("Hermes progress callback failed")

    def sync_activity(self):
        # Publish one immutable snapshot for list readers outside the ACP loop.
        previous = self.activity[0]
        self.activity = next(reversed(self.active_tools.values()), (None, None))
        # Hermes has no public setter. Mirror only the category on our own child, never the preview.
        if self.child is not None and getattr(self.child, "_current_tool", ...) == previous:
            with suppress(AttributeError, TypeError):
                self.child._current_tool = self.activity[0]
                self.child._touch_activity(self.activity[0] or "ACP turn", persist=False)

    def tool_update(self, call):
        key = call.tool_call_id
        kind = self.tool_kind(call)
        name = "acp." + (kind or "tool")
        previous = self.active_tools.get(key)
        if not key.strip() or (not previous and call.session_update != "tool_call" and not call.status):
            return
        preview = tool_preview(call, kind, self.cwd)
        if not preview and previous and previous[0] == name:
            preview = previous[1]
        done = call.status in ("completed", "failed")
        if not previous and (call.session_update == "tool_call" or not done):
            self.emit("tool.started", name, preview or call.status or "started")
        elif previous and preview and preview != previous[1] and not done:
            # Some adapters send the input after a bare pending event. Don't count a second tool.
            self.emit("subagent.text", preview=f" [{name}: {preview}] ", flush=True)
        if done:
            self.active_tools.pop(key, None)
            self.emit("tool.completed", name, result=preview or call.status, is_error=call.status == "failed")
        else:
            self.active_tools[key] = (name, preview)
        self.sync_activity()

    async def session_update(self, session_id, update, **kw):
        if not self.sid or session_id != self.sid:
            return
        kind = update.session_update
        if kind == "config_option_update":
            self.options = update.config_options
            option = selector(self.options, "model")
            if self.model and (not option or option.current_value != self.model):
                self.emit("subagent.text", preview=" [ACP model changed; will recheck before next prompt] ")
            return
        if not self.in_prompt:
            return
        if kind == "agent_message_chunk" and update.content.type == "text":
            self.text.append(update.content.text)
            self.emit("subagent.text", preview=update.content.text)
        elif kind in ("tool_call", "tool_call_update"):
            self.tool_update(update)
        elif kind == "plan":
            # Each ACP plan replaces the previous snapshot, including an empty list.
            if self.plan != update.entries:
                self.plan = update.entries
                icons = {"completed": "✓", "in_progress": "→", "pending": "○"}
                done = sum(e.status == "completed" for e in self.plan)
                steps = " | ".join(
                    f"{icons.get(e.status, '?')} {' '.join(e.content.split())}" for e in self.plan
                )
                self.emit("subagent.text", preview=f" [ACP Plan {done}/{len(self.plan)}] {steps[:500]} ")
        elif kind == "usage_update":
            self.emit("subagent.text", preview=f" [ACP context {update.used}/{update.size}] ")

    async def request_permission(self, options, session_id, tool_call, **kw):
        # Only an unambiguous one-shot grant. Never remember consent or change modes.
        if not self.in_prompt or not self.sid or session_id != self.sid:
            return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))
        if self.auto_approve and self.tool_kind(tool_call) not in (None, "switch_mode"):
            once = [o.option_id for o in options if o.kind == "allow_once"]
            if len(once) == 1 and once[0].strip() and sum(o.option_id == once[0] for o in options) == 1:
                self.emit("subagent.text", preview=" [ACP yolo: allow_once] ")
                return schema.RequestPermissionResponse(
                    outcome=schema.AllowedOutcome(outcome="selected", option_id=once[0])
                )
        self.denied = True
        self.emit("subagent.text", preview=" [ACP permission required; not granted] ")
        return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))

    @property
    def steer_target(self):
        task = self.prompt_task
        if self.steering and task and not task.done() and not self.extra and self.proc.returncode is None:
            return task
        return None

    async def steer(self, target, message):
        # A continuation reuses the session, not the prompt. Check again on the ACP loop.
        if target is None or target is not self.steer_target:
            return {"status": "unsupported", "error": "No steerable ACP turn. Use continue after completion."}
        if self.steering == "antigravity":
            # ponytail: one correction per prompt. The reply can outlive the original request.
            async def send_if_active():
                if target.done() or not self.steering or not self.sid:
                    return None
                return await self.conn.prompt(session_id=self.sid, prompt=[acp.text_block(message)])

            extra = self.extra = asyncio.create_task(send_if_active())
            await asyncio.sleep(0)  # Let the send check the turn before acknowledging submission.
            if extra.done() and extra.result() is None:
                return {"status": "not_injected", "error": "Antigravity turn ended before submission."}
            return {"status": "submitted", "note": "Submitted to Antigravity; injection is not confirmed."}
        try:
            async with asyncio.timeout(4):
                # The SDK adds the leading underscore to extension method names.
                if self.steering == "kiro":
                    reply = await self.conn.ext_method(
                        "session/steer", {"sessionId": self.sid, "message": message}
                    )
                    mid = reply.get("messageId")
                    if reply.get("queued") is True and isinstance(mid, str) and mid.strip():
                        return {"status": "queued", "note": "Queued by Kiro, not confirmed as injected."}
                else:
                    reply = await self.conn.ext_method(
                        "session/steering",
                        {
                            "sessionId": self.sid,
                            "prompt": [{"type": "text", "text": message}],
                            "_meta": {"steering": {"idleBehavior": "promptRequired"}},
                        },
                    )
                    outcome = reply.get("outcome")
                    if outcome == "injected":
                        return {
                            "status": "injected",
                            "note": "The agent accepted the correction into the running turn.",
                        }
                    if outcome == "promptRequired":
                        return {
                            "status": "not_injected",
                            "error": "Agent has no accepting turn. Use continue after completion.",
                        }
                    if outcome == "failed":
                        return {"status": "failed", "error": "Agent rejected the correction."}
                    if outcome == "startedNewTurn":
                        self.auto_approve = False
                        self.steering = None
                        return {
                            "status": "started_new_turn",
                            "error": "Agent started another turn despite the idle guard. Do not resend.",
                        }
        except acp.RequestError as exc:
            if exc.code == -32601:
                self.steering = None
                return {"status": "unsupported", "error": "Agent does not implement this steering method."}
            raise
        return {"status": "unknown", "error": "Unrecognized ACP steering reply. Do not resend."}

    async def prompt(self, text, *, yolo):
        if not self.sid:
            raise ValueError("Missing ACP session")
        await self.ensure_selection()
        self.text.clear()
        self.denied = False
        self.in_prompt = True
        self.auto_approve = yolo
        self.prompt_task = asyncio.create_task(
            self.conn.prompt(session_id=self.sid, prompt=[acp.text_block(text)])
        )
        try:
            result = await self.request(self.prompt_task)
            if self.extra is not None:
                second = await self.request(self.extra)
                if (
                    second is not None
                    and result.stop_reason == "end_turn"
                    and (second.usage or second.stop_reason != "end_turn")
                ):
                    result = second
        finally:
            self.prompt_task = None
            self.in_prompt = self.auto_approve = False
            self.tool_kinds.clear()
            if self.active_tools:
                self.active_tools.clear()
                self.sync_activity()
            if self.extra is not None:
                self.extra.cancel()
                await asyncio.gather(self.extra, return_exceptions=True)
                self.extra = None
        answer = "".join(self.text).strip()
        if result.stop_reason != "end_turn" or not answer:
            raise ValueError(f"ACP stopped: {result.stop_reason} ({len(answer)} text characters)")
        if self.denied:
            answer = "[ACP permission request denied] " + answer
        return answer, result.usage

    async def cancel(self):
        self.steering = None
        self.auto_approve = False
        running = self.running
        if self.sid and self.in_prompt and running:
            with suppress(Exception):
                await asyncio.wait_for(self.conn.cancel(session_id=self.sid), 2)
            asyncio.get_running_loop().call_later(3, running.cancel)
        elif running:
            running.cancel()

    async def close(self):
        self.steering = None
        self.auto_approve = False
        if self.timer:
            self.timer.cancel()
        try:
            if self.sid and self.can_close and self.proc.returncode is None:
                await asyncio.wait_for(self.request(self.conn.close_session(session_id=self.sid)), 2)
        except Exception as exc:  # noqa: BLE001 - cleanup must not mask the turn result
            if not isinstance(exc, acp.RequestError) or exc.code != -32002:  # already closed
                log.warning("ACP session/close: %s", type(exc).__name__)
        finally:
            try:
                await self.stack.aclose()
            except Exception as exc:  # noqa: BLE001 - preserve the original turn result
                # SDK close can race a server closing its own message queue at EOF.
                log.warning("ACP shutdown: %s", type(exc).__name__)
