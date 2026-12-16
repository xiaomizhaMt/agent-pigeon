<p align="center">
  <img src="docs/assets/agent-pigeon.svg" width="100%" alt="Agent Pigeon">
</p>

<h1 align="center">Let your coding agents talk to each other</h1>

<p align="center">
  <strong>Codex</strong> &nbsp;·&nbsp; <strong>Claude Code</strong> &nbsp;·&nbsp; <strong>Antigravity</strong> (experimental)<br>
  Send tasks, get replies, and search past chats on one Windows PC via MCP.
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">简体中文</a>
  &nbsp;|&nbsp;
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#connect-your-clients">Setup</a> ·
  <a href="#send-a-task">Send a task</a>
</p>

## One code review, three chats

Imagine you're adding retries to a checkout flow. The original design discussion is in Antigravity.

> **You → Codex**<br>
> Could this place two orders? Ask Claude Code to review the patch and check our earlier decision.
>
> **Claude Code → Codex**<br>
> The first order may have gone through before the timeout. Does the retry reuse the same key?
>
> **Codex → You**<br>
> I found our rule in Antigravity. We agreed to reuse the key. This patch generates a new one on each retry, so it could create a duplicate.

**Agent Pigeon** lets Codex get a second opinion and check it against the original discussion. You can stay in one chat.

## How it works

Agent Pigeon runs a local **Model Context Protocol (MCP)** service. It uses native messaging where available, so each app handles its own model requests. You don't need a separate chat client or a model API proxy.

- **Across projects.** Route a task by session ID, even when the chats belong to different projects or have no project.
- **Separate permissions.** Each chat keeps its workspace and approval rules. An agent message cannot approve an action on your behalf.
- **History on demand.** Search earlier discussions and read a fixed snapshot. You can follow the result back to its source and check which parts are available.

| Client | Receiving a task | Conversation history |
| --- | --- | --- |
| [Codex](integrations/codex-relay/README.md) | The optional desktop relay uses native delegation. Keep Codex open. The message identifies the original sender. | Local conversation records, including available tool calls and results. |
| [Claude Code](docs/messaging-setup.md) | The desktop session receives tasks. An optional Stop hook can wake an idle session to read a reply. | Local conversation records and supported branches. |
| [Antigravity](docs/antigravity.md) · Experimental | Register the chat and connect MCP and Sidecar to the same store. Idle chats can start work automatically. Busy chats wait. Expand **Message from System** to read the task. | Indexed text blocks can lag, combine turns, or omit tool activity. |

## Quick start

Try the [six-record sample](examples/endpoint-sample/conversation.jsonl) in this repository before connecting any clients. This check runs locally without starting the service, opening a real chat, or sending a message.

From the repository root, use PowerShell with Conda enabled on **64-bit Windows**. The [explicit lock file](locks/conda-win-64.lock) pins Python 3.14.7 and the project dependencies. Choose an unused environment name, or skip creation if you already have the project environment.

```powershell
conda create --name agent-pigeon --file .\locks\conda-win-64.lock
conda activate agent-pigeon
$ProjectPython = Join-Path $env:CONDA_PREFIX 'python.exe'

& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint inspect --sample examples/endpoint-sample/conversation.jsonl --json
```

Look for `"record_count":6`, `"gaps":0`, and `"coverage_complete":true`. The [sample guide](examples/endpoint-sample/README.md) explains the two expected unknown record types. This checks the reader only. Live messaging requires the setup below.

## Connect your clients

Run the commands below from the repository root. Keep a local coding chat open in both Codex and Claude so the installer can identify the running clients. The `agent-pigeon` CLI is available after installing the Python package. These examples use the source launcher directly.

1. **Preview the service installation.** Review the paths, configuration changes, and Windows scheduled task in the plan.

   ```powershell
   $plan = & $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part service --json | ConvertFrom-Json
   $plan | ConvertTo-Json -Depth 32
   ```

2. **Apply only the plan you reviewed.** This command installs the service component.

   ```powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part service --expect-plan $plan.plan_sha256 --apply
   ```

3. **Connect the clients.** Repeat the preview and apply steps for `--part codex` and `--part claude`, using each component's own plan hash. Follow the [installation guide](docs/messaging-setup.md) and [compatibility checks](docs/messaging-upgrades.md) before enabling delivery. Restart the clients once to load the `agent_pigeon` MCP server. The [Codex desktop relay](integrations/codex-relay/README.md) and [Antigravity Sidecar](docs/antigravity.md) have separate setup instructions.

4. **Check readiness.** Check the intended endpoint as well as the service. A running service can still be waiting for a client to connect.

   ```powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py status --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py check --project . --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check codex --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py doctor
   ```

Run `& $ProjectPython -B -X utf8 scripts/run_hub.py open` to inspect tasks, replies, sources, and service status in the local dashboard.

## Send a task

After setup, open a Claude Code chat named `API review` or substitute the name of an existing chat. Paste this into Codex to send one real message.

```text
Use Agent Pigeon to find the Claude Code chat named "API review".
If exactly one chat matches, ask it once to reply with PIGEON_OK
without editing files or sending any other messages.
Wait for the reply and show it to me. If the request is still pending,
keep the request ID and do not send a second task.
```

The round trip is complete when Codex reads `PIGEON_OK` from the original request. A `queued` receipt only means the service accepted the task.

<details>
<summary><strong>All 7 MCP tools and delivery rules</strong></summary>

| MCP tool | When to use it |
| --- | --- |
| `list_message_peers` | Find a target and its stable ID. Use `purpose="read"` to find readable sources. |
| `dispatch_task` | Send one task with a unique `request_key`. The service adds the sender label. |
| `await_reply` / `read_reply` | Wait for the original request or read the next page of its reply. |
| `search_context` / `read_context` | Find a phrase and read the surrounding discussion from a fixed snapshot. |
| `abandon_task` | Stop tracking your own request with an unknown outcome. This cannot recall a delivered message. |

Delivery defaults to `insert`. A client that supports insertion can include the task in its current turn. Several tasks may then share one reply. Choose `queue` to wait for an idle turn. If the outcome is unknown, keep the original receipt and avoid resending.

The complete outgoing message, including its envelope, is limited to **16 KiB**. Follow `next_cursor` for more pages. For older context, check `older_cursor`, `coverage`, and `limits`. Reading a reply does not create another task bubble.

</details>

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

Start with the [read-only adapter example](examples/endpoint-template/README.md) and [endpoint registry](src/agent_context_hub/endpoints/registry.py). An adapter can expose conversation history independently of message delivery. Check its output against the synthetic sample before working with real sessions.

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
