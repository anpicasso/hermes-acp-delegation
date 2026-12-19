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
from contextvars import ContextVar
from functools import partial
from queue import Empty, SimpleQueue
from types import SimpleNamespace
from weakref import WeakKeyDictionary, WeakValueDictionary, ref

import acp
from agent.delegation_backends import pinned_backend
from agent.delegation_provider import DelegationProvider, DelegationRouteError
from agent.redact import redact_sensitive_text
from agent.runtime_cwd import resolve_agent_cwd
from agent.subagent_lifecycle import get_active_subagent_parent
from agent.transports import register_transport
from agent.transports.chat_completions import ChatCompletionsTransport
from hermes_cli.config import load_config_readonly
from hermes_cli.plugin_session import in_delegated_child
from openai.types.chat import ChatCompletion, ChatCompletionChunk
from persistence_assembly import open_persistence, profile_scope
from providers import get_provider_profile, register_provider
from providers.base import ProviderProfile

from .session import ProcessExited, Session, split_selection

ENDPOINT = "acp-delegation://local/v1"
log = logging.getLogger(__name__)
IDLE_SECONDS = 300


class BridgeError(RuntimeError):
    """The delegated turn ended without a usable response."""


def classify_error(error, **kwargs):
    if isinstance(error, BridgeError):
        return {"reason": "incomplete_response", "retryable": False, "should_fallback": False}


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


def local_terminal():
    backend = (load_config_readonly().get("terminal") or {}).get("backend") or "local"
    return str(backend).strip().lower() in ("", "local")


async def discover(command, cwd):
    session = Session()
    try:
        result = await asyncio.wait_for(session.discover(command, cwd), 60)
        # Keep the optional quota timeout separate from the model discovery budget.
        result["quota"] = await session.adapter.quota(session, session.quota_advertised)
        return result
    finally:
        await session.close()


def claim_session(state, identity, selected, *, worktree=None, legacy=None):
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
        saved = state.get(identity, ...)
        if saved is ... and legacy is not None:
            # v5.2 bound even a transient parent cwd to the digest. Only migrate an exact match.
            identity, cwd = legacy
            saved = state.get(identity)
            if isinstance(saved, dict) and "cwd" not in saved:
                saved = {**saved, "cwd": os.path.realpath(cwd)}
        if not isinstance(saved, dict) or not all(
            isinstance(saved.get(k), str) and saved[k].strip() for k in ("sid", "model", "cwd")
        ):
            raise BridgeError("No matching resumable ACP session; start a new delegation")
        cwd = saved["cwd"]
        if not os.path.isdir(cwd) or os.path.realpath(cwd) != cwd or (worktree and cwd != worktree):
            raise BridgeError("Original ACP workspace unavailable; no prompt sent")
        model, _ = split_selection(selected, [saved["model"]])
        if model not in ("default", saved["model"]):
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


def provider_name(model):
    return "acp-delegation-" + model.partition("/")[0]


class ACPProfile(ProviderProfile):
    # The provider registry outlives a bridge. Never store a session or a child on a profile.
    pending: ContextVar[dict | None] = ContextVar("acp_delegation_turn", default=None)

    def listed(self) -> bool:
        # Delegation only. A saved login would otherwise unhide this transport.
        return False

    def create_client(self, **options):
        def create(*, model, stream=False, acp_turn=None, **kwargs):
            pending = self.pending.get()
            start = pending.pop((self.name, model, acp_turn), None) if pending else None
            if start is None:
                raise BridgeError("No matching delegated ACP turn; do not retry")
            return start(stream)

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=lambda: None)


def stream_chunks(child, key, model, events, future):
    chunk = partial(ChatCompletionChunk, id="acp-" + key, created=int(time.time()), model=model,
                    object="chat.completion.chunk")
    future.add_done_callback(lambda _: events.put(None))
    while True:
        if child.is_interrupted:
            raise BridgeError("ACP interrupted")
        try:
            item = events.get(timeout=0.05)
        except Empty:
            continue
        if item is None:
            break
        event, text = item
        if event == "acp.message":
            yield chunk(choices=[{"index": 0, "delta": {"content": text}}])
        else:
            # Only event types cross the stream. Never turn ACP tools into Hermes tool calls.
            yield chunk(choices=[], acp_event=event)
    # Do not let the HTTP stream layer retry an ACP process exit as a dropped connection.
    if future.cancelled() or future.exception() is not None:
        raise BridgeError("ACP turn failed")
    result = completion(key, model, *future.result())
    yield chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}], usage=result.usage)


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

    def routes(self, config):
        settings = self.settings(config)
        if "routes" not in settings:
            return {alias: f"{alias}/default" for alias in self.agents}
        routes = settings["routes"]
        return routes if isinstance(routes, dict) else {}

    def dynamic_clients(self, routes):
        return sorted(alias for alias in self.agents if routes.get(alias) == f"{alias}/default")

    def discovery_clients(self):
        cfg = load_config_readonly().get("delegation") or {}
        if str(cfg.get("backend", "")).strip().lower() != self.name:
            return []
        return self.dynamic_clients(self.routes(cfg))

    def task_parameters(self, config):
        routes = self.routes(config)
        names = [k for k, v in routes.items() if isinstance(k, str) and k.strip() and self.valid_route(v)]
        if not names:
            return {}
        clients = self.dynamic_clients(routes)
        description = (
            f"Omit for native Hermes. External ACP routes (own tools and permissions): {', '.join(names)}"
        )
        if not clients:
            return {"option": {"type": "string", "enum": names, "description": description}}
        description += (
            f". For {', '.join(clients)}, also accept client/model or client/model@reasoning. "
            "Use acp_discover(client) for quota, exact model IDs and reasoning efforts; do not guess."
        )
        return {"option": {"type": "string", "description": description}}

    def route_task(self, task, config):
        label = task.get("option")
        if label is None:
            # Match the bundled default without importing Hermes' private backend registry.
            return {k: v for k, v in config.items() if k != "service_tier"}
        routes = self.routes(config)
        if not isinstance(label, str) or not label.strip():
            raise DelegationRouteError("Expected an ACP route name or client/model@reasoning")
        model = routes.get(label)
        client = label.partition("/")[0]
        # A named pin must not grant access to the rest of that client's catalog.
        if label not in routes and client in self.dynamic_clients(routes):
            model = label
        if not self.valid_route(model):
            raise DelegationRouteError("Invalid ACP option; use a configured route or client/model@reasoning")
        return {
            "label": label,
            "model": model,
            "base_url": ENDPOINT,
            "api_mode": DelegatedResponse.api_mode,
            "provider": provider_name(model),
            "fallback_providers": [],
        }

    def valid_route(self, model):
        if not isinstance(model, str):
            return False
        alias, _, selected = model.partition("/")
        return (
            alias in self.agents
            and bool(selected)
            and selected == selected.strip()
            and selected.isprintable()
            and not selected.startswith("@")
            and not selected.endswith("@")
        )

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

    def discover(self, args, **kwargs):
        if pinned_backend(get_active_subagent_parent()) not in ("", self.name):
            return json.dumps({"error": "This session is not using the acp delegation backend."})
        client = args.get("client")
        if set(args) != {"client"} or client not in self.discovery_clients():
            return json.dumps({"error": "Specify exactly one configured ACP client."})
        if in_delegated_child() or not local_terminal():
            return json.dumps({"error": "ACP discovery requires a local parent session."})
        spec = self.agents[client]
        if "models" in spec:
            result = {
                "default": None,
                "quota": None,
                "capabilities": {"steer": None, "resume": None},
                "models": [{"ids": spec["models"] or ["default"], "efforts": None}],
            }
        else:
            try:
                result = self.submit(discover(spec["command"], str(resolve_agent_cwd()))).result()
            except Exception as exc:  # noqa: BLE001 - never return launcher arguments or server output
                result = {
                    "error": f"ACP discovery failed ({type(exc).__name__}). Check the launcher and login."
                }
        return json.dumps({"client": client, **result}, ensure_ascii=False, separators=(",", ":"))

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
        if not local_terminal():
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
            cwd if worktree else None,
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
            or not self.valid_route(model)
            or provider not in ("custom", provider_name(model))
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
        future = None
        callback = getattr(child, "tool_progress_callback", None)

        def start(stream):
            nonlocal future
            events = SimpleQueue() if stream else None

            def progress(event, name, preview, *args, **kw):
                if events is not None:
                    events.put((event, preview if event == "acp.message" else None))
                    if event == "acp.message":
                        return  # Hermes already writes streamed text to the live transcript.
                if callback and event not in ("acp.thinking", "acp.tool_update"):
                    callback("subagent.text" if event == "acp.message" else event, name, preview, *args, **kw)

            future = self.submit(self.run(child, session_id, model, turn, progress))
            if events is not None:
                return stream_chunks(child, session_id, model, events, future)
            while not future.done():
                if child.is_interrupted:
                    raise BridgeError("ACP interrupted")
                wait([future], timeout=0.05)
            return completion(session_id, model, *future.result())

        try:
            if provider == "custom":
                # Legacy model_map and fixed routes with api_key resolve to Hermes' HTTP client.
                return start(False)
            profile = get_provider_profile(provider)
            if not isinstance(profile, ACPProfile):
                return BridgeError("ACP transport unavailable; no prompt sent")
            nonce = secrets.token_hex(16)
            pending = {(provider, model, nonce): start}
            binding = profile.pending.set(pending)
            try:
                next_call({"model": model, "messages": [], "acp_turn": nonce})
            finally:
                pending.clear()
                profile.pending.reset(binding)
            if future is None or not future.done():
                return BridgeError("Incomplete ACP stream; do not retry")
            # Only a validated end_turn is authoritative, including a permission denial prefix.
            return completion(session_id, model, *future.result())
        except Exception as exc:  # noqa: BLE001 - never fall through to HTTP on an ACP failure
            if child.is_interrupted:
                return BridgeError("ACP interrupted")
            # Middleware wraps client exceptions; use the original ACP failure for diagnostics.
            if future is not None and future.done() and not future.cancelled():
                exc = future.exception() or exc
            if isinstance(exc, BridgeError):
                return exc
            if isinstance(exc, (OSError, EOFError)):
                # A retryable connection exception here would let Hermes replay the whole turn.
                with self.lock:
                    session = self.active[task_id][1]
                reason = str(exc) if isinstance(exc, ProcessExited) else type(exc).__name__
                outcome = "outcome unknown; do not replay" if session else "no prompt sent"
                return BridgeError(f"ACP transport failure ({reason}); {outcome}")
            detail = (
                redact_sensitive_text(str(exc)[:300], force=True)
                if isinstance(exc, (acp.RequestError, ValueError))
                else ""
            )
            return BridgeError(f"ACP {type(exc).__name__}: {detail}")
        finally:
            with self.lock:
                self.active.pop(task_id, None)
            if future is not None and not future.done():
                try:
                    self.submit(self.cancel(session_id))
                except BridgeError:  # Unload already cancels all jobs.
                    pass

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

    async def run(self, child, key, model, turn, progress=None):
        task_id, expected, cwd, text, first, owner, state, worktree = turn
        alias, _, selected = model.partition("/")
        if model != expected or not self.valid_route(model):
            raise BridgeError("Invalid ACP route; expected configured alias/model")
        if not cwd or not isinstance(text, str) or not text.strip():
            raise BridgeError("ACP requires a local workspace and a nonempty text task")
        spec = self.agents[alias]

        # Only an isolated worktree is an identity boundary. An inherited parent cwd can drift.
        def session_key(workspace):
            binding = [key, task_id, owner, model, workspace, spec["command"]]
            return hashlib.sha256(json.dumps(binding).encode()).hexdigest()

        identity = session_key({"worktree": worktree})
        if key in self.closing:
            await asyncio.shield(self.closing[key])
        session = self.sessions.get(key)
        if session and (first or session.identity != identity or session.running):
            raise BridgeError("ACP session identity mismatch or concurrent turn")
        saved = None

        if not first and (not session or session.checkpoint is not None):
            try:
                saved = claim_session(
                    state, identity, selected, worktree=worktree, legacy=(session_key(cwd), cwd)
                )
            except BridgeError:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                raise BridgeError("Cannot verify ACP continuation state; no prompt sent") from exc

        if saved:
            cwd = saved["cwd"]
        elif session:
            if not os.path.isdir(session.cwd) or os.path.realpath(session.cwd) != session.cwd:
                raise BridgeError("Original ACP workspace unavailable; no prompt sent")
        else:
            cwd = os.path.realpath(cwd)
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
        session.progress = progress
        try:
            if child.is_interrupted:
                raise BridgeError("ACP cancelled")
            if not session.sid:
                resume = {"resume_id": saved["sid"], "resume_model": saved["model"]} if saved else {}
                await asyncio.wait_for(session.open(spec["command"], cwd, selected, **resume), 60)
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
                    record = {
                        "sid": session.sid, "model": session.model, "cwd": session.cwd,
                        "revision": secrets.token_hex(16),
                    }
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
            session.running = session.progress = None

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
                    row["resolved_model"] = session.resolved_model
                    row["current_tool"], row["tool_preview"] = session.activity
            return json.dumps(payload, ensure_ascii=False)
        return result


def register(ctx):
    if str((load_config_readonly().get("plugins") or {}).get("isolation", "")).strip().lower() == "host":
        raise RuntimeError("ACP Delegation requires plugins.isolation: in_process")
    bridge = Bridge()
    for alias, spec in bridge.agents.items():
        name = provider_name(alias)
        existing = get_provider_profile(name)
        if existing is not None and existing.base_url != ENDPOINT:
            raise RuntimeError(f"Provider name already in use: {name}")
        register_provider(
            ACPProfile(
                name=name, display_name=f"ACP Delegation ({alias})", hidden=True,
                auth_type="external_process", process_command=spec["command"][0], base_url=ENDPOINT,
                supports_streaming=True, supports_model_listing=False, strict_client=True,
            )
        )
    ctx.on_unload(bridge.shutdown)
    ctx.register_delegation_provider(bridge)
    ctx.register_hook("subagent_start", bridge.on_start)
    ctx.register_hook("transform_api_error_classification", classify_error)
    ctx.register_hook("pre_llm_call", partial(bridge.bind, ctx))
    ctx.register_middleware("tool_execution", bridge.controls)
    ctx.register_middleware("llm_execution", bridge.execute)
    register_transport(DelegatedResponse.api_mode, DelegatedResponse)

    clients = bridge.discovery_clients()
    if not clients:
        return
    ctx.register_tool(
        name="acp_discover",
        toolset="delegation",
        schema={
            "name": "acp_discover",
            "description": (
                "List one ACP client's model IDs grouped by reasoning efforts, default and steer/resume "
                "support, plus account quota when available. Dynamic clients start a temporary session; "
                "clients that advertise /usage but not quota/status may receive that command. "
                "Null means unknown; [] means no effort selector. Use only routes allowed by delegate_task."
            ),
            "parameters": {
                "type": "object",
                "properties": {"client": {"type": "string", "enum": clients}},
                "required": ["client"],
                "additionalProperties": False,
            },
        },
        handler=bridge.discover,
        check_fn=lambda: bool(bridge.discovery_clients()),
    )
