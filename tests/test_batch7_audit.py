"""Batch 7 audit fixes: status-edit race/flood (18), bad thumbnail (19),
.part file selection (20), lite send/download concurrency (21), Spotify
playlist extraction (23), malformed-response fallbacks (24), self-destruct
companion messages (adult 3)."""
import asyncio
import json
import os
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from db.models import Base  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


async def _fresh_maker():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------- 18

class _FakeBot:
    def __init__(self, delay=0.05, fail_first_with=None):
        self.delay = delay
        self.edits = []
        self.fail_first_with = fail_first_with
        self.concurrent = 0
        self.max_concurrent = 0

    async def edit_message_text(self, *args, **kwargs):
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            await asyncio.sleep(self.delay)
            if self.fail_first_with is not None:
                exc, self.fail_first_with = self.fail_first_with, None
                raise exc
            self.edits.append(args[0] if args else kwargs.get("rich_message"))
        finally:
            self.concurrent -= 1


@pytest.fixture
def tasks_mod(monkeypatch):
    import worker.tasks as tasks

    async def _not_cancelled(job_id):
        return False

    monkeypatch.setattr(tasks, "_job_is_cancelled", _not_cancelled)
    return tasks


def _updater(tasks, bot, monkeypatch, min_interval=3.0):
    monkeypatch.setattr(tasks, "bot", bot)
    job = SimpleNamespace(id=1, chat_id=10, status_message_id=99)
    return tasks._StatusUpdater(job, min_interval=min_interval)


def test_status_updates_serialized_and_throttled(tasks_mod, monkeypatch):
    bot = _FakeBot(delay=0.05)
    updater = _updater(tasks_mod, bot, monkeypatch)

    async def scenario():
        # ۱۰ آپدیت همزمان: فقط اولی ادیت می‌شه، بقیه coalesce/throttle
        await asyncio.gather(*[
            updater.update(f"text-{i}") for i in range(10)
        ])
        await asyncio.sleep(0.1)

    _run(scenario())
    assert bot.max_concurrent == 1
    assert len(bot.edits) == 1


def test_status_retry_after_backs_off_without_blocking(tasks_mod, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter

    flood = TelegramRetryAfter(method=None, message="flood", retry_after=1)
    bot = _FakeBot(delay=0.0, fail_first_with=flood)
    updater = _updater(tasks_mod, bot, monkeypatch, min_interval=0.0)

    async def scenario():
        start = time.monotonic()
        await updater.update("first", force=True)
        # نباید ~۱ ثانیه خوابیده باشه (خواننده‌ی stdout yt-dlp بلاک نمی‌شه)
        assert time.monotonic() - start < 0.5
        # آپدیت بعدی داخل backoff فوری ادیت نمی‌زنه
        await updater.update("second", force=True)
        assert bot.edits == []
        # بعد از retry_after آخرین وضعیت خودکار فرستاده می‌شه
        await asyncio.sleep(2.3)
        assert bot.edits == ["second"]

    _run(scenario())


def test_status_force_update_deferred_not_dropped(tasks_mod, monkeypatch):
    bot = _FakeBot(delay=0.0)
    updater = _updater(tasks_mod, bot, monkeypatch, min_interval=0.3)

    async def scenario():
        await updater.update("a")
        await updater.update("b", force=True)  # force فاصله رو رد می‌کنه
        assert bot.edits == ["a", "b"]

    _run(scenario())


# ---------------------------------------------------------------- 19

def test_sanitize_thumbnail_converts_and_resizes(tasks_mod, tmp_path):
    from PIL import Image

    src = tmp_path / "cover.png"
    Image.new("RGB", (1200, 900), (200, 30, 30)).save(src, "PNG")
    out = tasks_mod._sanitize_thumbnail(src, tmp_path / "thumb.jpg")
    assert out is not None and out.exists()
    assert out.stat().st_size <= 200 * 1024
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert max(img.size) <= 320


def test_sanitize_thumbnail_rejects_garbage(tasks_mod, tmp_path):
    src = tmp_path / "cover.jpg"
    src.write_bytes(b"not an image at all" * 100)
    assert tasks_mod._sanitize_thumbnail(src) is None
    assert tasks_mod._sanitize_thumbnail(tmp_path / "missing.jpg") is None


# ---------------------------------------------------------------- 20

def test_pick_downloaded_media_excludes_part(tmp_path):
    from utils.ytdlp_extra import VIDEO_EXTS, pick_downloaded_media

    part = tmp_path / "video.mp4.part"
    part.write_bytes(b"x" * 10_000)
    frag = tmp_path / "video.part-Frag3"
    frag.write_bytes(b"x" * 20_000)
    real = tmp_path / "video.mp4"
    real.write_bytes(b"x" * 100)
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(b"x" * 5_000)
    sidecar = tmp_path / "video.info.json"
    sidecar.write_bytes(b"{}")

    picked = pick_downloaded_media(
        [part, frag, thumb, sidecar, real], VIDEO_EXTS
    )
    assert picked == real
    # فقط فایل ناقص = None، نه ارسال .part
    assert pick_downloaded_media([part, frag], VIDEO_EXTS) is None


def test_pick_downloaded_media_expected_ext_and_photo(tmp_path):
    from utils.ytdlp_extra import AUDIO_EXTS, IMAGE_EXTS, pick_downloaded_media

    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"x" * 50_000)
    audio = tmp_path / "song.m4a"
    audio.write_bytes(b"x" * 100)
    assert pick_downloaded_media([cover, audio], AUDIO_EXTS) == audio
    # جاب عکسی: خود عکس فایل اصلیه
    assert pick_downloaded_media([cover], IMAGE_EXTS) == cover
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    assert pick_downloaded_media([empty], AUDIO_EXTS) is None


# ---------------------------------------------------------------- 21

class _FakeTask:
    def __init__(self, queue, fn):
        self.queue = queue
        self.name = f"fake.{queue}"
        self._fn = fn

    def apply(self, args=None, kwargs=None, task_id=None):
        self._fn(*(args or ()))
        return SimpleNamespace(failed=lambda: False, result=None)


def test_lite_upload_runs_concurrently_with_download():
    from worker import lite

    download_started = threading.Event()
    release_download = threading.Event()
    upload_done = threading.Event()

    def slow_download():
        download_started.set()
        release_download.wait(timeout=5)

    lite._submit(_FakeTask("download", slow_download))
    assert download_started.wait(timeout=5)
    lite._submit(_FakeTask("upload", upload_done.set))
    # ارسال نباید پشت دانلودِ در حال انجام بمونه
    assert upload_done.wait(timeout=5)
    release_download.set()


def test_lite_uploads_fifo_order():
    from worker import lite

    order = []
    done = threading.Event()

    def make(i):
        def fn():
            time.sleep(0.02 * (3 - i))  # اولی کندتره؛ ترتیب نباید به‌هم بخوره
            order.append(i)
            if len(order) == 3:
                done.set()
        return fn

    for i in range(3):
        lite._submit(_FakeTask("upload", make(i)))
    assert done.wait(timeout=5)
    assert order == [0, 1, 2]


def test_lite_send_backpressure_bounds_pending(monkeypatch):
    from worker import lite

    monkeypatch.setattr(lite, "_send_slots", threading.BoundedSemaphore(1))
    release = threading.Event()
    started = threading.Event()
    second_submitted = threading.Event()

    lite._submit(_FakeTask("upload", lambda: (started.set(), release.wait(timeout=5))))
    assert started.wait(timeout=5)

    def submit_second():
        lite._submit(_FakeTask("upload", lambda: None))
        second_submitted.set()

    t = threading.Thread(target=submit_second, daemon=True)
    t.start()
    # اسلات پره: dispatch دوم باید صبر کنه (فایل‌ها روی دیسک جمع نشن)
    assert not second_submitted.wait(timeout=0.3)
    release.set()
    assert second_submitted.wait(timeout=5)
    t.join(timeout=5)


# ---------------------------------------------------------------- 23

def test_spotify_meta_apostrophe_not_truncated():
    from utils.spotify_downloader import _meta_content, _parse_track_meta

    html = (
        '<meta property="og:title" content="Don\'t Stop Me Now">'
        '<meta name="music:musician_description" content="Queen">'
        '<meta property="og:image" content="https://i.scdn.co/x.jpg">'
    )
    assert _meta_content(html, prop="og:title") == "Don't Stop Me Now"
    track = _parse_track_meta(html, "https://open.spotify.com/track/abc")
    assert track.title == "Don't Stop Me Now"
    assert track.artist == "Queen"
    # ترتیب برعکس اتریبیوت‌ها + کوتیشن تکی
    html2 = "<meta content='It&#x27;s My Life' property='og:title'>"
    assert _meta_content(html2, prop="og:title") == "It's My Life"


def _embed_html(track_ids, extra_uri=None):
    track_list = [
        {"uri": f"spotify:track:{tid}", "title": f"T{tid}", "artists": [{"name": "A"}]}
        for tid in track_ids
    ]
    data = {"props": {"pageProps": {"state": {"data": {
        "entity": {"trackList": track_list},
        "recommendations": [{"uri": f"spotify:track:{extra_uri}"}] if extra_uri else [],
    }}}}}
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(data) + "</script>"
        # لینک ترک پیشنهادی تو بدنه‌ی صفحه هم هست
        + (f'<a href="https://open.spotify.com/track/{extra_uri}">x</a>' if extra_uri else "")
    )


def test_spotify_embed_tracklist_order_dedupe_no_recommendations():
    from utils.spotify_downloader import _track_ids_from_embed_html

    ids = ["AAAAAAAAAAAAAAAAAAAAAA", "BBBBBBBBBBBBBBBBBBBBBB",
           "AAAAAAAAAAAAAAAAAAAAAA", "CCCCCCCCCCCCCCCCCCCCCC"]
    html = _embed_html(ids, extra_uri="DDDDDDDDDDDDDDDDDDDDDD")
    assert _track_ids_from_embed_html(html) == [
        "AAAAAAAAAAAAAAAAAAAAAA", "BBBBBBBBBBBBBBBBBBBBBB", "CCCCCCCCCCCCCCCCCCCCCC",
    ]
    assert _track_ids_from_embed_html("<html>no data</html>") == []
    assert _track_ids_from_embed_html(
        '<script id="__NEXT_DATA__">{broken json</script>'
    ) == []


def test_spotify_playlist_prefers_embed_structured(monkeypatch):
    from utils import spotify_downloader as sd

    embed = _embed_html(
        ["AAAAAAAAAAAAAAAAAAAAAA", "BBBBBBBBBBBBBBBBBBBBBB"],
        extra_uri="DDDDDDDDDDDDDDDDDDDDDD",
    )
    fetched = []

    async def fake_fetch(url):
        fetched.append(url)
        if "/embed/" in url:
            return embed
        return '<a href="https://open.spotify.com/track/EEEEEEEEEEEEEEEEEEEEEE">x</a>'

    monkeypatch.setattr(sd, "_fetch_html", fake_fetch)
    urls = _run(sd.fetch_spotify_playlist_tracks(
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
    ))
    assert urls == [
        "https://open.spotify.com/track/AAAAAAAAAAAAAAAAAAAAAA",
        "https://open.spotify.com/track/BBBBBBBBBBBBBBBBBBBBBB",
    ]
    assert len(fetched) == 1  # صفحه‌ی اصلی اصلاً خونده نشد


def test_spotify_embed_track_entity_apostrophe():
    from utils.spotify_downloader import _track_entity_from_embed_html

    tid = "AAAAAAAAAAAAAAAAAAAAAA"
    data = {"props": {"entity": {
        "uri": f"spotify:track:{tid}", "name": "Don't Stop",
        "artists": [{"name": "Queen"}, "junk", {"name": "X"}],
    }}}
    html = '<script id="__NEXT_DATA__">' + json.dumps(data) + "</script>"
    entity = _track_entity_from_embed_html(html, tid)
    assert entity == {"title": "Don't Stop", "artist": "Queen, X"}


# ---------------------------------------------------------------- 24

def test_twitter_parse_malformed():
    from utils.twitter_downloader import _parse_tweet_result

    assert _parse_tweet_result(None) is None
    assert _parse_tweet_result([]) is None
    assert _parse_tweet_result({"data": {"tweetResult": {"result": "x"}}}) is None
    tweet = _parse_tweet_result({"data": {"tweetResult": {"result": {
        "legacy": {
            "full_text": "hi",
            "entities": {"urls": ["junk", {"url": 5}], "media": "junk"},
            "extended_entities": {"media": [
                "junk",
                {"type": "video", "video_info": {"variants": [
                    {"bitrate": "high", "url": "https://v/low.mp4"},
                    {"bitrate": 1000, "url": "https://v/best.mp4"},
                    {"bitrate": 500},
                ]}},
                {"type": "photo", "media_url_https": 42},
            ]},
        },
        "core": {"user_results": {"result": {"legacy": "junk"}}},
    }}}})
    assert tweet is not None and tweet.text == "hi"
    assert [m.url for m in tweet.medias] == ["https://v/best.mp4"]


def test_instagram_parse_malformed():
    from utils.instagram_downloader import _largest, _parse_api_data, _parse_embed_html

    assert _parse_api_data(None) is None
    assert _parse_api_data({"items": "junk"}) is None
    assert _parse_api_data({"items": [{"caption": "junk", "carousel_media": "junk"}]}) is None
    post = _parse_api_data({"items": [{
        "caption": {"text": "cap"},
        "image_versions2": {"candidates": [
            "junk", {"url": "https://i/small.jpg", "width": "100", "height": "100"},
            {"url": "https://i/big.jpg", "width": 1080, "height": 1080},
        ]},
        "clips_metadata": {"music_info": "junk"},
    }]})
    assert post is not None
    assert post.items[0].url == "https://i/big.jpg"
    assert _largest("junk") is None
    assert _parse_embed_html('"contextJSON":"{broken"') is None


def test_pinterest_video_pin_no_cover():
    from utils.pinterest_downloader import _parse_pin_data

    # videos هست ولی لینک ویدیو درنمیاد: کاور تحویل داده نمی‌شه
    media = _parse_pin_data({
        "title": "v",
        "videos": {"video_list": {"V_720P": {"width": "x", "height": None}}},
        "images": {"orig": {"url": "https://i/cover.jpg", "width": 100, "height": 100}},
    }, "123", "detailed")
    assert media is None
    # پین عکسی معمولی هنوز کار می‌کنه
    media = _parse_pin_data({
        "title": "p",
        "images": {"orig": {"url": "https://i/pic.jpg", "width": "100", "height": 100}},
    }, "123", "detailed")
    assert media is not None and media.type == "photo"
    assert _parse_pin_data("junk", "123", "detailed") is None
    assert _parse_pin_data({"videos": "junk", "images": {}}, "123", "detailed") is None


def test_cloud_json_dict_and_pixeldrain_broken(monkeypatch):
    from utils import cloud_downloader as cd

    class Resp:
        status_code = 200

        def json(self):
            raise ValueError("broken json")

    assert cd._json_dict(Resp()) == {}

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return Resp()

    monkeypatch.setattr(cd.httpx, "AsyncClient", FakeClient)
    assert _run(cd.resolve_pixeldrain("https://pixeldrain.com/u/abc123")) is None


def test_tiktok_malformed_payload(monkeypatch):
    from utils import tiktok_downloader as tt

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return ["not", "a", "dict"]

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            return Resp()

    monkeypatch.setattr(tt.httpx, "AsyncClient", FakeClient)
    assert _run(tt.fetch_tiktok_video("https://www.tiktok.com/@a/video/123")) is None


# ---------------------------------------------------------------- adult 3

def test_track_and_pop_extra_messages(tasks_mod, monkeypatch):
    engine, maker = _run(_fresh_maker())
    monkeypatch.setattr(tasks_mod, "async_session_maker", maker)

    async def scenario():
        await tasks_mod._track_extra_message(7, 111)
        await tasks_mod._track_extra_message(7, 222)
        await tasks_mod._track_extra_message(7, 111)  # تکراری ثبت نمی‌شه
        async with maker() as session:
            ids = await tasks_mod._pop_tracked_extra_messages(session, 7)
            assert ids == [111, 222]
            # بعد از مصرف رکورد پاک شده
            assert await tasks_mod._pop_tracked_extra_messages(session, 7) == []
        await engine.dispose()

    _run(scenario())


def test_send_direct_link_message_tracks_id(tasks_mod, monkeypatch):
    engine, maker = _run(_fresh_maker())
    monkeypatch.setattr(tasks_mod, "async_session_maker", maker)

    class Bot:
        async def send_message(self, *a, **kw):
            return SimpleNamespace(message_id=555)

    monkeypatch.setattr(tasks_mod, "bot", Bot())

    async def scenario():
        sent = await tasks_mod._send_direct_link_message(
            9, 10, None, "tok", "https://x/dl", track=True
        )
        assert sent.message_id == 555
        async with maker() as session:
            assert await tasks_mod._pop_tracked_extra_messages(session, 9) == [555]
        await engine.dispose()

    _run(scenario())


def test_delete_direct_link_task_removes_file(tasks_mod, monkeypatch, tmp_path):
    engine, maker = _run(_fresh_maker())
    monkeypatch.setattr(tasks_mod, "async_session_maker", maker)
    monkeypatch.setattr(tasks_mod.settings, "DIRECT_LINK_DIR", str(tmp_path))
    folder = tmp_path / "sometoken123"
    folder.mkdir()
    (folder / "file.mp4").write_bytes(b"x")

    # تسک celery رو مستقیم (sync) صدا می‌زنیم، بدون صف
    tasks_mod.delete_direct_link_task.run("sometoken123")
    assert not folder.exists()
    _run(engine.dispose())
