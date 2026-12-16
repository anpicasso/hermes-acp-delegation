"""One local ACP process and session per delegated child."""

import asyncio
import errno
import logging
import os
import re
import shlex
from contextlib import AsyncExitStack, suppress

import acp
from acp import schema
from agent.redact import redact_sensitive_text

from .custom import Adapter, adapter_for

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


def tool_preview(call, kind, cwd, adapter):
    # Only selected structured fields. Titles, patches, output and arbitrary arguments are not previews.
    args = call.raw_input if isinstance(call.raw_input, dict) else {}
    if kind == "execute":
        command = adapter.command(args)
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
        path = call.locations[0].path if call.locations else adapter.path(args)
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


class ProcessExited(ConnectionError):
    def __init__(self, status):
        super().__init__(f"ACP process exited with status {status}")
        self.status = status


class Session(acp.Client):
    def __init__(self):
        self.stack = AsyncExitStack()
        self.stderr_task = self.resolved_model = None
        self.stderr_tail = b""
        self.stopping = False
        self.identity = None
        self.sid = self.child = self.running = self.timer = self.cwd = None
        self.adapter = Adapter()
        self.steering = self.prompt_task = None
        self.text = []
        self.model = self.effort = self.options = self.plan = self.checkpoint = None
        self.tool_kinds = {}
        self.active_tools = {}
        self.activity = (None, None)
        self.can_resume = self.can_close = self.in_prompt = False
        self.auto_approve = False
        self.denied = False
        self.commands_ready = None
        self.quota_advertised = False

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

    async def _drain_stderr(self, stream):
        # Read chunks, not lines: even an unterminated diagnostic can fill the pipe.
        while chunk := await stream.read(4096):
            self.stderr_tail = (self.stderr_tail + chunk)[-4096:]

    def _log_exit(self, status):
        if self.stopping or not self.stderr_tail:
            return
        tail, self.stderr_tail = self.stderr_tail, b""
        if len(tail) == 4096:  # Never redact a credential starting halfway through a line.
            tail = tail.partition(b"\n")[2]
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", tail.decode(errors="replace"))
        if "PRIVATE KEY" in text:
            return
        # Omit whole credential lines, even for short, provider-specific tokens.
        text = "\n".join(line for line in text.splitlines() if not re.search(
            r"(?i)authorization|bearer|cookie|password|passwd|token|secret|api[_ -]?key|private key", line
        ))
        if text:
            safe = redact_sensitive_text(text, force=True, redact_url_credentials=True, secret_file=True)
            log.warning("ACP process exited (%s); stderr: %r", status, safe)

    async def request(self, call):
        # The SDK stops reading on EOF but may leave an outstanding request unresolved.
        reply = asyncio.ensure_future(call)
        exited = asyncio.create_task(self.proc.wait())
        try:
            await asyncio.wait((reply, exited), return_when=asyncio.FIRST_COMPLETED)
            if reply.done():
                return reply.result()
            with suppress(Exception):  # Diagnostics must not obscure the transport error.
                self._log_exit(exited.result())
            raise ProcessExited(exited.result())
        finally:
            exited.cancel()
            reply.cancel()
            await asyncio.gather(reply, exited, return_exceptions=True)

    async def _initialize(self, command, cwd, **connection_kwargs):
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
                transport_kwargs={"stderr": asyncio.subprocess.PIPE, "limit": 16 << 20},
                **connection_kwargs,
            )
        )
        self.stderr_task = asyncio.create_task(self._drain_stderr(self.proc.stderr))
        return await self.request(
            self.conn.initialize(protocol_version=1, client_capabilities=schema.ClientCapabilities())
        )

    async def open(
        self, command, cwd, selection="default", *, resume_id=None, resume_model=None, **connection_kwargs
    ):
        self.cwd = cwd
        # Only retry a transient launcher/handshake failure. Never replay a session request.
        for attempt in range(2):
            try:
                hello = await self._initialize(command, cwd, **connection_kwargs)
                break
            except OSError as exc:
                transient = (
                    exc.status == 75 if isinstance(exc, ProcessExited)  # EX_TEMPFAIL
                    else exc.errno == errno.EAGAIN or isinstance(exc, TimeoutError)
                )
                if attempt or not transient:
                    raise
                await self.close()
                self.stopping = self.quota_advertised = False
                if self.commands_ready is not None:
                    self.commands_ready.clear()
                await asyncio.sleep(0.1)
        if hello.protocol_version != 1:
            raise ValueError("Server did not negotiate ACP v1")
        self.adapter = adapter_for(hello, command)
        self.steering = self.adapter.steering_for(hello)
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
        # Legacy ACP model state is informational, not a selectable or resumable pin.
        resolved = self.model
        if not resolved or resolved == "default":
            resolved = getattr(getattr(session, "models", None), "current_model_id", None)
        if resolved and resolved != "default" and len(resolved) <= 256 and resolved.isprintable():
            self.resolved_model = redact_sensitive_text(resolved, force=True, redact_url_credentials=True)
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
        # SDK 0.9 drops the optional quota capability from its typed initialize result.
        def observe(event):
            result = event.message.get("result")
            if event.direction != "incoming" or not isinstance(result, dict) or self.sid:
                return
            if result.get("protocolVersion") == 1:
                caps = result.get("agentCapabilities") or {}
                self.quota_advertised = isinstance(caps.get("quota"), dict)

        self.commands_ready = asyncio.Event()
        models = await self.open(command, cwd, observers=[observe])
        level = selector(self.options, "thought_level")
        default = self.model or "default"
        if level and level.current_value and not (default == level.current_value == "default"):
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

    async def has_usage_command(self):
        if self.commands_ready is None or not self.sid:
            return False
        # The first command list can arrive just before or after session/new returns.
        try:
            await asyncio.wait_for(self.commands_ready.wait(), 1)
        except TimeoutError:
            return False
        sid, names = self.commands
        return sid == self.sid and bool(names & {"usage", "/usage"})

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
        preview = tool_preview(call, kind, self.cwd, self.adapter)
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
        if self.commands_ready is not None and update.session_update == "available_commands_update":
            if self.sid and session_id != self.sid:
                return
            self.commands = session_id, {cmd.name for cmd in update.available_commands}
            self.commands_ready.set()
            return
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
        if (
            self.steering and task and not task.done()
            and self.adapter.accepting and self.proc.returncode is None
        ):
            return task
        return None

    async def steer(self, target, message):
        # A continuation reuses the session, not the prompt. Check again on the ACP loop.
        if target is None or target is not self.steer_target:
            return {"status": "unsupported", "error": "No steerable ACP turn. Use continue after completion."}
        try:
            async with asyncio.timeout(4):
                receipt = await self.steering(self, target, message)
                if receipt is not None:
                    return receipt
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
            result = await self.adapter.finish(self, result)
        finally:
            self.prompt_task = None
            self.in_prompt = self.auto_approve = False
            self.tool_kinds.clear()
            if self.active_tools:
                self.active_tools.clear()
                self.sync_activity()
            await self.adapter.cleanup()
        answer = "".join(self.text).strip()
        if result.stop_reason != "end_turn" or not answer:
            raise ValueError(f"ACP stopped: {result.stop_reason} ({len(answer)} text characters)")
        if self.denied:
            answer = "[ACP permission request denied] " + answer
        return answer, result.usage

    async def cancel(self):
        self.stopping = True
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
        self.stopping = True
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
            finally:
                if self.stderr_task:
                    self.stderr_task.cancel()
                    await asyncio.gather(self.stderr_task, return_exceptions=True)
                    self.stderr_task = None
                self.stderr_tail = b""
