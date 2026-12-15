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

Create `$HERMES_HOME/acp-bridge.yaml` (normally `~/.hermes/acp-bridge.yaml`). Use only the entries you need. These are examples, not built-in aliases:

```yaml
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
```

Each command is a **trusted operator-defined argv array**, run without a shell. Check the executable is on the gateway's `PATH` or use an absolute path. Sign in through each agent first. Use a trusted launcher if the agent needs a different environment. Do not put secrets in argv or in delegation prompts. Pin and review packages before running them.

- Each alias exposes `alias/default` (leave the agent's model alone) and `alias/<exact model ID>`. IDs can contain `/` or `:`. Only the first slash separates the alias.
- Model discovery opens temporary ACP sessions in the current directory, **without sending a prompt**. This can start tools or MCPs configured by the agent. To avoid launching an agent for discovery, add `models: ["my-model"]` alongside `command`, or `models: []` for default only. This sets the advertised list, not an access policy.
- Explicit selections must be advertised by the session's model `configOptions` and confirmed if changed. Unknown models fail before the task runs. If the agent exposes no model selector, use `/default`.

Restart the delegating process after changing the agent list. Merge the examples below into the same profile's `config.yaml`.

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
- **Continue:** after a completed turn, reuse the same child ID, route, workspace and live ACP session. Idle sessions expire after five minutes. A restart, error, stop or expired session requires a new delegation. No transcript replay or silent respawn. Startup timeout: 60 seconds; turn timeout: 30 minutes.
- **Stop:** asks the active session to cancel via `session/cancel` and closes the process on interruption. It cannot roll back actions already taken. **Steer** returns `unsupported` for a live ACP child; never injects a concurrent prompt, queues a hidden follow-up or restarts a job. Use `continue` after completion.
- **Not a sandbox:** local agents run as the same OS user, with their own access to disk and network. Hermes tool restrictions do not restrict them. Only delegate to trusted agents, in trusted workspaces. Use a separate OS sandbox where needed. No vendor extensions or CLI fallbacks.

## Who approves a tool call?

The external agent can allow or block a tool on its own. Only a [permission request sent over ACP (`session/request_permission`)](https://agentclientprotocol.com/protocol/v1/tool-calls) reaches the bridge. A tool trace is not a permission request. **No YOLO setting is required to delegate.**

By default the bridge answers `cancelled` and records the refusal. If the agent returns an answer, the bridge flags the denied request. Check the result: a completed turn does not prove the requested operation ran. This is not a read-only guarantee for operations the agent never asks about.

Hermes can [ask the originating chat](https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation#approvals-from-background-children) about its own subagent commands. That does not cover tools executed inside an ACP process:

- The [public plugin API](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/public-api) has no documented `external_process` callback to open a Hermes approval for an ACP request. A [plugin approval transport](https://hermes-agent.nousresearch.com/docs/user-guide/features/plugins#approval-transports) presents **existing** Hermes requests; it cannot create one. Approving `delegate_task` would approve the launch, not each action inside it.
- [Advanced Delegation 1.2.1](https://github.com/NousResearch/hermes-official-plugins/blob/main/advanced-delegation/model_map.py) routes tasks, not permissions. It drops `yolo` and arbitrary `request_overrides` from `options`. Hermes' `delegation.subagent_auto_approve` controls native command approvals in CLI workers, not ACP requests.

### Existing opt-in: per-agent auto-approval

The current bridge accepts `yolo: true` only alongside `command` in the trusted agent's `acp-bridge.yaml` entry. It defaults to `false`. Use a YAML boolean, not a string, and restart Hermes. This applies to **every** route using that alias, including reviews and continuations.

Each request must offer one unambiguous `allow_once`. The bridge logs the decision and cancels ambiguous requests, mode switches and requests without a one-time grant. It never selects `allow_always`, adds CLI flags or disables a sandbox. **One-time applies to each request, not the entire task:** multiple writes or commands can be approved without human review.

## Checks

Run `python test_permissions.py` with the Hermes Python interpreter for the offline permission check.

### Live smoke check

Run with the Hermes Python interpreter, a local Advanced Delegation directory and your alias file. This uses real agent logins and may consume quota. It copies plugins to a temporary Hermes home and uses a disposable task directory. It does **not** isolate the agents' own home directories.

```sh
python smoke.py ~/.hermes/plugins/advanced-delegation ~/.hermes/acp-bridge.yaml \
  agy/default opencode/default codex/default claude/default pup/default
```

Use one route per alias. The check observes real SDK traffic: ACP v1, no injected servers or Hermes tools, a native tool reading a random value, live status and trace, rejected steering, recall after deleting the file in the same session, then interruption of a third turn with `session/cancel` and no duplicate prompt. It checks cancellation sent and Hermes interrupted, not a guarantee that a remote operation stopped.
