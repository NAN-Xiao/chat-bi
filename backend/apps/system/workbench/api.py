"""Adapt Elex AI's OAuth and frame protocol to existing BI accounts."""

import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, text
from sqlmodel import Session, select
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Receive, Scope, Send

from apps.system.crud.feishu_sso import FEISHU_ORIGIN, _unique_user_value
from apps.system.crud.tenant import ensure_user_sample_workspace_membership
from apps.system.crud.user import is_high_privilege_user
from apps.system.models.user import UserModel, UserPlatformModel
from common.core.config import settings
from common.core.deps import SessionDep
from common.core.redis_client import get_redis_client

from .session import ORIGIN, issue_session
from .store import RedisLoginStore, cipher, consume_identity, storage_key
from .workbench_sdk import App, Workbench
from .workbench_web import (
    PREFIX,
    Identity,
    LoginAdapter,
    WorkbenchFrameLogin,
    digest,
    login_router,
    require_origin,
    set_cookie,
    subject_hash,
)

HANDOFF_AGE = 600
# sys_user reserves origin 9 for Lark Suite. Keep existing sys_user_platform
# Workbench records under their original provider number.
WORKBENCH_ACCOUNT_ORIGIN = 10
EXPIRED = "本次登录已过期，请从 Elex AI 重新打开应用"
CONFLICT = "飞书身份与已有 BI 账号不一致，请联系管理员核对"


def binding(session: Session, subject: str) -> UserPlatformModel | None:
    records = session.exec(
        select(UserPlatformModel).where(
            UserPlatformModel.origin == ORIGIN,
            or_(
                UserPlatformModel.platform_uid == subject,
                UserPlatformModel.platform_uid.startswith(subject + ":"),
            ),
        )
    ).all()
    if len(records) > 1:
        raise HTTPException(409, CONFLICT)
    return records[0] if records else None


def binding_key(subject: str, open_id: str) -> str:
    return subject + ":" + digest(open_id)


def bind_account(session: Session, subject: str, uid: int, open_id: str) -> None:
    if (
        session.exec(
            select(UserPlatformModel.id).where(
                UserPlatformModel.origin == ORIGIN,
                UserPlatformModel.uid == uid,
            )
        ).first()
        is not None
    ):
        raise HTTPException(409, "工作台或 BI 账号已关联其他身份，请联系管理员")
    session.add(
        UserPlatformModel(
            uid=uid, platform_uid=binding_key(subject, open_id), origin=ORIGIN
        )
    )
    session.flush()


def workbench_account(
    session: Session, identity: dict, linked: UserPlatformModel | None
) -> int:
    """Resolve a Workbench-only identity without matching usernames, names or emails."""
    subject = identity["subject"]
    key = subject + ":sso"
    if linked:
        if linked.platform_uid != key:
            raise HTTPException(409, CONFLICT)
        user = session.get(UserModel, linked.uid, with_for_update=True)
        if not user or user.status != 1:
            raise HTTPException(403, "BI 账号不存在或已停用")
        if user.origin != WORKBENCH_ACCOUNT_ORIGIN or is_high_privilege_user(user):
            raise HTTPException(403, "工作台账号权限已变更，请联系管理员")
        return int(user.id)

    account = "wb_" + subject[:32]
    if (
        session.exec(select(UserModel.id).where(UserModel.account == account)).first()
        is not None
    ):
        raise HTTPException(409, "工作台账号已存在但关联记录缺失，请联系管理员")
    label = identity.get("display_name") or account
    user = UserModel(
        account=account,
        name=_unique_user_value(session, UserModel.name, f"Elex AI · {label}", account),
        # A required, non-deliverable placeholder cannot auto-join corporate domains.
        email=f"{account}@workbench.invalid",
        password="!sso-only",
        origin=WORKBENCH_ACCOUNT_ORIGIN,
        status=1,
        system_role="viewer",
    )
    session.add(user)
    session.flush()
    session.add(UserPlatformModel(uid=user.id, platform_uid=key, origin=ORIGIN))
    ensure_user_sample_workspace_membership(session, user)
    return int(user.id)


def normalized_email(value: object) -> str:
    if not isinstance(value, str):
        return ""
    email = value.strip().lower()
    if (
        email.count("@") != 1
        or not all(email.split("@"))
        or any(c.isspace() for c in email)
    ):
        return ""
    return email


def mapped_admin(
    session: Session, identity: dict, linked: UserPlatformModel | None
) -> int:
    # Only an explicitly pinned issuer/app/user digest can reach this check.
    # Never derive the source or target ID from an account name.
    target = settings.WORKBENCH_ADMIN_BI_ID
    if (
        not target
        or linked
        or identity.get("email")
        or identity.get("display_name") != "admin"
    ):
        raise HTTPException(403, "工作台管理员映射与当前账号不符")
    user = session.get(UserModel, target, with_for_update=True)
    if (
        not user
        or user.status != 1
        or user.origin != 0
        or user.account != "admin"
        or user.system_role != "system_admin"
    ):
        raise HTTPException(403, "BI 管理员账号不可用")
    return int(user.id)


def feishu_account(session: Session, email: str) -> tuple[UserModel, str] | None:
    # A mutable profile email alone cannot identify a BI account.
    users = session.exec(
        select(UserModel)
        .where(
            or_(
                func.lower(func.trim(UserModel.email)) == email,
                func.lower(func.trim(UserModel.account)) == email,
            )
        )
        .with_for_update()
    ).all()
    if not users:
        return None
    if len(users) != 1:
        raise HTTPException(409, CONFLICT)
    user = users[0]
    if user.status != 1:
        raise HTTPException(403, "BI 账号已停用")
    if (
        user.origin != FEISHU_ORIGIN
        or is_high_privilege_user(user)
        or normalized_email(user.email) != email
    ):
        raise HTTPException(409, CONFLICT)
    identifiers = session.exec(
        select(UserPlatformModel.platform_uid).where(
            UserPlatformModel.origin == FEISHU_ORIGIN,
            UserPlatformModel.uid == user.id,
        )
    ).all()
    if len(identifiers) != 1 or not identifiers[0].startswith("ou_"):
        raise HTTPException(409, CONFLICT)
    oid = identifiers[0]
    owners = session.exec(
        select(UserPlatformModel.uid).where(
            UserPlatformModel.origin == FEISHU_ORIGIN,
            UserPlatformModel.platform_uid == oid,
        )
    ).all()
    if owners != [user.id]:
        raise HTTPException(409, CONFLICT)
    return user, oid


def resolve_account(session: Session, identity: dict) -> tuple[int, bool]:
    """Use only verified, server-side Elex claims. Never accept an account selector."""
    subject = identity["subject"]
    email = identity["email"]
    # Serialize lookups and both sides of first-use linking across API replicas.
    session.execute(text("SELECT pg_advisory_xact_lock(852741, 9)"))
    linked = binding(session, subject)
    if subject == settings.WORKBENCH_ADMIN_SUBJECT:
        return mapped_admin(session, identity, linked), True
    if linked and linked.platform_uid == subject + ":sso":
        return workbench_account(session, identity, linked), False

    candidate = feishu_account(session, email) if email else None
    if linked:
        # Preserve existing links. Loss of the original identity must never cause
        # a replacement account, even if another account has the same address.
        if (
            not candidate
            or linked.uid != candidate[0].id
            or linked.platform_uid != binding_key(subject, candidate[1])
        ):
            raise HTTPException(409, CONFLICT)
        return int(linked.uid), False
    if not candidate:
        # No matching Feishu user. Do not invent a Feishu Open ID or grant access
        # through a corporate email-domain membership rule.
        return workbench_account(session, identity, None), False

    user, open_id = candidate
    # Elex returns the current tenant's verified Feishu address under user:email.
    # A first login may link only the immutable Feishu-derived BI login of the
    # configured corporate domain, never a mutable profile email alone.
    domain = settings.WORKBENCH_FEISHU_DOMAIN.strip().lower()
    if (
        not domain
        or email.rsplit("@", 1)[1] != domain
        or normalized_email(user.account) != email
        or user.system_role != "viewer"
    ):
        raise HTTPException(409, CONFLICT)
    uid = int(user.id)
    bind_account(session, subject, uid, open_id)
    return uid, False


def build_app(config: Workbench) -> tuple[FastAPI, LoginAdapter]:
    api = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    store = RedisLoginStore()
    secure = config.site.startswith("https://")

    async def remember(identity: Identity, *, frame: bool) -> str:
        token = identity.token
        if (
            token.identity != "user"
            or token.issuer != config.origin
            or token.app_id != config.app.app_id
            or not {"user:id", "user:email"}.issubset(token.scopes)
        ):
            raise PermissionError("工作台身份来源或授权范围不符")
        display_name = identity.user.get("display_name")
        email = identity.user.get("email")
        if email is not None and not normalized_email(email):
            raise PermissionError("工作台邮箱格式异常")
        handle = secrets.token_urlsafe(24)
        key = storage_key("handoff", digest(("frame:" if frame else "") + handle))
        data = {
            "subject": subject_hash(identity.token, identity.user),
            "email": normalized_email(email),
            "display_name": display_name.strip()[:80]
            if isinstance(display_name, str)
            else "",
            "issuer": token.issuer,
            "app_id": token.app_id,
        }
        client = get_redis_client()
        if identity.previous:
            await client.delete(storage_key("handoff", identity.previous))
        await client.set(
            key, cipher(key).encrypt(json.dumps(data).encode()), ex=HANDOFF_AGE
        )
        return handle

    async def window(_request: Request, identity: Identity) -> RedirectResponse:
        response = RedirectResponse(config.site + "/#workbench-signed-in", 302)
        set_cookie(
            _request,
            response,
            adapter.session_cookie,
            await remember(identity, frame=False),
            PREFIX,
            HANDOFF_AGE,
            secure=secure,
        )
        return response

    async def frame(_request: Request, identity: Identity) -> WorkbenchFrameLogin:
        return WorkbenchFrameLogin(
            route="/", sessionKey=await remember(identity, frame=True)
        )

    adapter = LoginAdapter(lambda _: config, lambda _: store, window, frame)
    api.include_router(login_router(adapter))

    @api.post(PREFIX + "/session")
    async def complete(
        request: Request,
        session: SessionDep,
        _body: None = Body(default=None),
    ):
        require_origin(request, config)
        handle = request.cookies.get(adapter.session_cookie, "")
        if not handle or handle.startswith("frame:") != getattr(
            request.state, "workbench_frame", False
        ):
            raise HTTPException(401, EXPIRED)
        key = storage_key("handoff", digest(handle))
        client = get_redis_client()
        raw = await client.get(key)
        if not raw:
            raise HTTPException(401, EXPIRED)
        identity = json.loads(cipher(key).decrypt(raw))
        if (
            identity.get("issuer") != config.origin
            or identity.get("app_id") != config.app.app_id
            or not await consume_identity(key, raw)
        ):
            raise HTTPException(401, EXPIRED)
        uid, admin = resolve_account(session, identity)
        session.commit()
        return {
            "access_token": await issue_session(
                uid, admin_subject=identity["subject"] if admin else None
            )
        }

    return api, adapter


class WorkbenchMiddleware:
    """Keep the SDK's redirects and JSON outside BI's bearer and response wrappers."""

    def __init__(self, app: ASGIApp, config: Workbench):
        self.app = app
        self.api, self.adapter = build_app(config)
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not (
            path in (PREFIX, "/callback") or path.startswith(PREFIX + "/")
        ):
            return await self.app(scope, receive, send)
        request = Request(scope)
        self.adapter.prepare(
            request, allow_frames=self.config.site.startswith("http://")
        )

        async def send_private(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Content-Security-Policy"] = (
                    "frame-ancestors 'self' " + self.config.origin
                )
            await send(message)

        # The published desktop URL and callback use different hosts.
        if (
            path == PREFIX
            and request.headers.get("host") != urlsplit(self.config.site).netloc
        ):
            response = RedirectResponse(self.config.site + PREFIX, 302)
            return await response(scope, receive, send_private)
        await self.api(scope, receive, send_private)


def install_workbench(app: FastAPI) -> None:
    secret = settings.WORKBENCH_APP_SECRET.get_secret_value()
    if not secret:
        return
    config = Workbench(
        App.from_config(Path(__file__).with_name("application.json")),
        settings.WORKBENCH_ORIGIN,
        settings.WORKBENCH_REDIRECT_URI,
        secret,
    )
    if urlsplit(config.redirect_uri).path != "/callback":
        raise ValueError("BI 工作台回调路径必须是 /callback")
    app.add_middleware(WorkbenchMiddleware, config=config)
    if config.app.mcp_url:
        from .mcp import WorkbenchMCP

        app.add_middleware(WorkbenchMCP, config=config)
