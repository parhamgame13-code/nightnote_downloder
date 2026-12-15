"""Batch 8 audit fixes: fresh Postgres deploy (masked password, NOT NULL
mismatch), signed web identity cookie, admin login lockout."""
import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

import pytest
from fastapi.testclient import TestClient

from bot.config import normalize_database_url, settings
from webapp import deps
from webapp.app import create_app


# ---------------------------------------------------------------------------
# 10. Fresh Postgres: URL normalization + password never masked
# ---------------------------------------------------------------------------

def test_normalize_database_url_adds_async_driver_keeps_password():
    assert normalize_database_url(
        "postgresql://user:s3cret@db.example.com:5432/app"
    ) == "postgresql+asyncpg://user:s3cret@db.example.com:5432/app"
    assert normalize_database_url(
        "postgres://user:s3cret@db.example.com/app"
    ) == "postgresql+asyncpg://user:s3cret@db.example.com/app"
    assert normalize_database_url("sqlite:///./bot.db") == "sqlite+aiosqlite:///./bot.db"
    # already-async URLs untouched
    assert normalize_database_url(
        "postgresql+asyncpg://user:s3cret@db/app"
    ) == "postgresql+asyncpg://user:s3cret@db/app"
    assert normalize_database_url(
        "sqlite+aiosqlite:///./bot.db"
    ) == "sqlite+aiosqlite:///./bot.db"
    assert normalize_database_url("") == ""


def test_migrate_async_url_does_not_mask_password():
    # regression: str(URL) masks the password as "***" and fresh Postgres
    # deploys failed password auth with the correct password in the URL
    from db.migrate import _async_url

    url = _async_url("postgresql://user:s3cret@db.example.com:5432/app")
    assert "s3cret" in url and "***" not in url
    assert url.startswith("postgresql+asyncpg://")
    assert _async_url("sqlite:///./bot.db").startswith("sqlite+aiosqlite://")


# ---------------------------------------------------------------------------
# Small: signed web identity cookie
# ---------------------------------------------------------------------------

@pytest.fixture()
def signing(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "WEB_SECRET_KEY", "test-signing-secret")
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    deps._reset_signing_secret_cache()
    yield
    deps._reset_signing_secret_cache()


def test_signed_web_cookie_roundtrip(signing):
    web_id = deps.new_web_id()
    cookie = deps.sign_web_id(web_id)
    assert cookie != web_id and cookie.startswith(web_id + ".")
    assert deps.parse_web_cookie(cookie) == (web_id, False)


def test_tampered_web_cookie_rejected(signing):
    web_id = deps.new_web_id()
    cookie = deps.sign_web_id(web_id)
    # forged signature for an arbitrary id
    assert deps.parse_web_cookie(f"{web_id}.{'0' * 32}") == (None, True)
    # valid signature transplanted onto another id
    other = deps.new_web_id()
    sig = cookie.rpartition(".")[2]
    assert deps.parse_web_cookie(f"{other}.{sig}") == (None, True)
    # garbage
    assert deps.parse_web_cookie("not a cookie!!") == (None, True)
    assert deps.parse_web_cookie("") == (None, True)
    assert deps.parse_web_cookie(None) == (None, True)


def test_legacy_unsigned_cookie_keeps_identity_and_reissues(signing):
    legacy = deps.new_web_id()  # pre-signing cookie format: bare uuid
    assert deps.parse_web_cookie(legacy) == (legacy, True)


def test_signing_secret_persisted_in_data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "WEB_SECRET_KEY", "")
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    deps._reset_signing_secret_cache()
    try:
        first = deps.sign_web_id("abc-123")
        secret_file = tmp_path / ".web_signing_secret"
        assert secret_file.exists()
        assert oct(secret_file.stat().st_mode)[-3:] == "600"
        # simulated restart: cache cleared, same persisted secret
        deps._reset_signing_secret_cache()
        assert deps.parse_web_cookie(first) == ("abc-123", False)
    finally:
        deps._reset_signing_secret_cache()


def test_identity_cookie_middleware_signs_and_migrates_legacy(signing):
    client = TestClient(create_app(), raise_server_exceptions=False)
    # fresh visitor gets a signed cookie
    resp = client.get("/healthz")
    set_cookie = resp.headers.get("set-cookie", "")
    assert "nn_web_id=" in set_cookie
    issued = set_cookie.split("nn_web_id=")[1].split(";")[0]
    web_id, needs_reissue = deps.parse_web_cookie(issued)
    assert web_id and needs_reissue is False
    # same signed cookie is not reissued
    resp = client.get("/healthz")
    assert "nn_web_id=" not in resp.headers.get("set-cookie", "")
    # legacy unsigned cookie: same identity, reissued signed
    legacy_id = deps.new_web_id()
    client.cookies.clear()
    resp = client.get("/healthz", cookies={"nn_web_id": legacy_id})
    set_cookie = resp.headers.get("set-cookie", "")
    reissued = set_cookie.split("nn_web_id=")[1].split(";")[0]
    assert deps.parse_web_cookie(reissued) == (legacy_id, False)
    # tampered cookie: fresh identity, not the tampered one
    client.cookies.clear()
    resp = client.get("/healthz", cookies={"nn_web_id": f"{legacy_id}.{'f' * 32}"})
    set_cookie = resp.headers.get("set-cookie", "")
    fresh = set_cookie.split("nn_web_id=")[1].split(";")[0]
    fresh_id, _ = deps.parse_web_cookie(fresh)
    assert fresh_id and fresh_id != legacy_id


# ---------------------------------------------------------------------------
# Small: admin login lockout
# ---------------------------------------------------------------------------

@pytest.fixture()
def login_client(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", "s3cret")
    monkeypatch.setattr(settings, "WEB_SECRET_KEY", "test-signing-secret")
    deps.reset_admin_login_throttle()
    client = TestClient(create_app(), raise_server_exceptions=False)
    yield client
    deps.reset_admin_login_throttle()


def test_admin_login_lockout_after_repeated_failures(login_client):
    for _ in range(deps.ADMIN_LOGIN_MAX_FAILURES):
        resp = login_client.post("/api/admin/login", json={"password": "wrong"})
        assert resp.status_code == 401
    # locked now — even the correct password is refused with Retry-After
    resp = login_client.post("/api/admin/login", json={"password": "s3cret"})
    assert resp.status_code == 429
    assert int(resp.headers["retry-after"]) > 0
    # after the lockout expires the correct password works again
    deps._login_locked_until.clear()
    resp = login_client.post("/api/admin/login", json={"password": "s3cret"})
    assert resp.status_code == 200


def test_admin_login_success_clears_failure_count(login_client):
    for _ in range(deps.ADMIN_LOGIN_MAX_FAILURES - 1):
        assert login_client.post(
            "/api/admin/login", json={"password": "wrong"}
        ).status_code == 401
    assert login_client.post(
        "/api/admin/login", json={"password": "s3cret"}
    ).status_code == 200
    # counter was cleared: another near-limit run does not lock
    for _ in range(deps.ADMIN_LOGIN_MAX_FAILURES - 1):
        assert login_client.post(
            "/api/admin/login", json={"password": "wrong"}
        ).status_code == 401
    assert login_client.post(
        "/api/admin/login", json={"password": "s3cret"}
    ).status_code == 200


def test_admin_login_throttle_window_and_expiry():
    deps.reset_admin_login_throttle()
    try:
        ip = "203.0.113.7"
        now = 1000.0
        for i in range(deps.ADMIN_LOGIN_MAX_FAILURES - 1):
            assert deps.record_admin_login_failure(ip, now=now + i) == 0
        assert deps.admin_login_retry_after(ip, now=now) == 0
        # failures outside the window no longer count
        later = now + deps.ADMIN_LOGIN_WINDOW_SECONDS + 10
        assert deps.record_admin_login_failure(ip, now=later) == 0
        for i in range(deps.ADMIN_LOGIN_MAX_FAILURES - 1):
            deps.record_admin_login_failure(ip, now=later + 1 + i)
        assert deps.admin_login_retry_after(ip, now=later + 5) > 0
        # lockout expiry
        after = later + 5 + deps.ADMIN_LOGIN_LOCKOUT_SECONDS + 1
        assert deps.admin_login_retry_after(ip, now=after) == 0
        # other IPs unaffected
        assert deps.admin_login_retry_after("198.51.100.9", now=later + 5) == 0
    finally:
        deps.reset_admin_login_throttle()
