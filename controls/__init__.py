"""Hermes loads provider manifests separately from lifecycle plugins."""

import json
from functools import partial


def child_for(task_id):
    # ponytail: the public list omits the agent and its native transcript callback.
    # Read only; never change the registry or dispatch a control on someone else's behalf.
    from agent.subagents import registry

    with registry._active_subagents_lock:
        child = registry._active_subagents.get(task_id, {}).get("agent")
    if getattr(child, "provider", None) == "acp-bridge":
        return child
    return None


def bind_turn(ctx, task_id, session_id, user_message, is_first_turn, **kwargs):
    if kwargs.get("platform") != "subagent":
        return
    child = child_for(task_id)
    if child is not None and child.session_id == session_id:
        from providers import get_provider_profile

        # Take the original brief before other hooks augment the LLM request.
        bind = getattr(get_provider_profile("acp-bridge"), "bind", None)
        if bind:
            bind(child, task_id, user_message, is_first_turn, ctx.state)


def controls(tool_name, args, session_id, next_call, **kwargs):
    if tool_name != "delegate_task":
        return next_call(args)
    action = str(args.get("action", "")).strip().lower()
    if action == "steer":
        child = child_for(str(args.get("subagent_id", "")).strip())
        if child is not None:
            if getattr(child, "_parent_session_id", None) != session_id:
                return json.dumps({"error": "No controllable child in this session."})
            return json.dumps(
                {
                    "action": action,
                    "status": "unsupported",
                    "error": "No live steering in ACP v1. Use continue after the turn.",
                }
            )
    result = next_call(args)
    if action == "list":
        payload = json.loads(result)
        for row in payload.get("subagents", []):
            if child_for(row["subagent_id"]) is not None:
                row.update(accepting_steer=False, protocol="acp/1")
        return json.dumps(payload, ensure_ascii=False)
    return result


def register(ctx):
    ctx.register_hook("pre_llm_call", partial(bind_turn, ctx))
    ctx.register_middleware("tool_execution", controls)
