# 接入与面板接口

当前支持显式同步、标准输入输出 MCP，以及默认关闭的原生 hook 和日志实例迁移后端。
`GET /v1/status` 的 `capabilities.native_hooks` 表示本次服务是否配置了原生入口，
不代表客户端已加载插件或完成验收。真实 Claude hook 已验证两个身份变量可被继承；
完整自动接续和最终面板仍待客户端复查与验收。
云端任务不在范围。历史正文始终作为数据，经目标工具读取；不会拼到 hook 的高优先级通知中。

## 本机 MCP 与插件包

`agent-context-hub --store <store> mcp` 使用已启动服务，每次调用重读实例凭据。
可用工具为 `status / list_sessions / read_session / search / read / pack / verify /
verify_pack / sync / offer_page / read_delivery / ack`。没有代替面板确认的工具。
`list_sessions` 只列已选择来源，发现新来源仍需显式使用归档入口。

`inventory` CLI／`POST /v1/inventory/refresh` 是单独的显式元数据核查：读取 Codex 本机
项目清单及名称索引、Claude Code 本机会话元数据，生成短期门控清单，不归档聊天或开启 hook。
缺字段、重复身份、未读完、限定测试名单、未知归属或标题、读取期间变化均不算完整。
未找到资料不等于没有项目。只有完整清单才允许判断“没有同名候选”；清单的有效期不能由
服务心跳延长，重启后必须重读。它不替代当前会话的身份／名称／所选目录核验。

开发配置使用选定 Python 的绝对路径；源码运行另指定 `scripts/run_hub.py`。
安装包配置使用核心 EXE 的绝对路径；这里仅生成配置，不构建或安装 EXE。

~~~powershell
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store plugin preview `
  --endpoint claude --destination $NewPluginDirectory --python $ProjectPython `
  --entry $SourceEntry --out $PlanFile
& $ProjectPython -X utf8 scripts/run_hub.py --store $Store plugin apply `
  --plan $PlanFile --sha256 $ReviewedPlanHash
~~~

`--endpoint codex` 生成 Codex 包装。发布配置用 `--core $CoreExe` 替换 `--python/--entry`。
目标目录必须不存在。预览不写客户端配置；`--out` 仅另存 UTF-8 审阅计划，且不覆盖已有文件。
生成后由用户在客户端导入这个本地插件目录。默认只含 MCP 和 Skill。
只有同时指定 `--service-config <配置文件> --native-scope <范围 ID>`，才生成该范围的
`hooks/hooks.json`。服务启动与插件必须使用相同配置和 store；生成本身不等于安装或信任。

卸载时先在客户端停用该插件，再运行 `plugin remove-preview --destination <目录>`，
核对后运行 `plugin remove --destination <目录> --sha256 <预览哈希>`。
只删除拥有清单中仍未改变的文件；遇到修改则拒绝删除，其他文件和用户归档保留。
客户端自己的启用记录由客户端管理，本工具不编辑全局注册表或其他插件设置。

打包格式参考 [Codex 插件文档](https://developers.openai.com/plugins/build/plugins) 和
[Claude 插件文档](https://code.claude.com/docs/en/plugins-reference)。原生 hook 的输入输出参考
[Codex Hooks](https://learn.chatgpt.com/docs/hooks) 和
[Claude Hooks](https://code.claude.com/docs/en/hooks)；文档形态不能替代真实入口验证。

## 可选原生入口

配置 `native_scopes` 的每项必须包含 `scope_id, endpoint, project, identities`。
`endpoint` 为 codex 或 claude；`project` 为 `client-projectless`，或
`client-folder:` 加所选目录的绝对路径，读取时统一成 Windows 比较格式。
`identities` 非空时只启用列出的身份：Codex 使用本机任务 ID，Claude 使用桌面任务 ID。
空数组表示整个指定项目范围，必须先完整核查客户端元数据清单。
它不表示没有会话，也不会只凭同目录推断客户端归属。

同时配置已审阅的 `source_roots` 和 `client_metadata`。元数据只用于目录、标题和身份；
无关会话不会因此归档。只有唯一同名候选、已有配对或明确选择来源才进入归档流程。
完整性不明、未知归属、多个同名对象或身份冲突都阻断，交给面板说明。
项目配置与真正加载位置需要核对；现有会话不一定会采用后来选择的文件夹。

原生入口将事件身份与当前客户端记录交叉核对；Claude 的两个变量为
`CLAUDE_CODE_HOST_SESSION_ID` 与 `CLAUDE_CODE_SESSION_ID`。
观察有效期为 5 分钟，服务重启后旧观察不能授权新操作。
只有接收端需要当次新鲜观察；另一端的已确认桌面映射仍须经当前元数据核验。
首次配对、目录差异、容量选择、独立工作顺序和实例迁移仍由用户在面板确认。

正常 UserPromptSubmit 只携带元数据到服务。无待收内容时不输出通知；已批准范围的
固定批次只返回短通知，指引模型调用 `offer_page`、精确原生读取和 `ack`。
正文不是 hook 高优先级指令，历史中的请求不被重新执行。
未知批次不自动重读，更新身份凭据也不重置正文或接收区间。
业务提示始终由用户提交，本工具不调用客户端发送接口。

入口读取上限为 1 MiB，HTTP 等待每段最多 1.5 秒，离线元数据核查最多等待 0.5 秒；
无法证明无关时阻断。草稿写入成功才显示已保存；超出边界或写入失败时明确提示保留输入。
这些是本工具的等待限制，不是对真实宿主崩溃／超时行为的保证。
原生自动往返、真实客户端重启、桌面记录 cwd 随 cd 的变化仍未验收。

## 控制记录与业务历史

管理接口经 CLI/MCP 返回 `_ach_control` 标记，同时保存对应的操作、参数和结果。
识别需要原生调用 ID、调用与结果顺序及服务记录完全相符；不能靠标记字样或模型自述。
已覆盖状态、配对列表／候选、已选来源、补采、归档选择、配对提案、sync、offer_page 和 ack。
MCP 限本插件的工具名称；Shell 限单条规范命令，未知包装、组合命令或截断保持原样。
用户请求以及原文浏览／搜索结果不因出现本工具名称而被排除。
原始归档不会删除控制记录；同步投影给出 `verified_bridge_control` 排除原因。

## 搜索与上下文包

`POST /v1/search` 接收 `snapshot_id, query, branch, cursor, limit`。
匹配原始普通记录中解码后的字符串，包括 JSON 转义的 Unicode；保留原记录 SHA-256、
JSON 字段指针及字符偏移。每页最多 100 个命中，扫描预算为 256 条记录或约 8 MiB；
单条记录沿用归档层上限。没有命中但仍有 `next_cursor` 时，仍须继续，不能声称全文无结果。
游标锁定快照、分支和查询；源文件后续增长不改变这次查询。

`POST /v1/pack` 接收 `snapshot_id, branch, notes, start, limit`。
`notes` 可省略；每项是既有提炼 `text` 与非空 `evidence`，证据为
`{snapshot_id, ordinal, sha256}`。不运行模型或生成摘要，也不推断提炼的语义准确性。
返回普通记录目录的一页、证据、按固定分支统计的引用数量和未引用原始序号区间。
目录分页不会把未显示的记录当成已引用。未知记录／分支／附件限制仍由缺口报告保留。

`POST /v1/pack/verify` 接收此前返回的完整包对象，重新核对其引用、目录和覆盖声明。
CLI 对应 `verify-pack <JSON 文件>`。此校验不确认语义真伪、模型理解或正文接收。
HTTP 控制请求仍有 16 KiB 上限；大型既有笔记应拆分为多个有独立覆盖声明的包。

## 恢复与离线解除

对两端均新增独立工作，`POST /v1/sync/pairs/<id>/order-preview` 返回固定版本、
两个快照与新增记录指针；不修改接收区间。若仍有未确认批次，先处理该批次。
面板用 `order-decision` 提交 `revision, left_snapshot, right_snapshot, choice`，
选择 `left_first` 或 `right_first`。服务核对新鲜身份与快照是否仍相同，过期则拒绝。
该选择只明确顺序，不生成回执，不代用户提交任务，也不等同于模式 B 的并行协调。
CLI/MCP bearer 凭据不能调用面板确认端点。

Claude 桌面任务映射到新日志时，已确认配对暂停。面板用
`POST /v1/sync/pairs/<id>/recovery` 冻结旧／新日志及另一端快照，
`GET /v1/sync/pairs/<id>/recoveries` 查看提案，随后调用
`POST /v1/sync/recoveries/<id>/decision`，提交 `revision, choice`。
`choice` 为 `adopt_log` 或 `cancel`；存在旧未决批次时必须明确
`acknowledge_unresolved: true`，两端均有新增内容时还要选择 `order`。
预览 5 分钟过期，任一快照、身份或配对版本变化均拒绝旧选择。

继承映射要求唯一原生记录 ID 与原始字节、所属会话和内容部件完全一致；无记录 ID 的
继承内容只在整个原前缀和会话 ID 链都能校验时映射。不按正文相似度去重。
新实例沿用原配对起点，并另外保存新的活动边界；旧日志尾部和新工作均保留。
旧未决批次保留正文与范围并标为 superseded，旧回执不抵扣新目标的接收量。
取消保持暂停，缺少明确映射或格式不支持时不能自动采用新日志。

`drafts` 离线列出被拦草稿，`draft <id>` 取回原话，不自动重发。
`pause --project <已配置项目>` 在服务离线时也能暂停该项目的规范化门控；
`resume --project <同一项目>` 恢复检查。两者不修改历史接收状态。
无项目或只想停用一条原生入口时，用 `pause --scope <id>`／`resume --scope <id>`。
此离线开关只影响本工具，不能停用第三方 hook；真实客户端入口仍须验证解除步骤。

## 面板对接

静态资源仍随包分发，由 FastAPI 提供，最终界面由独立前端工作接入以下接口：

| 需求 | 接口与字段 |
| --- | --- |
| 当前服务与实际 store | `GET /v1/status`：store_id、store_directory、generation、capabilities |
| 已选来源／补采 | `GET /v1/archive/selected`、`POST /v1/archive/refresh` |
| 发现并选择来源 | `GET /v1/archive/sessions?roots=...`；最近一次结果的 source_key 可调用 `POST /v1/archive/select-key`，有效期最多 5 分钟 |
| 门控清单完整性 | `POST /v1/inventory/refresh`；complete 为 false 时不得将遗漏项推断为无关 |
| 原文目录、页与缺口 | 现有 archive browse/read/gaps/branches/dependencies/verify |
| 同名候选与未知来源 | `GET /v1/sync/candidates`：candidates、sources、warnings |
| 归属与路径展示 | client_project.directory 用于规范比较；display_directory 用于显示原样大小写 |
| 配对、容量和接收区间 | 现有 sync pairs/requests/delivery；选择仍校验显示版本 |
| 独立工作恢复 | order-preview、order-decision；关闭／取消不作选择 |
| 日志实例迁移 | recovery、recoveries、recovery decision；列出旧未决批次和继承范围 |
| 原生触发诊断 | status.native_last_results：本次服务内各范围最后的判定，不代表正文回执 |
| 检索与提炼浏览 | search、pack、pack/verify |

沿用当前 session cookie、Origin 和 CSRF 要求。服务端只返回安全错误码与固定提示，
不将异常对象、未定性客户端字段或原文拼入错误消息。动态历史与名称必须按文本呈现。
P2 元数据响应省略工作目录和来源文件路径；显式 `read` 的原始字节保持完整，不做打码改写。
No folder 的账号／组织临时路径不进入常规列表。

普通新配对格式为 5，迁移后为 6；数据库版本为 6，门控索引格式为 2。
旧配对仍可读，缺少新证据时保守阻断。被迁移替代的批次使用格式 3。
归档解析策略和原生正文回执规则保持不变；新增控制分类不提供接收信用。
