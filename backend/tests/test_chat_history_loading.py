"""
脚本说明：这个脚本验证聊天历史加载只读取已保存快照，不在默认详情接口里重跑业务 SQL。
"""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlmodel import Session

from apps.chat.curd import chat as chat_crud
from apps.chat.models.chat_model import (
    Chat,
    ChatLog,
    ChatRecord,
    OperationEnum,
    TypeEnum,
)
from apps.system.schemas.system_schema import UserInfoDTO


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "TEXT"


class _FakeResult:
    """
    类说明：_FakeResult 模拟 SQLAlchemy 查询结果，供历史加载测试使用。
    """

    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    """
    类说明：_FakeSession 只实现 get_chat_with_records 本测试路径需要的最小数据库接口。
    """

    def __init__(self):
        self._execute_calls = 0

    def get(self, model, obj_id):
        if getattr(model, "__name__", "") == "Chat":
            return Chat(
                id=obj_id,
                tenant_id=2001,
                create_by=1001,
                create_time=datetime(2026, 6, 30, 20, 0, 0),
                brief="历史会话",
                chat_type="chat",
                datasource=1,
                engine_type="PostgreSQL",
            )
        if getattr(model, "__name__", "") == "CoreDatasource":
            return SimpleNamespace(id=obj_id, name="测试数据源", type="postgresql")
        return None

    def execute(self, _stmt):
        self._execute_calls += 1
        if self._execute_calls == 1:
            cached_data = json.dumps(
                {
                    "fields": ["day", "revenue"],
                    "data": [{"day": "2026-06-30", "revenue": 12.5}],
                }
            )
            cached_predict_data = json.dumps([{"day": "2026-07-01", "revenue": 14.0}])
            return _FakeResult(
                [
                    SimpleNamespace(
                        id=9001,
                        tenant_id=2001,
                        chat_id=8001,
                        create_time=datetime(2026, 6, 30, 20, 1, 0),
                        finish_time=datetime(2026, 6, 30, 20, 1, 5),
                        question="最近 7 天收入",
                        sql_answer="",
                        sql="select day, revenue from fact_payments",
                        datasource=1,
                        chart_answer="",
                        chart='{"type":"line"}',
                        analysis=None,
                        predict=None,
                        datasource_select_answer=None,
                        analysis_record_id=None,
                        predict_record_id=None,
                        regenerate_record_id=None,
                        custom_prompt_id=None,
                        data_skill_id=None,
                        agent_context_snapshot=None,
                        recommended_question=None,
                        first_chat=False,
                        finish=True,
                        error=None,
                        data=cached_data,
                        predict_data=cached_predict_data,
                        sql_reasoning_content=None,
                        chart_reasoning_content=None,
                        analysis_reasoning_content=None,
                        predict_reasoning_content=None,
                    )
                ]
            )
        return _FakeResult([])


class _SingleRecordSession(_FakeSession):
    """
    类说明：_SingleRecordSession 用一条自定义聊天记录测试历史脱敏分支。
    """

    def __init__(self, row):
        super().__init__()
        self._row = row

    def execute(self, _stmt):
        self._execute_calls += 1
        if self._execute_calls == 1:
            return _FakeResult([self._row])
        return _FakeResult([])


def _user() -> UserInfoDTO:
    return UserInfoDTO(
        id=1001,
        account="history-test",
        name="History Test",
        email="history-test@example.com",
        password="unused",
        tenant_id=2001,
        tenant_role="owner",
        has_workspace=True,
        workspace_status="active",
    )


def _history_row(**overrides):
    """
    是什么：构造 get_chat_with_records 查询出来的最小聊天记录行。
    """
    values = dict(
        id=9002,
        tenant_id=2001,
        chat_id=8001,
        create_time=datetime(2026, 6, 30, 20, 2, 0),
        finish_time=datetime(2026, 6, 30, 20, 2, 5),
        question="测试问题",
        sql_answer="模型生成过程",
        sql=None,
        datasource=1,
        chart_answer=None,
        chart=None,
        analysis=None,
        predict=None,
        datasource_select_answer=None,
        analysis_record_id=None,
        predict_record_id=None,
        regenerate_record_id=None,
        custom_prompt_id=None,
        data_skill_id=None,
        agent_context_snapshot=None,
        recommended_question=None,
        first_chat=False,
        finish=True,
        error=None,
        data=None,
        predict_data=None,
        sql_reasoning_content="模型推理过程",
        chart_reasoning_content=None,
        analysis_reasoning_content=None,
        predict_reasoning_content=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_history_loading_uses_latest_stage_logs_without_duplicate_records(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine("sqlite://")
    Chat.__table__.create(engine)
    ChatRecord.__table__.create(engine)
    ChatLog.__table__.create(engine)

    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    with Session(engine) as session:
        session.add(
            Chat(
                id=8002,
                tenant_id=2001,
                create_by=1001,
                create_time=datetime(2026, 7, 31, 13, 15, 0),
                brief="SQL 重试会话",
                chat_type="chat",
                datasource=None,
                engine_type="PostgreSQL",
            )
        )
        session.add(
            ChatRecord(
                id=9003,
                tenant_id=2001,
                chat_id=8002,
                create_by=1001,
                create_time=datetime(2026, 7, 31, 13, 15, 55),
                finish_time=datetime(2026, 7, 31, 13, 19, 12),
                datasource=None,
                question="按国家维度分析最近 30 天的安装量与累计回收",
                finish=True,
            )
        )
        stage_logs = [
            (OperationEnum.GENERATE_SQL, "SQL"),
            (OperationEnum.GENERATE_CHART, "图表"),
            (OperationEnum.ANALYSIS, "分析"),
            (OperationEnum.PREDICT_DATA, "预测"),
        ]
        for stage_index, (operation, stage_name) in enumerate(stage_logs):
            for attempt in (1, 2):
                attempt_name = {1: "第一", 2: "第二"}[attempt]
                session.add(
                    ChatLog(
                        id=9101 + stage_index * 2 + attempt - 1,
                        tenant_id=2001,
                        type=TypeEnum.CHAT,
                        operate=operation,
                        pid=9003,
                        reasoning_content=f"{attempt_name}次 {stage_name} 推理",
                        start_time=datetime(2026, 7, 31, 13, 15 + stage_index, attempt),
                        finish_time=datetime(2026, 7, 31, 13, 16 + stage_index, attempt),
                        local_operation=False,
                        error=False,
                    )
                )
        session.commit()

        chat_info = chat_crud.get_chat_with_records(
            session=session,
            chart_id=8002,
            current_user=_user(),
            current_assistant=None,
            with_data=False,
        )
        selected = chat_crud.get_chat_with_records(session, 8002, _user(), None, record_id=9003)
        missing = chat_crud.get_chat_with_records(session, 8002, _user(), None, record_id=9004)
        assert [record["id"] for record in selected.records] == [9003]
        assert missing.records == []

    assert len(chat_info.records) == 1
    assert chat_info.records[0]["id"] == 9003
    assert chat_info.records[0]["sql_answer"] == "第二次 SQL 推理"
    assert chat_info.records[0]["chart_answer"] == "第二次 图表 推理"
    assert chat_info.records[0]["analysis_thinking"] == "第二次 分析 推理"
    assert chat_info.records[0]["predict"] == "第二次 预测 推理"


def test_default_history_loading_uses_cached_data_without_executing_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    是什么：验证默认历史详情接口不会因为记录里有 SQL 就实时执行 SQL。
    """

    def _unexpected_live_data(*_args, **_kwargs):
        raise AssertionError("默认历史加载不应执行历史 SQL")

    monkeypatch.setattr(chat_crud, "get_chart_data_with_user", _unexpected_live_data)
    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_SingleRecordSession(_history_row(
            sql="select day, revenue from fact_payments",
            data=json.dumps({
                "fields": ["day", "revenue"],
                "data": [{"day": "2026-06-30", "revenue": 12.5}],
            }),
            analysis="旧分析结论",
            predict="旧预测结论",
            predict_data=json.dumps([{"day": "2026-07-01", "revenue": 14.0}]),
        )),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    assert len(chat_info.records) == 1
    assert chat_info.records[0]["data"] == {
        "fields": ["day", "revenue"],
        "data": [{"day": "2026-06-30", "revenue": 12.5}],
    }
    assert chat_info.records[0]["predict_data"] == [{"day": "2026-07-01", "revenue": 14.0}]


def test_history_refresh_check_ignores_applicable_column_permissions(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _history_row(sql="select order_id from orders", datasource=1)
    current_user = SimpleNamespace(
        id=2, isAdmin=False, system_role="viewer", tenant_id=1, tenant_role="member"
    )
    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        chat_crud,
        "validate_sql_scope",
        lambda *_args, **_kwargs: ([], {"orders"}, {}),
    )
    monkeypatch.setattr(
        chat_crud,
        "has_applicable_row_permissions",
        lambda *_args, **_kwargs: False,
        raising=False,
    )

    assert chat_crud._record_requires_live_data_for_current_permissions(
        _FakeSession(),
        current_user,
        row,
    ) is False


def test_history_refresh_check_detects_applicable_row_permissions(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _history_row(sql="select order_id from orders", datasource=1)
    current_user = SimpleNamespace(
        id=2, isAdmin=False, system_role="viewer", tenant_id=1, tenant_role="member"
    )
    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        chat_crud,
        "validate_sql_scope",
        lambda *_args, **_kwargs: ([], {"orders"}, {}),
    )
    monkeypatch.setattr(
        chat_crud,
        "has_applicable_row_permissions",
        lambda *_args, **_kwargs: True,
        raising=False,
    )

    assert chat_crud._record_requires_live_data_for_current_permissions(
        _FakeSession(),
        current_user,
        row,
    ) is True


def test_default_history_loading_skips_saved_record_projection_for_normal_cached_data(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：默认历史回放已有正常图表快照时，只展示保存结果，不重新做埋点复核投影。
    """

    def _unexpected_projection(*_args, **_kwargs):
        raise AssertionError("默认历史回放正常缓存数据时不应做埋点复核投影")

    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(chat_crud, "_saved_record_missing_event_projection", _unexpected_projection)

    chat_info = chat_crud.get_chat_with_records(
        session=_FakeSession(),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    assert len(chat_info.records) == 1
    assert chat_info.records[0]["chart"] == '{"type":"line"}'
    assert chat_info.records[0]["analysis_notice"] is None
    assert chat_info.records[0]["data"] == {
        "fields": ["day", "revenue"],
        "data": [{"day": "2026-06-30", "revenue": 12.5}],
    }


def test_default_history_loading_drops_stale_event_notice_analysis_for_normal_cached_data(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：正常缓存数据不再复核埋点时，也不能把旧 analysis JSON 里的待确认提示带回前端。
    """
    cached_data = json.dumps(
        {
            "fields": ["渠道", "新增用户数"],
            "data": [{"渠道": "Facebook", "新增用户数": 46375}],
        },
        ensure_ascii=False,
    )
    stale_analysis = json.dumps(
        {
            "content": "未能确认 UserRegister 埋点是否存在，相关数值可能受数据源状态影响。",
            "reasoning_content": "",
            "notice": {
                "notice_type": "data_scope_gap",
                "severity": "warning",
                "reason": "event_existence_unknown",
                "items": ["UserRegister"],
            },
        },
        ensure_ascii=False,
    )

    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_SingleRecordSession(
            _history_row(
                sql="select channel, users from event where event = 'UserRegister'",
                chart='{"type":"column"}',
                data=cached_data,
                analysis=stale_analysis,
            )
        ),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    record = chat_info.records[0]
    assert record["analysis"] is None
    assert record["analysis_notice"] is None
    assert record["data"]["data"] == [{"渠道": "Facebook", "新增用户数": 46375}]


def test_lightweight_history_loading_omits_cached_data_and_skips_heavy_projection(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：验证轻量历史详情只返回记录元信息，把图表数据交给前端逐条后台加载。
    """

    def _unexpected_live_requirement(*_args, **_kwargs):
        raise AssertionError("轻量历史加载不应做行权限实时数据判定")

    def _unexpected_projection(*_args, **_kwargs):
        raise AssertionError("轻量历史加载不应做保存结果投影清洗")

    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        chat_crud,
        "_record_requires_live_data_for_current_permissions",
        _unexpected_live_requirement,
    )
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(chat_crud, "_saved_record_missing_event_projection", _unexpected_projection)

    chat_info = chat_crud.get_chat_with_records(
        session=_FakeSession(),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
        include_record_data=False,
    )

    assert len(chat_info.records) == 1
    assert chat_info.records[0]["chart"] == '{"type":"line"}'
    assert chat_info.records[0]["data"] is None
    assert chat_info.records[0]["predict_data"] is None


def test_history_loading_refreshes_cached_data_when_row_permissions_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    是什么：验证当前用户命中行权限时，默认历史详情返回按当前权限重新执行的数据。
    """
    live_calls = []

    def _live_data(*_args, **_kwargs):
        live_calls.append(True)
        return {
            "status": "success",
            "fields": ["day", "revenue"],
            "data": [{"day": "2026-06-30", "revenue": 8.0}],
        }

    monkeypatch.setattr(chat_crud, "get_chart_data_with_user", _live_data)
    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_FakeSession(),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    assert len(chat_info.records) == 1
    assert live_calls == [True]
    assert chat_info.records[0]["data"]["status"] == "success"
    assert chat_info.records[0]["data"]["data"] == [{"day": "2026-06-30", "revenue": 8.0}]
    assert chat_info.records[0]["error"] is None
    assert chat_info.records[0]["analysis"] is None
    assert chat_info.records[0]["predict"] is None
    assert chat_info.records[0]["predict_data"] is None


def test_history_loading_preserves_business_error_without_sql_when_scrubbed(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：生成阶段的业务失败没有 SQL/数据结果时，历史记录应展示原始业务提示而不是权限错误。
    """
    message = (
        "DAU/PDAU 趋势不能使用 fact_events 事件明细直接替代活跃或付费口径。"
        "请按本 Data Skill 使用 fact_sessions 计算 DAU，使用 fact_payments 的成功净收入订单计算 PDAU。"
    )

    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_SingleRecordSession(_history_row(error=message)),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    record = chat_info.records[0]
    assert record["error"] == message
    assert record["data"] is None
    assert record["sql"] is None
    assert record["sql_answer"] is None


def test_history_loading_still_scrubs_sql_record_when_permission_denied(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：真正带 SQL 或结果缓存的记录权限失效时，仍然不能泄露历史数据。
    """
    cached_data = json.dumps(
        {
            "fields": ["day", "revenue"],
            "data": [{"day": "2026-06-30", "revenue": 12.5}],
        }
    )

    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_SingleRecordSession(
            _history_row(
                sql="select day, revenue from fact_payments",
                error="原始 SQL 错误",
                data=cached_data,
            )
        ),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    record = chat_info.records[0]
    assert record["error"] == "没有查看权限"
    assert record["data"]["status"] == "failed"
    assert record["data"]["error_type"] == "permission_denied"
    assert record["sql"] is None
    assert record["sql_answer"] is None


def test_history_loading_hides_saved_chart_for_missing_event_notice(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：旧记录已保存为缺失埋点业务提示时，历史回放仍会清掉不应展示的 chart。
    """
    notice = {
        "notice_type": "data_scope_gap",
        "severity": "warning",
        "reason": "missing_event",
        "items": ["dragon_summon_success"],
        "removed_fields": [],
    }
    business_data = {
        "status": "business_notice",
        "error_type": "missing_event",
        "fields": [],
        "data": [],
        "message": "当前数据源缺少 dragon_summon_success 埋点数据。",
        "notice": notice,
    }
    cached_data = json.dumps(business_data, ensure_ascii=False)

    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        chat_crud,
        "_saved_record_missing_event_projection",
        lambda **_kwargs: chat_crud._SavedRecordBusinessProjection(
            data=business_data,
            clear_chart=True,
            analysis=business_data["message"],
            analysis_notice=notice,
        ),
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_SingleRecordSession(
            _history_row(
                sql="select count(*) as 触发次数 from fact_events where event_name = 'dragon_summon_success'",
                chart='{"type":"metric","axis":{"y":[{"value":"触发次数"},{"value":"触发人数"}]}}',
                data=cached_data,
            )
        ),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    record = chat_info.records[0]
    assert record["chart"] is None
    assert record["data"]["status"] == "business_notice"
    assert record["data"]["fields"] == []
    assert record["analysis"] == "当前数据源缺少 dragon_summon_success 埋点数据。"
    assert record["analysis_notice"]["reason"] == "missing_event"


def test_history_loading_does_not_preserve_permission_error_without_sql(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是什么：没有 SQL 的记录如果原始错误就是权限问题，也必须继续显示统一权限提示。
    """
    monkeypatch.setattr(chat_crud, "has_datasource_access", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(chat_crud, "_record_allowed_by_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(chat_crud, "_record_requires_live_data_for_current_permissions", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        chat_crud,
        "_source_record_requires_live_data_for_current_permissions",
        lambda *_args, **_kwargs: False,
    )

    chat_info = chat_crud.get_chat_with_records(
        session=_SingleRecordSession(_history_row(error="当前用户无权访问项目 1")),
        chart_id=8001,
        current_user=_user(),
        current_assistant=None,
        with_data=False,
    )

    record = chat_info.records[0]
    assert record["error"] == "没有查看权限"
    assert record["data"]["error_type"] == "permission_denied"
