# Codex 原聊天自动收件

候选已接进 Hub 的正常调度。Claude 使用已有的 `dispatch_task`，Hub 按原请求签发一次许可，桌面聊天持有者通过原连接把消息交进该聊天。空闲时开始一轮，忙时可插入正在执行的普通轮次。真实来源保留在 Agent 工具输出中，普通回复由观察器随原回执归集，发送者用 `read_reply` 读取。

Windows Codex `26.1120.6357.0` 自带的 CLI 已在隔离聊天中验证这条路径。实际使用还需要可信桌面宿主加载接收模块。官方插件文档说明了 skills、MCP 和工具自定义界面，目前没有查到可让第三方在官方 Windows 原聊天窗口加载这种宿主代码的公开接口。[插件说明](https://learn.chatgpt.com/docs/plugins) · [App Server](https://learn.chatgpt.com/docs/app-server)

## 和旧接口的对应关系

旧实现使用 Windows 桌面窗口间的本机 IPC。`thread-owner-discovery` 找到持有聊天的窗口，`thread-follower-start-turn` 和 `thread-follower-steer-turn` 分别处理空闲和忙时投递。新接收端延续同一分工。由真实聊天持有者主动登记，Hub 把许可定向交给该登记，Codex Core 在提交当时选择开始或插入。原来的桌面连接继续处理账号和审批。[原宿主协议](../../src/agent_context_hub/adapters/codex_host_protocol.py)

## 交付文件

[完整产品补丁](hub-product.patch)基于 `9ffa9b7038e3a41c62b823b2cb5c90a73fb954e7`。补丁覆盖 Hub 程序入口、可选配置、资格、调度、原回复观察、诊断接口、打包清单与宿主源文件。该版本已包含上一阶段的观察器修改。

在独立的干净检出中验证补丁时，用[换行设置](product.gitattributes)的绝对路径作为该次 Git 命令的 `core.attributesFile`。各文件可以复现测试过的字节。应用到该检出后，`docs/codex-owner.md` 给出完整配置结构和宿主接入条件。wheel 和源码包都带有 `agent_context_hub/host_assets/codex-owner/` 下的桌面模块和气泡组件。

这里也提供[桌面收件模块](desktop.mjs)、[纯文本气泡](bubble.mjs)、[气泡样式](bubble.css)及[Hub 通道源码](hub.py)。实际服务通过正常组装入口挂接调度器并管理监听器的启动和关闭。

## 登记和许可

桌面聊天管理器在真实聊天完成挂接时调用 `attachDesktopChat`。它提供该聊天的持有对象、已核实的用户和工作区身份、原 App Server 连接及撤销信号。退出登录、换号、解除挂接、替换连接时撤销旧登记。Hub 监听器重启后，仍持有原聊天的宿主会自动重新登记。重新登记只恢复传输连接。

`agent-pigeon.owner/2` 使用本机双向 TLS。配置省略 `codex_owner` 时不启动监听器。配置启用时，Hub 核对批准的逐聊天证书指纹、账号与聊天，同时通过 Windows 确认套接字所属进程、用户、进程创建时间、已核实的发行者与桌面资源。接纳时和实际写入前都要有对应的运行资格。一次性许可绑定内容和本次登记，有效期为三秒，桌面也在原生提交前检查时效。

新路径仅接管登记范围内新建的 Claude → Codex 主动 `insert` 请求。任务详情的 `delivery_route` 标识所选通道，会话详情的 `owner_receiver` 报告该聊天的实际登记。旧任务、显式排队和回复就绪提示沿用其原路径。没有连接时，新任务保留原请求号等待，尚未签发许可。结果不明的旧前序仍按原规则处理。

## 验证范围

测试通过正常的 MCP HTTP 处理入口、后台调度、SQLite 许可、Windows 连接拥有者核验、捆绑 App Server 和原生日志观察器执行。两个合成请求均读到完整回复。测试中的 Claude 发件身份、桌面持有组件和模型均为隔离夹具，正式发行者检查单独验证会拒绝夹具程序。已核对监听器重连、丢失登记、来源不符、资源或配置变化、过期许可与重复请求。真实官方窗口的挂接、视觉呈现和账号切换仍需在获支持的宿主入口中验证。
