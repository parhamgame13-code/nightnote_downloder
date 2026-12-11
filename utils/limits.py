"""
سقف دانلود روزانه‌ی هر کاربر (قابل‌تنظیم توسط ادمین) + معافیت پرمیوم/ادمین.

مقدار از BotConfig (کلید DAILY_LIMIT_KEY، با /setlimit یا دکمه‌ی پنل ادمین)
خونده می‌شه و اگه ست نشده باشه، از settings.MAX_DAILY_DOWNLOADS (env).
۰ یعنی بی‌سقف.
"""
from __future__ import annotations

DAILY_LIMIT_KEY = "daily_download_limit"
MAINTENANCE_KEY = "maintenance_mode"


def is_over_daily_limit(today_count: int, limit: int, *, is_premium: bool = False, is_admin: bool = False) -> bool:
    if is_admin or is_premium:
        return False
    if limit is None or limit <= 0:
        return False
    return today_count >= limit


async def get_daily_limit(session) -> int:
    from bot.config import settings
    from db.crud import BotConfigCRUD

    return await BotConfigCRUD.get_int(session, DAILY_LIMIT_KEY, settings.MAX_DAILY_DOWNLOADS)


def parse_limit(text: str):
    """ورودی ادمین -> int معتبر (۰ تا ۱۰۰۰۰) یا None"""
    text = (text or "").strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if 0 <= value <= 10000 else None
