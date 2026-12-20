# 星通数智 MCP Server

## 工具与调用顺序

| 工具 | 输入与行为 |
| --- | --- |
| `list_datasources` | 返回可访问项目的 `id` 和基本信息，不返回连接配置 |
| `list_chats` | 传入 `datasource_id`，按最新优先列出本人的会话 |
| `start_chat` | 传入 `datasource_id`，创建并保存会话，返回 `chat_id` |
| `ask_question` | 传入 `chat_id`、`question` 和可选的 `data_skill_id`，提交问数并返回 `record_id`。查询到数据后停止，不额外生成图表 |
| `get_chat_history` | 传入 `chat_id`，查看问题、记录 ID 和完成状态 |
| `get_result` | 传入 `chat_id` 和 `record_id`。若状态为 `pending` 或 `running`，稍后用相同参数重查。成功后读取 `answer`、`fields` 和 `items` |

列表和结果支持 `offset`（从 0 开始）与 `limit`（1 至 100）。用 `next_offset` 翻页，值为 null 表示结束。`total` 只统计当前可返回的数据行，`source_limit` 提示后端保存结果时的截断上限。

问数会写入会话并消耗额度。提交超时后先查历史，避免重复提交。遇到 401 请更新凭据，遇到 403 请检查工作空间及项目权限。服务只接收业务参数，工具结果会传给当前 MCP 客户端，请按数据授权范围使用。
