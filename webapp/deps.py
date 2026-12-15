"""
هویت وب، سشن دیتابیس، محدودیت نرخ و احراز هویت ادمین.

هویت وب — نکته‌ی معماری مهم:
کاربرهای وب هیچ لاگینی ندارن؛ هر مرورگر یه شناسه‌ی تصادفی (uuid) تو کوکی
امضاشده‌ی `nn_web_id` می‌گیره (HMAC؛ کوکی قدیمیِ بدون امضا همون شناسه رو
نگه می‌داره و امضاشده بازصدور می‌شه). این شناسه با یه هش قطعی (SHA-256) به یه telegram_id
مصنوعیِ *منفی* نگاشت می‌شه:

    telegram_id = -(10**15 + (sha256(web_id)[:8 bytes] % 9*10**14))

چرا منفی؟ چون آی‌دی‌های واقعی تلگرام مثبتن و آی‌دی سوپرگروپ‌ها هم منفیِ
۱۳ رقمیِ با پیشوند 100- هستن؛ بازه‌ی وب (-۱ تا -۱.۹ کوادریلیون) با هیچ‌کدوم
تداخل نداره و از روی علامت/بازه می‌شه کاربر وب رو از کاربر تلگرام تشخیص
داد. چون نگاشت قطعی‌ه، همون مرورگر همیشه همون ردیف User رو می‌بینه و سقف
روزانه، بن، تنظیمات و تاریخچه دقیقاً مثل بات کار می‌کنن — روی همون جدول‌های
users و download_jobs. جاب‌های وب با chat_id=0 و message_id=None ساخته می‌شن
(چون چت/پیام تلگرامی در کار نیست) و هیچ‌وقت نباید وارد صف Celery بات بشن.
"""
import base64
import hashlib
import hmac
import os
import secrets
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import Cookie, Depends, HTTPException, Request
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from db.crud import UserCRUD
from db.models import User
from db.session import async_session_maker

WEB_COOKIE_NAME = "nn_web_id"
ADMIN_COOKIE_NAME = "nn_admin"

# بازه‌ی telegram_id مصنوعیِ کاربرهای وب (منفی، بدون تداخل با آی‌دی تلگرام)
_WEB_ID_BASE = 10**15
_WEB_ID_SPAN = 9 * 10**14

# کلید امضای کوکی‌ها وقتی WEB_SECRET_KEY ست نشده: اول از فایل پایدار
# DATA_DIR خونده/ساخته می‌شه تا کوکی‌های امضاشده بعد از ری‌استارت هم
# معتبر بمونن؛ اگه فایل قابل‌نوشتن نبود، کلید موقت هر-استارت.
_cached_secret: Optional[str] = None


def synthetic_telegram_id(web_id: str) -> int:
    """نگاشت قطعیِ شناسه‌ی وب به telegram_id منفی (همون ورودی = همون خروجی)."""
    digest = hashlib.sha256(web_id.encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big") % _WEB_ID_SPAN
    return -(_WEB_ID_BASE + value)


def new_web_id() -> str:
    """شناسه‌ی وب تازه (uuid4)."""
    return str(uuid.uuid4())


def is_valid_web_id(value: Optional[str]) -> bool:
    """شناسه‌ی خام وب باید یه رشته‌ی کوتاهِ امن باشه، نه هر چیزی که کلاینت بفرسته."""
    if not value or len(value) > 128:
        return False
    return all(c.isalnum() or c in "-_" for c in value)


def _web_id_signature(web_id: str) -> str:
    return hmac.new(
        _signing_secret().encode("utf-8"),
        f"nn-web-id-v1:{web_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]


def sign_web_id(web_id: str) -> str:
    """مقدار کوکی هویت: «web_id.امضای HMAC» — کلاینت نمی‌تونه شناسه‌ی
    دلخواه (مثلاً شناسه‌ی یه کاربر دیگه) رو خودش جعل کنه؛ فقط شناسه‌ای
    که سرور صادر کرده پذیرفته می‌شه."""
    return f"{web_id}.{_web_id_signature(web_id)}"


def parse_web_cookie(value: Optional[str]) -> tuple[Optional[str], bool]:
    """(web_id, needs_reissue) — کوکی رو اعتبارسنجی می‌کنه.

    - امضاشده‌ی معتبر: همون شناسه، بدون صدور مجدد.
    - بدون امضا (کوکی قدیمیِ قبل از امضادارشدن): همون شناسه پذیرفته
      می‌شه تا کاربرهای موجود هویت/سهمیه/بنشون رو از دست ندن، ولی
      needs_reissue=True تا میدلور نسخه‌ی امضاشده‌ی همون شناسه رو ست کنه.
    - امضای خراب/دستکاری‌شده یا مقدار نامعتبر: (None, True) — شناسه‌ی
      تازه صادر می‌شه؛ از روی کوکی دستکاری‌شده هرگز شناسه استخراج نمی‌شه.
    """
    if not value or len(value) > 256:
        return None, True
    if "." in value:
        web_id, _, signature = value.rpartition(".")
        if is_valid_web_id(web_id) and hmac.compare_digest(
            signature, _web_id_signature(web_id)
        ):
            return web_id, False
        return None, True
    if is_valid_web_id(value):
        return value, True
    return None, True


def get_web_id(request: Request) -> str:
    """
    شناسه‌ی وب از روی کوکی امضاشده؛ اگه کوکی معتبر نباشه یه شناسه‌ی تازه
    برمی‌گردونه (میدلورِ اپ همون شناسه رو تو کوکی پاسخ ست می‌کنه).
    """
    web_id, _ = parse_web_cookie(request.cookies.get(WEB_COOKIE_NAME))
    if web_id:
        return web_id
    # میدلور شناسه‌ی تازه رو روی request.state گذاشته (اگه گذاشته باشه)
    state_id = getattr(request.state, "nn_web_id", None)
    if is_valid_web_id(state_id):
        return state_id
    return new_web_id()


async def get_db() -> AsyncSession:
    """سشن دیتابیس به‌ازای هر درخواست (قابل override تو تست‌ها)."""
    async with async_session_maker() as session:
        yield session


class WebIdentity:
    """هویت حل‌شده‌ی کاربر وب برای یه درخواست."""

    def __init__(self, web_id: str, user: User):
        self.web_id = web_id
        self.user = user

    @property
    def user_id(self) -> int:
        return self.user.id

    @property
    def telegram_id(self) -> int:
        return self.user.telegram_id


async def get_current_web_user(
    request: Request, session: AsyncSession = Depends(get_db)
) -> WebIdentity:
    """
    کاربر وب رو (بساز اگه نبود) برمی‌گردونه؛ اگه بن شده باشه 403 می‌ده.
    username وب رو روی شناسه‌ی کوتاه ست می‌کنیم تا تو پنل ادمین قابل
    تشخیص باشه (full_name هم «کاربر وب» می‌مونه).
    """
    web_id = get_web_id(request)
    telegram_id = synthetic_telegram_id(web_id)
    user = await UserCRUD.get_or_create(
        session,
        telegram_id=telegram_id,
        username=f"web_{web_id[:8]}",
        full_name="کاربر وب",
    )
    if user.is_banned:
        raise HTTPException(
            status_code=403,
            detail=f"دسترسی شما مسدود شده است.{' دلیل: ' + user.ban_reason if user.ban_reason else ''}",
        )
    return WebIdentity(web_id, user)


# ---------------------------------------------------------------------------
# محدودیت نرخ (درون‌حافظه، به‌ازای IP)
# ---------------------------------------------------------------------------

_rate_buckets: dict[str, deque] = defaultdict(deque)


def check_rate_limit(request: Request) -> None:
    """سقف WEB_RATE_LIMIT_PER_MINUTE درخواست در دقیقه به‌ازای هر IP."""
    limit = settings.WEB_RATE_LIMIT_PER_MINUTE
    if limit <= 0:
        return
    client = request.client.host if request.client else "unknown"
    now = time.monotonic()
    bucket = _rate_buckets[client]
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= limit:
        raise HTTPException(
            status_code=429, detail="درخواست‌ها خیلی زیاد شد؛ یک دقیقه صبر کن و دوباره امتحان کن."
        )
    bucket.append(now)


# ---------------------------------------------------------------------------
# محدودیت تلاش ورود ادمین (درون‌حافظه، به‌ازای IP — وب تک‌ورکری اجرا می‌شه)
# ---------------------------------------------------------------------------

ADMIN_LOGIN_MAX_FAILURES = 5  # تلاش ناموفق در پنجره‌ی زیر = قفل
ADMIN_LOGIN_WINDOW_SECONDS = 600
ADMIN_LOGIN_LOCKOUT_SECONDS = 900

_login_failures: dict[str, deque] = defaultdict(deque)
_login_locked_until: dict[str, float] = {}


def _prune_login_state(now: float) -> None:
    """ورودی‌های منقضی رو پاک می‌کنه تا dict با IPهای جعلی بی‌نهایت رشد نکنه."""
    if len(_login_failures) < 10000 and len(_login_locked_until) < 10000:
        return
    for ip in list(_login_locked_until):
        if _login_locked_until[ip] <= now:
            del _login_locked_until[ip]
    for ip in list(_login_failures):
        bucket = _login_failures[ip]
        while bucket and now - bucket[0] > ADMIN_LOGIN_WINDOW_SECONDS:
            bucket.popleft()
        if not bucket and ip not in _login_locked_until:
            del _login_failures[ip]


def admin_login_retry_after(ip: str, now: Optional[float] = None) -> int:
    """ثانیه‌های باقی‌مونده‌ی قفل این IP؛ ۰ یعنی تلاش مجازه."""
    now = time.monotonic() if now is None else now
    locked_until = _login_locked_until.get(ip, 0.0)
    if locked_until > now:
        return max(1, int(locked_until - now) + 1)
    return 0


def record_admin_login_failure(ip: str, now: Optional[float] = None) -> int:
    """یه تلاش ناموفق ثبت می‌کنه؛ اگه به سقف رسید IP قفل می‌شه و
    مدت قفل (ثانیه) برمی‌گرده، وگرنه ۰."""
    now = time.monotonic() if now is None else now
    _prune_login_state(now)
    bucket = _login_failures[ip]
    while bucket and now - bucket[0] > ADMIN_LOGIN_WINDOW_SECONDS:
        bucket.popleft()
    bucket.append(now)
    if len(bucket) >= ADMIN_LOGIN_MAX_FAILURES:
        _login_locked_until[ip] = now + ADMIN_LOGIN_LOCKOUT_SECONDS
        bucket.clear()
        logger.warning(f"ورود ادمین وب از {ip} بعد از {ADMIN_LOGIN_MAX_FAILURES} تلاش ناموفق قفل شد.")
        return ADMIN_LOGIN_LOCKOUT_SECONDS
    return 0


def record_admin_login_success(ip: str) -> None:
    """ورود موفق: شمارنده و قفل این IP پاک می‌شه."""
    _login_failures.pop(ip, None)
    _login_locked_until.pop(ip, None)


def reset_admin_login_throttle() -> None:
    """فقط برای تست‌ها."""
    _login_failures.clear()
    _login_locked_until.clear()


# ---------------------------------------------------------------------------
# احراز هویت ادمین وب (کوکی امضاشده با HMAC، بدون وابستگی جدید)
# ---------------------------------------------------------------------------

ADMIN_SESSION_MAX_AGE_SECONDS = 12 * 3600


def _persisted_secret() -> Optional[str]:
    """کلید امضا از DATA_DIR/.web_signing_secret — اگه نبود می‌سازه (0600).

    بدون پایداری، هر ری‌استارت کلید عوض می‌شد و همه‌ی کوکی‌های هویت
    امضاشده باطل می‌شدن (کاربر وب = کاربر تازه، سهمیه/بن ریست)."""
    path = Path(settings.DATA_DIR) / ".web_signing_secret"
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    except OSError:
        pass
    candidate = secrets.token_hex(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, candidate.encode("ascii"))
        finally:
            os.close(fd)
        return candidate
    except FileExistsError:
        # پروسه‌ی دیگه‌ای همزمان ساخته — همون رو بخون
        try:
            existing = path.read_text(encoding="utf-8").strip()
            return existing if len(existing) >= 32 else None
        except OSError:
            return None
    except OSError:
        return None


def _signing_secret() -> str:
    """کلید امضای کوکی‌ها: WEB_SECRET_KEY، وگرنه کلید پایدار DATA_DIR،
    وگرنه (DATA_DIR غیرقابل‌نوشتن) کلید موقت هر-استارت."""
    global _cached_secret
    if settings.WEB_SECRET_KEY:
        return settings.WEB_SECRET_KEY
    if _cached_secret is None:
        _cached_secret = _persisted_secret()
        if _cached_secret is None:
            _cached_secret = secrets.token_hex(32)
            logger.warning(
                "WEB_SECRET_KEY ست نشده و کلید امضا تو DATA_DIR قابل ذخیره "
                "نیست؛ کوکی‌های وب/سشن ادمین بعد از ری‌استارت باطل می‌شن."
            )
    return _cached_secret


def _reset_signing_secret_cache() -> None:
    """فقط برای تست‌ها: کش کلید امضا رو خالی می‌کنه."""
    global _cached_secret
    _cached_secret = None


def _admin_secret() -> str:
    return _signing_secret()


def admin_enabled() -> bool:
    """پنل ادمین وب فقط وقتی فعاله که ADMIN_PASSWORD ست شده باشه."""
    return bool(settings.ADMIN_PASSWORD)


def create_admin_token() -> str:
    """توکن سشن ادمین: base64(timestamp + '.' + HMAC(timestamp))."""
    issued = str(int(time.time()))
    signature = hmac.new(
        _admin_secret().encode("utf-8"), issued.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    raw = f"{issued}.{signature}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def verify_admin_token(token: Optional[str]) -> bool:
    """اعتبارسنجی توکن سشن ادمین (امضا + انقضا)."""
    if not token or not admin_enabled():
        return False
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        issued, signature = raw.split(".", 1)
        expected = hmac.new(
            _admin_secret().encode("utf-8"), issued.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return False
        return (time.time() - int(issued)) < ADMIN_SESSION_MAX_AGE_SECONDS
    except Exception:
        return False


async def require_admin(
    nn_admin: Optional[str] = Cookie(default=None, alias=ADMIN_COOKIE_NAME),
) -> bool:
    """وابستگی FastAPI برای روت‌های ادمین: 401 اگه سشن معتبر نباشه."""
    if not admin_enabled():
        raise HTTPException(status_code=503, detail="پنل ادمین وب غیرفعال است (ADMIN_PASSWORD تنظیم نشده).")
    if not verify_admin_token(nn_admin):
        raise HTTPException(status_code=401, detail="نیاز به ورود ادمین است.")
    return True
