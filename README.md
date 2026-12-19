# ACP Delegation

Delegate complete tasks to external [ACP v1](https://agentclientprotocol.com/protocol/v1/prompt-turn) agents through Hermes' native `delegate_task` tool. Keep your main model and your usual Hermes subagents. Add an `option` only when you want an external agent to do the work.

- **Hermes** starts and tracks the child, delivers its brief, shows progress and returns the result.
- **The external agent** runs the entire tool loop with its own instructions, credentials, tools, permissions and MCP servers. Its ACP mode may load different settings than its interactive CLI. Hermes does not export its tools or MCP servers.

`acp-delegation` is one standalone plugin. It registers a hidden [streaming transport profile](https://hermes-agent.nousresearch.com/docs/developer-guide/model-provider-plugin#external-process-acp-providers) per trusted alias, not a general-purpose model. No extra Hermes profiles, daemon or control plugin. Use the [included backend](#native-and-acp-tasks-together) or let [Advanced Delegation](#advanced-delegation) select routes instead.

The transport profiles stay out of the interactive `hermes model` and `/model` pickers. The text-only `/model` fallback can still show their names with no models.

## Install

Install in the **delegating profile** on Hermes 1.0.4 or newer. The plugin declares the official `agent-client-protocol==0.9.0` Python SDK; approve the dependency if prompted:

```sh
hermes plugins install anpicasso/hermes-acp-delegation/plugin --enable
```

Requires a **local** terminal backend and `plugins.isolation: in_process`. The plugin needs the active child for progress and cancellation. It does not work in the separate plugin host (`host`). Isolation is a profile-wide setting: review your other plugins before changing it.

**Upgrading from v6.0.0:** `backend: acp` needs no YAML changes. For each fixed ACP route (including `model_map` options and `/review`), replace `api_key: unused-local-acp` with `provider: acp-delegation-<alias>`, where `<alias>` is the part of `model` before the first `/`. Keep `api_mode` and `base_url`. For example, `deep` targeting `codex/default` uses `provider: acp-delegation-codex`, not `acp-delegation-deep`. Finish existing jobs before switching: Hermes pins the provider for continuations. Restart the delegating process and open a new chat. Unchanged placeholder-key routes still work over local ACP but do not get streaming liveness.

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

## Choose a delegation backend

Use **`acp`** if the parent should discover models and choose a reasoning effort per task. Use **`model_map`** if you want to define a menu of named routes alongside your other Hermes models. Both use the same ACP sessions, tools, permission policy, live activity and agent-dependent steering and resume.

| | Included `acp` backend | [Nous Research Advanced Delegation](#advanced-delegation) (`model_map`) |
|---|---|---|
| Who defines the choices? | You configure trusted commands; the parent can query each enabled client. | You configure commands **and** every named option and its description. |
| Same Codex task | `"option": "codex/gpt-6.3-astra@max"` | `"option": "deep"`, with `model: codex/gpt-6.3-astra@max` in YAML |
| `acp_discover` | Registered only if at least one client allows dynamic selection | Not registered |
| No `option` | Classic delegation settings, otherwise the parent | `model_map.default` if set, otherwise the parent |

Select **one** `delegation.backend` per profile. After changing backends, commands or routes, restart the delegating process and start a fresh chat (`/new`): an existing chat can keep its earlier tool schema. Merge the YAML examples into existing sections rather than adding duplicate keys.

### Discover models, reasoning efforts and quota (`acp` only)

Set `delegation.backend: acp` and enable the `delegation` toolset. With no `routes` block, every configured alias is dynamic. With explicit routes, only entries such as `codex: codex/default` enable discovery and dynamic selection for that client. A fixed menu, the `default` backend and `model_map` do not register the tool.

Call `acp_discover` with `{"client":"codex"}` to inspect just that configured client. The tool reports the initial `default`, `capabilities.steer` and `capabilities.resume`, and `models` grouped by identical `efforts`. Each group contains `ids` and the exact effort values those IDs offer. `[]` means no selectable effort; `null` means unknown. Steering support is not a guarantee that a particular turn is accepting corrections: check `list` first.

Discovery opens a temporary local ACP session. It selects models in turn because ACP can change the available `thought_level` values with the model. This can start the agent's own MCPs and change agent-side state. To skip launching it for discovery, set `models: ["my-model"]` alongside `command`, or `models: []` for default only. Static lists are hints, not access policies; capabilities, efforts and quota remain unknown. Building tool schemas never starts agents.

**Account quota** is separate from turn tokens and context usage. `quota.pools` contains the reported pools and their `meters`, not an estimate or a sum across plans. Read `usedPercent` as consumed and `remainingPercent` as left. Counters, `window` and `resetsAt` are optional. `quota: null` means unavailable, **not zero**. Discovery does not change routes or retry a task based on these numbers.

- An advertised [`quota/status`](https://agentclientprotocol.com/rfds/quotas-and-limits) takes precedence (tested with Codex and Claude). The pinned SDK lacks a typed method, so the plugin uses the same connection's JSON-RPC request API.
- Otherwise, any client advertising `usage` or `/usage` for the temporary session can receive the literal `/usage` command once, with approvals disabled. Replies are not standardized. The plugin accepts JSON with quota `pools` or explicit daily, weekly or monthly limit percentages such as `Weekly Limit Remaining: 87%` (tested with Antigravity). It never returns the raw text.
- If neither is advertised, only Kiro has a custom fallback: `_kiro/account/getUsage` for credit usage, limit and billing reset, without combining bonus or add-on credits. Other clients return `quota: null` (including OpenCode and Code Puppy in testing).
- A failed, timed-out or unrecognized response returns `quota: null` without trying another method or interrupting model discovery.

Routes use `client/model@reasoning`. Omit `@reasoning` to leave effort to the agent. Use `client/default` to keep its initial model. Only the first slash separates the alias, so IDs may include `/` or `:`. Exact model IDs take precedence over splitting the last `@`. The plugin selects the model first, then checks the effort against the updated ACP options. Unknown or unconfirmed selections fail before sending the task.

For example, if `gpt-6.3-astra` and `max` appear in the **same group**, pass this to `delegate_task`:

```json
{"tasks":[{"option":"codex/gpt-6.3-astra@max","goal":"Review the diff. Do not edit files."}]}
```

## Native and ACP tasks together

Use `backend: acp` for per-task selection **without Advanced Delegation**. Keep your existing `delegation.provider`, `model` and fallback settings for normal Hermes children. With no `routes` block, all configured clients are selectable. To limit the routes available to `delegate_task`, list them explicitly:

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
- **Dynamic `option`:** `codex: codex/default` allows `codex`, `codex/default@high`, `codex/gpt-6.3-astra` or `codex/gpt-6.3-astra@max` if advertised. Ask `acp_discover` before choosing an unfamiliar model or effort.
- **Named `option`:** `quick-review` selects exactly `claude/haiku` and does not enable `claude/other-model`. Named routes take precedence. Unknown options are rejected, not redirected. ACP routes disable inherited fallbacks: a failed turn may already have changed files.
- Enabling the plugin alone does not switch your active backend. Select one backend per session. Switching back to `default` with your ordinary provider settings restores the standard tool schema.

## Classic delegation and review

If you want **every ordinary delegation** to go to one external agent, use the built-in `default` backend with a fixed route **instead of** the mixed configuration above:

```yaml
delegation:
  backend: default
  model: pup/default
  api_mode: acp_delegation
  base_url: acp-delegation://local/v1
  provider: acp-delegation-pup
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
    provider: acp-delegation-claude
```

The `provider` selects the alias's local client. Keep `api_mode` and the non-HTTP `base_url` exactly as shown. Do not add an API key. The plugin accepts only a fresh turn belonging to a running local Hermes child. `/review` creates one; direct auxiliary requests such as compression, vision and title generation do not. Do not configure ACP as your main model or a general inference endpoint.

## Advanced Delegation

With [Nous Research's official Advanced Delegation](https://github.com/NousResearch/hermes-official-plugins/tree/main/advanced-delegation), **you define the routes; the parent chooses a name**. Advanced Delegation supplies the `option` enum. ACP Delegation supplies the transport for those entries that use `api_mode: acp_delegation`. It does not register `acp_discover` or add options to `model_map`.

1. Install [ACP Delegation](#install) and the official plugin in the same profile:

```sh
hermes plugins install advanced-delegation --enable
```

2. Sign in to the external agents first. Merge this example into `config.yaml`, preserving your other enabled plugins and any existing native options. Use IDs supported by your own adapters and account. If unsure, start with `codex/default` or `claude/default` without an effort. You can also check the adapter's model menu or use `acp_discover` **before** switching away from `acp`.

```yaml
plugins:
  isolation: in_process
  enabled: [acp-delegation, advanced-delegation]
  entries:
    acp-delegation:
      settings:
        agents:
          codex:
            command: [npx, -y, "@agentclientprotocol/codex-acp@2.15.0"]
            yolo: false
          claude:
            command: [npx, -y, "@agentclientprotocol/claude-agent-acp@0.117.1"]
            yolo: false

delegation:
  backend: model_map
  backends:
    model_map:
      options:
        - name: deep
          description: Review complex changes with Codex at maximum reasoning effort.
          model: codex/gpt-6.3-astra@max
          api_mode: acp_delegation
          base_url: acp-delegation://local/v1
          provider: acp-delegation-codex
          fallback_providers: []
        - name: quick
          description: Check a small diff with Claude Haiku.
          model: claude/haiku
          api_mode: acp_delegation
          base_url: acp-delegation://local/v1
          provider: acp-delegation-claude
          fallback_providers: []
```

3. Restart the delegating process and open a new chat. Ask Hermes to use **deep**. The equivalent `delegate_task` call is:

```json
{"tasks":[{"option":"deep","goal":"Review the diff. Do not edit files."}]}
```

`deep` → `codex/gpt-6.3-astra@max` → launch the `codex` command, select `gpt-6.3-astra`, then set `max` before sending the brief. `quick` → `claude/haiku` leaves effort to Claude. Neither `codex` nor the raw route is an option name in this example.

- For a second effort on the same model, add another named entry with a different `model` suffix. The suffix belongs in **`model`**, not `name`, `command` or Hermes' `reasoning_effort`. Reuse the same agent command. Do not duplicate the options in `backends.acp.routes`.
- Use `provider: acp-delegation-<alias>` with the matching model prefix. Do **not** retain the old placeholder `api_key`: an explicit key makes Hermes use the non-streaming `custom` route instead. The URL selects local stdio, not HTTP. Keep `fallback_providers: []` to avoid repeating a task that may have already changed files.
- With no `option`, `model_map` uses its own `default` if set, otherwise the parent's route. Unlike `acp`, it ignores classic `delegation.provider` and `delegation.model` pins. To keep a specific native default, add a normal Hermes option and set `delegation.backends.model_map.default` to its name.

**Quick check:** in this example `delegate_task` should offer `deep` and `quick` only. If you still see dynamic client routes, check `delegation.backend` and start a new session. If a selection fails, verify the exact model and effort in the agent's ACP mode; a model offered in an interactive CLI may not be available over ACP.

## Control and trust boundaries

- **Spawn:** one stdio process and ACP session per child. Only the current delegated text (goal, explicit context, review brief, follow-up or Antigravity correction) goes into `session/prompt`. No Hermes system prompt, automatic history replay, tool schemas, credential injection or MCP forwarding (`mcpServers: []`). No client filesystem or terminal capability. The plugin never turns agent output into Hermes tool calls.
- **Model (v6 change):** `route.model` remains the original route for `continue`. If you used `route.resolved_model` in v5.3.1, read `resolved_model` from the owning session's `delegate_task` → `list` while the task runs instead. The bridge no longer adds fields to the final Hermes route.
- **Failures:** only launch and `initialize` can retry once (temporary resource error, timeout or exit code 75), within the original startup budget. No session request is replayed. If the process dies after submission, check for side effects before starting another task. A transport failure is not an HTTP 400.
- **Diagnostics:** the plugin keeps the last 4 KiB of stderr in memory. If the process exits unexpectedly during a request, it logs a redacted excerpt locally, never in the task result. Redaction is best effort; treat local logs as sensitive.
- **List and trace:** `delegate_task` → `list` reports `protocol: acp/1` and `accepting_steer`. The owning session also sees `current_tool` and `tool_preview` for the most recently started tool still active, e.g. `acp.edit` with `src/main.py` or `acp.execute` with `git status --short`. The bridge reports tools, plans and usage through the progress callback. Assistant text streams once, without duplicating it in the callback. Hermes can buffer late previews until the next tool or the end of the turn. Turn token counts are returned when available.
- **Preview limits:** the agent must send [tool updates](https://agentclientprotocol.com/protocol/v1/tool-calls). Previews use the first file location or a structured input path, or show the executable and selected subcommands and flags. `…` indicates omitted arguments. Previews are redacted and capped at 120 characters; missing details are `null`. Tool events do not forward raw payloads, diffs or output. Treat paths, previews and agent text as sensitive, untrusted data. This is observation, not a pause for approval: `steer` may arrive after an action.
- **Plans:** when the agent sends a [plan](https://agentclientprotocol.com/protocol/v1/agent-plan), the trace shows a preview such as `[ACP Plan 1/3] ✓ Read | → Fix | ○ Check`. Each update replaces the previous plan, including an empty one. Identical snapshots are skipped. Plan text is not appended to the answer.
- **Continue:** send a follow-up to the completed child. The plugin reuses the live session for up to five idle minutes, then requires [native resume](#continuing-after-idle-expiry-or-a-restart).
- **Progress and timeouts:** Hermes reads real ACP message deltas and metadata-only chunks for activity such as tool updates, plans and thinking. No private reasoning, tool inputs or tool results go into these chunks. Hermes updates its own activity clock; the plugin sends no timer-based keepalives. A silent stream remains subject to Hermes' stream watchdog. If streaming is disabled or a legacy placeholder key is used, the callback still reports progress but cannot refresh the child clock. The bridge allows 60 seconds for startup and 30 minutes per turn; Hermes may stop a task earlier.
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

After a successful turn, `acp-delegation` saves the ACP session ID, original model, original working directory and a revision in profile-scoped `ctx.state` if the agent advertises `session/resume` and reports a model. The key binds the child and task to the parent conversation (including compression), route, isolated worktree (if any) and launcher. Changing the parent terminal's directory does not move the child. Both live and cold continuations use the first turn's directory. Older 5.2.0 records need the original directory for their first resume. No prompt, tool output or transcript is stored here. Hermes and the agent can still keep their own history.

Only one process can claim a saved revision. If another process advanced the session, the plugin discards the stale copy and resumes the latest one. An unreadable or invalidated record blocks continuation. A session that could never be saved can still continue in its original live process.

`continue` must target the original child, and Hermes must still authorize and reconstruct it. If the old process is gone, the plugin resumes the same ACP ID with `mcpServers: []` and sends **only the new message**. On both live and resumed sessions it rechecks the original model (including the initial model for `/default`) and any explicit `@reasoning` before the next prompt. It tracks `config_option_update` and restores changed selections or fails before sending the follow-up. It never guesses an equivalent ID, creates a replacement session or replays the task.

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
- [Advanced Delegation 1.3.0](https://github.com/NousResearch/hermes-official-plugins/blob/efc918ec5612d89ed4ef1788556b5a130f1c10ae/advanced-delegation/model_map.py) routes tasks, not permissions. It drops `yolo` and arbitrary `request_overrides` from `options`. Hermes' `delegation.subagent_auto_approve` controls native command approvals in CLI workers, not ACP requests.

A future integration could forward requests to the originating session if Hermes adds a public approval callback and the active backend passes through trusted policy. Until then, use separate aliases for different policies. The model cannot enable YOLO in `delegate_task`.

## Adding a client customization

Standard ACP agents only need a configured command. For client-specific behavior, subclass `Adapter` in `plugin/custom/<client>.py` and add the class to `ADAPTERS` in `plugin/custom/__init__.py`. Its `detect(hello, command)` class method returns a fresh instance for a matching handshake, or `None` to try the next adapter. A user-defined route alias is not proof of client identity.

Override only what differs. For example, `command(args)` can read a different input field while `Session` still filters previews and enforces permissions. Advertised shared steering and quota take precedence over `fallback_steer` and `fallback_quota` without disabling other customizations. See the example adapter in `test_sessions.py`.

## Checks

Tested with Hermes `v1.0.4` and `bdec7102`, Advanced Delegation `1.3.0` and SDK `0.9.0`. The plugin registers a delegation backend, hidden process profiles, a response transport, hooks and middleware. The client can only consume a one-shot request bound to the authorized child. Early steering detection relies on Hermes constructing the child transport on the same thread before `subagent_start`. The `transform_api_error_classification` hook marks only this plugin's `BridgeError` as terminal (no retry or fallback); it ignores unrelated exceptions. The bridge keeps the reported model and tool activity in the ACP session. Rerun these checks after upgrading Hermes.

From the repository root, using the Hermes interpreter:

```sh
hermes plugins validate ./plugin
python test_permissions.py
python test_sessions.py
python smoke.py                                      # Included backend, local ACP test peer
python smoke.py ~/.hermes/plugins/advanced-delegation # Optional model_map check, same peer
```

These checks need no commercial inference. Validation reports that the transport requires in-process registration. It can also warn that the declared `acp_discover` tool was not registered when the probe has no dynamic `acp` client. The smoke checks verify actual registration under `acp` and absence under `model_map`. They accelerate the child watchdog to compare a tool-only sequence of 40 reads against a silent peer, exercise streaming-disabled mode and run a legacy `model_map` option unchanged. They also cover per-model effort discovery, model and effort pinning, permission policy, plan snapshots, session revisions, mixed routing, concurrent steering with identical remote session IDs, timeout without replay, Kiro queueing, Antigravity late output, rejection of non-v1 agents, refused options and failed prompts without replay. The smoke tests deliberately interrupt a turn, refuse a task and exit before and after submission. The corresponding error logs are expected.

### Live smoke check

Pass `-` for the included backend or the path to Advanced Delegation, then the profile config and one advertised route per alias. Only the requested agent entries are copied to a temporary Hermes home with a disposable task directory. This does **not** isolate agents' own home directories. Live agents use real logins and may consume quota.

```sh
python smoke.py - ~/.hermes/config.yaml pup/default
python smoke.py ~/.hermes/plugins/advanced-delegation ~/.hermes/config.yaml \
  agy/default opencode/default codex/default claude/haiku pup/default
```

The check observes real SDK traffic: ACP v1, no injected servers or Hermes tools, a native tool reading a random value, the model-visible tool schema, live status and trace, rejected steering at startup (the live check does not send corrections during inference), same-session recall after deleting the file and rotating the parent through Hermes compression, cold continuation after forced idle expiry when supported, then interruption with `session/cancel` and no duplicate prompt. With the offline peer it also verifies that a hot reload releases the previous process, thread and event loop. It checks cancellation sent and Hermes interrupted, not a guarantee that a remote operation stopped.
