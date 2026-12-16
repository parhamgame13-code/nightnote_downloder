"""تطبیق اسپاتیفای → یوتیوب از لیست تختِ جست‌وجو + کلید محتوای انبار (پست‌های اشتباه 595/596)."""
import asyncio
import os
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

from utils.music_sources import match_bad_words, pick_youtube_match  # noqa: E402
from worker import vault_jobs as vj  # noqa: E402

# نتیجه‌های واقعیِ ytsearch10 --flat-playlist (2026-12-17) برای آلبوم «3» الا مِی
ONE_OF_THESE = [
    {"id": "MzSErQEuK6E", "duration": 225, "channel": "Ella Mai", "channel_is_verified": True,
     "title": "Ella Mai - One Of These (Official Audio)"},
    {"id": "zkm94ZyMHSk", "duration": 225, "channel": "Carter Knwls", "title": "Ella Mai - One Of These (Lyrics)"},
    {"id": "3OSfNt0KuxE", "duration": 226, "channel": "Greatest Hits", "title": "One of These"},
    {"id": "IzEZOTF6hsQ", "duration": 215, "channel": "KiddoNTC", "title": "Ella Mai - One Of These (Instrumental)"},
    {"id": "wk5QqassgdM", "duration": 226, "channel": "JREAM", "title": "Ella Mai - One Of These (432Hz)"},
    {"id": "czVNKwLrd5Y", "duration": 241, "channel": "Ella Mai", "channel_is_verified": True,
     "title": "Ella Mai - Hearts On Deck (Official Audio)"},
]
LITTLE_THINGS = [
    {"id": "I8RdpWgjDlI", "duration": 309, "channel": "AfterDark Audio", "title": "Ella Mai - Little Things (Official Audio)"},
    {"id": "dwkW07aZJb4", "duration": 177, "channel": "JREAM", "title": "Ella Mai - Little Things (432Hz)"},
    {"id": "bbw4-yOszDc", "duration": 175, "channel": "Ella Mai", "channel_is_verified": True,
     "title": "Ella Mai - Little Things (Official Lyric Video)"},
    {"id": "yGEh6wIBONQ", "duration": 173, "channel": "New Soundz", "title": "Ella Mai - Little Things (audio)"},
]
HEARTS = [
    {"id": "wgkGlNnxh6U", "duration": 249, "channel": "Ella Mai Harmony", "title": "Ella Mai - HEART ON DECK (Official Video)"},
    {"id": "czVNKwLrd5Y", "duration": 241, "channel": "Ella Mai", "channel_is_verified": True,
     "title": "Ella Mai - Hearts On Deck (Official Audio)"},
    {"id": "M_ocHbBeXBM", "duration": 298, "channel": "KyngMash", "title": "Ella Mai - Hearts On Deck (Slowed)"},
]


def test_picks_official_original_for_each_album_track():
    assert pick_youtube_match(ONE_OF_THESE, "One Of These", "Ella Mai", 224)["id"] == "MzSErQEuK6E"
    assert pick_youtube_match(LITTLE_THINGS, "Little Things", "Ella Mai", 172)["id"] == "bbw4-yOszDc"
    assert pick_youtube_match(HEARTS, "Hearts On Deck", "Ella Mai", 240)["id"] == "czVNKwLrd5Y"


def test_rejects_other_song_variants_and_far_durations():
    only_bad = [e for e in ONE_OF_THESE if e["id"] in ("IzEZOTF6hsQ", "wk5QqassgdM", "czVNKwLrd5Y")]
    assert pick_youtube_match(only_bad, "One Of These", "Ella Mai", 224) is None
    # ±10 ثانیه: نسخه‌ی 309 ثانیه‌ای «Official Audio» از کانال دیگه رد
    assert pick_youtube_match(LITTLE_THINGS[:2], "Little Things", "Ella Mai", 172) is None


def test_variant_only_when_allowed():
    inst = [e for e in ONE_OF_THESE if e["id"] == "IzEZOTF6hsQ"]
    assert pick_youtube_match(inst, "One Of These", "Ella Mai", 224) is None
    assert pick_youtube_match(inst, "One Of These", "Ella Mai", 224, allow_variants=True)["id"] == "IzEZOTF6hsQ"


def test_variant_word_in_spotify_title_is_allowed():
    e = [{"id": "x1", "duration": 200, "channel": "A", "title": "A - Song (Live)"}]
    assert pick_youtube_match(e, "Song (Live)", "A", 200)["id"] == "x1"
    assert match_bad_words("Oliver - Song", "Song") == []
    assert "hz" in match_bad_words("Song (432Hz)", "Song")


def test_flat_path_wired_before_old_search_and_marker_written():
    src = (Path(__file__).resolve().parent.parent / "worker" / "tasks.py").read_text()
    i_flat = src.index("_flat = await _yt_flat_search(")
    i_old = src.index("f'ytsearch5:{search_query} audio'")
    assert i_old < i_flat  # cmd ساخته می‌شه ولی فقط اگه مسیر تخت شکست بخوره اجرا می‌شه
    blk = src[i_flat:i_flat + 3000]
    assert "_yt_download_audio_by_id(" in blk and "if returncode != 0:" in blk
    assert "_write_match_marker(" in src and "cacheable=not (_variant or preview_used)" in src
    fn = src[src.index("async def _yt_download_audio_by_id"):]
    fn = fn[:fn.index("async def _notify_capacity_timeout")]
    assert "MetadataExtractor.extract_from_url" in fn and "load_info_cmd" in fn and "YT_FALLBACK_PROXY" in fn
    assert '_marker.get("cacheable", True)' in src and "content_id=_content_id" in src


def test_match_marker_roundtrip(tmp_path):
    from worker import tasks
    tasks._write_match_marker(tmp_path, "yt:abc", cacheable=False)
    f = tmp_path / "x.mp3"
    f.write_bytes(b"123")
    assert tasks._read_match_marker(f) == {"content_id": "yt:abc", "cacheable": False}
    assert tasks._read_match_marker(tmp_path / "nope" / "y.mp3") == {}
    assert tasks._file_sha1(f) == "40bd001563085fc35165329ea1ff5c5ecbdbbeef"


class FakeRedis:
    def __init__(self, h=None):
        self.h, self.s, self.purged = dict(h or {}), set(), set()

    async def hmget(self, key, keys):
        return [self.h.get(k) for k in keys]

    async def hset(self, key, mapping):
        self.h.update(mapping)

    async def hgetall(self, key):
        return dict(self.h)

    async def hdel(self, key, *ks):
        for k in ks:
            self.h.pop(k, None)

    async def smismember(self, key, keys):
        return [k in self.s for k in keys]

    async def sadd(self, key, *vals):
        (self.purged if key == "vault:purged" else self.s).update(vals)

    async def srem(self, key, *vals):
        self.s.difference_update(vals)

    async def smembers(self, key):
        return set(self.purged)

    async def get(self, key):
        return "-100123"

    async def set(self, key, val, ex=None):
        pass


class Bot:
    def __init__(self):
        self.calls, self.n = [], 700

    async def get_chat(self, cid):
        raise RuntimeError

    def _m(self):
        self.n += 1
        return type("M", (), {"message_id": self.n})()

    async def send_audio(self, cid, fid, **kw):
        self.calls.append(("audio", fid))
        return self._m()

    async def send_message(self, cid, text, **kw):
        self.calls.append(("reply", kw.get("reply_to_message_id")))
        return self._m()

    async def delete_message(self, cid, mid):
        self.calls.append(("delete", cid, mid))
        return True


def _audio_msg(fuid):
    return type("Msg", (), {
        "chat": type("C", (), {"id": 1})(),
        "audio": type("A", (), {"file_unique_id": fuid, "file_id": "F" + fuid, "duration": 224, "title": "One Of These",
                                "performer": "Ella Mai", "file_size": 5_000_000, "mime_type": "audio/mpeg"})(),
    })()


def _patch(monkeypatch, r):
    async def fake_r():
        return r
    monkeypatch.setattr(vj, "_mirror_r", fake_r)
    monkeypatch.setattr(vj, "mirror_enabled", lambda: True)
    monkeypatch.delenv("VAULT_CHAT_ID", raising=False)
    vj._mirror_cfg.clear()


INFO = {"user_id": 1, "url": "https://open.spotify.com/track/x", "site": "spotify", "title": "One Of These",
        "performer": "Ella Mai", "_enriched": True}


def test_same_song_different_file_gets_fresh_post(monkeypatch):
    """«خواننده|عنوان» یکسان ولی فایل/تطبیق متفاوت → پست تازه، نه «دوباره استفاده» از پست قدیمی."""
    r = FakeRedis({"k:k:ellamai|oneofthese": "590"})
    r.s.add("k:ellamai|oneofthese")
    _patch(monkeypatch, r)
    bot = Bot()
    assert asyncio.run(vj.mirror_media(bot, _audio_msg("NEW1"), dict(INFO, content_id="yt:MzSErQEuK6E"))) is True
    assert bot.calls == [("audio", "FNEW1")]
    assert r.h["c:yt:MzSErQEuK6E"] == "701" and r.h["u:NEW1"] == "701"
    # همون محتوا (yt id) با آپلود دیگه → دوباره استفاده از 701
    assert asyncio.run(vj.mirror_media(bot, _audio_msg("NEW2"), dict(INFO, content_id="yt:MzSErQEuK6E"))) is True
    assert bot.calls[-1] == ("reply", 701)
    # تطبیق دیگه → پست تازه
    assert asyncio.run(vj.mirror_media(bot, _audio_msg("NEW3"), dict(INFO, content_id="yt:other"))) is True
    assert bot.calls[-1][0] == "audio"


def test_bad_posts_never_reused_and_purged(monkeypatch):
    r = FakeRedis({"u:AgAD0CEAAsT7GVE": "595", "k:k:ellamai|littlethings": "596", "u:ok": "594"})
    r.s.update({"u:AgAD0CEAAsT7GVE", "k:ellamai|littlethings"})
    _patch(monkeypatch, r)
    bot = Bot()
    # file_unique_id پست اشتباه هم دیگه دوباره استفاده نمی‌شه
    assert asyncio.run(vj.mirror_media(bot, _audio_msg("AgAD0CEAAsT7GVE"), dict(INFO))) is True
    assert bot.calls[-1][0] != "reply"
    r2 = FakeRedis({"u:AgAD0CEAAsT7GVE": "595", "k:k:ellamai|littlethings": "596", "u:ok": "594"})
    r2.s.update({"u:AgAD0CEAAsT7GVE", "k:ellamai|littlethings"})
    _patch(monkeypatch, r2)
    bot2 = Bot()
    assert asyncio.run(vj.purge_bad_posts(bot2)) == 3
    assert r2.h == {"u:ok": "594"} and r2.s == set()
    assert ("delete", -100123, 595) in bot2.calls and ("delete", -100123, 596) in bot2.calls
    assert ("delete", -100123, 604) in bot2.calls
    assert r2.purged == {"595", "596", "604"}
    bot3 = Bot()
    assert asyncio.run(vj.purge_bad_posts(bot3)) == 0 and bot3.calls == []  # یه بار
    # درخواست صریح ادمین: همون شماره‌ها، با کلیدهای کش‌شون
    r2.h["c:yt:old"] = "603"
    bot4 = Bot()
    assert asyncio.run(vj.purge_bad_posts(bot4, ids=[603])) == 1
    assert bot4.calls == [("delete", -100123, 603)] and "c:yt:old" not in r2.h


def test_ranked_candidates_fall_back_past_geo_blocked_official_upload():
    from utils.music_sources import rank_youtube_matches
    ids = [e["id"] for e in rank_youtube_matches(ONE_OF_THESE, "One Of These", "Ella Mai", 224)]
    assert ids[0] == "MzSErQEuK6E" and set(ids) == {"MzSErQEuK6E", "zkm94ZyMHSk", "3OSfNt0KuxE"}
    src = (Path(__file__).resolve().parent.parent / "worker" / "tasks.py").read_text()
    assert "next_youtube_candidate(_ranked, _tried, _geo_ch)" in src and 'if e["id"] not in _tried' in src


def test_geo_block_detection_and_reason():
    from worker import tasks
    err = ("ERROR: [youtube] MzSErQEuK6E: The uploader has not made this video available in your country\n"
           "This video is available in Albania, Zimbabwe.")
    assert tasks._is_geo_block(err) and tasks._yt_err_reason(err) == "قفل کشوری"
    assert not tasks._is_geo_block("ERROR: Sign in to confirm you're not a bot")
    assert tasks._yt_err_reason("ERROR: Sign in to confirm you’re not a bot") == "بات‌چک"


def test_next_candidate_skips_geo_blocked_channel_first():
    from utils import music_sources as ms
    ranked = [
        {"id": "a", "channel": "Ella Mai", "title": "Ella Mai - Little Things (Official Music Video)"},
        {"id": "b", "channel": "Ella Mai", "title": "Ella Mai - Little Things (Official Lyric Video)"},
        {"id": "c", "channel": "Fan Ch", "title": "Ella Mai - Little Things (Audio)"},
    ]
    assert ms.next_youtube_candidate(ranked, set(), set())["id"] == "a"
    assert ms.next_youtube_candidate(ranked, {"a"}, {ms._norm("Ella Mai")})["id"] == "c"
    assert ms.next_youtube_candidate(ranked, {"a", "c"}, {ms._norm("Ella Mai")})["id"] == "b"
    assert ms.next_youtube_candidate(ranked, {"a", "b", "c"}, set()) is None


def test_midi_remake_rejected():
    from utils import music_sources as ms
    e = {"id": "x", "duration": 224, "channel": "Supreme MIDI",
         "title": 'Ella Mai - ONE OF THESE (PRO MIDI FILE REMAKE) - "in the style of"'}
    assert ms.score_youtube_entry(e, "One Of These", "Ella Mai", 224) is None


def test_singing_clip_rejected_and_variants_not_mirrored():
    from pathlib import Path
    from utils import music_sources as ms
    e = {"id": "x", "duration": 174, "channel": "NOFILTER", "title": "ella mai singing the little things"}
    assert ms.score_youtube_entry(e, "Little Things", "Ella Mai", 172) is None
    src = (Path(__file__).resolve().parents[1] / "worker" / "tasks.py").read_text(encoding="utf-8")
    assert 'if not is_adult_url(job.url) and _marker.get("cacheable", True):' in src
