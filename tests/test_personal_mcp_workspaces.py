"""同一把个人密钥跨工作空间使用六个工具，覆盖独占、共享项目及权限变动。"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import JSON, Integer, MetaData, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Session

from apps.chat import tasks
from apps.chat.api import chat
from apps.chat.models.chat_model import Chat, ChatLog, ChatRecord
from apps.datasource.models.datasource import CoreDatasource, CoreDatasourceTenantBinding, CoreDatasourceUser
from apps.mcp import project_api
from apps.mcp.project_access import require_queued_project
from apps.mcp.server import api_key_signature
from apps.system.models.tenant import TenantModel, TenantSecurityPolicyModel, TenantUserModel
from apps.system.schemas import permission
from common.audit.schemas.logger_decorator import SystemLogger
from common.core.db import get_session
from test_personal_mcp import personal_app as personal_app, rpc_client, setup as setup


@pytest.fixture
def spaces(personal_app, monkeypatch):
    app, engine, secret, access = personal_app
    metadata = MetaData()
    for model in (CoreDatasource, CoreDatasourceUser, CoreDatasourceTenantBinding, TenantSecurityPolicyModel,
                  Chat, ChatRecord, ChatLog):
        # SQLite 的自增主键必须是 INTEGER。只调整测试库副本。
        table = model.__table__.to_metadata(metadata)
        table.c.id.type = Integer()
        for column in table.c:
            if isinstance(column.type, JSONB):
                column.type = JSON()
    metadata.create_all(engine)
    with Session(engine) as db:
        db.get(TenantModel, 17).public_id = "WSHOME"
        for tid in (18, 19, 20):
            db.add(TenantModel(id=tid, public_id=f"WS{tid}", name=f"空间{tid}"))
        for tid in (18, 19):
            db.add(TenantUserModel(id=tid + 100, tenant_id=tid, user_id=42, role="admin" if tid == 18 else "member"))
        for project, tid in [(1, 17), (2, 18), (3, 18), (4, 20)]:
            db.add(CoreDatasource(id=project, name="同名项目", tenant_id=tid, type="pg", type_name="pg",
                                  configuration="private"))
            if project != 3:
                db.add(CoreDatasourceUser(id=project, ds_id=project, user_id=42, role="viewer"))
        for ident, owner, tid, ds in [(11, 42, 17, 1), (12, 42, 18, 2), (13, 43, 18, 2), (14, 42, 18, 3)]:
            db.add(Chat(id=ident, create_by=owner, tenant_id=tid, datasource=ds, brief=f"会话{ident}",
                        engine_type="pg", create_time=datetime(2026, 1, 1)))
            db.add(ChatRecord(id=ident + 10, chat_id=ident, create_by=owner, tenant_id=tid, datasource=ds,
                              question=f"问题{ident}", finish=True, analysis="查询完成"))
        db.commit()

    def database():
        with Session(engine) as db:
            yield db

    monkeypatch.setattr(permission, "engine", engine)
    monkeypatch.setattr(SystemLogger, "create_log_record", AsyncMock())
    app.dependency_overrides[get_session] = database
    app.include_router(project_api.router, prefix="/api/v1")
    return app, engine, secret, access


@pytest.fixture
def tools(spaces):
    app, engine, secret, access = spaces
    with rpc_client(app, secret, access) as rpc:
        def call(name, *, denied=False, **arguments):
            response = rpc("tools/call", {"name": name, "arguments": arguments})
            assert response.status_code == 200
            result = response.json()["result"]
            assert result["isError"] is denied, result
            return result["content"][0]["text"] if denied else result["structuredContent"]

        yield call, engine


def test_catalog_and_history_only_include_joined_projects(tools):
    call, _ = tools
    catalog = call("list_datasources", limit=1)
    assert catalog["total"] == 2 and catalog["next_offset"] == 1
    items = catalog["items"] + call("list_datasources", offset=1)["items"]
    assert {(row["id"], row["workspace_name"], row["workspace_id"]) for row in items} == {
        (1, "密钥空间", "WSHOME"), (2, "空间18", "WS18"),
    }
    assert "private" not in str(items)
    assert [item["id"] for item in call("list_chats", datasource_id=2)["items"]] == [12]
    assert call("get_chat_history", chat_id=12)["items"][0]["question"] == "问题12"
    assert call("get_result", chat_id=12, record_id=22)["status"] == "succeeded"
    call("get_result", chat_id=12, record_id=21, denied=True)
    call("get_chat_history", chat_id=13, denied=True)
    call("get_chat_history", chat_id=14, denied=True)
    for project in (3, 4):
        call("list_chats", datasource_id=project, denied=True)
        call("start_chat", datasource_id=project, denied=True)
    call("list_chats", datasource_id=2, workspace_id="WSHOME", denied=True)


def test_shared_project_uses_explicit_workspace_and_chat_keeps_it(tools):
    call, engine = tools
    with Session(engine) as db:
        for tid, project in [(17, 1), (18, 2), (19, 2)]:
            db.add(CoreDatasourceTenantBinding(id=tid, tenant_id=tid, datasource_id=project))
        db.commit()
    items = call("list_datasources")["items"]
    assert {(row["id"], row["workspace_id"]) for row in items} == {(1, "WSHOME"), (2, "WS18"), (2, "WS19")}
    for name in ("start_chat", "list_chats"):
        assert "workspace_id" in call(name, datasource_id=2, denied=True)
    new = call("start_chat", datasource_id=2, workspace_id="WS19")
    assert [row["id"] for row in call("list_chats", datasource_id=2, workspace_id="WS19")["items"]] == [new["chat_id"]]
    assert call("get_chat_history", chat_id=12)["items"][0]["record_id"] == 22
    with Session(engine) as db:
        assert db.get(Chat, new["chat_id"]).tenant_id == 19
        db.delete(db.get(CoreDatasourceTenantBinding, 18))
        db.commit()
    call("get_chat_history", chat_id=12, denied=True)


def test_question_is_queued_in_the_chat_workspace(tools, monkeypatch):
    call, engine = tools
    enqueue = AsyncMock(return_value={"id": "test", "status": "pending"})
    model = SimpleNamespace(init_record=lambda session: session.get(ChatRecord, 22))
    monkeypatch.setattr(chat.LLMService, "create", AsyncMock(return_value=model))
    monkeypatch.setattr(chat, "enqueue_task", enqueue)
    monkeypatch.setattr(chat, "register_builtin_tasks", lambda: None)
    monkeypatch.setattr(chat, "_tenant_rate_limit_response", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "bind_chat_record_task", AsyncMock())
    call("ask_question", chat_id=14, question="无权", denied=True)
    enqueue.assert_not_awaited()
    assert call("ask_question", chat_id=12, question="日活")["record_id"] == 22
    payload = enqueue.await_args.args[1]
    assert (payload["tenant_id"], payload["tenant_role"], payload["mcp_datasource_id"]) == (18, "admin", 2)
    assert enqueue.await_args.kwargs["tenant_id"] == 18
    with Session(engine) as db:
        user = tasks._load_task_user(db, payload, 18)
        db.execute(text("UPDATE sys_tenant_user SET role='member' WHERE tenant_id=18"))
        require_queued_project(db, user, payload)
        assert user.workspace_role == "member"
        db.execute(text("UPDATE sys_tenant SET status=0 WHERE id=18"))
        with pytest.raises(HTTPException) as denied:
            require_queued_project(db, user, payload)
        assert denied.value.status_code == 403


@pytest.mark.parametrize("change", [
    "UPDATE sys_tenant SET status=0 WHERE id=18",
    "UPDATE sys_tenant_user SET status=0 WHERE tenant_id=18",
    "DELETE FROM core_datasource_user WHERE ds_id=2",
])
def test_revocation_removes_project_and_blocks_prior_chat(tools, change):
    call, engine = tools
    assert call("list_datasources")["total"] == 2
    with engine.begin() as db:
        db.execute(text(change))
    assert [item["id"] for item in call("list_datasources")["items"]] == [1]
    call("list_chats", datasource_id=2, denied=True)
    call("get_chat_history", chat_id=12, denied=True)
    call("ask_question", chat_id=12, question="日活", denied=True)
    call("get_result", chat_id=12, record_id=22, denied=True)


def test_workspace_sso_policy_is_enforced_separately(tools):
    call, engine = tools
    with Session(engine) as db:
        db.execute(text("UPDATE sys_user SET origin=0 WHERE id=42"))
        db.add(TenantSecurityPolicyModel(id=8, tenant_id=18, sso_required=True))
        db.commit()
    assert [item["id"] for item in call("list_datasources")["items"]] == [1]
    call("list_chats", datasource_id=2, denied=True)
    call("get_chat_history", chat_id=12, denied=True)


def test_normal_api_signature_stays_in_issuer_workspace(spaces):
    app, _, secret, access = spaces
    headers = {"X-SHUZHI-ASK-TOKEN": api_key_signature(access, secret, 17), "shuzhi.personal_mcp": "1"}
    with TestClient(app, headers=headers) as client:
        prefix = "/api/v1/project-mcp"
        items = client.get(prefix + "/datasource/accessible/list").json()["data"]
        assert [item["id"] for item in items] == [1] and "workspace_id" not in items[0]
        assert client.get(prefix + "/chat/list?datasource_id=2").status_code == 403
        assert client.get(prefix + "/chat/list?datasource_id=2", headers={"X-SHUZHI-TENANT-ID": "18"}).status_code == 401
