import asyncio
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from apps.system.models.user import UserPlatformModel
from apps.system.workbench import api, session, store, workbench_web
from apps.system.workbench.workbench_sdk import App, Token, Workbench
from common.core.config import settings
from common.core.db import get_session
from common.core.security import ALGORITHM, verify_stored_password
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine

PREFIX = workbench_web.PREFIX
SITE = "http://10.1.5.28"
HEADERS = {"Origin": SITE}


@pytest.mark.parametrize("configured", [True, False])
def test_bi_login_page_uses_the_configured_identity_provider(monkeypatch, configured):
    from apps.system.api import sso

    monkeypatch.setattr(
        settings, "WORKBENCH_APP_SECRET", SecretStr("test" if configured else "")
    )

    def legacy_url(*_args, **_kwargs):
        assert not configured
        return "https://open.feishu.cn/legacy"

    monkeypatch.setattr(sso, "build_feishu_authorize_url", legacy_url)
    for redirect in (None, "/dashboard/index", "https://example.org"):
        result = asyncio.run(sso.feishu_login_status(None, redirect, None))
        assert result.enabled
        assert result.provider == ("workbench" if configured else "feishu")
        assert result.authorize_url == (
            PREFIX if configured else "https://open.feishu.cn/legacy"
        )


def test_legacy_bi_and_unrelated_audiences():
    legacy = jwt.encode({"id": 42}, settings.SECRET_KEY, algorithm=ALGORITHM)
    assert session.decode_bi_token(legacy) == {"id": 42}
    foreign = jwt.encode(
        {"id": 42, "aud": "other", "exp": time.time() + 60, "sid": "abc"},
        settings.SECRET_KEY,
        algorithm=ALGORITHM,
    )
    with pytest.raises(jwt.InvalidAudienceError):
        session.decode_bi_token(foreign)


class Cache:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, **kwargs):
        if not kwargs.get("xx") or key in self.data:
            self.data[key] = value.encode() if isinstance(value, str) else value
            return True
        return False

    async def delete(self, key):
        self.data.pop(key, None)

    async def eval(self, script, count, *args):
        assert script == store._CONSUME
        if self.data.get(args[0]) != args[count]:
            return 0
        del self.data[args[0]]
        if count == 2:
            self.data[args[1]] = args[-1]
        return 1


@pytest.fixture
def setup(monkeypatch):
    cache = Cache()
    for module in (api, session, store):
        monkeypatch.setattr(module, "get_redis_client", lambda: cache)
    monkeypatch.setattr(settings, "WORKBENCH_APP_SECRET", SecretStr("test-only"))
    monkeypatch.setattr(settings, "LOGIN_RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(settings, "WORKBENCH_FEISHU_DOMAIN", "elex-tech.com")
    monkeypatch.setattr(settings, "WORKBENCH_ADMIN_SUBJECT", "")
    monkeypatch.setattr(settings, "WORKBENCH_ADMIN_BI_ID", None)
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    UserPlatformModel.__table__.create(engine)
    with engine.begin() as conn:
        conn.execute(
            text("""CREATE TABLE sys_user (
            id INTEGER PRIMARY KEY, account TEXT, name TEXT, password TEXT, email TEXT,
            status INTEGER, origin INTEGER, create_time INTEGER, language TEXT, system_role TEXT, system_variables TEXT
        )""")
        )
        conn.execute(
            text("""INSERT INTO sys_user (id,account,name,email,status,origin,system_role)
            VALUES (42,'person@elex-tech.com','测试成员','person@elex-tech.com',1,8,'viewer')""")
        )
        conn.execute(
            text(
                "INSERT INTO sys_user_platform (id,uid,origin,platform_uid) VALUES (1,42,8,'ou_abc')"
            )
        )
        conn.connection.create_function("pg_advisory_xact_lock", 2, lambda *_: 1)

    def database():
        with Session(engine) as db:
            yield db

    config = Workbench(
        App.from_config(Path(api.__file__).with_name("application.json")),
        "https://works.elex-tech.com",
        SITE + "/callback",
        "test-only",
    )
    middleware = api.WorkbenchMiddleware(FastAPI(), config)
    middleware.api.dependency_overrides[get_session] = database
    visitor = {
        "user_id": "u-01",
        "display_name": "测试成员",
        "email": "Person@elex-tech.com",
    }
    token = Token(
        config.app.app_id,
        "user",
        config.origin,
        "private",
        ("user:id", "user:email"),
        time.time() + 300,
    )
    monkeypatch.setattr(workbench_web, "exchange", lambda *_: (token, visitor))
    with TestClient(middleware, base_url=SITE, follow_redirects=False) as client:
        yield client, visitor, engine
    engine.dispose()


def callback(client):
    start = client.get(PREFIX + "?window=1")
    params = parse_qs(urlsplit(start.headers["location"]).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["redirect_uri"] == [SITE + "/callback"]
    state = params["state"][0]
    url = "/callback?code=mock&state=" + state
    result = client.get(url)
    assert result.headers["location"] == SITE + "/#workbench-signed-in"
    assert result.headers["referrer-policy"] == "no-referrer"
    assert "error=workbench" in client.get(url).headers["location"]


def test_automatic_feishu_login_and_logout(setup):
    client, visitor, _ = setup
    url = PREFIX + "/session"
    assert client.post(url, headers=HEADERS).status_code == 401
    assert (
        client.get(PREFIX, headers={"host": "bi.elex-tech.com"}).headers["location"]
        == SITE + PREFIX
    )
    callback(client)
    assert (
        client.post(url, headers={"origin": "https://other.example"}).status_code == 403
    )
    assert (
        client.post(
            url,
            headers=HEADERS,
            json={"username": "a", "password": "b", "challenge": "x" * 32},
        ).status_code
        == 422
    )
    data = client.post(url, headers=HEADERS).json()
    assert set(data) == {"access_token"}
    assert session.decode_bi_token(data["access_token"])["id"] == 42
    assert client.post(url, headers=HEADERS).status_code == 401
    callback(client)
    token = client.post(url, headers=HEADERS).json()["access_token"]
    claims = session.decode_bi_token(token)
    assert claims["id"] == 42 and asyncio.run(session.session_valid(claims))
    asyncio.run(session.revoke_session(token))
    assert not asyncio.run(session.session_valid(claims))
    visitor["user_id"] = "different-id-same-name"
    callback(client)
    assert client.post(url, headers=HEADERS).status_code == 409


@pytest.mark.parametrize(
    "statement",
    [
        "update sys_user set origin=0",
        "update sys_user set account='unverified'",
        "update sys_user set system_role='collab_admin'",
        "update sys_user set status=0",
        "update sys_user set system_role='system_admin'",
        "update sys_user set email='other@elex-tech.com'",
        "insert into sys_user(id,email) values (43,'PERSON@elex-tech.com')",
        "delete from sys_user_platform",
        "insert into sys_user_platform(id,uid,origin,platform_uid) values(2,43,8,'ou_abc')",
        "insert into sys_user_platform(id,uid,origin,platform_uid) values(2,42,8,'ou_xyz')",
    ],
)
def test_rejects_ambiguous_or_ineligible_accounts(setup, statement):
    client, _, engine = setup
    with engine.begin() as conn:
        conn.execute(text(statement))
    callback(client)
    assert client.post(PREFIX + "/session", headers=HEADERS).status_code in (403, 409)
    with engine.connect() as conn:
        assert (
            conn.execute(
                text("select count(*) from sys_user_platform where origin=9")
            ).scalar()
            == 0
        )


def sso_login(client):
    callback(client)
    response = client.post(PREFIX + "/session", headers=HEADERS)
    assert response.status_code == 200
    return session.decode_bi_token(response.json()["access_token"])["id"]


def test_non_feishu_user_is_provisioned_once_by_subject(setup, monkeypatch):
    client, visitor, engine = setup
    sample_members = []
    monkeypatch.setattr(
        api,
        "ensure_user_sample_workspace_membership",
        lambda db, u: sample_members.append(u.id),
    )
    visitor.update(display_name="admin1", email=None)
    uid = sso_login(client)
    assert uid != 42
    assert client.post(PREFIX + "/session", headers=HEADERS).status_code == 401
    visitor["display_name"] = "renamed"
    assert sso_login(client) == uid
    assert sample_members == [uid]
    with engine.connect() as conn:
        user = conn.execute(
            text("select * from sys_user where id=:id"), {"id": uid}
        ).one()
        assert user.system_role == "viewer" and user.origin == 10
        assert user.account.startswith("wb_") and user.name.endswith("admin1")
        assert user.email.endswith("@workbench.invalid")
        assert not verify_stored_password(settings.DEFAULT_PWD, user.password)[0]
    visitor["email"] = "person@elex-tech.com"
    assert sso_login(client) == uid


def test_same_name_cannot_claim_existing_accounts(setup, monkeypatch):
    client, visitor, engine = setup
    monkeypatch.setattr(api, "ensure_user_sample_workspace_membership", lambda *_: None)
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into sys_user(id,name,account,origin,system_role,status) values (43,'admin','admin',0,'system_admin',1)"
            )
        )
    visitor.pop("email")
    visitor["display_name"] = "admin"
    uid = sso_login(client)
    visitor["user_id"] = "other"
    uid2 = sso_login(client)
    assert len({uid, uid2, 42, 43}) == 4
    with engine.begin() as conn:
        assert (
            conn.execute(
                text(
                    "select count(*) from sys_user where origin=10 and system_role='viewer'"
                )
            ).scalar()
            == 2
        )
        conn.execute(text("update sys_user set status=0 where id=:uid"), {"uid": uid2})
    callback(client)
    assert client.post(PREFIX + "/session", headers=HEADERS).status_code == 403


def test_feishu_link_does_not_downgrade_to_new_account(setup):
    client, visitor, engine = setup
    callback(client)
    path = PREFIX + "/session"
    assert client.post(path, headers=HEADERS).status_code == 200
    visitor["email"] = None
    callback(client)
    assert client.post(path, headers=HEADERS).status_code == 409
    with engine.connect() as conn:
        assert conn.execute(text("select count(*) from sys_user")).scalar() == 1


def test_malformed_email_cannot_fall_back_to_provisioning(setup):
    client, visitor, _ = setup
    visitor["email"] = "invalid"
    start = client.get(PREFIX + "?window=1")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert (
        "error=workbench"
        in client.get("/callback?code=mock&state=" + state).headers["location"]
    )


def test_frame_pairing_and_cookie_isolation(setup):
    client, _, _ = setup
    start = client.post(PREFIX + "/frame/start", headers=HEADERS).json()
    state = parse_qs(urlsplit(start["url"]).query)["state"][0]
    redirect = client.get("/callback?code=mock&state=" + state)
    ticket = redirect.headers["location"].split("#resume=")[1]
    body = {"ticket": ticket, "proof": "a" * 32}
    url = PREFIX + "/frame/finish"
    assert client.post(url, headers=HEADERS, json=body).status_code == 403
    body["proof"] = start["proof"]
    key = client.post(url, headers=HEADERS, json=body).json()["sessionKey"]
    assert client.post(url, headers=HEADERS, json=body).status_code == 403
    url = PREFIX + "/session"
    assert (
        client.post(url, headers={**HEADERS, "X-Workbench-Frame": key}).status_code
        == 200
    )
    callback(client)
    assert (
        client.post(
            url, headers={**HEADERS, "X-Workbench-Frame": "invalid"}
        ).status_code
        == 401
    )


def test_missing_subject_never_auto_links(setup):
    client, visitor, _ = setup
    del visitor["user_id"]
    start = client.get(PREFIX + "?window=1")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert (
        "error=workbench"
        in client.get("/callback?code=mock&state=" + state).headers["location"]
    )


def test_first_login_uses_original_bi_account_and_keeps_feishu_identity(setup):
    client, visitor, engine = setup
    with engine.connect() as conn:
        original = conn.execute(text("select * from sys_user")).all()
        feishu = conn.execute(
            text("select * from sys_user_platform where origin=8")
        ).all()
    visitor["display_name"] = "renamed"
    assert sso_login(client) == 42
    assert sso_login(client) == 42
    with engine.connect() as conn:
        assert conn.execute(text("select * from sys_user")).all() == original
        assert (
            conn.execute(text("select * from sys_user_platform where origin=8")).all()
            == feishu
        )
        assert conn.execute(
            text("select uid from sys_user_platform where origin=9")
        ).all() == [(42,)]


@pytest.mark.parametrize("domain", ["", "example.org", "tech.com"])
def test_first_login_fails_closed_outside_trusted_domain(setup, monkeypatch, domain):
    client, _, _ = setup
    monkeypatch.setattr(settings, "WORKBENCH_FEISHU_DOMAIN", domain)
    callback(client)
    assert client.post(PREFIX + "/session", headers=HEADERS).status_code == 409


def test_existing_feishu_link_survives_disabling_new_links(setup, monkeypatch):
    client, _, _ = setup
    assert sso_login(client) == 42
    monkeypatch.setattr(settings, "WORKBENCH_FEISHU_DOMAIN", "")
    assert sso_login(client) == 42


def test_verified_email_with_no_bi_user_gets_only_a_workbench_viewer(
    setup, monkeypatch
):
    client, visitor, engine = setup
    monkeypatch.setattr(api, "ensure_user_sample_workspace_membership", lambda *_: None)
    visitor["email"] = "other@elex-tech.com"
    uid = sso_login(client)
    assert uid != 42 and uid == sso_login(client)
    with engine.connect() as conn:
        assert conn.execute(
            text("select origin,system_role from sys_user where id=:uid"), {"uid": uid}
        ).one() == (10, "viewer")
        assert (
            conn.execute(
                text("select count(*) from sys_user_platform where origin=8")
            ).scalar()
            == 1
        )


@pytest.mark.parametrize(
    "change",
    [
        {"scopes": ("user:id",)},
        {"scopes": ("user:email",)},
        {"app_id": "other"},
        {"identity": "app"},
        {"issuer": "https://wrong.example"},
    ],
)
def test_untrusted_or_incomplete_workbench_token_is_rejected(
    setup, monkeypatch, change
):
    client, visitor, _ = setup
    values = {
        "app_id": App.from_config(
            Path(api.__file__).with_name("application.json")
        ).app_id,
        "identity": "user",
        "issuer": "https://works.elex-tech.com",
        "access_token": "mock",
        "scopes": ("user:id", "user:email"),
        "expires_at": time.time() + 300,
    }
    token = Token(**{**values, **change})
    monkeypatch.setattr(workbench_web, "exchange", lambda *_: (token, visitor))
    start = client.get(PREFIX + "?window=1")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert (
        "error=workbench"
        in client.get("/callback?code=mock&state=" + state).headers["location"]
    )


def test_replaced_feishu_binding_cannot_reuse_previous_login(setup):
    client, _, engine = setup
    url = PREFIX + "/session"
    assert sso_login(client) == 42
    with engine.begin() as conn:
        conn.execute(
            text("update sys_user_platform set platform_uid='ou_new' where origin=8")
        )
    callback(client)
    assert client.post(url, headers=HEADERS).status_code == 409


def set_up_admin(engine, monkeypatch):
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into sys_user(id,name,account,origin,system_role,status) values (1,'BI','admin',0,'system_admin',1)"
            )
        )
    approved = Token(
        App.from_config(Path(api.__file__).with_name("application.json")).app_id,
        "user",
        "https://works.elex-tech.com",
        "private",
        (),
        time.time() + 300,
    )
    subject = workbench_web.subject_hash(approved, {"user_id": "approved-id"})
    monkeypatch.setattr(settings, "WORKBENCH_ADMIN_SUBJECT", subject)
    monkeypatch.setattr(settings, "WORKBENCH_ADMIN_BI_ID", 1)
    monkeypatch.setattr(api, "ensure_user_sample_workspace_membership", lambda *_: None)
    return subject


def test_admin_requires_both_pinned_ids_and_revokes_on_config_change(
    setup, monkeypatch
):
    client, visitor, engine = setup
    subject = set_up_admin(engine, monkeypatch)
    visitor.update(display_name="admin", user_id="approved-id", email=None)
    callback(client)
    claims = session.decode_bi_token(
        client.post(PREFIX + "/session", headers=HEADERS).json()["access_token"]
    )
    assert claims["id"] == 1 and claims["wb_admin"] == subject
    assert asyncio.run(session.session_valid(claims))
    visitor.update(user_id="unapproved-id")
    assert sso_login(client) != 1
    visitor.update(display_name="admin1", user_id="admin1")
    assert sso_login(client) != 1
    monkeypatch.setattr(settings, "WORKBENCH_FEISHU_DOMAIN", "elex-tech.com")
    monkeypatch.setattr(settings, "WORKBENCH_ADMIN_SUBJECT", "")
    assert not asyncio.run(session.session_valid(claims))


@pytest.mark.parametrize(
    "change",
    [
        "update sys_user set status=0 where id=1",
        "update sys_user set system_role='viewer' where id=1",
        "update sys_user set account='other' where id=1",
        "update sys_user set origin=8 where id=1",
        "delete from sys_user where id=1",
    ],
)
def test_admin_account_drift_is_denied(setup, monkeypatch, change):
    client, visitor, engine = setup
    set_up_admin(engine, monkeypatch)
    visitor.update(display_name="admin", user_id="approved-id", email=None)
    with engine.begin() as conn:
        conn.execute(text(change))
    callback(client)
    assert client.post(PREFIX + "/session", headers=HEADERS).status_code == 403


def test_workbench_requests_do_not_auto_assign_workspace_roles(setup, monkeypatch):
    from apps.system.middleware import auth
    from apps.system.schemas.system_schema import UserInfoDTO
    from fastapi import Request

    client, _, engine = setup
    callback(client)
    token = client.post(PREFIX + "/session", headers=HEADERS).json()["access_token"]

    async def existing_account(**_kwargs):
        return UserInfoDTO(
            id=42,
            account="person@elex-tech.com",
            name="Existing",
            email="person@elex-tech.com",
            origin=8,
            status=1,
        )

    def unexpected(*args):
        pytest.fail("SSO login changed existing memberships")

    monkeypatch.setattr(auth, "engine", engine)
    monkeypatch.setattr(auth, "get_user_info", existing_account)
    monkeypatch.setattr(auth, "auto_assign_tenants_by_email_domain", unexpected)
    monkeypatch.setattr(auth, "ensure_user_sample_workspace_membership", unexpected)
    middleware = auth.TokenMiddleware(FastAPI())
    monkeypatch.setattr(
        middleware, "_attach_tenant", lambda request, db, user, tid: user
    )
    ok, user = asyncio.run(
        middleware.validateToken(
            Request({"type": "http", "headers": []}), "Bearer " + token, str
        )
    )
    assert ok and user.id == 42
