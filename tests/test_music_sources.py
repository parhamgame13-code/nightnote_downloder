"""تست‌های آفلاین resolverهای صوتی (utils/music_sources) و تشخیص سایت‌های جدید.

جواب‌های فیک از روی خروجی واقعی همین APIها (۲۰۲۶-۱۲-۱۶، از سرور مستر) ساخته شدن.
"""
import asyncio
import os
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

import pytest

from utils import music_sources as ms
from utils.cache_key import normalize_url
from utils.link_detector import AUDIO_SITE_TYPES, ContentType, LinkDetector, SiteType


def run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("url,site", [
    ("https://castbox.fm/episode/28%3A-Planning-id7265777-id1035816492", SiteType.CASTBOX),
    ("https://podcasts.apple.com/us/podcast/the-daily/id1200361736?i=1000807621699", SiteType.APPLE_PODCASTS),
    ("https://music.apple.com/us/album/after-hours/1499378108?i=1499378615", SiteType.APPLE_MUSIC),
    ("https://www.deezer.com/en/track/3135556", SiteType.DEEZER),
    ("https://deezer.page.link/abc", SiteType.DEEZER),
    ("https://tidal.com/browse/track/1781868", SiteType.TIDAL),
    ("https://listen.tidal.com/track/1781868", SiteType.TIDAL),
    ("https://play.anghami.com/song/63038042", SiteType.ANGHAMI),
    ("https://audiomack.com/wizkid/song/ojuelegba", SiteType.AUDIOMACK),
    ("https://play.radiojavan.com/song/ebi-goriz", SiteType.RADIOJAVAN),
    ("https://rj.app/m/JEVkgWqA", SiteType.RADIOJAVAN),
    ("https://artist.bandcamp.com/track/x", SiteType.BANDCAMP),
    ("https://www.mixcloud.com/dholbach/cryptkeeper/", SiteType.MIXCLOUD),
    ("https://castbox.fm.evil.example/episode/x-id1-id2", SiteType.UNKNOWN),
])
def test_detect_new_audio_sites(url, site):
    assert LinkDetector.detect_site(url) == site
    if site != SiteType.UNKNOWN:
        assert site in AUDIO_SITE_TYPES
        assert LinkDetector.get_content_type(site) == ContentType.AUDIO


def test_site_for_url_matches_detector():
    assert ms.site_for_url("https://play.radiojavan.com/podcast/Dor-Dor-19") == "radiojavan"
    assert ms.site_for_url("https://podcasts.apple.com/us/podcast/x/id1") == "apple_podcasts"
    assert ms.site_for_url("https://music.apple.com/us/song/1") == "apple_music"
    assert ms.site_for_url("https://example.com/") is None


def test_apple_cache_key_keeps_track_id():
    a = normalize_url("https://music.apple.com/us/album/x/1499378108?i=1499378615&ls=1")
    b = normalize_url("https://music.apple.com/us/album/x/1499378108?i=1499378616")
    c = normalize_url("https://music.apple.com/us/album/x/1499378108?ls=1")
    assert len({a, b, c}) == 3
    assert a.endswith("?i=1499378615")


@pytest.mark.parametrize("url,ref", [
    ("https://play.radiojavan.com/song/ebi-goriz", ("mp3", "ebi-goriz")),
    ("https://www.radiojavan.com/mp3s/mp3/Ebi-Jane-Javani", ("mp3", "Ebi-Jane-Javani")),
    ("https://play.radiojavan.com/podcast/Dor-Dor-19", ("podcast", "Dor-Dor-19")),
    ("https://play.radiojavan.com/album/ebi-jane-javani", ("album", "ebi-jane-javani")),
    ("https://play.radiojavan.com/playlist/mp3/1649dcfed9ad", ("playlist", "1649dcfed9ad")),
    ("https://rj.app/m/JEVkgWqA", ("mp3", "JEVkgWqA")),
    ("https://rj.app/p/myp0MOyw", ("podcast", "myp0MOyw")),
    ("https://rj.app/pm/b4lOd1Eg", ("playlist", "b4lOd1Eg")),
])
def test_rj_ref(url, ref):
    assert ms._rj_ref(url) == ref


def test_castbox_eid_forms():
    assert ms._castbox_eid("https://castbox.fm/episode/28%3A-Planning-id7265777-id1035816492") == "1035816492"
    assert ms._castbox_eid("https://castbox.fm/vb/1035816492") == "1035816492"
    assert ms._castbox_eid("https://castbox.fm/channel/Playing-Privileges-id7265777") is None


def test_apple_ids():
    assert ms._apple_ids("https://music.apple.com/gb/album/x/1499378108?i=15") == ("15", "1499378108", None, "gb")
    assert ms._apple_ids("https://music.apple.com/us/song/blinding-lights/1499378615")[0] == "1499378615"
    assert ms._apple_ids("https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd")[2] == "pl.f4d106fed2bd"


def test_is_collection():
    assert ms.is_collection("apple_music", "https://music.apple.com/us/album/x/1499378108")
    assert not ms.is_collection("apple_music", "https://music.apple.com/us/album/x/1499378108?i=1")
    assert ms.is_collection("deezer", "https://www.deezer.com/en/playlist/908622995")
    assert not ms.is_collection("deezer", "https://www.deezer.com/track/3135556")
    assert ms.is_collection("radiojavan", "https://play.radiojavan.com/album/ebi-jane-javani")
    assert not ms.is_collection("radiojavan", "https://play.radiojavan.com/song/ebi-goriz")
    assert ms.is_collection("audiomack", "https://audiomack.com/wizkid/album/ayo")
    assert ms.is_collection("tidal", "https://tidal.com/browse/album/1")


def test_duration_filter():
    assert ms.duration_filter(None) is None
    assert ms.duration_filter(10) is None
    f = ms.duration_filter(200)
    assert f == "duration >? 170 & duration <? 230"


def test_itunes_art_upscale():
    assert ms._itunes_art("https://x/abc/100x100bb.jpg").endswith("/600x600bb.jpg")


def test_meta_parser_any_order():
    html = ('<meta content="Indigo Girls - Galileo" property="og:title">'
            '<meta name="music:duration" content="240">')
    assert ms._meta(html, "og:title") == "Indigo Girls - Galileo"
    assert ms._meta(html, "music:duration") == "240"


def _fake_json(monkeypatch, table):
    async def fake(url, **kw):
        for k, v in table.items():
            if k in url:
                return v
        return None
    monkeypatch.setattr(ms, "_get_json", fake)


def test_rj_song_and_podcast(monkeypatch):
    _fake_json(monkeypatch, {
        "/mp3?id=ebi-goriz": {"song": "Goriz", "artist": "Ebi", "album": "Khaleej", "duration": "326.7",
                              "photo": "https://a/p.jpg", "link": "https://host1/x.mp3"},
        "/podcast?id=Dor-Dor-19": {"title": "Dor Dor 19", "podcast_artist": "Deejay Al",
                                   "duration": "1284.65", "link": "https://host2/p.mp3"},
    })
    i = run(ms.fetch_info("radiojavan", "https://play.radiojavan.com/song/ebi-goriz"))
    assert (i.title, i.artist, i.album, i.duration, i.audio_url) == ("Goriz", "Ebi", "Khaleej", 327, "https://host1/x.mp3")
    p = run(ms.fetch_info("radiojavan", "https://play.radiojavan.com/podcast/Dor-Dor-19"))
    assert (p.title, p.artist, p.audio_url) == ("Dor Dor 19", "Deejay Al", "https://host2/p.mp3")


def test_rj_album_list(monkeypatch):
    _fake_json(monkeypatch, {"/mp3?id=ebi-jane-javani": {"album_tracks": [
        {"permlink": "Ebi-Jane-Javani", "type": "mp3"}, {"permlink": "Ebi-Habs", "type": "mp3"},
        {"permlink": "Ebi-Habs", "type": "mp3"}]}})
    urls = run(ms.list_collection("radiojavan", "https://play.radiojavan.com/album/ebi-jane-javani"))
    assert urls == ["https://play.radiojavan.com/song/Ebi-Jane-Javani", "https://play.radiojavan.com/song/Ebi-Habs"]


def test_castbox_episode(monkeypatch):
    _fake_json(monkeypatch, {"eid=1035816492": {"data": {
        "title": "28: Planning", "author": "GOLF.com", "duration": 3272000,
        "big_cover_url": "https://s3/c600.jpg", "url": "https://anchor.fm/x.mp3",
        "channel": {"title": "Playing Privileges"}}}})
    i = run(ms.fetch_info("castbox", "https://castbox.fm/episode/x-id7265777-id1035816492"))
    assert (i.title, i.artist, i.album, i.duration, i.audio_url) == (
        "28: Planning", "GOLF.com", "Playing Privileges", 3272, "https://anchor.fm/x.mp3")


def test_apple_podcast_episode_by_i(monkeypatch):
    _fake_json(monkeypatch, {"lookup?id=1200361736": {"results": [
        {"kind": "podcast", "collectionName": "The Daily", "artistName": "NYT", "artworkUrl600": "https://a/600x600bb.jpg"},
        {"kind": "podcast-episode", "trackId": 1, "trackName": "Old", "episodeUrl": "https://e/1.mp3"},
        {"kind": "podcast-episode", "trackId": 2, "trackName": "Wanted", "episodeUrl": "https://e/2.mp3",
         "trackTimeMillis": 1547000},
    ]}})
    i = run(ms.fetch_info("apple_podcasts", "https://podcasts.apple.com/us/podcast/x/id1200361736?i=2"))
    assert (i.title, i.album, i.duration, i.audio_url) == ("Wanted", "The Daily", 1547, "https://e/2.mp3")


def test_apple_music_and_deezer(monkeypatch):
    _fake_json(monkeypatch, {
        "lookup?id=1499378615": {"results": [{"kind": "song", "trackName": "After Hours", "artistName": "The Weeknd",
                                              "collectionName": "After Hours", "trackTimeMillis": 361000,
                                              "artworkUrl100": "https://m/100x100bb.jpg"}]},
        "api.deezer.com/track/3135556": {"title": "Harder, Better, Faster, Stronger", "duration": 226,
                                         "artist": {"name": "Daft Punk"},
                                         "album": {"title": "Discovery", "cover_xl": "https://dz/1000.jpg"},
                                         "preview": "https://dz/p.mp3"},
    })
    a = run(ms.fetch_info("apple_music", "https://music.apple.com/us/album/x/1499378108?i=1499378615"))
    assert (a.title, a.artist, a.duration, a.cover_url) == ("After Hours", "The Weeknd", 361, "https://m/600x600bb.jpg")
    d = run(ms.fetch_info("deezer", "https://www.deezer.com/en/track/3135556"))
    assert (d.title, d.artist, d.album, d.preview_url) == (
        "Harder, Better, Faster, Stronger", "Daft Punk", "Discovery", "https://dz/p.mp3")
    assert ms.search_query(d) == "Daft Punk Harder, Better, Faster, Stronger"


def test_tidal_og(monkeypatch):
    class R:
        def __init__(self, text):
            self.status_code, self.text = 200, text

    pages = {
        "tidal.com/browse/track/1781868": '<meta property="og:title" content="Indigo Girls - Galileo">'
                                           '<meta property="og:image" content="https://t/c.jpg">',
    }

    async def fake(url, **kw):
        return next((R(v) for k, v in pages.items() if k in url), None)

    monkeypatch.setattr(ms, "_get", fake)
    t = run(ms.fetch_info("tidal", "https://listen.tidal.com/track/1781868"))
    assert (t.title, t.artist, t.cover_url) == ("Galileo", "Indigo Girls", "https://t/c.jpg")


def test_anghami_without_steel_key_is_none():
    assert run(ms.fetch_info("anghami", "https://play.anghami.com/song/63038042", None)) is None


def test_tag_audio_mp3_with_cover(tmp_path: Path, monkeypatch):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg لازمه")
    mp3 = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=1", "-c:a", "libmp3lame", str(mp3)], check=True)
    from PIL import Image
    import io
    buf = io.BytesIO()
    Image.new("RGB", (50, 50), "red").save(buf, "PNG")
    monkeypatch.setattr(ms, "_fetch_bytes_sync", lambda url, limit=0: buf.getvalue())
    ms.tag_audio_sync(mp3, "T", "A", "Al", "https://cover")
    from mutagen.id3 import ID3
    tags = ID3(mp3)
    assert str(tags["TIT2"]) == "T" and str(tags["TPE1"]) == "A" and str(tags["TALB"]) == "Al"
    apic = tags.getall("APIC")
    assert apic and apic[0].data[:3] == b"\xff\xd8\xff"


def test_spotify_hires_cover_and_duration():
    from utils.spotify_downloader import _hires_cover, _parse_track_meta

    assert _hires_cover("https://i.scdn.co/image/ab67616d00001e02abc").endswith("ab67616d0000b273abc")
    html = ('<meta property="og:title" content="Blinding Lights">'
            '<meta name="music:musician_description" content="The Weeknd">'
            '<meta property="og:image" content="https://i.scdn.co/image/ab67616d00001e02x">'
            '<meta name="music:duration" content="200">')
    t = _parse_track_meta(html, "https://open.spotify.com/track/x")
    assert t.duration == 200 and t.cover_url.endswith("ab67616d0000b273x")


def test_geo_proxy_covers_bandcamp_mixcloud():
    from bot.config import Settings
    from utils.ytdlp_extra import geo_proxy_args

    doms = Settings.model_fields["GEO_PROXY_DOMAINS"].default
    assert geo_proxy_args("https://artist.bandcamp.com/track/x", "socks5h://p:1", doms) == ["--proxy", "socks5h://p:1"]
    assert geo_proxy_args("https://www.mixcloud.com/a/b/", "socks5h://p:1", doms) == ["--proxy", "socks5h://p:1"]
    assert geo_proxy_args("https://soundcloud.com/a/b", "socks5h://p:1", doms) == []


def test_audiomack_direct_stream(monkeypatch):
    """آدیومک: متادیتا + لینک امضاشده‌ی خودِ CDN (نه یوتیوب)، با امضای OAuth1."""
    calls = []

    async def fake(url, proxy=None, **kw):
        calls.append((url, proxy))
        assert "oauth_signature=" in url and "oauth_consumer_key=audiomack-web" in url
        if "/music/song/wizkid/ojuelegba" in url:
            return {"results": {"id": 13896352, "title": "Ojuelegba", "artist": "Wizkid", "duration": "217",
                                "image": "https://i.audiomack.com/c.webp"}}
        if "/music/play/13896352" in url:
            return {"signedUrl": "https://music.audiomack.com/albums/wizkid/ayo/hq/1.m4a?Expires=1"} if proxy else {}
        if "/music/album/wizkid/ayo" in url:
            return {"results": {"tracks": [{"uploader_url_slug": "wizkid", "url_slug": "jaiye-jaiye-1"},
                                           {"uploader_url_slug": "wizkid", "url_slug": "ojuelegba"}]}}
        return None

    monkeypatch.setattr(ms, "_get_json", fake)
    a = run(ms.fetch_info("audiomack", "https://audiomack.com/wizkid/song/ojuelegba", proxy="socks5h://p:1"))
    assert (a.title, a.artist, a.duration) == ("Ojuelegba", "Wizkid", 217)
    assert a.audio_url.startswith("https://music.audiomack.com/")  # بدون پراکسی خالی بود، با پراکسی گرفته شد
    assert "audiomack" in ms.DIRECT_SITES and "audiomack" not in ms.CATALOG_SITES
    urls = run(ms.list_collection("audiomack", "https://audiomack.com/wizkid/album/ayo"))
    assert urls == ["https://audiomack.com/wizkid/song/jaiye-jaiye-1", "https://audiomack.com/wizkid/song/ojuelegba"]


def test_drm_sites_stay_catalog():
    for site in ("apple_music", "deezer", "tidal", "anghami"):
        assert site in ms.CATALOG_SITES and site not in ms.DIRECT_SITES


def test_castbox_share_links_and_channel(monkeypatch):
    assert ms._castbox_eid("https://castbox.fm/vb/1032791615") == "1032791615"
    assert ms._castbox_cid("https://castbox.fm/va/2480138") == "2480138"
    assert ms._castbox_cid("https://castbox.fm/channel/Foo-id2480138") == "2480138"
    assert ms._castbox_cid("https://castbox.fm/vb/1032791615") is None
    assert ms.is_collection("castbox", "https://castbox.fm/va/2480138")
    assert not ms.is_collection("castbox", "https://castbox.fm/vb/1032791615")

    class R:
        status_code = 200
        text = " ".join(f'href="/episode/x-id2480138-id{i}"' for i in (9, 9, 8, 7, 6, 5, 4, 3))

    async def fake(url, **kw):
        assert url == "https://castbox.fm/channel/id2480138"
        return R()

    monkeypatch.setattr(ms, "_get", fake)
    urls = run(ms.list_collection("castbox", "https://castbox.fm/va/2480138"))
    assert urls == [f"https://castbox.fm/vb/{i}" for i in (9, 8, 7, 6, 5)]  # جدیدترین ۵ تا


def test_soundcloud_drm_metadata_from_oembed(monkeypatch):
    seen = []

    async def fake(url, **kw):
        seen.append(url)
        return {"title": "Some of Your Love by partyomo", "author_name": "partyomo",
                "thumbnail_url": "https://i1.sndcdn.com/a-t500x500.jpg"}

    monkeypatch.setattr(ms, "_get_json", fake)
    i = run(ms.soundcloud_info("https://api-v2.soundcloud.com/tracks/2384598960"))
    assert (i.title, i.artist) == ("Some of Your Love", "partyomo")
    assert "api.soundcloud.com%2Ftracks%2F2384598960" in seen[0]


def test_title_filter_rejects_other_songs_of_same_artist():
    from yt_dlp.utils import match_filter_func

    def ok(track_title, yt_title):
        f = ms.title_filter(track_title)
        return match_filter_func([f])({"title": yt_title, "duration": 200}) is None

    # تست زنده‌ی آلبوم Ella Mai: «One Of These» اشتباهی «One Day» رو برداشته بود
    assert ok("One Of These", "Ella Mai - One Of These (Official Audio)")
    assert not ok("One Of These", "Ella Mai - One Day")
    assert ok("Hearts On Deck", "Ella Mai - HEART ON DECK (Official Video)")
    assert ok("Never Gonna Give You Up", "Never Gonna Give You Up (2022 Remaster)")
    assert ok("Steal My Sunshine - Single Version", "LEN - Steal My Sunshine")
    assert ok("Don't Stop Me Now", "Queen – Dont Stop Me Now")
    assert not ok("Little Things", "Ella Mai - Little")
    # عنوان فارسی/غیرلاتین: بدون فیلتر (نتیجه ممکنه فینگلیش باشه)
    assert ms.title_filter("دلم تنگه") is None
    assert ms.title_filter(None) is None


def test_catalog_bad_word_filter_uses_word_start():
    from yt_dlp.utils import match_filter_func

    f = "title !~= '(?i)\\b(slow|live|flip)'"
    mf = match_filter_func([f])
    assert mf({"title": "Oliver Tree - Life Goes On"}) is None
    assert mf({"title": "Song (Slowed + Reverb)"}) is not None
    assert mf({"title": "Little things (Miami Bass Flip)"}) is not None
