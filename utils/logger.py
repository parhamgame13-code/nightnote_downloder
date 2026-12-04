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


def redact_secrets(text: str) -> str:
    """توکن‌های بات تلگرام رو تو یه رشته با <BOT_TOKEN> جایگزین می‌کنه."""
    if not text:
        return text
    return _TOKEN_RE.sub(_REDACTED, text)


def _patch_record(record) -> None:
    record["message"] = redact_secrets(record["message"])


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
