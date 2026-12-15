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


class RateLimiter:
    """محدودکننده‌ی نرخ ساده‌ی پنجره‌ی لغزان (در حافظه، تک‌پروسه‌ی بات).

    برای هر کلید (کاربر) حداکثر ``max_events`` رویداد در ``window_seconds``
    ثانیه‌ی اخیر مجازه؛ بیشتر از اون رد می‌شه. پیش‌فرض بات: ۵ شروع دانلود
    در ۱۰ ثانیه - برای استفاده‌ی عادی (حتی چند لینک پشت‌سرهم) مزاحم نیست،
    ولی جلوی سیل لینک/تلاش‌دوباره رو می‌گیره.
    """

    def __init__(self, max_events: int = 5, window_seconds: float = 10.0):
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._events: dict = {}

    def allow(self, key, now: float | None = None) -> bool:
        import time

        if now is None:
            now = time.monotonic()
        cutoff = now - self.window_seconds
        events = [t for t in self._events.get(key, []) if t > cutoff]
        if len(events) >= self.max_events:
            self._events[key] = events
            return False
        events.append(now)
        self._events[key] = events
        # جلوگیری از رشد بی‌نهایت: کلیدهای قدیمیِ بی‌رویداد پاک می‌شن
        if len(self._events) > 10000:
            self._events = {k: v for k, v in self._events.items() if v and v[-1] > cutoff}
        return True

    def reset(self, key=None) -> None:
        if key is None:
            self._events.clear()
        else:
            self._events.pop(key, None)
