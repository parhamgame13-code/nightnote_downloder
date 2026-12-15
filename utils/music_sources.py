"""
منابع صوتی سایت‌محور (غیر از یوتیوب/ساندکلاود که yt-dlp خودش درست می‌گیره).

دو دسته:

۱) «کاتالوگ» (DRM دارن، فایل اصلی قابل دانلود نیست): اپل‌موزیک، دیزر، تایدال،
   انغامی، آدیومک. فقط متادیتای واقعی (اسم/خواننده/آلبوم/کاور/مدت) از خودِ
   سایت گرفته می‌شه و صدا مثل اسپاتیفای با جست‌وجو تو یوتیوب (و فال‌بک
   ساندکلاود) دانلود و با همون متادیتا تگ می‌شه. SiteTypeهای این دسته
   همون مسیر اسپاتیفای worker رو می‌رن.

۲) «مستقیم» (فایل صوتی واقعی آزاد روی CDN خودشون): کست‌باکس، اپل‌پادکست،
   رادیوجوان. لینک واقعی فایل از API/صفحه‌ی عمومی‌شون درمیاد و مستقیم
   دانلود می‌شه.

همه‌ی تست‌های این ماژول با جواب واقعی همین APIها روی سرور مستر (آیووا) انجام
شد (2026-12-16):
- Apple: itunes.apple.com/lookup (رایگان، بدون کلید)
- Deezer: api.deezer.com (رایگان، بدون کلید)
- Tidal / Audiomack: تگ‌های og صفحه (با UA ربات پیش‌نمایش لینک)
- Anghami: صفحه پشت «Client Challenge»ـه (curl و Steel scrape ردش نمی‌کنن)؛
  فقط سشن واقعی مرورگر Steel (STEEL_API_KEY) عنوان رو می‌گیره
- Castbox: everest.castbox.fm/data/episode/v4?eid=
- Radio Javan: play.radiojavan.com/api/p/{mp3,podcast,mp3_playlist_with_items}
  (صفحه‌ها پشت چالش کلادفلرن ولی API آزاده)
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, unquote, urljoin, urlparse

from loguru import logger

from utils.url_safety import UnsafeUrlError, host_matches_domain, parse_host, url_is_safe_to_fetch_sync

_TIMEOUT = 20
_BOT_UA = "TelegramBot (like TwitterBot)"


@dataclass
class AudioInfo:
    title: str
    artist: Optional[str] = None
    album: Optional[str] = None
    cover_url: Optional[str] = None
    duration: Optional[int] = None  # ثانیه
    source_url: str = ""
    # فایل صوتی مستقیم (دسته‌ی «مستقیم»)
    audio_url: Optional[str] = None
    # پیش‌نمایش ۳۰ ثانیه‌ای رسمی (آخرین فال‌بک دسته‌ی «کاتالوگ»)
    preview_url: Optional[str] = None
    description: Optional[str] = None

    # سازگاری با کد مسیر اسپاتیفای (SpotifyTrack.spotify_url)
    @property
    def spotify_url(self) -> str:
        return self.source_url


# ---------------------------------------------------------------- تشخیص سایت

# site value -> دامنه‌ها (همون مقادیر SiteType تو link_detector)
CATALOG_HOSTS = {
    "apple_music": ("music.apple.com", "itunes.apple.com"),
    "deezer": ("deezer.com", "deezer.page.link", "link.deezer.com", "dzr.page.link"),
    "tidal": ("tidal.com",),
    "anghami": ("anghami.com", "anghami.app.link"),
    "audiomack": ("audiomack.com",),
}
DIRECT_HOSTS = {
    "castbox": ("castbox.fm",),
    "apple_podcasts": ("podcasts.apple.com",),
    "radiojavan": ("radiojavan.com", "rj.app"),
}
CATALOG_SITES = frozenset(CATALOG_HOSTS)
DIRECT_SITES = frozenset(DIRECT_HOSTS)

SITE_NAMES = {
    "spotify": "اسپاتیفای",
    "apple_music": "اپل‌موزیک",
    "deezer": "دیزر",
    "tidal": "تایدال",
    "anghami": "انغامی",
    "audiomack": "آدیومک",
    "castbox": "کست‌باکس",
    "apple_podcasts": "اپل‌پادکست",
    "radiojavan": "رادیوجوان",
}


def site_for_url(url: str) -> Optional[str]:
    host = parse_host(url)
    if not host:
        return None
    for table in (DIRECT_HOSTS, CATALOG_HOSTS):
        for site, domains in table.items():
            if any(host_matches_domain(host, d) for d in domains):
                return site
    return None


# ---------------------------------------------------------------- HTTP

def _get_sync(url: str, *, ua: Optional[str] = None, impersonate: Optional[str] = "chrome",
              headers: Optional[dict] = None, follow: bool = True):
    """GET با curl_cffi و ریدایرکت دستی؛ هر hop قبل از درخواست SSRF-چک می‌شه."""
    from curl_cffi import requests as curl_requests

    h = dict(headers or {})
    if ua:
        h["User-Agent"] = ua
    current = url
    resp = None
    for _ in range(8):
        if not url_is_safe_to_fetch_sync(current):
            raise UnsafeUrlError(f"مقصد داخلی/خصوصی است: {current}")
        resp = curl_requests.get(
            current, headers=h or None, impersonate=impersonate if not ua else None,
            timeout=_TIMEOUT, allow_redirects=False,
        )
        if not follow or resp.status_code not in (301, 302, 303, 307, 308):
            break
        loc = resp.headers.get("location") or resp.headers.get("Location")
        if not loc:
            break
        current = urljoin(current, loc)
    if resp is not None:
        try:
            resp.final_url = current  # type: ignore[attr-defined]
        except Exception:
            pass
    return resp


async def _get(url: str, **kw):
    return await asyncio.to_thread(_get_sync, url, **kw)


async def _get_json(url: str, **kw):
    r = await _get(url, **kw)
    if r is None or r.status_code != 200:
        return None
    try:
        return json.loads(r.text)
    except Exception:
        return None


def _meta(html: str, key: str) -> Optional[str]:
    """content تگ meta با property/name برابر key (مستقل از ترتیب اتریبیوت‌ها)."""
    import html as _html

    q = r'''(?:"([^"]*)"|'([^']*)')'''
    pat = re.compile(
        rf'<meta[^>]+(?:property|name)={q}[^>]*?content={q}'
        rf'|<meta[^>]+content={q}[^>]*?(?:property|name)={q}',
        re.I,
    )
    for m in pat.finditer(html or ""):
        g = m.groups()
        if g[0] is not None or g[1] is not None:
            k, v = g[0] if g[0] is not None else g[1], g[2] if g[2] is not None else g[3]
        else:
            v, k = g[4] if g[4] is not None else g[5], g[6] if g[6] is not None else g[7]
        if k == key and v:
            return _html.unescape(v).strip()
    return None


def _int(v) -> Optional[int]:
    try:
        f = float(v)
        return int(round(f)) if f > 0 else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- Apple Music

def _apple_ids(url: str) -> tuple[Optional[str], Optional[str], Optional[str], str]:
    """(song_id, album_id, playlist_id, country) از لینک اپل‌موزیک."""
    p = urlparse(url)
    parts = [x for x in (p.path or "").split("/") if x]
    country = parts[0] if parts and re.fullmatch(r"[a-z]{2}", parts[0]) else "us"
    q = parse_qs(p.query)
    song = (q.get("i") or [None])[0]
    album = playlist = None
    if "song" in parts:
        m = re.search(r"/song/(?:[^/]+/)?(\d+)", p.path)
        song = song or (m.group(1) if m else None)
    if "album" in parts:
        m = re.search(r"/album/(?:[^/]+/)?(\d+)", p.path)
        album = m.group(1) if m else None
    if "playlist" in parts:
        m = re.search(r"/playlist/(?:[^/]+/)?(pl\.[\w.-]+)", p.path)
        playlist = m.group(1) if m else None
    return song, album, playlist, country


def _itunes_art(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    return re.sub(r"/\d+x\d+(bb)?\.(jpg|png|webp)$", r"/600x600bb.jpg", url)


async def _apple_music_track(url: str) -> Optional[AudioInfo]:
    song, _album, _pl, country = _apple_ids(url)
    if not song:
        return None
    d = await _get_json(f"https://itunes.apple.com/lookup?id={song}&country={country}&entity=song")
    res = [x for x in (d or {}).get("results", []) if x.get("kind") == "song"]
    if not res:
        return None
    x = res[0]
    return AudioInfo(
        title=x.get("trackName") or "",
        artist=x.get("artistName"),
        album=x.get("collectionName"),
        cover_url=_itunes_art(x.get("artworkUrl100")),
        duration=_int((x.get("trackTimeMillis") or 0) / 1000),
        source_url=url,
        preview_url=x.get("previewUrl"),
    )


async def _apple_music_list(url: str) -> list[str]:
    song, album, playlist, country = _apple_ids(url)
    if song:
        return []
    out: dict[str, None] = {}
    if album:
        d = await _get_json(f"https://itunes.apple.com/lookup?id={album}&country={country}&entity=song&limit=200")
        for x in (d or {}).get("results", []):
            if x.get("kind") == "song" and x.get("trackId"):
                out.setdefault(f"https://music.apple.com/{country}/song/{x['trackId']}", None)
    elif playlist:
        r = await _get(url)
        if r is not None and r.status_code == 200:
            for sid in re.findall(r'music\.apple\.com/\w\w/song/(?:[^"\\/]+/)?(\d{6,})', r.text):
                out.setdefault(f"https://music.apple.com/{country}/song/{sid}", None)
    return list(out)


# ---------------------------------------------------------------- Deezer

_DEEZER_RE = re.compile(r"deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(track|album|playlist)/(\d+)", re.I)


async def _deezer_canonical(url: str) -> Optional[tuple[str, str]]:
    m = _DEEZER_RE.search(url)
    if m:
        return m.group(1).lower(), m.group(2)
    # لینک کوتاه (deezer.page.link / link.deezer.com/s/...): ریدایرکت یا متن صفحه
    r = await _get(url)
    if r is None:
        return None
    m = _DEEZER_RE.search(getattr(r, "final_url", "") or "") or _DEEZER_RE.search(r.text or "")
    return (m.group(1).lower(), m.group(2)) if m else None


async def _deezer_track(url: str) -> Optional[AudioInfo]:
    c = await _deezer_canonical(url)
    if not c or c[0] != "track":
        return None
    d = await _get_json(f"https://api.deezer.com/track/{c[1]}")
    if not d or d.get("error") or not d.get("title"):
        return None
    contrib = [a.get("name") for a in d.get("contributors") or [] if a.get("name")]
    artist = ", ".join(dict.fromkeys(contrib)) if len(contrib) > 1 else (d.get("artist") or {}).get("name")
    album = d.get("album") or {}
    return AudioInfo(
        title=d.get("title") or "",
        artist=artist,
        album=album.get("title"),
        cover_url=album.get("cover_xl") or album.get("cover_big"),
        duration=_int(d.get("duration")),
        source_url=f"https://www.deezer.com/track/{c[1]}",
        preview_url=d.get("preview") or None,
    )


async def _deezer_list(url: str) -> list[str]:
    c = await _deezer_canonical(url)
    if not c or c[0] == "track":
        return []
    kind, cid = c
    out: dict[str, None] = {}
    nxt: Optional[str] = f"https://api.deezer.com/{kind}/{cid}/tracks?limit=100"
    for _ in range(20):  # تا ۲۰۰۰ ترک
        if not nxt:
            break
        d = await _get_json(nxt)
        if not d or d.get("error"):
            break
        for t in d.get("data") or []:
            if t.get("id"):
                out.setdefault(f"https://www.deezer.com/track/{t['id']}", None)
        nxt = d.get("next")
    return list(out)


def deezer_is_collection(url: str) -> bool:
    m = _DEEZER_RE.search(url)
    if m:
        return m.group(1).lower() != "track"
    return False  # لینک کوتاه: بعد از resolve معلوم می‌شه (list_collection)


# ---------------------------------------------------------------- Tidal

_TIDAL_RE = re.compile(r"tidal\.com/(?:browse/)?(track|album|playlist|video)/([\w-]+)", re.I)


async def _tidal_track(url: str) -> Optional[AudioInfo]:
    m = _TIDAL_RE.search(url)
    if not m or m.group(1).lower() != "track":
        return None
    page = f"https://tidal.com/browse/track/{m.group(2)}"
    r = await _get(page, ua=_BOT_UA)
    if r is None or r.status_code != 200:
        return None
    title = _meta(r.text, "og:title")
    if not title or title.lower().startswith("not found"):
        return None
    artist = None
    # og:title = «خواننده - اسم آهنگ»
    if " - " in title:
        artist, title = title.split(" - ", 1)
    return AudioInfo(
        title=title.strip(), artist=(artist or "").strip() or None,
        cover_url=_meta(r.text, "og:image"),
        duration=_int(_meta(r.text, "music:duration")),
        source_url=page,
    )


async def _tidal_list(url: str) -> list[str]:
    m = _TIDAL_RE.search(url)
    if not m or m.group(1).lower() not in ("album", "playlist"):
        return []
    r = await _get(f"https://tidal.com/browse/{m.group(1).lower()}/{m.group(2)}", ua=_BOT_UA)
    if r is None or r.status_code != 200:
        return []
    out: dict[str, None] = {}
    for tid in re.findall(r'(?:tidal\.com/(?:browse/)?track/|"/(?:browse/)?track/)(\d+)', r.text):
        out.setdefault(f"https://tidal.com/browse/track/{tid}", None)
    return list(out)


# ---------------------------------------------------------------- Audiomack

_AUDIOMACK_RE = re.compile(r"audiomack\.com/([\w.-]+)/(song|album|playlist)/([\w.-]+)", re.I)


async def _audiomack_track(url: str) -> Optional[AudioInfo]:
    m = _AUDIOMACK_RE.search(url)
    if not m or m.group(2).lower() != "song":
        return None
    page = f"https://audiomack.com/{m.group(1)}/song/{m.group(3)}"
    r = await _get(page, ua=_BOT_UA)
    if r is None or r.status_code != 200:
        return None
    og = _meta(r.text, "og:title") or ""
    # «Ojuelegba by Wizkid: Listen on Audiomack»
    og = re.sub(r":\s*Listen on Audiomack\s*$", "", og).strip()
    if not og:
        return None
    title, artist = og, None
    if " by " in og:
        title, artist = og.rsplit(" by ", 1)
    album = None
    am = re.search(r'Album:\s*</?[^>]*>\s*(?:<a[^>]*>)?([^<]{1,120})<', r.text)
    if am:
        album = am.group(1).strip() or None
    return AudioInfo(
        title=title.strip(), artist=(artist or "").strip() or None, album=album,
        cover_url=_meta(r.text, "og:image"),
        duration=_int(_meta(r.text, "music:duration")),
        source_url=page,
    )


async def _audiomack_list(url: str) -> list[str]:
    m = _AUDIOMACK_RE.search(url)
    if not m or m.group(2).lower() not in ("album", "playlist"):
        return []
    r = await _get(f"https://audiomack.com/{m.group(1)}/{m.group(2).lower()}/{m.group(3)}", ua=_BOT_UA)
    if r is None or r.status_code != 200:
        return []
    # فقط ترک‌های داخل لیست اصلی (JSON-LD MusicAlbum/MusicPlaylist)؛ لینک‌های
    # «بیشتر از این خواننده» قاطی نمی‌شن
    out: dict[str, None] = {}
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', r.text, re.S):
        try:
            data = json.loads(block)
        except Exception:
            continue
        for node in data if isinstance(data, list) else [data]:
            tracks = (node or {}).get("track") or []
            if isinstance(tracks, dict):
                tracks = tracks.get("itemListElement") or [tracks]
            for t in tracks:
                t = t.get("item", t) if isinstance(t, dict) else {}
                u = t.get("url") or t.get("@id") or ""
                mm = _AUDIOMACK_RE.search(u)
                if mm and mm.group(2).lower() == "song":
                    out.setdefault(f"https://audiomack.com/{mm.group(1)}/song/{mm.group(3)}", None)
    return list(out)


# ---------------------------------------------------------------- Anghami (Steel)

_ANGHAMI_RE = re.compile(r"anghami\.com/(song|album|playlist)/(\d+)", re.I)


async def _steel_page(url: str, api_key: str, js: str, wait_s: int = 30) -> Optional[dict]:
    """صفحه رو تو سشن واقعی مرورگر Steel باز می‌کنه تا چالش JS رد بشه و بعد js
    (یه expression که JSON-serializable برمی‌گردونه) رو اجرا می‌کنه."""
    import aiohttp
    import httpx

    from utils.spotidown_steel import API, _CDP

    headers = {"steel-api-key": api_key, "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(f"{API}/sessions", headers=headers, json={"timeout": 90000, "blockAds": True})
        if r.status_code >= 300:
            logger.warning(f"steel: ساخت سشن ناموفق {r.status_code}")
            return None
        sid = r.json()["id"]
        try:
            async with aiohttp.ClientSession() as s, s.ws_connect(
                f"wss://connect.steel.dev?apiKey={api_key}&sessionId={sid}", max_msg_size=0
            ) as ws:
                cdp = _CDP(ws)
                try:
                    targets = (await cdp.send("Target.getTargets")).get("targetInfos", [])
                    page = next((t["targetId"] for t in targets if t.get("type") == "page"), None)
                    if not page:
                        page = (await cdp.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
                    ps = (await cdp.send("Target.attachToTarget", {"targetId": page, "flatten": True}))["sessionId"]
                    await cdp.send("Page.enable", session=ps)
                    await cdp.send("Page.navigate", {"url": url}, session=ps)
                    for _ in range(wait_s):
                        await asyncio.sleep(1)
                        title = await cdp.eval("document.title", ps)
                        if title and "challenge" not in title.lower() and "just a moment" not in title.lower():
                            await asyncio.sleep(1.5)
                            return await cdp.eval(js, ps)
                    return None
                finally:
                    cdp.close()
        except Exception as e:
            logger.warning(f"steel: ناموفق: {e}")
            return None
        finally:
            try:
                await http.post(f"{API}/sessions/{sid}/release", headers=headers)
            except Exception:
                pass


_ANGHAMI_JS = r"""(() => {
  const m = s => (document.querySelector(`meta[property="${s}"]`) || {}).content || null;
  const links = [...document.querySelectorAll('a[href*="/song/"]')].map(a => a.href);
  return {title: document.title, image: m('og:image'), links};
})()"""


async def _anghami_track(url: str, steel_key: Optional[str]) -> Optional[AudioInfo]:
    m = _ANGHAMI_RE.search(url)
    if not m or m.group(1).lower() != "song" or not steel_key:
        return None
    page = f"https://play.anghami.com/song/{m.group(2)}"
    d = await _steel_page(page, steel_key, _ANGHAMI_JS)
    t = ((d or {}).get("title") or "").replace("| Play on Anghami", "").strip()
    if not t or "anghami" == t.lower():
        return None
    artist, title = (t.split(" - ", 1) if " - " in t else (None, t))
    cover = (d or {}).get("image")
    # کاور واقعی: پارامتر coverartid تصویر اشتراک‌گذاری
    cm = re.search(r"coverartid=(\d+)", cover or "")
    if cm:
        cover = f"https://angartwork.anghcdn.co/?id={cm.group(1)}&size=640"
    return AudioInfo(title=title.strip(), artist=(artist or "").strip() or None, cover_url=cover, source_url=page)


async def _anghami_list(url: str, steel_key: Optional[str]) -> list[str]:
    m = _ANGHAMI_RE.search(url)
    if not m or m.group(1).lower() == "song" or not steel_key:
        return []
    d = await _steel_page(f"https://play.anghami.com/{m.group(1).lower()}/{m.group(2)}", steel_key, _ANGHAMI_JS)
    out: dict[str, None] = {}
    for link in (d or {}).get("links") or []:
        mm = re.search(r"/song/(\d+)", link or "")
        if mm:
            out.setdefault(f"https://play.anghami.com/song/{mm.group(1)}", None)
    return list(out)


# ---------------------------------------------------------------- Castbox

def _castbox_eid(url: str) -> Optional[str]:
    u = unquote(url)
    m = re.search(r"-id\d+-id(\d+)", u) or re.search(r"/v[bc]?/(\d+)", u) or re.search(r"[?&]eid=(\d+)", u)
    if m:
        return m.group(1)
    return None


async def _castbox_episode(url: str) -> Optional[AudioInfo]:
    eid = _castbox_eid(url)
    if not eid:
        # لینک کوتاه/اشتراکی: ریدایرکت رو دنبال کن
        r = await _get(url)
        eid = _castbox_eid(getattr(r, "final_url", "") or "") if r is not None else None
        if not eid:
            return None
    d = await _get_json(f"https://everest.castbox.fm/data/episode/v4?eid={eid}")
    ep = (d or {}).get("data") or {}
    audio = ep.get("url") or next(iter(ep.get("urls") or []), None)
    if not audio:
        return None
    channel = ep.get("channel") or {}
    return AudioInfo(
        title=ep.get("title") or "Castbox episode",
        artist=ep.get("author") or channel.get("author"),
        album=channel.get("title"),
        cover_url=ep.get("big_cover_url") or ep.get("cover_url"),
        duration=_int((ep.get("duration") or 0) / 1000),
        source_url=url,
        audio_url=audio,
    )


# ---------------------------------------------------------------- Apple Podcasts

async def _apple_podcast_episode(url: str) -> Optional[AudioInfo]:
    p = urlparse(url)
    ep_id = (parse_qs(p.query).get("i") or [None])[0]
    m = re.search(r"/id(\d+)", p.path or "")
    pod_id = m.group(1) if m else None
    country = (p.path.split("/")[1] if re.match(r"^/[a-z]{2}/", p.path or "") else "us")
    if not pod_id:
        return None
    d = await _get_json(
        f"https://itunes.apple.com/lookup?id={pod_id}&country={country}&media=podcast&entity=podcastEpisode&limit=200"
    )
    results = (d or {}).get("results") or []
    show = next((x for x in results if x.get("kind") == "podcast"), {})
    eps = [x for x in results if x.get("kind") == "podcast-episode" or x.get("wrapperType") == "podcastEpisode"]
    ep = None
    if ep_id:
        ep = next((x for x in eps if str(x.get("trackId")) == str(ep_id)), None)
    elif eps:
        ep = eps[0]  # لینک خودِ پادکست: آخرین قسمت
    if ep and ep.get("episodeUrl"):
        return AudioInfo(
            title=ep.get("trackName") or "Episode",
            artist=ep.get("artistName") or show.get("artistName") or ep.get("collectionName"),
            album=ep.get("collectionName") or show.get("collectionName"),
            cover_url=_itunes_art(ep.get("artworkUrl600") or show.get("artworkUrl600") or ep.get("artworkUrl160")),
            duration=_int((ep.get("trackTimeMillis") or 0) / 1000),
            source_url=url,
            audio_url=ep["episodeUrl"],
            description=(ep.get("description") or "")[:500] or None,
        )
    # قسمت‌های قدیمی‌تر از ۲۰۰ تای آخر: خودِ صفحه‌ی قسمت streamUrl داره
    r = await _get(url)
    if r is None or r.status_code != 200:
        return None
    sm = re.search(r'"streamUrl"\s*:\s*"([^"]+)"', r.text) or re.search(r'"assetUrl"\s*:\s*"([^"]+)"', r.text)
    if not sm:
        return None
    title = _meta(r.text, "og:title") or "Episode"
    return AudioInfo(
        title=title, artist=show.get("artistName"), album=show.get("collectionName"),
        cover_url=_itunes_art(show.get("artworkUrl600")) or _meta(r.text, "og:image"),
        source_url=url, audio_url=sm.group(1).encode().decode("unicode_escape"),
    )


# ---------------------------------------------------------------- Radio Javan

_RJ_API = "https://play.radiojavan.com/api/p"


def _rj_ref(url: str) -> Optional[tuple[str, str]]:
    """(kind, id) - kind یکی از mp3 / podcast / video / album / playlist."""
    p = urlparse(url if "://" in url else "https://" + url)
    host = parse_host(url)
    path = unquote(p.path or "")
    if host_matches_domain(host, "rj.app"):
        m = re.match(r"/(m|p|v|ma|pm|pp|pv)/([\w-]+)", path)
        if not m:
            return None
        kind = {"m": "mp3", "p": "podcast", "v": "video", "ma": "album", "pm": "playlist",
                "pp": "playlist", "pv": "playlist"}[m.group(1)]
        return kind, m.group(2)
    rules = (
        (r"/(?:song|mp3s/mp3)/([^/?#]+)", "mp3"),
        (r"/(?:podcast|podcasts/podcast)/([^/?#]+)", "podcast"),
        (r"/(?:video|videos/video)/([^/?#]+)", "video"),
        (r"/(?:album|mp3s/album)/([^/?#]+)", "album"),
        (r"/playlist/mp3/([\w-]+)", "playlist"),
        (r"/playlists/playlist/mp3/([\w-]+)", "playlist"),
        (r"/m/([\w-]+)", "mp3"),
    )
    for rx, kind in rules:
        m = re.match(rx, path)
        if m:
            return kind, m.group(1)
    return None


def _rj_title(d: dict) -> str:
    return d.get("song") or d.get("title") or "Radio Javan"


async def _rj_item(url: str) -> Optional[AudioInfo]:
    ref = _rj_ref(url)
    if not ref or ref[0] not in ("mp3", "podcast"):
        return None
    kind, rid = ref
    d = await _get_json(f"{_RJ_API}/{kind}?id={rid}")
    if not d or not d.get("link"):
        return None
    if kind == "mp3":
        return AudioInfo(
            title=_rj_title(d), artist=d.get("artist"), album=d.get("album") or d.get("album_album"),
            cover_url=d.get("photo"), duration=_int(d.get("duration")),
            source_url=url, audio_url=d.get("link") or d.get("hq_link"),
        )
    return AudioInfo(
        title=d.get("title") or "Radio Javan Podcast", artist=d.get("podcast_artist"),
        album=d.get("show_title") or "Radio Javan Podcast",
        cover_url=d.get("photo"), duration=_int(d.get("duration")),
        source_url=url, audio_url=d.get("link") or d.get("hq_link"),
    )


async def _rj_list(url: str) -> list[str]:
    ref = _rj_ref(url)
    if not ref or ref[0] not in ("album", "playlist"):
        return []
    kind, rid = ref
    if kind == "album":
        # API برای آلبوم همون اولین ترک رو با album_tracks برمی‌گردونه
        d = await _get_json(f"{_RJ_API}/mp3?id={rid}")
        items = (d or {}).get("album_tracks") or []
    else:
        d = await _get_json(f"{_RJ_API}/mp3_playlist_with_items?id={rid}")
        items = (d or {}).get("items") or []
    out: dict[str, None] = {}
    for it in items:
        if isinstance(it, dict) and it.get("permlink") and it.get("type", "mp3") == "mp3":
            out.setdefault(f"https://play.radiojavan.com/song/{it['permlink']}", None)
    return list(out)


# ---------------------------------------------------------------- API عمومی

async def canonicalize(site: str, url: str) -> str:
    """لینک‌های کوتاه/اشتراکی رو به لینک کامل تبدیل می‌کنه (فعلاً دیزر؛ بقیه
    یا شکل کامل دارن یا resolverشون خودش لینک کوتاه رو می‌فهمه)."""
    if site == "deezer" and not _DEEZER_RE.search(url):
        try:
            c = await _deezer_canonical(url)
        except Exception as e:
            logger.warning(f"باز کردن لینک کوتاه دیزر ناموفق: {e}")
            c = None
        if c:
            return f"https://www.deezer.com/{c[0]}/{c[1]}"
    return url


def is_collection(site: str, url: str) -> bool:
    """فقط بر اساس شکل لینک (بدون شبکه). لینک‌های کوتاهی که شکلشون معلوم
    نیست False می‌دن و list_collection بعد از resolve تصمیم می‌گیره."""
    if site == "apple_music":
        s, a, pl, _ = _apple_ids(url)
        return not s and bool(a or pl)
    if site == "deezer":
        return deezer_is_collection(url)
    if site == "tidal":
        m = _TIDAL_RE.search(url)
        return bool(m and m.group(1).lower() in ("album", "playlist"))
    if site == "audiomack":
        m = _AUDIOMACK_RE.search(url)
        return bool(m and m.group(2).lower() in ("album", "playlist"))
    if site == "anghami":
        m = _ANGHAMI_RE.search(url)
        return bool(m and m.group(1).lower() in ("album", "playlist"))
    if site == "radiojavan":
        ref = _rj_ref(url)
        return bool(ref and ref[0] in ("album", "playlist"))
    return False


async def list_collection(site: str, url: str, steel_key: Optional[str] = None) -> list[str]:
    """لینک تک‌تک ترک‌های آلبوم/پلی‌لیست (هر کدوم یه job جدا می‌شه)."""
    try:
        if site == "apple_music":
            return await _apple_music_list(url)
        if site == "deezer":
            return await _deezer_list(url)
        if site == "tidal":
            return await _tidal_list(url)
        if site == "audiomack":
            return await _audiomack_list(url)
        if site == "anghami":
            return await _anghami_list(url, steel_key)
        if site == "radiojavan":
            return await _rj_list(url)
    except Exception as e:
        logger.warning(f"لیست ترک‌های {site} برای {url[:80]} ناموفق: {e}")
    return []


async def fetch_info(site: str, url: str, steel_key: Optional[str] = None) -> Optional[AudioInfo]:
    """متادیتای یه ترک/قسمت (برای «مستقیم»ها audio_url هم پر می‌شه)."""
    try:
        if site == "apple_music":
            return await _apple_music_track(url)
        if site == "deezer":
            return await _deezer_track(url)
        if site == "tidal":
            return await _tidal_track(url)
        if site == "audiomack":
            return await _audiomack_track(url)
        if site == "anghami":
            return await _anghami_track(url, steel_key)
        if site == "castbox":
            return await _castbox_episode(url)
        if site == "apple_podcasts":
            return await _apple_podcast_episode(url)
        if site == "radiojavan":
            return await _rj_item(url)
    except Exception as e:
        logger.warning(f"اطلاعات {site} برای {url[:80]} ناموفق: {e}")
    return None


def search_query(info) -> str:
    return f"{info.artist} {info.title}" if getattr(info, "artist", None) else info.title


def duration_filter(duration: Optional[int]) -> Optional[str]:
    """فیلتر yt-dlp برای رد کردن نسخه‌های خیلی کوتاه/بلند (ویدیوی ۱۰ ساعته،
    تیزر ۳۰ ثانیه‌ای) وقتی مدت واقعی ترک رو داریم. >? یعنی اگه نتیجه مدت
    نداشت رد نشه."""
    if not duration or duration < 20:
        return None
    tol = max(20, int(duration * 0.15))
    return f"duration >? {max(1, duration - tol)} & duration <? {duration + tol}"


# ---------------------------------------------------------------- تگ و کاور

def _fetch_bytes_sync(url: str, limit: int = 5 * 1024 * 1024) -> Optional[bytes]:
    try:
        r = _get_sync(url)
        if r is not None and r.status_code == 200 and r.content and len(r.content) <= limit:
            return r.content
    except Exception as e:
        logger.debug(f"گرفتن کاور {url[:80]} ناموفق: {e}")
    return None


def _to_jpeg(data: bytes, max_side: int = 800) -> Optional[bytes]:
    try:
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(data)).convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue()
    except Exception:
        return data if data[:3] == b"\xff\xd8\xff" else None


def tag_audio_sync(path: Path, title: Optional[str], artist: Optional[str] = None,
                   album: Optional[str] = None, cover_url: Optional[str] = None) -> None:
    """تگ عنوان/خواننده/آلبوم + کاور (APIC/covr) برای mp3 و m4a."""
    path = Path(path)
    cover = _fetch_bytes_sync(cover_url) if cover_url else None
    cover = _to_jpeg(cover) if cover else None
    suffix = path.suffix.lower()
    if suffix == ".mp3":
        from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, ID3NoHeaderError

        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        if title:
            tags.setall("TIT2", [TIT2(encoding=3, text=title)])
        if artist:
            tags.setall("TPE1", [TPE1(encoding=3, text=artist)])
        if album:
            tags.setall("TALB", [TALB(encoding=3, text=album)])
        if cover:
            tags.delall("APIC")
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))
        tags.save(path, v2_version=3)
    elif suffix in (".m4a", ".mp4", ".aac"):
        from mutagen.mp4 import MP4, MP4Cover

        try:
            f = MP4(path)
        except Exception:
            return
        if f.tags is None:
            f.add_tags()
        if title:
            f.tags["\xa9nam"] = [title]
        if artist:
            f.tags["\xa9ART"] = [artist]
        if album:
            f.tags["\xa9alb"] = [album]
        if cover:
            f.tags["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
        f.save()


async def tag_audio(path: Path, title: Optional[str], artist: Optional[str] = None,
                    album: Optional[str] = None, cover_url: Optional[str] = None) -> None:
    await asyncio.to_thread(tag_audio_sync, path, title, artist, album, cover_url)
