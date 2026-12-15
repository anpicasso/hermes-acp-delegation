# ACP Delegation

Delegate complete tasks to external [ACP v1](https://agentclientprotocol.com/protocol/v1/prompt-turn) agents through Hermes' native `delegate_task` tool. Keep your main model and your usual Hermes subagents. Add an `option` only when you want an external agent to do the work.

- **Hermes** starts and tracks the child, delivers its brief, shows progress and returns the result.
- **The external agent** runs the entire tool loop with its own instructions, credentials, tools, permissions and MCP servers. Its ACP mode may load different settings than its interactive CLI. Hermes does not export its tools or MCP servers.

`acp-delegation` is one standalone plugin, not a model provider. No extra Hermes profiles, daemon, `/model` entries or separate control plugin. Use the [included backend](#native-and-acp-tasks-together) or let [Advanced Delegation](#advanced-delegation) select routes instead.

## Install

Install in the **delegating profile** on Hermes 1.0.4 or newer. The plugin declares the official `agent-client-protocol==0.9.0` Python SDK; approve the dependency if prompted:

```sh
hermes plugins install anpicasso/hermes-acp-delegation/plugin --enable
```

Requires a **local** terminal backend and `plugins.isolation: in_process`. The plugin needs the active child for progress and cancellation. It does not work in the separate plugin host (`host`). Isolation is a profile-wide setting: review your other plugins before changing it.

**Upgrading from 0.3.x:** finish running jobs first. Disable both `acp-bridge` and `acp-bridge-controls`, install the single plugin above and move `plugins.entries.acp-bridge.settings.agents` to `plugins.entries.acp-delegation.settings.agents`. Replace old `provider: acp-bridge` routes with one of the examples below. Restart the delegating processes and start new tasks; the old plugin's session records are not migrated. `yolo` defaults to `false` (it was `true` in 0.3.0).

## Define local agents

Merge the aliases you trust into the existing `plugins` block of the delegating profile's `$HERMES_HOME/config.yaml` (normally `~/.hermes/config.yaml`). These commands are examples, not built-in aliases.

```yaml
plugins:
  isolation: in_process
  entries:
    acp-delegation:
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
          pi:
            command: [npx, -y, "pi-acp@0.0.36"]
          kiro:
            command: [kiro-cli, acp, --agent-engine=v3]
          pup:
            command: [uvx, code-puppy, acp]
            yolo: false  # Optional: this is the default for every alias.
```

[pi-acp](https://github.com/svkozak/pi-acp) needs Pi CLI (`@earendil-works/pi-coding-agent` ≥ 0.99.0). [Kiro's V3 flag](https://kiro.dev/docs/cli/v3/acp-migration/) selects the CLI engine, not the ACP version. All agents must negotiate **ACP v1**; the plugin requests version 1 and refuses other versions before opening a session.

Other [ACP registry](https://github.com/agentclientprotocol/registry) candidates include GitHub Copilot CLI (`copilot --acp`), Gemini CLI (`gemini --acp`), Kimi Code (`kimi acp`), Factory Droid (`droid exec --output-format acp-daemon`) and Mistral Vibe (`vibe-acp`). These are starting points, not tested integrations or guarantees of steering support.

Each command is a **trusted operator-defined argv array**, run without a shell. Check the executable is on the gateway's `PATH` or use an absolute path. Sign in through each agent first. Use a trusted launcher if the agent needs a different environment. Do not put secrets in argv or in delegation prompts. Pin and review packages before running them.

- Routes use `alias/default` (leave the agent's model alone) or `alias/<exact model ID>`. IDs can contain `/` or `:`. Only the first slash separates the alias.
- The smoke check discovers models by opening temporary ACP sessions in the current directory **without sending a prompt**. Building the `delegate_task` schema never launches agents. This can start tools or MCPs configured by the agent. To avoid launching an agent for discovery, add `models: ["my-model"]` alongside `command`, or `models: []` for default only. This sets the advertised list, not an access policy.
- Explicit selections must be advertised by the session's model `configOptions` and confirmed if changed. Unknown models fail before the task runs. If the agent exposes no model selector, use `/default`.

Restart the delegating process after changing an alias or its approval policy. Merge the examples below into the same profile's `config.yaml`.

## Native and ACP tasks together

Use `backend: acp` for per-task selection **without Advanced Delegation**. Keep your existing `delegation.provider`, `model` and fallback settings for normal Hermes children. Add the external options you want to expose:

```yaml
delegation:
  backend: acp
  backends:
    acp:
      routes:
        pup: pup/default
        codex: codex/default
        quick-review: claude/haiku  # Only if this agent offers haiku.
```

A single `delegate_task` call can mix both kinds of child:

```json
{
  "action": "spawn",
  "tasks": [
    {"goal": "Review README.md using the usual Hermes tools. Do not edit files."},
    {"option": "pup", "goal": "Check README.md against the source with your own tools. Do not edit files."}
  ]
}
```

- **No `option`:** follow Hermes' default routing (configured delegation route, otherwise the parent). The plugin does not intercept native model calls or native steering.
- **Named `option`:** use that exact configured `alias/model`. Unknown options are rejected, not redirected. ACP routes disable inherited fallbacks: a failed turn may already have changed files.
- Enabling the plugin alone does not switch your active backend. Select one backend per session. Switching back to `default` with your ordinary provider settings restores the standard tool schema.

## Classic delegation and review

If you want **every ordinary delegation** to go to one external agent, use the built-in `default` backend with a fixed route **instead of** the mixed configuration above:

```yaml
delegation:
  backend: default
  model: pup/default
  api_mode: acp_delegation
  base_url: acp-delegation://local/v1
  api_key: unused-local-acp
  fallback_providers: []
```

**Privacy:** When `/review` uses ACP, Hermes includes up to the last 10 user and assistant messages in the brief sent to the external agent. It may also include the names of loaded skills. Keep reviews on a native route if that context should not go to the external agent.

To send **only reviews** to ACP, keep your normal delegation settings and configure [`/review`](https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation#review-model) separately. A pinned reviewer bypasses the selected backend:

```yaml
auxiliary:
  review:
    model: claude/default
    api_mode: acp_delegation
    base_url: acp-delegation://local/v1
    api_key: unused-local-acp
```

The `api_mode` and non-HTTP `base_url` identify the local route. Copy both exactly, omit `provider` on this route and keep the placeholder `api_key`; it is not a credential. The plugin accepts only a fresh turn belonging to a running local Hermes child. `/review` creates one; direct auxiliary requests such as compression, vision and title generation do not. Do not configure ACP as your main model or a general inference endpoint.

## Advanced Delegation

Already using [Advanced Delegation](https://github.com/NousResearch/hermes-official-plugins/tree/main/advanced-delegation)? Keep both plugins enabled and select `model_map` **instead of** `acp`. Advanced Delegation owns the option names, descriptions and routing. ACP Delegation executes only the local ACP routes. You do not need to duplicate these entries in `backends.acp.routes`.

```sh
hermes plugins install advanced-delegation --enable
```

Merge the following option into your existing list. Keep any normal Hermes model options alongside it:

```yaml
delegation:
  backend: model_map
  backends:
    model_map:
      options:
        - name: pup
          description: Delegate a coding task to Code Puppy with its own tools.
          model: pup/default
          api_mode: acp_delegation
          base_url: acp-delegation://local/v1
          api_key: unused-local-acp
          fallback_providers: []
```

The same mixed example works here. Unlike the `acp` backend, `model_map` uses its own `default` option when set, otherwise the parent's route. It does **not** apply the classic `delegation.provider` or `delegation.model` pins. To retain a specific native default, define that regular Hermes option and set `delegation.backends.model_map.default` to its name. Keep `fallback_providers: []` on every ACP option.

## Control and trust boundaries

- **Spawn:** one stdio process and ACP session per child. Only the current delegated text (goal, explicit context, review brief, follow-up or Antigravity correction) goes into `session/prompt`. No Hermes system prompt, automatic history replay, tool schemas, credential injection or MCP forwarding (`mcpServers: []`). No client filesystem or terminal capability. The plugin never turns agent output into Hermes tool calls.
- **List and trace:** `delegate_task` → `list` reports `protocol: acp/1` and `accepting_steer`. The owning session also sees `current_tool` and `tool_preview` for the most recently started tool still active, e.g. `acp.edit` with `src/main.py` or `acp.execute` with `git status --short`. The native activity monitor shows the category only. The live transcript retains tool events, agent text and context usage when emitted. Turn token counts are returned when available.
- **Preview limits:** the agent must send [tool updates](https://agentclientprotocol.com/protocol/v1/tool-calls). Previews use the first file location or a structured input path, or show the executable and selected subcommands and flags. `…` indicates omitted arguments. Previews are redacted and capped at 120 characters; missing details are `null`. Tool events do not forward raw payloads, diffs or output. Treat paths, previews and agent text as sensitive, untrusted data. This is observation, not a pause for approval: `steer` may arrive after an action.
- **Plans:** when the agent sends a [plan](https://agentclientprotocol.com/protocol/v1/agent-plan), the trace shows a preview such as `[ACP Plan 1/3] ✓ Read | → Fix | ○ Check`. Each update replaces the previous plan, including an empty one. Identical snapshots are skipped. Plan text is not appended to the answer.
- **Continue:** send a follow-up to the completed child. The plugin reuses the live session for up to five idle minutes, then requires [native resume](#continuing-after-idle-expiry-or-a-restart). Startup timeout: 60 seconds; turn timeout: 30 minutes.
- **Stop:** asks the active session to cancel via `session/cancel` and closes the process on interruption. It cannot roll back actions already taken.
- **Not a sandbox:** local agents run as the same OS user, with their own access to disk and network. Hermes tool restrictions do not restrict them. Only delegate to trusted agents, in trusted workspaces. Use a separate OS sandbox where needed. No CLI fallback.

### Live steering

With either backend, use the Hermes child ID from `delegate_task` → `list` when `accepting_steer` is true:

```json
{"action":"steer","subagent_id":"<child ID>","message":"Focus on cancellation. Do not edit files."}
```

ACP v1 does not define a universal steering method. **Every agent** is checked for `_meta.steering.supported: true` at initialization, regardless of name or alias. Only if that check fails does the plugin try the Kiro or Antigravity fallback. It never forwards an ACP correction to the native Hermes queue or retries it as a follow-up.

- **Shared extension:** OpenCode, Pi via `pi-acp`, Codex via [codex-acp](https://github.com/agentclientprotocol/codex-acp) and Claude via [claude-agent-acp](https://github.com/agentclientprotocol/claude-agent-acp) use the [proposed `_session/steering` method](https://github.com/agentclientprotocol/agent-client-protocol/pull/1261) when they advertise `_meta.steering.supported: true`. `injected` means the agent accepted the correction, not that the model acted on it. The plugin requests `idleBehavior: promptRequired`; `not_injected` means no turn accepted it. If the agent reports `started_new_turn` despite this guard, do not resend.
- **Kiro:** `_session/steer` requires Kiro metadata and either the advertised method or the explicit V3 flag above. `queued` confirms receipt by Kiro, not injection.
- **Antigravity ACP Server ≥ 1.5.0:** one [concurrent prompt](https://github.com/pingdotgg/t3code/blob/49ead5c093c27cc1fd5a68f02d6035f6616354ae/apps/server/src/provider/acp/AntigravityAcpSupport.ts#L86-L103) per running prompt, in the same session. The plugin waits for both responses. `submitted` does not confirm injection: if the agent has already gone idle, it may start a new turn.

During startup or when neither the shared extension nor a fallback is available, `steer` returns `unsupported`. Use `continue` after completion. A rejection returns `failed`; a timeout or ambiguous reply returns `unknown`. Check the result before sending anything else. Steering does not change permissions.

### Continuing after idle expiry or a restart

The plugin asks for [`session/close`](https://agentclientprotocol.com/protocol/v1/session-setup) when advertised, including after discovery, idle expiry, interruption, plugin unload and normal shutdown. It releases the process even if close fails. A successful turn alone does not close the session.

After a successful turn, `acp-delegation` saves the ACP session ID, original model and a revision in profile-scoped `ctx.state` if the agent advertises `session/resume` and reports a model. The key binds the child and task to the parent conversation (including compression), route, workspace and launcher. No prompt, tool output or transcript is stored here. Hermes and the agent can still keep their own history.

Only one process can claim a saved revision. If another process advanced the session, the plugin discards the stale copy and resumes the latest one. An unreadable or invalidated record blocks continuation. A session that could never be saved can still continue in its original live process.

`continue` must target the original child, and Hermes must still authorize and reconstruct it. If the old process is gone, the plugin resumes the same ACP ID with `mcpServers: []`, reselects the original model if necessary and confirms it before sending **only the new message**. The plugin also tracks `config_option_update` on live sessions and restores the original model before the next prompt if it changed. This includes the initial model reported for `/default`. If the original ID is unavailable, the plugin stops before sending the follow-up. It never guesses an equivalent ID, creates a replacement session or replays the task.

In earlier live tests of the ACP client, Antigravity, OpenCode, Codex and Claude resumed with explicitly selected models. Claude's `/default` reported `fable[1m]` at launch but offered only `fable` for that selection on resume. Use a stable explicit ID such as `claude/haiku` if available. Code Puppy did not advertise resume: continue while the process is live. After a stopped or failed prompt, inspect any side effects before starting another delegation.

## Who approves a tool call?

The external agent can allow or block a tool on its own. Only a [permission request sent over ACP (`session/request_permission`)](https://agentclientprotocol.com/protocol/v1/tool-calls) reaches the plugin. A tool trace is not a permission request. **YOLO is not required to delegate.**

Set `yolo` alongside `command` per alias. Use a YAML boolean, not a string. The policy applies to all routes using that alias, including reviews and continuations.

- **`false` (default):** the plugin answers `cancelled` to the permission request. It does not cancel the delegation or ask you in chat. The agent may continue or stop. In a Code Puppy write test, it stopped without writing; the same task with `yolo: true` received `allow_once` and wrote the file. If an agent returns an answer after a denial, the plugin flags it. This is **not** a read-only sandbox: the agent may act without asking.
- **`true` (opt-in):** during an active prompt, select a single unambiguous `allow_once` for that session. This can approve **multiple writes or commands without human review**, one request at a time. The plugin logs the decision. It never selects `allow_always`, changes modes, adds CLI flags or disables a sandbox.

Even with `yolo: true`, the plugin declines requests during discovery, setup, resume and shutdown, requests for other sessions, mode switches and ambiguous or missing one-time grants. A request can omit its tool kind if an earlier update identified the same `toolCallId` in this turn. Missing or conflicting kinds are not approved.

### Why approval policy is temporarily per alias

Hermes can [ask the originating chat](https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation#approvals-from-background-children) about its own subagent commands. That does not cover tools executed inside an ACP process:

- The [public plugin API](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/public-api) has no documented callback to open a Hermes approval for an ACP request. A [plugin approval transport](https://hermes-agent.nousresearch.com/docs/user-guide/features/plugins#approval-transports) presents **existing** Hermes requests; it cannot create one. Approving `delegate_task` would approve the launch, not each action inside it.
- [Advanced Delegation 1.2.1](https://github.com/NousResearch/hermes-official-plugins/blob/main/advanced-delegation/model_map.py) routes tasks, not permissions. It drops `yolo` and arbitrary `request_overrides` from `options`. Hermes' `delegation.subagent_auto_approve` controls native command approvals in CLI workers, not ACP requests.

A future integration could forward requests to the originating session if Hermes adds a public approval callback and the active backend passes through trusted policy. Until then, use separate aliases for different policies. The model cannot enable YOLO in `delegate_task`.

## Checks

Tested with Hermes `f6a0b110`, Advanced Delegation `1.2.1` and SDK `0.9.0`. The plugin registers a delegation backend, a response transport, hooks and middleware. Early steering detection relies on Hermes constructing the child transport on the same thread before `subagent_start`. The active child's attributes and the persisted subagent record used to verify ownership and workspace are version-sensitive. Hermes has no public activity setter: the plugin mirrors the category to the ACP child's `_current_tool` and refreshes its in-memory activity clock when available. `list` does not depend on that mirror. Rerun these checks after upgrading Hermes.

From the repository root, using the Hermes interpreter:

```sh
hermes plugins validate ./plugin
python test_permissions.py
python test_sessions.py
python smoke.py                                      # Included backend, local ACP test peer
python smoke.py ~/.hermes/plugins/advanced-delegation # Optional model_map check, same peer
```

These checks need no commercial inference. They cover permission policy, plan snapshots, model pinning, session revisions, mixed routing, concurrent steering with identical remote session IDs, timeout without replay, Kiro queueing, Antigravity late output, rejection of non-v1 agents, refused options and failed prompts without replay. An interrupted turn and a deliberately refused task produce expected error log lines in the smoke check.

### Live smoke check

Pass `-` for the included backend or the path to Advanced Delegation, then the profile config and one advertised route per alias. Only the requested agent entries are copied to a temporary Hermes home with a disposable task directory. This does **not** isolate agents' own home directories. Live agents use real logins and may consume quota.

```sh
python smoke.py - ~/.hermes/config.yaml pup/default
python smoke.py ~/.hermes/plugins/advanced-delegation ~/.hermes/config.yaml \
  agy/default opencode/default codex/default claude/haiku pup/default
```

The check observes real SDK traffic: ACP v1, no injected servers or Hermes tools, a native tool reading a random value, the model-visible tool schema, live status and trace, rejected steering at startup (the live check does not send corrections during inference), same-session recall after deleting the file and rotating the parent through Hermes compression, cold continuation after forced idle expiry when supported, then interruption with `session/cancel` and no duplicate prompt. With the offline peer it also verifies that a hot reload releases the previous process, thread and event loop. It checks cancellation sent and Hermes interrupted, not a guarantee that a remote operation stopped.
