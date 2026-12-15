"""
تست‌های سقف حجم حین دانلود در مسیرهای بات (worker) و وب (webapp).

اصل ماجرا: فایل بزرگ‌تر از max_file_size_mb نباید اول کامل دانلود بشه و
تازه بعدش رد بشه؛ باید حین استریم متوقف، فایل ناقص پاک و پیام واضح
«حجم فایل از سقف مجاز بیشتر است» داده بشه. دانلود زیر سقف هم نباید بشکنه.
"""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
os.environ.setdefault("ADMIN_IDS", "1")

from utils.fast_download import FileTooLarge  # noqa: E402

MB = 1024 * 1024


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _EmptyStream:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _FakeProc:
    returncode = 0

    def __init__(self):
        self.stdout = _EmptyStream()
        self.stderr = _EmptyStream()

    async def wait(self):
        return 0

    def kill(self):
        pass


def _capture_subprocess(monkeypatch, module):
    captured = {}

    async def fake_exec(*cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _FakeProc()

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_exec)
    return captured


# ---------------------------------------------------------------------------
# yt-dlp: --max-filesize باید تو هر دو رانر تزریق بشه
# ---------------------------------------------------------------------------

def test_webapp_ytdlp_runner_injects_max_filesize(monkeypatch):
    from webapp import downloader as web_dl

    captured = _capture_subprocess(monkeypatch, web_dl)
    rc, _ = _run(web_dl._run_ytdlp(["yt-dlp", "https://example.com/v"], 1, 60, 123))
    assert rc == 0
    assert captured["cmd"][-3:] == ["--max-filesize", "123M", "--newline"]


def test_worker_ytdlp_runner_injects_max_filesize(monkeypatch):
    from worker import tasks

    captured = _capture_subprocess(monkeypatch, tasks)
    status = SimpleNamespace(update=AsyncMock())
    rc, _ = _run(tasks._run_ytdlp_with_progress(
        ["yt-dlp", "https://example.com/v"], status, 60, max_size_mb=456,
    ))
    assert rc == 0
    assert "--max-filesize" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("--max-filesize") + 1] == "456M"


# ---------------------------------------------------------------------------
# دانلود مستقیم وب: upfront + حین استریم + پاک‌سازی + زیر سقف سالم
# ---------------------------------------------------------------------------

def _webapp_client_factory(handler):
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("timeout", None)
        return real_client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            headers=kwargs.get("headers"),
        )

    return factory


def _patch_webapp_http(monkeypatch, handler):
    from webapp import downloader as web_dl

    monkeypatch.setattr(web_dl.httpx, "AsyncClient", _webapp_client_factory(handler))
    monkeypatch.setattr(web_dl, "url_is_safe_to_fetch", AsyncMock(return_value=True))
    return web_dl


def test_webapp_generic_upfront_too_large_no_file(tmp_path, monkeypatch):
    data = b"x" * (2 * MB)
    web_dl = _patch_webapp_http(
        monkeypatch, lambda request: httpx.Response(200, content=data)
    )
    with pytest.raises(FileTooLarge) as ei:
        _run(web_dl._download_generic_file(
            "https://files.example/big.bin", tmp_path, 1, 1,
        ))
    assert "سقف مجاز" in ei.value.user_message
    assert list(tmp_path.iterdir()) == []


def test_webapp_generic_streaming_unknown_length_aborts_and_cleans(tmp_path, monkeypatch):
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(50):
                yield b"x" * (256 * 1024)

    web_dl = _patch_webapp_http(
        monkeypatch,
        lambda request: httpx.Response(200, stream=Endless()),
    )
    with pytest.raises(FileTooLarge):
        _run(web_dl._download_generic_file(
            "https://files.example/x.bin", tmp_path, 1, 1,
        ))
    assert list(tmp_path.iterdir()) == []


def test_webapp_generic_under_limit_ok(tmp_path, monkeypatch):
    data = b"y" * 12345
    web_dl = _patch_webapp_http(
        monkeypatch, lambda request: httpx.Response(200, content=data)
    )
    path = _run(web_dl._download_generic_file(
        "https://files.example/ok.bin", tmp_path, 1, 1,
    ))
    assert path.read_bytes() == data


def test_webapp_remaining_budget_aggregate_message(tmp_path, monkeypatch):
    # بودجه‌ی باقی‌مانده‌ی ZIP: فایل به‌تنهایی زیر سقف کلیه ولی مجموع رد می‌شه
    data = b"x" * (MB // 2)
    web_dl = _patch_webapp_http(
        monkeypatch, lambda request: httpx.Response(200, content=data)
    )
    with pytest.raises(FileTooLarge) as ei:
        _run(web_dl._download_generic_file(
            "https://files.example/part.bin", tmp_path, 1, 2000,
            max_bytes=MB // 4,
        ))
    assert "مجموع حجم فایل‌ها" in ei.value.user_message
    assert list(tmp_path.iterdir()) == []

    done = tmp_path / "a.bin"
    done.write_bytes(b"z" * (MB // 2))
    assert web_dl._remaining_bytes(1, [("a.bin", done)]) == MB // 2


# ---------------------------------------------------------------------------
# دانلود مستقیم بات (worker): سقف BotConfig حین دانلود
# ---------------------------------------------------------------------------

def test_worker_generic_too_large_and_under_limit(tmp_path, monkeypatch):
    from worker import tasks

    data = b"x" * (2 * MB)

    def handler(request):
        return httpx.Response(200, content=data, headers={"content-type": "video/mp4"})

    real_client = httpx.AsyncClient

    def factory(**kwargs):
        return real_client(
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
            headers=kwargs.get("headers"),
        )

    monkeypatch.setattr(tasks.httpx, "AsyncClient", factory)
    monkeypatch.setattr(tasks, "url_is_safe_to_fetch", AsyncMock(return_value=True))

    with pytest.raises(FileTooLarge):
        _run(tasks._download_generic_file(
            "https://files.example/big.mp4", tmp_path, max_size_mb=1,
        ))
    assert list(tmp_path.iterdir()) == []

    path = _run(tasks._download_generic_file(
        "https://files.example/big.mp4", tmp_path, max_size_mb=3,
    ))
    assert path.stat().st_size == len(data)


# ---------------------------------------------------------------------------
# HLS با ffmpeg: -fs + رد کردن خروجی بریده‌شده + پاک‌سازی
# ---------------------------------------------------------------------------

def _fake_ffmpeg_writing(size):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        Path(cmd[-1]).write_bytes(b"x" * size)
        return SimpleNamespace(returncode=0, stderr=b"")

    return captured, fake_run


def test_worker_hls_ffmpeg_size_cap(tmp_path, monkeypatch):
    from worker import tasks

    captured, fake_run = _fake_ffmpeg_writing(2 * MB)
    monkeypatch.setattr(tasks.subprocess, "run", fake_run)
    with pytest.raises(FileTooLarge):
        _run(tasks._download_hls_with_ffmpeg(
            "https://example.com/v.m3u8", tmp_path, max_size_mb=1,
        ))
    assert "-fs" in captured["cmd"]
    assert captured["cmd"][captured["cmd"].index("-fs") + 1] == str(MB + 1)
    assert list(tmp_path.iterdir()) == []


def test_webapp_hls_ffmpeg_size_cap_and_under_limit(tmp_path, monkeypatch):
    from webapp import downloader as web_dl

    monkeypatch.setattr(web_dl, "url_is_safe_to_fetch", AsyncMock(return_value=True))
    captured, fake_run = _fake_ffmpeg_writing(2 * MB)

    # ffmpeg وب حالا async و قابل‌کشتنه (_run_ffmpeg) نه subprocess.run تو thread
    def _as_async(fake):
        async def fake_ffmpeg(cmd, job_id, timeout=180):
            result = fake(cmd)
            return result.returncode, result.stderr
        return fake_ffmpeg

    monkeypatch.setattr(web_dl, "_run_ffmpeg", _as_async(fake_run))
    with pytest.raises(FileTooLarge):
        _run(web_dl._download_hls_with_ffmpeg(
            "https://example.com/v.m3u8", tmp_path, max_size_mb=1,
        ))
    assert "-fs" in captured["cmd"]
    assert list(tmp_path.iterdir()) == []

    _, fake_run_small = _fake_ffmpeg_writing(1000)
    monkeypatch.setattr(web_dl, "_run_ffmpeg", _as_async(fake_run_small))
    path = _run(web_dl._download_hls_with_ffmpeg(
        "https://example.com/v.m3u8", tmp_path, max_size_mb=1,
    ))
    assert path is not None and path.stat().st_size == 1000


# ---------------------------------------------------------------------------
# MEGA: چک حجم قبل از دانلود
# ---------------------------------------------------------------------------

def _install_fake_mega(monkeypatch, *, size=None, info_error=False):
    state = {"downloaded": False}

    class FakeClient:
        def get_public_url_info(self, url):
            if info_error:
                raise RuntimeError("info failed")
            return {"size": size, "name": "file.bin"}

        def download_url(self, url, dest_path=None):
            state["downloaded"] = True
            path = Path(dest_path) / "file.bin"
            path.write_bytes(b"x" * 100)
            return str(path)

    class FakeMega:
        def login(self):
            return FakeClient()

    monkeypatch.setitem(sys.modules, "mega", SimpleNamespace(Mega=FakeMega))
    return state


def test_mega_too_large_rejected_before_download(tmp_path, monkeypatch):
    from utils.cloud_downloader import download_mega_file

    state = _install_fake_mega(monkeypatch, size=3 * MB)
    with pytest.raises(FileTooLarge):
        _run(download_mega_file(
            "https://mega.nz/file/abc#key", str(tmp_path), max_bytes=MB,
        ))
    assert state["downloaded"] is False
    assert list(tmp_path.iterdir()) == []


def test_mega_under_limit_and_info_failure_still_download(tmp_path, monkeypatch):
    from utils.cloud_downloader import download_mega_file

    _install_fake_mega(monkeypatch, size=100)
    info = _run(download_mega_file(
        "https://mega.nz/file/abc#key", str(tmp_path), max_bytes=MB,
    ))
    assert info is not None and Path(info.download_url).exists()

    # probe حجم fail شد: فایل سالم نباید از دست بره
    _install_fake_mega(monkeypatch, info_error=True)
    info = _run(download_mega_file(
        "https://mega.nz/file/abc#key", str(tmp_path), max_bytes=MB,
    ))
    assert info is not None


# ---------------------------------------------------------------------------
# spotidown: استریم با سقف + پاک‌سازی (قرارداد None فال‌بک حفظ می‌شه)
# ---------------------------------------------------------------------------

def test_spotidown_fetch_size_cap(tmp_path):
    from utils import spotidown_steel

    async def go(data, max_bytes):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(200, content=data)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            return await spotidown_steel._fetch(
                client, "https://example.com/a.mp3", tmp_path, max_bytes,
            )

    # فریم‌های معتبر MP3 (128kbps) - بایت‌های junk حالا با اعتبارسنجی
    # magic/duration رد می‌شن و این تست فقط سقف حجم رو می‌سنجه
    frame = b"\xff\xfb\x90\x00" + b"\x00" * 413
    assert _run(go(frame * 6000, MB)) is None
    assert list(tmp_path.iterdir()) == []

    data = frame * 2200  # ~۹۱۷KB ≈ ۵۷ ثانیه
    path = _run(go(data, MB))
    assert path is not None and path.stat().st_size == len(data)


# ---------------------------------------------------------------------------
# فایل آپلودی کاربر (worker): سقف قبل/حین دریافت از تلگرام
# ---------------------------------------------------------------------------

def test_uploaded_upfront_too_large(tmp_path):
    from worker import tasks

    status = SimpleNamespace(update=AsyncMock())
    with pytest.raises(FileTooLarge):
        _run(tasks._download_with_progress(
            "file-id", tmp_path / "big.bin", 2 * MB, status, "details",
            max_size_mb=1,
        ))


def test_uploaded_local_copy_size_cap_cleans_partial(tmp_path, monkeypatch):
    from worker import tasks

    remote = tmp_path / "remote.bin"
    remote.write_bytes(b"x" * (2 * MB))
    dest_dir = tmp_path / "job"
    dest_dir.mkdir()
    destination = dest_dir / "big.bin"

    fake_bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(
            file_path=str(remote), file_size=None,
        )),
    )
    monkeypatch.setattr(tasks, "bot", fake_bot)
    status = SimpleNamespace(update=AsyncMock())
    with pytest.raises(FileTooLarge):
        _run(tasks._download_with_progress(
            "file-id", destination, None, status, "details", max_size_mb=1,
        ))
    assert not destination.exists()
    assert not remote.exists()  # نسخه‌ی تکراری Local Bot API هم پاک شده


def test_uploaded_bot_download_fallback_size_cap(tmp_path, monkeypatch):
    from worker import tasks

    destination = tmp_path / "big.bin"

    async def fake_download(file_id, destination=None):
        Path(destination).write_bytes(b"x" * (2 * MB))
        await asyncio.sleep(30)

    fake_bot = SimpleNamespace(
        get_file=AsyncMock(side_effect=RuntimeError("get_file failed")),
        download=fake_download,
    )
    monkeypatch.setattr(tasks, "bot", fake_bot)
    status = SimpleNamespace(update=AsyncMock())
    with pytest.raises(FileTooLarge):
        _run(tasks._download_with_progress(
            "file-id", destination, None, status, "details", max_size_mb=1,
        ))
    assert not destination.exists()


# ---------------------------------------------------------------------------
# نگهبان حجم yt-dlp: مجموع ویدیو+صدای ادغامی هم از سقف رد نشه
# ---------------------------------------------------------------------------

def test_download_dir_exceeds_parts_sum_and_baseline(tmp_path):
    from utils.fast_download import download_dir_exceeds, snapshot_file_sizes

    (tmp_path / "old.mp3").write_bytes(b"x" * (2 * MB))  # تلاش قبلی همون job
    baseline = snapshot_file_sizes(tmp_path)
    assert not download_dir_exceeds(tmp_path, baseline, MB)

    (tmp_path / "v.f137.mp4.part").write_bytes(b"x" * (700 * 1024))
    (tmp_path / "v.f140.m4a.part").write_bytes(b"x" * (700 * 1024))
    # هر استریم جدا زیر سقفه ولی مجموعشون از سقف رد شده
    assert download_dir_exceeds(tmp_path, baseline, MB)


class _HangingProc:
    """پروسه‌ی جعلی yt-dlp که فایل‌های .part بزرگ می‌سازه و تموم نمی‌شه."""

    def __init__(self, watch_dir):
        self.returncode = None
        self.stdout = _EmptyStream()
        self.stderr = _EmptyStream()
        self._killed = asyncio.Event()
        (watch_dir / "v.f137.mp4.part").write_bytes(b"x" * (700 * 1024))
        (watch_dir / "v.f140.m4a.part").write_bytes(b"x" * (700 * 1024))

    def kill(self):
        self.returncode = -9
        self._killed.set()

    async def wait(self):
        await self._killed.wait()
        return self.returncode


def test_worker_ytdlp_watchdog_kills_oversized_merge(tmp_path, monkeypatch):
    from worker import tasks

    async def fake_exec(*cmd, **kwargs):
        return _HangingProc(tmp_path)

    monkeypatch.setattr(tasks.asyncio, "create_subprocess_exec", fake_exec)
    status = SimpleNamespace(update=AsyncMock())
    rc, stderr = _run(tasks._run_ytdlp_with_progress(
        ["yt-dlp", "https://example.com/v"], status, 60,
        max_size_mb=1, watch_dir=tmp_path,
    ))
    assert rc == 1 and "max-filesize" in stderr


def test_webapp_ytdlp_watchdog_kills_oversized_merge(tmp_path, monkeypatch):
    from webapp import downloader as web_dl

    async def fake_exec(*cmd, **kwargs):
        return _HangingProc(tmp_path)

    monkeypatch.setattr(web_dl.asyncio, "create_subprocess_exec", fake_exec)
    rc, stderr = _run(web_dl._run_ytdlp(
        ["yt-dlp", "https://example.com/v"], 1, 60, 1, tmp_path,
    ))
    assert rc == 1 and "max-filesize" in stderr
