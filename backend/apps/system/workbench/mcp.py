"""Elex AI 对话入口。仅使用工作台核验的身份与已存在的 BI 账号关联。"""

import logging
from contextlib import asynccontextmanager
from functools import partial
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from apps.mcp.server import client_factory, create_server
from apps.system.models.user import UserModel
from common.core.config import settings
from common.core.db import engine

from .api import binding, binding_key, feishu_account, normalized_email, workbench_account
from .session import issue_session, revoke_session
from .workbench_mcp import McpAuth
from .workbench_sdk import Workbench
from .workbench_web import user_subject


def existing_user(subject: str) -> int:
    # MCP 令牌只证明工作台用户 ID，不能用它注册账号、按邮箱绑定或映射管理员。
    with Session(engine) as db:
        linked = binding(db, subject)
        if not linked or subject == settings.WORKBENCH_ADMIN_SUBJECT:
            raise ToolError("请先从 Elex AI 打开星通智数网页，用普通成员账号完成登录。")
        if linked.platform_uid == subject + ":sso":
            return workbench_account(db, {"subject": subject}, linked)
        user = db.get(UserModel, linked.uid)
        email = normalized_email(user.email) if user else ""
        candidate = feishu_account(db, email) if email else None
        if (
            not candidate
            or candidate[0].id != linked.uid
            or linked.platform_uid != binding_key(subject, candidate[1])
        ):
            raise ToolError("星通智数账号关联已变更，请重新从工作台登录并核对账号。")
        return int(linked.uid)


@asynccontextmanager
async def business_client(app: ASGIApp, subject: str):
    # 重新进入原有 API 的认证、租户与资源权限中间件，外部请求头不透传。
    try:
        uid = await run_in_threadpool(existing_user, subject)
        token = await issue_session(uid, max_age=60)
    except HTTPException:
        raise ToolError("星通智数账号不可用，请核对账号关联和权限。") from None
    except (RedisError, SQLAlchemyError):
        raise ToolError("暂时无法验证星通智数账号，请稍后重试。") from None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://127.0.0.1" + settings.API_V1_STR,
            headers={settings.TOKEN_KEY: "Bearer " + token, "Accept-Language": "zh-CN"},
            trust_env=False,
        ) as client:
            yield client
    finally:
        try:
            await revoke_session(token)
        except RedisError:
            # 业务请求可能已成功，不提示调用者重复提交。短期会话仍会自动到期。
            logging.getLogger(__name__).warning("MCP 临时会话未能立即撤销，将在 60 秒内过期")


class WorkbenchMCP:
    def __init__(self, app: ASGIApp, config: Workbench):
        self.app = app
        self.auth = McpAuth(config.app, config.origin, config.secret)
        resource = urlsplit(config.app.mcp_url)
        self.path = resource.path
        allowed_hosts = [resource.netloc]
        if resource.port is not None:
            # 现有 API 代理使用 $host，去掉外部端口。保留 IPv6 方括号，Origin 和令牌仍匹配完整地址。
            allowed_hosts.append(resource.netloc.rsplit(":", 1)[0])
        self.server = create_server(
            stateless_http=True,
            json_response=True,
            streamable_http_path=self.path,
            transport_security=TransportSecuritySettings(
                allowed_hosts=allowed_hosts,
                allowed_origins=[f"{resource.scheme}://{resource.netloc}"],
            ),
        )
        self.http = self.server.streamable_http_app()
        self.protected = self.auth.protect(self.dispatch)

    async def dispatch(self, scope: Scope, receive: Receive, send: Send):
        identity = scope["state"]["workbench"]
        try:
            subject = user_subject(self.auth.origin, self.auth.app.app_id, identity)
        except PermissionError:
            return await Response(status_code=403)(scope, receive, send)
        projects = Headers(scope=scope).getlist("x-elex-project-id")
        if projects and projects != [identity.get("project_id")]:
            return await Response(status_code=403)(scope, receive, send)
        context = client_factory.set(partial(business_client, self.app, subject))
        try:
            await self.http(scope, receive, send)
        finally:
            client_factory.reset(context)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            async with self.server.session_manager.run():
                return await self.app(scope, receive, send)
        if scope["type"] in ("http", "websocket") and scope["path"] == self.path:
            return await self.protected(scope, receive, send)
        return await self.app(scope, receive, send)
