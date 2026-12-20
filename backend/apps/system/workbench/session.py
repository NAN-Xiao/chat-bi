"""Revocable BI sessions. Workbench OAuth tokens never leave the login callback."""

import secrets
from datetime import timedelta

import jwt
from redis.exceptions import RedisError

from common.core import security
from common.core.config import settings
from common.core.redis_client import get_redis_client

from .store import storage_key

AUDIENCE = "shuzhi-workbench"
ORIGIN = 9


def decode_bi_token(token: str) -> dict:
    # Legacy BI tokens have no audience. Keep their original verification rules.
    try:
        return jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])
    except jwt.InvalidAudienceError:
        return jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[security.ALGORITHM],
            audience=AUDIENCE,
            options={"require": ["aud", "sid", "exp", "id"]},
        )


async def issue_session(user_id: int, *, admin_subject: str | None = None, max_age: int = 8 * 3600) -> str:
    sid = secrets.token_urlsafe(32)
    age = min(settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60, 8 * 3600, max_age)
    claims = {"id": user_id, "aud": AUDIENCE, "sid": sid, "auth_origin": ORIGIN}
    if admin_subject:
        claims["wb_admin"] = admin_subject
    await get_redis_client().set(storage_key("session", sid), str(user_id), ex=age)
    return security.create_access_token(claims, expires_delta=timedelta(seconds=age))


async def session_valid(payload: dict) -> bool:
    if not settings.WORKBENCH_APP_SECRET.get_secret_value() or not payload.get("sid"):
        return False
    if payload.get("wb_admin") and (
        payload["wb_admin"] != settings.WORKBENCH_ADMIN_SUBJECT
        or payload["id"] != settings.WORKBENCH_ADMIN_BI_ID
    ):
        return False
    try:
        uid = await get_redis_client().get(storage_key("session", payload["sid"]))
        return uid == str(payload["id"]).encode()
    except RedisError:
        return False


async def revoke_session(token: str | None) -> None:
    if not token:
        return
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[security.ALGORITHM],
            audience=AUDIENCE,
            options={"require": ["aud", "sid", "exp"]},
        )
    except jwt.InvalidTokenError:
        return
    await get_redis_client().delete(storage_key("session", payload["sid"]))
