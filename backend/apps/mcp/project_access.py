"""MCP 只允许显式加入的项目。网页的工作空间默认查看权不适用于此通道。"""

from fastapi import HTTPException
from sqlmodel import Session, select

from apps.chat.models.chat_model import Chat, ChatRecord
from apps.datasource.crud.permission import get_accessible_datasource_ids, has_datasource_access
from apps.datasource.models.datasource import CoreDatasource, CoreDatasourceUser
from apps.system.crud.tenant import user_belongs_to_tenant
from apps.system.schemas.access_context import require_current_tenant_id
from apps.system.schemas.business_access import ensure_chatbi_business_user
from apps.system.schemas.system_schema import UserInfoDTO


def _denied() -> HTTPException:
    return HTTPException(status_code=403, detail="请确认本人已加入该智数项目且有权访问该会话。")


def _memberships(user: UserInfoDTO):
    return select(CoreDatasourceUser.ds_id).where(CoreDatasourceUser.user_id == user.id)


def member_projects(session: Session, user: UserInfoDTO):
    ensure_chatbi_business_user(user)
    visible = get_accessible_datasource_ids(session, user)
    statement = select(CoreDatasource).where(
        CoreDatasource.id.in_(visible),
        CoreDatasource.id.in_(_memberships(user)),
    ).order_by(CoreDatasource.name)
    return session.exec(statement).all()


def require_project(session: Session, user: UserInfoDTO, datasource_id: int | None) -> int:
    ensure_chatbi_business_user(user)
    if not datasource_id or not has_datasource_access(session, user, datasource_id):
        raise _denied()
    membership = _memberships(user).where(CoreDatasourceUser.ds_id == datasource_id)
    if session.exec(membership).first() is None:
        raise _denied()
    return datasource_id


def require_chat_project(
    session: Session, user: UserInfoDTO, chat_id: int, *, record_id: int | None = None,
    initial_project_id: int | None = None,
) -> int:
    tenant = require_current_tenant_id(user)
    chat = session.get(Chat, chat_id)
    if not chat or chat.tenant_id != tenant or chat.create_by != user.id:
        raise _denied()
    # 旧 MCP 可先创建空会话，首次提问必须选定项目，禁止自动从工作空间挑选。
    project = require_project(session, user, chat.datasource or initial_project_id)
    if initial_project_id is not None and initial_project_id != project:
        raise _denied()
    # 历史和追问会读取整段上下文，不能仅检查会话当前指向的项目。
    mismatched_record = session.exec(select(ChatRecord.id).where(
        ChatRecord.chat_id == chat_id,
        ChatRecord.tenant_id == tenant,
        ChatRecord.datasource != project,
    ).limit(1)).first()
    if mismatched_record is not None:
        raise _denied()
    if record_id is not None:
        record = session.exec(select(ChatRecord.id).where(
            ChatRecord.id == record_id,
            ChatRecord.chat_id == chat_id,
            ChatRecord.tenant_id == tenant,
            ChatRecord.create_by == user.id,
            ChatRecord.datasource == project,
        )).first()
        if record is None:
            raise _denied()
    return project


def require_queued_project(session: Session, user: UserInfoDTO, payload: dict) -> None:
    # 排队期间可能已移除成员。只能执行入队时服务端核定的项目。
    tenant = require_current_tenant_id(user)
    if user.status != 1 or not user_belongs_to_tenant(session, user.id, tenant):
        raise _denied()
    project = require_chat_project(session, user, payload["chat_id"], record_id=payload["record_id"])
    if project != payload["mcp_datasource_id"]:
        raise _denied()
