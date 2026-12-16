# Antigravity 本机接入

Antigravity 是可选的 Windows 桌面接入。MCP 和 Sidecar 各配置一次。启用自动发现后，已有和新建的本机主对话都可以接入，平时无需登记、配对或逐次确认。跨项目和无项目对话遵循相同的身份核对规则。

## 选择会话范围

在当前 Hub 的 `config.json` 中设置 `antigravity_sessions`。配置作用于这个 Hub 能收发消息和回看文字的范围。

| 取值 | 适用场景 |
| --- | --- |
| `"all_local"` | 自动发现。每次查询本机索引时都会包含新建的主对话，重命名不影响 ID。 |
| UUID 字符串数组 | 只允许指定的 ID。同一 ID 一次登记可反复使用，新增或重建的对话需要新的 ID。数组使用不带前缀的小写 UUID，最多 100 个。 |
| `[]` 或省略 | 关闭接入。现有安装不会因为升级被自动扩大范围。 |

自动发现同时允许其他已核验的本机 Agent 访问范围内的对话。只想共享部分聊天时请继续使用数组。项目名、标题和消息正文都不能代替身份凭据。远程路径、子会话、重复或损坏的记录不能获得收发权限。客户端自己的审批仍然生效。

若需回退到只支持数组的旧版，先恢复之前的 ID 列表和两个组件原来的连接配置，再核对旧版资格。两份数据目录的任务和回执分别保留，切换不搬移、不重发。

## 三个组件

1. 在 Hub 的 `config.json` 里按[会话范围](#选择会话范围)设置 `antigravity_sessions`，保留其他字段。按[升级说明](messaging-upgrades.md#代码适配与手动恢复)核对并应用变更。只有启用接入或调整范围时才需要修改这项配置。
2. 在 Antigravity 的 MCP 配置中登记 `agent_pigeon`。用真实项目环境的 Python 解释器作为 `command`。从源码运行时，参数依次为 `-B`、`-X`、`utf8`、仓库内 `scripts/run_hub.py` 的绝对路径、`mcp`、`--messaging-endpoint`、`antigravity`。客户端必须提供会话调用元数据。工具参数里不能指定自己是谁。
3. 在同一用户的 [Antigravity Sidecar](https://antigravity.google/docs/sidecars) 中登记同一个解释器和启动脚本。把第 2 步脚本后的参数换为 `antigravity-sidecar`。由 Antigravity 启用并管理它。不要手工复制客户端令牌、添加额外权限或把它作为独立登录任务运行。

在验证使用的客户端版本中，MCP 配置位于 `~/.gemini/config/mcp_config.json`，接收组件位于 `~/.gemini/config/sidecars/agent-pigeon/sidecar.json`，启用状态位于 `~/.gemini/config/config.json`。保留其他条目。两端使用自定义目录时，都应在脚本与子命令之间加上相同的 `--store` 和 `--config` 及其绝对路径。测试账本和正式账本分开，原请求号在原账本中读取，不搬运许可或重发消息。更换账本或更改访问范围后重载 MCP 与 Sidecar，日常新建聊天无需重载。

## 无消息检查

- 查看 `status --json` 的 `session_scope.antigravity.mode`，或查看 `endpoint check antigravity --json` 的 `session_scope.mode`。`local_discovery` 表示自动发现，`registered_ids` 表示只开放名单内的对话，`disabled` 表示关闭接入。面板的“服务”页也会显示当前范围。
- 用 `list_message_peers` 查询已有聊天，按稳定 ID 区分同名对话。首次真实 MCP 调用之前身份可能显示等待，接收端就绪只说明 Sidecar 已连接。无需发送测试任务。
- `caller_identity_unverified` 时先核对运行中的 MCP 的调用来源、会话范围和数据目录。`antigravity_sidecar_scope_mismatch` 表示两端加载的范围不同。`antigravity_sidecar_offline` 时核对 Sidecar 是否已启动，并确认其启动器、账本和配置与 MCP 一致。
- 应用关闭时不会尝试启动替代客户端。要停用时，先移除或禁用自有 MCP 和 Sidecar 条目，再把此 Hub 范围改成空数组并核对资格。不删除聊天或已有回执。

## 传话和显示

- `list_message_peers` 用于发现发送目标。通过 `dispatch_task` 指定 `antigravity:<UUID>`，正文直接写任务。服务会加上核对过的来源和关联标记。保留原生 Agent 身份，不能把对话间消息当成用户指令或批准。
- 通过已运行的接收组件调用 `agentapi send-message`。空闲会话可以开始处理。忙时保留原请求，等空闲再送。不自动启动关闭的 Antigravity。实测版本可展开 **Message from System** 查看来源和正文。界面标题和折叠方式由客户端决定。
- 发往 Codex 时沿用[桌面中继](../integrations/codex-relay/README.md)。气泡链接指向 Codex 的代转来源，正文首行显示真实发送方。普通回复由 Hub 观察收取，不能向气泡链接回信。
- `queued` 只表示受理。用原 `request_id` 调用 `await_reply` 或 `read_reply`。有 `next_cursor` 就继续翻页。Antigravity 发送的任务需要主动读取回执。读取不会额外发聊天消息。遇到结果不明不要重发。
- `antigravity_sidecar_offline` 时核对接收组件是否在同一账本。会话身份、项目、存储格式或一次性许可无法核实就停止发送。出现 `antigravity_observation_waiting` 时保留当前回执，等待客户端数据库稳定。

## 上下文回看

当前实现从同一用户的会话索引按需发现主对话。活动数据库使用本机临时副本核对 WAL 已提交记录，不在客户端目录创建数据库文件。只有索引和原生会话数据库能匹配时，才允许收发和回执观察。只剩 `.pb` 的旧会话可以在索引可用时回看文字，不作为可投递目标。

用 `list_message_peers(purpose="read")` 查找来源。Antigravity 的 `read_context` 和 `search_context` 读取客户端文字索引，省略 `last_turns`。一个索引块可能合并多次问答，顺序、工具和刚产生的内容可能缺失。结果中 `derived_text_index` 和 `block` 标明这个限制。任务回执另外按原生输入、执行标识与最终回复核对，不从搜索结果推断送达。

在源码目录中用以下只读命令查看已登记的客户端和 Antigravity 的当前状态。

```powershell
& $ProjectPython scripts/run_hub.py endpoint list --json
& $ProjectPython scripts/run_hub.py endpoint check antigravity --json
```

能力声明不等于运行状态。没有来自该端的真实调用时，身份可能显示等待。已有记录型快照时应保留支持 v3 的读取版本，不删除原账本或快照。
