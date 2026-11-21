# 兼容与旧内容

本文集中说明早期版本留下的东西：已经移除的功能和入口、旧数据怎么读、旧命令写法，以及改名以后还沿用的旧名字。新安装的用户通常用不到这一篇；从早期版本升级上来、或者在数据库里看到旧表的人，在这里找答案。

现行功能的说明在别处：传话见 [传话说明](messaging.md)，安装见 [安装与服务](messaging-setup.md)，接口见 [接入与接口](integration.md)，维护工具见 [维护工具](maintenance.md)。

## 已经移除的功能和入口

早期版本的配对、同步、上下文包、确认送达、门控钩子、恢复、旧绑定和确认请求已经移除：

- **HTTP**：`/v1/requests`、`/v1/diagnostic-request`、`/v1/sync/*`、配对／恢复／旧绑定接口、`/v1/inventory/*`、`/v1/pack*`、来源选择和补采接口。通过鉴权后统一返回 `410 {"code":"retired_api","replacement":null}`，不会被当成发送。
- **旧版传话（v1）的接口**：加入、绑定、派发、等待、接收端写入，以及旧回执和回复的读取，通过鉴权后同样返回 `410 retired_api`。读取这些接口不会重新开始观察，也不会重新派发。
- **命令**：`pairs`、`candidates`、`link`、`sync`、`pack`、`verify-pack`、`archive`（选择来源）、`archive-source`、`list-sessions`、`refresh` / `scan`、`delivery`、`read-delivery`、`offer`、`offer-page`、`ack`、`identity-request`、`identity-observe`、`requests`、`drafts`、`draft`、`pause`、`resume`、`plugin`，以及 `doctor --request-confirmation`。
- **`hook`、`native-hook`**：只留无副作用的空壳。它们不读配置、不连服务、不等待输入，立刻以 0 退出，不拦截、不记录。这样，客户端里残留的旧钩子配置也不会挡住用户的输入。
- **不带端参数的 `mcp`**：不带 `--messaging-endpoint` 启动时，进程会报错退出。早期版本的上下文工具已经移除。

`inventory` 这个命令名还在，但现在只读列出传话目录里的对话及接收端状态，不再调用旧的清单接口。

移除这些功能时没有删除它们留下的数据。读法见 [旧数据的只读导出](#旧数据的只读导出)；数据库升级对旧记录做过的处理见 [数据库升级对旧记录做了什么](#数据库升级对旧记录做了什么)。

## 任务链不再限制次数

以前每条任务链有次数上限：每期 12 次，链上有人亲自发消息就重新算成 12 次，面板上也能手动重置或续行。现在不再限制次数，这些规则一并停用。

- **续行接口**：`POST /v2/messaging/chains/{id}/continue` 照旧先过面板认证（同源、cookie、CSRF），然后返回 `410 {"code":"retired_api","replacement":null}`，不写任何记录。
- **人工输入**。派发时仍会核验调用方的来源。后台另行记录人工输入供排查，记录失败时收发照常。
- **接口字段**保留了原键名。读取这些字段的客户端应识别以下取值。
  - 任务链的 `budget_mode` 为 `unlimited`，`limit`、`remaining`、`available_to_reserve` 为 `null`；
  - `reserved`、`used`、`used_total` 是实际计数，`used` 是这条链已经签发的许可数；
  - `budget_epoch`、`epoch_used_base`、`used_in_epoch`、`last_reset` 只是历史记录；
  - `/v2/messaging/status` 的 `budget_policy` 为 `{"mode":"unlimited"}`。
- **数据库**：没有新的数据库升级，旧列和 012 加的表都保留。新链的 `dispatch_limit` 照旧写 12，只是为了满足 011 的约束，入队和签发都不读它。
- **旧版暂停的任务**：升级后第一次启动时，服务在恢复步骤里把因次数用完而暂停、还没有许可的任务，按原来的请求号和顺序放回队列，并记一条预留，不改正文、目标和链。之后照常经过来源、目标、前序和资格的核对。再启动不会重复处理，别的原因停住的任务也不动。核对不上的仍显示「旧版额度暂停」，不会自动发出，不需要可以在面板上取消。
- **已经打开的对话**：服务说明里关于 12 次的句子，要等客户端重新加载 MCP 后才更新。在那之前看到旧说法可以忽略。

### 回退到有次数上限的版本

不用改数据库，但不能不加核对就换回旧代码。旧版会挡住超额的新任务，可它签发许可时只看任务有没有预留，不按上限重新计算。比如一条链已发 0 次、预留了 30 条，换回旧版以后，这 30 条仍会拿到许可。

所以要先正常停止服务，再用只读方式打开数据目录（服务配置里的 `store`）下的 `state.sqlite`，逐条链核对：

```sql
WITH pending AS (
    SELECT chain_id, COUNT(*) AS actual_reserved
    FROM messaging_tasks_v2
    WHERE permit_id IS NULL
      AND state IN ('queued', 'waking', 'blocked')
      AND json_extract(payload, '$.budget_reserved') = 1
    GROUP BY chain_id
)
SELECT c.chain_id, c.reserved, COALESCE(p.actual_reserved, 0) AS actual_reserved,
       c.used, c.dispatch_limit
FROM messaging_chains AS c
LEFT JOIN pending AS p ON p.chain_id = c.chain_id
WHERE c.reserved > MAX(0, c.dispatch_limit - c.used)
   OR c.reserved <> COALESCE(p.actual_reserved, 0);
```

- **有任何一行**：不能直接回退。要么保持新版本，等这些任务照常处理完；要么另写一份可审核的转换方案。不要清库，不要为此取消用户的任务、改旧许可，也不要用旧备份覆盖新的记录。
- **查询成功且结果为空**。所有链都在旧上限以内，账面预留与实际待签任务数也相符，此时可以换回旧代码及对应资格。之后的新任务按旧版的规则，要靠链上有人亲自发消息，或者在面板上续行。

## 旧数据的只读导出

旧表里的数据都保留着，包括配对、同步、控制、恢复、读回副本、旧绑定、钩子观察，以及旧版传话（v1）的任务、回执和回复。需要查看时用下面的命令，服务不必在运行：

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

## 数据库升级对旧记录做了什么

移除旧功能和产品改名，本身都不删除、不重写历史记录。

数据库升级是另一回事。数据库按版本逐级升级，当前是 15。每次升级先备份，再在一个事务里完成，失败就整体回滚。各次升级按自己的规则处理旧记录，**不保证所有旧行逐字不变**。和旧记录有关的几次：

| 升级 | 对旧记录做了什么 |
| --- | --- |
| 008 | 把旧控制记录（`bridge_controls`）的 payload 改写成最小化的形式；给钩子观察、钩子授权、恢复记录三张表补上索引用的列，值取自各行原有的 payload |
| 011 | 保留旧回执、旧成员及绑定历史，移除旧的单未决索引 |
| 012 | 增加预算期、链成员和人工输入游标／事件；保留历史消耗，不把旧任务重新派发 |
| 013 | 保留上线前的回复与回执，不推断旧回复是否读过，见 [传话说明](messaging.md#简洁消息与详细信息) |
| 014 | 给每个来源补上采集方式（`continuous` 或 `on_demand`），并另存一份分类依据；不删除来源、快照或回执 |

现在不再做后台采集：历史上标为 `continuous` 的来源保留原值，同样只在读取时按需保存。

想看升级以前的原始内容，要去看升级时留下的备份。升级和备份的规则见 [开发说明](development.md#状态与事务) 和 [安装与服务](messaging-setup.md#独立后台服务)。

## 仍然可读的旧格式

下面这些旧格式不再用于新的主动任务或新生成的内容，但已有的记录照旧能读、能核对，不会为了换格式而重写或重发：

| 旧格式 | 现在 | 说明在哪 |
| --- | --- | --- |
| 消息信封 `ach.peer/2` | 新消息用 `ach.peer/3` | [传话说明](messaging.md#简洁消息与详细信息) |
| 旧的主动任务用过的 `agent_context_hub/peer_message` 外层 | 发到 Codex 的新主动任务用原生委派气泡 | [传话说明](messaging.md#会话范围与使用) |
| 带 `ach_bridge=3` 标签的旧冻结消息 | 新任务的外层与原生结构相同 | [客户端升级后的核对](messaging-upgrades.md#接收端结果回报) |
| 归档清单和投影的格式 1 | 新生成的是格式 2 | [原文与上下文回看](archives.md#校验与恢复) |

`peer_message` 这个名字只有「旧的主动任务外层」这一种用法算旧格式。回复就绪的提示现在仍然走不带气泡的工具输出，那条路径还在用；它只是告诉发送方回复可以读了，不是一次主动发信。

## 旧命令写法

以前的写法仍然可用，参数和行为与现在相同：在子命令前加 `b`，例如 `b status`、`b check`、`b service …`、`b wake …`、`b upgrade …`。已装好的计划任务用的就是 `b service run`，不需要为此重装。新的文档和帮助只写不带 `b` 的形式。

## 改名以后还沿用的旧名字

产品改名为 Agent Pigeon 以后：

- 两端客户端里的 MCP 条目名改为 `agent_pigeon`，工具名随之变成 `mcp__agent_pigeon__…`。已装的旧名条目 `agent_context_hub_b` 由安装命令改名，只改属于本产品的那一条。调用核实只看短工具名，所以旧日志里的旧工具名照样能认出。
- 回退到改名以前的版本时，要先用当前代码把条目改回旧名。命令和先后顺序见 [安装与服务](messaging-setup.md#停用与回退)。
- 为了兼容已有安装和旧数据，有几处内部名字暂时沿用旧名，以后再单独迁移：
  - Python 包 `agent_context_hub`；
  - 数据目录 `~/.agent-context-hub`；
  - 消息里的 `ACH/3` 关联标记和 `ach://` 指针。
- 旧回执、旧消息和备份都原样保留，不会为了改名而重写或重发。
