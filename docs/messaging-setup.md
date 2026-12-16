# 安装、服务与停用

Antigravity 由客户端分别加载 MCP 和 Sidecar。配置与停用见 [Antigravity 接入](antigravity.md)。

这些命令属于产品，不依赖实验目录或维护者的测试对话。目标为 Windows 的本地 Codex/Claude 桌面对话。先按 [环境说明](environment.md) 选择兼容的 Python 环境；命令不会安装或升级依赖。

## 预览与分端安装

源码用户在仓库中使用所选解释器；`$ProjectPython` 表示该解释器的绝对路径，不能替换成未经核对的全局 Python。正常安装本包以后，可以用包提供的命令代替这个前缀；目前从源码运行，请用下面的写法。

首次预览或升级核对时，两端桌面应用各保留一个正在运行的本地代码对话，以便读取实际使用的 CLI 和桌面程序。命令不会代为打开应用；没有唯一观察到程序时会报告 `binary_not_uniquely_observed`，不猜安装版本。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part service --json
& $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part codex --json
& $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part claude --json
```

plan 只读查看当前程序、代码和配置，返回组件的 `plan_sha256`、自有条目、计划任务 XML、文件前后哈希和目录创建清单。显式 `--out FILE` 可保存评审结果，文件必须尚不存在。不要把包含本机路径的计划提交到 Git。

先核对并确认服务和各客户端的安装计划，再按已批准的范围逐项应用。每个组件使用自己的计划哈希。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part service --expect-plan $ServicePlanHash --apply
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part codex --expect-plan $CodexPlanHash --apply
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part claude --expect-plan $ClaudePlanHash --apply
```

每个 hash 对应自己的组件。`--claude-scope local`、`--notifications off` 和 `--codex-cwd` 等选项在 plan 与 enable 时必须一致。客户端更新的无关使用统计不改变自有条目计划，但实际写入仍采用新读到的完整文件、独占锁和比较写入，保留其他字段。自有条目或关键环境变化会拒绝应用。

服务首次安装使用 disabled 原生资格。两端安装完成后，按[升级复查流程](messaging-upgrades.md)核对并应用当前组合的正式资格；不能仅改一个 qualified=true 跳过核对。各端 MCP 配置均完成后，只需正常退出并重开两端一次。用状态核对加载、接收端和独立服务，不必发测试任务、粘贴准备标记或新建对话。

### 从预览文件应用

可以把一次预览保存在仓库外。以下示例为 Codex 安装，换组件时请分别保存计划。

```powershell
$PlanFile = Join-Path $env:TEMP ("pigeon-" + [guid]::NewGuid() + ".json")
$Plan = & $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part codex --json --out $PlanFile | ConvertFrom-Json
$Plan | ConvertTo-Json -Depth 32
```

核对计划中的项目、组件、路径和改动，再使用该次预览的哈希。自定义数据目录时，两个命令都要在子命令前指定同一 `--store`。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --plan-file $PlanFile --expect-plan $Plan.plan_sha256 --apply
```

使用 `--plan-file` 时不再传项目、组件、通知、作用域或名称参数。安装器只复用选项，会重新核对现场并重建计划。文件不匹配、计划变化或安装归属冲突时停止。原来的显式参数写法仍可用。旧客户端条目同时需要改名和迁移启动目录时，先按原目录设置完成改名，再单独预览目录更新。

## 配置与数据

默认复用 `~/.agent-context-hub`。可在子命令前显式传入 `--store` 指定其他仓库外目录；全程使用同一个 store。配置、资格、安装状态都是该目录内的产品文件，运行只使用 objects/manifests/tmp/backups/logs/drafts 等标准目录，不扫描其下的开发资料。

代码直接来自当前仓库或正常安装的包，不复制到用户数据目录。日志、原文快照、数据库和备份不放进 Git。CLI 不写项目的 `.mcp.json` 或 `.codex/config.toml`。

Codex 自有条目写入用户级 config.toml；Claude 默认写入用户级 ~/.claude.json。用户级入口适用于跨项目和无项目对话。可选择 local，只在该项目配置段加载工具，因此其他工作目录/工作树可能没有入口；这只是客户端的加载范围，不是 Hub 的收发项目限制。Hub 继续核验本机身份、原生日志和调用来源。

Codex 自有条目另写一行 `cwd`，值是代码根，即 plan 输出里的 `code_root`。Codex 恢复已有对话时，会用这个对话记录的工作目录，去启动没写 `cwd` 的 MCP 服务。那个目录被改名或删除后，服务就无法启动（Windows 报 os error 267），对话里也就没有本产品的工具。写明 `cwd` 后，启动不再取决于对话的目录。

Claude 条目不写 `cwd`。

服务进程运行期间以代码根为当前目录，Windows 不允许这时给代码根改名。移动仓库前，先退出两端客户端；移动后重新预览启动路径。

`--project` 与 `messaging_projects` 是安装登记和组件所有权信息，不再限制能联系哪些对话。一个登记还有效时，本机可核验的对话都可以互相传话；撤销某个登记并不单独隔离那个项目，最后一个登记停用时才关闭共享服务。

若同名条目/计划任务不属于当前安装，命令停止并报告冲突，不覆盖。部分安装使用 b-installation.json 记录步骤、期望值和备份，不会因一个永久认领文件而阻止后续核对恢复。

## 独立后台服务

从 schema 14 起，来源记录带 `continuous` / `on_demand` 采集方式。现在不再做后台归档采集：读对方上下文时按需保存快照；历史上标为 `continuous` 的来源保留原值，同样只在读取时按需保存。schema 14 的迁移判断保存在 `archive_capture_migration`，不删除来源、快照或回执。

升级仍先备份数据库。产品启动不自动删除缓存、快照、对象或备份，不自动 VACUUM。若另行批准停服清理旧 `archive_index` 重复缓存，应先持有服务维护锁，核对清单与对象后再清理/压缩，再启动迁移，避免先复制一份大缓存库。旧程序不能打开更高版本的 schema；代码回退前保留现库并评估备份，不能直接降级覆盖。

服务由当前用户的 Task Scheduler 登录任务启动，InteractiveToken、LeastPrivilege，不存密码、不提权。使用同环境 pythonw 进入服务专用命令，先接好日志标准流；MCP 和需要管道输出的 worker 仍使用 python.exe。服务来源检查不允许它作为 Codex/Claude 子进程直接后台运行。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py status --json
& $ProjectPython -B -X utf8 scripts/run_hub.py check --project . --json
& $ProjectPython -B -X utf8 scripts/run_hub.py service status
& $ProjectPython -B -X utf8 scripts/run_hub.py service restart
```

文件存在、组件 installed、服务 running 和目标在线是不同状态。第一次重开两端时应确认 Hub 的 instance_id/进程创建时间未随应用退出，当前用户任务来源正确。没有控制台窗口不证明它已经独立。

服务崩溃后可由自己的任务有限重启；账本将已领取但结果不明的任务/通知记为 unknown，不自动重发。代码文件变化会暂停新投递；文档和私有测试资料不属于运行代码指纹。移动仓库或改变所选 Python 后，需要重新预览启动路径。

## Claude 隐藏回复通知

这是可选的客户端配置，先看预览再确认安装。它只在 `~/.claude/settings.json` 的 `hooks.Stop` 里增加本产品自己的一条 exec 钩子，不修改 MCP 条目、权限或其他钩子。`asyncRewake=true`，原生超时 1500 秒，钩子客户端最多等待 1440 秒；没有待完成的发出任务或待发通知时立即退出。入口为所选 Python 的 `-c` 保护代码，直接导入指定源码位置的钩子模块；只有钩子明确返回 2 才向 Claude 返回 2。源码移动、模块缺失、导入/运行异常（包括 SystemExit）或其他返回值都安静地返回 0，不把启动错误误作唤醒。设置文件用两格缩进写入。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py wake plan --json
& $ProjectPython -B -X utf8 scripts/run_hub.py wake enable --expect-plan $WakePlanHash --apply
& $ProjectPython -B -X utf8 scripts/run_hub.py wake status --json
& $ProjectPython -B -X utf8 scripts/run_hub.py wake disable --apply
```

使用其他数据目录时，在子命令前加同一个 `--store`。预览给出具体路径、完整自有钩子及配置前后哈希；它不安装、不发送消息。安装对完整配置作比较写入，先保存备份，配置有并发变化时重新预览。只有对应 `b-claude-wake.json` 安装记录且完整内容相同的条目才可移除，不接管同名但无所有权记录的钩子。`disableAllHooks=true` 时不覆盖用户的选择。

`configured=true` 仅说明配置正确，不表示旧对话已加载。新对话按配置加载；已打开的对话何时重新读取配置取决于 Claude。没有钩子等待时，回复通知保留可见提示后备；不会为了确认加载反复重开或发送试验消息。隐藏唤醒仅有进程仍在且空闲时的实测依据，不承诺关闭或暂停对话的隐藏冷启动。

**回退代码或移动仓库之前，先执行 `wake disable --apply` 移除钩子。** 若已回到不含该命令的旧代码，保护入口会安静退出；应从先前的安装预览与 `b-claude-wake.json` 对照完整自有条目再移除，不能用整份旧 settings 文件覆盖后来设置。正常安装/停用命令按固定保护标记及完整条目检查所有权，不把命令相似当作允许覆盖。

Stop 钩子只联系本机 Hub，沿连接所有者和公开会话登记确认身份，不读原生消息口令或管道地址。新等待者取代旧等待者；待发通知空闲后留约 5 秒给钩子，仍无等待者才由原接收端发送一次可见提示。无论选中哪条路线，一次性许可发出后都不会转用另一条重复通知。停用最后一个 Claude 安装登记时，同时移除属于本产品的该钩子；原文、回执和备份保留。

## 停用与回退

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py disable --project . --part codex --apply
& $ProjectPython -B -X utf8 scripts/run_hub.py disable --project . --part claude --apply
& $ProjectPython -B -X utf8 scripts/run_hub.py disable --project . --part service --apply
```

**插件改名。**两端客户端里的 MCP 条目名已从 `agent_context_hub_b` 改为 `agent_pigeon`。已装的旧名条目由 `plan` / `enable` 改名：只改安装记录证明属于本产品的那一条；新名被别的条目占用时停下，不覆盖。改名完成之前，旧名条目照常工作。

回退代码之前，先用当前代码把条目改回旧名，再还原代码。Codex 端要先按下面的“Codex 启动目录”去掉 `cwd`，再执行：

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part codex --codex-cwd none --server-name agent_context_hub_b --json
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part codex --codex-cwd none --server-name agent_context_hub_b --expect-plan $CodexPlanHash --apply
```

Claude 端同样做一次，换成 `--part claude`，不加 `--codex-cwd`。`--server-name` 只用于回退，不能和 `--part service` 一起用；没有装过的一端，也不能用它装旧名。

- `status` 里 `name_migration_pending` 为 true，表示还有旧名条目待改名；`registration_error` 给出读不到或对不上的原因。
- Claude 端如果装在多个项目里（项目级），每个登记的项目都要分别改名或改回。回退时，所有登记的项目和两端都改回旧名以后，才能还原旧代码。
- 状态报 `owned_entry_missing`（记录里装过，配置里却找不到）时，重复执行改名不会补装。要重装这一端，先按停用流程处理它，再从未安装的状态重新 `plan` / `enable`。

**Codex 启动目录。**本版以前装的 Codex 条目没有 `cwd`。默认的 `plan` / `enable --part codex` 会把它更新成带 `cwd` 的条目：

- 只改安装记录证明属于本产品的那一块，其余字节不变；
- 预览给出旧块、新块和文件前后的哈希；
- 中断后，用同一个 `--expect-plan` 续做。

几种特殊情况：

- **还是旧名：** 条目还是旧名 `agent_context_hub_b` 时，改名和加 `cwd` 不在一次计划里做。默认命令会停下，报 `name_migration_required_first`（退出码 2，stderr 里给出两步做法）。先加 `--codex-cwd none` 完成改名，再用默认命令加 `cwd`。改名做到一半时就升级到本版的，重新 `plan` / `enable` 改名时也要加 `--codex-cwd none`。
- **选项范围：** `--codex-cwd` 只用于 `--part codex`，默认是 `code-root`。`none` 表示不写这个字段，不是写一个空值。给 service 或 claude 加这个选项，会报 `invalid_input`。
- **更新没做完：** 这时 `status` 里 `entry_update_in_progress` 为 true。新的 `plan`，以及停用 Codex 这一端（包括 `--part all`），都会报 `entry_update_resume_required`，状态和配置保持原样。先用原来的 `--expect-plan` 续做完成，再按需要回退或停用。
- **我们这一块被改过：** 续做时如果这一块被别的程序改过，会报 `owned_entry_changed`，不会写入。这时不要整份还原配置；先看 `status` 和备份，只把这一块改回改动前的样子，再续做。
- **status 提示：** `status` 的 Codex 部分另有 `entry_cwd`、`entry_update_pending` 和 `entry_update_note`。`entry_update_pending` 为 true，只表示条目还没有 `cwd`、与默认建议不同；它不是安装失败，也不会自动更新。显式选了 `none` 时也这样显示。

回退时，先用当前代码去掉 `cwd`，把这一块恢复成原来的字节，再还原代码：

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py plan --project . --part codex --codex-cwd none --json
& $ProjectPython -B -X utf8 scripts/run_hub.py enable --project . --part codex --codex-cwd none --expect-plan $CodexPlanHash --apply
```

要回到改名以前的版本，去掉 `cwd` 之后，再按上面“插件改名”的命令改回旧名，最后还原代码。旧代码认不出带 `cwd` 的条目，所以顺序不能反过来。

独立操作者也可用 `--part all`，但协调 Agent 不能借它修改未获授权的另一端。关闭最后一个项目时先停止投递/服务，再移除自有条目和计划任务。多个项目共用服务时保留其他项目所需的组件。

数据、回执、原文和备份保留。不会恢复整个旧客户端文件覆盖它后来新增的字段，不会删除开发资料或终止客户端应用。配置并发更新、自有条目被改过或权限不足时报告具体状态；先查看 status 和备份，再继续同一个安装/回退过程。

## 自动兼容资格

首次启用后的兼容客户端更新由服务自动核对和恢复，见[自动兼容与手动恢复](messaging-upgrades.md)。仅在配置或程序代码改变、原生接口确实不兼容时需要维护。命令和排查页显示全局状态及每端能力；“等待会话进程”不等于应用未启动，也不要求反复重开。

产品沿用现有数据目录，不可变资格保存在 `manifests` 中，活动指针、最近事件和状态写在固定产品文件里，服务不会扫描或修改数据目录里的测试与开发资料。旧的精确资格文件保留备查，迁移后不再用于签发新许可。

## 旧命令写法

以前在子命令前加 `b` 的写法仍然可用，已装好的计划任务不需要为此重装。说明见 [兼容与旧内容](legacy.md#旧命令写法)。
