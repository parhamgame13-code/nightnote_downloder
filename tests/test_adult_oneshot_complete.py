import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from webserver import direct_link_server as dls


@pytest.fixture
def app(tmp_path, monkeypatch):
    d = tmp_path / "tok123"
    d.mkdir()
    (d / "v.mp4").write_bytes(b"x" * (3 * 1024 * 1024 + 7))
    monkeypatch.setattr(dls.settings, "DIRECT_LINK_DIR", str(tmp_path))

    async def yes(_t):
        return True

    async def no(_t):
        return False

    monkeypatch.setattr(dls, "_is_adult_token", yes)
    monkeypatch.setattr(dls, "_link_expired", no)
    a = web.Application()
    a.add_routes(dls.routes)
    return a, d


@pytest.mark.asyncio
async def test_preview_and_head_do_not_consume_but_full_get_does(app):
    a, d = app
    async with TestClient(TestServer(a)) as c:
        r = await c.get("/dl/tok123/v.mp4", headers={"User-Agent": "TelegramBot (like TwitterBot)"})
        assert r.status == 200
        assert (d / "v.mp4").exists()
        r = await c.head("/dl/tok123/v.mp4")
        assert r.status == 200
        assert (d / "v.mp4").exists()
        r = await c.get("/dl/tok123/v.mp4", headers={"User-Agent": "Mozilla/5.0"})
        body = await r.read()
        assert len(body) == 3 * 1024 * 1024 + 7
    assert not d.exists()
