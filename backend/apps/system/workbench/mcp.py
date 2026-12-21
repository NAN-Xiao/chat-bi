"""星通智数 MCP 入口。工作台票据和个人密钥分别认证，共用项目权限校验。"""

import logging
import re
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

from apps.mcp.personal import PersonalAccess, target_workspace, verify_personal_key
from apps.mcp.server import ToolTarget, client_factory, create_server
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


def internal_client(app: ASGIApp, headers: dict[str, str]) -> httpx.AsyncClient:
    # 重新进入原有 API 的认证、租户与资源权限中间件，外部请求头不透传。
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://127.0.0.1" + settings.API_V1_STR,
        headers={"Accept-Language": "zh-CN", **headers},
        trust_env=False,
    )


def personal_access(secret: str) -> PersonalAccess:
    with Session(engine) as db:
        return verify_personal_key(db, secret)


@asynccontextmanager
async def personal_client(app: ASGIApp, access: PersonalAccess, target: ToolTarget):
    def resolve():
        with Session(engine) as db:
            return target_workspace(db, access.uid, target)

    tenant_id = None
    if target.datasource_id is not None or target.chat_id is not None:
        try:
            tenant_id = await run_in_threadpool(resolve)
        except SQLAlchemyError as exc:
            logging.getLogger(__name__).warning("MCP 工作空间查询失败：%s", type(exc).__name__)
            raise ToolError("暂时无法核对工作空间，请稍后重试。") from None

    async def scoped_api(scope: Scope, receive: Receive, send: Send):
        # 只在进程内传递已核对的账号和目标空间，不能用 HTTP 头或普通 API 签名指定。
        await app({**scope, "shuzhi.personal_mcp": (access.uid, tenant_id)}, receive, send)

    async with internal_client(scoped_api, {"X-SHUZHI-ASK-TOKEN": access.signature}) as client:
        yield client


@asynccontextmanager
async def business_client(app: ASGIApp, subject: str, target: ToolTarget):
    if target.workspace_id is not None:
        raise ToolError("工作台短期票据沿用当前工作空间，请省略 workspace_id。")
    try:
        uid = await run_in_threadpool(existing_user, subject)
        token = await issue_session(uid, max_age=60)
    except HTTPException:
        raise ToolError("星通智数账号不可用，请核对账号关联和权限。") from None
    except (RedisError, SQLAlchemyError):
        raise ToolError("暂时无法验证星通智数账号，请稍后重试。") from None
    try:
        async with internal_client(app, {settings.TOKEN_KEY: "Bearer " + token}) as client:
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
        await self.serve(scope, receive, send, partial(business_client, self.app, subject))

    async def serve(self, scope: Scope, receive: Receive, send: Send, factory):
        context = client_factory.set(factory)
        try:
            await self.http(scope, receive, send)
        finally:
            client_factory.reset(context)

    async def authenticate(self, scope: Scope, receive: Receive, send: Send):
        values = Headers(scope=scope).getlist("authorization")
        # 个人中心用 token_urlsafe(32) 签发 43 位密钥。随机开头可能与票据前缀相同，
        # 该格式只在数智本地验证，绝不转发。工作台票据的格式与核验由 SDK 负责。
        authorization = values[0] if len(values) == 1 else ""
        match = re.fullmatch(r"(?i:Bearer) ([A-Za-z0-9_-]{43})", authorization)
        if not match:
            return await self.protected(scope, receive, send)
        try:
            access = await run_in_threadpool(personal_access, match[1])
        except PermissionError:
            challenge = {"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"}
            return await Response(status_code=401, headers=challenge)(scope, receive, send)
        except SQLAlchemyError as exc:
            logging.getLogger(__name__).warning("MCP 个人密钥校验失败：%s", type(exc).__name__)
            return await Response(status_code=503)(scope, receive, send)
        clean = [(k, v) for k, v in scope["headers"] if k.lower() != b"authorization"]
        await self.serve({**scope, "headers": clean}, receive, send, partial(personal_client, self.app, access))

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            async with self.server.session_manager.run():
                return await self.app(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == self.path:
            return await self.authenticate(scope, receive, send)
        if scope["type"] == "websocket" and scope["path"] == self.path:
            return await self.protected(scope, receive, send)
        return await self.app(scope, receive, send)
