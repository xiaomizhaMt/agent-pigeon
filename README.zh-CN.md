<p align="center">
  <img src="docs/assets/agent-pigeon.svg" width="100%" alt="Agent Pigeon">
</p>

<h1 align="center">让本机编程助手自己传话</h1>

<p align="center">
  <strong>Codex</strong> &nbsp;·&nbsp; <strong>Claude Code</strong> &nbsp;·&nbsp; <strong>Antigravity</strong><br>
  通过 Windows 本机 MCP 连接桌面端对话，让助手自己发任务、取回复，按需回看以前的讨论。
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
  &nbsp;|&nbsp;
  <a href="#快速开始"><strong>快速开始</strong></a> ·
  <a href="#开始使用">安装配置</a> ·
  <a href="#发送任务">发送任务</a>
</p>

用 **Agent Pigeon**，编程助手可以直接把任务交给另一个应用里已有的对话，自己取回回复。需要核对当初为什么这样决定时，还能回看之前的讨论。接收方在原对话里继续工作，沿用自己的项目、历史记录和审批设置。

## 工作方式

Agent Pigeon 在 Windows 本机运行模型上下文协议（MCP）服务，优先使用各客户端的原生传话通道。模型请求仍由各应用直接发出，无需更换聊天客户端或配置模型 API 反向代理。

- **后台服务（Hub）** 独立于聊天窗口运行，记录任务和回执，为每条任务签发一次性投递许可，保存回复和按需采集的快照。
- **各客户端的 MCP 进程** 把工具提供给编程助手。Hub 根据本机进程和客户端提供的会话信息核验发送方身份。
- **接收端** 可以唤醒空闲对话，支持插入的客户端还可以在处理过程中接收新任务。其他智能体发来的消息不代表用户批准。

**对话可以跨项目传话，也可以不属于任何项目。** 用项目名或标题查找对话，投递时使用稳定的会话 ID，改名不会改变 ID。查找 Codex 对话时，“无项目”和“项目未知”会分开显示。

| 客户端 | 接收任务 | 作为发送方取回回复 |
| --- | --- | --- |
| [Codex](integrations/codex-relay/README.md) | 可选桌面中继通过原生委派气泡投递，正文首行标明真实来源。请保持 Codex 运行。 | 启用桌面中继时，按原请求号读取回复。 |
| [Claude Code](docs/messaging-setup.md) | 由本机 Claude 桌面会话中的接收组件收件。 | 支持回复就绪通知。选装 Stop 钩子后，可唤醒空闲会话读取回复。 |
| [Antigravity](docs/antigravity.md) | 保持应用运行。Sidecar 可以唤醒空闲对话，忙时等待。展开 **Message from System** 查看来信。 | 按原请求号读取回复。回看历史时只能读取已索引的文字。 |

[Antigravity 接入范围](#antigravity-接入范围) · [回看原始讨论](#回看原始讨论) · [常见问题](#常见问题) · [接入更多客户端](#接入更多客户端)

## 快速开始

在 **64 位 Windows** 上，使用已启用 Conda 的 PowerShell 进入仓库根目录。[环境锁文件](locks/conda-win-64.lock) 固定了 Python 3.14.7 和项目依赖。请选择尚未占用的环境名。若已有项目环境，激活后跳过前两条命令。

```powershell
conda create --name agent-pigeon --file .\locks\conda-win-64.lock
conda activate agent-pigeon
$ProjectPython = Join-Path $env:CONDA_PREFIX 'python.exe'

& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint list --json
```

`endpoint list` 会列出当前版本登记的客户端和各自声明的能力。这个命令可以在 Hub 启动前运行。安装后请再[核对连接状态](#核对连接状态)。

## 开始使用

标准安装流程管理下表中的三个组件。安装期间，请在 Codex 和 Claude 桌面端各保留一个正在运行的本地代码对话，方便安装器识别进程。从源码运行时，服务直接使用当前目录里的文件，请先确定仓库的长期存放位置。安装 Python 包后也可使用 `agent-pigeon` 命令。

Antigravity 单独加载 MCP 和 Sidecar。启用消息投递前，请先选择[哪些 Antigravity 对话可以共享](#antigravity-接入范围)。

| 组件 | 安装内容 |
| --- | --- |
| `service` | 为当前 Windows 用户添加计划任务，登录时启动 Hub。 |
| `codex` | 在 Codex 的用户级配置中登记 `agent_pigeon` MCP 服务。 |
| `claude` | 默认写入 Claude 用户级配置。指定 `--claude-scope local` 时，仅在所选项目加载工具。 |

### 逐项预览和安装

先预览 `service`，把计划保存在仓库外，核对路径、配置变化和 Windows 计划任务。计划包含本机配置信息，请妥善保管。

```powershell
$part = 'service'
$PlanFile = Join-Path $env:TEMP ("agent-pigeon-plan-" + [guid]::NewGuid().ToString() + ".json")
$plan = & $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part $part --json --out $PlanFile | ConvertFrom-Json
$plan | ConvertTo-Json -Depth 32
```

确认后，在同一个 PowerShell 窗口中使用计划里的 `plan_sha256` 完成安装。使用 `--plan-file` 时，安装器从文件中读取选项，再按当前环境重新生成计划。哈希不一致时会停止安装。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --plan-file $PlanFile --expect-plan $plan.plan_sha256 --apply
```

将第一行依次换成 `$part = 'codex'` 和 `$part = 'claude'`，分别预览和安装。每个组件单独保存一份新计划。使用 `--plan-file` 时，项目、组件和安装选项只传给 `plan`。若使用自定义数据目录，在两个子命令前都加上相同的 `--store` 参数。直接指定安装参数的写法仍可用，详见[安装与服务](docs/messaging-setup.md#从预览文件应用)。

### Codex 桌面中继

启用[桌面中继](integrations/codex-relay/README.md)前，请核验桌面账号、Node.js 和中继组件，并指定一个专门代转任务的 Codex 对话。代转对话可以归档，不能向自身转发任务。委派气泡的链接指向代转对话，正文首行和原回执标明实际发送方。

### Antigravity 接入范围

在 Hub 的 `config.json` 中设置 `antigravity_sessions`。这个选项同时决定哪些对话可以收发任务，以及其他已核验的本机智能体可以回看哪些对话的索引文字。升级会保留原有选择。

| 配置值 | Hub 显示的范围 | 可用对话 |
| --- | --- | --- |
| 省略或 `[]` | `disabled` | 默认关闭。 |
| UUID 数组 | `registered_ids` | 只开放名单中的对话。最多填入 100 个小写 UUID，不能重复或带前缀。 |
| `"all_local"` | `local_discovery` | 自动发现符合条件的本机主对话，包括无项目对话。新建对话进入本机索引后即可找到。 |

在 Antigravity 中登记 [MCP 服务和 Sidecar](docs/antigravity.md)，让两者连接同一个 Hub。使用自定义目录时，两者的 `--store` 和 `--config` 要分别指向相同的绝对路径。更改范围或数据目录后，核对变更并重新加载这两个组件。开启自动发现后，日常新建对话无需重载。

远程路径下的对话和子会话不能收发任务。收发时，本机会话的 `.db` 文件必须与索引记录匹配。只剩 `.pb` 文件的旧对话，如果还保留索引文字，仍可[回看讨论](#回看原始讨论)。

### 启用消息投递

新安装的 Hub 默认关闭原生投递。即使对话里已经能看到 MCP 工具，也要先核对客户端和本机配置，应用核对结果后才能投递。

<details>
<summary><strong>核对并应用本机配置</strong></summary>

三个组件安装完成后，在仓库外保存检查报告。下面两步请在同一个 PowerShell 窗口中完成。

```powershell
$ReviewFile = Join-Path $env:TEMP ("agent-pigeon-" + [guid]::NewGuid().ToString() + ".json")
& $ProjectPython -B -X utf8 scripts/run_hub.py upgrade inspect --json --out $ReviewFile
```

先看报告里的 `state`，再决定是否需要应用。

- **`no_changes`** 表示本次无需执行 `upgrade apply`。客户端仍可能离线，请继续[核对连接状态](#核对连接状态)。
- **`review_required`** 表示需要核对路径、版本和变更。只编辑报告的 `review` 部分，写明实际实施方 `implementer` 和独立复查方 `reviewer`。每项检查完成后，再将对应字段设为 `true`。若变更包含 `product_code`、`configuration` 或 `qualification`，须在用户确认后才能将 `user_confirmed_nonversion_change` 设为 `true`。

需要复查时，按[兼容性复查流程](docs/messaging-upgrades.md#代码适配与手动恢复)核对后，计算**最终报告文件**的哈希并应用。若复查期间安装环境发生变化，请重新检查。只有正在运行的 Hub 会重启。

```powershell
$ReviewFileHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $ReviewFile).Hash.ToLowerInvariant()
& $ProjectPython -B -X utf8 scripts/run_hub.py upgrade apply --review $ReviewFile --expect-review $ReviewFileHash --apply
```

</details>

### 核对连接状态

正常重开客户端一次，加载 MCP 配置。先查看安装和运行状态，再分别核对要使用的客户端。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py status --json
& $ProjectPython -B -X utf8 scripts/run_hub.py check --project . --json
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check codex --json
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check claude --json
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint check antigravity --json
& $ProjectPython -B -X utf8 scripts/run_hub.py doctor
```

发送方的 `originate_tasks` 和接收方的 `accept_tasks` 应显示 `passed`。某项显示 `unverified` 时，请看对应的 `reason`。即使 Sidecar 已连接，Antigravity 在首次调用 MCP 前也可能仍在等待核验发送方身份。

在 `status --json` 的输出里，`endpoint_states` 显示各客户端的实时状态，`session_scope.antigravity.mode` 显示当前生效的范围。单独检查 Antigravity 时，同一信息位于 `session_scope.mode`。面板的“服务”页也会显示范围，省略对话标题和 ID。

在本机面板里可以查看任务、回复、已保存的来源和服务状态。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py open
```

## 发送任务

1. 用 `list_message_peers` 查找接收方。核对客户端和稳定的 `session_id`，尤其要留意同名对话。
2. 调用 `dispatch_task`，将目标 ID 填入 `target_session_id`。每项独立任务固定使用一个唯一的 `request_key` 去重。`task_body` 只填任务正文，Hub 会自动标注真实来源。
3. 保留返回的 `request_id`。用它调用 `await_reply` 等待回复，每次最多等待 40 秒。还有未读页时，通过 `read_reply` 继续读取。等待超时后原请求仍然保留。

### 插入与排队

默认请求 `insert`。Hub 核实接收方的原生输入后，会把实际投递方式填入回执的 `effective_mode` 字段。

| 接收情况 | 实际处理 |
| --- | --- |
| 对方空闲 | 直接在原对话开始新一轮处理。即使立即送达，回执中也可能显示 `queue`。 |
| 对方正忙且支持插入 | 任务可以并入当前一轮，多条任务可能共用一份最终回复。 |
| 对方正忙但不支持插入 | 等对方空闲后再发送。 |
| 发送方明确指定 `queue` | 要求 Hub 等对方空闲再发。 |

单条消息连同来源信息和协议包装上限为 **16 KiB**。更长的材料可放在接收方有权读取的文件中，消息里提供路径和校验哈希。

### 怎样看回执

| 看到的状态 | Hub 已核实的事实 |
| --- | --- |
| `state=queued` | 服务已经受理请求，尚未确认客户端收件。 |
| `delivery_status=confirmed` | 在接收方的原生记录中找到了对应的投递证据。 |
| `execution_status=observed` | 已观察到与这条任务相关的处理活动。 |
| `state=reply_received` | Hub 已保存该轮的最终回复。共用回复可能没有逐一回答所有问题。 |
| `reply_read_state=complete` | Hub 已向发送会话返回某个视图的最后一页。它记录的是工具读取进度，无法证明用户本人已经阅读。 |

**读取完整回复。** 按 `next_cursor` 继续翻页，直到没有下一页。每页最多 16 KiB。Hub 返回回复正文，不自动生成摘要。需要原文和诊断证据时使用 `detail=true`。切换视图后，从同一请求的第一页重新读取。

**回复通知。** 通知只提示回复已经就绪。当 `reply_notice_mode=read_only` 时，发送方按请求号主动取回回复。主动读取不会产生新的任务气泡。读取后，Hub 会取消该组尚未取得发送许可的通知。`ready_replies` 列出同一发送方其他尚未读完的回复组，按就绪时间从早到晚最多显示 10 组。

<details>
<summary><strong>全部 7 个 MCP 工具</strong></summary>

| 工具 | 用途 |
| --- | --- |
| `list_message_peers` | 按客户端、标题和状态查找发送目标或可读来源。 |
| `dispatch_task` | 向指定对话提交一项任务。 |
| `await_reply` | 跟进现有回执，等待并取回已就绪的回复。 |
| `read_reply` | 读取已保存的回复，继续翻页。 |
| `search_context` | 在固定的对话快照中查找原文字串。 |
| `read_context` | 按顺序回看讨论，包括更早的记录。 |
| `abandon_task` | 停止跟踪自己发出且结果不明的任务。已经送达的消息无法撤回。 |

</details>

## 回看原始讨论

回复里缺少背景、约束或当初做决定的讨论过程时，可以回看原始上下文。先用 `list_message_peers` 并指定 `purpose="read"` 查找可读来源。部分来源只提供历史读取，不接收任务。

- **查找原话。** 调用 `search_context`，传入来源的 `session_id` 和要查找的原文字串 `query`。检索范围是快照中可用的文字。
- **连续阅读。** 调用 `read_context`。能识别轮次边界时，Codex 和 Claude 默认读取最近 10 轮，可用 `last_turns` 指定 1 到 100 轮。可读内容包括可见消息和记录中可用的工具调用与结果。
- **核对范围。** 每次新发起的读取或搜索都会按需固定快照。即使对话继续增长，翻页仍使用同一份快照。用 `next_cursor` 读完当前范围，保留第一页的 `older_cursor` 以回看更早的内容。需要最新消息时重新发起读取。

判断是否读全前，检查 `representation`、`coverage`、`limits` 和 `gaps`。Antigravity 使用客户端生成的文字索引（`derived_text_index`），请省略 `last_turns`。一个块可能合并多轮问答，索引也可能滞后或缺少工具记录。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| 客户端一直离线 | 查看 MCP 配置和 `endpoint check` 的结果。使用桌面中继时请保持 Codex 运行。遇到 `antigravity_sidecar_offline`，检查 Sidecar 是否已启动、数据目录是否与 Hub 一致。 |
| 找不到新建的 Antigravity 对话 | 核对[当前接入范围](#antigravity-接入范围)。开启自动发现时，请等待本机索引更新。使用名单时，按需加入新对话的 ID。 |
| `antigravity_sidecar_scope_mismatch` | Hub 和 Sidecar 加载了不同的范围。核对数据目录和配置路径，再重新加载 Antigravity 的 MCP 和 Sidecar。 |
| 旧对话里的工具说明或默认值没有更新 | 重启客户端一次以重新加载 MCP。旧对话若仍使用缓存的工具定义，发送时显式填写 `delivery_mode`。 |
| `await_reply` 提前返回 `inbound_waiting` | 有任务正在等当前对话空闲。先结束本轮处理以便收件，再按原请求号继续跟进。 |
| 回复看起来只有一部分 | 检查 `next_cursor`，翻页时保持同一视图。共用回复还需核对接收方实际回答了哪些问题。 |
| `unknown` 挡住后续任务 | 先查看接收方对话，保留原回执。只有决定停止跟踪原任务、放行后续不同任务时才用 `abandon_task`。不要自动重发。 |
| 更新后暂停发送 | 运行 `upgrade report` 核对变更。兼容的客户端更新可以自动恢复。产品代码或配置变化需要重新复查。 |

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

在[端注册表](src/agent_context_hub/endpoints/registry.py)中登记客户端。上下文读取、任务收发和唤醒是独立的能力，可以先接入只读来源，再加入消息投递。只声明已实现并核实过的能力。

客户端专有的记录格式和传输细节留在适配器层，核心路由规则保持纯 Python。读取器要检查格式版本和字节上限，明确报告无法识别的记录与缺口。增加发送能力时，还要分别核验调用方身份、接收会话和原生投递证据。详见[接入与接口](docs/integration.md)和[开发说明](docs/development.md)。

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
