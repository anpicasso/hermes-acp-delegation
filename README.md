# Hermes ACP Bridge

Delegate a **whole task** to a local [ACP](https://agentclientprotocol.com/) v1 agent from Hermes `delegate_task`. The external agent runs its own inference and tool loop, using the login, instructions, permissions, tools and MCP servers **its ACP mode loads**. Hermes routes the task, observes progress and receives the answer. This is not a raw model proxy or a background shell job.

`acp-bridge` is one Hermes `external_process` provider. A companion plugin binds the delegated brief and control actions because Hermes loads model providers separately from middleware. No extra Hermes profiles, core patches or vendor branches.

## Install

Use a local Hermes backend with the official Python `agent-client-protocol` SDK available in the Hermes interpreter. Tested with Hermes `f6a0b110`, [Advanced Delegation](https://github.com/NousResearch/hermes-official-plugins/tree/main/advanced-delegation) `1.2.1` and SDK `0.9.0`. The bridge reads Hermes' in-process child registry and workspace helpers; rerun the smoke check after upgrading Hermes.

In the **delegating** profile, with Git access to this private repository:

```sh
hermes plugins install advanced-delegation --enable  # skip if already enabled
hermes plugins install anpicasso/hermes-acp-bridge/provider --enable
hermes plugins install anpicasso/hermes-acp-bridge/controls --enable
```

### 1. Define local agents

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

#### Optional auto-approval

Set `yolo: true` **per alias** in `acp-bridge.yaml` and restart the delegating process. Use a YAML boolean, not a quoted string. The default is `false`.

```yaml
pup:
  command: [uvx, code-puppy, acp]
  yolo: true
```

During a delegated turn (including `continue`), the bridge answers each [ACP v1 permission request](https://agentclientprotocol.com/protocol/v1/tool-calls) with the unique `allow_once` option and records it in the trace. It cancels ambiguous requests, mode switches and requests with no one-time grant. It never selects `allow_always`, adds CLI flags or disables the agent's sandbox.

**Use only for trusted agents and workspaces.** Every route under this alias can now approve writes, commands and other tool actions without review. The agent can still block operations or run them without asking the bridge.

### 2. Expose selected routes to Advanced Delegation

Merge into `config.yaml`, preserving other routes. **Do not change the main Hermes model.** A provider's model list and the named choices exposed to the parent by Advanced Delegation are separate. Listing an agent does not authorize the parent to choose it.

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

For example, change `codex/default` to `codex/gpt-6-astra` if advertised. You can expose several named choices per agent. Keep fallbacks off to avoid rerunning an ambiguous task elsewhere. Restart the delegating process and start a fresh conversation. The parent uses the existing tool:

```json
{"action":"spawn","tasks":[{"option":"pup","goal":"Read README.md with your own tools and summarize the install steps. Do not edit files."}]}
```

## Control and trust boundaries

- **Spawn:** one stdio process and ACP session per child. Only the current delegated text (goal, explicit context or follow-up) goes into `session/prompt`. No Hermes system prompt, conversation replay, tool schemas, credential injection or MCP forwarding (`mcpServers: []`). No client filesystem or terminal capability. The bridge never turns agent output into Hermes tool calls.
- **List and trace:** use `delegate_task` as usual. Live ACP children report `protocol: acp/1` and `accepting_steer: false`. Hermes' live transcript receives agent text, tool categories/status and context usage when emitted, not raw tool arguments. Turn token counts are returned when available. Treat transcripts and results as sensitive, untrusted content.
- **Continue:** after a completed turn, reuse the same child ID, route, workspace and live ACP session. Idle sessions expire after five minutes. A restart, error, stop or expired session requires a new delegation. No transcript replay or silent respawn. Startup timeout: 60 seconds; turn timeout: 30 minutes.
- **Stop:** asks the active session to cancel via `session/cancel` and closes the process on interruption. It cannot roll back actions already taken. **Steer** returns `unsupported` for a live ACP child; never injects a concurrent prompt, queues a hidden follow-up or restarts a job. Use `continue` after completion.
- **Permissions:** the agent applies its own ACP policy. By default the bridge returns `cancelled` to client permission requests. This does not prevent actions the agent already permits. See [optional auto-approval](#optional-auto-approval).
- **Not a sandbox:** local agents run as the same OS user, with their own access to disk and network. Hermes tool restrictions do not restrict them. Only delegate to trusted agents, in trusted workspaces. Use a separate OS sandbox where needed. No vendor extensions or CLI fallbacks.

## Checks

Run `python test_permissions.py` with the Hermes Python interpreter for the offline permission check.

### Live smoke check

Run with the Hermes Python interpreter, a local Advanced Delegation directory and your alias file. This uses real agent logins and may consume quota. It copies plugins to a temporary Hermes home and uses a disposable task directory. It does **not** isolate the agents' own home directories.

```sh
python smoke.py ~/.hermes/plugins/advanced-delegation ~/.hermes/acp-bridge.yaml \
  agy/default opencode/default codex/default claude/default pup/default
```

Use one route per alias. The check observes real SDK traffic: ACP v1, no injected servers or Hermes tools, a native tool reading a random value, live status and trace, rejected steering, recall after deleting the file in the same session, then interruption of a third turn with `session/cancel` and no duplicate prompt. It checks cancellation sent and Hermes interrupted, not a guarantee that a remote operation stopped.
