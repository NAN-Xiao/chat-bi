"""Python 3.10+ SDK for Elex AI. Loading a downloaded app never contacts the network."""
import base64
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address, ip_network
import json
from pathlib import Path
import re
import secrets
from threading import Lock
import time
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit

if TYPE_CHECKING:
    from fastapi import FastAPI, Request


class ProjectInfo(TypedDict):
    id: str
    name: str


class CurrentUser(TypedDict, total=False):
    """Only fields granted to this token are present."""
    display_name: str
    user_id: str
    email: str | None
    projects: list[ProjectInfo]
    current_project: ProjectInfo | None


# is_private also includes link-local and reserved addresses.
PRIVATE_NETWORKS = tuple(ip_network(cidr) for cidr in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7',
))


def allows_http(parts: SplitResult) -> bool:
    if parts.hostname in ('127.0.0.1', '::1'):
        return parts.port is not None and parts.port >= 1024
    try:
        address = ip_address(parts.hostname or '')
    except ValueError:
        return False
    return any(address in network for network in PRIVATE_NETWORKS)


def normalize_origin(value: object) -> str:
    """Validate an explicit Workbench origin without downgrading HTTPS."""
    address = str(value)
    if not address.isascii() or '\\' in address or any(ch.isspace() or not ch.isprintable() for ch in address):
        raise ValueError('工作台地址格式不正确。')
    parts = urlsplit(address)
    if (not parts.hostname or parts.username is not None or '?' in address or '#' in address
            or parts.path not in ('', '/') or parts.netloc.endswith(':')):
        raise ValueError('请使用工作台根地址，不要包含账号、路径、查询参数或片段。')
    if parts.scheme != 'https' and not (parts.scheme == 'http' and allows_http(parts)):
        raise ValueError('请使用 HTTPS 工作台根地址，HTTP 仅限内网私有 IP 或本机调试端口。')
    if '%' in parts.netloc or parts.port == 0:
        raise ValueError('工作台地址格式不正确。')
    host = f'[{parts.hostname}]' if ':' in parts.hostname else parts.hostname
    default_port = 443 if parts.scheme == 'https' else 80
    port = f':{parts.port}' if parts.port and parts.port != default_port else ''
    return f'{parts.scheme}://{host}{port}'


@dataclass(frozen=True)
class Authorization:
    """Keep on the application server, bound to one visitor's login attempt."""
    url: str = field(repr=False)
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    redirect_uri: str
    client_id: str
    expires_at: float


@dataclass(frozen=True)
class Token:
    app_id: str
    identity: str
    issuer: str
    access_token: str = field(repr=False)
    scopes: tuple[str, ...]
    expires_at: float
    refresh_token: str | None = field(default=None, repr=False)
    refresh_expires_at: float | None = None

    def expiring(self, margin=60):
        return self.expires_at <= time.time() + margin


@dataclass(frozen=True)
class App:
    app_id: str
    name: str
    description: str
    published_version: str | None
    permissions: tuple[str, ...]
    redirect_uris: tuple[str, ...] = ()
    mcp_url: str | None = None

    @classmethod
    def from_config(cls, path: str | Path) -> "App":
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return cls(data['app_id'], data['name'], data['description'], data['published_version'],
                   tuple(data['permissions']), tuple(data.get('redirect_uris', ())), data.get('mcp_url'))

    def has_permission(self, code: str) -> bool:
        """Download-time snapshot only. Every request is authorized on the server."""
        return bool(self.published_version) and code in self.permissions

    def begin_login(self, origin: str, redirect_uri: str) -> Authorization:
        """Sign in the current visitor using the permissions approved for this release."""
        return self._login(origin, redirect_uri, None)

    def begin_authorization(self, origin: str, redirect_uri: str, *, offline=False) -> Authorization:
        """Legacy API. Its optional scope can only narrow an approved permission set."""
        scope = 'user:profile offline_access' if offline else 'user:profile'
        return self._login(origin, redirect_uri, scope)

    def _login(self, origin: str, redirect_uri: str, scope: str | None) -> Authorization:
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        state = secrets.token_urlsafe(32)
        if self.redirect_uris and redirect_uri not in self.redirect_uris:
            raise ValueError('此回调地址未登记在接入包中，请检查配置或更新接入包。')
        params = dict(client_id=self.app_id, redirect_uri=redirect_uri, state=state,
                      code_challenge=challenge, code_challenge_method='S256', response_type='code')
        if scope is not None:
            params['scope'] = scope
        url = normalize_origin(origin) + '/oauth/authorize?' + urlencode(params)
        return Authorization(url, state, verifier, redirect_uri, self.app_id, time.time() + 600)

    def _token(self, client, secret, grant_type, **params):
        issuer = normalize_origin(client.base_url)
        now = time.time()
        response = client.post('/api/sdk-oauth/token', json={
            'client_id': self.app_id, 'client_secret': secret, 'grant_type': grant_type, **params,
        }, follow_redirects=False, timeout=15)
        response.raise_for_status()
        data = response.json()
        identity = 'app' if grant_type == 'client_credentials' else 'user'
        deadline = now + data['refresh_expires_in'] if data.get('refresh_token') else None
        return Token(self.app_id, identity, issuer, data['access_token'], tuple(data['scope'].split()),
                     now + data['expires_in'], data.get('refresh_token'), deadline)

    def app_token(self, client, secret: str, *, scopes=()) -> Token:
        params = {'scope': ' '.join(scopes)} if scopes else {}
        return self._token(client, secret, 'client_credentials', **params)

    def _app_token_current(self, client, token: Token) -> bool:
        result = client.get('/api/sdk-applications/' + self.app_id + '/token-status',
                            headers=self._headers(client, token, 'app'), follow_redirects=False, timeout=15)
        if result.status_code == 401:
            # Removing a permission invalidates the whole grant, including retained scopes.
            return False
        result.raise_for_status()
        return result.json()['current']

    def exchange(self, client, secret: str, flow: Authorization, callback_url: str) -> Token:
        """Pass the full callback URL and the flow saved for this browser session."""
        target = urlsplit(callback_url)
        pairs = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True)
        values = dict(pairs)
        state = values.get('state', '')
        if (flow.client_id != self.app_id or normalize_origin(client.base_url) != _origin_of_flow(flow.url)
                or time.time() >= flow.expires_at or target.fragment
                or callback_url.split('?', 1)[0] != flow.redirect_uri or len(values) != len(pairs)
                or not state.isascii() or not secrets.compare_digest(state, flow.state)):
            raise ValueError('登录请求过期或回调不匹配，请重新登录。')
        if 'error' in values:
            raise PermissionError('未能完成应用登录。')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', values.get('code', '')):
            raise ValueError('回调中缺少有效授权码。')
        return self._token(client, secret, 'authorization_code', redirect_uri=flow.redirect_uri,
                           code=values['code'], code_verifier=flow.verifier)

    def refresh(self, client, secret: str, token: Token) -> Token:
        if (token.identity != 'user' or token.app_id != self.app_id or not token.refresh_token
                or token.issuer != normalize_origin(client.base_url)
                or not token.refresh_expires_at or token.refresh_expires_at <= time.time()):
            raise PermissionError('没有有效的刷新令牌，请重新登录。')
        return self._token(client, secret, 'refresh_token', refresh_token=token.refresh_token)

    def _headers(self, client, token, expected):
        issuer = normalize_origin(client.base_url)
        if token is None and expected == 'user':
            return {}
        if (not isinstance(token, Token) or token.app_id != self.app_id
                or token.identity != expected or token.issuer != issuer):
            raise ValueError('调用身份与应用或资源不匹配。')
        return {'Authorization': 'Bearer ' + token.access_token}

    def _get(self, client, resource, token=None):
        headers = self._headers(client, token, 'user' if resource == 'context' else 'app')
        result = client.get('/api/sdk-applications/' + self.app_id + '/' + resource,
                            headers=headers, follow_redirects=False, timeout=50 if resource.startswith('projects/') else 15)
        result.raise_for_status()
        return result.json()

    def info(self, client, secret: str | Token):
        token = self.app_token(client, secret) if isinstance(secret, str) else secret
        return self._get(client, 'self/info', token)

    def granted_permissions(self, client, secret: str | Token):
        token = self.app_token(client, secret) if isinstance(secret, str) else secret
        return self._get(client, 'self/permissions', token)['permissions']

    def send_notification(self, client, token: Token, *, project_id: str, user_id: str,
                          event_id: str, title: str, body: str = ''):
        """Send one inbox message. Reuse the event ID and content on retry."""
        response = client.post('/api/sdk-applications/' + self.app_id + '/notifications',
                               headers=self._headers(client, token, 'app'),
                               json=dict(project_id=project_id, user_id=user_id, event_id=event_id,
                                         title=title, body=body), follow_redirects=False, timeout=15)
        response.raise_for_status()
        return response.json()

    def projects(self, client, token: Token):
        """Return the project IDs and scopes granted to this application token."""
        return self._get(client, 'projects', token)['items']

    def project(self, client, token: Token, project_id: str, resource: str):
        """Read one approved resource, e.g. project(client, token, project_id, 'members')."""
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', project_id) or not re.fullmatch(r'[a-z_]+', resource):
            raise ValueError('项目 ID 或查询名称无效。')
        return self._get(client, f'projects/{project_id}/{resource}', token)

    def current_user(self, client, token: Token | None = None) -> CurrentUser:
        """Without a token, only a first-party authenticated session is supported."""
        return self._get(client, 'context', token)


def _origin_of_flow(url: str) -> str:
    parts = urlsplit(url)
    return normalize_origin(parts.scheme + '://' + parts.netloc)


class Session:
    """One server-side session per identity. Never share a user session between visitors."""
    def __init__(self, app: App, client, secret: str, token: Token | None = None):
        self.app = app
        self.client = client
        self._secret = secret
        self._lock = Lock()
        self._follow_release = token is None
        self._user = token is not None and token.identity == 'user'
        if token and (token.app_id != app.app_id or token.issuer != normalize_origin(client.base_url)):
            raise ValueError('应用不匹配。')
        self._token = token

    def _published_token(self) -> Token:
        # Probe with the bearer alone, before any business operation. Never replay a write.
        cached = self._token
        if cached and not cached.expiring() and self.app._app_token_current(self.client, cached):
            return cached
        with self._lock:
            # Another caller may already have fetched the latest grant during the check.
            if self._token is cached:
                self._token = self.app.app_token(self.client, self._secret)
            return self._token

    def token(self) -> Token:
        if self._follow_release:
            return self._published_token()
        with self._lock:
            # An access token capped by the family's absolute deadline cannot
            # gain any more lifetime by repeatedly refreshing in the final minute.
            final_window = self._user and self._token and (
                not self._token.refresh_token or self._token.expires_at >= (self._token.refresh_expires_at or 0))
            margin = 0 if final_window else 60
            if self._token is not None and not self._token.expiring(margin):
                return self._token
            if self._user:
                if self._token is None:
                    raise PermissionError('刷新结果不明，请重新登录。')
                previous = self._token
                # A timeout may mean the server already consumed this refresh token.
                self._token = None
                self._token = self.app.refresh(self.client, self._secret, previous)
            else:
                # An explicitly supplied grant is a permission ceiling, even after renewal.
                if not self._token.scopes:
                    raise PermissionError('应用令牌缺少权限范围，无法自动续期。')
                self._token = self.app.app_token(self.client, self._secret, scopes=self._token.scopes)
            return self._token

    def send_notification(self, *, project_id: str, user_id: str, event_id: str, title: str, body: str = ''):
        if self._user:
            raise PermissionError('发送通知需要应用身份。')
        return self.app.send_notification(self.client, self.token(), project_id=project_id,
                                          user_id=user_id, event_id=event_id, title=title, body=body)

    def projects(self):
        return self.app.projects(self.client, self.token())

    def project(self, project_id: str, resource: str):
        return self.app.project(self.client, self.token(), project_id, resource)

    def current_user(self) -> CurrentUser:
        if not self._user:
            raise PermissionError('请先登录工作台。')
        return self.app.current_user(self.client, self.token())

    def info(self):
        return self.app.info(self.client, self.token())

    def granted_permissions(self):
        return self.app.granted_permissions(self.client, self.token())


@dataclass(frozen=True)
class Workbench:
    """Server-only configuration for browser sign-in. FastAPI is optional."""

    app: App
    origin: str
    redirect_uri: str
    secret: str = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, 'origin', normalize_origin(self.origin))
        callback = urlsplit(self.redirect_uri)
        if (not self.secret.strip() or self.redirect_uri not in self.app.redirect_uris
                or not callback.path.startswith('/') or callback.query or callback.fragment
                or self.redirect_uri != self.site + callback.path):
            raise ValueError('请检查应用密钥和已发布的回调地址。')

    @property
    def site(self) -> str:
        return _origin_of_flow(self.redirect_uri)

    @classmethod
    def from_env(cls, config: str | Path | None = None) -> 'Workbench':
        """Read the downloaded config next to this module and server environment."""
        import os

        app = App.from_config(config or Path(__file__).with_name('application.json'))
        return cls(app, os.environ['WORKBENCH_ORIGIN'], os.environ['WORKBENCH_REDIRECT_URI'],
                   os.environ['WORKBENCH_APP_SECRET'])

    def install(self, app: 'FastAPI') -> None:
        """Install the single-process FastAPI integration before catch-all routes."""
        from importlib import import_module

        module = import_module('.workbench_fastapi', __package__) if __package__ else import_module('workbench_fastapi')
        module.install(app, self)

    async def current_user(self, request: 'Request') -> CurrentUser:
        """Require a valid app session and read the visitor's approved context."""
        return await request.app.state.workbench_sessions.current_user(request)


def decrypt_credential(envelope: dict, private_key, app_id: str) -> str:
    """Only for the target service's secret injector. Do not log the returned value."""
    import base64
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    if envelope['key'] != app_id:
        raise ValueError('凭据所属应用不匹配')
    data = base64.b64decode(envelope['encrypted_secret'], validate=True)
    algorithm = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(),
                             label=f"{app_id}:{envelope['secret_version']}".encode())
    return private_key.decrypt(data, algorithm).decode('ascii')
