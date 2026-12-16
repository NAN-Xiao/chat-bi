"""Shared, short-lived OAuth flows for all BI API replicas."""

import base64
import hashlib
import hmac
import json
import time
from dataclasses import asdict, replace

from cryptography.fernet import Fernet

from common.core.config import settings
from common.core.redis_client import get_redis_client, platform_redis_key

from .workbench_sdk import Authorization
from .workbench_web import Pending

# Only the reader of this exact record may consume it or move it to a frame ticket.
_CONSUME = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if KEYS[2] then
    local ttl = redis.call('PTTL', KEYS[1])
    if ttl <= 0 then return 0 end
    redis.call('PSETEX', KEYS[2], ttl, ARGV[2])
end
return redis.call('DEL', KEYS[1])
"""


def storage_key(kind: str, key: str) -> str:
    return platform_redis_key("workbench", kind, key)


def cipher(key: str) -> Fernet:
    # Derive a per-record key so ciphertext cannot be moved between sessions.
    material = hmac.digest(settings.SECRET_KEY.encode(), key.encode(), hashlib.sha256)
    return Fernet(base64.urlsafe_b64encode(material))


def _encode(key: str, pending: Pending) -> bytes:
    data = asdict(pending)
    if pending.query is not None:
        data["query"] = pending.query.decode("ascii")
    return cipher(key).encrypt(json.dumps(data).encode())


def _decode(key: str, value: bytes) -> Pending:
    data = json.loads(cipher(key).decrypt(value))
    data["flow"] = Authorization(**data["flow"])
    if data["query"] is not None:
        data["query"] = data["query"].encode("ascii")
    return Pending(**data)


class RedisLoginStore:
    async def save(self, key: str, pending: Pending) -> None:
        source = storage_key("flow", key)
        ttl = max(1, int(pending.flow.expires_at - time.time()))
        await get_redis_client().set(source, _encode(source, pending), ex=ttl)

    async def pair(self, key: str, ticket_key: str, query: bytes) -> bool:
        client = get_redis_client()
        source = storage_key("flow", key)
        target = storage_key("flow", ticket_key)
        raw = await client.get(source)
        if not raw:
            return False
        pending = _decode(source, raw)
        if not pending.proof_hash or pending.flow.expires_at <= time.time():
            return False
        paired = _encode(target, replace(pending, query=query))
        return bool(await client.eval(_CONSUME, 2, source, target, raw, paired))

    async def take(self, key: str, proof_hash: str | None) -> Pending | None:
        client = get_redis_client()
        source = storage_key("flow", key)
        raw = await client.get(source)
        if not raw:
            return None
        pending = _decode(source, raw)
        if pending.proof_hash != proof_hash or pending.flow.expires_at <= time.time():
            return None
        return pending if await client.eval(_CONSUME, 1, source, raw) else None


async def consume_identity(key: str, raw: bytes) -> bool:
    return bool(await get_redis_client().eval(_CONSUME, 1, key, raw))
