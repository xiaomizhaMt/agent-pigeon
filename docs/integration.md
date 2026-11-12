# 接入与接口

本文列出客户端和面板用到的入口：MCP 工具、本机 HTTP 接口、已经移除的旧入口，以及只读导出旧数据的命令。安装和停用见 [安装与服务](messaging-setup.md)，传话的规则见 [传话说明](messaging.md)。

## MCP

两端各用一个标准输入输出 MCP 进程，连接同一个已经在运行的本机服务：

~~~text
scripts/run_hub.py mcp --messaging-endpoint codex
scripts/run_hub.py mcp --messaging-endpoint claude
~~~

两端的工具相同：

| 工具 | 用途 |
| --- | --- |
| `list_message_peers` | 按名称、端和状态查找本机对话；重名时用稳定 ID 区分 |
| `dispatch_task` | 给一个对话发任务，一项任务固定一个 `request_key` |
| `abandon_task` | 发送方放弃自己结果不明的任务，不撤回、不退款、不重发 |
| `await_reply` | 跟随原回执等待回复，单次最多 40 秒 |
| `read_reply` | 按原回执读取整轮回复及后续页 |
| `read_context` | 按会话 ID 读取对方对话的固定快照 |
| `search_context` | 在固定快照里按原文字串查找 |

- 工具参数里没有发送方。发送方由服务按调用进程、宿主元数据和原生日志核实，模型填的参数不能冒充别的对话。
- 不带 `--messaging-endpoint` 启动 `mcp` 时，进程会报错退出：早期版本的上下文工具已经移除。
- 客户端里的 MCP 条目名是 `agent_pigeon`，工具名由它生成，例如 `mcp__agent_pigeon__dispatch_task`。旧版本装的条目名是 `agent_context_hub_b`；调用核实只看短工具名，所以旧日志里的旧工具名照样能认出。
- 新的工具说明要等客户端正常重载 MCP 以后才显示。已经加载的旧进程不会因为服务重启被替换。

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
| 传话排查 | `/v2/messaging/status`、`sessions`、`tasks`、`chains`、`replies/{reply_group_id}`，以及未发取消、放弃、重置链额度 |

面板分为传话、原文、来源、服务四页，都只调用上表的接口。来源页和服务页没有写操作。页面可见时每 5 秒刷新服务状态，传话页另外刷新传话状态。每项决定都提交页面所显示的版本，版本过期时提示并重新读取。

## 已经移除的入口

早期版本的配对、同步、上下文包、确认送达、门控钩子、恢复、旧绑定和确认请求已经移除：

- **HTTP**：`/v1/requests`、`/v1/diagnostic-request`、`/v1/sync/*`、配对／恢复／旧绑定接口、`/v1/inventory/*`、`/v1/pack*`、来源选择和补采接口。通过鉴权后统一返回 `410 {"code":"retired_api","replacement":null}`，不会被当成发送。旧版传话（v1）的接口，包括旧回执和回复的读取，同样返回 `410 retired_api`；这些数据用下面的 `history` 导出读取。
- **命令**：`pairs`、`candidates`、`link`、`sync`、`pack`、`verify-pack`、`archive`（选择来源）、`archive-source`、`list-sessions`、`refresh` / `scan`、`delivery`、`read-delivery`、`offer`、`offer-page`、`ack`、`identity-request`、`identity-observe`、`requests`、`drafts`、`draft`、`pause`、`resume`、`plugin`，以及 `doctor --request-confirmation`。
- **`hook`、`native-hook`**：只留无副作用的空壳。它们不读配置、不连服务、不等待输入，立刻以 0 退出，不拦截、不记录。这样，客户端里残留的旧钩子配置也不会挡住用户的输入。

`inventory` 现在只读列出传话目录里的对话及接收端状态，不再调用旧的清单接口。

## 旧数据的只读导出

旧表里的数据原样保存，包括配对、同步、控制、恢复、读回副本、旧绑定、钩子观察，以及旧版传话（v1）的任务、回执和回复。需要查看时用下面的命令，服务不必在运行：

~~~powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py history tables
& $ProjectPython -B -X utf8 scripts/run_hub.py history export --table $TableName --json
~~~

- **只读**：用 SQLite 的 `mode=ro` 和 `query_only=ON` 打开，不调用迁移，也不写入；schema 只接受 0–15。数据库文件不存在、表不存在、schema 更新、库损坏都会明确报错，不会为导出补建表。
- **哪些表**：固定的 24 张旧表，包括 `hub_meta`、归档索引，以及 001–010 的历史业务表，名单见 `storage/history.py` 的 `TABLES`。不接受 SQL 片段。现在的传话账本不在这里，照旧用传话工具和面板读取。
- **分页**：默认每页最多 20 行、64 KiB；`--limit` 为 1–100，`--max-bytes` 为 1024–65536。一行太大会跨页，但页尾不会断在 UTF-8 字符中间。把各页的 `text` 按顺序拼起来才是完整的 NDJSON；有 `next_cursor` 就是还没读完。
- **游标**：固定了表、文件路径和文件身份、`store_id`（有的话）、schema 标记和第一页时的最大 rowid；读到一半的行还固定了内容哈希。换了库、那一行变了或游标不合法，就停止并报错。每页是单独的只读事务，不保证各页是同一时刻的整库快照；导出开始以后新增的行不会混进来。
- **内容**：已知格式的 payload 用现有编解码核对，原字符串照原样输出，不重新序列化。不认识的格式也原样输出，标为 `unrecognized_payload`，不执行其中任何内容。二进制按 base64 输出。
- **凭据**：列名或 JSON 键在固定名单里的（token、password、secret、private key、api key、authorization、credential 等，完整名单见代码）不输出，`redacted_fields` 列出位置；含这类键的 JSON 值会重新序列化，不再是原字符串。自由文本不做秘密识别，不认识的二进制和不合法的 JSON 里可能有任何历史内容，所以导出结果不能当作可以公开分享的脱敏数据。
- **不是备份**：`raw_byte_copy` 恒为 false，导出不是数据库的原始字节备份。

具体参数以 `history --help` 为准。
