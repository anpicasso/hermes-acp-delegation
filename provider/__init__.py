"""Delegation-only Hermes provider. Each completion is exactly one ACP turn."""

import asyncio
import atexit
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import acp
from hermes_cli.config import load_config_readonly
from openai.types.chat import ChatCompletion
from providers import register_provider
from providers.base import ProviderProfile

from .session import Session

log = logging.getLogger(__name__)
IDLE_SECONDS = 300


class BridgeError(RuntimeError):
    status_code = 400  # Terminal provider error: never replay a possibly side-effecting task.


def configured_agents():
    data = load_config_readonly()
    for part in ("plugins", "entries", "acp-bridge", "settings", "agents"):
        data = data.get(part, {})
        if not isinstance(data, dict):
            raise TypeError(f"Expected a mapping for {part} in config.yaml")
    for alias, spec in data.items():
        if not isinstance(alias, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", alias):
            raise ValueError("Invalid ACP alias")
        if not isinstance(spec, dict) or set(spec) - {"command", "models", "yolo"}:
            raise ValueError(f"Invalid ACP settings for {alias}")
        if "yolo" in spec and not isinstance(spec["yolo"], bool):
            raise ValueError(f"Invalid {alias}.yolo; expected a boolean")
        for field in ("command", "models"):
            values = spec.get(field, [] if field == "models" else None)
            if (
                not isinstance(values, list)
                or (field == "command" and not values)
                or not all(isinstance(v, str) and v.strip() and "\0" not in v for v in values)
            ):
                raise ValueError(f"Invalid {alias}.{field}; expected a string array")
    return {alias: {"yolo": False, **spec} for alias, spec in data.items()}


async def discover(alias, spec, timeout):
    if "models" in spec:
        return spec["models"]
    session = Session()
    try:
        return await asyncio.wait_for(session.open(spec["command"], os.getcwd()), timeout)
    except Exception as exc:
        log.warning("ACP discovery for %s failed (%s); keeping /default", alias, type(exc).__name__)
        return []
    finally:
        await session.close()


def claim_session(state, identity, selected):
    # ponytail: serialize only the read-and-invalidate, never the ACP turn.
    state.data_dir.mkdir(parents=True, exist_ok=True)
    with (state.data_dir / "continue.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        saved = state.get(identity)
        if not isinstance(saved, dict) or not all(
            isinstance(saved.get(k), str) and saved[k].strip() for k in ("sid", "model")
        ):
            raise BridgeError("No matching resumable ACP session; start a new delegation")
        if selected != "default" and selected != saved["model"]:
            raise BridgeError("Saved ACP model does not match this route")
        state.set(identity, None)  # No replay after a failed or interrupted continuation.
        return saved


class Bridge(ProviderProfile):
    def __init__(self):
        self.agents = configured_agents()
        binaries = (shutil.which(v["command"][0]) for v in self.agents.values())
        super().__init__(
            name="acp-bridge",
            display_name="ACP Bridge",
            description="Delegate entire tasks to local ACP v1 agents",
            auth_type="external_process",
            base_url="process://acp-bridge",
            process_command=next(filter(None, binaries), sys.executable),
            supports_health_check=False,
            supports_streaming=False,
            fallback_models=tuple(self.paths([s.get("models", []) for s in self.agents.values()])),
        )
        self.lock = threading.Lock()
        self.loop = None
        self.turns = {}
        self.sessions = {}
        self.closing = {}

    def paths(self, lists):
        for alias, models in zip(self.agents, lists):
            for model in dict.fromkeys(["default", *models]):
                yield f"{alias}/{model}"

    def submit(self, coroutine):
        with self.lock:
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                threading.Thread(target=self.loop.run_forever, name="acp-bridge", daemon=True).start()
                atexit.register(self.shutdown)
            return asyncio.run_coroutine_threadsafe(coroutine, self.loop)

    def shutdown(self):
        async def close_all():
            await asyncio.gather(*(self.drop(k) for k in list(self.sessions)), *self.closing.values())

        try:
            self.submit(close_all()).result(8)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)

    def fetch_models(self, *, timeout=8.0, **kwargs):
        async def fetch():
            return await asyncio.gather(*(discover(k, s, timeout) for k, s in self.agents.items()))

        return list(self.paths(self.submit(fetch()).result()))

    def build_extra_body(self, *, session_id=None, **kwargs):
        return {"acp_child": session_id}

    def create_client(self, **kwargs):
        return Client(self)

    def bind(self, child, task_id, text, first, state):
        from agent.subagents.worktree import local_backend_active
        from tools.terminal_tool import get_session_cwd

        cwd = str(Path(get_session_cwd(task_id) or os.getcwd()).resolve()) if local_backend_active() else None
        owner = child._parent_session_id
        persistence = getattr(child, "persistence", None)
        if owner and persistence is not None:
            # Compression rotates the parent ID. Forks and resets have separate resume lineages.
            owner = persistence.lineage.resume_lineage_ids(owner)[0]
        with self.lock:
            self.turns[child.session_id] = (
                task_id,
                child.model,
                cwd,
                text,
                first,
                child.tool_progress_callback,
                owner,
                state,
            )

    async def drop(self, key):
        session = self.sessions.pop(key, None)
        if session:
            await session.close()

    def expire(self, key, session):
        if self.sessions.get(key) is session and not session.running:
            del self.sessions[key]
            # Don't resume the same ID while its previous process is still closing it.
            self.closing[key] = asyncio.create_task(session.close())
            self.closing[key].add_done_callback(lambda _: self.closing.pop(key, None))

    async def run(self, client, key, model, turn):
        task_id, expected, cwd, text, first, progress, owner, state = turn
        alias, _, selected = model.partition("/")
        if model != expected or alias not in self.agents or not selected:
            raise BridgeError("Invalid ACP route; expected configured alias/model")
        if not cwd or not isinstance(text, str) or not text.strip():
            raise BridgeError("ACP requires a local workspace and a nonempty text task")
        spec = self.agents[alias]
        # Bind the saved session to the same child, owner, route, workspace and launcher.
        # Store a digest, not the command line, prompt or conversation.
        binding = [key, task_id, owner, model, cwd, spec["command"]]
        identity = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
        if key in self.closing:
            await asyncio.shield(self.closing[key])
        session = self.sessions.get(key)
        if session and (first or session.identity != identity or session.running):
            raise BridgeError("ACP session identity mismatch or concurrent turn")
        saved = None
        resume_id = None
        if not first and (not session or session.checkpoint is not None):
            try:
                saved = claim_session(state, identity, selected)
            except BridgeError:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                raise BridgeError("Cannot verify ACP continuation state; no prompt sent") from exc
            resume_id, selected = saved["sid"], saved["model"]
        if session:
            session.timer.cancel()
            if session.proc.returncode is not None or session.checkpoint != saved:
                await self.drop(key)
                session = None
        if not session:
            if not first and not saved:
                raise BridgeError("Live ACP session ended; start a new delegation")
            self.sessions[key] = session = Session()
            session.identity = identity
            session.checkpoint = saved
        client.active = session
        session.running = asyncio.current_task()
        session.progress = progress
        try:
            if not session.sid:
                await asyncio.wait_for(session.open(spec["command"], cwd, selected, resume_id=resume_id), 60)
            if client.stopped:
                raise BridgeError("ACP cancelled")
            result = await asyncio.wait_for(session.prompt(text, yolo=spec["yolo"]), 1800)
            if client.stopped:
                raise BridgeError("ACP cancelled")
            if session.can_resume and session.model:
                try:
                    record = {"sid": session.sid, "model": session.model, "revision": secrets.token_hex(16)}
                    state.set(identity, record)
                    session.checkpoint = record
                except (OSError, RuntimeError, ValueError) as exc:
                    policy = "continue blocked" if session.checkpoint else "live continue only"
                    log.warning("ACP state unavailable (%s); %s", type(exc).__name__, policy)
            session.timer = asyncio.get_running_loop().call_later(IDLE_SECONDS, self.expire, key, session)
            return result
        except BaseException:
            await self.drop(key)
            raise
        finally:
            client.active = session.running = session.progress = None


class Client:
    HERMES_SKIP_TRANSPORT_WRAP = HERMES_SKIP_ASYNC_WRAP = True

    def __init__(self, bridge):
        self.bridge = bridge
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
        self.active = None
        self.is_closed = self.stopped = False

    def cancel(self):
        self.stopped = True
        session = self.active
        if session:
            session.auto_approve = False
            self.bridge.submit(session.cancel())

    def close(self):
        self.is_closed = True
        if self.active:
            self.cancel()

    def create(self, *, model, extra_body=None, **ignored):
        # Never serialize Hermes' messages, tools, MCPs, system prompt or transport options.
        key = (extra_body or {}).get("acp_child")
        with self.bridge.lock:
            turn = self.bridge.turns.pop(key, None)  # single use, even across client rebuilds
        if not turn or self.is_closed or self.stopped:
            raise BridgeError("No fresh delegated turn; check acp-bridge-controls and do not retry")
        try:
            text, usage = self.bridge.submit(self.bridge.run(self, key, model, turn)).result()
        except BridgeError:
            raise
        except Exception as exc:
            from agent.redact import redact_sensitive_text

            detail = (
                redact_sensitive_text(str(exc)[:300], force=True)
                if isinstance(exc, (acp.RequestError, ValueError, OSError))
                else ""
            )
            raise BridgeError(f"ACP {type(exc).__name__}: {detail}") from None
        return ChatCompletion.model_validate(
            {
                "id": "acp-" + key,
                "model": model,
                "object": "chat.completion",
                "created": int(time.time()),
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
                ],
                "usage": {
                    "prompt_tokens": usage.input_tokens,
                    "completion_tokens": usage.output_tokens,
                    "total_tokens": usage.total_tokens,
                }
                if usage
                else None,
            }
        )


register_provider(Bridge())
