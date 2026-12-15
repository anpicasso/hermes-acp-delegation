"""Run a delegated Hermes turn in an external ACP v1 agent."""

import asyncio
import atexit
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from concurrent.futures import wait
from functools import partial
from weakref import WeakKeyDictionary, WeakValueDictionary, ref

import acp
from agent.delegation_provider import DelegationProvider, DelegationRouteError
from agent.redact import redact_sensitive_text
from agent.runtime_cwd import resolve_agent_cwd
from agent.subagent_lifecycle import get_active_subagent_parent
from agent.transports import register_transport
from agent.transports.chat_completions import ChatCompletionsTransport
from hermes_cli.config import load_config_readonly
from hermes_cli.plugin_session import in_delegated_child
from openai.types.chat import ChatCompletion
from persistence_assembly import open_persistence, profile_scope

from .session import Session

ENDPOINT = "acp-delegation://local/v1"
log = logging.getLogger(__name__)
IDLE_SECONDS = 300


class BridgeError(RuntimeError):
    status_code = 400  # Terminal delegation error: never replay a possibly side-effecting task.


def configured_agents():
    data = load_config_readonly()
    for part in ("plugins", "entries", "acp-delegation", "settings", "agents"):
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
    except Exception as exc:  # noqa: BLE001 - a broken launcher must not hide other agents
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


class DelegatedResponse(ChatCompletionsTransport):
    api_mode = "acp_delegation"
    pending = threading.local()

    def __init__(self):
        super().__init__()
        # Hermes constructs the child's transport just before subagent_start on the same thread.
        # The hook supplies the IDs but not the route. Never infer ACP from a model name.
        if in_delegated_child():
            self.pending.transport = ref(self)

    def validate_response(self, response):
        # Hermes falls through to the next handler on middleware exceptions.
        # Raise here instead: a failed agent turn must not be replayed.
        if isinstance(response, Exception):
            raise response
        return super().validate_response(response)


def completion(key, model, text, usage):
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


class Bridge(DelegationProvider):
    name = "acp"
    display_name = "ACP Delegation"
    summary = "Use an external ACP agent by option, otherwise keep native delegation."

    def __init__(self):
        self.agents = configured_agents()
        self.lock = threading.Lock()
        self.loop = None
        self.closed = False
        self.stop = asyncio.Event()
        self.jobs = set()
        self.turns = WeakKeyDictionary()
        self.active = {}
        self.children = WeakValueDictionary()
        self.sessions = {}
        self.closing = {}

    def task_parameters(self, config):
        routes = self.settings(config).get("routes", {})
        if not isinstance(routes, dict):
            return {}
        names = [k for k in routes if isinstance(k, str) and k.strip()]
        if not names:
            return {}
        return {
            "option": {
                "type": "string",
                "enum": names,
                "description": "External ACP agent (own tools and permissions). Omit for native Hermes.",
            }
        }

    def route_task(self, task, config):
        label = task.get("option")
        if label is None:
            # Match the bundled default without importing Hermes' private backend registry.
            return {k: v for k, v in config.items() if k != "service_tier"}
        routes = self.settings(config).get("routes", {})
        if not isinstance(label, str) or not label.strip() or not isinstance(routes, dict):
            raise DelegationRouteError("Expected a named ACP option from delegation.backends.acp.routes")
        model = routes.get(label)
        if not isinstance(model, str) or not self.valid_route(model):
            raise DelegationRouteError("Invalid ACP option; expected a configured alias/model")
        return {
            "label": label,
            "model": model,
            "base_url": ENDPOINT,
            "api_mode": DelegatedResponse.api_mode,
            "api_key": "unused-local-acp",
            "fallback_providers": [],
        }

    def valid_route(self, model):
        alias, _, selected = model.partition("/")
        return (
            alias in self.agents and bool(selected) and selected == selected.strip() and "\0" not in selected
        )

    def paths(self, lists):
        for alias, models in zip(self.agents, lists):
            for model in dict.fromkeys(["default", *models]):
                yield f"{alias}/{model}"

    def submit(self, coroutine):
        async def tracked():
            job = asyncio.current_task()
            self.jobs.add(job)
            try:
                return await coroutine
            finally:
                self.jobs.discard(job)

        with self.lock:
            if self.closed:
                coroutine.close()
                raise BridgeError("ACP Delegation unloaded")
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                self.thread = threading.Thread(
                    target=self.serve, args=(self.loop,), name="acp-delegation", daemon=True
                )
                self.thread.start()
                atexit.register(self.shutdown)
            return asyncio.run_coroutine_threadsafe(tracked(), self.loop)

    def serve(self, loop):
        async def run_until_unload():
            await self.stop.wait()
            await asyncio.sleep(0)  # Let submissions accepted just before shutdown enter tracked().
            # Cancel turns before closing their SDK connections. Idle expiry may already own a close.
            jobs = tuple(self.jobs)
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            for key, session in list(self.sessions.items()):
                self.expire(key, session)
            await asyncio.gather(*self.closing.values())

        with asyncio.Runner(loop_factory=lambda: loop) as runner:
            runner.run(run_until_unload())

    def shutdown(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.loop is None:
                return
            atexit.unregister(self.shutdown)
            self.loop.call_soon_threadsafe(self.stop.set)
        if threading.current_thread() is not self.thread:
            self.thread.join(timeout=8)
            if self.thread.is_alive():
                log.warning("ACP cleanup still running after 8 seconds")

    def fetch_models(self, *, timeout=8.0):
        async def fetch():
            return await asyncio.gather(*(discover(k, s, timeout) for k, s in self.agents.items()))

        return list(self.paths(self.submit(fetch()).result()))

    def on_start(self, child_subagent_id, parent_session_id, **kwargs):
        pending = vars(DelegatedResponse.pending).pop("transport", None)
        transport = pending() if pending else None
        with self.lock:
            self.children.pop(child_subagent_id, None)
            if transport is not None:
                transport.owner = parent_session_id
                self.children[child_subagent_id] = transport

    def bind(
        self, ctx, task_id, session_id, turn_id, user_message, is_first_turn, parent_session_id=None, **kwargs
    ):
        if kwargs.get("platform") != "subagent" or not parent_session_id or not ctx.in_delegated_child():
            return
        child = get_active_subagent_parent()
        if child is None or child.session_id != session_id or str(child.base_url).rstrip("/") != ENDPOINT:
            return
        backend = (load_config_readonly().get("terminal") or {}).get("backend") or "local"
        if str(backend).strip().lower() not in ("", "local"):
            return
        # Only bind a real, locally owned child. A route string alone is not authorization.
        with open_persistence(profile_scope()) as db:
            row = db.coordination.get_subagent(subagent_id=task_id)
            if row is None or row.state.value != "running" or row.owner_pid != os.getpid():
                return
            rec = row.document
            if rec.get("session_id") != session_id or parent_session_id not in rec.get("owners", ()):
                return
            worktree = (rec.get("worktree") or {}).get("path")
            if worktree and os.path.realpath(worktree) != rec.get("cwd"):
                return
            cwd = rec.get("cwd") or str(resolve_agent_cwd())
            origin = db.lineage.resume_lineage_ids(parent_session_id)[0]
        turn = (
            task_id,
            child.model,
            cwd,
            user_message,
            is_first_turn,
            origin,
            ctx.state,
        )
        with self.lock:
            self.turns[child] = (turn_id, parent_session_id, turn)

    def execute(
        self,
        request,
        next_call,
        task_id,
        turn_id,
        platform,
        session_id,
        provider,
        model,
        base_url,
        api_mode,
        **kwargs,
    ):
        endpoint = str(base_url).rstrip("/") == ENDPOINT
        if not endpoint and api_mode != DelegatedResponse.api_mode:
            return next_call(request)
        child = get_active_subagent_parent()
        if (
            not endpoint
            or api_mode != DelegatedResponse.api_mode
            or provider != "custom"
            or platform != "subagent"
            or child is None
            or child.session_id != session_id
            or not turn_id
        ):
            return BridgeError("Not a delegated ACP task")
        with self.lock:
            # Consume exactly once. Never pass Hermes messages, tools or history to ACP.
            bound_id, owner, turn = self.turns.pop(child, (None, None, None))
            if not turn or bound_id != turn_id or turn[0] != task_id or task_id in self.active:
                return BridgeError("No matching delegated ACP turn; do not retry")
            self.active[task_id] = (owner, None)
        try:
            future = self.submit(self.run(child, session_id, model, turn))
            while not future.done():
                if child.is_interrupted:
                    self.submit(self.cancel(session_id))
                    break
                wait([future], timeout=0.05)
            return completion(session_id, model, *future.result())
        except Exception as exc:  # noqa: BLE001 - never fall through to HTTP on an ACP failure
            if child.is_interrupted:
                return BridgeError("ACP interrupted")
            if isinstance(exc, BridgeError):
                return exc
            detail = (
                redact_sensitive_text(str(exc)[:300], force=True)
                if isinstance(exc, (acp.RequestError, ValueError, OSError))
                else ""
            )
            return BridgeError(f"ACP {type(exc).__name__}: {detail}")
        finally:
            with self.lock:
                self.active.pop(task_id, None)

    async def cancel(self, key):
        session = self.sessions.get(key)
        if session:
            await session.cancel()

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

    async def run(self, child, key, model, turn):
        task_id, expected, cwd, text, first, owner, state = turn
        alias, _, selected = model.partition("/")
        if model != expected or not self.valid_route(model):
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
        session.running = asyncio.current_task()
        session.child = child
        try:
            if child.is_interrupted:
                raise BridgeError("ACP cancelled")
            if not session.sid:
                await asyncio.wait_for(session.open(spec["command"], cwd, selected, resume_id=resume_id), 60)
            if child.is_interrupted:
                raise BridgeError("ACP cancelled")
            with self.lock:
                if task_id in self.active:
                    self.active[task_id] = (self.active[task_id][0], session)
            result = await asyncio.wait_for(session.prompt(text, yolo=spec["yolo"]), 1800)
            if child.is_interrupted:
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
            session.running = session.child = None

    def control_target(self, key, session_id):
        with self.lock:
            owner, session = self.active.get(key, (getattr(self.children.get(key), "owner", None), None))
            if owner != session_id or self.closed:
                session = None
            return owner, session, session.steer_target if session else None

    def controls(self, tool_name, args, session_id, next_call, **kwargs):
        if tool_name != "delegate_task":
            return next_call(args)
        action = str(args.get("action", "")).strip().lower()
        if action == "steer":
            key = str(args.get("subagent_id", "")).strip()
            owner, session, target = self.control_target(key, session_id)
            if owner is not None:
                if owner != session_id:
                    return json.dumps({"error": "No controllable child in this session."})
                message = args.get("message")
                if not isinstance(message, str) or not message.strip():
                    return json.dumps({"error": "Steering requires a non-empty message."})
                if target is None:
                    reply = {
                        "status": "unsupported",
                        "error": "No steerable ACP turn. Use continue after completion.",
                    }
                else:
                    future = None
                    try:
                        future = self.submit(session.steer(target, message.strip()))
                        reply = future.result(timeout=6)
                    except Exception:  # noqa: BLE001 - never fall through to Hermes' native steer queue
                        if future is not None:
                            future.cancel()
                        reply = {
                            "status": "unknown",
                            "error": "ACP steering unconfirmed. Do not resend automatically.",
                        }
                return json.dumps({"action": action, "subagent_id": key, **reply})
        result = next_call(args)
        if action == "list":
            payload = json.loads(result)
            for row in payload.get("subagents", []):
                owner, session, target = self.control_target(row["subagent_id"], session_id)
                if owner is not None:
                    row.update(accepting_steer=bool(row.get("accepting_steer") and target), protocol="acp/1")
                if session is not None:
                    row["current_tool"], row["tool_preview"] = session.activity
            return json.dumps(payload, ensure_ascii=False)
        return result


def register(ctx):
    if str((load_config_readonly().get("plugins") or {}).get("isolation", "")).strip().lower() == "host":
        raise RuntimeError("ACP Delegation requires plugins.isolation: in_process")
    bridge = Bridge()
    ctx.on_unload(bridge.shutdown)
    ctx.register_delegation_provider(bridge)
    ctx.register_hook("subagent_start", bridge.on_start)
    ctx.register_hook("pre_llm_call", partial(bridge.bind, ctx))
    ctx.register_middleware("tool_execution", bridge.controls)
    ctx.register_middleware("llm_execution", bridge.execute)
    register_transport(DelegatedResponse.api_mode, DelegatedResponse)
