# 维护工具

本文列出给维护者用的工具。平时收发消息用不到它们。它们有几个共同点：

- 都要明确地运行，服务不会自己调用。
- 都不发消息，不重发旧任务。
- 改数据或配置的工具，大多先出预览、再凭预览的哈希应用。`service restart` 是例外，见下表。

下面的 `$ProjectPython` 指 [环境说明](environment.md) 里那个环境的 Python 绝对路径，命令在仓库目录下运行。

## 日常排查

1. 在使用插件的同一个数据目录运行 `status --json`。先看 `service`，再看当前实例的 `endpoint_states` 和 `session_scope`。服务停止时，落盘的旧升级记录仅供回溯。
2. 如果只有一个端无法收件，用 `endpoint check <端名> --json` 看具体原因。Antigravity 自动发现只需设置一次。已有聊天突然消失时先核对 MCP、Sidecar 和 Hub 是否指向同一个目录，详见[会话范围](antigravity.md#选择会话范围)。
3. `upgrade report` 返回 `no_changes` 时，优先排查客户端连接。如果确有产品代码或配置变化，再查看[升级说明](messaging-upgrades.md#代码适配与手动恢复)。不要把现有请求换个键再发。

## 一览

| 工具 | 用途 | 会改什么 | 有没有预览 | 说明 |
| --- | --- | --- | --- | --- |
| `status`、`check` | 看安装、服务和已接入客户端的状态 | 不改 | 不需要 | [安装与服务](messaging-setup.md#独立后台服务) |
| `doctor` | 只读检查运行中的服务 | 不改 | 不需要 | [中文使用说明](../README.zh-CN.md#开始使用) |
| `service status` | 看后台服务 | 不改 | 不需要 | [安装与服务](messaging-setup.md#独立后台服务) |
| `service restart` | 重启后台服务 | 停止再启动服务 | **没有**。它核对后台任务确实属于本产品，然后直接停启 | [安装与服务](messaging-setup.md#独立后台服务) |
| `upgrade report` / `inspect` | 产品代码或配置变化后，查看和导出当前事实 | 不改；`inspect --out` 会写出一份审阅文件 | 它们本身就是预览 | [客户端升级后的核对](messaging-upgrades.md#代码适配与手动恢复) |
| `upgrade apply` | 发布新的兼容资格 | 有变化时更新资格，原本运行的服务会重启 | 有，凭审阅文件的哈希 | 同上 |
| `verify <snapshot>` | 核对一份原文快照的完整性 | 不改 | 不需要 | [原文与上下文回看](archives.md#校验与恢复) |
| `history tables` / `history export` | 只读导出早期版本留下的旧表 | 不改 | 不需要 | [兼容与旧内容](legacy.md#旧数据的只读导出) |
| `human_repair plan` / `apply` | 仓库文件夹移动以后，修复某个 Codex 对话的人工输入观察 | `plan` 只写出预览文件；`apply` 改读取位置和链成员登记 | 有，凭预览文件的哈希 | 本文下一节 |

服务每次启动时，上次已经发出许可、还在送达中的任务或通知会记为 `unknown`，不自动重发。所以重启服务前，先看有没有正在进行的投递。

## 人工来源修复（`human_repair`）

### 什么时候用

服务在后台记录参与任务链的对话中经核验的人工输入，供排查页显示。它为每个对话记着一个读取位置，以及这个对话属于哪个项目。任务链不再限制次数以后，这份记录不再用来重置次数，也不影响收发。

仓库文件夹被移动或改名以后，Codex 对话还是同一个，但它所属的项目目录变了。这时服务记的项目和实际的对不上，这个对话的人工输入观察会停下并报 `human_source_changed`。这个错误只显示在排查页，任务照常收发；但在修好之前，这个对话之后的人工输入不会被记下来。

`human_repair` 把服务记的项目改成新的目录，让观察接着往下走。它只处理这一种情况：

- 只支持 Codex 对话。
- **对话的 ID、日志文件的路径和代次都没变**，只有登记的项目目录从旧路径变成了新路径。
- 新的项目目录必须已经存在。
- 这个对话当前的观察状态是正常、`human_source_changed` 或 `human_log_catching_up`。别的错误状态不处理。

它**不适用于**：日志换到了另一个路径；日志被截短；旧读取位置上的内容已经对不上。Codex 给同一个对话换新日志文件时，服务有自己的自动接续流程（见 [客户端升级后的核对](messaging-upgrades.md#代码适配与手动恢复)），那和这个手工修复是两回事。

它没有接进命令行的子命令里，也没有别的代码调用它，要用 Python 的 `-m` 直接运行。

### 它改什么，不改什么

**改：**在一个短事务里，更新这个对话的人工输入读取位置，以及它在各条任务链里的成员登记。

**不改：**回执、许可、链上的计数、已经记下的人工事件、原生日志、客户端配置。它不重放历史上的输入，不新增或恢复任何任务。

服务重启后，下一次正常读取成功才会清除观察错误。修复不会解除原有的投递阻挡。

### 两种方式

两种方式都要求日志的路径和对话的身份没有变，区别在于日志是不是还是原来那个物理文件。预览时必须选对，选错会被拒绝：

| 方式 | 适用情况 | 做法 |
| --- | --- | --- |
| `metadata` | 同一路径，而且还是同一个物理文件 | 只改登记的项目，读取位置不变 |
| `checkpoint` | 同一路径，对话身份也相同，但物理文件已经被替换成一个新文件；并且新文件的头部记录和旧读取位置上的内容都能核对上 | 把观察的起点设到新文件当前的末尾，并记下一个时间点。这之前的内容不会被当成新的人工输入 |

- 还是同一个物理文件却选了 `checkpoint`，报 `human_repair_metadata_only`。
- 物理文件换了却选了 `metadata`，报 `human_repair_checkpoint_required`。
- 新文件的头部或旧读取位置上的内容核对不上，报 `human_source_changed` 或 `human_source_unverified`，两种方式都不能用。

### 应用前的条件

- **后台服务已经正常停止。**这个工具不会替你停服务，也不会替你启动。服务还在运行时应用，会报 `already_running` 并停下。不要去删数据目录里的锁文件，它按设计一直留着。
- **当前代码已经有资格。**这个工具自己的文件要在当前生效的兼容资格里，并且代码和配置都和资格记录一致，否则报 `human_repair_code_unqualified`。也就是说，不能用一份还没发布资格的代码来修。
- **数据库是版本 15。**
- **预览之后没有别的变化。**应用时会重新核对对话、项目、日志文件和读取位置，任何一项和预览时不同就停下。

### 步骤

从源码运行时，`-m` 要能找到包，所以要把仓库的 `src` 目录临时加进 `PYTHONPATH`。下面的写法只在这条命令期间生效，结束后恢复原值。

1. 预览。服务可以在运行。`--out` 指向的文件必须还不存在：

   ~~~powershell
   $SavedPythonPath = $env:PYTHONPATH
   $env:PYTHONPATH = (Resolve-Path src).Path
   try {
       & $ProjectPython -B -X utf8 -m agent_context_hub.infrastructure.runtime.human_repair plan --session $CodexSessionId --mode metadata --from-project $OldProjectRoot --to-project $NewProjectRoot --out $PlanFile
   } finally {
       $env:PYTHONPATH = $SavedPythonPath
   }
   ~~~

   - `$CodexSessionId` 形如 `codex:<UUID>`。
   - 两个项目路径都是本机的绝对路径，不接受网络路径。
   - 输出里的 `plan_sha256` 是预览文件的哈希，下一步要用。

2. 看预览文件，确认对话、新旧项目和方式都对。

3. 正常停止后台服务。

4. 应用：

   ~~~powershell
   $SavedPythonPath = $env:PYTHONPATH
   $env:PYTHONPATH = (Resolve-Path src).Path
   try {
       & $ProjectPython -B -X utf8 -m agent_context_hub.infrastructure.runtime.human_repair apply --plan $PlanFile --expect-plan $PlanSha256 --apply
   } finally {
       $env:PYTHONPATH = $SavedPythonPath
   }
   ~~~

5. 正常启动后台服务，用 `status` 和面板的传话页确认这个对话的人工输入观察已经恢复。

用了别的数据目录时，在 `plan` / `apply` 前面加同一个 `--store`。

### 结果

| 输出的 `state` | 含义 |
| --- | --- |
| `preview` | 已经写出预览文件。人工输入的读取位置和链成员登记都没有改 |
| `applied` | 已应用 |
| `already_applied` | 同一份预览以前已经应用过，这次没有再改。它不说明现在是否正常 |
| `audit_recovered` | 上次已经写入但操作记录没写完，这次补全了记录 |
| `applied_audit_pending` | 已应用，但操作记录没写成。用同一份预览再运行一次应用命令来补全 |
| `stopped` | 命令没有正常完成，`code` 给出原因，退出码 2。**它不一定表示什么都没写**，见下面 |

**看到 `stopped` 时怎么办。**应用在提交以后，还要关闭数据库、写完操作记录、释放锁。这些收尾步骤出错，同样显示 `stopped`。所以：

1. 先看操作记录 `logs/human-source-repair-<哈希>.json` 有没有、写的是什么状态。
2. 再看这个对话当前的读取位置和项目登记是不是已经变了。
3. 确认没有写入，才重新预览。已经写入的，用**同一份预览**再运行一次应用命令，它会认出来并补全记录。

不要只凭 `stopped` 就认定没写，也不要马上生成一份新的预览。

常见的停止原因：

| `code` | 原因 |
| --- | --- |
| `already_running` | 后台服务还在运行。先正常停止服务 |
| `human_repair_codex_only` | 不是 Codex 对话 |
| `human_repair_scope_changed` | 对话、新旧项目或方式和要求的不一致，或者预览以后变了 |
| `human_source_changed`、`human_source_unverified` | 日志文件的身份或内容和记录的对不上 |
| `human_repair_cursor_unavailable` | 这个对话没有可修的读取位置，或者处在这个工具不处理的错误状态 |
| `human_repair_plan_changed` | 预览文件的哈希和给出的不同 |
| `human_repair_store_changed`、`human_repair_schema_changed` | 数据目录或数据库版本不对 |
| `human_repair_code_unqualified` | 当前代码没有生效的资格 |
| `human_repair_audit_conflict` | 已有的操作记录和这份预览对不上 |
| `revision_conflict` | 预览以后，数据库里这个对话的记录变了。先按上面的办法确认没有写入，再重新预览 |

每次应用都留下两份记录：`manifests/human-source-repair-<哈希>.json` 是预览原文，`logs/human-source-repair-<哈希>.json` 是操作结果。

### 回退

把代码回退到旧版本时，**不要**把读取位置倒回去，否则会把旧的输入再观察一遍。保留操作记录，按回退后的代码重新核对并发布资格。已经通过正常观察收到的回复和真实的人工事件不回滚。
