"""
بخش سایت‌های بزرگسال (۱۸+) - پورت‌شده از media-downloader.

دانلود خودش با همون مسیر yt-dlp عمومیِ بات انجام می‌شه (yt-dlp برای همه‌ی
این سایت‌ها extractor داره؛ impersonate کروم + Referer همون origin از
utils/ytdlp_extra می‌رسه). برخلاف ربات مرجع، نه سقف ۱ گیگی داره نه حذف
خودکار ۳۰ ثانیه‌ای - حجم مثل بقیه‌ی بات (max_file_size_mb + لینک مستقیم).

محافظ‌ها (تو bot/main.py و worker/tasks.py اعمال می‌شن):
  - سوییچ سراسری ادمین (کلید ADULT_ENABLED_KEY، پیش‌فرض خاموش)
  - فقط چت خصوصی؛ تو گروه/کانال کاملاً نادیده گرفته می‌شه
  - تأیید یک‌باره‌ی «۱۸+» برای هر کاربر (users.adult_confirmed)
  - هیچ‌وقت وارد کش هوشمند (file_cache) نمی‌شه - نه خوندن، نه نوشتن
  - حریم خصوصی کامل (بدون پیش‌دانلود، فایل فقط روی RAM/دیسک موقت تا ارسال،
    بدون آینه/file_id، لینک مستقیم یک‌بار مصرف، رمز در دیتابیس، ماسک در لاگ):
    utils/adult_privacy.py
"""
from __future__ import annotations

from urllib.parse import urlparse

from utils.url_safety import host_matches_domain, normalize_host

ADULT_ENABLED_KEY = "adult_enabled"

ADULT_DOMAINS = (
    "pornhub.com", "pornhub.org", "xvideos.com", "xnxx.com", "xhamster.com",
    "redtube.com", "youporn.com", "spankbang.com", "eporner.com",
    "txxx.com", "beeg.com", "tube8.com", "hqporner.com", "porntrex.com",
    "porn.com", "sexvid.xxx", "motherless.com", "thumbzilla.com",
    "pornone.com", "hdzog.com", "sunporno.com", "drtuber.com",
)

# برای راهنمای کاربر (اسم‌های نمایشی)
ADULT_SITE_NAMES = (
    "Pornhub", "XVideos", "XNXX", "XHamster", "RedTube", "YouPorn",
    "SpankBang", "Eporner", "TXXX", "Beeg", "HQPorner", "Porntrex", "Motherless",
)


def is_adult_url(url: str) -> bool:
    try:
        # نقطه‌ی انتهایی host (دامنه با نقطه‌ی آخر) از نظر DNS همون دامنه‌ست
        # و نباید گیت ۱۸+ و قانون «بدون کش» رو دور بزنه
        host = normalize_host(urlparse((url or "").strip()).hostname or "")
    except ValueError:
        return False
    if not host:
        return False
    return any(host_matches_domain(host, d) for d in ADULT_DOMAINS)


def adult_gate(*, chat_type: str, enabled: bool, confirmed: bool, is_admin: bool = False) -> str:
    """تصمیم خالص برای یه لینک ۱۸+:
      "ignore"  - تو گروه/کانال: هیچ جوابی نده
      "disabled" - بخش خاموشه (ادمین هم برای تست رد نمی‌شه مگر روشنش کنه)
      "confirm" - کاربر هنوز تأیید ۱۸+ نداده
      "ok"      - ادامه‌ی مسیر عادی دانلود
    """
    if chat_type != "private":
        return "ignore"
    if not enabled:
        return "disabled"
    if not confirmed and not is_admin:
        return "confirm"
    return "ok"
