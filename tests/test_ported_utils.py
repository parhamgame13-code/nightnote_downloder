"""
تست‌های ماژول‌های خالصِ پورت‌شده از media-downloader:
کارت اطلاعات، آرگومان‌های yt-dlp (Referer/POT/impersonate/کوکی)، استخراج MP3،
اعتبارسنجی cookies.txt، جاروی فایل‌های یتیم، بخش ۱۸+، عضویت اجباری، سقف روزانه.
بدون شبکه/تلگرام/دیتابیس.
"""
import os
import shutil
import subprocess
import time

import pytest

from utils import ytdlp_extra
from utils.adult_sites import adult_gate, is_adult_url
from utils.cookies_file import save_cookies_atomic, validate_netscape_cookies
from utils.force_join import is_not_joined, is_private_invite, join_button_label, parse_channel_spec
from utils.janitor import find_orphan_entries, has_free_space, human_size, remove_entries
from utils.limits import is_over_daily_limit, parse_limit
from utils.media_card import build_media_card, format_duration, platform_name, short_number


# ---------------------------------------------------------------- media card
def test_short_number_and_duration():
    assert short_number(999) == "999"
    assert short_number(12345) == "12.3K"
    assert short_number(2_000_000) == "2M"
    assert short_number(None) == "-"
    assert format_duration(65) == "1:05"
    assert format_duration(3725) == "1:02:05"
    assert format_duration(0) is None
    assert format_duration("x") is None


def test_media_card_full_fields():
    info = {
        "extractor_key": "Instagram",
        "uploader": "Some Page",
        "uploader_id": "somepage",
        "timestamp": 1700000000,
        "title": "Video by somepage",
        "description": "a" * 1000,
        "view_count": 15400,
        "like_count": 1200,
        "comment_count": 33,
        "duration": 42,
    }
    card = build_media_card(info)
    assert "اینستاگرام" in card
    assert "Some Page (@somepage)" in card
    assert "2023-11-14" in card
    assert "👁 15.4K" in card and "❤️ 1.2K" in card and "💬 33" in card and "⏱ 0:42" in card
    # کپشن بلند کوتاه می‌شه
    assert "a" * 400 not in card and "…" in card


def test_media_card_escapes_html_and_handles_missing():
    card = build_media_card({"title": "<b>x</b> & y", "uploader": "<script>"})
    assert "&lt;b&gt;x&lt;/b&gt; &amp; y" in card
    assert "&lt;script&gt;" in card
    assert build_media_card(None).startswith("✅")
    assert build_media_card({}, platform_hint="یوتیوب").count("یوتیوب") == 1


def test_platform_name_generic_falls_back_to_hint():
    assert platform_name({"extractor_key": "Generic"}, "سایت") == "سایت"
    assert platform_name({"extractor_key": "TikTok"}) == "تیک‌تاک"
    assert platform_name({"extractor": "youtube:tab"}) == "یوتیوب"


# ---------------------------------------------------------------- yt-dlp args
def test_referer_is_link_origin_and_skips_youtube_instagram():
    assert ytdlp_extra.referer_for("https://www.example.com/v/1?x=2") == "https://www.example.com/"
    assert ytdlp_extra.referer_args("https://cdn.site.org/a.mp4") == ["--add-header", "Referer:https://cdn.site.org/"]
    assert ytdlp_extra.referer_args("https://www.youtube.com/watch?v=1") == []
    assert ytdlp_extra.referer_args("https://www.instagram.com/reel/x/") == []
    assert ytdlp_extra.referer_for("ftp://x/") is None


def test_pot_provider_only_for_youtube_and_when_configured():
    yt = "https://youtu.be/abc"
    assert ytdlp_extra.pot_provider_args(yt, "") == []
    assert ytdlp_extra.pot_provider_args(yt, None) == []
    assert ytdlp_extra.pot_provider_args(yt, "http://pot:4416/") == [
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://pot:4416"
    ]
    assert ytdlp_extra.pot_provider_args("https://vimeo.com/1", "http://pot:4416") == []
    # دامنه‌ی جعلی که فقط اسم youtube توشه، یوتیوب حساب نمی‌شه
    assert not ytdlp_extra.is_youtube("https://notyoutube.com.evil.io/x")


def test_impersonate_target_follows_curl_cffi(monkeypatch):
    ytdlp_extra.impersonate_target.cache_clear()
    ytdlp_extra.curl_cffi_available.cache_clear()
    monkeypatch.setattr(ytdlp_extra.importlib.util, "find_spec", lambda name: None)
    try:
        assert ytdlp_extra.impersonate_target() is None
    finally:
        ytdlp_extra.impersonate_target.cache_clear()
        ytdlp_extra.curl_cffi_available.cache_clear()


def test_resolve_cookie_file(tmp_path):
    generic = tmp_path / "c.txt"
    assert ytdlp_extra.resolve_cookie_file("/x/ig.txt", str(generic)) == "/x/ig.txt"
    assert ytdlp_extra.resolve_cookie_file(None, str(generic)) is None  # فایل هنوز نیست
    generic.write_text("x")
    assert ytdlp_extra.resolve_cookie_file(None, str(generic)) == str(generic)


def test_mp3_cmd_and_pick_media(tmp_path):
    cmd = ytdlp_extra.build_mp3_extract_cmd(tmp_path / "a.mp4", tmp_path / "a.mp3")
    assert cmd[0] == "ffmpeg" and "-vn" in cmd and "192k" in cmd and cmd[-1].endswith("a.mp3")
    (tmp_path / "v.mp4").write_bytes(b"x" * 100)
    (tmp_path / "v.mp4.part").write_bytes(b"x" * 1000)
    (tmp_path / "v.jpg").write_bytes(b"x" * 5000)
    assert ytdlp_extra.pick_downloaded_media(list(tmp_path.iterdir())).name == "v.mp4"
    assert ytdlp_extra.pick_downloaded_media([]) is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg نصب نیست")
def test_extract_mp3_from_real_video(tmp_path):
    src = tmp_path / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
         "-f", "lavfi", "-i", "color=c=black:s=64x64:d=1", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(src)],
        check=True, capture_output=True, timeout=60,
    )
    out = ytdlp_extra.extract_mp3(src)
    assert out is not None and out.suffix == ".mp3" and out.stat().st_size > 0
    assert not src.exists()  # فقط MP3 تو پوشه بمونه


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg نصب نیست")
def test_extract_mp3_fails_cleanly_on_garbage(tmp_path):
    src = tmp_path / "bad.mp4"
    src.write_bytes(b"not a video")
    assert ytdlp_extra.extract_mp3(src) is None
    assert not (tmp_path / "bad.mp3").exists()


# ---------------------------------------------------------------- cookies
GOOD_COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".instagram.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tabc\n"
    "#HttpOnly_.youtube.com\tTRUE\t/\tFALSE\t0\tSID\txyz\n"
    "\n"
).encode()


def test_validate_cookies_ok():
    check = validate_netscape_cookies(GOOD_COOKIES)
    assert check.ok and check.count == 2
    assert check.domains == ["instagram.com", "youtube.com"]


@pytest.mark.parametrize("data", [
    b"",
    b"# only comments\n",
    b"not\ta\tcookie\n",
    b".x.com\tMAYBE\t/\tTRUE\t1\tn\tv\n",
    b".x.com\tTRUE\t/\tTRUE\tsoon\tn\tv\n",
    b"\xff\xfe\x00",
    b"a" * (1024 * 1024 + 1),
])
def test_validate_cookies_rejects(data):
    assert not validate_netscape_cookies(data).ok


def test_save_cookies_atomic(tmp_path):
    target = tmp_path / "nested" / "cookies.txt"
    save_cookies_atomic(GOOD_COOKIES, str(target))
    assert target.read_bytes() == GOOD_COOKIES
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert [p.name for p in target.parent.iterdir()] == ["cookies.txt"]


# ---------------------------------------------------------------- janitor
def test_find_orphans_respects_age_and_active_jobs(tmp_path):
    now = time.time()
    old_job = tmp_path / "11"
    old_job.mkdir()
    (old_job / "a.mp4").write_bytes(b"x" * 10)
    active_job = tmp_path / "12"
    active_job.mkdir()
    (active_job / "b.part").write_bytes(b"x")
    busy_job = tmp_path / "13"   # پوشه قدیمی ولی فایلش تازه نوشته شده
    busy_job.mkdir()
    (busy_job / "c.part").write_bytes(b"x")
    stray = tmp_path / "stray.tmp"
    stray.write_bytes(b"x" * 5)
    for p in (old_job, old_job / "a.mp4", active_job, active_job / "b.part", busy_job, stray):
        os.utime(p, (now - 3600, now - 3600))

    stale = find_orphan_entries(tmp_path, max_age=45 * 60, active_job_ids=[12], now=now)
    assert sorted(p.name for p in stale) == ["11", "stray.tmp"]
    removed, freed = remove_entries(stale)
    assert removed == 2 and freed == 15
    assert not old_job.exists() and active_job.exists() and busy_job.exists()
    assert find_orphan_entries(tmp_path / "missing") == []


def test_free_space_check(tmp_path):
    ok, free = has_free_space(str(tmp_path), 1)
    assert ok and free > 0
    ok, _ = has_free_space(str(tmp_path), 10 ** 12)  # یک اگزابایت!
    assert not ok
    assert has_free_space(str(tmp_path), 0)[0] is True
    assert human_size(None) == "?" and human_size(1536 * 1024 * 1024) == "1.5 GB"


# ---------------------------------------------------------------- adult
def test_adult_url_detection():
    assert is_adult_url("https://www.pornhub.com/view_video.php?viewkey=x")
    assert is_adult_url("https://de.xhamster.com/videos/x")
    assert not is_adult_url("https://www.youtube.com/watch?v=1")
    assert not is_adult_url("https://pornhub.com.evil.example/x")
    assert not is_adult_url("")


@pytest.mark.parametrize("chat,enabled,confirmed,admin,expected", [
    ("group", True, True, False, "ignore"),
    ("supergroup", True, True, True, "ignore"),
    ("channel", True, True, False, "ignore"),
    ("private", False, True, False, "disabled"),
    ("private", False, True, True, "disabled"),
    ("private", True, False, False, "confirm"),
    ("private", True, False, True, "ok"),
    ("private", True, True, False, "ok"),
])
def test_adult_gate(chat, enabled, confirmed, admin, expected):
    assert adult_gate(chat_type=chat, enabled=enabled, confirmed=confirmed, is_admin=admin) == expected


# ---------------------------------------------------------------- force join
def test_parse_channel_spec():
    assert parse_channel_spec("@mychannel") == {"id": "@mychannel", "link": "https://t.me/mychannel"}
    assert parse_channel_spec("https://t.me/mychannel") == {"id": "@mychannel", "link": "https://t.me/mychannel"}
    assert parse_channel_spec("-1001234567890") == {"id": "-1001234567890", "link": None}
    assert parse_channel_spec("-1001234567890 https://t.me/+AbCdEf") == {
        "id": "-1001234567890", "link": "https://t.me/+AbCdEf"
    }
    assert parse_channel_spec("-1001234567890 https://evil.com/x") is None
    assert parse_channel_spec("hello world foo") is None
    assert parse_channel_spec("") is None


def test_private_invite_and_labels():
    assert is_private_invite("https://t.me/+AbC")
    assert is_private_invite("t.me/joinchat/AbC")
    assert not is_private_invite("https://t.me/public")
    assert join_button_label({"id": "-100", "title": "My Chan"}, 1) == "📢 My Chan"
    # عنوانی که خودش لینک دعوته هیچ‌وقت تو دکمه نمیاد
    assert join_button_label({"id": "-100", "title": "https://t.me/+AbC"}, 2) == "📢 کانال 2"
    assert is_not_joined("left") and is_not_joined("kicked") and not is_not_joined("member")


# ---------------------------------------------------------------- limits
def test_daily_limit_rules():
    assert is_over_daily_limit(30, 30)
    assert not is_over_daily_limit(29, 30)
    assert not is_over_daily_limit(999, 30, is_premium=True)
    assert not is_over_daily_limit(999, 30, is_admin=True)
    assert not is_over_daily_limit(999, 0)  # ۰ = بی‌سقف
    assert parse_limit(" 45 ") == 45 and parse_limit("0") == 0
    assert parse_limit("-1") is None and parse_limit("abc") is None and parse_limit("10001") is None


# ---------------------------------------------------------------- docker healthcheck script
def _load_healthcheck():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "healthcheck.py"
    spec = importlib.util.spec_from_file_location("healthcheck", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_healthcheck_helpers(tmp_path):
    hc = _load_healthcheck()
    assert hc.bot_api_getme_url({}) is None
    assert hc.bot_api_getme_url({"BOT_TOKEN": "1:x", "LOCAL_BOT_API_URL": "http://tapi:8081/"}) == \
        "http://tapi:8081/bot1:x/getMe"
    assert hc.bot_api_getme_url({"BOT_TOKEN": "1:x", "USE_LOCAL_BOT_API_SERVER": "false"}).startswith(
        "https://api.telegram.org/")
    fake_proc = tmp_path / "proc"
    (fake_proc / "42").mkdir(parents=True)
    (fake_proc / "42" / "cmdline").write_bytes(b"celery\x00-A\x00worker.celery_app\x00worker")
    assert hc.process_alive("celery", proc_dir=str(fake_proc))
    assert not hc.process_alive("uvicorn", proc_dir=str(fake_proc))
    assert hc.main(["x"]) == 1 and hc.main(["x", "unknown"]) == 1
