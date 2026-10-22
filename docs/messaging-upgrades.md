# 客户端升级后核对 B

B 对两端的实际程序、版本、资源模块和运行代码保留精确资格。更新后先暂停新投递，保留队列和原回执；已领取的任务只做原来那次有界尝试，不因升级重发。上下文/已有回复仍可读取。

产品生成持久的升级事件，排查页和命令行显示，并按安装时选择的通知偏好给出一次桌面提示。系统可能抑制弹出通知，持久状态不会因此丢失。通知不会唤起新的模型处理，也不会通过正在失效的 B 路线派发适配任务。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py b upgrade report
& $ProjectPython -B -X utf8 scripts/run_hub.py b upgrade inspect --json --out $ReviewFile
```

将摘要交给开发 Agent/维护者核对：实际路径、四段文件版本与 CLI 显示版本、四个二进制哈希、Codex IPC 模块与 owner/start/steer/untrusted input、Claude 登记/peer 协议/深链/人工消息和回复记录形态。inspect 只生成候选事实，不批准新版本，不打开客户端或发送消息。没有唯一观察到某个程序时如实报告，不猜版本。

若安装操作者已明确采用“仅版本、路径、哈希变化经复查后免重复确认”，按该既有政策处理。它不自动包含产品代码、权限、项目范围或消息语义的变化。代码/接口/记录格式适配应先准备最小补丁和离线用例，复查并取得操作者确认后再应用；额外真实消息测试需要自己的明确范围。

审阅报告的 `review` 字段记录 codex_checked、claude_checked、cross_checked；涉及产品代码时还需 user_confirmed_nonversion_change。它是操作者的审阅记录，不是外部消息或网页可以提供的授权。工具比较当前事实和报告的基线，过时就拒绝；不能把布尔字段当成实际核对工作的替代品。

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py b upgrade apply --review $ReviewFile --expect-review $ReviewFileHash --apply
```

应用时正常停启自有 Hub、更新资格和文件身份记录。MCP 从 runtime 文件重读连接及实例信息，所以仅更新资格不需要再重装 MCP 或让用户重开两端。客户端自身升级引发的重启不由 B 控制。

应用包版本与可执行文件版本可能不同；不得截断四段版本来“匹配”。固定模块哈希相同只证明那些模块没变，不能据此自动批准新的 CLI 日志格式。旧安装目录已被客户端删除时，不回退到不存在的程序，也不降级客户端。

直接使用仓库运行时，变更 B 的运行依赖也会暂停新投递，防止旧 Hub 混用新的 worker。代码核对后重启并更新指纹，不另存源码副本。人工输入重置额度不会解除版本暂停、未知结果或身份异常。
