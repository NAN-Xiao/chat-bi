"""个人 MCP 始终验证密钥来源，按目标项目或本人会话解析实际工作空间。"""

import hashlib
from dataclasses import dataclass, field

from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import LargeBinary, cast
from sqlmodel import Session, func, select

from apps.chat.models.chat_model import Chat
from apps.datasource.crud.binding import list_bound_tenant_ids_for_datasource
from apps.mcp.project_access import joined_project
from apps.mcp.server import ToolTarget, api_key_signature
from apps.system.crud.tenant import (
    TenantContext, list_user_tenant_memberships, normalize_tenant_role, user_belongs_to_tenant,
    validate_tenant_security_policy,
)
from apps.system.crud.user import is_platform_admin
from apps.system.models.system_model import ApiKeyModel
from apps.system.models.tenant import TenantModel
from apps.system.models.user import UserModel


@dataclass(frozen=True)
class PersonalAccess:
    uid: int
    signature: str = field(repr=False)


def verify_personal_key(db: Session, secret: str) -> PersonalAccess:
    # PostgreSQL 只接收摘要，避免将明文密钥写入 SQL 参数或异常记录。
    # secret_key 没有唯一约束，重复值不能用来判断调用者身份。
    digest = hashlib.sha256(secret.encode("ascii")).digest()
    matches = db.exec(
        select(ApiKeyModel.access_key, ApiKeyModel.uid, ApiKeyModel.tenant_id, ApiKeyModel.status)
        .where(func.sha256(cast(ApiKeyModel.secret_key, LargeBinary)) == digest)
        .limit(2)
    ).all()
    if len(matches) != 1:
        raise PermissionError
    access, uid, tenant_id, enabled = matches[0]
    if not enabled or not access or not uid or not tenant_id:
        raise PermissionError
    user = db.get(UserModel, uid)
    if not user or user.status != 1 or is_platform_admin(user):
        raise PermissionError
    tenant = db.get(TenantModel, tenant_id)
    if not tenant or tenant.status != 1 or not user_belongs_to_tenant(db, uid, tenant_id):
        raise PermissionError
    validate_tenant_security_policy(db, tenant_id=tenant_id, user=user)
    return PersonalAccess(uid, api_key_signature(access, secret, tenant_id))


def available_workspaces(db: Session, user, tenant_ids: set[int] | None = None):
    """仅枚举有效成员关系。某个空间要求更严格的登录策略时，其他空间仍可用。"""
    for tenant, member in list_user_tenant_memberships(db, user.id):
        if tenant_ids is not None and tenant.id not in tenant_ids:
            continue
        try:
            validate_tenant_security_policy(db, tenant_id=tenant.id, user=user)
        except PermissionError:
            continue
        yield TenantContext(
            id=tenant.id, public_id=tenant.public_id, name=tenant.name, role=normalize_tenant_role(member.role),
        )


def target_workspace(db: Session, uid: int, target: ToolTarget) -> int:
    denied = "请确认本人已加入目标工作空间和项目，且有权访问该会话。"
    user = db.get(UserModel, uid)
    if not user or user.status != 1 or is_platform_admin(user):
        raise ToolError(denied)
    if target.chat_id is not None:
        # 会话的空间不可覆盖，业务接口还要校验项目、历史记录与当前权限。
        tenant_id = db.exec(select(Chat.tenant_id).where(Chat.id == target.chat_id, Chat.create_by == uid)).first()
        if tenant_id is None:
            raise ToolError(denied)
        candidates = {tenant_id}
    else:
        if not target.datasource_id or not joined_project(db, uid, target.datasource_id):
            raise ToolError(denied)
        candidates = set(list_bound_tenant_ids_for_datasource(db, target.datasource_id))
    matches = [
        space.id for space in available_workspaces(db, user, candidates)
        if target.workspace_id is None or target.workspace_id == space.public_id
    ]
    if not matches:
        raise ToolError(denied)
    if len(matches) > 1:
        raise ToolError("该项目在多个工作空间可用，请使用 list_datasources 返回的 workspace_id 指定空间。")
    return matches[0]
