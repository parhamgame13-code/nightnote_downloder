"""لایه‌های جدید اینستاگرام (۲۰۲۶-۱۲): ترتیب fallback، رد پیش‌نمایش، آینه‌ها، GraphQL."""
import asyncio
import base64
import json

import httpx
import pytest

from utils import instagram_downloader as ig
from utils.instagram_downloader import InstagramMediaItem as Item
from utils.instagram_downloader import InstagramPost as Post

POST = "https://www.instagram.com/p/Dg-hEVJkZKB/"
REEL = "https://www.instagram.com/reel/Dg-hEVJkZKB/"


def _efg(tag: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({"vencode_tag": tag}).encode()).decode().rstrip("=")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    ig._POST_CACHE.clear()
    for k in ("IG_FALLBACK_PROXY", "YT_FALLBACK_PROXY", "GEO_PROXY", "IG_MIRRORS"):
        monkeypatch.delenv(k, raising=False)
    yield
    ig._POST_CACHE.clear()


def test_preview_detection():
    thumb = f"https://scontent.cdninstagram.com/v/x.jpg?efg={_efg('CAROUSEL_ITEM.xpidr.720.sdr.video_first_frame_thumbnail.C3.J')}"
    assert ig.is_preview_url(thumb)
    assert ig.is_preview_url("https://scontent.cdninstagram.com/v/x.jpg?stp=dst-jpg_e35_s150x150_tt6&x=1")
    assert not ig.is_preview_url("https://scontent.cdninstagram.com/v/x.jpg?stp=dst-jpg_e35_p1080x1080_tt6")
    assert not ig.is_preview_url("https://scontent.cdninstagram.com/o1/v/t16/f2/m84/AQ.mp4?efg=" + _efg("xpv_progressive.INSTAGRAM.CAROUSEL_ITEM.C3.720"))


def test_post_complete_rules():
    vid = Item("video", "https://scontent.cdninstagram.com/a.mp4")
    photo = Item("photo", "https://scontent.cdninstagram.com/a.jpg?stp=dst-jpg_p1080x1080")
    thumb = Item("photo", "https://scontent.cdninstagram.com/a.jpg?stp=dst-jpg_s150x150")
    assert ig._post_is_complete(Post(items=[vid]), REEL)
    assert not ig._post_is_complete(Post(items=[photo]), REEL)      # ریل بدون ویدیو = کاور
    assert ig._post_is_complete(Post(items=[photo, vid]), POST)
    assert not ig._post_is_complete(Post(items=[vid, thumb]), POST)  # یه آیتم پیش‌نمایش
    assert not ig._post_is_complete(None, POST)


def test_largest_prefers_lower_type_without_dimensions():
    best = ig._largest([{"type": 103, "url": "low"}, {"type": 101, "url": "high"}, {"type": 102, "url": "mid"}])
    assert best == "high"


def test_polaris_shaped_product_parses_carousel_of_videos():
    product = {"carousel_media": [
        {"media_type": 2, "video_versions": [{"type": 101, "url": f"https://cdn/{i}.mp4"}],
         "image_versions2": {"candidates": [{"url": "https://cdn/c.jpg", "width": 720, "height": 900}]}}
        for i in range(4)
    ], "caption": {"text": "سلام"}}
    post = ig._parse_api_data({"items": [product]})
    assert [i.type for i in post.items] == ["video"] * 4
    assert post.caption == "سلام"


def _patch_layers(monkeypatch, calls, **results):
    async def api(media_id, cf, proxy=None, state=None):
        calls.append(("api", cf, proxy))
        if results.get("rate_limit") and state is not None:
            state.note(401, "Please wait a few minutes before you try again.")
        return results.get("api_proxy") if proxy else results.get("api")

    async def polaris(url, proxy=None, state=None):
        calls.append(("graphql", proxy))
        return results.get("graphql_proxy") if proxy else results.get("graphql")

    async def mirrors(url, max_items=20):
        calls.append(("mirror",))
        return results.get("mirror")

    async def ytdlp(url, cookie_file=None, proxy=None):
        calls.append(("ytdlp", cookie_file))
        return results.get("ytdlp")

    async def embed(url, cookie_file=None):
        calls.append(("embed", cookie_file))
        return None

    async def html(url, cookie_file=None):
        calls.append(("html", cookie_file))
        return results.get("html")

    async def low_res(url, min_side=600):
        return results.get("low_res", True)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(ig, "_fetch_via_api", api)
    monkeypatch.setattr(ig, "_fetch_via_polaris", polaris)
    monkeypatch.setattr(ig, "_fetch_via_mirrors", mirrors)
    monkeypatch.setattr(ig, "_fetch_via_ytdlp", ytdlp)
    monkeypatch.setattr(ig, "_fetch_via_embed", embed)
    monkeypatch.setattr(ig, "_fetch_via_html_fallback", html)
    monkeypatch.setattr(ig, "_image_is_low_res", low_res)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)


def test_graphql_layer_used_when_api_rate_limited(monkeypatch):
    calls = []
    four = Post(items=[Item("video", f"https://cdn/{i}.mp4") for i in range(4)])
    _patch_layers(monkeypatch, calls, rate_limit=True, graphql=four)
    post = _run(ig.fetch_instagram_post(POST))
    assert len(post.items) == 4
    assert [c[0] for c in calls] == ["api", "graphql"]


def test_rate_limit_switches_egress_then_mirrors(monkeypatch):
    monkeypatch.setenv("YT_FALLBACK_PROXY", "socks5h://127.0.0.1:40000")
    calls = []
    good = Post(items=[Item("video", "https://cdn/a.mp4")])
    _patch_layers(monkeypatch, calls, rate_limit=True, graphql_proxy=good)
    post = _run(ig.fetch_instagram_post(POST))
    assert post is good
    assert ("graphql", "socks5h://127.0.0.1:40000") in calls


def test_no_proxy_falls_to_mirror_then_ytdlp(monkeypatch):
    calls = []
    good = Post(items=[Item("video", "https://cdn/a.mp4")])
    _patch_layers(monkeypatch, calls, rate_limit=True, ytdlp=good)
    post = _run(ig.fetch_instagram_post(POST))
    assert post is good
    names = [c[0] for c in calls]
    assert names.index("mirror") < names.index("ytdlp")


def test_tiny_og_preview_is_never_success(monkeypatch):
    calls = []
    thumb = Post(items=[Item("photo", "https://scontent.cdninstagram.com/x.jpg?stp=dst-jpg_s150x150")])
    _patch_layers(monkeypatch, calls, rate_limit=True, html=thumb, low_res=True)
    assert _run(ig.fetch_instagram_post(POST)) is None


def test_graphql_cover_only_for_reel_goes_to_next_layer(monkeypatch):
    calls = []
    cover = Post(items=[Item("photo", "https://cdn/c.jpg?stp=dst-jpg_p1080x1080")])
    good = Post(items=[Item("video", "https://cdn/r.mp4")])
    _patch_layers(monkeypatch, calls, graphql=cover, mirror=good)
    assert _run(ig.fetch_instagram_post(REEL)) is good


def test_result_is_cached(monkeypatch):
    calls = []
    good = Post(items=[Item("video", "https://cdn/a.mp4")])
    _patch_layers(monkeypatch, calls, api=None, graphql=good)
    _run(ig.fetch_instagram_post(POST))
    n = len(calls)
    _run(ig.fetch_instagram_post(POST))
    assert len(calls) == n


def test_mirrors_follow_items_until_missing_and_reject_foreign_redirects(monkeypatch):
    monkeypatch.setenv("IG_MIRRORS", "bad.example,good.example")

    def handler(req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        if path.startswith("/p/"):
            return httpx.Response(200, text='<meta property="og:description" content="x: &quot;کپشن&quot;">')
        if host == "bad.example":
            return httpx.Response(302, headers={"location": "https://evil.example/x.mp4"})
        parts = path.strip("/").split("/")   # videos|images, code, n
        kind, n = parts[0], int(parts[2])
        if n <= 2 and kind == "videos":
            return httpx.Response(302, headers={"location": f"https://scontent.cdninstagram.com/v{n}.mp4"})
        if n == 3 and kind == "images":
            return httpx.Response(302, headers={"location": "https://scontent.cdninstagram.com/i3.jpg"})
        return httpx.Response(200, text="")

    real = httpx.AsyncClient

    def client(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(ig.httpx, "AsyncClient", client)
    post = _run(ig._fetch_via_mirrors(POST))
    assert [(i.type, i.url.rsplit("/", 1)[1]) for i in post.items] == [
        ("video", "v1.mp4"), ("video", "v2.mp4"), ("photo", "i3.jpg")]
