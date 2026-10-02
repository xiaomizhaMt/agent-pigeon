# agent-context-hub

Windows 本机的 Agent 上下文接续工具，目标是保留原始讨论，并在已绑定的原生会话中补齐缺失内容。

当前是 P1 工程基础：本地服务、确认面板、状态持久化、不可变对象和恢复机制。
**尚未接入真实 Codex／Claude 会话，不执行会话发现、配对或历史投递。**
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

确认检查只生成合成请求，不连接真实会话。关闭面板不会做出选择；选择保存在 SQLite，
不等同于会话已配对或正文已接收。CLI 可以提出请求，不能直接替面板确认。
需要关闭服务时运行 `stop`，或在服务终端按 Ctrl+C。

安装本项目包后也可使用 `python -m agent_context_hub` 和 `agent-context-hub` 命令。
安装与环境调整按 [环境说明](docs/environment.md) 执行。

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
