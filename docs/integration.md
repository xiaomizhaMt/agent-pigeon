# 接入与面板接口

当前支持显式同步、标准输入输出 MCP，以及默认关闭的原生 hook 和日志实例迁移后端。
`GET /v1/status` 的 `capabilities.native_hooks` 表示本次服务是否配置了原生入口，
不代表客户端已加载插件或完成验收。真实 Claude hook 已验证两个身份变量可被继承；
最终面板已用合成数据通过浏览器复查。完整自动接续，以及面板在真实客户端下的使用，仍待验收。
云端任务不在范围。历史正文始终作为数据，经目标工具读取；不会拼到 hook 的高优先级通知中。

## 本机 MCP 与插件包

`agent-context-hub --store <store> mcp` 使用已启动服务，每次调用重读实例凭据。
可用工具为 `status / list_sessions / read_session / search / read / pack / verify /
verify_pack / sync / offer_page / read_delivery / ack`。没有代替面板确认的工具。
`list_sessions` 只列已选择来源，发现新来源仍需显式使用归档入口。

`inventory` CLI／`POST /v1/inventory/refresh` 是单独的显式元数据核查：读取 Codex 本机
项目清单及名称索引、Claude Code 本机会话元数据，生成短期门控清单，不归档聊天或开启 hook。

清单内容：
- 按端记录读取范围（`coverage`）：读全该端，或只读配置的身份。
- 逐条记录名称、项目和身份能否核验。
- 无法核验原生映射的记录单列在 `unverified_members`，不伪造原生 ID。

读取规则：读取期间文件有变化时只补读一次，与首次读取共用约 1 秒的扫描预算；超时则保持未知。

`complete` 只是整份清单的诊断，不再一票否决：
- 已证明无关的会话不受影响，包括：名称已知且不同、明确未命名、项目已知且不匹配、不在启用范围、
  用户已明确拒绝的具体组合。
- 只有当前或相关会话无法核验、所需范围没有读全，或同名候选有歧义时，才阻断。

另外：未找到资料不等于没有项目，读不出的名称也不等于未命名。清单的有效期不能由服务心跳延长，
服务重启后必须重读。清单不替代当前会话的身份／名称／所选目录核验。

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
空数组表示整个指定项目范围，需要读全该端的客户端元数据（见上文清单说明）。
它不表示没有会话，也不会只凭同目录推断客户端归属。

同时配置已审阅的 `source_roots` 和 `client_metadata`。元数据只用于目录、标题和身份；
无关会话不会因此归档。只有唯一同名候选、已有配对或明确选择来源才进入归档流程。
以下情况阻断：
- 与当前会话相关的会话无法核验：`candidate_unverified`；
- 所需范围没有读全：`codex_inventory_unavailable`／`claude_inventory_unavailable`、`inventory_timeout`；
- 多个同名对象：`client_project_ambiguous`；
- 身份冲突。

面板可查看该次诊断。首次配对确认在同一位置重新核验，不论身份证明来自 hook 还是显式采集。
项目配置与真正加载位置需要核对；现有会话不一定会采用后来选择的文件夹。
`client_metadata.claude_desktop_ids` 是只读取部分 Claude 桌面任务的测试名单。配置它时，
不能再配置 `identities` 为空的原生范围（任一端），Claude 范围列出的桌面 ID 也必须都在名单内，
否则配置加载失败：部分名单无法证明全量清单。

原生入口将事件身份与当前客户端记录交叉核对；Claude 的两个变量为
`CLAUDE_CODE_HOST_SESSION_ID` 与 `CLAUDE_CODE_SESSION_ID`。
观察有效期为 5 分钟，服务重启后旧观察不能授权新操作。
只有接收端需要当次新鲜观察；另一端的已确认桌面映射仍须经当前元数据核验。
首次配对、目录差异、容量选择、独立工作顺序和实例迁移仍由用户在面板确认。

按项目启用时，能核验属于其他项目或无项目、且与任何未拒绝配对都无关的会话返回
`outside_scope`：不归档、不拦截，也不要求其日志位于允许的归档根下。已配对成员换了项目仍暂停。
缺少 Claude 桌面变量的入口，先排除已绑定的原生 ID，再核对各配对桌面任务的当前日志映射，
都无关时才放行；已配对、身份冲突、元数据读不到或无法排除日志实例变化时仍拦截。
离线分支另需新鲜、未在处理中且属于同一 store 的绑定索引。
配对请求中明确选择「不配对」（pairing choice=reject）才排除该候选；关闭面板不写选择，
下次新的提交会再次提示，同一事件的网络重试不重复打开面板。
自动打开面板的请求在同一服务实例中最多每 30 秒一次；被限频时仍提示、拦截并保存原话，
不当作确认或取消。这不检测浏览器页面是否仍打开，客户端或浏览器是否复用已有页面也未验证。
对端有未完成的批次时返回 `peer_delivery_pending`，与本端的 `delivery_unknown` 分开。
库里有缺少桌面身份的旧配对时，未配对的 Claude 会话可能因 `legacy_pair_unresolved` 被拦，见下文“旧配对与重新配对”。

正常 UserPromptSubmit 只携带元数据到服务。无待收内容时不输出通知；已批准范围的
固定批次只返回短通知，指引模型调用 `offer_page`、精确原生读取和 `ack`。
正文不是 hook 高优先级指令，历史中的请求不被重新执行。
未知批次不自动重读，更新身份凭据也不重置正文或接收区间。
业务提示始终由用户提交，本工具不调用客户端发送接口。

入口读取上限为 1 MiB，HTTP 等待每段最多 1.5 秒，离线元数据核查最多等待 0.5 秒；
无法证明无关时阻断。草稿写入成功才显示已保存，并写明保留 30 天；超出边界或写入失败时明确提示保留输入。
这些是本工具的等待限制，不是对真实宿主崩溃／超时行为的保证。
原生自动往返、真实客户端重启、桌面记录 cwd 随 cd 的变化仍未验收。

## 控制记录与业务历史

管理接口经 CLI/MCP 返回 `_ach_control` 标记，同时保存一张控制票据。票据格式 2 只存操作、
规范化参数与结果的 SHA-256 摘要（规范化方式与原来的完全一致比较相同），以及 CLI 各命令写法的摘要，
不再保存结果正文；匹配比较摘要。
识别需要原生调用 ID、调用与结果顺序及服务记录完全相符；不能靠标记字样或模型自述。
已覆盖状态、配对列表／候选、已选来源、补采、归档选择、配对提案、sync、offer_page 和 ack。
MCP 限本插件的工具名称；Shell 限单条规范命令，未知包装、组合命令或截断保持原样。
用户请求不因出现本工具名称而被排除。原始归档不会删除控制记录；
同步投影给出 `verified_bridge_control` 排除原因。

`read_session`、`read`、`search`、`read_delivery` 的票据另存核验所需的最小指针（快照、序号与哈希，
或批次、分块与目标会话），缺失、畸形与合法的空结果分开记录。票据不按时间删除：删了以后，
已排除的控制记录会在补齐完整历史、迁移或重新配对时被当作普通内容同步。
可核验的读取副本不回流对端：归档读取须对应本配对当前或已确认迁移来源的固定记录锚点；
批次读取须属于本配对，且读取任务就是该批次的目标身份与源代次。只排除这样的工具结果，
排除原因为 `verified_read_copy`；工具调用、用户请求和助手的新解释都保留。
副本来源证据另行保存，不产生原生回执或接收区间。已识别为读取、但无法核验的结果保留，
并给出 `unverified_read_copy_retained` 提示。插件安装后的实际工具名称尚未核实，
有限名称和标准命令之外的包装不保证能被识别。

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
旧实例有已确认的历史范围时，还须提交 `history_choice`：`replay` 让新日志重新接收，
`carry_confirmed` 表示用户逐次选择沿用旧实例已确认的范围；未提交时返回 `history_confirmation`。
预览 5 分钟过期，任一快照、身份或配对版本变化均拒绝旧选择。

提案摘要包含 `eligible_history`、`eligible_history_bytes`、`history_choice`、
`carried_history_is_new_receipt`（恒为 false）、`can_adopt`、`difference_count`、
`difference_preview`（默认前 20 项）、`next_difference_start` 和 `blocked_reason`。
旧格式预览的 `blocked_reason` 为 `stale_decision`，须重新生成；有继承差异时为 `inheritance_unresolved`。
`GET /v1/sync/recoveries/<id>/differences?start=0&limit=20` 分页返回冻结的差异，
`limit` 最大 100；原文经已有的归档读取指针查看，不内嵌在迁移列表中。

继承映射要求唯一原生记录 ID 与原始字节、所属会话和内容部件完全一致；无记录 ID 的
继承内容只在整个原前缀和会话 ID 链都能校验时映射。不按正文相似度去重，也不按旧时间跳过。
同一原生记录 ID 的内容发生变化时，预览列出新旧原文指针、变动及增删字段与身份歧义标志；
此时 `can_adopt` 为 false，`adopt_log` 返回 `inheritance_unresolved`，选择沿用也不能绕过。
已观察到的 Claude 重启后重录形态目前只能预览差异、不能采用，其对应规则尚未商定。
新实例沿用原配对起点，并另外保存新的活动边界；旧日志尾部和新工作均保留。
旧未决批次保留正文与范围并标为 superseded，旧回执不抵扣新目标的接收量。
选择沿用时，范围保存为成员的 `carried_known`／`carried_from`，不写入新实例的已接收集合，
不生成原生回执，也不改动旧批次；因此不会整批重投，`confirmed_through` 不因沿用推进。
取消保持暂停，缺少明确映射或格式不支持时不能自动采用新日志。

`drafts` 离线列出被拦草稿及其到期时间，`draft <id>` 取回原话，不自动重发；保留期限见下文“保留期限”。
`pause --project <已配置项目>` 在服务离线时也能暂停该项目的规范化门控；
`resume --project <同一项目>` 恢复检查。两者不修改历史接收状态。
无项目或只想停用一条原生入口时，用 `pause --scope <id>`／`resume --scope <id>`。
此离线开关只影响本工具，不能停用第三方 hook；真实客户端入口仍须验证解除步骤。
显式指定 `--store` 时，`pause`、`resume`、`drafts`、`draft` 不解析客户端配置；
已暂停的 `native-hook`、`hook` 入口即使配置损坏也安静退出。未暂停的入口和服务仍严格校验配置；
恢复暂停不会修复配置，也不会提交原话。

## 旧配对与重新配对

旧配对指未拒绝、Claude 端没有桌面身份的配对或提案：`claude_desktop_id` 为空，Claude 端的项目归属也没有
桌面 ID。它们来自升级前的数据，或显式 link 时 Claude 端元数据读不出而生成的提案。已确认的旧配对已不能同步；
没有桌面身份，就无法排除某个新会话正是它的 Claude 任务重启后换出的新日志。

守卫与关联：
- 服务只凭客户端桌面记录确定旧配对的桌面任务：某条记录的当前日志 ID 与旧日志 ID 完全相同，而且经可核验的
  完整枚举确认唯一（按身份名单读取的部分清单不算）。结果单独保存为守卫关联，只用来缩小拦截范围；
  不写回配对、不补项目归属、不恢复同步。读不全、重复或有冲突时保持未确定。
- 没有关联时，所有未配对的 Claude 会话都被拦下（`impact=all_unbound_claude`）；有关联时，只拦旧配对自己的
  两个会话，以及同一桌面任务换出的新日志（`members_only`）。不按名称、目录、时间或内容相似度推断。
- 真正未确认过的提案不触发全局拦截，只在会话属于它时提示待决定；记录里有过决定、批次或回执的提案按已绑定处理。
- 被拦时原因码为 `legacy_pair_unresolved`，hook 结果附 `legacy_check_id`、前 16 个 `legacy_pair_ids`
  与 `legacy_total`；完整名单分页读取 `GET /v1/legacy/checks/<id>`。服务离线时，拦截提示只列前 16 个编号。
- `POST /v1/legacy/refresh` 按当前客户端记录重新核验关联，返回 `sync_authorized: false`。
  保存关联期间清单有更新时，这次关联作废，原因仍记为 `legacy_association_conflict`。

解除：
- `POST /v1/legacy/pairs/<id>/retire` 只接受面板会话（同源与 CSRF），提交列表所示的 `revision` 与
  `guard_revision`；同一决定重试返回原结果，版本过期为 `stale_decision`。CLI／MCP 凭据不能解除。
- 只用于已确认的旧配对；纯提案仍走提案确认或“不配对”。解除后状态为 `retired`，不同于“不配对”
  （`rejected`）：不算用户排除的组合，同样的两端之后可以重新配对。
- 范围、顺序、批次原文、已确认回执和副本证据都保留；未完成的批次转为 `cancelled`
  （`legacy_pair_retired`），不伪造迁移关系或回执。已发出的通知、客户端已读到的正文和本机已生成的交付文件
  无法撤回；解除只保证不再产生新投递，也不再推进接收。已解除行仍带关联字段，但不代表任何同步权限。
- 最后同步时间没有可靠记录，列表返回 `last_sync_at: null`、`last_sync_time_status: not_recorded`。

重新配对：
- 只要当前提案与已解除的配对有关（有前驱、后继被旧副本阻断，或共享成员），面板就不预选任何范围，
  也不显示系统建议，必须由用户选择；即使另一端是全新的空会话也一样。普通首次配对仍按首次配对建议规则处理。
  `GET /v1/legacy/successors/<id>` 固定给出两条说明：选“从现在开始”不会补上旧配对最后一次同步之后的内容，
  补齐完整历史可能重复已同步过的内容。
- 两端身份、来源、代次与旧锚点都一致时，旧配对记为前驱（`predecessor_pair_ids`），其中能核验的读取副本
  继续排除；旧回执仍属于旧配对，不计作新配对收到的内容。
- 旧读取副本无法核验时（MCP 与 CLI 读取都包括），列出位置（只有标识，没有正文或路径），原因为
  `legacy_copy_unresolved`；此时三种范围都不能确认，确认与准备批次都会被拒绝，仍可选择“不配对”。
- 不提供原地升级旧配对。

## 保留期限

- 被拦草稿保留 30 天，按有效的保存时间计算，不设条数上限。新格式只存取回所需的字段（原话、时间、原因、
  端和入口），不再保存完整的 hook 事件；旧格式仍可读取。`drafts` 列出 `expires_at` 与 `retention_status`；
  取回不删除；已清理或不存在时为 `draft_not_found`，与读取失败分开。
- 清理在保存新草稿、执行 `drafts` 和服务启动时分小批进行，有时间与条数预算，不是按时启动的任务，
  所以草稿不会恰好在第 30 天消失。保存时间无效、在未来或时钟回拨时不清理；损坏记录保留并报告。
  保留策略文件 `retention.json` 是固定内容，无效或格式不明时不清理，也不回退到默认值。
  升级后第一次清理就会删除已超过 30 天的旧草稿。
- 身份观察的完整内容保留 7 天，授权在过期满 7 天后删除；每个身份最新的一条观察、仍有效的授权
  和未决迁移计划引用的观察保留。删除观察时留下永久的去重记录，同一事件编号再次上报会被拒绝，不能续期。
  5 分钟时效和服务实例绑定不变。
- 控制票据长期保留，只存摘要与最小指针（见上文）；读取副本证据随配对保留，包括已解除的配对。
- 受控删除或改写前开启 SQLite `secure_delete=ON`；不在 hook 或自动清理中执行 VACUUM，也不删除 WAL／SHM。
  这些不承诺擦除迁移前备份、WAL、文件系统或设备上的残留；迁移前备份仍含当时的全部数据，其保留另行决定。
- 事件日志、`runtime_probes`、`sync_decisions`、迁移计划与别名不在本轮按时清理范围。

## 面板对接

面板静态资源（index.html、app.css、app.js）随包分发，由 FastAPI 提供；纯 HTML／CSS／JavaScript，
没有构建链和外部资源，遵守服务端的 CSP。界面为横版桌面布局，窗口变窄时左侧导航收成图标栏；
分为待处理、配对、来源、原文、服务五页。页面可见时每 5 秒刷新状态、确认请求、配对和未决批次；
同名候选、客户端清单和会话发现只在点击时读取。每项选择都提交页面所示的版本，版本过期时提示并重新读取；
关闭页面不写任何选择。因清单被拦的提交，可以从以下位置打开该次清单诊断：
- “被拦下的提交”；
- 服务页的入口判定；
- 来源页的“最近的入口诊断”。

诊断列出读不出的会话及其读不出的字段。最终界面已用合成数据通过浏览器复查，真实客户端下的使用尚未验收。

旧配对的界面：
- 待处理页里，每条未解除的已确认旧配对单独成卡，可两步确认后解除，或重新核验身份。
- 因旧配对被拦的提交，可打开那次判定的完整名单（分页），并在其中解除；名单中的配对全部解除后，标为已处理。
- 配对页列出未解除的旧配对和旧提案。面板按配对列表认出缺桌面身份的配对，必要时往后翻页读取详情；
  读不到详情的仍按旧配对显示，不当作可同步的配对，但在读到之前不能解除。
- 重新配对时不预选范围；旧副本无法核验时，列出位置并禁止确认。

界面把归档快照称为“本机已保存”：它是本工具在本机保存的日志快照，不表示对方已收到，
也不移动或改动原客户端里的对话。配对页的“已具备”对应 confirmed_through，包含该端原有内容和
经原生回执核验送达的内容，不是本次收到的段数；迁移沿用的进度单独列出。

首次配对的建议用 `GET /v1/sync/pairs/<id>/recommendation?revision=<所示配对版本>` 只读获取，返回
`suggested_choice`、`reason`、两端的 `snapshot / ordinary_parts / last_record_at / blockers`，以及
`requires_confirmation=true`、`timestamp_is_sync_boundary=false`。规则只看提案冻结的快照：
两端都没有普通内容时建议 `from_boundaries`；一端为空时建议补齐到该端；两端都有普通内容时不给建议
（`both_histories_present`）；归属不可用或历史有阻断时也不给建议。`last_record_at` 统一为 UTC，
只供显示，不参与建议，也不作同步边界。配对已决或版本变化时返回 `stale_decision`。
读取建议不建立配对、批次或回执。面板直接确认时，按建议提交明确的 choice 和原版本；手选覆盖建议；
同名项目目录不同时仍须勾选核对。

最终界面接入以下接口：

| 需求 | 接口与字段 |
| --- | --- |
| 当前服务与实际 store | `GET /v1/status`：store_id、store_directory、generation、capabilities |
| 已选来源／补采 | `GET /v1/archive/selected`、`POST /v1/archive/refresh` |
| 发现并选择来源 | `GET /v1/archive/sessions?roots=...`；最近一次结果的 source_key 可调用 `POST /v1/archive/select-key`，有效期最多 5 分钟 |
| 客户端清单 | `POST /v1/inventory/refresh`：coverage、unverified_members、inventory_version、observed_at／expires_at；complete 为 false 不等于当前会话被拦 |
| 清单诊断 | `GET /v1/inventory/diagnostics`、`GET /v1/inventory/diagnostics/<id>`：本次服务内最近的有限诊断（最多 64 份，每份最多 100 个问题项，超出时注明截断）；不含工作目录、来源路径、正文或原始错误 |
| 原文目录、页与缺口 | 现有 archive browse/read/gaps/branches/dependencies/verify |
| 同名候选与未知来源 | `GET /v1/sync/candidates`：candidates、sources、warnings |
| 首次配对建议 | `GET /v1/sync/pairs/<id>/recommendation?revision=...`（见上文） |
| 归属与路径展示 | client_project.directory 用于规范比较；display_directory 用于显示原样大小写 |
| 配对、容量和接收区间 | 现有 sync pairs/requests/delivery；选择仍校验显示版本 |
| 用户沿用的历史 | 配对成员的 continuation_through（含沿用决定的逻辑进度，不是原生接收量）、carried_history_parts、carried_history_recovery、carried_history_is_new_receipt=false；confirmed_through 不含沿用 |
| 批次提示 | 批次摘要的 warnings 与固定 warning_messages |
| 独立工作恢复 | order-preview、order-decision；关闭／取消不作选择 |
| 日志实例迁移 | recovery、recoveries、recovery decision（含 history_choice）、differences 分页；列出旧未决批次、可沿用范围、继承差异与 blocked_reason |
| 旧配对列表 | `GET /v1/legacy/pairs?start=&limit=`（limit 1–100，默认 20）：缺桌面身份的配对与已解除的历史；每行含 revision、guard_revision、state、recorded_title、members（端与会话 ID，不含路径或正文）、association_status、desktop_id、impact、pristine_proposal、can_retire、last_sync_at（恒为 null）、retirement |
| 解除旧配对 | `POST /v1/legacy/pairs/<id>/retire`：只限面板会话，提交 revision 与 guard_revision；`POST /v1/legacy/refresh` 重新核验关联，不授予同步 |
| 旧配对拦截 | 被拦判定附 legacy_check_id、legacy_pair_ids（前 16 个）、legacy_total；`GET /v1/legacy/checks/<id>` 分页返回那次的名单，行内为当前状态；每个入口只保留最近一次，最多 64 份，过期为 404 |
| 重新配对的旧副本 | `GET /v1/legacy/successors/<id>`：predecessor_pair_ids、blocked_reason、问题位置（端、来源键、快照、记录位置）、range_warnings、new_receipts_from_predecessors=false；配对摘要另含 predecessor_pair_ids、successor_blocked、successor_issue_count、successor_blocked_reason、retirement |
| 新提示码 | history_confirmation、inheritance_unresolved、peer_delivery_pending、unverified_read_copy_retained；清单相关：candidate_unverified、codex_inventory_unavailable、claude_inventory_unavailable、inventory_timeout、index_scope_changed、title_unknown；旧配对与草稿：legacy_pair_unresolved、legacy_pair_retired、legacy_copy_unresolved、draft_not_found；批次状态新增 cancelled |
| 原生触发诊断 | status.native_last_results：本次服务内各范围最后的判定，不代表正文回执；被拦判定附 subject_revision（产生该判定时所用的批次或配对版本），只供界面判断是否已处理，不是授权或回执；因清单被拦时附 inventory_check_id，可打开该次诊断；因旧配对被拦时附 legacy_check_id |
| 原文检索 | search |

`pack`、`pack/verify` 供 CLI／MCP 使用，尚未接入面板。

凭 session cookie 发出的所有非 GET／HEAD／OPTIONS 请求，都要求同源 Origin 与 `X-ACH-CSRF`，
包括只读形式的 POST；CLI／MCP 使用 `X-ACH-Token`，不受影响；用户确认端点仍只接受面板会话。
服务端只返回安全错误码与固定提示，
不将异常对象、未定性客户端字段或原文拼入错误消息。动态历史与名称必须按文本呈现。
P2 元数据响应省略工作目录和来源文件路径；显式 `read` 的原始字节保持完整，不做打码改写。
No folder 的账号／组织临时路径不进入常规列表。

普通新配对格式为 5，经迁移的配对为格式 7（格式 6 为此前的迁移版本），带解除或前驱信息的配对为格式 8；
新批次格式为 4，被迁移替代的批次至少为格式 3，随旧配对解除而作废（cancelled）的批次为格式 5；
迁移预览格式为 3，旧预览须重新生成后才能采用。
数据库版本为 8：新增守卫关联、观察去重记录与清理记录，并把控制票据改写为格式 2；先备份，再在一个事务中迁移，
遇到损坏的票据整体回滚。门控索引在启用原生范围时为格式 4：在格式 3 的分层清单事实之外携带旧配对守卫事实，
绑定启用范围与守卫相关的配置，配置变化后不沿用；未启用原生范围时为格式 2。旧格式 1–3 仍可读，
缺少新证据时保守阻断。草稿格式为 2（格式 1 仍可读），保留策略文件格式为 1。
旧程序不保证能打开新的数据库、配对或批次，不应降级读写。归档解析策略仍为 5，原生正文回执规则不变；
控制分类与读取副本都不提供接收信用。
