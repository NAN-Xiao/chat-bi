"""个人中心签发的密钥通过实际 MCP 入口和 BI 签名中间件访问业务接口。"""

import asyncio
import hashlib
import secrets
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session

from apps.system.api import apikey
from apps.system.middleware import auth
from apps.system.models.system_model import ApiKeyModel
from apps.system.models.tenant import TenantModel, TenantUserModel
from apps.system.schemas.permission import RequestContextMiddleware
from apps.system.workbench import api, mcp
from apps.system.workbench.workbench_sdk import App
from common.audit.schemas.request_context import RequestContextMiddlewareCommon
from common.core.response_middleware import ResponseMiddleware
from test_workbench_login import setup as setup


@pytest.fixture
def personal_app(setup, monkeypatch):
    _, _, engine = setup
    with engine.begin() as connection:
        connection.connection.create_function("sha256", 1, lambda data: hashlib.sha256(data).digest())
        connection.execute(text("UPDATE sys_user SET language = 'zh-CN' WHERE id = 42"))
        for model in (ApiKeyModel, TenantModel, TenantUserModel):
            model.__table__.create(connection)
    with Session(engine) as db:
        db.add(TenantModel(id=17, name="密钥空间"))
        db.add(TenantUserModel(id=21, tenant_id=17, user_id=42))
        user = SimpleNamespace(id=42, tenant_id=17)
        key_id = asyncio.run(apikey.create.__wrapped__(session=db, current_user=user))
        key = db.get(ApiKeyModel, key_id)
        secret = key.secret_key
        access = key.access_key

    for module in (mcp, auth):
        monkeypatch.setattr(module, "engine", engine)
    for name in ("get_api_key", "get_user_info"):
        monkeypatch.setattr(auth, name, getattr(auth, name).__wrapped__)
    monkeypatch.setattr(auth, "auto_assign_tenants_by_email_domain", lambda *_: False)
    monkeypatch.setattr(auth, "ensure_user_sample_workspace_membership", lambda *_: False)

    async def unexpected_verification(*args, **kwargs):
        pytest.fail("个人密钥不得发往工作台")

    monkeypatch.setattr(httpx.AsyncClient, "post", unexpected_verification)
    app = FastAPI()
    app.add_middleware(auth.TokenMiddleware)
    app.add_middleware(ResponseMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(RequestContextMiddlewareCommon)
    api.install_workbench(app)
    return app, engine, secret, access


@pytest.fixture
def personal(personal_app):
    app, engine, secret, access = personal_app
    calls = []

    @app.get("/api/v1/project-mcp/datasource/accessible/list")
    def projects(request: Request):
        calls.append((request.state.current_user.id, request.state.current_user.tenant_id))
        assert "authorization" not in request.headers and "x-shuzhi-token" not in request.headers
        assert "x-elex-project-id" not in request.headers and "x-shuzhi-tenant-id" not in request.headers
        assert secret not in str(request.headers)
        return [{"id": 7, "name": "本人项目", "configuration": "private"}]

    with rpc_client(app, secret, access) as rpc:
        yield rpc, engine, calls


@contextmanager
def rpc_client(app, secret, access):
    target = urlsplit(App.from_config(Path(api.__file__).with_name("application.json")).mcp_url)
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer " + secret,
        "X-SHUZHI-TENANT-ID": "999",
        "X-SHUZHI-TOKEN": "Bearer forged",
        "X-Elex-Project-Id": "workbench-project",
    }
    with TestClient(app, base_url=f"{target.scheme}://{target.netloc}", headers=headers) as client:
        def rpc(method="tools/list", params=None, **options):
            payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if method != "notifications/initialized":
                payload["id"] = 1
            response = client.post(target.path, json=payload, **options)
            assert secret not in response.text and access not in response.text
            return response

        yield rpc


def test_personal_mcp_connect_and_call(personal):
    rpc, _, calls = personal
    response = rpc("initialize", {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "project-dev-workbench", "version": "1"},
    })
    assert response.status_code == 200
    headers = {"MCP-Protocol-Version": response.json()["result"]["protocolVersion"]}
    assert rpc("notifications/initialized", headers=headers).status_code == 202
    tools = rpc(headers=headers).json()["result"]["tools"]
    assert len(tools) == 6 and "list_datasources" in {tool["name"] for tool in tools}
    assert not calls
    result = rpc("tools/call", {"name": "list_datasources", "arguments": {}}, headers=headers).json()["result"]
    assert not result["isError"] and "本人项目" in str(result) and "private" not in str(result)
    assert calls == [(42, 17)]


@pytest.mark.parametrize("change", [
    "UPDATE sys_apikey SET status = false",
    "DELETE FROM sys_apikey",
    "UPDATE sys_user SET status = 0",
    "UPDATE sys_tenant SET status = 0",
    "UPDATE sys_tenant_user SET status = 0",
    "INSERT INTO sys_apikey (id, access_key, secret_key, create_time, uid, tenant_id, status) "
    "SELECT 2, 'duplicate', secret_key, create_time, uid, tenant_id, status FROM sys_apikey",
])
def test_personal_access_rechecked_on_each_request(personal, change):
    rpc, engine, calls = personal
    assert rpc().status_code == 200
    with engine.begin() as db:
        db.execute(text(change))
    response = rpc("tools/call", {"name": "list_datasources", "arguments": {}})
    assert response.status_code == 401 and response.headers["WWW-Authenticate"] == "Bearer"
    assert not calls


def test_invalid_or_duplicate_authorization(personal):
    rpc, _, _ = personal
    wrong = "Bearer " + secrets.token_urlsafe(32)
    assert rpc(headers={"Authorization": wrong}).status_code == 401
    assert rpc(headers=[("Authorization", wrong), ("Authorization", wrong)]).status_code == 401


def test_personal_key_with_ticket_prefix_stays_local(personal):
    rpc, engine, _ = personal
    secret = "mcp1_" + secrets.token_urlsafe(32)[5:]
    with engine.begin() as db:
        db.execute(text("UPDATE sys_apikey SET secret_key = :key"), {"key": secret})
    assert rpc(headers={"Authorization": "Bearer " + secret}).status_code == 200
    assert rpc().status_code == 401


def test_no_fallback_to_other_workspace(personal, monkeypatch):
    rpc, _, calls = personal

    def fallback(self, request, session, user, *args, **kwargs):
        user.tenant_id = 22
        return user

    monkeypatch.setattr(auth.TokenMiddleware, "_attach_tenant", fallback)
    result = rpc("tools/call", {"name": "list_datasources", "arguments": {}}).json()["result"]
    assert result["isError"] and not calls
