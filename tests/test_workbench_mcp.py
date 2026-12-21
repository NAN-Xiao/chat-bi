"""工作台 MCP 复用网页登录测试中的隔离账号和缓存。"""
import asyncio
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from apps.system.workbench import api, session
from apps.system.workbench.workbench_mcp import access
from apps.system.workbench.workbench_sdk import App
from common.core.config import settings
from test_workbench_login import HEADERS, PREFIX, callback, setup as setup


@pytest.mark.parametrize("origin", [
    "http://bi.elex-tech.com",
    "http://10.20.30.40:8080",
    "http://[fd00::1]:8080",
    "https://bi.elex-tech.com",
    "https://10.20.30.40:8443",
])
def test_chat_mcp_http_proxy_and_account_isolation(setup, monkeypatch, origin):
    from fastapi import Request

    from apps.system.middleware import auth
    from apps.system.schemas.system_schema import UserInfoDTO
    from apps.system.workbench import mcp
    from common.core.response_middleware import ResponseMiddleware

    browser, visitor, engine = setup
    callback(browser)
    assert browser.post(PREFIX + "/session", headers=HEADERS).status_code == 200
    monkeypatch.setattr(mcp, "engine", engine)
    monkeypatch.setenv("SHUZHI_TOKEN", "must-not-use-local-credentials")
    monkeypatch.setenv("SHUZHI_TENANT_ID", "9876")

    async def get_user_info(*, session, user_id, tenant_id):
        assert user_id == 42 and tenant_id is None
        return UserInfoDTO(
            id=42, account="person@elex-tech.com", name="Existing",
            email="person@elex-tech.com", origin=8, status=1,
        )

    monkeypatch.setattr(auth, "engine", engine)
    monkeypatch.setattr(auth, "get_user_info", get_user_info)
    monkeypatch.setattr(auth.TokenMiddleware, "_attach_tenant", lambda self, req, db, user, tid: user)
    app = FastAPI()
    app.add_middleware(auth.TokenMiddleware)
    app.add_middleware(ResponseMiddleware)
    published = App.from_config(Path(api.__file__).with_name("application.json"))
    path = urlsplit(published.mcp_url).path
    assert path == "/api/v1/mcp"
    resource = origin + path
    monkeypatch.setattr(App, "from_config", staticmethod(lambda _: replace(published, mcp_url=resource)))
    api.install_workbench(app)
    identity = {
        "sub": "opaque",
        "app_id": published.app_id,
        "resource": resource,
        "project_id": "current-project",
        "user_id": visitor["user_id"],
    }
    verifications = []
    claims = []

    async def verify(client, path, *, json):
        assert str(client.base_url).rstrip("/") == settings.WORKBENCH_ORIGIN
        assert path == f"/api/sdk-applications/{identity['app_id']}/mcp/verify"
        assert json["client_secret"] == "test-only" and json["resource"] == resource
        verifications.append(json["token"])
        return httpx.Response(
            200 if json["token"] == "mcp1_current" else 401,
            json=identity,
            request=httpx.Request("POST", path),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", verify)

    @app.get("/api/v1/project-mcp/datasource/accessible/list")
    async def accessible(request: Request):
        assert request.state.current_user.id == 42
        assert "authorization" not in request.headers
        assert "x-shuzhi-tenant-id" not in request.headers
        payload = session.decode_bi_token(request.headers[settings.TOKEN_KEY].split()[1])
        assert await session.session_valid(payload) and payload["id"] == 42
        assert 0 < payload["exp"] - time.time() <= 60
        claims.append(payload)
        return [{"id": 7, "name": "可见项目", "configuration": "private"}]

    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer mcp1_current",
        "X-Elex-Project-Id": "current-project",
        "X-SHUZHI-TENANT-ID": "999",
        "X-SHUZHI-TOKEN": "Bearer forged",
    }
    # 模拟现有 /api/v1/ 代理的 Host，另验证直连时保留端口的情况。
    host = urlsplit(origin).hostname
    proxy_host = f"[{host}]" if ":" in host else host
    with TestClient(app, base_url="http://127.0.0.1:8000", headers={"Host": proxy_host}) as client:
        for method in ("GET", "POST", "DELETE"):
            assert client.request(method, path).status_code == 401
        assert client.post(path, headers={"Authorization": "Bearer static"}).status_code == 401
        assert not verifications

        def rpc(method, params, **extra):
            payload = {"jsonrpc": "2.0", "method": method, "params": params}
            if method != "notifications/initialized":
                payload["id"] = "id-1"
            return client.post(path, json=payload, headers=headers | extra)

        init = rpc("initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "project-dev-workbench", "version": "1"},
        }, Origin=origin)
        assert init.status_code == 200 and "mcp-session-id" not in init.headers
        headers["MCP-Protocol-Version"] = init.json()["result"]["protocolVersion"]
        assert rpc("notifications/initialized", {}).status_code == 202
        directory = rpc("tools/list", {}).json()["result"]["tools"]
        assert {tool["name"] for tool in directory} == {
            "list_datasources", "list_chats", "get_chat_history", "start_chat", "ask_question", "get_result"
        }
        assert len(verifications) == 3 and not claims
        assert rpc("tools/list", {}, Host=urlsplit(origin).netloc).status_code == 200
        assert rpc("tools/list", {}, Host=proxy_host + ":9999").status_code == 421
        assert rpc("tools/list", {}, Origin="https://other.example").status_code == 403
        assert rpc("tools/list", {}, Host="other.example").status_code == 421
        params = {"name": "list_datasources", "arguments": {}}
        result = rpc("tools/call", params).json()["result"]
        assert not result["isError"] and "可见项目" in str(result) and "private" not in str(result)
        assert len(claims) == 1 and not asyncio.run(session.session_valid(claims[0]))
        assert rpc("tools/call", params, Authorization="Bearer mcp1_expired").status_code == 401
        assert rpc("tools/call", params, **{"X-Elex-Project-Id": "other"}).status_code == 403
        identity["user_id"] = "unlinked"
        assert rpc("tools/call", params).json()["result"]["isError"]
        identity["user_id"] = visitor["user_id"]
        with engine.begin() as conn:
            conn.execute(text("update sys_user set status=0 where id=42"))
        assert rpc("tools/call", params).json()["result"]["isError"]
        del identity["user_id"]
        assert rpc("tools/list", {}).status_code == 403
        assert len(claims) == 1


def test_published_http_resource_matches_the_issued_ticket():
    published = App.from_config(Path(api.__file__).with_name("application.json"))
    service = {"key": published.app_id, "release": "current", "mcp_url": published.mcp_url}
    issued = {"resource": "http://bi.elex-tech.com/api/v1/mcp", "expires_in": 300, "access_token": "mcp1_fixture"}
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=issued))
    with httpx.Client(base_url="https://workbench.example", transport=transport) as client:
        assert access(client, service).resource == published.mcp_url
        with pytest.raises(ValueError, match="服务地址已变更"):
            access(client, {**service, "mcp_url": "https://bi.elex-tech.com/api/v1/mcp"})
        with pytest.raises(ValueError, match="服务地址已变更"):
            access(client, {**service, "mcp_url": "http://bi.elex-tech.com/mcp"})
