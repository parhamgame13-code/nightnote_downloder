"""
تست‌های Batch 3 ممیزی: تشخیص هاست جعلی، SSRF ریدایرکت، اعتبارسنجی spotidown.

اجرا: pytest tests/test_batch3_audit.py -v
"""
import asyncio
import socket

import httpx
import pytest

from utils.adult_sites import is_adult_url
from utils.cache_key import get_cache_hash, normalize_url
from utils.link_detector import LinkDetector, SiteType
from utils.url_safety import (
    UnsafeUrlError,
    safe_request_hooks,
    url_is_safe_to_fetch,
    url_is_safe_to_fetch_sync,
)

MEGA = "https://mega" + ".nz"


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# ۳. تشخیص سایت بر اساس hostname واقعی، نه substring
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://www.youtube.com/watch?v=abc", SiteType.YOUTUBE),
        ("https://m.youtube.com/watch?v=abc", SiteType.YOUTUBE),
        ("https://youtube.com./watch?v=abc", SiteType.YOUTUBE),  # نقطه‌ی انتهایی = همون دامنه
        ("https://fakeyoutube.com/watch?v=abc", SiteType.UNKNOWN),
        ("https://youtube.com.evil.example/watch?v=abc", SiteType.UNKNOWN),
        ("https://evil.example/youtube.com/watch?v=abc", SiteType.UNKNOWN),
        ("https://www.youtube.com@evil.example/watch?v=abc", SiteType.UNKNOWN),
        ("https://notinstagram.com/reel/abc/", SiteType.UNKNOWN),
        ("https://instagram.com.evil.example/p/abc/", SiteType.UNKNOWN),
        ("https://www.instagram.com/reel/abc/", SiteType.INSTAGRAM_REEL),
        ("https://open.spotify.com/track/abc", SiteType.SPOTIFY),
        ("https://open.spotify.com.evil.example/track/abc", SiteType.UNKNOWN),
        ("https://vm.tiktok.com/abc/", SiteType.TIKTOK),
        ("https://tiktok.com.evil.example/@u/video/1", SiteType.UNKNOWN),
        ("https://www.pinterest.com/pin/123/", SiteType.PINTEREST),
        ("https://pinterest.de/pin/123/", SiteType.PINTEREST),
        ("https://uk.pinterest.com/pin/123/", SiteType.PINTEREST),
        ("https://pinterest.co.uk/pin/123/", SiteType.PINTEREST),
        ("https://pinterest.com.evil.example/pin/123/", SiteType.UNKNOWN),
        ("https://pinterest.evil.example/pin/123/", SiteType.UNKNOWN),
        ("https://www.mediafire.com/file/abc/x.zip/file", SiteType.MEDIAFIRE),
        ("https://mediafire.com.evil.example/file/abc/x.zip/file", SiteType.UNKNOWN),
        (f"{MEGA}/file/abc#KEY", SiteType.MEGA),
        ("https://mega" + ".nz.evil.example/file/abc#KEY", SiteType.UNKNOWN),
        ("youtube.com/watch?v=abc", SiteType.YOUTUBE),  # بدون scheme
    ],
)
def test_detect_site_host_matrix(url, expected):
    assert LinkDetector.detect_site(url) == expected


def test_extract_id_rejects_fake_host():
    assert LinkDetector.extract_id(
        "https://youtube.com.evil.example/watch?v=abc", SiteType.YOUTUBE
    ) is None
    assert LinkDetector.is_playlist(
        "https://youtube.com.evil.example/playlist?list=x", SiteType.YOUTUBE
    ) is False


# ---------------------------------------------------------------------------
# ۳. کلید کش: هاست جعلی با لینک واقعی تصادم نمی‌کنه؛ کلید MEGA حفظ می‌شه
# ---------------------------------------------------------------------------

def test_cache_fake_youtube_host_does_not_collide():
    real = get_cache_hash("https://www.youtube.com/watch?v=abc", "best", "video")
    fake = get_cache_hash("https://youtube.com.evil.example/watch?v=abc", "best", "video")
    fake2 = get_cache_hash("https://fakeyoutube.com/watch?v=abc", "best", "video")
    assert real != fake
    assert real != fake2
    # فرم‌های واقعی همون ویدیو هنوز یه کلید می‌گیرن
    assert real == get_cache_hash("https://youtu.be/abc", "best", "video")
    assert real == get_cache_hash("https://www.youtube.com/shorts/abc", "best", "video")
    assert real == get_cache_hash("https://youtube.com./watch?v=abc&t=5", "best", "video")


def test_cache_query_noise_only_for_real_platform_host():
    # روی هاست جعلی query بخشی از هویته و نباید حذف بشه
    a = normalize_url("https://spotify.com.evil.example/track/abc?si=1")
    b = normalize_url("https://spotify.com.evil.example/track/abc?si=2")
    assert a != b


def test_mega_fragment_key_preserved():
    url = f"{MEGA}/file/abc123#SecretKey42"
    assert normalize_url(url) == url
    assert get_cache_hash(url, "best", "document") != get_cache_hash(
        f"{MEGA}/file/abc123#OtherKey", "best", "document"
    )
    # استخراج از متن پیام هم کلید رو نمی‌بره
    assert LinkDetector.extract_url(f"ببین {url} دانلود کن") == url


def test_adult_trailing_dot_host():
    assert is_adult_url("https://pornhub.com./view_video.php?viewkey=x")
    assert is_adult_url("https://www.pornhub.com./view_video.php?viewkey=x")
    assert not is_adult_url("https://pornhub.com.evil.example/x")


# ---------------------------------------------------------------------------
# ۴. SSRF: ریدایرکت به آدرس داخلی بلاک، عمومی مجاز، هدر احراز هویت محدود
# ---------------------------------------------------------------------------

def _client(handler, **hook_kwargs):
    hook_kwargs.setdefault("resolve_dns", False)
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        headers={"X-CSRFToken": "sekret", "Cookie": "sessionid=abc"},
        event_hooks=safe_request_hooks(
            sensitive_headers=("x-csrftoken", "cookie"),
            sensitive_domains=("instagram.com",),
            **hook_kwargs,
        ),
    )


def test_redirect_to_private_ip_blocked():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if "start" in str(request.url):
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8081/admin"})
        return httpx.Response(200, text="internal")

    async def go():
        async with _client(handler) as c:
            with pytest.raises(UnsafeUrlError):
                await c.get("https://www.instagram.com/start")

    _run(go())
    assert seen == ["https://www.instagram.com/start"]  # درخواست داخلی اصلاً ارسال نشد


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/x",
        "http://[::1]/x",
        "http://2130706433/x",
        "http://localhost:8081/x",
    ],
)
def test_redirect_to_internal_targets_blocked(target):
    def handler(request):
        return httpx.Response(302, headers={"location": target})

    async def go():
        async with _client(handler) as c:
            with pytest.raises(UnsafeUrlError):
                await c.get("https://pin.it/abc")

    _run(go())


def test_public_redirect_allowed_and_auth_stripped_cross_host():
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("x-csrftoken"), request.headers.get("cookie")))
        if "instagram" in str(request.url):
            return httpx.Response(302, headers={"location": "https://cdn.example.com/media.mp4"})
        return httpx.Response(200, text="ok")

    async def go():
        async with _client(handler) as c:
            resp = await c.get("https://www.instagram.com/p/abc/")
            assert resp.status_code == 200

    _run(go())
    assert seen[0][1] == "sekret"  # روی خود اینستاگرام هست
    assert seen[1][1] is None and seen[1][2] is None  # به هاست غریبه نمی‌رسه


def test_auth_kept_on_instagram_subdomain_redirect():
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-csrftoken"))
        if "www" in str(request.url):
            return httpx.Response(302, headers={"location": "https://i.instagram.com/api/x"})
        return httpx.Response(200, text="ok")

    async def go():
        async with _client(handler) as c:
            await c.get("https://www.instagram.com/p/abc/")

    _run(go())
    assert seen == ["sekret", "sekret"]


def test_dns_rebinding_hostname_blocked(monkeypatch):
    def fake_getaddrinfo(host, *args, **kwargs):
        ip = "127.0.0.1" if host == "rebind.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr("utils.url_safety.socket.getaddrinfo", fake_getaddrinfo)
    for var in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    assert _run(url_is_safe_to_fetch("https://rebind.example/x")) is False
    assert _run(url_is_safe_to_fetch("https://public.example/x")) is True
    assert url_is_safe_to_fetch_sync("https://rebind.example/x") is False
    assert url_is_safe_to_fetch_sync("https://public.example/x") is True


def test_spotify_curl_redirect_to_private_blocked(monkeypatch):
    from utils import spotify_downloader as sd

    monkeypatch.setattr(
        sd, "url_is_safe_to_fetch_sync",
        lambda u: url_is_safe_to_fetch_sync(u, resolve_dns=False),
    )

    class Resp:
        def __init__(self, status, location=None):
            self.status_code = status
            self.headers = {"location": location} if location else {}
            self.url = "https://spotify.link/abc"
            self.text = ""

    calls = []

    class FakeCurl:
        @staticmethod
        def get(url, **kwargs):
            calls.append(url)
            assert kwargs.get("allow_redirects") is False
            if "spotify.link" in url:
                return Resp(302, "http://127.0.0.1:8081/admin")
            return Resp(200)

    with pytest.raises(UnsafeUrlError):
        sd._curl_get_safe(FakeCurl, "https://spotify.link/abc")
    assert calls == ["https://spotify.link/abc"]


def test_spotify_canonical_rejects_fake_host():
    from utils.spotify_downloader import canonical_spotify_url, is_track_url

    fake = "https://open.spotify.com.evil.example/track/1234567890abc"
    assert canonical_spotify_url(fake) == fake
    assert is_track_url(fake) is False
    assert is_track_url("https://open.spotify.com/track/1234567890abc") is True


# ---------------------------------------------------------------------------
# ۵. spotidown: پاسخ غیرصوتی/پیش‌نمایش قبول نمی‌شه
# ---------------------------------------------------------------------------

_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 413  # فریم MP3 معتبر 128kbps


def _spotidown_fetch(tmp_path, data, content_type="audio/mpeg"):
    from utils import spotidown_steel

    async def go():
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200, content=data, headers={"content-type": content_type}
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            return await spotidown_steel._fetch(
                client, "https://cdn.example.com/a.mp3", tmp_path, None
            )

    return _run(go())


def test_spotidown_html_error_rejected(tmp_path):
    data = b"<html><body>error</body></html>" + b"x" * 100_000
    assert _spotidown_fetch(tmp_path, data) is None
    assert list(tmp_path.iterdir()) == []


def test_spotidown_zip_rejected(tmp_path):
    data = b"PK\x03\x04" + b"x" * 200_000
    assert _spotidown_fetch(tmp_path, data, "application/octet-stream") is None


def test_spotidown_non_audio_content_type_rejected(tmp_path):
    assert _spotidown_fetch(tmp_path, _FRAME * 2200, "text/html") is None


def test_spotidown_short_preview_rejected(tmp_path):
    # ~۳۰ ثانیه پیش‌نمایش/تبلیغ: فریم معتبر ولی کوتاه
    assert _spotidown_fetch(tmp_path, _FRAME * 1150) is None
    assert list(tmp_path.iterdir()) == []


def test_spotidown_full_track_accepted(tmp_path):
    data = _FRAME * 2200  # ~۵۷ ثانیه
    path = _spotidown_fetch(tmp_path, data)
    assert path is not None and path.stat().st_size == len(data)


def test_spotidown_id3_tagged_track_accepted(tmp_path):
    id3 = b"ID3\x03\x00\x00\x00\x00\x00\x00"  # تگ خالی ۱۰ بایتی
    path = _spotidown_fetch(tmp_path, id3 + _FRAME * 2200)
    assert path is not None


def test_spotidown_download_urls_ignores_zip():
    from utils.spotidown_steel import _download_urls

    events = [
        {"method": "Network.responseReceived", "params": {"response": {
            "mimeType": "application/zip", "url": "https://x.example/album.zip"}}},
        {"method": "Network.responseReceived", "params": {"response": {
            "mimeType": "audio/mpeg", "url": "https://x.example/track.mp3"}}},
    ]
    assert _download_urls(events) == ["https://x.example/track.mp3"]
