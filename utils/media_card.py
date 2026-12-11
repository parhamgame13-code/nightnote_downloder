"""
کارت اطلاعات پست قبل از دانلود (پلتفرم، صاحب پست، تاریخ، عنوان، کپشن،
آمار بازدید/لایک/کامنت، مدت) - از روی خروجی خام yt-dlp (--dump-json).

پورت‌شده از media-downloader (media_card) ولی سازگار با معماری این پروژه:
فقط متن HTML می‌سازه؛ دکمه‌ها و جریان کیفیت/کش/گروه تو bot/main.py می‌مونن.
تابع‌ها خالص‌ان (بدون شبکه/دیتابیس) تا راحت تست بشن.
"""
from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any, Optional

CAPTION_MAX_CHARS = 350
TITLE_MAX_CHARS = 200
CARD_MAX_CHARS = 3500  # کمتر از سقف ۴۰۹۶ پیام تلگرام، با جا برای خط کیفیت

PLATFORM_NAMES_FA = {
    "instagram": "اینستاگرام",
    "tiktok": "تیک‌تاک",
    "facebook": "فیسبوک",
    "twitter": "ایکس (توییتر)",
    "youtube": "یوتیوب",
    "pinterest": "پینترست",
    "reddit": "ردیت",
    "threads": "تردز",
    "vimeo": "ویمیو",
    "dailymotion": "دیلی‌موشن",
    "soundcloud": "ساندکلاود",
    "linkedin": "لینکدین",
    "tumblr": "تامبلر",
    "twitch": "توییچ",
    "aparat": "آپارات",
    "snapchat": "اسنپ‌چت",
}


def short_number(n: Any) -> str:
    """12345 -> 12.3K ، 2500000 -> 2.5M"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "-"
    for div, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(n) >= div:
            val = n / div
            text = f"{val:.1f}".rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    return str(n)


def format_duration(seconds: Any) -> Optional[str]:
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def platform_name(info: dict, fallback: str = "") -> str:
    key = str(info.get("extractor_key") or info.get("extractor") or "").lower()
    key = key.split(":")[0]
    for k, fa in PLATFORM_NAMES_FA.items():
        if key.startswith(k):
            return fa
    if key and key != "generic":
        return key.title()
    return fallback or ""


def _post_date(info: dict) -> Optional[str]:
    ts = info.get("timestamp") or info.get("release_timestamp")
    if ts:
        try:
            return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    raw = str(info.get("upload_date") or "")
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return None


def _owner(info: dict) -> Optional[str]:
    name = info.get("uploader") or info.get("channel") or info.get("creator") or ""
    handle = info.get("uploader_id") or info.get("channel_id") or ""
    name, handle = str(name).strip(), str(handle).strip()
    # آیدی‌های عددی/کانال یوتیوب (UC...) به‌درد هندل نمی‌خورن
    if handle and (handle.isdigit() or handle.startswith("UC") and len(handle) > 20):
        handle = ""
    if handle and not handle.startswith("@"):
        handle = "@" + handle
    if name and handle and handle.lstrip("@").lower() not in name.lower():
        return f"{html.escape(name)} ({html.escape(handle)})"
    if name:
        return html.escape(name)
    if handle:
        return html.escape(handle)
    return None


def _trim(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_media_card(info: Optional[dict], platform_hint: str = "") -> str:
    """متن HTML کارت اطلاعات. ورودی همون dict خام yt-dlp (metadata.raw_data).
    هر فیلدی نبود، خطش حذف می‌شه - هیچ‌وقت خطا نمی‌ده."""
    info = info or {}
    lines = ["✅ <b>پست پیدا شد</b>"]

    site = platform_name(info, platform_hint)
    if site:
        lines.append(f"🌐 پلتفرم: {html.escape(site)}")
    owner = _owner(info)
    if owner:
        lines.append(f"👤 صاحب پست: {owner}")
    date = _post_date(info)
    if date:
        lines.append(f"📅 تاریخ: {date}")

    title = str(info.get("title") or "").strip()
    desc = str(info.get("description") or "").strip()
    if title and title.lower() not in ("video", "instagram", "tiktok", "untitled"):
        lines.append(f"📝 <b>{html.escape(_trim(title, TITLE_MAX_CHARS))}</b>")
    if desc and desc != title:
        lines.append("")
        lines.append(html.escape(_trim(desc, CAPTION_MAX_CHARS)))

    stats = []
    if info.get("view_count") is not None:
        stats.append(f"👁 {short_number(info.get('view_count'))}")
    if info.get("like_count") is not None:
        stats.append(f"❤️ {short_number(info.get('like_count'))}")
    if info.get("comment_count") is not None:
        stats.append(f"💬 {short_number(info.get('comment_count'))}")
    dur = format_duration(info.get("duration"))
    if dur:
        stats.append(f"⏱ {dur}")
    if stats:
        lines.append("")
        lines.append(" · ".join(stats))

    text = "\n".join(lines)
    if len(text) > CARD_MAX_CHARS:
        text = text[:CARD_MAX_CHARS]
        # تگ نیمه‌کاره‌ی HTML نمونه - escape‌ها کامل بوده‌ن، فقط <b> باز ممکنه بمونه
        if text.count("<b>") > text.count("</b>"):
            text += "</b>"
    return text
