"""
دانلود ویدیو/صدای TikTok از طریق API عمومی tikwm.com، به‌عنوان fallback
وقتی اکسترکتور وب یت-دی‌ال‌پی fail می‌شه.

چرا این ماژول لازم شد؟
TikTok مرتب صفحه‌ی وب و مکانیزم anti-bot/challenge‌ش رو عوض می‌کنه، و هر بار
که این اتفاق می‌افته، اکسترکتور وب یت-دی‌ال‌پی (`_solve_challenge_and_set_cookies`
در tiktok.py) می‌شکنه تا خود پروژه‌ی یت-دی‌ال‌پی یه پچ جدید بذاره - این معمولاً
چند روز طول می‌کشه (نگاه کن به ایشوهای gh.com/yt-dlp/yt-dlp با برچسب
site-bug روی tiktok.py). این وقفه‌ها ربطی به سرور/کوکی/نسخه‌ی ما ندارن.

tikwm.com یه سرویس واسط عمومیه که خودش مستقیم از API داخلی اپ موبایل
TikTok می‌خونه (نه صفحه‌ی وب)، پس این مسیر challenge اصلاً درگیرش نمی‌کنه.
چون یه سرویس شخص‌ثالثه (نه یت-دی‌ال‌پی)، هم می‌تونه هر لحظه از کار بیفته و
هم لینک‌های واترمارک‌دار/بدون‌واترمارک برمی‌گردونه - برای همین به‌عنوان
fallback استفاده می‌شه، نه جایگزین همیشگی یت-دی‌ال‌پی.
"""
from dataclasses import dataclass
from typing import Optional

import httpx
from loguru import logger

from utils.url_safety import safe_request_hooks, url_host_matches

API_URL = "https://www.tikwm.com/api/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


@dataclass
class TikTokMedia:
    video_url: Optional[str]  # بدون واترمارک، کیفیت HD در صورت وجود
    audio_url: Optional[str]  # فقط موزیک/صدای پس‌زمینه
    title: Optional[str]
    cover_url: Optional[str]
    author: Optional[str]
    duration: Optional[int]
    is_image_post: bool = False  # اسلایدشوی عکسی TikTok (بدون ویدیوی واقعی)


def _looks_like_tiktok_url(url: str) -> bool:
    return url_host_matches(url, "tiktok.com")


async def fetch_tiktok_video(url: str) -> Optional[TikTokMedia]:
    """
    از API عمومی tikwm.com اطلاعات و لینک دانلود ویدیو/صدای یه پست TikTok
    رو می‌گیره. اگه چیزی پیدا نشه یا سرویس جواب ندی، None برمی‌گردونه (نه
    exception) تا caller بتونه ساده fallback رو تشخیص بده.
    """
    if not _looks_like_tiktok_url(url):
        return None

    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, event_hooks=safe_request_hooks()) as client:
            resp = await client.get(API_URL, params={"url": url, "hd": "1"}, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
    except Exception as e:
        logger.warning(f"درخواست به tikwm.com برای {url} ناموفق بود: {e}")
        return None

    # پاسخ خراب/غیرمنتظره نباید کرش کنه؛ None یعنی caller می‌ره سراغ
    # fallback بعدی (audit 24)
    if not isinstance(payload, dict):
        logger.warning(f"tikwm.com برای {url} پاسخ غیرمنتظره داد: {type(payload).__name__}")
        return None
    if payload.get("code") != 0:
        logger.warning(f"tikwm.com برای {url} پاسخ ناموفق داد: {payload.get('msg')}")
        return None

    data = payload.get("data")
    if not isinstance(data, dict):
        return None

    def _str_or_none(value):
        return value if isinstance(value, str) and value else None

    # ترتیب اولویت: hdplay (بدون واترمارک، HD) > play (بدون واترمارک، معمولی)
    video_url = _str_or_none(data.get("hdplay")) or _str_or_none(data.get("play"))
    audio_url = _str_or_none(data.get("music"))
    images = data.get("images")
    images = images if isinstance(images, list) else []

    if not video_url and not images:
        return None

    author_info = data.get("author")
    author_info = author_info if isinstance(author_info, dict) else {}
    duration = data.get("duration")
    if not isinstance(duration, (int, float)):
        try:
            duration = int(duration)
        except (TypeError, ValueError):
            duration = None

    return TikTokMedia(
        video_url=video_url,
        audio_url=audio_url,
        title=_str_or_none(data.get("title")),
        cover_url=_str_or_none(data.get("cover")) or _str_or_none(data.get("origin_cover")),
        author=_str_or_none(author_info.get("unique_id")) or _str_or_none(author_info.get("nickname")),
        duration=int(duration) if duration is not None else None,
        is_image_post=bool(images) and not video_url,
    )
