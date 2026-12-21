"""用真实 MCP stdio 客户端和本机模拟业务 API 验证问数流程。"""

import asyncio
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import jwt
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from apps.mcp import server


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in ("TOKEN", "TENANT_ID", "ACCESS_KEY", "SECRET_KEY", "API_URL"):
        monkeypatch.delenv(f"SHUZHI_{key}", raising=False)


def test_credentials(monkeypatch):
    with pytest.raises(ToolError, match="SHUZHI_TOKEN"):
        server._headers()
    secret = "test-only-" * 4
    monkeypatch.setenv("SHUZHI_ACCESS_KEY", "test-key")
    monkeypatch.setenv("SHUZHI_SECRET_KEY", secret)
    monkeypatch.setenv("SHUZHI_TENANT_ID", "27")
    headers = server._headers()
    scheme, signature = headers["X-SHUZHI-ASK-TOKEN"].split()
    assert scheme == "sk"
    assert secret not in str(headers)
    payload = jwt.decode(signature, secret, algorithms=["HS256"])
    assert payload["access_key"] == "test-key"
    assert payload["tenant_id"] == 27
    assert 0 < payload["exp"] - time.time() <= 60
    monkeypatch.setenv("SHUZHI_TOKEN", "second-identity")
    with pytest.raises(ToolError, match="一种认证"):
        server._headers()


@pytest.mark.parametrize("base", ["http://example.org/api/v1", "https://user:password@example.org"])
def test_refuse_unsafe_api_url(monkeypatch, base):
    monkeypatch.setenv("SHUZHI_API_URL", base)
    with pytest.raises(ToolError, match="SHUZHI_API_URL"):
        asyncio.run(server.list_datasources())


def test_stdio_workflow():
    requests = []
    replies = iter(
        [
            (200, [{"id": 7, "name": "项目", "configuration": "private"}]),
            (200, [{"id": 21, "brief": "会话"}]),
            (200, {"id": 21}),
            (200, {"status": "pending", "record_id": 42}),
            (200, {"status": "running"}),
            (200, {"records": [{"id": 41, "first_chat": True}, {"id": 42, "question": "昨日新增？"}]}),
            (200, {"status": "succeeded"}),
            (
                200,
                {
                    "records": [
                        {
                            "id": 42,
                            "finish": True,
                            "sql_answer": "private",
                            "analysis_thinking": "private",
                            "data": {"fields": ["新增"], "data": [{"新增": 3}, {"新增": 5}], "limit": 2},
                        }
                    ]
                },
            ),
            (200, {"status": "succeeded"}),
            (200, {"records": [{"id": 42, "finish": True, "error": "private"}]}),
            (403, "private"),
        ]
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.command, self.path, json.loads(body) if body else None))
            assert self.headers["X-SHUZHI-TOKEN"] == "Bearer test-token"
            assert self.headers["X-SHUZHI-TENANT-ID"] == "27"
            status, data = next(replies)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"code": 0, "data": data, "msg": None}).encode())

        do_POST = do_GET

    async def run(port):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "apps.mcp.server"],
            cwd=Path(__file__).resolve().parents[1],
            env={
                "SHUZHI_API_URL": f"http://127.0.0.1:{port}/api/v1",
                "SHUZHI_TOKEN": "test-token",
                "SHUZHI_TENANT_ID": "27",
            },
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == {
                "list_datasources",
                "list_chats",
                "start_chat",
                "ask_question",
                "get_chat_history",
                "get_result",
            }
            assert all("token" not in str(t.inputSchema) for t in tools.values())
            assert not tools["ask_question"].annotations.readOnlyHint

            async def call(name, **kwargs):
                reply = await client.call_tool(name, kwargs)
                assert not reply.isError, reply.content
                assert "private" not in str(reply)
                return reply.structuredContent

            assert (await call("list_datasources"))["items"][0]["name"] == "项目"
            assert (await call("list_chats", datasource_id=7))["items"][0]["id"] == 21
            assert (await call("start_chat", datasource_id=7))["chat_id"] == 21
            assert (await client.call_tool("ask_question", {"chat_id": 21, "question": " "})).isError
            task = await call("ask_question", chat_id=21, question="昨日新增？", data_skill_id=8)
            ids = {"chat_id": 21, "record_id": task["record_id"]}
            assert (await call("get_result", **ids))["status"] == "running"
            assert (await call("get_chat_history", chat_id=21))["total"] == 1
            page = await call("get_result", **ids, limit=1)
            assert page["items"] == [{"新增": 3}]
            assert page["next_offset"] == 1
            assert page["source_limit"] == 2
            for name, arguments in [("get_result", ids), ("list_datasources", {})]:
                error = await client.call_tool(name, arguments)
                assert error.isError and "private" not in str(error)

    with HTTPServer(("127.0.0.1", 0), Handler) as api:
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(run(api.server_port))
        finally:
            api.shutdown()
            thread.join()

    assert requests[:8] == [
        ("GET", "/api/v1/project-mcp/datasource/accessible/list", None),
        ("GET", "/api/v1/project-mcp/chat/list?datasource_id=7", None),
        ("POST", "/api/v1/project-mcp/chat/start", {"datasource": 7, "origin": 1}),
        (
            "POST",
            "/api/v1/project-mcp/chat/question/task?finish_step=2",
            {"chat_id": 21, "question": "昨日新增？", "data_skill_id": 8},
        ),
        ("GET", "/api/v1/project-mcp/chat/record/42/task?chat_id=21", None),
        ("GET", "/api/v1/project-mcp/chat/21?include_record_data=false", None),
        ("GET", "/api/v1/project-mcp/chat/record/42/task?chat_id=21", None),
        ("GET", "/api/v1/project-mcp/chat/21?include_record_data=true&record_id=42", None),
    ]
    assert len(requests) == 11
