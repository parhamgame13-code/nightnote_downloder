"""
تست‌های utils/local_bot_api.py (logOut از ابر + پاک‌سازی امن پوشه‌ی سرور محلی)،
ماسک توکن در لاگ، و Content-Disposition امن - بدون شبکه‌ی واقعی.
"""
import asyncio
import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

import httpx
import pytest

from utils import local_bot_api
from utils.filename import content_disposition
from utils.logger import redact_secrets

FAKE_TOKEN = "1234567890:AAFakeFakeFakeFakeFakeFakeFakeFake123"


def _patch_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(local_bot_api.httpx, "AsyncClient", factory)


def test_logout_success_writes_marker_and_is_idempotent(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.url.host == "api.telegram.org" and request.url.path.endswith("/logOut"):
            return httpx.Response(200, json={"ok": True, "result": True})
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"username": "test_bot"}})
        return httpx.Response(404, json={"ok": False})

    _patch_transport(monkeypatch, handler)
    first = asyncio.run(local_bot_api.ensure_cloud_logout(FAKE_TOKEN, "http://127.0.0.1:8081", tmp_path))
    second = asyncio.run(local_bot_api.ensure_cloud_logout(FAKE_TOKEN, "http://127.0.0.1:8081", tmp_path))
    assert first == "logged_out"
    assert second == "already"
    assert len(calls) == 2, "یه getMe محلی + یه logOut؛ بعد از نشانگر نباید دوباره درخواست زده بشه"
    # نشانگر نباید خودِ توکن رو تو اسمش داشته باشه
    assert all(FAKE_TOKEN not in p.name for p in tmp_path.iterdir())


def test_logout_401_confirmed_by_local_server(tmp_path, monkeypatch):
    def handler(request):
        if request.url.host == "api.telegram.org":
            return httpx.Response(401, json={"ok": False, "error_code": 401})
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"username": "test_bot"}})
        return httpx.Response(404)

    _patch_transport(monkeypatch, handler)
    result = asyncio.run(local_bot_api.ensure_cloud_logout(FAKE_TOKEN, "http://127.0.0.1:8081", tmp_path))
    assert result == "confirmed"
    assert local_bot_api.is_logged_out(FAKE_TOKEN, tmp_path)


def test_logout_failed_when_local_server_down(tmp_path, monkeypatch):
    def handler(request):
        if request.url.host == "api.telegram.org":
            return httpx.Response(401, json={"ok": False})
        raise httpx.ConnectError("down", request=request)

    _patch_transport(monkeypatch, handler)
    result = asyncio.run(local_bot_api.ensure_cloud_logout(FAKE_TOKEN, "http://127.0.0.1:8081", tmp_path))
    assert result == "failed"
    assert not local_bot_api.is_logged_out(FAKE_TOKEN, tmp_path)


def test_no_cloud_logout_when_local_refuses_bot(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append((request.url.host, request.url.path.rsplit("/", 1)[-1]))
        if request.url.host == "api.telegram.org":
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})

    _patch_transport(monkeypatch, handler)
    result = asyncio.run(local_bot_api.ensure_cloud_logout(FAKE_TOKEN, "http://127.0.0.1:8081", tmp_path))
    assert result == "failed"
    assert ("api.telegram.org", "logOut") not in calls, "نباید از ابر لاگ‌اوت کنه وقتی محلی بات رو رد کرده"
    assert not local_bot_api.is_logged_out(FAKE_TOKEN, tmp_path)


def test_clear_marker(tmp_path):
    local_bot_api._write_marker(FAKE_TOKEN, tmp_path)
    assert local_bot_api.is_logged_out(FAKE_TOKEN, tmp_path)
    local_bot_api.clear_logout_marker(FAKE_TOKEN, tmp_path)
    local_bot_api.clear_logout_marker(FAKE_TOKEN, tmp_path)  # دوباره هم خطا نده
    assert not local_bot_api.is_logged_out(FAKE_TOKEN, tmp_path)


def test_cleanup_never_touches_server_internal_files(tmp_path):
    token_dir = tmp_path / FAKE_TOKEN
    (token_dir / "videos").mkdir(parents=True)
    (token_dir / "documents" / "nested").mkdir(parents=True)
    (tmp_path / "tqueue.binlog").write_text("x")
    (token_dir / "td.binlog").write_text("x")
    (token_dir / "db.sqlite").write_text("x")
    (token_dir / "videos" / "file_1.mp4").write_text("x")
    (token_dir / "documents" / "nested" / "file_2.pdf").write_text("x")
    (token_dir / "documents" / "x.binlog").write_text("x")

    found = {p.relative_to(tmp_path).as_posix() for p in local_bot_api.iter_deletable_media_files(tmp_path)}
    assert found == {
        f"{FAKE_TOKEN}/videos/file_1.mp4",
        f"{FAKE_TOKEN}/documents/nested/file_2.pdf",
    }


def test_cleanup_missing_dir_is_empty(tmp_path):
    assert list(local_bot_api.iter_deletable_media_files(tmp_path / "nope")) == []


def test_redact_secrets_masks_bot_token():
    url = f"https://api.telegram.org/file/bot{FAKE_TOKEN}/videos/a.mp4"
    out = redact_secrets(url)
    assert FAKE_TOKEN not in out
    assert "<BOT_TOKEN>" in out
    assert redact_secrets(f"/var/lib/telegram-bot-api/{FAKE_TOKEN}/videos") .count("<BOT_TOKEN>") == 1
    assert redact_secrets("no secrets here 12345") == "no secrets here 12345"


def test_loguru_output_is_redacted(tmp_path, monkeypatch):
    from loguru import logger

    from utils import logger as logger_mod

    monkeypatch.chdir(tmp_path)
    logger_mod.setup_logger()
    sink = []
    handler_id = logger.add(sink.append, format="{message}")
    try:
        logger.info(f"downloading https://api.telegram.org/file/bot{FAKE_TOKEN}/x")
    finally:
        logger.remove(handler_id)
    assert sink and FAKE_TOKEN not in "".join(sink)


@pytest.mark.parametrize(
    "name",
    ['evil".mp4', "a\r\nSet-Cookie: x=1.mp4", "ویدیو.mp4", "normal.mp4"],
)
def test_content_disposition_is_header_safe(name):
    header = content_disposition("attachment", name)
    assert "\r" not in header and "\n" not in header
    header.encode("latin-1")  # Starlette/aiohttp هدر رو latin-1 می‌فرستن
    assert header.startswith('attachment; filename="')
    if name == "normal.mp4":
        assert header == 'attachment; filename="normal.mp4"'
    elif not name.isascii() or '"' in name:
        assert "filename*=UTF-8''" in header


def test_direct_link_server_rejects_hidden_and_traversal(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    from bot.config import settings
    from webserver import direct_link_server

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path))
    (tmp_path / ".webcache").mkdir()
    (tmp_path / ".webcache" / "a.mp4").write_text("x")

    async def call(token, filename):
        req = make_mocked_request("GET", f"/dl/{token}/{filename}", match_info={"token": token, "filename": filename})
        return await direct_link_server.handle_download(req)

    for token, filename in [(".webcache", "a.mp4"), ("..", "a.mp4"), ("tok", "../a.mp4"), ("", "a.mp4")]:
        with pytest.raises(web.HTTPBadRequest):
            asyncio.run(call(token, filename))


def test_local_server_session_ignores_env_proxy(monkeypatch):
    from bot import config

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr(config.settings, "USE_LOCAL_BOT_API_SERVER", True)
    monkeypatch.setattr(config.settings, "TELEGRAM_PROXY", None)
    session = config.build_bot_session()
    assert session.proxy is None
    assert session.api.is_local
    assert session.api.base.startswith(config.settings.LOCAL_BOT_API_URL)
