"""使用同一工作空间和账号对照 MCP 与网页权限，不连接真实数据源和模型。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlmodel import Session, SQLModel

from apps.chat import tasks
from apps.chat.api import chat
from apps.chat.models.chat_model import Chat, ChatLog, ChatRecord, McpDs, McpQuestion
from apps.datasource.models.datasource import CoreDatasourceUser
from apps.mcp import mcp, project_api
from apps.system.schemas import permission
from common.core.db import get_session
from common.core.deps import get_current_user
from test_datasource_permission_roles import _datasource, _engine_with_permission_tables


@compiles(JSONB, "sqlite")
def _sqlite_json(_type, _compiler, **_kwargs):
    return "JSON"


@pytest.fixture
def workspace(monkeypatch):
    engine = _engine_with_permission_tables()
    SQLModel.metadata.create_all(engine, tables=[Chat.__table__, ChatRecord.__table__, ChatLog.__table__])
    user = SimpleNamespace(
        id=2, tenant_id=1, tenant_role="member", isAdmin=False, status=1, language="zh-CN",
    )
    with Session(engine) as session:
        session.add_all([_datasource(1), _datasource(2), _datasource(3, tenant_id=2)])
        session.add_all([
            CoreDatasourceUser(ds_id=1, user_id=2, role="viewer"),
            CoreDatasourceUser(ds_id=2, user_id=3, role="editor"),
            CoreDatasourceUser(ds_id=3, user_id=2, role="editor"),
        ])
        for ident, owner, project in [(11, 2, 1), (12, 2, 2), (13, 3, 1), (14, 2, 3)]:
            session.add(Chat(
                id=ident, create_by=owner, tenant_id=1, datasource=project,
                engine_type="pg", create_time=datetime(2026, 1, 1), brief="历史会话",
            ))
            session.add(ChatRecord(
                id=ident + 10, chat_id=ident, create_by=owner, tenant_id=1,
                datasource=project, question="历史问题", finish=True,
            ))
        session.commit()

    def database():
        with Session(engine) as session:
            yield session

    async def current_user(request: Request):
        request.state.current_user = user
        return user

    monkeypatch.setattr(permission, "engine", engine)
    app = FastAPI()
    app.add_middleware(permission.RequestContextMiddleware)
    app.dependency_overrides[get_session] = database
    app.dependency_overrides[get_current_user] = current_user
    app.include_router(chat.router)
    app.include_router(project_api.router)
    with TestClient(app) as client:
        yield client, engine, user
    engine.dispose()


def test_only_explicit_members_appear_even_for_workspace_admin(workspace):
    client, _, user = workspace
    for user.tenant_role in ("member", "admin"):
        response = client.get("/project-mcp/datasource/accessible/list")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()] == [1]
        assert "configuration" not in response.json()[0]
        assert client.get("/project-mcp/chat/list?datasource_id=2").status_code == 403
        assert client.get("/project-mcp/chat/list?datasource_id=3").status_code == 403
        assert client.get("/project-mcp/chat/13").status_code == 403
        assert client.get("/project-mcp/chat/14").status_code == 403
    assert client.get("/project-mcp/chat/list").status_code == 422


def test_revocation_blocks_all_tools_and_keeps_web_access(workspace):
    client, engine, _ = workspace
    assert [c["id"] for c in client.get("/project-mcp/chat/list?datasource_id=1").json()] == [11]
    history = client.get("/project-mcp/chat/11?include_record_data=false")
    assert history.status_code == 200
    assert history.json()["records"][0]["question"] == "历史问题"
    assert client.get("/project-mcp/chat/record/21/task?chat_id=11").json()["status"] == "succeeded"
    assert client.get("/project-mcp/chat/record/22/task?chat_id=11").status_code == 403
    assert client.get("/project-mcp/chat/11?record_id=22").status_code == 403
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM core_datasource_user WHERE ds_id=1 AND user_id=2"))
    assert client.get("/project-mcp/datasource/accessible/list").json() == []
    assert client.get("/project-mcp/chat/list?datasource_id=1").status_code == 403
    assert client.post("/project-mcp/chat/start", json={"datasource": 1, "origin": 1}).status_code == 403
    assert client.get("/project-mcp/chat/11?include_record_data=false").status_code == 403
    assert client.get("/project-mcp/chat/11?include_record_data=true&record_id=21").status_code == 403
    assert client.get("/project-mcp/chat/record/21/task?chat_id=11").status_code == 403
    body = {"chat_id": 11, "question": "新增人数"}
    assert client.post("/project-mcp/chat/question/task", json=body).status_code == 403
    assert [c["id"] for c in client.get("/chat/list?datasource_id=1").json()] == [11]
    assert client.get("/chat/record/21/task").status_code == 200


def test_queued_questions_recheck_membership_only_for_mcp(workspace, monkeypatch):
    client, engine, user = workspace
    enqueue = AsyncMock(return_value={"id": "test", "status": "pending"})
    model = SimpleNamespace(init_record=lambda session: session.get(ChatRecord, 21))
    monkeypatch.setattr(chat.LLMService, "create", AsyncMock(return_value=model))
    monkeypatch.setattr(chat, "enqueue_task", enqueue)
    monkeypatch.setattr(chat, "register_builtin_tasks", lambda: None)
    monkeypatch.setattr(chat, "_tenant_rate_limit_response", AsyncMock(return_value=None))
    monkeypatch.setattr(chat, "bind_chat_record_task", AsyncMock())
    body = {"chat_id": 11, "question": "日活"}
    assert client.post("/chat/question/task", json=body).status_code == 200
    assert "mcp_datasource_id" not in enqueue.await_args.args[1]
    assert client.post("/project-mcp/chat/question/task", json=body).status_code == 200
    payload = enqueue.await_args.args[1]
    assert payload["mcp_datasource_id"] == 1
    monkeypatch.setattr(tasks, "engine", engine)
    monkeypatch.setattr(tasks, "_load_task_user", lambda *args: user)
    monkeypatch.setattr(tasks, "append_chat_task_event", AsyncMock())
    monkeypatch.setattr(tasks, "bind_chat_record_task", AsyncMock())
    model.set_record = lambda record: setattr(model, "record", record)
    model.run_task = lambda **kwargs: iter(["已执行"])
    assert asyncio.run(tasks.smart_qa_task(payload))["record_id"] == 21
    tasks.append_chat_task_event.assert_awaited_once()
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM core_datasource_user WHERE ds_id=1 AND user_id=2"))
    chat.LLMService.create.reset_mock()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(tasks.smart_qa_task(payload))
    assert exc.value.status_code == 403
    chat.LLMService.create.assert_not_called()
    with Session(engine) as session:
        assert "已加入" in session.get(ChatRecord, 21).error


def test_legacy_project_tools_use_the_same_membership(workspace, monkeypatch):
    _, engine, user = workspace
    monkeypatch.setattr(mcp, "get_user", lambda *_: user)
    answer = AsyncMock(return_value="已提交")
    monkeypatch.setattr(mcp, "question_answer_inner", answer)
    with Session(engine) as session:
        items = asyncio.run(mcp.datasource_list(session, None, McpDs(token="test")))
        assert [item["id"] for item in items] == [1]
        allowed = McpQuestion(token="test", chat_id=11, question="日活")
        assert asyncio.run(mcp.mcp_question(session, None, allowed)) == "已提交"
        for ident, project in [(11, 2), (12, 1), (12, None)]:
            question = McpQuestion(token="test", chat_id=ident, datasource_id=project, question="日活")
            with pytest.raises(HTTPException) as exc:
                asyncio.run(mcp.mcp_question(session, None, question))
            assert exc.value.status_code == 403
        answer.assert_awaited_once()
