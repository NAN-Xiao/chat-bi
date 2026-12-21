# 星通数智接入 Elex AI

工作台应用「星通智数」的 App ID 为 `cli_6ad96992b88a533fa1d78d2175b141bf`。初次接入的专属 SDK 来自已发布版本 1.0.0。网页登录和对话 MCP 使用同一个应用。工作台项目与 BI 工作空间相互独立，切换工作台项目不会改变 BI 权限。

## 使用

1. 在 Elex AI 的「发现 → 应用中心」打开星通智数。内网独立窗口入口为 `http://10.1.5.28/api/v1/auth/workbench`。
2. 登录 Elex AI 后，每次打开应用均通过工作台身份进入 BI。直接访问 BI 登录页时选择「通过 Elex AI 登录」。首登、重开、退出后再次进入及 BI 会话失效后重登均不发起 BI 的飞书授权。Elex AI 自身会话失效时需要重新登录工作台。
3. 已有普通飞书账号的用户进入原账号，保留原来的工作空间、角色和看板。找不到对应账号的工作台新用户以普通成员进入示例工作空间。身份冲突时停止登录，由管理员核实。
4. 退出 BI 只撤销当前 BI 会话。只要 Elex AI 仍处于登录状态，从应用中心再次打开即可登录。

## 在 Elex AI 项目对话中问数

1. 在「发现 → 第三方应用」添加「星通智数」并启用 MCP。先打开一次应用网页，完成普通成员账号关联。使用对话工具需要当前项目的 `chat.tools` 权限。
2. 在「修仙」等项目的新对话中发送「用星通智数列出我能访问的项目，先不要发起问数」。列表只包含当前智数工作空间内本人已明确加入的项目。工作空间管理员也需加入项目。按返回的数据源名称和 ID 确认查询对象。列出项目不消耗问数额度。
3. 指定数据源并提出问题。工具和分页说明见 [星通数智 MCP](shuzhi_mcp_server.md)。对话不会新建 BI 账号或映射为系统管理员。

### 在个人 MCP 中使用数智 API 密钥

1. 在本人已加入的任一数智工作空间打开个人中心的 API Key 管理，为个人 MCP 单独创建一对密钥。已有有效密钥可以直接使用，无需为每个空间重新创建。
2. 在 Elex AI「设置 → 个人 → 个人 MCP」添加连接。服务 URL 填 `http://bi.elex-tech.com/api/v1/mcp`，认证方式选 Bearer Token，访问令牌只填 **Secret Key** 原值，省略 `Bearer ` 前缀。Access Key、应用 App Secret 和网页登录地址都不能用作该令牌。HTTP 会明文传输长期密钥，仅限可信内网，支持 HTTPS 的部署优先使用 HTTPS。
3. 保存并连接后，应能读取六个工具。调用 `list_datasources` 可跨工作空间查看本人已加入的项目。列表中的 `workspace_name` 和 `workspace_id` 分别是空间名称和公开编号。一个项目对应多个可用空间时，用列表中的 `workspace_id` 指定在哪个空间查看或新建会话。已有会话自动使用原空间的权限和问数额度。

个人连接使用密钥所属数智账号，无需在「发现」启用应用。**已有个人密钥也能跨空间使用，切勿配置到项目或全局共享连接。** 密钥、账号和签发空间的成员资格必须持续有效。要撤销访问，在签发空间停用或删除该密钥。更换时用新 Secret Key 更新个人连接。

服务端逐次核对目标空间的启用状态、本人工作空间成员资格和登录策略。工作空间管理员也只能查询本人已明确加入的项目。普通 API 签名仍受原密钥空间限制，工作台短期票据仍由 SDK 在线核验并使用用户当前空间。更改请求头不能切换个人 MCP 的账号或授权范围。

### 服务地址和验证

- 在 Elex AI「应用接入 → 网页应用」将 MCP 服务地址设为 `http://bi.elex-tech.com/api/v1/mcp` 并发布。桌面端主页和登录回调不变。BI API 从 `backend/apps/system/workbench/application.json` 的 `mcp_url` 读取地址，协议、主机、端口和路径必须与工作台发布记录一致。也支持 HTTPS、IPv4 和 IPv6，例如 `http://10.0.0.1:8080/api/v1/mcp` 或 `http://[fd00::1]:8080/api/v1/mcp`。换址后部署新版 BI API，成员在「发现」重新开启 MCP。应用需获得 `user:id` 权限。
- HTTP 会明文传输短期令牌，仅用于可信内网。工作台回调和工作台根地址仍分别沿用原配置。
- `/api/v1/mcp` 复用现有 `/api/v1/` 转发规则，直接进入 BI API，无需单独配置 Nginx 或启用旧 8001 服务。代理会去掉 Host 中的端口，BI 同时接受登记的完整主机和同一主机的无端口形式。Origin 和令牌资源仍按发布地址校验。
- 两种认证共用下文配置的 BI API 入口。使用工作台票据时，SDK 每次向工作台核验令牌，使用核验返回的用户 ID 查找已有绑定。若请求带项目头，必须与核验返回的项目一致。业务调用使用短期 BI 会话，用完即撤销。此方式无需填写静态密钥，也不读取本机 Codex 配置。
- MCP 每次调用都在原工作空间、会话和数据权限基础上检查智数项目成员关系。移除成员后不能通过 MCP 查看该项目的旧会话、任务状态或结果，也不能继续问数。Worker 在执行新版 MCP 提交的排队任务前再次检查成员关系。网页保留原工作空间默认查看权限。发布时同步更新 BI API 和 Worker。
- 部署后分别向 BI API 和已发布入口发送不含凭据的 `POST /api/v1/mcp`，保留原 Host，预期均返回 401。405 或 HTML 表示需核对网关路由。最后从实际工作台对话列出项目，核对结果与同一 BI 账号一致。

## 身份与权限

工作台必须提供 `user:id`、`user:email`，已配置的超管还需要 `user:profile`。BI 校验授权码、PKCE、浏览器会话、应用 ID 和工作台来源，通过后端取回工作台用户 ID 及该企业已经验证的飞书邮箱。前端不能提交要登录的账号或邮箱。工作台关联存放在 `sys_user_platform` 的来源 9 中。PostgreSQL 事务锁保护首次建号和双向唯一性检查。

- **首次进入的已有飞书用户**。仅在工作台返回的已验证邮箱属于服务端配置的域、与 BI 飞书登录账号及邮箱严格匹配、目标为唯一启用的普通飞书账号且有唯一的飞书 Open ID 时建立关联。绑定记录包含工作台身份摘要和 BI 已保存的 Open ID 摘要。工作台没有传回 BI 飞书应用的 Open ID，首次匹配依赖企业邮箱归属。邮箱回收、人员交接时应先停用原 BI 账号并核对原有权限。不要在无法保证邮箱归属的环境开启首次匹配。
- **已关联飞书用户**。重新核对稳定的工作台用户身份、邮箱、BI 用户 ID 和 Open ID 摘要。身份冲突、重复、账号停用、原标识丢失时停止登录。登录不改写来源 8 的飞书记录，也不按邮箱域添加成员或恢复已移除的工作空间权限。
- **未匹配到 BI 账号的工作台新用户**。使用工作台身份摘要创建来源 10 的独立普通账号，无需飞书登录，不伪造飞书 Open ID。只在建号时设置示例工作空间成员关系。必填邮箱由 `workbench.invalid` 占位，不可投递。之后按该用户 ID 进入同一账号，不自动合并其他账号。
- **指定管理员**需要同时设置 `WORKBENCH_ADMIN_SUBJECT` 和 `WORKBENCH_ADMIN_BI_ID`。前者是受信工作台来源、当前应用和核实后的唯一用户 ID 生成的 SDK 身份摘要，后者是启用的 BI 本地超管 admin 的数据库 ID。登录同时核对工作台返回的 admin 显示名、无飞书邮箱、无其他绑定和目标的系统角色。同名、项目管理身份、用户名包含 admin 均不能授予权限。更换管理员先核实双方 ID，再更新两项配置并重建全部 API 副本。清空两项并重建可撤销该映射，旧管理员单点登录会话不再有效。

## 部署

- 专属包中的 `workbench_sdk.py`、`workbench_web.py`、`application.json` 放在 `backend/apps/system/workbench/`，`workbench.js` 和类型声明放在 `frontend/src/workbench/`。更新时使用同一应用的发布包。现有服务采用 SDK 的 LoginAdapter 接口。
- API 副本共用现有 Redis、键前缀、固定的 BI 签名密钥以及 PostgreSQL。Redis 需要支持 Lua 和 SET KEEPTTL。短期登录凭据加密存储并原子消费。工作台访问令牌及刷新令牌在回调完成后丢弃。BI 登录最长 8 小时，受原有登录时长上限约束。
- 线上 API 通过 Docker `--env-file /home/chat-bi/workbench.env` 读取配置。该文件仅允许 root 读取，使用 `WORKBENCH_ORIGIN=https://works.elex-tech.com`、`WORKBENCH_REDIRECT_URI=http://10.1.5.28/callback` 和由服务端注入的 `WORKBENCH_APP_SECRET`。未配置密钥时不启用此入口。不向 Worker、静态文件、构建参数或版本库分发密钥。
- 在上述文件中配置 `WORKBENCH_FEISHU_DOMAIN=elex-tech.com` 后重建所有 API 副本。留空可关闭新关联，保留已建立的关系。
- Nginx 须将 `/callback` 与 `/api/v1/` 转发给同一组 API，保留 Host、Origin，关闭回调查询串和凭据日志。不要把 `/callback` 转发至 Vue。代理模板变更需应用到实际站点并验证重载结果。
- 当前回调使用内网 HTTP，只适用于可信网络。改用 HTTPS 前先部署可信证书，在工作台登记完整 HTTPS 回调并发布，换用新 SDK 清单，同步调整服务端回调和飞书登录回调。域名与 IP 不共享 Cookie。

## 验收和回退

只核对 MCP 双认证时，在仓库根目录使用后端虚拟环境，将 `PYTHONPATH` 设为 `backend`，运行 `python -m pytest tests/test_personal_mcp.py tests/test_personal_mcp_workspaces.py tests/test_workbench_mcp.py tests/test_mcp_project_membership.py tests/test_apikey_tenant_scope.py backend/tests/test_shuzhi_mcp_server.py`。用例使用隔离账号和模拟的工作台票据核验服务。部署后分别用个人连接和已发布应用读取工具目录、列出项目，不提交问数。

在后端虚拟环境中将 PYTHONPATH 设为 backend，运行 `python -m pytest tests/test_workbench_login.py tests/test_workbench_mcp.py tests/test_feishu_sso.py`。在 frontend 执行 `npm run build`。检查两个副本健康、原登录可用、无会话读取用户资料返回 401、无效回调返回登录错误，最后验证工作台首次进入和再次打开均无 BI 飞书授权，复核原工作空间与退出失效。

本次上线的备份位于服务器 `/home/chat-bi/releases/elex-all-20261216/`，包括 Nginx 配置 `chat-bi.original`、入口 `index.original` 和变更前的账号、权限摘要 `before.json`。旧静态资源保留在原目录。上版 API 容器为 `chat-bi-api-8000-pre-all-20261216`、`chat-bi-api-8002-pre-all-20261216`。回退时逐个切回原容器，恢复入口并检查健康和上游。上版 BI 登录页的独立飞书按钮会发起飞书授权。无需更改飞书账号、工作空间成员或已有绑定。
