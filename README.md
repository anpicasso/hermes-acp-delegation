# Hermes ACP Bridge

Keep Hermes as the parent. Delegate a **whole task**, including the tool loop, to a local [ACP v1](https://agentclientprotocol.com/protocol/v1/prompt-turn) agent.

`acp-bridge` registers as a [Hermes model provider](https://hermes-agent.nousresearch.com/docs/developer-guide/model-provider-plugin) with `auth_type="external_process"`. That lets Hermes select a destination with `provider` and `model`. A route like `pup/default` means **ask Code Puppy to do the work**, not **use Code Puppy's model to run Hermes tools**.

- **Hermes** chooses the destination, sends the brief, tracks the child and receives progress and the final answer.
- **The external agent** runs inference, decides what to do next and executes its own tools. Its ACP mode determines which instructions, login, settings, permissions and MCP servers it loads. These can differ from its interactive CLI.

Keep your normal main model. Replacing it would defeat the point of using Hermes as the orchestrator. This bridge deliberately rejects calls without a fresh delegated turn. It is not a general inference endpoint and **never forwards Hermes tools or MCP servers**.

Use [classic delegation](#classic-delegation) for one destination or [Advanced Delegation](#advanced-delegation-choose-per-task) to choose a different agent for each task. Neither requires a Hermes profile per agent.

## Install

Use a local Hermes backend with the official Python `agent-client-protocol` SDK available in the Hermes interpreter. Tested with Hermes `f6a0b110`, [Advanced Delegation](https://github.com/NousResearch/hermes-official-plugins/tree/main/advanced-delegation) `1.2.1` and SDK `0.9.0`. The bridge reads Hermes' in-process child registry and workspace helpers; rerun the smoke check after upgrading Hermes.

Install both components in the **delegating** profile, with Git access to this private repository. The provider runs ACP; `acp-bridge-controls` binds the brief and handles controls. Hermes loads provider and middleware plugins separately.

```sh
hermes plugins install anpicasso/hermes-acp-bridge/provider --enable
hermes plugins install anpicasso/hermes-acp-bridge/controls --enable
```

## Define local agents

Merge these examples into the existing `plugins` block of the delegating profile's `$HERMES_HOME/config.yaml` (normally `~/.hermes/config.yaml`). Keep only trusted agents. These are examples, not built-in aliases.

> **Upgrading to 0.3.1:** Update both components and restart all delegating processes. Omitting `yolo` now means **`false`**, unlike 0.3.0. Explicit values are unchanged. Set `yolo: true` only on trusted aliases that need [unattended approvals](#who-approves-a-tool-call). From 0.2.x, move the alias map from `acp-bridge.yaml` to `plugins.entries.acp-bridge.settings.agents`. The old file is ignored.

```yaml
plugins:
  entries:
    acp-bridge:
      settings:
        agents:
          agy:
            command: [agy, acp]
          opencode:
            command: [opencode, acp]
          codex:
            command: [npx, -y, "@agentclientprotocol/codex-acp@2.15.0"]
          claude:
            command: [npx, -y, "@agentclientprotocol/claude-agent-acp@0.117.1"]
          pup:
            command: [uvx, code-puppy, acp]
            yolo: false  # Optional: this is the default for every alias.
```

Each command is a **trusted operator-defined argv array**, run without a shell. Check the executable is on the gateway's `PATH` or use an absolute path. Sign in through each agent first. Use a trusted launcher if the agent needs a different environment. Do not put secrets in argv or in delegation prompts. Pin and review packages before running them.

- Each alias exposes `alias/default` (leave the agent's model alone) and `alias/<exact model ID>`. IDs can contain `/` or `:`. Only the first slash separates the alias.
- Model discovery opens temporary ACP sessions in the current directory, **without sending a prompt**. This can start tools or MCPs configured by the agent. To avoid launching an agent for discovery, add `models: ["my-model"]` alongside `command`, or `models: []` for default only. This sets the advertised list, not an access policy.
- Explicit selections must be advertised by the session's model `configOptions` and confirmed if changed. Unknown models fail before the task runs. If the agent exposes no model selector, use `/default`.

Restart the delegating process after changing an alias or its approval policy. Merge the examples below into the same profile's `config.yaml`.

## Auxiliary models: the `/review` exception

Most `auxiliary.*` tasks call a model directly. Hermes can resolve an `external_process` client for them, but **this bridge needs a delegated child**. Keep compression, title generation, vision and the approval classifier on regular models.

[`/review`](https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation#review-model) is different: Hermes launches a reviewer subagent. To send only reviews to an external agent, pin the reviewer without changing your main model or delegation backend:

```yaml
auxiliary:
  review:
    provider: acp-bridge
    model: claude/haiku
```

Use `claude/default` if `haiku` is not advertised. Run `/review check the setup instructions against the README`. An explicit review route bypasses the delegation backend, including `model_map`.

**Privacy:** Hermes includes up to ten recent user/assistant messages in the review brief and can include loaded skill names. That text leaves Hermes even though the bridge does not replay history. Instructions referring to Hermes-only tools do not give the reviewer those tools. For tighter control over what you share, delegate an explicit goal instead.

## Classic delegation

For one fixed external destination, use the built-in `default` backend. No Advanced Delegation plugin needed. This affects ordinary delegated tasks, not just reviews.

```yaml
delegation:
  backend: default
  provider: acp-bridge
  model: pup/default
  fallback_providers: []
```

Start a new conversation and ask Hermes to delegate a task. The parent calls the existing `delegate_task` without `option`:

```json
{"action":"spawn","tasks":[{"goal":"Read README.md with your own tools and summarize the install steps. Do not edit files."}]}
```

## Advanced Delegation: choose per task

Recommended when Hermes should decide **which agent** to use, not just which model. [Advanced Delegation](https://github.com/NousResearch/hermes-official-plugins/tree/main/advanced-delegation) adds named routes to the same `delegate_task` tool. Use `model_map`, not `profile_routes`: the latter selects other Hermes profiles.

```sh
hermes plugins install advanced-delegation --enable
```

Use this `delegation` block **instead of** the classic one, preserving any existing options. The provider's model list is for discovery. Only the names and descriptions in `options` become choices for the parent. You can mix regular Hermes routes and ACP routes in one list.

```yaml
delegation:
  backend: model_map
  backends:
    model_map:
      options:
        - {name: agy, description: "Delegate to Antigravity", provider: acp-bridge, model: agy/default, fallback_providers: []}
        - {name: opencode, description: "Delegate to OpenCode", provider: acp-bridge, model: opencode/default, fallback_providers: []}
        - {name: codex, description: "Delegate to Codex", provider: acp-bridge, model: codex/default, fallback_providers: []}
        - {name: claude, description: "Delegate to Claude", provider: acp-bridge, model: claude/default, fallback_providers: []}
        - {name: pup, description: "Delegate to Code Puppy", provider: acp-bridge, model: pup/default, fallback_providers: []}
```

For example, pin `codex/gpt-6-astra` if advertised. Several options can target different models of the same agent. Leave fallbacks off for ACP routes: a failed response does not prove the external agent made no changes.

Restart Hermes and start a new conversation. The parent can send two independent tasks to different agents in one call:

```json
{
  "action": "spawn",
  "tasks": [
    {"option": "pup", "goal": "Read README.md and list the install steps. Do not edit files."},
    {"option": "codex", "goal": "Check the plugin manifests for missing dependencies. Do not edit files."}
  ]
}
```

If a task omits `option`, `model_map` uses `delegation.backends.model_map.default` when set to a valid option name, otherwise the parent's route. The classic `delegation.provider` and `delegation.model` settings are inactive in this mode. Hermes still owns child limits, result delivery and the `route` report. The bridge handles only children routed to `acp-bridge`.

## Control and trust boundaries

- **Spawn:** one stdio process and ACP session per child. Only the current delegated text (goal, explicit context or follow-up) goes into `session/prompt`. No Hermes system prompt, automatic history replay, tool schemas, credential injection or MCP forwarding (`mcpServers: []`). No client filesystem or terminal capability. The bridge never turns agent output into Hermes tool calls.
- **List and trace:** use `delegate_task` as usual. Live ACP children report `protocol: acp/1` and `accepting_steer: false`. Hermes' live transcript receives agent text, tool categories/status and context usage when emitted, not raw tool arguments. Turn token counts are returned when available. Treat transcripts and results as sensitive, untrusted content.
- **Plans:** when the agent sends a [plan](https://agentclientprotocol.com/protocol/v1/agent-plan), the trace shows a preview such as `[ACP Plan 1/3] ✓ Read | → Fix | ○ Check`. Each update replaces the previous plan, including an empty one. Identical snapshots are skipped. Plan text is not appended to the answer.
- **Continue:** send a follow-up to the completed child. The bridge reuses the live session for up to five idle minutes, then requires [native resume](#continuing-after-idle-expiry-or-a-restart). Startup timeout: 60 seconds; turn timeout: 30 minutes.
- **Stop:** asks the active session to cancel via `session/cancel` and closes the process on interruption. It cannot roll back actions already taken. **Steer** returns `unsupported` for a live ACP child; never injects a concurrent prompt, queues a hidden follow-up or restarts a job. Use `continue` after completion.
- **Not a sandbox:** local agents run as the same OS user, with their own access to disk and network. Hermes tool restrictions do not restrict them. Only delegate to trusted agents, in trusted workspaces. Use a separate OS sandbox where needed. No vendor extensions or CLI fallbacks.

### Continuing after idle expiry or a restart

The bridge asks for [`session/close`](https://agentclientprotocol.com/protocol/v1/session-setup) when advertised, including after discovery, idle expiry, interruption and normal shutdown. It releases the process even if close fails. A successful turn alone does not close the session.

After a successful turn, `acp-bridge-controls` saves the ACP session ID, original model and a revision in profile-scoped `ctx.state` if the agent advertises `session/resume` and reports a model. The key binds the child and task to the parent conversation (including compression), route, workspace and launcher. No prompt, tool output or transcript is stored here. Hermes and the agent can still keep their own history.

Only one process can claim a saved revision. If another process advanced the session, the bridge discards the stale copy and resumes the latest one. An unreadable or invalidated record blocks continuation. A session that could never be saved can still continue in its original live process.

`continue` must target the original child, and Hermes must still authorize and reconstruct it. If the old process is gone, the bridge resumes the same ACP ID with `mcpServers: []`, reselects the original model if necessary and confirms it before sending **only the new message**. The bridge also tracks `config_option_update` on live sessions and restores the original model before the next prompt if it changed. This includes the initial model reported for `/default`. If the original ID is unavailable, the bridge stops before sending the follow-up. It never guesses an equivalent ID, creates a replacement session or replays the task.

In live tests, Antigravity, OpenCode, Codex and Claude resumed with explicitly selected models. Claude's `/default` reported `fable[1m]` at launch but offered only `fable` for that selection on resume. Use a stable explicit ID such as `claude/haiku` if available. Code Puppy did not advertise resume: continue while the process is live. After a stopped or failed prompt, inspect any side effects before starting another delegation.

## Who approves a tool call?

The external agent can allow or block a tool on its own. Only a [permission request sent over ACP (`session/request_permission`)](https://agentclientprotocol.com/protocol/v1/tool-calls) reaches the bridge. A tool trace is not a permission request. **YOLO is not required to delegate.**

Set `yolo` alongside `command` per alias. Use a YAML boolean, not a string. The policy applies to all routes using that alias, including reviews and continuations.

- **`false` (default):** the bridge answers `cancelled` to the permission request. It does not cancel the delegation or ask you in chat. The agent may continue or stop. In a Code Puppy write test, it stopped without writing; the same task with `yolo: true` received `allow_once` and wrote the file. If an agent returns an answer after a denial, the bridge flags it. This is **not** a read-only sandbox: the agent may act without asking.
- **`true` (opt-in):** during an active prompt, select a single unambiguous `allow_once` for that session. This can approve **multiple writes or commands without human review**, one request at a time. The bridge logs the decision. It never selects `allow_always`, changes modes, adds CLI flags or disables a sandbox.

Even with `yolo: true`, the bridge declines requests during discovery, setup, resume and shutdown, requests for other sessions, mode switches and ambiguous or missing one-time grants. A request can omit its tool kind if an earlier update identified the same `toolCallId` in this turn. Missing or conflicting kinds are not approved.

### Why approval policy is temporarily per alias

Hermes can [ask the originating chat](https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation#approvals-from-background-children) about its own subagent commands. That does not cover tools executed inside an ACP process:

- The [public plugin API](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/public-api) has no documented `external_process` callback to open a Hermes approval for an ACP request. A [plugin approval transport](https://hermes-agent.nousresearch.com/docs/user-guide/features/plugins#approval-transports) presents **existing** Hermes requests; it cannot create one. Approving `delegate_task` would approve the launch, not each action inside it.
- [Advanced Delegation 1.2.1](https://github.com/NousResearch/hermes-official-plugins/blob/main/advanced-delegation/model_map.py) routes tasks, not permissions. It drops `yolo` and arbitrary `request_overrides` from `options`. Hermes' `delegation.subagent_auto_approve` controls native command approvals in CLI workers, not ACP requests.

The intended home for this policy is a **trusted route setting in Advanced Delegation**, not a flag the model can pass to `delegate_task`. Once Hermes exposes an official approval callback for `external_process` and the delegation backend passes through the operator's policy, the bridge can forward requests to the originating session and retire the alias switch. This is a proposed migration, not a setting supported today. Until then, use separate aliases if two routes need different policies.

## Checks

Run `python test_permissions.py` and `python test_sessions.py` with the Hermes Python interpreter to check permissions, plan snapshots, model changes and session consistency offline.

### Live smoke check

Run with the Hermes Python interpreter, a local Advanced Delegation directory and your `config.yaml`. Only the requested agent entries are copied from the file. This uses real agent logins and may consume quota. It copies plugins to a temporary Hermes home and uses a disposable task directory. It does **not** isolate the agents' own home directories.

```sh
python smoke.py ~/.hermes/plugins/advanced-delegation ~/.hermes/config.yaml \
  agy/default opencode/default codex/default claude/haiku pup/default
```

Use one advertised route per alias, preferably an explicit model ID. The check observes real SDK traffic: ACP v1, no injected servers or Hermes tools, a native tool reading a random value, live status and trace, rejected steering, same-session recall after deleting the file and rotating the parent through Hermes compression, cold continuation after forced idle expiry when supported, then interruption with `session/cancel` and no duplicate prompt. It checks cancellation sent and Hermes interrupted, not a guarantee that a remote operation stopped.
