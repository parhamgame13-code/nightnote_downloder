"""
منابع صوتی سایت‌محور (غیر از یوتیوب/ساندکلاود که yt-dlp خودش درست می‌گیره).

دو دسته:

۱) «کاتالوگ» (DRM دارن، فایل اصلی قابل دانلود نیست): اپل‌موزیک، دیزر، تایدال،
   انغامی (و اسپاتیفای تو spotify_downloader). DRM دور زده نمی‌شه؛ فقط متادیتای واقعی (اسم/خواننده/آلبوم/کاور/مدت) از خودِ
   سایت گرفته می‌شه و صدا مثل اسپاتیفای با جست‌وجو تو یوتیوب (و فال‌بک
   ساندکلاود) دانلود و با همون متادیتا تگ می‌شه. SiteTypeهای این دسته
   همون مسیر اسپاتیفای worker رو می‌رن.

۲) «مستقیم» (فایل صوتی واقعی بدون DRM روی CDN خودشون): آدیومک، کست‌باکس،
   اپل‌پادکست، رادیوجوان. (ساندکلاود/بندکمپ/میکس‌کلاد هم مستقیم از خودِ سایت‌ان
   ولی با yt-dlp.) لینک واقعی فایل از API/صفحه‌ی عمومی‌شون درمیاد و مستقیم
   دانلود می‌شه.

همه‌ی تست‌های این ماژول با جواب واقعی همین APIها روی سرور مستر (آیووا) انجام
شد (2026-12-16):
- Apple: itunes.apple.com/lookup (رایگان، بدون کلید)
- Deezer: api.deezer.com (رایگان، بدون کلید)
- Tidal: تگ‌های og صفحه (با UA ربات پیش‌نمایش لینک)
- Audiomack: api.audiomack.com/v1 (music/song + music/play → signedUrl)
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
}
DIRECT_HOSTS = {
    "audiomack": ("audiomack.com",),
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
              headers: Optional[dict] = None, follow: bool = True, proxy: Optional[str] = None):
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
            proxies={"http": proxy, "https": proxy} if proxy else None,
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
# صدا بدون DRM از CDN خودِ آدیومک (m4a/mp3 با URL امضاشده) میاد. همون API عمومی
# که پلیر وب‌سایتشون صدا می‌زنه: OAuth1 دوپایه (بدون توکن کاربر) با consumer
# key/secret عمومیِ اپ وب که تو JS خودِ audiomack.com هست (کلید عمومی اپه، نه
# اکانت کسی). yt-dlp هنوز اندپوینت قدیمی رو می‌زنه و HTML می‌گیره.

_AUDIOMACK_RE = re.compile(r"audiomack\.com/([\w.-]+)/(song|album|playlist)/([\w.-]+)", re.I)
_AM_API = "https://api.audiomack.com/v1"
_AM_KEY, _AM_SECRET = "audiomack-web", "bd8a07e9f23fbe9d808646b730f89b8e"


def _am_signed(url: str, params: Optional[dict] = None) -> str:
    import base64
    import hashlib
    import hmac
    import secrets
    import time
    from urllib.parse import quote, urlencode

    q = lambda v: quote(str(v), safe="~")  # noqa: E731
    allp = {k: str(v) for k, v in (params or {}).items()}
    allp.update({
        "oauth_consumer_key": _AM_KEY, "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())), "oauth_nonce": secrets.token_hex(16),
        "oauth_version": "1.0",
    })
    base = "&".join(["GET", q(url), q("&".join(f"{q(k)}={q(v)}" for k, v in sorted(allp.items())))])
    sig = hmac.new((q(_AM_SECRET) + "&").encode(), base.encode(), hashlib.sha1).digest()
    allp["oauth_signature"] = base64.b64encode(sig).decode()
    return url + "?" + urlencode(allp, quote_via=quote)


async def _am_api(path: str, params: Optional[dict] = None, proxy: Optional[str] = None):
    # امضا شامل timestamp/nonceـه، پس برای هر تلاش از نو ساخته می‌شه
    return await _get_json(_am_signed(f"{_AM_API}/{path}", params), proxy=proxy)


async def _audiomack_track(url: str, proxy: Optional[str] = None) -> Optional[AudioInfo]:
    m = _AUDIOMACK_RE.search(url)
    if not m or m.group(2).lower() != "song":
        return None
    artist_slug, slug = m.group(1), m.group(3)
    d = await _am_api(f"music/song/{artist_slug}/{slug}")
    song = (d or {}).get("results") or {}
    if not song.get("id"):
        return None
    play = await _am_api(f"music/play/{song['id']}", {"environment": "desktop-web", "hq": "true"})
    audio = (play or {}).get("signedUrl")
    if not audio and proxy:
        # بعضی آهنگ‌ها فقط تو بعضی کشورها پخش می‌شن: یه بار از پراکسی منطقه‌ای
        play = await _am_api(f"music/play/{song['id']}", {"environment": "desktop-web", "hq": "true"}, proxy=proxy)
        audio = (play or {}).get("signedUrl")
    feat = song.get("featuring")
    artist = song.get("artist") or None
    if artist and feat and feat.lower() not in artist.lower():
        artist = f"{artist} feat. {feat}"
    return AudioInfo(
        title=song.get("title") or slug,
        artist=artist,
        album=song.get("album") or None,
        cover_url=song.get("image") or song.get("image_base"),
        duration=_int(song.get("duration")),
        source_url=f"https://audiomack.com/{artist_slug}/song/{slug}",
        audio_url=audio,
    )


async def _audiomack_list(url: str) -> list[str]:
    m = _AUDIOMACK_RE.search(url)
    if not m or m.group(2).lower() not in ("album", "playlist"):
        return []
    kind = m.group(2).lower()
    path = f"music/album/{m.group(1)}/{m.group(3)}" if kind == "album" else f"playlist/{m.group(1)}/{m.group(3)}"
    d = await _am_api(path)
    tracks = ((d or {}).get("results") or {}).get("tracks") or []
    out: dict[str, None] = {}
    for t in tracks:
        a, sl = t.get("uploader_url_slug") or m.group(1), t.get("url_slug")
        if sl:
            out.setdefault(f"https://audiomack.com/{a}/song/{sl}", None)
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

# صفحه‌ی کانال/شو: فقط چند قسمت آخر (هر قسمت پادکست ده‌ها مگه؛ کل آرشیو
# چت رو پر می‌کرد). جدیدترین اول، همون ترتیب صفحه‌ی خودِ کست‌باکس.
CASTBOX_CHANNEL_MAX_EPISODES = 5


def _castbox_cid(url: str) -> Optional[str]:
    """شناسه‌ی کانال از /va/<cid>، /ch/<cid> یا /channel/...-id<cid> (نه لینک قسمت)."""
    u = unquote(url)
    if re.search(r"-id\d+-id\d+", u) or re.search(r"/(?:vb|ep|episode)/", u):
        return None
    m = (re.search(r"/(?:va|ch)/(\d+)", u) or re.search(r"/channel/(?:[^/?#]*-)?id(\d+)", u)
         or re.search(r"[?&]cid=(\d+)", u))
    return m.group(1) if m else None


async def _castbox_channel_list(url: str) -> list[str]:
    cid = _castbox_cid(url)
    if not cid:
        return []
    r = await _get(f"https://castbox.fm/channel/id{cid}")
    if r is None or r.status_code != 200:
        return []
    eids = list(dict.fromkeys(re.findall(rf"id{cid}-id(\d+)", r.text)))
    return [f"https://castbox.fm/vb/{e}" for e in eids[:CASTBOX_CHANNEL_MAX_EPISODES]]


def _castbox_eid(url: str) -> Optional[str]:
    u = unquote(url)
    m = (re.search(r"-id\d+-id(\d+)", u) or re.search(r"/(?:vb|ep)/(\d+)", u)
         or re.search(r"[?&]eid=(\d+)", u))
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


# ---------------------------------------------------------------- SoundCloud (DRM)
# ترک‌های لیبل‌های بزرگ رو ساندکلاود فقط رمزگذاری‌شده (DRM) پخش می‌کنه؛ DRM دور زده
# نمی‌شه - فقط متادیتا از oEmbed رسمی (که برای این ترک‌ها هم جواب می‌ده) و صدا با
# جست‌وجوی یوتیوب. ترک‌های عادی همچنان مستقیم از خودِ ساندکلاود (yt-dlp) میان.

async def soundcloud_info(url: str) -> Optional[AudioInfo]:
    u = url
    if parse_host(u) and host_matches_domain(parse_host(u), "on.soundcloud.com"):
        r = await _get(u)
        u = getattr(r, "final_url", u) if r is not None else u
    u = u.split("?")[0].split("#")[0]
    u = re.sub(r"^https?://api-v2\.soundcloud\.com/", "https://api.soundcloud.com/", u)
    from urllib.parse import quote
    d = await _get_json(f"https://soundcloud.com/oembed?format=json&url={quote(u, safe='')}")
    if not d or not d.get("title"):
        return None
    title, artist = d["title"], d.get("author_name")
    if artist and title.endswith(f" by {artist}"):
        title = title[: -len(f" by {artist}")]
    cover = d.get("thumbnail_url")
    return AudioInfo(title=title.strip(), artist=artist, cover_url=cover, source_url=u)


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
    if site == "castbox":
        return _castbox_cid(url) is not None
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
        if site == "castbox":
            return await _castbox_channel_list(url)
    except Exception as e:
        logger.warning(f"لیست ترک‌های {site} برای {url[:80]} ناموفق: {e}")
    return []


async def fetch_info(site: str, url: str, steel_key: Optional[str] = None,
                     proxy: Optional[str] = None) -> Optional[AudioInfo]:
    """متادیتای یه ترک/قسمت (برای «مستقیم»ها audio_url هم پر می‌شه)."""
    try:
        if site == "apple_music":
            return await _apple_music_track(url)
        if site == "deezer":
            return await _deezer_track(url)
        if site == "tidal":
            return await _tidal_track(url)
        if site == "audiomack":
            return await _audiomack_track(url, proxy)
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


def title_filter(title: Optional[str]) -> Optional[str]:
    """فیلتر yt-dlp که عنوانِ نتیجه حتماً اسم خودِ آهنگ رو داشته باشه.

    بدون این، جست‌وجوی «خواننده + اسم آهنگ» گاهی یه آهنگ دیگه‌ی همون خواننده یا
    یه ریمیکسِ ناشناس رو برمی‌داشت (تست زنده: «One Of These» → «One Day»،
    «Little Things» → «Little things (Miami Bass Flip)» از ساندکلاود).
    فقط هسته‌ی عنوان (قبل از « - » و پرانتز، مثلاً «- Single Version» یا
    «(2022 Remaster)») چک می‌شه؛ کلمه‌ها با هر علامتی بینشون (Don't = Dont)
    و s جمعِ آخر کلمه اختیاریه (Hearts = HEART). عنوان غیرلاتین (فارسی و ...)
    فیلتر نمی‌گیره، چون نتیجه‌ی یوتیوب ممکنه فینگلیش باشه."""
    if not title:
        return None
    core = re.split(r"\s+[-–—]\s+|\s*[\(\[]", title.strip())[0].strip() or title.strip()
    if any(ord(ch) > 127 and ch.isalpha() for ch in core):
        return None
    words = re.findall(r"[a-z0-9]+", core.lower())
    if not words:
        return None
    parts = []
    for w in words:
        if len(w) > 3 and w.endswith("s"):
            parts.append(re.escape(w[:-1]) + "s?")
        else:
            parts.append(re.escape(w))
    return "title ~= '(?i)" + r"\W*".join(parts) + "'"


def _title_regex(title: Optional[str]) -> Optional[str]:
    """همون هسته‌ی title_filter به‌صورت regex پایتون (None برای عنوان غیرلاتین/خالی)."""
    f = title_filter(title)
    if not f:
        return None
    return f[len("title ~= '(?i)"):-1]


# کلمه‌هایی که یعنی نسخه‌ی دست‌کاری‌شده/غیراصلی (مگر خودِ عنوان اسپاتیفای داشته باشه)
MATCH_BAD_WORDS = (
    "slow", "reverb", "sped", "speed", "8d", "nightcore", "remix", "cover", "karaoke",
    "instrumental", "live", "flip", "mashup", "bootleg", "rework", "type beat", "reaction",
    "extended", "acapella", "a cappella", "piano", "lofi", "lo-fi", "loop", "1 hour", "10 hour",
    "remake", "midi", "in the style of", "tribute", "vocals only", "drumless", "bass boosted", "singing",
)
_HZ_RE = re.compile(r"\b\d{3}\s*hz\b", re.I)


def _norm(s: Optional[str]) -> str:
    return re.sub(r"[\W_]+", "", str(s or "").lower())


def match_bad_words(found_title: str, track_title: str) -> list[str]:
    """کلمه‌های «نسخه‌ی غیراصلی» که تو عنوان نتیجه هست ولی تو عنوان خودِ آهنگ نه."""
    ft, tt = (found_title or "").lower(), (track_title or "").lower()
    out = [w for w in MATCH_BAD_WORDS
           if re.search(r"\b" + re.escape(w), ft) and not re.search(r"\b" + re.escape(w), tt)]
    if _HZ_RE.search(ft) and not _HZ_RE.search(tt):
        out.append("hz")
    return out


def score_youtube_entry(entry: dict, title: str, artist: Optional[str], duration: Optional[int],
                        tol: int = 10, allow_variants: bool = False) -> Optional[float]:
    """امتیاز یه نتیجه‌ی تختِ ytsearch (--flat-playlist) برای آهنگ اسپاتیفای/کاتالوگ؛
    None = رد. شرط‌ها: عنوان نتیجه اسم خودِ آهنگ رو داشته باشه، مدت ±tol ثانیه
    (اگه هر دو معلوم باشن)، و بدون کلمه‌های نسخه‌ی غیراصلی (مگر allow_variants)."""
    vid = entry.get("id")
    et = str(entry.get("title") or "")
    if not vid or not et:
        return None
    rx = _title_regex(title)
    if rx and not re.search(rx, et, re.I):
        return None
    bad = match_bad_words(et, title)
    if bad and not allow_variants:
        return None
    ed = entry.get("duration")
    try:
        ed = float(ed) if ed is not None else None
    except (TypeError, ValueError):
        ed = None
    score = 0.0
    if duration and ed:
        diff = abs(ed - float(duration))
        if diff > tol:
            return None
        score -= diff
    elif duration:
        score -= tol  # مدت نامعلوم: قبول ولی عقب‌تر
    ch = str(entry.get("channel") or entry.get("uploader") or "")
    ch_l, et_l = ch.lower(), et.lower()
    na = _norm(artist)
    if na and (_norm(ch) == na or _norm(ch) == na + "topic" or _norm(ch) == na + "vevo"):
        score += 50
    elif na and na in _norm(ch):
        score += 15
    if ch_l.endswith("- topic"):
        score += 20
    if entry.get("channel_is_verified"):
        score += 10
    if "official audio" in et_l:
        score += 30
    elif "official" in et_l:
        score += 15
    elif "audio" in et_l:
        score += 8
    if na and na in _norm(et):
        score += 10
    if "lyric" in et_l:
        score -= 3
    score -= 5 * len(bad)
    return score


def rank_youtube_matches(entries: list[dict], title: str, artist: Optional[str],
                         duration: Optional[int], tol: int = 10,
                         allow_variants: bool = False) -> list[dict]:
    """همه‌ی نتیجه‌های قبول‌شده از لیستِ تختِ جست‌وجوی یوتیوب، بهترین اول.
    ترتیب نتیجه‌ی یوتیوب فقط تساوی رو می‌شکنه."""
    scored = []
    for i, e in enumerate(entries or []):
        if not isinstance(e, dict):
            continue
        s = score_youtube_entry(e, title, artist, duration, tol=tol, allow_variants=allow_variants)
        if s is not None:
            scored.append((s - 0.5 * i, i, e))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [e for _, _, e in scored]


def next_youtube_candidate(ranked: list[dict], tried: set, blocked_channels: set) -> Optional[dict]:
    """نامزد بعدی از لیست رتبه‌بندی‌شده: اول یه کانال دیگه اگه آپلودِ یه کانال تو کشورِ
    IP سرور بسته بود (بقیه‌ی آپلودهای همون کانال هم معمولاً بسته‌ان)، بعد بقیه به ترتیب."""
    rest = [e for e in ranked or [] if e.get("id") not in tried]
    for e in rest:
        if _norm(e.get("channel") or e.get("uploader")) not in blocked_channels:
            return e
    return rest[0] if rest else None


def pick_youtube_match(entries: list[dict], title: str, artist: Optional[str],
                       duration: Optional[int], tol: int = 10,
                       allow_variants: bool = False) -> Optional[dict]:
    """بهترین نتیجه از لیستِ تختِ جست‌وجوی یوتیوب (بدون باز کردن تک‌تک ویدیوها)."""
    r = rank_youtube_matches(entries, title, artist, duration, tol=tol, allow_variants=allow_variants)
    return r[0] if r else None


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
