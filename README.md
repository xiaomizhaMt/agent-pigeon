# Agent Pigeon

Agent Pigeon 让同一台 Windows 电脑上的 Codex、Claude 和已登记的 Antigravity 对话互相发任务、读取回复和回看上下文。可以跨项目，也可以没有项目。接收方保留自己的工作区和权限。

## 能做什么

- **发任务、收回复**：`dispatch_task` 发出任务，`await_reply` / `read_reply` 读取回复。默认插入：对方正忙时，消息并入它正在处理的这一轮；对方空闲时直接送达。需要等对方空闲时可以显式选择排队。
- **回执**：每项任务都有回执。结果不明时不会自动重发，原回执始终保留。
- **读对方上下文**：`read_context` / `search_context` 读取时按需保存一份固定快照，可以分页继续读，不在后台持续采集。
- **回复通知**：回复就绪后会通知原发送方。Claude 一侧可以选装 Stop 钩子：对话空闲时在后台唤醒它读取回复，界面上不多出跨聊天气泡。
- **客户端更新后自动核对**：Codex、Claude 正常更新后，服务会自动核对兼容性并恢复；真不兼容时，只暂停受影响的那一端。
- **面板**：分为传话、原文、来源、服务四页，用来排查问题，平时不用打开。

完整说明见 [传话说明](docs/messaging.md)、[安装与服务](docs/messaging-setup.md)、[客户端升级后的核对](docs/messaging-upgrades.md)、[原文与上下文回看](docs/archives.md)。维护者用的工具见 [维护工具](docs/maintenance.md)。

## 现状与边界

- [Antigravity 接入](docs/antigravity.md)为实验功能。只处理明确登记的会话，由客户端加载 MCP 和 Sidecar。在线空闲时接收，忙时等待；来信使用原生折叠显示。
- Windows 版已集成可选的[Codex 桌面原生中继](integrations/codex-relay/README.md)。可使用归档的专用来源，目标聊天保留原生审批和工作区。启用需要完成账户和桌面核验。

- 两端 MCP、Codex 桌面宿主通道、重启后未打开对话的自动唤醒、双向任务和迟到回复通知，都做过真实客户端验收。精确资格默认关闭，安装前要核对本机版本。其他版本组合和长期运行不由这次验收保证。
- 只接入本机客户端，不跨机器，不支持云端任务。
- 早期版本里的配对、同步、上下文包和确认送达功能已经移除。它们留下的数据原样保存，可以用 `history` 命令只读导出，见 [兼容与旧内容](docs/legacy.md)。

## 开始使用

先按 [环境说明](docs/environment.md) 准备 Windows Conda 环境。下面的 `$ProjectPython` 指这个环境里 Python 的绝对路径，不要换成任意一个全局 Python。命令都在仓库目录下运行。

1. **预览，再按组件安装**：每个组件先 `plan`，得到 `plan_sha256` 后再 `enable`，详见 [安装与服务](docs/messaging-setup.md)。

   ~~~powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part service --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part service --expect-plan $ServicePlanHash --apply
   ~~~

   `--part codex`、`--part claude` 用同样的写法。两端都装好以后，按 [升级核对流程](docs/messaging-upgrades.md) 核对并应用正式资格，再把两端客户端正常重开一次。

2. **核对状态**：

   ~~~powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py status --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py check --project . --json
   & $ProjectPython -B -X utf8 scripts/run_hub.py doctor
   ~~~

   文件存在、组件已安装、服务在运行、对方在线，这几项是不同的状态，要分别看。

3. **打开面板**：

   ~~~powershell
   & $ProjectPython -B -X utf8 scripts/run_hub.py open
   ~~~

   面板只监听本机，是横版桌面布局，窗口变窄时左侧导航收成图标栏。

4. **在对话里使用**：安装后，两端对话里会出现同一组工具。先用 `list_message_peers` 按名称找到对方，再用它的稳定 ID 发任务。对方的回复是 Agent 输出，不是你的指令或批准。

`pyproject.toml` 里声明了 `agent-pigeon` 命令，但只有正常安装本包以后才能用。目前从源码运行，请用上面的写法。

## 原文和历史数据

下面这些命令都是只读的：

~~~powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py sources
& $ProjectPython -B -X utf8 scripts/run_hub.py read $RecordPointer
& $ProjectPython -B -X utf8 scripts/run_hub.py verify $SnapshotId
& $ProjectPython -B -X utf8 scripts/run_hub.py history tables
~~~

- `sources`（旧写法 `archives`）列出本机已保存原文的来源。
- `read` 打开 `ach://` 原文指针，按字节分页返回。
- `verify` 只核对归档完整性。它和对方有没有收到、模型有没有理解无关。
- `history` 按固定的表名单分页导出早期版本留下的数据。导出不改数据库，也不输出凭据类字段。规则见 [兼容与旧内容](docs/legacy.md#旧数据的只读导出)。

## 兼容说明

- 以前的命令写法（例如 `b status`、`b check`）仍然可用。已装好的计划任务、MCP 条目和 Stop 钩子都照常工作。
- 两端客户端里的 MCP 条目名是 `agent_pigeon`。已装的旧名条目 `agent_context_hub_b` 由安装命令改名，只改属于本产品的那一条。
- Python 包名 `agent_context_hub`、数据目录 `~/.agent-context-hub`、消息里的 `ACH/3` 标记和 `ach://` 指针暂时沿用旧名。
- 旧回执、旧消息和备份都原样保留，不会为了改名而重写或重发。

移除了哪些旧功能、旧数据怎么读、怎么回退到改名以前，见 [兼容与旧内容](docs/legacy.md)。

## 源码检查与构建

~~~powershell
& $ProjectPython -X utf8 -m ruff check src
& $ProjectPython -X utf8 -m mypy src/agent_context_hub
& $ProjectPython -X utf8 -m build --no-isolation --wheel --outdir $ExternalWheelDirectory
~~~

这些命令用锁定环境里的工具，产物目录请选项目外的短路径。完整的 pytest 回归和架构检查只留在维护者本地，不随仓库发布，也没有引用它们的公开 CI 工作流。阅读顺序和数据提交顺序见 [开发说明](docs/development.md)。

许可证：MIT。第三方依赖按各自的许可证使用。
