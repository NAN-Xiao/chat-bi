# 星通数智 MCP Server

## 工具与调用顺序

| 工具 | 输入与行为 |
| --- | --- |
| `list_datasources` | 只返回本人已加入项目的 `id` 和基本信息。个人 MCP 还返回所属空间的 `workspace_name`、`workspace_id`，跨空间统一分页 |
| `list_chats` | 传入 `datasource_id`，按最新优先列出本人的会话。项目对应多个可用空间时还需传入 `workspace_id` |
| `start_chat` | 传入 `datasource_id`，创建并保存会话，返回 `chat_id`。项目对应多个可用空间时还需传入 `workspace_id` |
| `ask_question` | 传入 `chat_id`、`question` 和可选的 `data_skill_id`，提交问数并返回 `record_id`。查询到数据后停止，不额外生成图表 |
| `get_chat_history` | 传入 `chat_id`，查看问题、记录 ID 和完成状态 |
| `get_result` | 传入 `chat_id` 和 `record_id`。若状态为 `pending` 或 `running`，稍后用相同参数重查。成功后读取 `answer`、`fields` 和 `items` |

列表和结果支持 `offset`（从 0 开始）与 `limit`（1 至 100）。用 `next_offset` 翻页，值为 null 表示结束。`total` 只统计当前可返回的数据行，`source_limit` 提示后端保存结果时的截断上限。

问数会写入会话并消耗额度。提交超时后先查历史，避免重复提交。遇到 401 请更新凭据，遇到 403 请检查工作空间及项目权限。服务只接收业务参数，工具结果会传给当前 MCP 客户端，请按数据授权范围使用。

## 项目权限与升级

[个人 MCP](elex_workbench_login.md#在个人-mcp-中使用数智-api-密钥) 使用一把有效的数智 Secret Key 即可访问本人有权限的各工作空间。项目只对应一个可用空间时可省略空间编号。若同一项目跨空间共享，使用项目列表返回的公开编号选择空间。追问、历史和结果读取始终使用会话创建时的空间。工作台短期票据和独立客户端仍使用原有空间，不传 `workspace_id`。

智数项目查看者和编辑者均可通过 MCP 问数。仅有工作空间成员或管理员身份时，请先让项目管理员将本人加入该项目。移除项目成员后，旧会话和结果也不能再从 MCP 读取。网页权限保持不变。

工作台和独立 MCP 服务共用工具实现。升级时同步更新 BI API、Worker 和独立 MCP 进程。新版工具使用 API 根地址下的 `/project-mcp/` 业务接口，缺少新接口时请求失败，不回退到网页接口。工作台登记的 MCP 地址仍为 `/api/v1/mcp`。
