"""
دانلودر اسپاتیفای - نسخه‌ی مبتنی بر تگ‌های meta خودِ صفحه.

سه رویکرد قبلی امتحان شد:
  ۱) spotifyscraper (پکیج pip) - نگهداری‌نشده، شکننده.
  ۲) spotdl (که BlueKnight هم رو دسکتاپ استفاده می‌کنه) - نیاز به Client
     ID/Secret اختصاصی داره که از فوریه‌ی ۲۰۲۶ ساختش تو Developer Dashboard
     اسپاتیفای منوط به داشتن اکانت Premium شده؛ بدون premium، کردنشیال
     پیش‌فرض/مشترکِ spotdl هم این‌روزها به‌طور گسترده rate-limit شده و
     باعث هنگ‌کردن بی‌صدا روی «Processing query» می‌شه (باگ شناخته‌شده و
     تکرارشونده تو ایشوهای گیت‌هاب خودِ spotDL).
  ۳) همینی که الان پیاده‌سازی شده: خودِ صفحه‌ی عمومی هر ترک اسپاتیفای
     (بدون نیاز به لاگین) یه سری تگ meta رسمی و ساختاریافته داره که
     دقیقاً برای همین منظور (preview لینک تو تلگرام/توییتر/فیسبوک) گذاشته
     شده - یعنی هیچ‌وقت قرار نیست بلاک بشه، چون کل هدفش خونده‌شدن توسط
     بات‌هاست:
       <meta property="og:title" content="اسم آهنگ">
       <meta property="og:image" content="لینک کاور">
       <meta name="music:musician_description" content="اسم خواننده">
       <meta property="og:description" content="خواننده · آلبوم · Song · سال">
     این‌ها ثابت و مستنداتی‌ان (Open Graph یه استاندارد رسمیه)، پس خیلی
     پایدارترن نسبت به هر سه راه قبلی.

برای گرفتن HTML از curl_cffi استفاده می‌کنیم (که TLS fingerprint مرورگر
واقعی رو شبیه‌سازی می‌کنه، برخلاف urllib/requests معمولی که بعضی وقتا با
چالش‌های ضد-بات مواجه می‌شن). دانلود واقعیِ صدا هم مثل قبل با yt-dlp و
جست‌وجوی نام آهنگ تو یوتیوب (ytsearch1) تو worker/tasks.py انجام می‌شه.
"""
import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from loguru import logger

from utils.url_safety import UnsafeUrlError, url_host_matches, url_is_safe_to_fetch_sync

_TRACK_RE = re.compile(r"open\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?track/([A-Za-z0-9]+)")
_ALBUM_OR_PLAYLIST_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?(?:album|playlist)/([A-Za-z0-9]+)"
)
_ANY_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?(track|album|playlist)/([A-Za-z0-9]{10,40})"
)
_URI_RE = re.compile(r"spotify:(track|album|playlist):([A-Za-z0-9]{10,40})")
_SHORT_RE = re.compile(r"(?:https?://)?(?:spotify\.link|spoti\.fi|spotify\.app\.link)/\S+", re.I)
_CANON_CACHE: dict[str, str] = {}
_FETCH_TIMEOUT = 20


def _curl_get_safe(curl_requests, url: str):
    """GET با curl_cffi و ریدایرکت دستی: مقصد هر hop قبل از ارسال از نظر
    SSRF چک می‌شه (allow_redirects=True یعنی لینک کوتاه می‌تونست به
    آدرس داخلی سرور ریدایرکت بشه)."""
    from urllib.parse import urljoin

    current = url
    resp = None
    for _ in range(6):
        if not url_is_safe_to_fetch_sync(current):
            raise UnsafeUrlError(f"مقصد داخلی/خصوصی است: {current}")
        resp = curl_requests.get(current, impersonate="chrome", timeout=_FETCH_TIMEOUT, allow_redirects=False)
        if resp.status_code not in (301, 302, 303, 307, 308):
            return resp
        location = resp.headers.get("location") or resp.headers.get("Location")
        if not location:
            return resp
        current = urljoin(current, location)
    return resp


def canonical_spotify_url(url: str) -> str:
    """هر شکل لینک اسپاتیفای (intl-xx، embed، کوئری si=، spotify:track: URI،
    لینک کوتاه spotify.link / spoti.fi) رو به فرم استاندارد
    https://open.spotify.com/<type>/<id> تبدیل می‌کنه."""
    if not url:
        return url
    url = url.strip()
    if url in _CANON_CACHE:
        return _CANON_CACHE[url]
    out = url
    # فقط host واقعی اسپاتیفای canonical می‌شه؛ هاست جعلیِ شبیه open.spotify.com
    # نباید به لینک واقعی تبدیل بشه (تصادم کش/تشخیص اشتباه).
    m = (_ANY_RE.search(url) if url_host_matches(url, "open.spotify.com") else None) or _URI_RE.search(url)
    if not m and url_host_matches(url, "spotify.link", "spoti.fi", "spotify.app.link"):
        try:
            from curl_cffi import requests as curl_requests
            short = url if url.startswith("http") else "https://" + url
            r = _curl_get_safe(curl_requests, short)
            m = _ANY_RE.search(str(r.url)) or _ANY_RE.search(r.text or "") or _URI_RE.search(r.text or "")
        except Exception as e:
            logger.warning(f"باز کردن لینک کوتاه اسپاتیفای ناموفق: {e}")
    if m:
        out = f"https://open.spotify.com/{m.group(1)}/{m.group(2)}"
    _CANON_CACHE[url] = out
    return out
# برای پیدا کردن لینک تک‌تکِ ترک‌ها داخل HTML صفحه‌ی پلی‌لیست/آلبوم
_TRACK_IN_PAGE_RE = re.compile(r"open\.spotify\.com/track/([A-Za-z0-9]{15,25})")

# سقف تعداد ترک پلی‌لیست/آلبوم برداشته شد (2026-12-15، به درخواست پرهام)


def _meta_content(html: str, *, prop: Optional[str] = None, name: Optional[str] = None) -> Optional[str]:
    """مقدار content یه تگ <meta property="..."> یا <meta name="..."> رو
    مستقل از ترتیب اتریبیوت‌ها استخراج می‌کنه.

    مقدار با همون کوتیشنی که باز شده بسته می‌شه (audit 23): قبلاً
    [^"\'] عنوان‌هایی مثل Don't رو به Don می‌برید و ترک اشتباه دانلود
    می‌شد."""
    key, value = ("property", prop) if prop else ("name", name)
    quoted = r'''(?:"([^"]*)"|'([^']*)')'''
    pattern = re.compile(
        rf'<meta[^>]+{key}={quoted}[^>]+content={quoted}'
        rf'|<meta[^>]+content={quoted}[^>]+{key}={quoted}',
        re.IGNORECASE,
    )
    for m in pattern.finditer(html):
        groups = m.groups()
        # گروه‌ها: (key-dq, key-sq, content-dq, content-sq) یا برعکس
        if groups[0] is not None or groups[1] is not None:
            key_val = groups[0] if groups[0] is not None else groups[1]
            raw = groups[2] if groups[2] is not None else groups[3]
        else:
            raw = groups[4] if groups[4] is not None else groups[5]
            key_val = groups[6] if groups[6] is not None else groups[7]
        if key_val == value:
            return _unescape_html(raw) if raw else None
    return None


def _unescape_html(s: str) -> str:
    import html as _html
    return _html.unescape(s).strip()


@dataclass
class SpotifyTrack:
    title: str
    artist: Optional[str]
    album: Optional[str]
    cover_url: Optional[str]
    spotify_url: str
    # پیش‌نمایش رسمی ۳۰ ثانیه‌ای خود اسپاتیفای (mp3 آزاد روی CDN عمومی‌شون،
    # همون چیزی که تو پلیر صفحه پخش می‌شه) - به‌عنوان آخرین فال‌بک وقتی هیچ
    # منبعی برای فایل کامل جواب نداد؛ با پسوند «پیش‌نمایش» صادقانه ارسال می‌شه
    preview_url: Optional[str] = None
    duration: Optional[int] = None  # ثانیه (meta music:duration)

    @property
    def source_url(self) -> str:
        return self.spotify_url


def _hires_cover(url: Optional[str]) -> Optional[str]:
    """og:image اسپاتیفای ۳۰۰px (ab67616d00001e02)ـه؛ همون کاور ۶۴۰px با کد b273."""
    if url and "ab67616d00001e02" in url:
        return url.replace("ab67616d00001e02", "ab67616d0000b273")
    return url


def is_track_url(url: str) -> bool:
    canon = canonical_spotify_url(url)
    return url_host_matches(canon, "open.spotify.com") and bool(_TRACK_RE.search(canon))


def is_playlist_or_album(url: str) -> bool:
    canon = canonical_spotify_url(url)
    return url_host_matches(canon, "open.spotify.com") and bool(_ALBUM_OR_PLAYLIST_RE.search(canon))


def _fetch_html_sync(url: str) -> Optional[str]:
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        logger.error("curl_cffi نصب نیست - pip install curl_cffi لازمه")
        return None

    try:
        resp = _curl_get_safe(curl_requests, url)
    except Exception as e:
        logger.error(f"گرفتن صفحه‌ی اسپاتیفای {url} ناموفق بود: {e}")
        return None

    if resp.status_code != 200:
        logger.error(f"صفحه‌ی اسپاتیفای {url} کد {resp.status_code} برگردوند")
        return None
    return resp.text


async def _fetch_html(url: str) -> Optional[str]:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _fetch_html_sync, url)


# پیش‌نمایش رسمی ۳۰ ثانیه‌ای - تو JSON تعبیه‌شده‌ی صفحه هست و چون JSON اسپاتیفای
# اسلش‌ها رو escape می‌کنه (https:\/\/p.scdn.co\/...)، اول \/ رو عادی می‌کنیم
_PREVIEW_URL_RE = re.compile(r'https://p\.scdn\.co/mp3-preview/[^"\\\s]+')


def _parse_track_meta(html: str, url: str) -> Optional[SpotifyTrack]:
    title = _meta_content(html, prop="og:title")
    if not title:
        return None

    artist = _meta_content(html, name="music:musician_description")
    cover_url = _meta_content(html, prop="og:image")
    album = None

    # og:description معمولاً به فرمت «خواننده · آلبوم · Song · سال»ه؛ اگه
    # music:musician_description نبود این هم به‌عنوان فال‌بک استفاده می‌شه
    description = _meta_content(html, prop="og:description")
    if description:
        parts = [p.strip() for p in description.split("·")]
        if not artist and parts:
            artist = parts[0] or None
        if len(parts) >= 2 and parts[1] and parts[1].lower() not in ("song", "single", "ep", "album"):
            album = parts[1]

    # پیش‌نمایش رسمی (اختیاری - ممکنه صفحه نداشته باشه)
    preview_match = _PREVIEW_URL_RE.search(html.replace("\\/", "/"))
    preview_url = preview_match.group(0) if preview_match else None

    duration = None
    try:
        duration = int(_meta_content(html, name="music:duration") or 0) or None
    except ValueError:
        duration = None

    return SpotifyTrack(
        title=title, artist=artist, album=album, cover_url=_hires_cover(cover_url), spotify_url=url,
        preview_url=preview_url, duration=duration,
    )


def _fetch_embed_sync(track_id: str, url: str) -> Optional[SpotifyTrack]:
    """فال‌بک: صفحه‌ی embed + oEmbed رسمی اسپاتیفای (وقتی صفحه‌ی اصلی از IP
    دیتاسنتر بلاک می‌شه یا تگ‌های meta نداره)."""
    import json as _json
    try:
        from curl_cffi import requests as curl_requests
    except ImportError:
        return None
    title = artist = cover_url = preview_url = duration = None
    try:
        r = _curl_get_safe(
            curl_requests,
            f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{track_id}",
        )
        if r.status_code == 200:
            d = r.json()
            title = (d.get("title") or "").strip() or None
            cover_url = d.get("thumbnail_url")
    except Exception as e:
        logger.warning(f"oEmbed اسپاتیفای ناموفق: {e}")
    try:
        r = _curl_get_safe(curl_requests, f"https://open.spotify.com/embed/track/{track_id}")
        if r.status_code == 200:
            html = r.text
            # اول داده‌ی ساختاریافته‌ی embed: عنوان/خواننده بدون بریده‌شدن
            # روی آپاستروف/کوتیشن (audit 23)
            entity = _track_entity_from_embed_html(html, track_id)
            if entity:
                title = title or entity.get("title")
                artist = artist or entity.get("artist")
            m = re.search(r'"artists":(\[[^\]]*\])', html)
            if m:
                try:
                    names = [
                        a.get("name") for a in _json.loads(m.group(1))
                        if isinstance(a, dict) and a.get("name")
                    ]
                    artist = artist or (", ".join(names) or None)
                except Exception:
                    pass
            if not title:
                mt = re.search(r'"name":"([^"]+)","uri":"spotify:track:', html)
                if mt:
                    title = mt.group(1)
            pm = _PREVIEW_URL_RE.search(html.replace("\\/", "/"))
            preview_url = pm.group(0) if pm else None
            dm = re.search(r'"duration":(\d{4,8})', html)
            duration = int(dm.group(1)) // 1000 if dm else None
    except Exception as e:
        logger.warning(f"embed اسپاتیفای ناموفق: {e}")
    if not title:
        return None
    return SpotifyTrack(
        title=title, artist=artist, album=None, cover_url=_hires_cover(cover_url),
        spotify_url=url, preview_url=preview_url, duration=duration or None,
    )


async def fetch_spotify_track(url: str) -> Optional[SpotifyTrack]:
    loop0 = asyncio.get_event_loop()
    url = await loop0.run_in_executor(None, canonical_spotify_url, url)
    m = _TRACK_RE.search(url) if url_host_matches(url, "open.spotify.com") else None
    if not m:
        return None
    html = await _fetch_html(url)
    track = _parse_track_meta(html, url) if html else None
    # embed مدت ترک رو هم داره (صفحه‌ی اصلی معمولاً نه) - برای فیلتر مدت
    # جست‌وجوی یوتیوب لازمه تا نسخه‌ی ۱۲ دقیقه‌ای/تیزر انتخاب نشه
    if not track or not track.artist or not track.duration:
        loop = asyncio.get_event_loop()
        fb = await loop.run_in_executor(None, _fetch_embed_sync, m.group(1), url)
        if fb:
            if track:
                track.artist = track.artist or fb.artist
                track.preview_url = track.preview_url or fb.preview_url
                track.cover_url = track.cover_url or fb.cover_url
                track.duration = track.duration or fb.duration
            else:
                track = fb
    if not track:
        logger.error(f"گرفتن اطلاعات ترک اسپاتیفای {url} ناموفق بود (صفحه و embed)")
    return track


def _extract_next_data(html: str):
    """JSON تعبیه‌شده‌ی __NEXT_DATA__ صفحه‌ی embed اسپاتیفای (یا None)."""
    import json as _json

    m = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        html or "", re.DOTALL | re.IGNORECASE,
    )
    if not m:
        return None
    try:
        return _json.loads(m.group(1))
    except Exception:
        return None


def _track_entity_from_embed_html(html: str, track_id: str) -> Optional[dict]:
    """عنوان/خواننده‌ی ترک تکی از __NEXT_DATA__ embed (dict با uri همین ترک)."""
    data = _extract_next_data(html)
    if data is None:
        return None
    wanted = f"spotify:track:{track_id}"
    stack = [data]
    seen_ids = set()
    while stack:
        node = stack.pop()
        if id(node) in seen_ids:
            continue
        seen_ids.add(id(node))
        if isinstance(node, dict):
            if node.get("uri") == wanted and (node.get("name") or node.get("title")):
                artists = node.get("artists")
                names = [
                    a.get("name") for a in artists
                    if isinstance(a, dict) and a.get("name")
                ] if isinstance(artists, list) else []
                return {
                    "title": node.get("name") or node.get("title"),
                    "artist": ", ".join(names) or None,
                }
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return None


def _find_track_list(node, depth: int = 0):
    """اولین لیست trackList ساختاریافته تو JSON تعبیه‌شده رو پیدا می‌کنه."""
    if depth > 12:
        return None
    if isinstance(node, dict):
        track_list = node.get("trackList")
        if isinstance(track_list, list) and track_list:
            return track_list
        for value in node.values():
            found = _find_track_list(value, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_track_list(value, depth + 1)
            if found:
                return found
    return None


def _track_ids_from_embed_html(html: str) -> list[str]:
    """شناسه‌ی ترک‌ها از داده‌ی ساختاریافته‌ی embed (trackList)، با حفظ
    ترتیب و حذف تکراری. برخلاف جمع‌کردن همه‌ی لینک‌های ترک از صفحه‌ی
    اصلی، ترک‌های پیشنهادی/مرتبط قاطی لیست نمی‌شن (audit 23)."""
    data = _extract_next_data(html)
    track_list = _find_track_list(data) if data is not None else None
    if not track_list:
        return []
    seen: dict[str, None] = {}
    for item in track_list:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or ""
        m = re.search(r"spotify:track:([A-Za-z0-9]+)", uri) or _TRACK_RE.search(uri)
        track_id = m.group(1) if m else item.get("id")
        if track_id and re.fullmatch(r"[A-Za-z0-9]+", str(track_id)):
            seen.setdefault(str(track_id), None)
    return list(seen.keys())


async def fetch_spotify_playlist_tracks(url: str) -> list[str]:
    """لیست URLهای تک‌تکِ ترک‌های یه پلی‌لیست/آلبوم اسپاتیفای رو استخراج
    می‌کنه. هر URL بعداً از همون مسیر تک‌آهنگِ دانلود رد می‌شه.

    ترتیب منابع (audit 23): اول داده‌ی ساختاریافته‌ی صفحه‌ی embed
    (trackList واقعی پلی‌لیست با ترتیب درست)؛ صفحه‌ی اصلی آخرین راهه چون
    همه‌ی لینک‌های ترک صفحه (از جمله پیشنهادها) رو جمع می‌کنه و
    پلی‌لیست‌های lazy-load رو بی‌صدا ناقص می‌ده."""
    loop = asyncio.get_event_loop()
    url = await loop.run_in_executor(None, canonical_spotify_url, url)
    seen: dict[str, None] = {}

    m = _ALBUM_OR_PLAYLIST_RE.search(url)
    kind = "album" if "/album/" in url else "playlist"
    ehtml = None
    if m:
        ehtml = await _fetch_html(f"https://open.spotify.com/embed/{kind}/{m.group(1)}")
    if ehtml:
        for track_id in _track_ids_from_embed_html(ehtml):
            seen.setdefault(f"https://open.spotify.com/track/{track_id}", None)
    if not seen and ehtml:
        # embed اومد ولی trackList ساختاریافته نداشت: URIهای ترک همون صفحه
        for track_id in re.findall(r"spotify:track:([A-Za-z0-9]{22})", ehtml):
            seen.setdefault(f"https://open.spotify.com/track/{track_id}", None)
    if not seen:
        html = await _fetch_html(url)
        if html:
            for track_id in _TRACK_IN_PAGE_RE.findall(html):
                seen.setdefault(f"https://open.spotify.com/track/{track_id}", None)

    urls = list(seen.keys())
    if not urls:
        logger.error(
            f"هیچ ترکی از HTML صفحه‌ی پلی‌لیست/آلبوم {url} استخراج نشد - ممکنه "
            f"لیست ترک‌ها لِیزی‌لود بشه و تو HTML اولیه نباشه"
        )
    return urls


def build_search_query(track: SpotifyTrack) -> str:
    if track.artist:
        return f"{track.artist} {track.title}"
    return track.title


async def tag_audio_file(path: Path, track: SpotifyTrack) -> None:
    """چون دانلود صدا از یوتیوب انجام می‌شه (نه از خودِ اسپاتیفای)، تگ ID3
    فایل نهایی رو با متادیتای واقعیِ اسپاتیفای (نه عنوان خامِ ویدیوی
    یوتیوب) جایگزین می‌کنیم."""
    from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1, TALB

    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()

    if track.title:
        tags.setall("TIT2", [TIT2(encoding=3, text=track.title)])
    if track.artist:
        tags.setall("TPE1", [TPE1(encoding=3, text=track.artist)])
    if track.album:
        tags.setall("TALB", [TALB(encoding=3, text=track.album)])

    tags.save(path, v2_version=3)
