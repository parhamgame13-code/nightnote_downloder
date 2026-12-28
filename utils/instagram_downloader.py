"""
دانلود مستقیم عکس/کاروسل و موزیک پس‌زمینه از اینستاگرام، بدون yt-dlp.

چرا این ماژول لازم بود؟ yt-dlp روی اینستاگرام فقط ویدیو/ریلز رو پشتیبانی
می‌کنه. برای پستی که فقط عکس (یا عکس/کاروسل + موزیک پس‌زمینه) باشه، اکسترکتورش
اصلاً فرمتی برنمی‌گردونه و با خطای "No video formats found!" fail می‌کنه -
این یه محدودیت شناخته‌شده‌ی خودِ yt-dlp روی اینستاگرامه (نگاه کن به ایشوهای
GitHub خودشون)، نه چیزی که با تنظیمات ما درست بشه.

این ماژول به‌جاش مستقیم از همون API داخلیِ اپ موبایل اینستاگرام استفاده
می‌کنه (با هدر X-IG-App-ID که تو باندل جاوااسکریپت وب‌کلاینت instagram.com هم
عمومی و قابل مشاهده‌ست) - برای پست‌های عمومی نیازی به لاگین نیست. اگه این
مسیر جواب نداد (مثلاً پست محدودشده)، صفحه‌ی embed عمومیِ پست
(/p/<code>/embed/captioned/) رو می‌خونیم که JSON کامل پست - از جمله همه‌ی
آیتم‌های کاروسل با display_url تمام‌قد - توش هست و بدون لاگین هم جواب
می‌ده. آخرین fallback هم og:image/og:video خودِ صفحه‌ست (فقط تک‌آیتم و
برای عکسِ عمودی، کراپ مربعی - برای همین آخرین راهه، نه دومین).
"""
import json
import re
import html as html_module
import http.cookiejar
from dataclasses import dataclass, field
from typing import Optional

import httpx

from utils import ig_pool
from utils.cookies_file import ytdlp_cookie_args
from utils.url_safety import safe_request_hooks, url_host_matches
from loguru import logger

# App ID عمومیِ وب‌کلاینت instagram.com - مخصوص یه اکانت یا secret نیست
APP_ID = "936619743392459"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _safe_hooks() -> dict:
    # هر hop ریدایرکت از نظر SSRF چک می‌شه و هدرهای احراز هویت اینستاگرام
    # (کوکی سشن، X-CSRFToken) فقط به خودِ instagram.com می‌رن، نه هر هاستی
    # که ریدایرکت بهش برسه.
    return safe_request_hooks(
        sensitive_headers=("x-csrftoken", "x-ig-app-id", "cookie", "authorization"),
        sensitive_domains=("instagram.com",),
    )


@dataclass
class InstagramMediaItem:
    type: str  # "photo" یا "video"
    url: str


@dataclass
class InstagramPost:
    items: list = field(default_factory=list)
    caption: Optional[str] = None
    music_title: Optional[str] = None
    music_url: Optional[str] = None


def extract_shortcode(url: str) -> Optional[str]:
    if not url_host_matches(url, "instagram.com"):
        return None
    m = re.search(r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def shortcode_to_media_id(shortcode: str) -> Optional[int]:
    """کد کوتاه پست (مثلاً 'Da7TGN1jAvR') معادل base64 با الفبای مخصوص
    اینستاگرامِ شناسه‌ی عددی مدیاست - همون روشی که ابزارهای دانلودر
    اینستاگرام (instaloader و مشابه) هم استفاده می‌کنن."""
    try:
        media_id = 0
        for ch in shortcode:
            media_id = media_id * 64 + _SHORTCODE_ALPHABET.index(ch)
        return media_id
    except ValueError:
        return None


async def check_cookie_health(cookie_file: Optional[str]) -> tuple[bool, str]:
    """
    برخلاف چک سن فایل (که فرض می‌کرد کوکی تازه = سالم - فرض غلطی که عملاً
    رد شد، چون یه کوکی ۲روزه هم می‌تونه بمیره)، این تابع واقعاً با کوکی به
    اینستاگرام درخواست می‌زنه و می‌بینه سشن هنوز معتبره یا نه. اندپوینت
    accounts/current_user فقط وقتی سشن سالمه ۲۰۰ با اطلاعات یوزر برمی‌گردونه؛
    وگرنه ۴۰۰/۴۰۱ یا logged_out=true می‌ده - همون علامتی که باعث fail شدن
    دانلودهای واقعی هم می‌شه، منتها اینجا بدون این‌که منتظر شکایت کاربر بمونیم.

    خروجی: (سالمه؟, توضیح کوتاه فارسی)
    """
    if not cookie_file:
        return True, "کوکی تنظیم نشده (اختیاریه)"
    cookies = _load_cookies(cookie_file)
    if not cookies:
        return False, "فایل کوکی پیدا/خونده نشد"
    present_names = set(cookies.keys()) if hasattr(cookies, "keys") else set()
    has_sessionid = "sessionid" in present_names
    has_csrf = "csrftoken" in present_names
    headers = {
        "User-Agent": USER_AGENT,
        "X-IG-App-ID": APP_ID,
        "Accept": "*/*",
        # بدون این‌ها www به‌جای JSON شل HTML برمی‌گردونه (چک سلامت الکی fail می‌شد)
        "X-Requested-With": "XMLHttpRequest",
        "X-ASBD-ID": "129477",
        "Referer": "https://www.instagram.com/",
        **_auth_headers(cookies),
    }
    try:
        async with httpx.AsyncClient(
            headers=headers, cookies=cookies, timeout=15.0, follow_redirects=True, event_hooks=_safe_hooks()
        ) as client:
            # i.instagram.com (API موبایل) از IP دیتاسنتر ۴۰۳ می‌ده حتی با سشن
            # سالم - 2026-12-25 روی Yotta ثابت شد: i=403 ولی www=200 با همون
            # کوکی. چک سلامت باید روی همون هاستی باشه که دانلود واقعی ازش می‌ره.
            resp = await client.get("https://www.instagram.com/api/v1/accounts/current_user/?edit=true")
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if data.get("user"):
                        return True, "سشن معتبره"
                except Exception:
                    pass
                body_snippet = resp.text[:300] if resp.text else ""
                logger.warning(
                    f"🍪 چک سلامت کوکی: پاسخ ۲۰۰ ولی بدون کلید user - "
                    f"sessionid={'دارد' if has_sessionid else 'ندارد'}, "
                    f"csrftoken={'دارد' if has_csrf else 'ندارد'}, بدنه: {body_snippet!r}"
                )
                return False, "پاسخ ۲۰۰ ولی فرمت غیرمنتظره - احتمال logged_out"
            body_snippet = resp.text[:200] if resp.text else ""
            if "checkpoint_required" in body_snippet:
                return False, "checkpoint_required - نیاز به تایید امنیتی/لاگین مجدد از مرورگر"
            if "login_required" in body_snippet or resp.status_code in (400, 401):
                return False, f"کوکی نامعتبره (کد {resp.status_code}) - نیاز به export دوباره"
            return False, f"کد غیرمنتظره {resp.status_code}"
    except Exception as e:
        return False, f"خطا در چک کردن سشن: {e}"


def _load_cookies(cookie_file: Optional[str]) -> Optional[httpx.Cookies]:
    if not cookie_file:
        return None
    try:
        jar = http.cookiejar.MozillaCookieJar()
        jar.load(cookie_file, ignore_discard=True, ignore_expires=True)
        cookies = httpx.Cookies()
        for c in jar:
            cookies.set(c.name, c.value, domain=c.domain, path=c.path)
        return cookies
    except Exception as e:
        logger.warning(f"خواندن کوکی اینستاگرام ناموفق بود: {e}")
        return None


def _auth_headers(cookies: Optional[httpx.Cookies]) -> dict:
    """
    خیلی از endpointهای private API اینستاگرام (از جمله accounts/current_user
    و media/<id>/info که همین‌جا استفاده می‌شن) علاوه بر کوکی، انتظار یه هدر
    X-CSRFToken دارن که مقدارش باید دقیقاً برابر کوکی csrftoken باشه؛ بدون این
    هدر، حتی با کوکی کاملاً معتبر و تازه هم ممکنه اینستاگرام رفتار "انگار
    لاگین نیستی" نشون بده (۲۰۰ ولی بدون داده‌ی واقعی یوزر/مدیا) - این باگ
    قبلاً اینجا بود و باعث می‌شد چک سلامت کوکی همیشه false بده حتی با کوکی تازه.
    """
    headers = {}
    if cookies:
        token = cookies.get("csrftoken")
        if token:
            headers["X-CSRFToken"] = token
    return headers


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value) -> list:
    return value if isinstance(value, list) else []


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _largest(candidates) -> Optional[str]:
    """پارس دفاعی (audit 24): کاندیدای غیر-dict یا ابعاد رشته‌ای کرش نده."""
    usable = [
        c for c in _as_list(candidates)
        if isinstance(c, dict) and isinstance(c.get("url"), str) and c["url"]
    ]
    if not usable:
        return None
    # پاسخ GraphQL جدید (xig_polaris_media) عرض/ارتفاع نداره؛ اون‌وقت نوع کمتر
    # (101 = بالاترین کیفیت، 102/103 = پایین‌تر) ملاکه
    best = max(usable, key=lambda c: (_num(c.get("width")) * _num(c.get("height")), -_num(c.get("type"))))
    return best["url"]


def _extract_music(item: dict):
    clips = _as_dict(_as_dict(item).get("clips_metadata"))
    for key in ("music_info", "original_sound_info"):
        info = _as_dict(clips.get(key))
        if not info:
            continue
        asset = _as_dict(info.get("music_asset_info"))
        url = asset.get("progressive_download_url") or info.get("progressive_download_url")
        title = asset.get("title") or info.get("original_audio_title") or asset.get("display_artist")
        if isinstance(url, str) and url:
            return (title if isinstance(title, str) else None), url
    return None, None


def _parse_media_item(item) -> Optional[InstagramMediaItem]:
    item = _as_dict(item)
    if not item:
        return None
    url = _largest(item.get("video_versions"))
    if url:
        return InstagramMediaItem(type="video", url=url)
    images = _as_dict(item.get("image_versions2")).get("candidates")
    url = _largest(images)
    if url:
        return InstagramMediaItem(type="photo", url=url)
    return None


async def _fetch_via_api(media_id: int, cookie_file: Optional[str], proxy: Optional[str] = None,
                         state: Optional["_LayerState"] = None) -> Optional[dict]:
    cookies = _load_cookies(cookie_file)
    headers = {
        "User-Agent": USER_AGENT,
        "X-IG-App-ID": APP_ID,
        "Accept": "*/*",
        "X-Requested-With": "XMLHttpRequest",
        "X-ASBD-ID": "129477",
        "Referer": "https://www.instagram.com/",
        **_auth_headers(cookies),
    }
    # قبلاً i.instagram.com بود - این ساب‌دامین API موبایل دیگه برای درخواست‌های
    # بیرونی جواب نمی‌ده و یه صفحه‌ی وب ۴۰۴ معمولی برمی‌گردونه (نه خطای JSON).
    # همون endpoint زیر دامنه‌ی www هنوز کار می‌کنه - این دقیقاً همون مسیریه که
    # خودِ yt-dlp هم برای گرفتن JSON metadata ازش استفاده می‌کنه و موفقه.
    url = f"https://www.instagram.com/api/v1/media/{media_id}/info/"
    client_kwargs = {"proxy": proxy} if proxy else {}
    async with httpx.AsyncClient(
        headers=headers, cookies=cookies, timeout=20.0, follow_redirects=True, event_hooks=_safe_hooks(),
        **client_kwargs,
    ) as client:
        resp = await client.get(url)
        if resp.status_code != 200:
            if state is not None:
                state.note(resp.status_code, resp.text[:300] if resp.text else "")
            # قبلاً اینجا فقط None برمی‌گشت و هیچ اثری تو لاگ نمی‌ذاشت - وقتی
            # هم yt-dlp و هم این API فیل می‌شدن، هیچ سرنخی نداشتیم که این
            # مسیر چرا رد شده (کوکی منقضی؟ چالش امنیتی؟ ریت‌لیمیت؟). حالا
            # کد وضعیت + تیکه‌ای از بدنه‌ی پاسخ رو لاگ می‌کنیم.
            body_snippet = resp.text[:300] if resp.text else ""
            reason = ""
            if "checkpoint_required" in body_snippet:
                reason = " (checkpoint_required - اکانت کوکی نیاز به تایید امنیتی/لاگین مجدد داره)"
            elif "login_required" in body_snippet:
                reason = " (login_required - کوکی منقضی شده یا نامعتبره)"
            elif resp.status_code == 429:
                reason = " (ریت‌لیمیت - درخواست زیاد از این IP/اکانت)"
            logger.warning(
                f"API داخلی اینستاگرام برای media_id={media_id} با کد {resp.status_code} "
                f"رد شد{reason}. بدنه: {body_snippet!r}"
            )
            return None
        try:
            return resp.json()
        except Exception as e:
            # قبلاً اینجا هم فقط None برمی‌گشت بدون هیچ لاگی - یعنی حالت
            # "status 200 ولی بدنه JSON معتبر نیست" (مثلاً صفحه‌ی چالش/کانسنت)
            # کاملاً بی‌صدا از دید ما قایم می‌شد. الان بدنه رو لاگ می‌کنیم.
            body_snippet = resp.text[:300] if resp.text else ""
            checkpoint_hint = ""
            if "update_risky_contactpoint" in str(resp.url) or "update_risky_contactpoint" in body_snippet:
                checkpoint_hint = (
                    " (ریدایرکت به accounts/update_risky_contactpoint - یعنی این کوکی/سشن "
                    "به‌عنوان مشکوک پرچم‌گذاری شده، معمولاً به‌خاطر IP سرور/دیتاسنتر؛ "
                    "این کوکی برای همین موقتاً بی‌فایده‌ست تا از مرورگر واقعی دوباره لاگین بشه)"
                )
            logger.warning(
                f"API داخلی اینستاگرام برای media_id={media_id}: پاسخ ۲۰۰ ولی "
                f"JSON معتبر نیست ({e}){checkpoint_hint}. بدنه: {body_snippet!r}"
            )
            return None


def _extract_og_description_caption(html_text: str) -> Optional[str]:
    """کپشنِ پست رو از og:description استخراج می‌کنه - مسیر HTML fallback قبلاً
    اصلاً این تگ رو نمی‌خوند و کپشن همیشه گم می‌شد، حتی وقتی خودِ عکس/ویدیو
    درست پیدا می‌شد.

    فرمت og:description اینستاگرام همیشه به یه شکل نیست - بعضی‌وقتا
    '... on Instagram: "متن"'ه، بعضی‌وقتا (خصوصاً وقتی پست تاریخ داشته
    باشه) '... on August 18, 2026: "متن"'ه. قبلاً فقط حالت اول رو تشخیص
    می‌داد و تو حالت دوم کل متن خام (شامل تعداد لایک/کامنت) رو به‌جای کپشن
    برمی‌گردوند. الان به‌جای گشتن دنبال کلمه‌ی «Instagram»، مستقیم دنبال
    آخرین جفت گیومهٔ متن (که همیشه دور کپشن واقعی هست، صرف‌نظر از چیزی که
    قبلش میاد) می‌گردیم - این با هر دو فرمت کار می‌کنه."""
    desc_match = re.search(r'<meta property="og:description" content="([^"]*)"', html_text)
    if not desc_match:
        return None
    raw = html_module.unescape(desc_match.group(1)).strip()
    if not raw:
        return None
    quoted_match = re.search(r':\s*[“"]([^”"]*)[”"]\.?\s*$', raw, re.DOTALL)
    if quoted_match:
        caption = quoted_match.group(1).strip()
        return caption or None
    return raw


def parse_story_url(url: str) -> Optional[tuple[str, str]]:
    """(username, media_pk) از لینک استوری؛ وگرنه None."""
    if not url_host_matches(url or "", "instagram.com"):
        return None
    m = re.search(r"instagram\.com/stories/([^/?#]+)/(\d+)", url or "")
    return (m.group(1), m.group(2)) if m else None


async def _fetch_story_via_api(url: str, cookie_file: Optional[str]) -> Optional[InstagramPost]:
    """استوری فقط با لاگین میاد و yt-dlp از IP دیتاسنتر حتی با کوکی سالم هم
    «You need to log in» می‌ده (2026-12-25 روی Yotta). مسیر مستقیم:
    username → uid (web_profile_info) → feed/reels_media با کوکی، آیتم با
    همون pk. اگه pk پیدا نشد ولی استوری فعالی هست، نزدیک‌ترین آیتم رو نمی‌گیریم
    (ممکنه استوری دیگه‌ای باشه) - فقط تطابق دقیق."""
    parsed = parse_story_url(url)
    if not parsed or not cookie_file:
        return None
    username, pk = parsed
    cookies = _load_cookies(cookie_file)
    if not cookies:
        return None
    headers = {
        "User-Agent": USER_AGENT,
        "X-IG-App-ID": APP_ID,
        "Accept": "*/*",
        "X-Requested-With": "XMLHttpRequest",
        "X-ASBD-ID": "129477",
        "Referer": "https://www.instagram.com/",
        **_auth_headers(cookies),
    }
    async with httpx.AsyncClient(
        headers=headers, cookies=cookies, timeout=20.0, follow_redirects=True, event_hooks=_safe_hooks()
    ) as client:
        resp = await client.get(
            "https://www.instagram.com/api/v1/users/web_profile_info/",
            params={"username": username},
        )
        if resp.status_code != 200:
            logger.warning(f"استوری اینستاگرام: web_profile_info برای {username} کد {resp.status_code}")
            return None
        try:
            uid = _as_dict(_as_dict(resp.json()).get("data")).get("user", {}).get("id")
        except Exception:
            uid = None
        if not uid:
            return None
        resp = await client.get(
            "https://www.instagram.com/api/v1/feed/reels_media/",
            params={"reel_ids": str(uid)},
        )
        if resp.status_code != 200:
            logger.warning(f"استوری اینستاگرام: reels_media کد {resp.status_code}")
            return None
        try:
            data = resp.json()
        except Exception:
            return None
    for reel in _as_list(_as_dict(data).get("reels_media")):
        for item in _as_list(_as_dict(reel).get("items")):
            if str(_as_dict(item).get("pk")) == pk:
                return _parse_api_data({"items": [item]})
    logger.warning(f"استوری اینستاگرام: آیتم {pk} تو استوری‌های فعال {username} نبود (منقضی/حذف؟)")
    return None


async def _fetch_story_via_gallery_dl(url: str, cookie_file: Optional[str]) -> Optional[InstagramPost]:
    """استوری با gallery-dl + کوکی.

    2026-12-25 روی Yotta ثابت شد: yt-dlp و API مستقیم (web_profile_info /
    current_user) از IP دیتاسنتر حتی با کوکی تازه هم سشن رو قبول نمی‌کنن
    (302 به خانه / not-logged-in)، ولی gallery-dl با همون کوکی استوری‌های
    فعال رو می‌گیره. فقط تطابق دقیق media_id با pk لینک؛ نزدیک‌ترین آیتم
    رو نمی‌گیریم.
    """
    parsed = parse_story_url(url)
    if not parsed or not cookie_file:
        return None
    username, pk = parsed
    import asyncio as _asyncio
    import json as _json
    import shutil as _shutil
    import sys as _sys

    exe = _shutil.which("gallery-dl")
    base = [exe] if exe else [_sys.executable, "-m", "gallery_dl"]
    target = f"https://www.instagram.com/stories/{username}/"

    async def _run(args):
        proc = await _asyncio.create_subprocess_exec(
            *base, *ytdlp_cookie_args(cookie_file), *args, target,
            stdout=_asyncio.subprocess.PIPE, stderr=_asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await _asyncio.wait_for(proc.communicate(), timeout=60)
        except Exception:
            proc.kill()
            return None
        return out.decode("utf-8", "replace") if proc.returncode == 0 else None

    meta_raw = await _run(["-j"])
    if not meta_raw:
        return None
    try:
        entries = _json.loads(meta_raw)
    except Exception:
        return None
    media = [e for e in entries if isinstance(e, list) and len(e) > 2 and e[0] == 3]
    idx = next((i for i, e in enumerate(media)
                if str(_as_dict(e[2]).get("media_id")) == pk), None)
    if idx is None:
        logger.warning(f"استوری اینستاگرام (gallery-dl): آیتم {pk} تو استوری‌های فعال {username} نبود")
        return None
    urls_raw = await _run(["-g"])
    if not urls_raw:
        return None
    urls = [line.strip().lstrip("| ").strip() for line in urls_raw.splitlines()
            if line.strip().lstrip("| ").strip().startswith("http")]
    if idx >= len(urls):
        return None
    ext = str(_as_dict(media[idx][2]).get("extension") or "").lower()
    kind = "video" if ext in ("mp4", "mov", "webm") else "photo"
    return InstagramPost(items=[InstagramMediaItem(type=kind, url=urls[idx])])


async def _fetch_via_html_fallback(url: str, cookie_file: Optional[str] = None) -> Optional[InstagramPost]:
    """وقتی API داخلی جواب نده (مثلاً پست محدودشده)، از og:image/og:video خودِ
    صفحه استفاده می‌کنیم. این فقط تک‌آیتم رو می‌گیره (نه کاروسل، نه موزیک).

    بدون کوکی، اینستاگرام به بازدیدکننده‌ی لاگین‌نکرده اغلب صفحه‌ی login-wall
    نشون می‌ده که og:image/og:video نداره - برای همین کوکی رو هم می‌فرستیم تا
    همون صفحه‌ی واقعی پست رندر بشه."""
    cookies = _load_cookies(cookie_file)
    # اینستاگرام og:image/og:video رو فقط برای User-Agentهای شناخته‌شده‌ی
    # کرالر (فیسبوک/توییتر/...) سمت سرور رندر می‌کنه؛ به مرورگر عادی یه
    # شل خامِ React بدون og:tag می‌ده (چون رندرش سمت کلاینت انجام می‌شه).
    # برای همین این‌جا User-Agent بات استفاده می‌کنیم، نه USER_AGENT معمولی.
    headers = {"User-Agent": "facebookexternalhit/1.1", **_auth_headers(cookies)}
    async with httpx.AsyncClient(
        headers=headers, cookies=cookies, timeout=20.0, follow_redirects=True, event_hooks=_safe_hooks()
    ) as client:
        resp = await client.get(url)
        if resp.status_code != 200:
            logger.warning(
                f"HTML fallback اینستاگرام برای {url} با کد {resp.status_code} رد شد."
            )
            return None
        html_text = resp.text

    video_match = re.search(r'<meta property="og:video" content="([^"]+)"', html_text)
    caption = _extract_og_description_caption(html_text)
    if video_match:
        return InstagramPost(
            items=[InstagramMediaItem(type="video", url=html_module.unescape(video_match.group(1)))],
            caption=caption,
        )

    image_match = re.search(r'<meta property="og:image" content="([^"]+)"', html_text)
    if image_match:
        return InstagramPost(
            items=[InstagramMediaItem(type="photo", url=html_module.unescape(image_match.group(1)))],
            caption=caption,
        )

    # نه og:video نه og:image پیدا شد - احتمالاً login-wall یا صفحه‌ی چالش.
    # قبلاً اینجا هم بی‌صدا None برمی‌گشت؛ حالا لاگ می‌کنیم تا بفهمیم واقعاً
    # چه صفحه‌ای گرفتیم (کوکی بازم کافی نبوده؟ پست واقعاً حذف/private شده؟)
    logger.warning(
        f"HTML fallback اینستاگرام برای {url}: نه og:video نه og:image پیدا شد. "
        f"شروع صفحه: {html_text[:300]!r}"
    )
    return None


def _parse_embed_node(node) -> Optional[InstagramMediaItem]:
    node = _as_dict(node)
    if node.get("is_video") and isinstance(node.get("video_url"), str):
        return InstagramMediaItem(type="video", url=node["video_url"])
    resources = [
        r for r in _as_list(node.get("display_resources"))
        if isinstance(r, dict) and isinstance(r.get("src"), str) and r["src"]
    ]
    if resources:
        best = max(
            resources,
            key=lambda r: _num(r.get("config_width")) * _num(r.get("config_height")),
        )
        return InstagramMediaItem(type="photo", url=best["src"])
    if isinstance(node.get("display_url"), str) and node["display_url"]:
        return InstagramMediaItem(type="photo", url=node["display_url"])
    return None


def _parse_embed_html(html_text: str, shortcode: Optional[str] = None) -> Optional[InstagramPost]:
    """JSON کامل پست رو از صفحه‌ی embed درمیاره.

    صفحه‌ی embed یه contextJSON داره که توش gql_data.shortcode_media هست؛
    برای کاروسل (GraphSidecar) همه‌ی آیتم‌ها زیر edge_sidecar_to_children
    با display_url تمام‌قد میان - برخلاف og:image که فقط عکس اول و اون هم
    کراپ مربعیه (همون چیزی که باعث می‌شد پست ۱۰ عکسیِ عمودی، یه عکس بریده
    تحویل بده)."""
    match = re.search(r'"contextJSON":"((?:\\.|[^"\\])*)"', html_text)
    if not match:
        return None
    try:
        data = json.loads(json.loads(f'"{match.group(1)}"'))
        media = _as_dict(_as_dict(data).get("gql_data")).get("shortcode_media")
        media = _as_dict(media)
    except Exception as e:
        logger.warning(f"پارس contextJSON صفحه‌ی embed اینستاگرام ناموفق بود: {e}")
        return None
    if not media:
        return None
    if shortcode and media.get("shortcode") not in (None, shortcode):
        logger.warning("صفحه‌ی embed اینستاگرام پست دیگه‌ای برگردوند، ردش می‌کنیم")
        return None

    caption = None
    caption_edges = _as_list(_as_dict(media.get("edge_media_to_caption")).get("edges"))
    if caption_edges:
        text = _as_dict(_as_dict(caption_edges[0]).get("node")).get("text")
        caption = text.strip() if isinstance(text, str) and text.strip() else None

    sidecar_edges = _as_list(_as_dict(media.get("edge_sidecar_to_children")).get("edges"))
    nodes = [_as_dict(_as_dict(edge).get("node")) for edge in sidecar_edges] or [media]
    items = [item for item in (_parse_embed_node(node) for node in nodes) if item]
    if not items:
        return None
    return InstagramPost(items=items, caption=caption)


async def _fetch_via_embed(url: str, cookie_file: Optional[str] = None) -> Optional[InstagramPost]:
    """صفحه‌ی embed عمومی پست؛ برای پست‌های عمومی بدون لاگین کار می‌کنه،
    حتی وقتی API داخلی از IP سرور 401 require_login می‌ده."""
    shortcode = extract_shortcode(url)
    if not shortcode:
        return None
    kind_match = re.search(r"instagram\.com/(?:[^/]+/)?(p|reel|reels|tv)/", url)
    kind = kind_match.group(1) if kind_match else "p"
    embed_url = f"https://www.instagram.com/{kind}/{shortcode}/embed/captioned/"
    cookies = _load_cookies(cookie_file)
    headers = {"User-Agent": USER_AGENT, **_auth_headers(cookies)}
    async with httpx.AsyncClient(
        headers=headers, cookies=cookies, timeout=20.0, follow_redirects=True, event_hooks=_safe_hooks()
    ) as client:
        resp = await client.get(embed_url)
        if resp.status_code != 200:
            logger.warning(
                f"صفحه‌ی embed اینستاگرام برای {shortcode} با کد {resp.status_code} رد شد."
            )
            return None
        result = _parse_embed_html(resp.text, shortcode)
        if not result:
            logger.warning(
                f"صفحه‌ی embed اینستاگرام برای {shortcode} مدیایی نداد "
                f"(شروع صفحه: {resp.text[:200]!r})"
            )
        return result


# ---------------------------------------------------------------- لایه‌های جدید (۲۰۲۶-۱۲)
# از IP دیتاسنتر، API داخلی (media/info) زیاد 401 «Please wait a few minutes» می‌ده و صفحه‌ی
# embed هم دیگه JSON نداره (رندر سمت کلاینت). لایه‌های زیر به ترتیب امتحان می‌شن و
# پیش‌نمایش کوچیک (کاور/فریم اول ویدیو) هیچ‌وقت «موفق» حساب نمی‌شه.

_RATE_LIMIT_MARKERS = ("Please wait a few minutes", "rate limit", "Too Many Requests")
_POLARIS_DOC_ID = "27130156389949648"   # PolarisLoggedOutDesktopWWWPostRootContentQuery (مثل yt-dlp)
# آینه‌های عمومی InstaFix (بدون لاگین): /videos/<code>/<n> و /images/<code>/<n> به فایل
# اصلی روی CDN خودِ اینستاگرام ریدایرکت می‌کنن (کیفیت اصلی، نه کپی فشرده)
_DEFAULT_MIRRORS = ("www.uuinstagram.com", "eeinstagram.com", "toinstagram.com")
_MEDIA_CDN_DOMAINS = ("cdninstagram.com", "fbcdn.net")


class _LayerState:
    """وضعیت مشترک لایه‌ها تو یه درخواست (فعلاً: آیا ریت‌لیمیت دیدیم)."""

    def __init__(self):
        self.rate_limited = False

    def note(self, status: int, body: str) -> None:
        if status == 429 or (status in (401, 403) and any(m in (body or "") for m in _RATE_LIMIT_MARKERS)):
            self.rate_limited = True


def _is_media_cdn(url: str) -> bool:
    return any(url_host_matches(url or "", d) for d in _MEDIA_CDN_DOMAINS)


def _efg_tag(url: str) -> str:
    """تگ vencode داخل پارامتر efg (base64 JSON) - مثلاً «...video_first_frame_thumbnail...»."""
    import base64
    from urllib.parse import parse_qs, urlparse

    try:
        raw = parse_qs(urlparse(url).query).get("efg", [""])[0]
        if not raw:
            return ""
        raw += "=" * (-len(raw) % 4)
        return str(json.loads(base64.urlsafe_b64decode(raw)).get("vencode_tag") or "")
    except Exception:
        return ""


def is_preview_url(url: str) -> bool:
    """True برای کاور/فریم اول ویدیو یا تامبنیل کوچیک (s150x150، p320x320 و ...)."""
    tag = _efg_tag(url).lower()
    if "thumbnail" in tag or "first_frame" in tag or "cover_frame" in tag:
        return True
    m = re.search(r"[?&]stp=[^&]*?(?:^|[_=.-])[sp](\d{2,4})x(\d{2,4})", url or "")
    return bool(m and max(int(m.group(1)), int(m.group(2))) < 600)


def _post_is_complete(post: Optional["InstagramPost"], url: str) -> bool:
    """پست واقعی (نه پیش‌نمایش): ریل حتماً ویدیو داره و هیچ آیتمی کاور/تامبنیل نیست."""
    if not post or not post.items:
        return False
    if _is_reel_url(url) and not any(i.type == "video" for i in post.items):
        return False
    return not any(i.type == "photo" and is_preview_url(i.url) for i in post.items)


def _fallback_proxies() -> list[str]:
    """خروجی جایگزین وقتی IP سرور ریت‌لیمیت شده: IG_FALLBACK_PROXY (با کاما)، بعد WARP
    (YT_FALLBACK_PROXY که run_all.py ست می‌کنه)، بعد GEO_PROXY."""
    import os

    out: list[str] = []
    for raw in (os.environ.get("IG_FALLBACK_PROXY", ""), os.environ.get("YT_FALLBACK_PROXY", ""),
                os.environ.get("GEO_PROXY", "")):
        for p in (raw or "").split(","):
            p = p.strip()
            if p and p not in out:
                out.append(p)
    return out


async def _fetch_via_polaris(url: str, proxy: Optional[str] = None,
                             state: Optional[_LayerState] = None) -> Optional[InstagramPost]:
    """GraphQL عمومی وب (همون که خودِ instagram.com برای بازدیدکننده‌ی لاگین‌نکرده می‌زنه).
    نیاز به TLS مرورگر واقعی داره (curl_cffi impersonate)؛ بدون curl_cffi رد می‌شه."""
    shortcode = extract_shortcode(url)
    media_id = shortcode_to_media_id(shortcode) if shortcode else None
    if not media_id:
        return None
    try:
        from curl_cffi.requests import AsyncSession
    except Exception:
        logger.info("curl_cffi نصب نیست؛ لایه‌ی GraphQL اینستاگرام رد شد")
        return None
    api_headers = {
        "X-IG-App-ID": APP_ID, "X-ASBD-ID": "359341", "X-IG-WWW-Claim": "0",
        "Origin": "https://www.instagram.com", "Accept": "*/*",
    }
    kwargs = {"impersonate": "chrome", "timeout": 25}
    if proxy:
        kwargs["proxy"] = proxy
    async with AsyncSession(**kwargs) as s:
        r = await s.get("https://www.instagram.com/")
        m = re.search(r'<script\b[^>]*\bid="__eqmc"[^>]*>(\{.*?\})</script>', r.text or "")
        lsd = None
        if m:
            try:
                lsd = json.loads(m.group(1)).get("l")
            except Exception:
                lsd = None
        if not lsd:
            m = re.search(r'\["LSD",\[\],\{"token":"([^"]+)"', r.text or "")
            lsd = m.group(1) if m else None
        if not lsd:
            logger.warning(f"GraphQL اینستاگرام: توکن LSD پیدا نشد (کد {r.status_code})")
            if state:
                state.note(r.status_code, r.text[:300])
            return None
        rr = await s.get(
            "https://www.instagram.com/api/v1/web/get_ruling_for_content/",
            params={"content_type": "MEDIA", "target_id": str(media_id)}, headers=api_headers,
        )
        csrf = s.cookies.get("csrftoken")
        headers = {
            **api_headers,
            "X-FB-Friendly-Name": "PolarisLoggedOutDesktopWWWPostRootContentQuery",
            "X-FB-LSD": lsd, "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://www.instagram.com/p/{shortcode}/",
        }
        if csrf and rr.status_code == 200:
            headers["X-CSRFToken"] = csrf
        resp = await s.post("https://www.instagram.com/api/graphql", headers=headers, data={
            "lsd": lsd, "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": "PolarisLoggedOutDesktopWWWPostRootContentQuery",
            "server_timestamps": "true",
            "variables": json.dumps({"media_id": str(media_id)}, separators=(",", ":")),
            "doc_id": _POLARIS_DOC_ID,
        })
        if resp.status_code != 200:
            if state:
                state.note(resp.status_code, resp.text[:300])
            logger.warning(f"GraphQL اینستاگرام برای {shortcode} با کد {resp.status_code} رد شد")
            return None
        try:
            media = _as_dict(_as_dict(_as_dict(resp.json()).get("data")).get("xig_polaris_media"))
        except Exception:
            media = {}
    product = _as_dict(media.get("if_not_gated_logged_out"))
    if not product:
        logger.warning(f"GraphQL اینستاگرام برای {shortcode} مدیایی نداد (پست خصوصی/محدود یا ریت‌لیمیت)")
        return None
    return _parse_api_data({"items": [product]})


async def _fetch_via_mirrors(url: str, max_items: int = 20) -> Optional[InstagramPost]:
    """آینه‌های عمومی InstaFix: هر آیتم کاروسل با /videos/<code>/<n> یا /images/<code>/<n>
    به فایل اصلی روی CDN اینستاگرام ریدایرکت می‌شه. فقط مقصد CDN خودِ اینستاگرام قبول می‌شه."""
    import os
    from urllib.parse import urlparse

    shortcode = extract_shortcode(url)
    if not shortcode:
        return None
    mirrors = [m.strip() for m in (os.environ.get("IG_MIRRORS") or ",".join(_DEFAULT_MIRRORS)).split(",") if m.strip()]
    headers = {"User-Agent": "TelegramBot (like TwitterBot)"}
    async with httpx.AsyncClient(headers=headers, timeout=20.0, follow_redirects=False) as client:
        for host in mirrors:
            items: list[InstagramMediaItem] = []
            caption = None
            try:
                page = await client.get(f"https://{host}/p/{shortcode}/")
                if page.status_code == 200:
                    caption = _extract_og_description_caption(page.text)
                for n in range(1, max_items + 1):
                    found = None
                    for kind, typ in (("videos", "video"), ("images", "photo")):
                        r = await client.get(f"https://{host}/{kind}/{shortcode}/{n}")
                        loc = r.headers.get("location", "")
                        if r.status_code in (301, 302, 303, 307, 308) and _is_media_cdn(loc):
                            # آینه وقتی ویدیو رو نتونه بگیره، از /videos/ هم به کاور jpg
                            # ریدایرکت می‌کنه؛ ویدیو فقط وقتی مسیرش .mp4 ـه (کاور = پیش‌نمایش → رد)
                            is_mp4 = urlparse(loc).path.lower().endswith(".mp4")
                            found = InstagramMediaItem(type="video" if is_mp4 else "photo", url=loc)
                            break
                    if not found:
                        break
                    items.append(found)
            except Exception as e:
                logger.warning(f"آینه‌ی اینستاگرام {host} ناموفق: {type(e).__name__}: {e}")
                items = []
            if items:
                post = InstagramPost(items=items, caption=caption)
                if _post_is_complete(post, url):
                    logger.info(f"اینستاگرام {shortcode}: {len(items)} آیتم از آینه‌ی {host}")
                    return post
                logger.warning(f"آینه‌ی {host} برای {shortcode} فقط کاور/پیش‌نمایش داد - آینه‌ی بعدی")
    return None


async def _fetch_via_ytdlp(url: str, cookie_file: Optional[str] = None,
                           proxy: Optional[str] = None) -> Optional[InstagramPost]:
    """yt-dlp -J (اکسترکتور خودش؛ کوکی/پراکسی اگه باشه). از هر آیتم فرمت progressive
    (ویدیو+صدا تو یه فایل mp4، بدون نیاز به ادغام) برداشته می‌شه."""
    import asyncio
    import sys

    cmd = [sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", "--socket-timeout", "20"]
    if cookie_file:
        # کپی موقت: yt-dlp فایل کوکی رو بازنویسی می‌کنه و sessionid رو می‌خوره
        cmd += ytdlp_cookie_args(cookie_file)
    if proxy:
        cmd += ["--proxy", proxy]
    cmd.append(url)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=90)
    except Exception as e:
        logger.warning(f"yt-dlp -J اینستاگرام ناموفق: {type(e).__name__}")
        return None
    if proc.returncode != 0 or not out:
        logger.warning(f"yt-dlp -J اینستاگرام: {(err or b'').decode(errors='ignore')[-200:]}")
        return None
    try:
        info = json.loads(out)
    except Exception:
        return None
    entries = info.get("entries") if info.get("_type") == "playlist" else [info]
    items: list[InstagramMediaItem] = []
    for e in entries or []:
        e = _as_dict(e)
        fmts = [f for f in _as_list(e.get("formats")) if isinstance(f, dict) and f.get("url")]
        prog = [f for f in fmts if not str(f.get("format_id", "")).startswith("dash-")
                and f.get("vcodec") != "none" and f.get("ext") == "mp4"]
        if prog:
            best = max(prog, key=lambda f: (_num(f.get("height")) * _num(f.get("width")), -_num(f.get("format_id"))))
            items.append(InstagramMediaItem(type="video", url=best["url"]))
        elif isinstance(e.get("url"), str) and e.get("ext") in ("jpg", "jpeg", "webp", "png"):
            items.append(InstagramMediaItem(type="photo", url=e["url"]))
    if not items:
        return None
    caption = info.get("description") if isinstance(info.get("description"), str) else None
    return InstagramPost(items=items, caption=caption)


async def _image_is_low_res(url: str, min_side: int = 600) -> bool:
    """دانلود سریع عکس (تا ۳ مگ) و چک ابعاد؛ خطا = محافظه‌کارانه «کم‌کیفیت»."""
    if is_preview_url(url):
        return True
    try:
        import io

        from PIL import Image

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as c:
            r = await c.get(url)
        if r.status_code != 200 or not r.content:
            return True
        w, h = Image.open(io.BytesIO(r.content)).size
        return max(w, h) < min_side
    except Exception:
        return True


def _is_reel_url(url: str) -> bool:
    return url_host_matches(url or "", "instagram.com") and bool(
        re.search(r"instagram\.com/(?:[^/]+/)?(?:reel|reels|tv)/", url or "")
    )


def _missing_video(item, url: str = "") -> bool:
    """True اگه پست قاعدتاً ویدیوئه (ریل یا media_type=2) ولی video_versions نداره."""
    item = _as_dict(item)

    def _vid_without_versions(it) -> bool:
        it = _as_dict(it)
        return it.get("media_type") == 2 and not _as_list(it.get("video_versions"))

    if _as_list(item.get("carousel_media")):
        return any(_vid_without_versions(sub) for sub in item["carousel_media"])
    if _vid_without_versions(item):
        return True
    is_reel = _is_reel_url(url) or item.get("product_type") == "clips"
    return is_reel and not item.get("video_versions")


def _parse_api_data(data) -> Optional[InstagramPost]:
    """پست رو از پاسخ API داخلی می‌سازه؛ داده‌ی خراب/بدون مدیا = None تا
    caller بره سراغ embed/HTML (audit 24)."""
    items_raw = _as_list(_as_dict(data).get("items"))
    if not items_raw:
        return None
    item = _as_dict(items_raw[0])
    if not item:
        return None
    caption_text = _as_dict(item.get("caption")).get("text")
    caption = caption_text if isinstance(caption_text, str) else None

    items = []
    carousel = _as_list(item.get("carousel_media"))
    if carousel:
        for sub in carousel:
            parsed = _parse_media_item(sub)
            if parsed:
                items.append(parsed)
    else:
        parsed = _parse_media_item(item)
        if parsed:
            items.append(parsed)
    if not items:
        return None

    music_title, music_url = _extract_music(item)
    return InstagramPost(items=items, caption=caption, music_title=music_title, music_url=music_url)


_POST_CACHE: dict = {}
_POST_CACHE_TTL = 600.0   # کارت اطلاعات و دانلود همون پست رو پشت‌سرهم می‌خوان؛ لینک‌های CDN ساعت‌ها معتبرن


async def fetch_instagram_post(url: str, cookie_file: Optional[str] = None) -> Optional[InstagramPost]:
    """نسخه‌ی کش‌دار (۱۰ دقیقه) از _fetch_instagram_post_uncached - هر درخواست اضافه به
    اینستاگرام از IP دیتاسنتر ریسک ریت‌لیمیته."""
    import time

    key = extract_shortcode(url) or url
    hit = _POST_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _POST_CACHE_TTL:
        return hit[1]
    post = await _fetch_instagram_post_uncached(url, cookie_file)
    if post is not None:
        if len(_POST_CACHE) > 200:
            _POST_CACHE.clear()
        _POST_CACHE[key] = (time.monotonic(), post)
    return post


async def _fetch_instagram_post_uncached(url: str, cookie_file: Optional[str] = None) -> Optional[InstagramPost]:
    """
    عکس/کاروسل/ویدیو + موزیک پس‌زمینه‌ی یه پست اینستاگرام (بدون لاگین برای پست عمومی).

    لایه‌ها به ترتیب (اولین نتیجه‌ی «کامل» برنده‌ست؛ کامل = ریل حتماً ویدیو داره و هیچ
    آیتمی کاور/فریم اول/تامبنیل کوچیک نیست):
      ۱) API داخلی وب (media/info) بدون کوکی
      ۲) GraphQL عمومی وب (PolarisLoggedOut...؛ TLS مرورگر با curl_cffi) بدون کوکی
      ۳) API داخلی با کوکی‌ها (pool؛ بهترین مسیر وقتی کوکی سالم هست - /admin ← 🍪)
      ۴) وقتی IP سرور ریت‌لیمیت شده (401 «Please wait»/429): مکث کوتاه و همون ۲ و ۱ از
         خروجی دیگه (IG_FALLBACK_PROXY، WARP یا GEO_PROXY)
      ۵) آینه‌های عمومی InstaFix (فایل اصلی روی CDN اینستاگرام)
      ۶) yt-dlp -J (اکسترکتور خودش، با کوکی اگه هست)
      ۷) صفحه‌ی embed قدیمی (contextJSON)
      ۸) og:image/og:video صفحه - فقط اگه پیش‌نمایش کم‌کیفیت نباشه

    چرا اول بدون کوکی؟ کوکیِ «مشکوک» (لاگین از IP دیتاسنتر) هر درخواست رو به صفحه‌ی چالش
    می‌بره؛ پست عمومی اصلاً لاگین نمی‌خواد. استوری فقط با کوکی (از مسیر yt-dlp) میاد.
    """
    import asyncio

    state = _LayerState()
    shortcode = extract_shortcode(url)
    media_id = shortcode_to_media_id(shortcode) if shortcode else None

    def _accept(post, layer: str) -> Optional[InstagramPost]:
        # نتیجه‌ی ناقص (کاور/فریم اول/تامبنیل) هیچ‌وقت موفق حساب نمی‌شه؛ لایه‌ی بعدی
        if _post_is_complete(post, url):
            logger.info(f"اینستاگرام {shortcode}: {len(post.items)} آیتم از لایه‌ی {layer}")
            return post
        if post and post.items:
            logger.warning(f"اینستاگرام {shortcode}: لایه‌ی {layer} فقط پیش‌نمایش/ناقص داد - لایه‌ی بعدی")
        return None

    async def _api(cf: Optional[str], proxy: Optional[str] = None) -> Optional[InstagramPost]:
        if not media_id:
            return None
        try:
            data = await _fetch_via_api(media_id, cf, proxy=proxy, state=state)
        except Exception as e:
            logger.warning(f"API اینستاگرام ({'کوکی' if cf else 'anonymous'}) ناموفق: {e}")
            return None
        items = _as_list(_as_dict(data).get("items"))
        if items and _missing_video(items[0], url):
            logger.warning("API اینستاگرام فقط کاور داد (بدون video_versions)")
            return None
        return _parse_api_data(data)

    async def _polaris(proxy: Optional[str] = None) -> Optional[InstagramPost]:
        try:
            return await _fetch_via_polaris(url, proxy=proxy, state=state)
        except Exception as e:
            logger.warning(f"GraphQL اینستاگرام ناموفق: {type(e).__name__}: {e}")
            return None

    # ۱ و ۲) بدون کوکی
    for name, layer in (("api", lambda: _api(None)), ("graphql", lambda: _polaris())):
        got = _accept(await layer(), name)
        if got:
            return got

    # ۳) با کوکی‌ها (pool)
    if cookie_file and media_id:
        for cf in ig_pool.ordered(cookie_file):
            got = _accept(await _api(cf), "api+cookie")
            if got:
                ig_pool.mark_good(cf)
                return got
            ig_pool.mark_bad(cf, "API بدون نتیجه/بدون ویدیو")

    # ۴) خروجی دیگه وقتی ریت‌لیمیت شدیم (با مکث کوتاه)
    if state.rate_limited:
        for proxy in _fallback_proxies():
            await asyncio.sleep(2)
            for name, layer in (("graphql@proxy", lambda p=proxy: _polaris(p)),
                                ("api@proxy", lambda p=proxy: _api(None, p))):
                got = _accept(await layer(), name)
                if got:
                    return got

    # ۵) آینه‌های عمومی
    try:
        got = _accept(await _fetch_via_mirrors(url), "mirror")
        if got:
            return got
    except Exception as e:
        logger.warning(f"آینه‌های اینستاگرام ناموفق: {e}")

    # ۵.۵) استوری: API مستقیم با کوکی (yt-dlp برای استوری از IP سرور لاگین می‌خواد)
    if parse_story_url(url) and cookie_file:
        for cf in ig_pool.ordered(cookie_file):
            try:
                got = _accept(await _fetch_story_via_gallery_dl(url, cf), "story-gallery-dl+cookie")
            except Exception as e:
                logger.warning(f"استوری اینستاگرام با gallery-dl ناموفق: {e}")
                got = None
            if got:
                ig_pool.mark_good(cf)
                return got
        for cf in ig_pool.ordered(cookie_file):
            try:
                got = _accept(await _fetch_story_via_api(url, cf), "story-api+cookie")
            except Exception as e:
                logger.warning(f"استوری اینستاگرام با کوکی ناموفق: {e}")
                got = None
            if got:
                ig_pool.mark_good(cf)
                return got

    # ۶) yt-dlp
    for cf in ([None] + (ig_pool.ordered(cookie_file) if cookie_file else [])):
        got = _accept(await _fetch_via_ytdlp(url, cf), "yt-dlp" + ("+cookie" if cf else ""))
        if got:
            return got

    # ۷) embed قدیمی
    for cf in ([None] + (ig_pool.ordered(cookie_file) if cookie_file else [])):
        try:
            got = _accept(await _fetch_via_embed(url, cookie_file=cf), "embed")
        except Exception as e:
            logger.warning(f"embed اینستاگرام ناموفق: {e}")
            got = None
        if got:
            return got

    # ۸) og:image/og:video - فقط اگه پیش‌نمایش کم‌کیفیت نباشه
    for cf in ([None] + (ig_pool.ordered(cookie_file) if cookie_file else [])):
        try:
            result = await _fetch_via_html_fallback(url, cookie_file=cf)
        except Exception as e:
            logger.warning(f"HTML اینستاگرام ناموفق: {e}")
            result = None
        if not result:
            continue
        if any(i.type == "video" for i in result.items):
            got = _accept(result, "og:video")
            if got:
                return got
            continue
        if not _is_reel_url(url) and not await _image_is_low_res(result.items[0].url):
            got = _accept(result, "og:image")
            if got:
                return got
        logger.warning("og:image اینستاگرام فقط پیش‌نمایش کم‌کیفیت بود - موفق حساب نمی‌شه")
        break

    if state.rate_limited:
        logger.warning(f"اینستاگرام {shortcode}: همه‌ی لایه‌ها رد شدن (IP سرور ریت‌لیمیته؛ کوکی از /admin ← 🍪 کمک می‌کنه)")
    return None
