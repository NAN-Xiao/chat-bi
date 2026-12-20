"""Shared FastAPI OAuth and embedded-login protocol. No application ORM dependencies."""

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import parse_qs

import httpx
from cryptography.exceptions import InvalidTag
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

if __package__:
    from .workbench_sdk import Authorization, CurrentUser, Session, Token, Workbench
else:
    from workbench_sdk import Authorization, CurrentUser, Session, Token, Workbench

SDK_ERRORS = (httpx.HTTPError, ValueError, KeyError, TypeError, PermissionError, InvalidTag)
PREFIX = '/api/v1/auth/workbench'


class WorkbenchFrameProof(BaseModel):
    model_config = ConfigDict(extra='forbid')
    proof: str = Field(pattern=r'^[A-Za-z0-9_-]{32}$', repr=False)
    ticket: str = Field(pattern=r'^[A-Za-z0-9_-]{32}$', repr=False)


class WorkbenchFrameStart(BaseModel):
    url: str
    proof: str = Field(repr=False)


class WorkbenchFrameLogin(BaseModel):
    route: str
    sessionKey: str = Field(repr=False)


@dataclass(frozen=True)
class Pending:
    flow: Authorization = field(repr=False)
    proof_hash: str | None = None
    previous: str | None = None
    query: bytes | None = field(default=None, repr=False)


class LoginStore(Protocol):
    """Implement each operation atomically. Protect pending flows at rest."""

    async def save(self, key: str, pending: Pending) -> None: ...

    async def pair(self, key: str, ticket_key: str, query: bytes) -> bool: ...

    async def take(self, key: str, proof_hash: str | None) -> Pending | None: ...


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def exchange(config: Workbench, flow: Authorization, query: bytes) -> tuple[Token, CurrentUser]:
    with httpx.Client(base_url=config.origin, trust_env=False) as client:
        token = config.app.exchange(client, config.secret, flow,
                                    config.redirect_uri + '?' + query.decode('ascii'))
        return token, config.app.current_user(client, token)


def read_visitor(config: Workbench, token: Token) -> tuple[Token, CurrentUser]:
    """Run under the caller's per-session lock and persist the rotated token."""
    with httpx.Client(base_url=config.origin, trust_env=False) as client:
        current = Session(config.app, client, config.secret, token).token()
        return current, config.app.current_user(client, current)


def subject_hash(token: Token, visitor: CurrentUser) -> str:
    return user_subject(token.issuer, token.app_id, visitor)


def user_subject(issuer: str, app_id: str, visitor: CurrentUser) -> str:
    uid = visitor.get('user_id') if isinstance(visitor, dict) else None
    if not isinstance(uid, str) or not uid or uid.strip() != uid:
        raise PermissionError('工作台未返回有效的用户 ID')
    return digest(json.dumps([issuer, app_id, uid]))


def set_cookie(request: Request, response: Response, name: str, value: str, path: str,
               age: int, *, secure: bool, clear_partition: bool = False) -> None:
    embedded = secure and (clear_partition or request.headers.get('sec-fetch-dest') == 'iframe')
    response.set_cookie(name, value, max_age=age, path=path, secure=secure, httponly=True,
                        samesite='none' if embedded else 'lax')
    if embedded:
        # Python before 3.14 lacks a Partitioned option on SimpleCookie.
        key, header = response.raw_headers[-1]
        response.raw_headers[-1] = (key, header + b'; Partitioned')


def prepare_request(request: Request, *, callback_path: str, session_cookie: str,
                    frame_header: str, api_path: str, allow_frames: bool) -> None:
    """Call before accessing request headers/cookies. Scrub callback access logs."""
    scope = request.scope
    if scope['path'] == callback_path:
        request.state.workbench_query = scope['query_string']
        scope['query_string'] = b''
    name = frame_header.lower().encode('ascii')
    headers = scope['headers']
    keys = [v for k, v in headers if k == name]
    if not keys:
        return
    request.state.workbench_frame = True
    # A bad frame key must not fall back to another account's window cookie.
    headers[:] = [(k, v) for k, v in headers if k not in (name, b'cookie')]
    if (allow_frames and len(keys) == 1 and re.fullmatch(rb'[A-Za-z0-9_-]{32}', keys[0])
            and scope['path'].startswith(api_path)):
        headers.append((b'cookie', session_cookie.encode('ascii') + b'=frame:' + keys[0]))


@dataclass(frozen=True)
class Identity:
    token: Token = field(repr=False)
    user: CurrentUser = field(repr=False)
    previous: str | None = None


@dataclass(frozen=True)
class LoginAdapter:
    config: Callable[[Request], Workbench]
    store: Callable[[Request], LoginStore]
    window: Callable[[Request, Identity], Awaitable[RedirectResponse]]
    frame: Callable[[Request, Identity], Awaitable[WorkbenchFrameLogin]]
    session_cookie: str = 'wb_session'
    flow_cookie: str = 'wb_login'
    landing: str = '/'
    failure: str = '/?error=workbench'
    callback_path: str = '/callback'
    frame_header: str = 'X-Workbench-Frame'
    api_path: str = '/api/'

    def prepare(self, request: Request, allow_frames: bool) -> None:
        prepare_request(request, callback_path=self.callback_path, session_cookie=self.session_cookie,
                        frame_header=self.frame_header, api_path=self.api_path, allow_frames=allow_frames)


def require_origin(request: Request, config: Workbench) -> None:
    if request.headers.get('origin') != config.site or request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, '应用登录来源无效')


def frame_config(request: Request, adapter: LoginAdapter) -> Workbench:
    config = adapter.config(request)
    require_origin(request, config)
    if not config.site.startswith('http://'):
        raise HTTPException(403, '当前站点使用安全会话 Cookie')
    return config


async def pair_callback(store: LoginStore, query: bytes) -> str | None:
    if len(query) > 4096 or not query.isascii():
        return None
    states = parse_qs(query.decode('ascii'), keep_blank_values=True).get('state', [])
    if len(states) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{43}', states[0]):
        return None
    ticket = secrets.token_urlsafe(24)
    if await store.pair(digest('frame-state:' + states[0]), digest('frame-ticket:' + ticket), query):
        return ticket
    return None


async def redeem(config: Workbench, pending: Pending | None, query: bytes | None = None) -> Identity:
    if not pending or pending.flow.expires_at <= time.time():
        raise PermissionError('应用登录已过期')
    callback = pending.query if query is None else query
    if not callback:
        raise PermissionError('缺少应用登录回调')
    token, user = await asyncio.to_thread(exchange, config, pending.flow, callback)
    if not isinstance(user, dict):
        raise ValueError('工作台身份响应无效')
    return Identity(token, user, pending.previous)


def login_router(adapter: LoginAdapter) -> APIRouter:
    router = APIRouter()

    @router.post(PREFIX + '/frame/start')
    async def frame_start(request: Request) -> WorkbenchFrameStart:
        config = frame_config(request, adapter)
        flow = config.app.begin_login(config.origin, config.redirect_uri)
        proof = secrets.token_urlsafe(24)
        await adapter.store(request).save(digest('frame-state:' + flow.state),
                                          Pending(flow, proof_hash=digest('frame-proof:' + proof)))
        return WorkbenchFrameStart(url=flow.url, proof=proof)

    @router.post(PREFIX + '/frame/finish')
    async def frame_finish(request: Request, body: WorkbenchFrameProof) -> WorkbenchFrameLogin:
        config = frame_config(request, adapter)
        try:
            pending = await adapter.store(request).take(digest('frame-ticket:' + body.ticket),
                                                        digest('frame-proof:' + body.proof))
            identity = await redeem(config, pending)
            return await adapter.frame(request, identity)
        except SDK_ERRORS as exc:
            raise HTTPException(403, '内嵌登录已失效，请重新打开应用') from exc

    @router.get(PREFIX, status_code=302, response_class=RedirectResponse)
    async def workbench_login(request: Request) -> RedirectResponse:
        config = adapter.config(request)
        secure = config.site.startswith('https://')
        if (not secure and 'text/html' in request.headers.get('accept', '')
                and request.query_params.get('window') != '1'):
            marker = '#start' if adapter.landing == '/' else ''
            return RedirectResponse(config.site + adapter.landing + marker, 302)
        flow = config.app.begin_login(config.origin, config.redirect_uri)
        nonce = secrets.token_urlsafe(24)
        previous = digest(request.cookies.get(adapter.session_cookie, ''))
        await adapter.store(request).save(digest('workbench:' + nonce), Pending(flow, previous=previous))
        response = RedirectResponse(flow.url, 302)
        set_cookie(request, response, adapter.flow_cookie, nonce, adapter.callback_path, 600, secure=secure)
        return response

    @router.get(adapter.callback_path, status_code=302, response_class=RedirectResponse)
    async def workbench_callback(request: Request) -> RedirectResponse:
        config = adapter.config(request)
        secure = config.site.startswith('https://')
        query = request.state.workbench_query
        store = adapter.store(request)
        if not secure:
            ticket = await pair_callback(store, query)
            if ticket:
                return RedirectResponse(config.site + adapter.landing + '#resume=' + ticket, 302,
                                        headers={'Referrer-Policy': 'no-referrer'})
        nonce = request.cookies.get(adapter.flow_cookie)
        try:
            pending = await store.take(digest('workbench:' + nonce), None) if nonce else None
            identity = await redeem(config, pending, query)
            response = await adapter.window(request, identity)
        except SDK_ERRORS:
            response = RedirectResponse(config.site + adapter.failure, 302)
        set_cookie(request, response, adapter.flow_cookie, '', adapter.callback_path, 0, secure=secure)
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    return router
