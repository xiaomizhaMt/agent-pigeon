# agent-context-hub

**B 双向传话已完成当前版本组合的真实客户端验收；正式安装仍需先预览并核对本机资格。**
本机跨项目及无项目对话的直接寻址、队列、共用回复和配置说明见 [B 传话说明](docs/messaging.md)。
启用、核对、停用见 [B 安装与服务](docs/messaging-setup.md)，客户端更新后见
[B 升级适配](docs/messaging-upgrades.md)。产品命令不依赖维护者的私有测试包。
以下配对与接续说明属于既有 A 路线，B 不需要加入或绑定。

Windows 本机的 Agent 上下文接续工具，目标是保留原始讨论，并在已绑定的原生会话中补齐缺失内容。

当前提供本地服务、排查/确认面板、只读会话发现、选定来源归档、分页浏览、原文检索和校验，
以及经面板确认的配对、固定批次和原生读取回执核对。
支持已识别的 Codex／Claude JSONL 形态；未知记录、缺失依赖和分支歧义会保留并报告。
**自动 hook 接续默认关闭。** 已实现可选的原生入口、身份采集和经确认的日志迁移
（Claude 重启后的重录形态目前只能预览差异）；
真实 Claude hook 的身份变量继承已有单次样本，完整自动接续仍待客户端验收。
确认面板的最终界面已实现，并用合成数据完成浏览器复查；真实客户端下的使用尚未验收。
显式接续已验证最小本机往返；长历史、容量判断和真实日志迁移仍需验证。
测试、实验、验证记录和测试专用工作流保留在维护者本地，不随 Git 仓库发布。
运行和构建不依赖这些本地资料；合成实验成功不能替代真实客户端验收。

## 开发启动

先按 [环境说明](docs/environment.md) 准备已审查锁文件对应的 Windows Conda 环境。
显式选择该环境的 Python 绝对路径，以下 `$ProjectPython` 不代表任意全局 Python。
`$Store` 是项目外的用户数据目录，示例命令不会安装任何客户端配置。

~~~powershell
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store serve
~~~

保留服务终端，在另一终端中执行：

~~~powershell
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store status
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store doctor --request-confirmation
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store open
~~~

`doctor --request-confirmation` 只生成合成检查请求。关闭面板不会做出选择；
配对与容量选择不等同于正文已接收。CLI 可以提出请求，不能直接替面板确认。

面板为横版桌面布局，分为待处理、配对、来源、原文、服务五页。首次配对默认按系统建议确认：
一端还没有普通内容时，建议补齐到这一端；两端都没有时，建议从现在开始；
两端都已有内容时不预选，须自己选择补齐方向或从现在开始。最后记录时间只供参考，不作同步边界。
需要关闭服务时运行 `stop`，或在服务终端按 Ctrl+C。

安装本项目包后也可使用 `python -m agent_context_hub` 和 `agent-context-hub` 命令。
安装与环境调整按 [环境说明](docs/environment.md) 执行。

## 归档和回读

启动服务后，用明确选择的本机来源执行：

~~~powershell
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store list-sessions --source $SourceDirectory
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store archive $SelectedSessionFile
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store archives
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store show $SnapshotId --limit 20
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store read $RecordPointer
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store verify $SnapshotId
~~~

`archive` 明确选择一个文件，服务存续期间持续采集该来源；发现列表本身不启动归档。
`show` 返回原始记录字节页和绑定快照／分支的 `next_cursor`，继续时传给 `--cursor`；
`read` 可通过 `--offset` 继续读取大记录。两者都返回精确的 Base64 字节及可解码时的 UTF-8 文本，
不能把一页当作完整历史。`verify` 校验归档完整性，和原生目标是否收到、模型是否理解无关。
缺口、候选分支和外置依赖使用 `gaps`／`branches`／`dependencies` 按快照分页查询；
普通浏览页只附本页缺口和全快照汇总，归档成功响应也不塞入整份缺口列表。

来源覆盖、附件边界、持续采集与故障说明见 [归档使用说明](docs/archives.md)。

## 检索、上下文包和本机工具入口

~~~powershell
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store sources
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store scan
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store search '更正' --source $SnapshotId
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store pack $SnapshotId
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store mcp
~~~

`sources` 列出已选择的来源，`scan` 只补采这些来源。检索使用固定快照中的原始字符串，
区分大小写，返回证据指针和分页游标。上下文包提供目录与未引用区间；可传入带证据的既有笔记，
不会自动生成摘要。检索和包的计数范围为普通用户／助手／工具记录，不含 thinking 或配置内容。

MCP 入口通过标准输入输出连接同一个本机服务，不另起业务实现。
插件包先预览再生成；不会改写客户端全局配置或自动启用 hook。
开发启动器和发布 EXE 的配置分开生成，不在公开清单里写开发者路径。
详细命令、恢复边界和接口见 [接入说明](docs/integration.md)。

## 源码检查与构建

~~~powershell
& $ProjectPython -X utf8 -m ruff check src
& $ProjectPython -X utf8 -m mypy src/agent_context_hub
& $ProjectPython -X utf8 -m build --no-isolation --wheel --outdir $ExternalWheelDirectory
~~~

以上命令适用于公开仓库，使用锁定环境中的工具；产物目录选择项目外的短路径。
完整的 pytest 回归与架构检查套件仅留在维护者本地，克隆仓库不会包含它们，
也没有引用该本地套件的公开 CI 工作流。

阅读顺序、接口和数据提交顺序见 [开发说明](docs/development.md)。
本地设计、计划、评审、原始日志和私人实验资料不属于公开源码。

许可证：MIT。第三方依赖按各自许可证使用。
