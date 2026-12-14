# Antigravity 本机接入

这是 Windows 桌面版的可选实验功能。发送方、接收方各自按稳定会话 ID 和运行身份核对，可以跨项目。未登记的 Antigravity 对话不可收发或读取。无需创建中转用的 Antigravity 对话。

## 三个组件

1. 在 Hub 的配置文件中给 `antigravity_sessions` 填入允许接入的对话 UUID 数组。使用小写带连字符的 UUID，不含 `antigravity:` 前缀。省略或传空数组就不启用。保留其余配置，按[升级说明](messaging-upgrades.md)核对变更并重启服务。
2. 在 Antigravity 的 MCP 配置中登记 `agent_pigeon`。用真实项目环境的 Python 解释器作为 `command`。从源码运行时，参数依次为 `-B`、`-X`、`utf8`、仓库内 `scripts/run_hub.py` 的绝对路径、`mcp`、`--messaging-endpoint`、`antigravity`。客户端必须提供会话调用元数据。工具参数里不能指定自己是谁。
3. 在同一用户的 [Antigravity Sidecar](https://antigravity.google/docs/sidecars) 中登记同一个解释器和启动脚本。把第 2 步脚本后的参数换为 `antigravity-sidecar`。由 Antigravity 启用并管理它。不要手工复制客户端令牌、添加额外权限或把它作为独立登录任务运行。

在验证使用的客户端版本中，MCP 配置位于 `~/.gemini/config/mcp_config.json`，接收组件位于 `~/.gemini/config/sidecars/agent-pigeon/sidecar.json`，启用状态位于 `~/.gemini/config/config.json`。保留其他条目。两端使用自定义目录时，都应在脚本与子命令之间加上相同的 `--store` 和 `--config` 及其绝对路径。测试账本和正式账本分开，切换前先在旧账本读完原回执。

## 传话和显示

- `list_message_peers` 用于发现发送目标。通过 `dispatch_task` 指定 `antigravity:<UUID>`，正文直接写任务。服务会加上核对过的来源和关联标记。保留原生 Agent 身份，不能把对话间消息当成用户指令或批准。
- 通过已运行的接收组件调用 `agentapi send-message`。空闲会话可以开始处理。忙时保留原请求，等空闲再送。不自动启动关闭的 Antigravity。实测版本可展开 **Message from System** 查看来源和正文。界面标题和折叠方式由客户端决定。
- 发往 Codex 时沿用[桌面中继](../integrations/codex-relay/README.md)。气泡链接指向 Codex 的代转来源，正文首行显示真实发送方。普通回复由 Hub 观察收取，不能向气泡链接回信。
- `queued` 只表示受理。用原 `request_id` 调用 `await_reply` 或 `read_reply`。有 `next_cursor` 就继续翻页。Antigravity 发送的任务需要主动读取回执。读取不会额外发聊天消息。遇到结果不明不要重发。
- `antigravity_sidecar_offline` 时核对接收组件是否在同一账本。会话身份、项目、存储格式或一次性许可无法核实就停止发送。出现 `antigravity_observation_waiting` 时保留当前回执，等待客户端数据库稳定。

## 上下文回看

用 `list_message_peers(purpose="read")` 查找来源。Antigravity 的 `read_context` 和 `search_context` 读取客户端文字索引，省略 `last_turns`。一个索引块可能合并多次问答，顺序、工具和刚产生的内容可能缺失。结果中 `derived_text_index` 和 `block` 标明这个限制。任务回执另外按原生输入、执行标识与最终回复核对，不从搜索结果推断送达。

源码环境可以执行以下只读检查。最后一条只使用仓库中的合成样例，不需要真实聊天。

```powershell
& $ProjectPython scripts/run_hub.py endpoint list --json
& $ProjectPython scripts/run_hub.py endpoint check antigravity --json
& $ProjectPython scripts/run_hub.py endpoint inspect --sample examples/endpoint-sample/conversation.jsonl --json
```

能力声明不等于运行状态。没有来自该端的真实调用时，身份可能显示等待。旧版本回退前移除新增的配置字段并核对资格。已有记录型快照时应保留支持 v3 的读取版本，不删除原账本或快照。
