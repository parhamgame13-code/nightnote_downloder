import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from webserver import direct_link_server as dls

SIZE = 3 * 1024 * 1024 + 7


@pytest.fixture
def app(tmp_path, monkeypatch):
    d = tmp_path / "tok123"
    d.mkdir()
    (d / "v.mp4").write_bytes(b"x" * SIZE)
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
async def test_head_and_probe_range_do_not_consume(app):
    a, d = app
    async with TestClient(TestServer(a)) as c:
        r = await c.head("/dl/tok123/v.mp4")
        assert r.status == 200
        assert r.headers["Accept-Ranges"] == "bytes"
        assert r.headers["Content-Length"] == str(SIZE)
        # players probe with a tiny range first; it must not consume the file
        r = await c.get("/dl/tok123/v.mp4", headers={"Range": "bytes=0-1"})
        assert r.status == 206
        assert r.headers["Content-Range"] == f"bytes 0-1/{SIZE}"
        assert len(await r.read()) == 2
    assert (d / "v.mp4").exists()


@pytest.mark.asyncio
async def test_ranges_covering_all_bytes_consume(app):
    a, d = app
    async with TestClient(TestServer(a)) as c:
        # open-ended range first: the file must survive a partial transfer
        r = await c.get("/dl/tok123/v.mp4", headers={"Range": "bytes=1000-"})
        assert r.status == 206
        assert r.headers["Content-Range"] == f"bytes 1000-{SIZE - 1}/{SIZE}"
        assert len(await r.read()) == SIZE - 1000
        assert (d / "v.mp4").exists()
        # the missing head closes the gap: every byte has now been sent
        r = await c.get("/dl/tok123/v.mp4", headers={"Range": "bytes=0-999"})
        assert r.status == 206
        assert len(await r.read()) == 1000
    assert not d.exists()


@pytest.mark.asyncio
async def test_bad_range_416(app):
    a, d = app
    async with TestClient(TestServer(a)) as c:
        r = await c.get("/dl/tok123/v.mp4", headers={"Range": f"bytes={SIZE + 10}-"})
        assert r.status == 416
        assert r.headers["Content-Range"] == f"bytes */{SIZE}"
    assert (d / "v.mp4").exists()
