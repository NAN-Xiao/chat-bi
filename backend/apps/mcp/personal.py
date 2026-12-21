"""将个人中心的 Secret Key 限定到签发时的账号与工作空间。"""

import hashlib

from sqlalchemy import LargeBinary, cast
from sqlmodel import Session, func, select

from apps.mcp.server import api_key_signature
from apps.system.crud.tenant import user_belongs_to_tenant, validate_tenant_security_policy
from apps.system.crud.user import is_platform_admin
from apps.system.models.system_model import ApiKeyModel
from apps.system.models.tenant import TenantModel
from apps.system.models.user import UserModel


def personal_signature(db: Session, secret: str) -> str:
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
    return api_key_signature(access, secret, tenant_id)
