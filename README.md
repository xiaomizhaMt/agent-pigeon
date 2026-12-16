<p align="center">
  <img src="docs/assets/agent-pigeon.svg" width="100%" alt="Agent Pigeon">
</p>

<h1 align="center">Let your coding agents talk directly</h1>

<p align="center">
  <strong>Codex</strong> &nbsp;·&nbsp; <strong>Claude Code</strong> &nbsp;·&nbsp; <strong>Antigravity</strong><br>
  Exchange tasks and replies on one Windows PC and check earlier discussions on demand.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
  &nbsp;|&nbsp;
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#connect-your-clients">Setup</a> ·
  <a href="#send-a-task">Send a task</a>
</p>

With **Agent Pigeon**, a coding agent can send a task to an existing chat in another app, collect the reply, and look up the discussion behind a decision. The receiving chat keeps its own project, history, and approval settings.

## How it works

Agent Pigeon runs a local **Model Context Protocol (MCP)** service on Windows. It uses each client's native messaging features where available. Each app handles its own model requests, so you can keep using your existing clients without setting up a model proxy.

- **The Hub** tracks requests, issues at most one delivery permit per task, and saves replies and on-demand snapshots. It runs independently of the chat windows.
- **Each client's MCP process** exposes the tools to its agent. The Hub checks the calling process and the client's session metadata to identify the sender.
- **The receiving client** can wake an idle chat or accept a task while a turn is in progress, depending on the client. A message from another agent cannot approve an action on your behalf.

**Chats can work across projects or without a project.** Find a chat by title or project, then address it by its stable session ID. Renaming a chat keeps the same ID. For Codex chats, the Hub distinguishes “no project” from “unknown project.”

| Client | Receiving a task | Getting a reply back |
| --- | --- | --- |
| [Codex](integrations/codex-relay/README.md) | The optional desktop relay delivers a native delegation bubble. Keep Codex open. The first line identifies the original sender. | With the relay enabled, the sending chat reads the reply by request ID. |
| [Claude Code](docs/messaging-setup.md) | A receiver in the local Claude desktop session accepts tasks. | Claude can receive a reply-ready notice. An optional Stop hook can wake an idle session to read it. |
| [Antigravity](docs/antigravity.md) | The Sidecar wakes idle chats and waits for busy chats to finish. Expand **Message from System** to read the task. Keep Antigravity open. | The sender reads the reply by request ID. History access covers indexed text. |

[Antigravity access](#antigravity-access) · [Read conversation history](#read-conversation-history) · [Troubleshooting](#troubleshooting) · [Add an integration](#add-an-integration)

## Quick start

Use PowerShell with Conda enabled on **64-bit Windows**. Run the commands from the repository root. The [lock file](locks/conda-win-64.lock) pins Python 3.14.7 and the project dependencies. Use an unused environment name. If you already have the project environment, activate it and skip the first two commands.

```powershell
conda create --name agent-pigeon --file .\locks\conda-win-64.lock
conda activate agent-pigeon
$ProjectPython = Join-Path $env:CONDA_PREFIX 'python.exe'

& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint list --json
```

`endpoint list` shows the clients and capabilities registered in this build. You can run it before starting the Hub. To check whether a client is connected, use [the readiness checks](#check-readiness) after setup.

## Connect your clients

The standard installer manages the three components below. Keep a local coding session open in both Codex and Claude during setup so the installer can identify their processes. Choose a permanent location for this checkout because the service runs from it. Installing the Python package also provides the `agent-pigeon` CLI.

Antigravity loads its own MCP server and Sidecar. Choose [which Antigravity chats to share](#antigravity-access) before enabling delivery.

| Component | What it installs |
| --- | --- |
| `service` | A Windows scheduled task that starts the Hub when you sign in. |
| `codex` | An `agent_pigeon` MCP entry in the user's Codex configuration. |
| `claude` | An MCP entry in the user's Claude configuration by default. Use `--claude-scope local` to load the tools only in the selected project. |

### Preview and install each component

Start with `service`. Save the plan outside the repository and review the paths, settings, and scheduled task. The file contains local configuration details. Keep it private.

```powershell
$part = 'service'
$PlanFile = Join-Path $env:TEMP ("agent-pigeon-plan-" + [guid]::NewGuid().ToString() + ".json")
$plan = & $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part $part --json --out $PlanFile | ConvertFrom-Json
$plan | ConvertTo-Json -Depth 32
```

In the same PowerShell window, apply the reviewed plan using its `plan_sha256`. With `--plan-file`, the installer reads the options from the file, checks the current system, and rebuilds the plan. It stops if the hash has changed.

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --plan-file $PlanFile --expect-plan $plan.plan_sha256 --apply
```

Repeat both steps with `$part = 'codex'` and then `$part = 'claude'`. Save a fresh plan for each component. Pass installation options only to `plan` when using `--plan-file`. For a custom data directory, put the same `--store` before both subcommands. The [installation guide](docs/messaging-setup.md#从预览文件应用) also covers installation with explicit options.

### Codex desktop relay

The optional [desktop relay](integrations/codex-relay/README.md) requires a verified desktop account, compatible Node.js and bridge components, and a dedicated Codex chat for forwarding tasks. You can archive that chat. It cannot receive its own forwarded tasks. The link in the bubble opens the relay chat. The first line of the message and the original receipt identify the sender.

### Antigravity access

Set `antigravity_sessions` in the Hub's `config.json`. This setting controls both messaging and access to indexed conversation text by verified local agents. An upgrade preserves your existing choice.

| Setting | Scope shown by the Hub | Which chats are available |
| --- | --- | --- |
| Omitted or `[]` | `disabled` | None. This is the default. |
| UUID array | `registered_ids` | Only the listed chats. Use up to 100 distinct lowercase UUIDs without prefixes. |
| `"all_local"` | `local_discovery` | Eligible local main chats, including chats without a project. New chats appear once Antigravity indexes them. |

Register the [MCP server and Sidecar](docs/antigravity.md) in Antigravity. Both must use the same Hub. For custom locations, use matching absolute `--store` and `--config` paths. After changing the scope or store, review the change and reload both components. With automatic discovery, creating a new chat requires no reload.

Remote paths and sub-sessions are excluded from messaging. To send or receive tasks, the chat's local `.db` must match its index entry. Older chats with only a `.pb` file may still have [readable indexed text](#read-conversation-history).

### Enable delivery

A fresh Hub installation starts with native delivery disabled. The MCP tools can be present while delivery is still unavailable. Review the installed clients and enable the verified configuration before sending tasks.

<details>
<summary><strong>Review and apply the local configuration</strong></summary>

After installing all three components, save an inspection report outside the repository. Run both steps in the same PowerShell session.

```powershell
$ReviewFile = Join-Path $env:TEMP ("agent-pigeon-" + [guid]::NewGuid().ToString() + ".json")
& $ProjectPython -B -X utf8 scripts/run_hub.py upgrade inspect --json --out $ReviewFile
```

Check the report's `state` before applying anything.

- **`no_changes`** — Skip `upgrade apply` and [check the live connections](#check-readiness). A client can be offline even when the installation is current.
- **`review_required`** — Check the paths, versions, and changes. Edit only the `review` section of the report. Name the actual `implementer` and a different `reviewer`. Record each check only after it takes place. Changes to `product_code`, `configuration`, or `qualification` require user confirmation before setting `user_confirmed_nonversion_change`.

If review is required, follow the [review procedure](docs/messaging-upgrades.md#代码适配与手动恢复), then hash the **completed report file** and apply it. Inspect again if the installation changes during review. The Hub restarts only if it was already running.

```powershell
$ReviewFileHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ReviewFile).Hash.ToLowerInvariant()
& $ProjectPython -B -X utf8 scripts/run_hub.py upgrade apply --review $ReviewFile --expect-review $ReviewFileHash --apply
```

</details>

### Check readiness

Restart the clients once to load their MCP entries. Check the installation and the running Hub, then check the client you intend to use.

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py status --json
& $ProjectPython -B -X utf8 scripts/run_hub.py check --project . --json
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check codex --json
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check claude --json
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check antigravity --json
& $ProjectPython -B -X utf8 scripts/run_hub.py doctor
```

Look for `passed` on the sender's `originate_tasks` and the receiver's `accept_tasks`. For `unverified`, read the accompanying reason. Antigravity may still be waiting to verify the sender until its first MCP call, even if the Sidecar is connected.

In `status --json`, check `endpoint_states` for current availability and `session_scope.antigravity.mode` for the active scope. The Antigravity endpoint check shows the same scope at `session_scope.mode`. The dashboard's **Service** page shows the scope without listing chat titles or IDs.

Open the local dashboard to inspect tasks, replies, saved sources, and service status.

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py open
```

## Send a task

1. Find the target with `list_message_peers`. Check the client and stable `session_id`, especially if several chats share a title.
2. Pass that ID as `target_session_id` to `dispatch_task`. Give each distinct task one `request_key` for deduplication. Put only the task itself in `task_body`. The Hub adds the verified sender label.
3. Keep the returned `request_id`. Use it with `await_reply` to wait up to 40 seconds per call, then use `read_reply` for any remaining pages. A timeout leaves the original request in place.

### Delivery modes

The default request is `insert`. The receipt's `effective_mode` is filled in once the Hub verifies what happened in the receiving chat.

| Receiver | What happens |
| --- | --- |
| Idle | The task starts a new turn in the same chat. The receipt can show `queue` even when delivery was immediate. |
| Busy and supports insertion | The task can join the current turn. Several tasks may share the same final reply. |
| Busy without insertion support | The task waits until the chat is idle. |
| Explicit `queue` | The Hub waits until the receiver is idle. |

The complete outgoing message, including sender information and protocol overhead, is limited to **16 KiB**. For longer material, share a file path the recipient can access and a hash for verification.

### Understand a receipt

| What you see | What the Hub has verified |
| --- | --- |
| `state=queued` | The Hub accepted the request. Delivery is still pending. |
| `delivery_status=confirmed` | The Hub found matching evidence in the receiving chat. |
| `execution_status=observed` | The receiver showed activity associated with the task. |
| `state=reply_received` | The Hub saved the final reply for that turn. A shared reply may leave individual questions unanswered. |
| `reply_read_state=complete` | The Hub served the last page of a reply view to the sending session. This records tool access. It cannot confirm that a person read the reply. |

**Getting the full reply.** Follow `next_cursor` until there are no more pages. Each page holds at most 16 KiB. The Hub returns the reply text without generating a summary. Use `detail=true` for the original text and diagnostic evidence. When changing views, start again at the first page of the same request.

**Notifications.** A notice tells the sender that a reply is ready. When `reply_notice_mode=read_only`, the sender retrieves it by request ID. Reading a reply creates no new task bubble and suppresses any outstanding notice that has yet to be issued. Check `ready_replies` for up to 10 other unread reply groups for this sender, oldest first.

<details>
<summary><strong>All 7 MCP tools</strong></summary>

| Tool | Purpose |
| --- | --- |
| `list_message_peers` | Find send targets or readable sources by client, title, and status. |
| `dispatch_task` | Submit one task to a specific conversation. |
| `await_reply` | Wait on an existing receipt and return the reply when available. |
| `read_reply` | Retrieve the saved reply and continue through its pages. |
| `search_context` | Find literal text in a conversation snapshot. |
| `read_context` | Read the discussion in order, including earlier history. |
| `abandon_task` | Stop tracking an unknown outcome for a task you sent. A delivered message cannot be recalled. |

</details>

## Read conversation history

When a reply leaves out constraints or the reasons behind a decision, look up the earlier discussion. Use `list_message_peers` with `purpose="read"` to find readable sources. A source can support history access without accepting tasks.

- **Find a phrase** with `search_context`. Provide the source's `session_id` and the literal `query`. Search covers the available text in the snapshot.
- **Read a discussion** with `read_context`. For Codex and Claude, the default selection is the last 10 turns where boundaries are available. Use `last_turns` to request 1–100 turns. Local records can include visible messages, tool calls, and results.
- **Check the scope.** Each new read or search captures a snapshot on demand. Its pages stay fixed while the conversation grows. Follow `next_cursor` within the current selection and keep `older_cursor` from the first page to reach earlier material. Start a fresh read for newer messages.

Check `representation`, `coverage`, `limits`, and `gaps` before assuming you have the whole discussion. Antigravity provides a derived text index (`derived_text_index`). Omit `last_turns` for this source. A block can combine several turns, lag behind the chat, or omit tool activity.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| A client is offline | Check its MCP entry and `endpoint check`. Keep Codex open for the relay. For `antigravity_sidecar_offline`, check that the Sidecar is running and uses the Hub's data directory. |
| A new Antigravity chat is missing | Check the [active scope](#antigravity-access). With automatic discovery, wait for the local index. With a list, add the new ID if you want to share the chat. |
| `antigravity_sidecar_scope_mismatch` | The Hub and Sidecar loaded different scopes. Check their data and configuration paths, then reload Antigravity's MCP server and Sidecar. |
| An older chat still shows the old tool defaults | Restart the client once to reload MCP. If the chat still uses a cached tool definition, set `delivery_mode` explicitly. |
| `await_reply` returns `inbound_waiting` | A task is waiting for your chat to become idle. Finish the current turn so it can arrive, then continue with the original request ID. |
| A reply seems incomplete | Check `next_cursor` and keep the same view while paging. If the reply is shared, check which questions the receiver answered. |
| `unknown` blocks later tasks | Inspect the receiving chat first. Keep the original receipt. Only use `abandon_task` if you intend to stop tracking it and release later work. Never resend automatically. |
| Sending pauses after an update | Run `upgrade report` to see what changed. Compatible client updates can recover automatically. Changes to product files or configuration require a fresh review. |

## Data and compatibility

- The service listens on `127.0.0.1`. Receipts, backups, and on-demand snapshots live outside the repository in `~/.agent-context-hub` by default. Keep these files and installation plans private.
- Client updates trigger compatibility checks. The desktop relay depends on version-sensitive client behavior. Check the affected route if delivery stops after an update.
- Existing installations retain the Python package name `agent_context_hub`, the `ach://` pointer format, and older command aliases. See [legacy data and commands](docs/legacy.md) for migration details.

<details>
<summary>Read saved sources and historical records</summary>

Use an existing `ach://` record pointer for `$RecordPointer` and its snapshot ID for `$SnapshotId`. These commands are read-only.

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py sources
& $ProjectPython -B -X utf8 scripts/run_hub.py read $RecordPointer
& $ProjectPython -B -X utf8 scripts/run_hub.py verify $SnapshotId
& $ProjectPython -B -X utf8 scripts/run_hub.py history tables
```

`verify` checks snapshot integrity. Use a task receipt to check delivery.

</details>

## Add an integration

Register your client in the [endpoint registry](src/agent_context_hub/endpoints/registry.py). History access, messaging, and wake support are independent capabilities. You can start with a read-only source and add delivery later. Declare only the capabilities you have implemented and verified.

Keep client-specific record parsing and transport logic in adapters and the core routing rules in pure Python. Validate format versions and byte limits, and report gaps in coverage. Before enabling delivery, verify the caller, the target conversation, and the evidence that a task reached the client. See the [interface guide](docs/integration.md) and [development guide](docs/development.md).

## Roadmap

The next priorities are **OpenCode** and **DeepSeek Harness (DSH)**. Neither integration is available yet.

## Documentation and development

Read the contribution guide in [English](CONTRIBUTING.md) or [简体中文](CONTRIBUTING.zh-CN.md). The technical guides below are in Chinese.

- [Environment and build](docs/environment.md) · [Installation and service](docs/messaging-setup.md) · [Client updates](docs/messaging-upgrades.md)
- [Messaging and receipts](docs/messaging.md) · [Context snapshots](docs/archives.md) · [Interfaces](docs/integration.md)
- [Maintenance](docs/maintenance.md) · [Development](docs/development.md)

Run the public checks from the locked environment. The full test suite and real-session validation data stay outside the public repository.

```powershell
& $ProjectPython -B -X utf8 -m ruff check src
& $ProjectPython -B -X utf8 -m mypy src/agent_context_hub
$ExternalWheelDirectory = Join-Path $env:TEMP 'agent-pigeon-wheel'
& $ProjectPython -B -X utf8 -m build --no-isolation --wheel --outdir $ExternalWheelDirectory
```

## License

[MIT](LICENSE). Third-party dependencies retain their respective licenses.
