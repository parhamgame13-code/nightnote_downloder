"""
تست‌های واحد utils/streamtape.py (بدون شبکه - صفحه‌ی نمونه‌ی ذخیره‌شده + httpx.MockTransport)

اجرا: python -m pytest tests/test_streamtape.py -v
"""
import asyncio
from pathlib import Path

import httpx
import pytest

from utils.link_detector import LinkDetector, SiteType
from utils.streamtape import (
    MSG_NO_ID,
    MSG_REMOVED,
    StreamtapeError,
    eval_js_string_expr,
    extract_video_id,
    find_download_link,
    is_removed_page,
    is_streamtape_url,
    parse_page,
    parse_title,
    resolve_streamtape,
)

DATA = Path(__file__).parent / "data"
VIDEO_HTML = (DATA / "streamtape_video.html").read_text(encoding="utf-8")
REMOVED_HTML = (DATA / "streamtape_removed.html").read_text(encoding="utf-8")
VID = "oAyl8rV67auW39"
EXPECTED = (
    "https://streamtape.com/get_video?id=oAyl8rV67auW39&expires=1797363122"
    "&ip=G0WsDRInDS9X&token=vx4KFCYFqOQq&stream=1"
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# --- تشخیص دامنه و id ---------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://streamtape.com/v/oAyl8rV67auW39/Jellyfish.mp4",
    "https://streamtape.to/e/abcDEF123456",
    "https://www.streamtape.net/v/abcDEF123456/",
    "https://streamtape.xyz/v/abcDEF123456",
    "streamta.pe/v/abcDEF123456/x.mp4",
    "https://strtape.cloud/e/abcDEF123456",
    "https://strtapeadblocker.xyz/v/ZzXdOqgqB4Sq1l3/",
    "https://strcloud.link/e/abcDEF123456",
])
def test_detected_as_streamtape(url):
    assert is_streamtape_url(url)
    assert LinkDetector.detect_site(url) == SiteType.STREAMTAPE
    assert extract_video_id(url)


def test_mp4_named_link_not_direct_video():
    # لینک /v/<id>/name.mp4 نباید اشتباهی DIRECT_VIDEO تشخیص داده بشه
    url = "https://streamtape.com/v/oAyl8rV67auW39/Jellyfish_1080_10s_5MB.mp4"
    assert LinkDetector.detect_site(url) == SiteType.STREAMTAPE
    assert extract_video_id(url) == VID


@pytest.mark.parametrize("url", [
    "https://example.com/v/abcDEF123456",
    "https://youtube.com/watch?v=abc",
    "https://notstreamtape.example.org/v/abcdefgh",
])
def test_other_sites_not_streamtape(url):
    assert not is_streamtape_url(url)


def test_homepage_has_no_id():
    assert extract_video_id("https://streamtape.com/") is None
    assert extract_video_id("https://streamtape.com/api") is None


# --- evaluator ----------------------------------------------------------------

@pytest.mark.parametrize("expr,expected", [
    ("'ab' + ('xyzcd').substring(3)", "abcd"),
    ("\"ab\" + ''+ ('xcdcd').substring(1).substring(2)", "abcd"),
    ("'ab'+('zzcdzz').substring(2, 4)", "abcd"),
    ("'ab'+('zzcdzz').slice(2,-2)", "abcd"),
    ("'ab'+('zzcdzz').substr(2,2)", "abcd"),
    ("('a' + 'bc').substring(1) + 'd'", "bcd"),
    ("'ab' + ('cd').substring(5, 0)", "abcd"),   # JS: آرگومان‌های جابه‌جا
])
def test_eval_js_string_expr(expr, expected):
    assert eval_js_string_expr(expr) == expected


def test_eval_rejects_code():
    with pytest.raises(ValueError):
        eval_js_string_expr("'a' + window.foo()")


# --- پارس صفحه ----------------------------------------------------------------

def test_find_download_link_ignores_decoys():
    # ideoooolink یه id اشتباه می‌ده (decoy)، و div های ثابت توکن غلط دارن
    assert find_download_link(VIDEO_HTML, VID) == EXPECTED


def test_parse_page_title_and_link():
    v = parse_page(VIDEO_HTML, VID, "https://streamtape.com/v/oAyl8rV67auW39/")
    assert v.title == "Jellyfish_1080_10s_5MB.mp4"
    assert v.download_url == EXPECTED


def test_robotlink_variant_double_quotes_and_two_arg_substring():
    html = (
        "<title>My Clip.mp4 at Streamtape.com</title><script>"
        "document.getElementById(\"robotlink\").innerHTML = \"//streamtape.to/get_video?id=ab\""
        " + ('QQcdEF123456&expires=1&ip=X&token=TTT').substring(2, 38);</script>"
    )
    link = find_download_link(html, "abcdEF123456")
    assert link == "https://streamtape.to/get_video?id=abcdEF123456&expires=1&ip=X&token=TTT&stream=1"
    assert parse_title(html) == "My Clip.mp4"


def test_split_inside_get_video_word():
    # نمونه‌ی واقعی: کلمه‌ی get_video خودش بین دو رشته شکسته شده
    html = (
        "<script>document.getElementById('ideoooolink').innerHTML = \"/streamtape.com/get_v\" + ''+ "
        "('xcddideo?id=oAyl8rV67auW39&expires=1&ip=X&token=TK').substring(1).substring(2);\n"
        "document.getElementById('norobotlink').innerHTML = '//streamtape.com/get_' + "
        "('xcdvideo?id=oAyl8rV67auW39&expires=1&ip=X&token=TK').substring(1).substring(2);</script>"
    )
    assert find_download_link(html, VID) == (
        "https://streamtape.com/get_video?id=oAyl8rV67auW39&expires=1&ip=X&token=TK&stream=1"
    )
    assert not is_removed_page(html)


def test_no_matching_id_returns_none():
    html = (
        "<script>document.getElementById('robotlink').innerHTML = '//streamtape.com/get_video?id=zz'"
        " + ('1zzzzzzzz&token=a').substring(1);"
        "document.getElementById('x').innerHTML = '//streamtape.com/get_video?id=yy'"
        " + ('1yyyyyyyy&token=a').substring(1);</script>"
    )
    assert find_download_link(html, "abcdefgh") is None


def test_removed_page():
    assert is_removed_page(REMOVED_HTML)
    assert not is_removed_page(VIDEO_HTML)
    with pytest.raises(StreamtapeError) as ei:
        parse_page(REMOVED_HTML, VID)
    assert ei.value.kind == "removed"


def test_page_without_link_is_parse_error():
    with pytest.raises(StreamtapeError) as ei:
        parse_page("<html><title>x</title></html>", VID)
    assert ei.value.kind == "parse"


# --- resolve با شبکه‌ی mock ---------------------------------------------------

def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_resolve_ok_and_embed_converted_to_v():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["ua"] = request.headers.get("user-agent", "")
        return httpx.Response(200, text=VIDEO_HTML)

    async def go():
        async with _client(handler) as c:
            return await resolve_streamtape(f"https://streamtape.to/e/{VID}", client=c)

    v = _run(go())
    assert seen["url"] == f"https://streamtape.com/v/{VID}/"
    assert "Mozilla" in seen["ua"]
    assert v.download_url == EXPECTED
    assert v.title == "Jellyfish_1080_10s_5MB.mp4"


def test_resolve_removed_404():
    async def go():
        async with _client(lambda r: httpx.Response(404, text=REMOVED_HTML)) as c:
            return await resolve_streamtape(f"https://streamtape.com/v/{VID}/x.mp4", client=c)

    with pytest.raises(StreamtapeError) as ei:
        _run(go())
    assert ei.value.kind == "removed"
    assert ei.value.user_message == MSG_REMOVED


def test_resolve_homepage_asks_for_full_link_without_network():
    def handler(request):  # نباید صدا زده بشه
        raise AssertionError("network used for homepage")

    async def go():
        async with _client(handler) as c:
            return await resolve_streamtape("https://streamtape.com/", client=c)

    with pytest.raises(StreamtapeError) as ei:
        _run(go())
    assert ei.value.kind == "no_id"
    assert ei.value.user_message == MSG_NO_ID
    assert "/v/" in MSG_NO_ID


def test_resolve_network_error():
    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    async def go():
        async with _client(handler) as c:
            return await resolve_streamtape(f"https://streamtape.com/v/{VID}", client=c)

    with pytest.raises(StreamtapeError) as ei:
        _run(go())
    assert ei.value.kind == "network"
