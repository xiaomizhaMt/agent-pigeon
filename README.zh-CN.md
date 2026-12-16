<p align="center">
  <img src="docs/assets/agent-pigeon.svg" width="100%" alt="Agent Pigeon">
</p>

<h1 align="center">让编程助手直接对话</h1>

<p align="center">
  <strong>Codex</strong> &nbsp;·&nbsp; <strong>Claude Code</strong> &nbsp;·&nbsp; <strong>Antigravity</strong>（实验性）<br>
  在 Windows 本机互发任务、取回回复、回看原文。
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
  &nbsp;|&nbsp;
  <a href="#快速体验"><strong>快速体验</strong></a> ·
  <a href="#开始使用">安装配置</a> ·
  <a href="#发送第一条任务">发送任务</a>
</p>

## 一次代码复查，三个对话

假设你正在给下单流程加上重试机制，最初的设计讨论留在 Antigravity 里。

> **你 → Codex**<br>
> 这样会不会重复下单？请 Claude Code 复查一下，再看看我们当时是怎么定的。
>
> **Claude Code → Codex**<br>
> 第一次请求虽然超时了，订单可能已经创建成功。重试时还会用同一个幂等键吗？
>
> **Codex → 你**<br>
> 我在 Antigravity 里找到了当时的约定。同一笔订单要复用原来的幂等键，但这段代码每次重试都生成新键，确实可能重复下单。

有了 **Agent Pigeon**，Codex 可以直接请另一个助手复查，再回到原始讨论中核对细节。你只需留在一个对话里。

## 工作方式

Agent Pigeon 在同一台 Windows 电脑上运行**模型上下文协议（MCP）**服务，优先使用各客户端原生的传话方式。各应用自行处理模型请求，无需另装聊天客户端或配置模型 API 反向代理。

- **跨项目传话。** 按会话 ID 投递，不同项目或没有项目的对话也能互相协作。
- **保留各自权限。** 每个对话沿用自己的工作区和审批规则。其他智能体发来的消息不代表用户批准。
- **按需回看。** 搜索之前的讨论，读取固定快照，查看记录来源和实际覆盖范围。

| 客户端 | 接收任务 | 回看上下文 |
| --- | --- | --- |
| [Codex](integrations/codex-relay/README.md) | 可选桌面中继通过原生委派投递，正文标明真实来源。请保持 Codex 运行。 | 本机对话记录，包括可用的工具调用和结果。 |
| [Claude Code](docs/messaging-setup.md) | 由桌面端会话收件。选装 Stop 钩子后，可以唤醒空闲会话读取回复。 | 本机对话记录和支持的会话分支。 |
| [Antigravity](docs/antigravity.md) · 实验性 | 需登记会话，让 MCP 和 Sidecar 连接同一数据目录。在线空闲时可自动开始处理，忙时等待。展开 **Message from System** 查看来信。 | 文字索引可能延迟、合并多轮问答或缺失工具记录。 |

## 快速体验

先用仓库里的 [6 条合成记录](examples/endpoint-sample/conversation.jsonl) 验证读取功能。这个示例无需启动服务、打开真实对话或发送消息。

在 **64 位 Windows** 上，使用已启用 Conda 的 PowerShell 进入仓库根目录。[环境锁文件](locks/conda-win-64.lock) 固定了 Python 3.14.7 和项目依赖。请选择未占用的环境名。已有项目环境时，可跳过创建步骤，直接激活该环境。

```powershell
conda create --name agent-pigeon --file .\locks\conda-win-64.lock
conda activate agent-pigeon
$ProjectPython = Join-Path $env:CONDA_PREFIX 'python.exe'

& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint inspect --sample examples/endpoint-sample/conversation.jsonl --json
```

预期结果包含 `"record_count":6`、`"gaps":0` 和 `"coverage_complete":true`。输出中的两个未知类型是样例特意保留的，详见[样例说明](examples/endpoint-sample/README.md)。这个检查只验证读取器，实际传话还需完成下方配置。

## 开始使用

请在仓库根目录运行以下命令。先在 Codex 和 Claude 桌面端各保留一个正在运行的本地代码对话，便于安装程序识别客户端。示例直接使用源码启动脚本。安装 Python 包后也可使用 `agent-pigeon` 命令。

1. **预览服务安装计划。** 核对路径、配置变化和 Windows 计划任务。

   ```powershell
   $plan = & $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part service --json | ConvertFrom-Json
   $plan | ConvertTo-Json -Depth 32
   ```

2. **确认计划后安装服务。** 下面的命令只应用已核对的服务组件计划。

   ```powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part service --expect-plan $plan.plan_sha256 --apply
   ```

3. **接入客户端。** 将上面两步中的组件分别换成 `--part codex` 和 `--part claude`，每次使用对应计划的哈希。按[安装与服务](docs/messaging-setup.md)和[客户端兼容性核对](docs/messaging-upgrades.md)启用投递，再正常重开客户端一次，加载 `agent_pigeon` MCP 服务。[Codex 桌面中继](integrations/codex-relay/README.md)和 [Antigravity Sidecar](docs/antigravity.md) 需要单独配置。

4. **核对运行状态。** 服务启动后，还要确认目标客户端是否已连接、对应的收件能力是否可用。

   ```powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py status --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py check --project . --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check codex --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py doctor
   ```

运行 `& $ProjectPython -B -X utf8 scripts/run_hub.py open` 打开本机面板，查看任务、回复、原文来源和服务状态。

## 发送第一条任务

安装完成后，在 Claude Code 中打开名为 `API review` 的对话，或把下面的名称换成已有对话的名称。将这段话粘贴给 Codex 会发送一条真实消息。

```text
请用 Agent Pigeon 查找名为「API review」的 Claude Code 对话。
只有唯一匹配时才发送一次任务，请对方仅回复 PIGEON_OK，
不要修改文件，也不要另发消息。
等待并向我展示回复。如果仍在处理中，保留原请求号，不要重发。
```

当 Codex 从原请求中读到 `PIGEON_OK`，这次往返才算完成。`queued` 只表示服务已经受理。

<details>
<summary><strong>7 个 MCP 工具与投递规则</strong></summary>

| MCP 工具 | 用途 |
| --- | --- |
| `list_message_peers` | 查找目标和稳定 ID。使用 `purpose="read"` 查找可读取的来源。 |
| `dispatch_task` | 用唯一的 `request_key` 发送一项任务。服务会自动添加发送方信息。 |
| `await_reply` / `read_reply` | 等待原请求的回复，或继续读取下一页。 |
| `search_context` / `read_context` | 在固定快照里搜索原话，回看相关讨论。 |
| `abandon_task` | 停止跟踪自己发出且结果不明的请求。已经送达的消息不会被撤回。 |

默认请求 `insert`。对方忙且支持插入时，任务可以并入当前处理，多条任务可能共用一份回复。想等对方空闲时再送达，可显式选择 `queue`。结果不明时保留原回执，不自动重发。

单条消息连同外层包装上限为 **16 KiB**。存在 `next_cursor` 时应继续翻页。要查看更早的上下文，还需检查 `older_cursor`、`coverage` 和 `limits`。读取回复本身不会产生新的任务气泡。

</details>

## 数据与兼容性

- 服务只监听 `127.0.0.1`。回执、备份和按需保存的快照默认放在仓库外的 `~/.agent-context-hub`。请勿公开这些数据或本机安装计划。
- 客户端更新后会进行兼容性核对。桌面中继依赖可能随版本变化的客户端功能，升级后如无法投递，请检查对应通道。
- 已有安装继续沿用 Python 包名 `agent_context_hub`、`ach://` 指针和旧命令别名。历史数据和迁移说明见[兼容与旧内容](docs/legacy.md)。

<details>
<summary>读取已保存的原文和历史数据</summary>

将已有的 `ach://` 原文指针赋给 `$RecordPointer`，快照 ID 赋给 `$SnapshotId`。以下命令均为只读。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py sources
& $ProjectPython -B -X utf8 scripts/run_hub.py read $RecordPointer
& $ProjectPython -B -X utf8 scripts/run_hub.py verify $SnapshotId
& $ProjectPython -B -X utf8 scripts/run_hub.py history tables
```

`verify` 核对快照完整性。消息是否送达请查看任务回执。

</details>

## 接入更多客户端

可以从[只读适配器示例](examples/endpoint-template/README.md)和[端注册表](src/agent_context_hub/endpoints/registry.py)开始。回看上下文可以独立于消息投递实现。建议先用合成样例验证输出，再接入真实会话。

## 后续计划

下一步优先适配 **OpenCode** 和 **DeepSeek Harness（DSH）**，目前尚未接入。

## 文档与开发

贡献约定提供[简体中文](CONTRIBUTING.zh-CN.md)和 [English](CONTRIBUTING.md) 两个版本。

- [环境与构建](docs/environment.md) · [安装与服务](docs/messaging-setup.md) · [客户端升级](docs/messaging-upgrades.md)
- [传话与回执](docs/messaging.md) · [上下文快照](docs/archives.md) · [接口说明](docs/integration.md)
- [维护工具](docs/maintenance.md) · [开发说明](docs/development.md)

在锁定的项目环境中运行公开检查。完整测试套件和真实会话验证资料保留在公开仓库之外。

```powershell
& $ProjectPython -B -X utf8 -m ruff check src
& $ProjectPython -B -X utf8 -m mypy src/agent_context_hub
$ExternalWheelDirectory = Join-Path $env:TEMP 'agent-pigeon-wheel'
& $ProjectPython -B -X utf8 -m build --no-isolation --wheel --outdir $ExternalWheelDirectory
```

## 许可证

[MIT](LICENSE)。第三方依赖遵循各自的许可证。
