"""Workbench bearer authentication for a dedicated stateless HTTP MCP application."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

if __package__:
    from .workbench_sdk import App, normalize_origin
else:
    from workbench_sdk import App, normalize_origin


@dataclass(frozen=True)
class McpAccess:
    resource: str
    expires_in: int
    access_token: str = field(repr=False)

    def headers(self):
        return {'Authorization': 'Bearer ' + self.access_token}


def services(client):
    """Use an authenticated Workbench client. Never reuse its cookies at the MCP resource."""
    normalize_origin(client.base_url)
    response = client.get('/api/sdk-applications/mcp-services', follow_redirects=False, timeout=10)
    response.raise_for_status()
    return response.json()['items']


def access(client, service):
    """Use the same Workbench session, including its X-CSRF-Token header."""
    normalize_origin(client.base_url)
    if not re.fullmatch(r'cli_[0-9a-f]{32}', service['key']):
        raise ValueError('应用标识无效。')
    path = '/api/sdk-applications/' + service['key'] + '/mcp/token'
    response = client.post(path, json={'release': service['release']}, follow_redirects=False, timeout=10)
    response.raise_for_status()
    data = response.json()
    if data['resource'] != service['mcp_url'] or not data['resource'].startswith(('http://', 'https://')):
        raise ValueError('服务地址已变更，请重新获取列表。')
    return McpAccess(data['resource'], data['expires_in'], data['access_token'])


@dataclass(frozen=True)
class McpAuth:
    app: App
    origin: str
    secret: str = field(repr=False)

    def __post_init__(self):
        object.__setattr__(self, 'origin', normalize_origin(self.origin))
        if not self.secret or not self.app.mcp_url or not self.app.mcp_url.startswith(('http://', 'https://')):
            raise ValueError('请配置应用密钥并下载已发布 MCP 地址的 SDK。')

    @classmethod
    def from_env(cls, config: str | Path | None = None):
        app = App.from_config(config or Path(__file__).with_name('application.json'))
        return cls(app, os.environ['WORKBENCH_ORIGIN'], os.environ['WORKBENCH_APP_SECRET'])

    async def verify(self, authorization: str):
        """Validate every request online, even when the caller supplies a session ID."""
        match = re.fullmatch(r'Bearer (mcp1_[A-Za-z0-9_-]{1,2040}={0,2})', authorization, re.IGNORECASE)
        if not match:
            raise PermissionError('缺少有效的 MCP 令牌。')
        payload = {'client_secret': self.secret, 'resource': self.app.mcp_url, 'token': match[1]}
        async with httpx.AsyncClient(base_url=self.origin, follow_redirects=False, timeout=10) as client:
            response = await client.post('/api/sdk-applications/'+self.app.app_id+'/mcp/verify', json=payload)
        if response.status_code in (401, 403):
            raise PermissionError('MCP 令牌已失效。')
        response.raise_for_status()
        identity = response.json()
        if (not isinstance(identity, dict) or identity.get('app_id') != self.app.app_id or identity.get('resource') != self.app.mcp_url
                or not identity.get('sub')):
            raise PermissionError('MCP 身份不匹配。')
        return identity

    def protect(self, application):
        """Wrap the entire MCP ASGI app, including GET, POST and DELETE."""
        from starlette.requests import Request
        from starlette.responses import Response

        async def secured(scope, receive, send):
            if scope['type'] == 'lifespan':
                return await application(scope, receive, send)
            if scope['type'] != 'http':
                return await send({'type': 'websocket.close', 'code': 1008})
            request = Request(scope)
            values = request.headers.getlist('authorization')
            try:
                identity = await self.verify(values[0] if len(values) == 1 else '')
            except PermissionError:
                challenge = {'WWW-Authenticate': 'Bearer', 'Cache-Control': 'no-store'}
                return await Response(status_code=401, headers=challenge)(scope, receive, send)
            except (httpx.HTTPError, ValueError):
                return await Response(status_code=503)(scope, receive, send)
            request.state.workbench = identity
            # Only the verifier needs the ticket. Tools receive the verified identity.
            headers = [(k, v) for k, v in scope['headers'] if k.lower() != b'authorization']
            return await application({**scope, 'headers': headers}, receive, send)

        return secured
