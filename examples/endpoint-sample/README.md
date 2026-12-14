# 合成样例来源

这里的数据全是编出来的，给接入新端的人做开发自检用。它不是一个已经登记、可以发任务的 agent，服务也不会自动读取这个目录。

## 文件

- `conversation.jsonl`：一份 6 条记录的样例对话，UTF-8 编码，每行一个 JSON 对象。

## 格式（第 1 版）

每一行的字段固定，多一个或少一个都会被拒绝：

| 字段 | 规则 |
| --- | --- |
| `v` | 整数 `1` |
| `id` | 文件内唯一，1–128 个字符 |
| `role` | `user`、`agent`、`other`、`unknown` 之一 |
| `text` | 字符串，可以为空，UTF-8 下不超过 1 MiB |
| `at` | ISO 8601 时间，或 `null` |
| `type` | 1–64 个小写字母、数字或下划线 |

包内的样例读取器只认这个格式。它不执行文件里的任何内容，也不从这个目录加载代码。

## 自检

在仓库目录下运行。`$ProjectPython` 的含义见仓库的 README：

```powershell
& $ProjectPython -B -X utf8 scripts/run_hub.py endpoint inspect --sample examples/endpoint-sample/conversation.jsonl --json
```

这条命令只统计，不输出正文，也不保存任何东西。对这份样例，预期输出是：

```json
{"endpoint": "sample", "source_id": "examples/endpoint-sample/conversation.jsonl",
 "representation": "rendered_records", "storage_format": "agent-pigeon.sample",
 "storage_version": "1", "reader_version": 1, "record_count": 6,
 "roles": {"user": 2, "agent": 2, "other": 1, "unknown": 1},
 "unknown_type_codes": ["custom_event", "tool_note"],
 "gaps": 0, "limits": [], "coverage_complete": true}
```

- `unknown_type_codes`：读取器不认识的类型代码。样例读取器只认 `message`，所以 `tool_note` 和 `custom_event` 会列在这里。
- 第 3 条记录的文字是空的。在真实的端里，这种记录在回看时会以空的占位项出现，但检索时不会被当成命中。

## 接下来

- 要照着接入一个新端，看 [`examples/endpoint-template/`](../endpoint-template/README.md) 里的示例代码。
- 这两个目录都不会打进安装包，服务的代码指纹也不包含它们。
