"""
تست‌های utils/fast_download.py و utils/video_prep.py و اسم‌های یونیکد (بدون شبکه).

اجرا: python -m pytest tests/test_fast_download.py -v
"""
import asyncio
import os
import shutil
import struct
import subprocess
from pathlib import Path

import httpx
import pytest

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

from utils.fast_download import (
    IncompleteDownload,
    fetch_to_file,
    filename_from_headers,
    parse_content_range,
    pick_filename,
)
from utils.filename import (
    apply_custom_name,
    decode_name,
    ensure_extension,
    safe_local_filename,
    sanitize_remote_filename,
    sanitize_unicode_filename,
    truncate_filename,
)
from utils import video_prep

# اسم واقعیِ مشکل‌دار (تهِ مسیرِ tapecontent): فارسیِ URL-encode شده، > ۲۰۰ کاراکتر
LONG_ENCODED = (
    "138237_1080p+%D8%B3%D8%A7%DB%8C%D8%AA+%D9%86%D9%85%D9%88%D9%86%D9%87+%D8%AF%D8%A7%D9%86%D9%84%D9%88%D8%AF"
    "+%D9%81%DB%8C%D9%84%D9%85+%D8%A8%D8%A7+%DA%A9%DB%8C%D9%81%DB%8C%D8%AA+%D8%AE%DB%8C%D9%84%DB%8C+%D8%A8%D8%A7%D9%84%D8%A7"
    "+---example.test---.mp4"
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _safe(_url):
    return True


# ---------------------------------------------------------------------------
# اسم فایل
# ---------------------------------------------------------------------------

def test_decode_name_plus_and_percent():
    out = decode_name(LONG_ENCODED)
    assert "%" not in out and "سایت نمونه دانلود" in out and out.endswith(".mp4")
    assert decode_name("C++ notes.pdf") == "C++ notes.pdf"   # بدون %XX دست نخورده
    assert decode_name("a%2520b") == "a b"                   # دوبار encode


def test_old_truncation_bug_keeps_extension():
    # قبلاً [:200] کاراکتری «.mp4» رو می‌برید
    assert sanitize_remote_filename(LONG_ENCODED).endswith(".mp4")
    name = safe_local_filename(LONG_ENCODED)
    assert name.endswith(".mp4") and "%" not in name
    assert len(name.encode("utf-8")) <= 200


def test_truncate_by_bytes_persian():
    n = truncate_filename("ب" * 300 + ".mkv", 100)
    assert n.endswith(".mkv") and len(n.encode()) <= 100


def test_safe_local_filename_strips_path_and_unsafe():
    assert safe_local_filename("../../etc/passwd") == "passwd"
    assert safe_local_filename('فیلم: "خوب"?.mp4') == "فیلم_ _خوب__.mp4"
    assert safe_local_filename("..") == ""


def test_ensure_extension():
    assert ensure_extension("video", "video/mp4") == "video.mp4"
    assert ensure_extension("video.mkv", "video/mp4") == "video.mkv"
    assert ensure_extension("138237_1080p سایت", "application/octet-stream", ".mp4") == "138237_1080p سایت.mp4"
    assert ensure_extension("x", None) == "x"


def test_unicode_rename_accepts_persian():
    assert sanitize_unicode_filename("فیلم من") == "فیلم من"
    assert sanitize_unicode_filename("  a/b\\c:d  ") == "a b c d"
    assert sanitize_unicode_filename("///") is None
    assert sanitize_unicode_filename("") is None
    assert sanitize_unicode_filename(None) is None


def test_apply_custom_name_keeps_extension():
    assert apply_custom_name("فیلم من", ".mp4") == "فیلم من.mp4"
    assert apply_custom_name("clip.MP4", ".mp4") == "clip.MP4"
    assert apply_custom_name("clip", "") == "clip"


def test_filename_from_headers():
    assert filename_from_headers("attachment; filename*=UTF-8''%D9%81%DB%8C%D9%84%D9%85.mp4") == "فیلم.mp4"
    assert filename_from_headers('attachment; filename="a%20b.mkv"') == "a b.mkv"
    assert filename_from_headers("inline") is None


def test_pick_filename_prefers_title_and_keeps_ext():
    url = f"https://x.tapecontent.net/radosgw/abc/{LONG_ENCODED}?stream=1"
    name, src = pick_filename("", url, "video/mp4", "عنوان صفحه")
    assert src == "title" and name == "عنوان صفحه.mp4"
    name, src = pick_filename("", url, "video/mp4", None)
    assert src == "url" and name.endswith(".mp4") and "%" not in name


def test_parse_content_range():
    assert parse_content_range("bytes 0-0/502783782") == (0, 0, 502783782)
    assert parse_content_range("bytes 5-9/*") == (5, 9, None)
    assert parse_content_range(None) is None


# ---------------------------------------------------------------------------
# دانلود موازی / تکی با MockTransport
# ---------------------------------------------------------------------------

DATA = os.urandom(3 * 1024 * 1024 + 12345)


def _range_handler(data, stats, *, accept_ranges_header=False, drop_every=0, expire_once=False):
    state = {"n": 0, "expired": False}

    def handler(request: httpx.Request):
        stats.append(request.headers.get("range"))
        if request.url.path == "/get_video":
            return httpx.Response(302, headers={"location": "https://cdn.example/file.bin?tok=1"})
        if expire_once and "tok=1" in str(request.url) and len(stats) > 2 and not state["expired"]:
            state["expired"] = True
            return httpx.Response(403)
        rng = request.headers.get("range")
        hdrs = {"content-type": "video/mp4"}
        if accept_ranges_header:
            hdrs["accept-ranges"] = "bytes"
        if not rng:
            return httpx.Response(200, content=data, headers=hdrs)
        a, _, b = rng.split("=", 1)[1].partition("-")
        a = int(a)
        b = int(b) if b else len(data) - 1
        body = data[a:b + 1]
        state["n"] += 1
        if drop_every and state["n"] % drop_every == 0 and len(body) > 10:
            body = body[: len(body) // 3]   # قطعیِ وسط تکه (سرور کمتر از درخواست می‌ده)
        hdrs["content-range"] = f"bytes {a}-{a + len(body) - 1}/{len(data)}"
        return httpx.Response(206, content=body, headers=hdrs)

    return handler


def _fetch(tmp_path, handler, url="https://streamtape.example/get_video", **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False) as c:
            return await fetch_to_file(
                c, url, tmp_path, safety_check=_safe, chunk_bytes=256 * 1024,
                min_parallel_bytes=512 * 1024, **kw,
            )
    return _run(go())


def test_parallel_download_exact_bytes(tmp_path):
    stats = []
    res = _fetch(tmp_path, _range_handler(DATA, stats), connections=8)
    assert res.parallel and res.connections == 8
    assert res.size == len(DATA) == res.expected
    assert res.path.read_bytes() == DATA
    assert res.path.name == "file.bin"
    # چندین درخواست Range جدا (۱ پروب + تکه‌ها)
    assert sum(1 for r in stats if r and r != "bytes=0-") >= len(DATA) // (256 * 1024)


def test_parallel_resumes_after_partial_chunks(tmp_path):
    stats = []
    res = _fetch(tmp_path, _range_handler(DATA, stats, drop_every=3), connections=4)
    assert res.path.read_bytes() == DATA


def test_parallel_refreshes_expired_link(tmp_path):
    stats = []
    refreshed = []

    async def refresh():
        refreshed.append(1)
        return "https://cdn.example/file.bin?tok=2"

    res = _fetch(tmp_path, _range_handler(DATA, stats, expire_once=True), connections=4, refresh_url=refresh)
    assert refreshed and res.path.read_bytes() == DATA


def test_no_range_support_falls_back_to_single(tmp_path):
    def handler(request):
        return httpx.Response(200, content=DATA, headers={"content-type": "application/octet-stream"})

    res = _fetch(tmp_path, handler, url="https://files.example/dl/archive.zip", connections=8)
    assert not res.parallel and res.size == len(DATA)
    assert res.path.read_bytes() == DATA and res.path.name == "archive.zip"


def test_small_file_single_stream(tmp_path):
    small = b"x" * 1000
    stats = []
    res = _fetch(tmp_path, _range_handler(small, stats), connections=8)
    assert not res.parallel and res.path.read_bytes() == small


def test_single_stream_truncation_detected(tmp_path):
    class Short(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a" * 100

    def handler(request):
        return httpx.Response(200, stream=Short(), headers={"content-length": "1000"})

    with pytest.raises((IncompleteDownload, httpx.HTTPError)):
        _fetch(tmp_path, handler, url="https://files.example/x.bin")


def test_ssrf_redirect_blocked(tmp_path):
    def handler(request):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})

    async def check(url):
        return "169.254" not in url

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False) as c:
            await fetch_to_file(c, "https://ok.example/a", tmp_path, safety_check=check)

    with pytest.raises(RuntimeError):
        _run(go())


def test_range_ignored_midway_falls_back(tmp_path):
    # پروب 206 می‌ده ولی تکه‌ها 200 (سرور Range رو نصفه‌نیمه پیاده کرده) → استریم تکی
    def handler(request):
        rng = request.headers.get("range")
        if rng == "bytes=0-":
            return httpx.Response(206, content=DATA, headers={"content-range": f"bytes 0-{len(DATA)-1}/{len(DATA)}"})
        return httpx.Response(200, content=DATA)

    res = _fetch(tmp_path, handler, url="https://files.example/v.mp4", connections=4)
    assert not res.parallel and res.path.read_bytes() == DATA


# ---------------------------------------------------------------------------
# video_prep
# ---------------------------------------------------------------------------

def _box(t, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), t) + payload


def test_moov_after_mdat_detection(tmp_path):
    p1 = tmp_path / "a.mp4"
    p1.write_bytes(_box(b"ftyp", b"isom0000") + _box(b"mdat", b"x" * 100) + _box(b"moov", b"y" * 20))
    p2 = tmp_path / "b.mp4"
    p2.write_bytes(_box(b"ftyp", b"isom0000") + _box(b"moov", b"y" * 20) + _box(b"mdat", b"x" * 100))
    p3 = tmp_path / "c.bin"
    p3.write_bytes(b"PK\x03\x04" + b"0" * 100)
    assert video_prep.moov_after_mdat(p1) is True
    assert video_prep.moov_after_mdat(p2) is False
    assert video_prep.moov_after_mdat(p3) is False


needs_ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg missing")


def _make_video(path: Path, extra=()):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
         "-f", "lavfi", "-i", "sine=duration=3", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", "aac", *extra, str(path)],
        check=True, capture_output=True, timeout=120,
    )


@needs_ffmpeg
def test_prepare_adds_missing_extension_and_faststarts(tmp_path):
    src = tmp_path / "v.mp4"
    _make_video(src)   # ffmpeg پیش‌فرض moov رو ته فایل می‌ذاره
    assert video_prep.moov_after_mdat(src)
    noext = tmp_path / "138237_1080p سایت"   # اسم بریده‌شده بدون پسوند
    src.rename(noext)
    out, info = video_prep.prepare_for_telegram(noext)
    assert out.name.endswith(".mp4") and out.exists()
    assert not video_prep.moov_after_mdat(out)
    assert info and info.width == 320 and info.height == 240 and info.duration == 3
    assert video_prep.make_thumbnail(out, tmp_path / "thumb.jpg", info.duration)


@needs_ffmpeg
def test_prepare_remuxes_mkv_to_mp4_without_reencode(tmp_path):
    src = tmp_path / "clip.mkv"
    _make_video(src)
    out, info = video_prep.prepare_for_telegram(src)
    assert out.suffix == ".mp4" and not src.exists()
    assert info.vcodec == "h264"


@needs_ffmpeg
def test_prepare_leaves_non_video_alone(tmp_path):
    p = tmp_path / "notes.txt"
    p.write_text("hello")
    out, _ = video_prep.prepare_for_telegram(p)
    assert out == p and p.read_text() == "hello"


# ---------------------------------------------------------------------------
# سمت ارسال (worker/tasks.py)
# ---------------------------------------------------------------------------

def test_local_file_ref_and_rename(tmp_path, monkeypatch):
    from worker import tasks
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")
    monkeypatch.setattr(tasks.settings, "USE_LOCAL_BOT_API_SERVER", True)
    monkeypatch.setattr(tasks.settings, "LOCAL_BOT_API_URL", "http://localhost:8081")
    ref = tasks._local_file_ref(f, "فیلم من.mp4")
    assert ref and ref[0].startswith("file:///") and "%" in ref[0]
    assert Path(ref[1]).name == "فیلم من.mp4" and Path(ref[1]).exists()
    monkeypatch.setattr(tasks.settings, "LOCAL_BOT_API_URL", "http://telegram-bot-api:8081")
    assert tasks._local_file_ref(ref[1]) is None
    monkeypatch.setattr(tasks.settings, "USE_LOCAL_BOT_API_SERVER", False)
    assert tasks._local_file_ref(ref[1]) is None


def test_caption_title_is_decoded():
    from types import SimpleNamespace
    from worker.tasks import _build_caption_header_and_body
    job = SimpleNamespace(title="138237_1080p+%D8%B3%D8%A7%DB%8C%D8%AA.mp4", description=None)
    title, _ = _build_caption_header_and_body(job)
    assert "%D8" not in title and "سایت" in title


def test_is_video_file_and_probe_gate():
    from worker.tasks import _is_video_file, _should_probe_video
    assert _is_video_file("x.MP4") and _is_video_file("a.mkv") and not _is_video_file("a.zip")
    assert _should_probe_video("138237_1080p سایت") and not _should_probe_video("app.apk")


# ---------------------------------------------------------------------------
# سقف حجم حین دانلود (max_bytes)
# ---------------------------------------------------------------------------

from utils.fast_download import FileTooLarge, ytdlp_max_filesize_args  # noqa: E402


def test_max_bytes_upfront_content_length_rejected_before_writing(tmp_path):
    def handler(request):
        return httpx.Response(200, content=DATA, headers={"content-type": "video/mp4"})

    with pytest.raises(FileTooLarge) as ei:
        _fetch(tmp_path, handler, url="https://files.example/big.mp4",
               max_bytes=1024 * 1024)
    assert "سقف مجاز" in ei.value.user_message
    assert list(tmp_path.iterdir()) == []  # هیچ فایل ناقصی رو دیسک نمونده


def test_max_bytes_upfront_content_range_rejected_before_parallel(tmp_path):
    stats = []
    with pytest.raises(FileTooLarge):
        _fetch(tmp_path, _range_handler(DATA, stats), connections=8,
               max_bytes=len(DATA) - 1)
    # قبل از ftruncate/دانلود موازی رد شده؛ فایل sparse هم ساخته نشده
    assert list(tmp_path.iterdir()) == []


def test_max_bytes_streaming_unknown_length_aborts_and_cleans(tmp_path):
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                yield b"x" * (256 * 1024)

    def handler(request):
        # بدون Content-Length: فقط شمارش بایت حین استریم جلوش رو می‌گیره
        return httpx.Response(200, stream=Endless(),
                              headers={"content-type": "application/octet-stream"})

    with pytest.raises(FileTooLarge) as ei:
        _fetch(tmp_path, handler, url="https://files.example/x.bin",
               max_bytes=1024 * 1024)
    assert "سقف مجاز" in ei.value.user_message
    assert list(tmp_path.iterdir()) == []


def test_max_bytes_exact_limit_and_under_limit_ok(tmp_path):
    small = b"y" * 1000
    stats = []
    res = _fetch(tmp_path, _range_handler(small, stats), connections=8,
                 max_bytes=len(small))
    assert res.path.read_bytes() == small

    stats = []
    res = _fetch(tmp_path, _range_handler(DATA, stats), connections=8,
                 max_bytes=len(DATA))
    assert res.parallel and res.path.read_bytes() == DATA


def test_ytdlp_max_filesize_args():
    assert ytdlp_max_filesize_args(None) == []
    assert ytdlp_max_filesize_args(2000) == ["--max-filesize", "2000M"]
    assert ytdlp_max_filesize_args(0) == ["--max-filesize", "0M"]
