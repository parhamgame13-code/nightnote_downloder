import logging
import re
import sys

from loguru import logger

# توکن بات (123456789:AA...) هر جا تو یه پیام لاگ بیاد - URL فایل تلگرام
# (/file/bot<token>/...)، مسیر Local Bot API Server
# (/var/lib/telegram-bot-api/<token>/...)، پیام خطای httpx/aiohttp و... -
# قبل از نوشته‌شدن تو کنسول/فایل ماسک می‌شه. لاگ‌ها معمولاً برای دیباگ
# دست‌به‌دست می‌شن و توکنِ لو رفته یعنی کنترل کامل بات.
_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")
_REDACTED = "<BOT_TOKEN>"

# توکن لینک مستقیم تو URL/مسیر فایل: /dl/<token>/<filename> — داشتن لینک
# یعنی دسترسی به فایل، پس توکنش نباید تو لاگ بیفته.
_DL_TOKEN_RE = re.compile(r"(/dl/)[A-Za-z0-9_-]{8,}(?=/)")
# کلیدهای API با فرمت شناخته‌شده (OpenAI/Anthropic/Google/GitHub/Slack و...)
_API_KEY_RE = re.compile(
    r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/-]{8,}={0,2}")
# مقدارهای حساس به‌صورت key=value / key: value / "key": "value" / ?key=value
# (token=... تو لاگ تمدید لینک، api_key تو URL سرویس‌ها، secret/password و...)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token"
    r"|token|secret|password|passwd|authorization)"
    r"(\s*[\"']?\s*[=:]\s*[\"']?)[^\s\"',;&)\]]{4,}"
)


def mask_token(token: str) -> str:
    """نمایش امن یه توکن تو لاگ: فقط چند کاراکتر اول (برای ردیابی)، نه کلش."""
    token = str(token or "")
    if len(token) <= 4:
        return "***" if token else ""
    return f"{token[:4]}…***"


def redact_secrets(text: str) -> str:
    """رازها رو تو یه رشته ماسک می‌کنه: توکن بات تلگرام، توکن لینک مستقیم
    (/dl/<token>/...)، کلیدهای API شناخته‌شده، Bearer و مقدارهای
    token=/api_key=/secret= و مشابهش."""
    if not text:
        return text
    text = _TOKEN_RE.sub(_REDACTED, text)
    text = _DL_TOKEN_RE.sub(r"\g<1><DL_TOKEN>", text)
    text = _API_KEY_RE.sub("<API_KEY>", text)
    text = _BEARER_RE.sub(r"\g<1><TOKEN>", text)
    text = _KV_SECRET_RE.sub(r"\g<1>\g<2><REDACTED>", text)
    # ۱۸+: URL سایت‌های بزرگسال → adult#<hash>، عنوان‌های دیده‌شده → [redacted]
    try:
        from utils.adult_privacy import redact_text
        text = redact_text(text)
    except Exception:
        pass
    return text


def _patch_record(record) -> None:
    record["message"] = redact_secrets(record["message"])
    # متن exception (traceback) هم ممکنه URL/عنوان بزرگسال یا توکن داشته باشه
    exc = record.get("exception")
    if exc is not None and getattr(exc, "value", None) is not None:
        try:
            raw = str(exc.value)
            clean = redact_secrets(raw)
            if clean != raw:
                record["exception"] = exc._replace(
                    type=RuntimeError, value=RuntimeError(f"{exc.type.__name__}: {clean}")
                )
        except Exception:
            pass


class _RedactingFilter(logging.Filter):
    """همون ماسک برای لاگرهای stdlib (celery/aiogram/httpx)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        redacted = redact_secrets(msg)
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        return True


def _harden_stdlib_logging() -> None:
    # httpx در سطح INFO هر درخواست رو با URL کامل لاگ می‌کنه
    # ("HTTP Request: GET https://api.telegram.org/bot<token>/...") و Celery
    # لاگر ریشه رو روی INFO می‌ذاره - پس بدون این، توکن تو run_worker.log
    # می‌افتاد.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    redactor = _RedactingFilter()
    root = logging.getLogger()
    if not any(isinstance(f, _RedactingFilter) for f in root.filters):
        root.addFilter(redactor)
    for handler in root.handlers:
        if not any(isinstance(f, _RedactingFilter) for f in handler.filters):
            handler.addFilter(redactor)


def setup_logger():
    logger.remove()  # حذف handler پیش‌فرض
    logger.configure(patcher=_patch_record)
    _harden_stdlib_logging()

    try:
        from bot.config import settings
        level = getattr(settings, "LOG_LEVEL", "INFO") or "INFO"
    except Exception:
        level = "INFO"

    # Console
    logger.add(
        sys.stderr,
        level=level,
        format="<green>{time:HH:mm:ss}</green> | <level>{level}</level> | <cyan>{name}:{line}</cyan> | {message}",
        colorize=True,
        # diagnose=True مقدار متغیرهای محلی (از جمله توکن/رمزها) رو تو
        # traceback چاپ می‌کنه - تو پروداکشن خاموش
        diagnose=False,
    )

    try:
        # فایل لاگ روزانه
        logger.add(
            "logs/bot_{time:YYYY-MM-DD}.log",
            rotation="00:00",
            retention="30 days",
            level=level,
            encoding="utf-8",
            format="{time:HH:mm:ss} | {level} | {name}:{line} | {message}",
            diagnose=False,
        )

        # فایل خطا جدا
        logger.add(
            "logs/errors_{time:YYYY-MM-DD}.log",
            rotation="00:00",
            retention="60 days",
            level="ERROR",
            encoding="utf-8",
            backtrace=True,
            diagnose=False,
        )
    except OSError:
        # فایل‌سیستم read-only (مثلاً Hostless): فقط کنسول
        pass
