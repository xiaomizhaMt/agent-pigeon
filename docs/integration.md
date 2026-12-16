# 接入与接口

本文列出客户端和面板现在用到的入口：MCP 工具和本机 HTTP 接口。安装和停用见 [安装与服务](messaging-setup.md)，传话的规则见 [传话说明](messaging.md)。

## MCP

各客户端分别通过一个标准输入输出 MCP 进程连接同一个本机服务。配置 Antigravity 的会话范围和接收组件，详见 [Antigravity 接入](antigravity.md)。

~~~text
scripts/run_hub.py mcp --messaging-endpoint codex
scripts/run_hub.py mcp --messaging-endpoint claude
scripts/run_hub.py mcp --messaging-endpoint antigravity
~~~

所有接入端共用下面 7 个工具。

| 工具 | 用途 |
| --- | --- |
| `list_message_peers` | 按名称、端和状态查找本机对话；重名时用稳定 ID 区分 |
| `dispatch_task` | 给一个对话发任务，一项任务固定一个 `request_key` |
| `abandon_task` | 发送方放弃自己结果不明的任务，不撤回也不重发 |
| `await_reply` | 跟随原回执等待回复，单次最多 40 秒 |
| `read_reply` | 按原回执读取整轮回复及后续页 |
| `read_context` | 按会话 ID 读取对方对话的固定快照 |
| `search_context` | 在固定快照里按原文字串查找 |

- 工具参数里没有发送方。发送方由服务按调用进程、宿主元数据和原生日志核实，模型填的参数不能冒充别的对话。
- 不带 `--messaging-endpoint` 启动 `mcp` 时，进程会报错退出：早期版本的上下文工具已经移除。
- 客户端里的 MCP 条目名为 `agent_pigeon`。旧版条目名为 `agent_context_hub_b`。核对调用时使用工具短名，因此仍能识别旧记录。
- 新的工具说明要等客户端正常重载 MCP 以后才显示。已经加载的旧进程不会因为服务重启被替换。

## 会话范围与运行状态

运行 `status --json` 查看各端的实时状态 `endpoint_states` 和已加载的会话范围 `session_scope`。查看 [Antigravity 的接入范围](antigravity.md#选择会话范围)时，两个命令返回的字段层级不同。

| 命令 | 当前范围 | 名单中的 ID 数量 |
| --- | --- | --- |
| `status --json` | `session_scope.antigravity.mode` | `session_scope.antigravity.registered_count` |
| `endpoint check antigravity --json` | `session_scope.mode` | `session_scope.registered_count` |

`local_discovery` 表示自动发现，`registered_ids` 表示仅限指定对话，`disabled` 表示关闭接入。只有 `registered_ids` 返回数量。状态摘要不包含会话名单。若缺少范围字段，先核对服务是否运行、传话是否启用。需要查找具体对话时，调用 `list_message_peers`。

声明支持、当前连接和实际回执分别核对。有人在目标应用中新建对话，不意味着它已经在本机索引中出现。等待客户端保存记录后再查目录即可，无需重复发任务。

## 本机 HTTP 接口

服务只监听 127.0.0.1。面板用同源检查、HttpOnly cookie 和 CSRF；凭 cookie 发出的非 GET 请求都要求同源 Origin 和 CSRF。CLI 和面板调用前，都会先核对 `/health` 返回的当前实例。

| 用途 | 接口 |
| --- | --- |
| 实例核对 | `GET /health` |
| 面板会话、正常关闭 | `POST` / `GET /v1/session`、`POST /v1/shutdown` |
| 服务状态 | `GET /v1/status`：产品名、数据目录、实例、兼容资格、能力。已移除的能力恒为 false |
| 全部来源（只读，分页） | `GET /v1/sources?limit=&cursor=` |
| 快照概况、浏览、检索 | `GET /v1/archive/snapshots/{id}`、`POST /v1/archive/browse`、`POST /v1/search` |
| 原文指针字节页 | `GET /v1/archive/snapshots/{id}/records/{序号}?sha256=…&offset=…`；dependencies、gaps、branches 分页和 verify 同理 |
| 传话排查 | `/v2/messaging/status`、`sessions`、`tasks`、`chains`、`replies/{reply_group_id}`，以及未发取消和放弃。旧的链续行接口返回 `410 retired_api`，见 [兼容与旧内容](legacy.md#任务链不再限制次数) |

面板分为传话、原文、来源、服务四页，都只调用上表的接口。来源页和服务页没有写操作。页面可见时每 5 秒刷新服务状态，传话页另外刷新传话状态。每项决定都提交页面所显示的版本，版本过期时提示并重新读取。

## 旧入口和旧数据

早期版本的配对、同步、上下文包等功能已经移除，对应的接口返回 `410 retired_api`，对应的命令不再存在。它们留下的数据原样保存，可以用 `history` 命令只读导出。

移除了哪些入口、旧数据怎么导出、旧命令写法和改名的兼容安排，都集中在 [兼容与旧内容](legacy.md)。
