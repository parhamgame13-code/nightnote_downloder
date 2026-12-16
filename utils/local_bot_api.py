"""
کمکی‌های Local Bot API Server (telegram-bot-api در حالت --local).

۱) logOut از سرور ابری: طبق مستندات رسمی تلگرام
   (core.telegram.org/bots/api#logout) قبل از اولین استفاده از سرور محلی،
   بات *باید* یک بار از api.telegram.org لاگ‌اوت بشه؛ وگرنه تضمینی نیست
   آپدیت‌ها به سرور محلی برسن. این کار idempotent انجام می‌شه: بعد از
   موفقیت یه فایل نشانگر (بر اساس هش توکن، نه خود توکن) نوشته می‌شه و دفعه‌های
   بعد دیگه درخواستی زده نمی‌شه. اگه ابر 401 بده (یعنی قبلاً لاگ‌اوت شده)،
   با getMe روی سرور محلی تأیید و نشانگر نوشته می‌شه.

   نکته: بعد از logOut تا ۱۰ دقیقه نمی‌شه دوباره به سرور ابری وصل شد.

۲) پاک‌سازی امن پوشه‌ی سرور محلی: فقط فایل‌های رسانه‌ای (عمق ۳ به بعد:
   <dir>/<token>/<videos|documents|...>/file) پاک می‌شن؛ دیتابیس‌های داخلی
   خودِ سرور (td.binlog، tqueue.binlog و ...) که تو عمق ۱ و ۲ هستن هرگز
   لمس نمی‌شن - پاک شدن‌شون وضعیت سرور رو خراب می‌کرد.

CLI (برای اسکریپت نصب):
    python -m utils.local_bot_api ensure-logout   # کد خروج 0 = آماده
    python -m utils.local_bot_api check-local     # getMe روی سرور محلی
"""
from __future__ import annotations

import asyncio
import hashlib
import sys
from pathlib import Path
from typing import Iterator, Optional

import httpx

CLOUD_API_URL = "https://api.telegram.org"
_INTERNAL_SUFFIXES = (".binlog", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".db")


def _marker_path(marker_dir: Path, token: str) -> Path:
    digest = hashlib.sha256(token.encode()).hexdigest()[:16]
    return marker_dir / f".cloud_logout_{digest}"


def is_logged_out(token: str, marker_dir: Path) -> bool:
    return _marker_path(Path(marker_dir), token).exists()


def clear_logout_marker(token: str, marker_dir: Path) -> None:
    """وقتی بات به سرور ابری برمی‌گرده، نشانگر پاک می‌شه تا دفعه‌ی بعدِ
    روشن‌کردن Local Bot API دوباره logOut انجام بشه."""
    try:
        _marker_path(Path(marker_dir), token).unlink()
    except FileNotFoundError:
        pass


def _write_marker(token: str, marker_dir: Path) -> bool:
    try:
        marker_dir = Path(marker_dir)
        marker_dir.mkdir(parents=True, exist_ok=True)
        _marker_path(marker_dir, token).write_text("ok\n")
        return True
    except OSError:
        return False


async def _call(client: httpx.AsyncClient, base: str, token: str, method: str) -> tuple[Optional[int], dict]:
    try:
        resp = await client.post(f"{base.rstrip('/')}/bot{token}/{method}")
    except httpx.HTTPError:
        return None, {}
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


async def local_get_me(token: str, local_url: str, timeout: float = 15.0) -> Optional[str]:
    """getMe روی سرور محلی؛ یوزرنیم بات یا None."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        status, data = await _call(client, local_url, token, "getMe")
    if status == 200 and data.get("ok"):
        return (data.get("result") or {}).get("username") or "unknown"
    return None


async def ensure_cloud_logout(
    token: str,
    local_url: str,
    marker_dir: Path,
    cloud_url: str = CLOUD_API_URL,
    timeout: float = 20.0,
) -> str:
    """
    برمی‌گردونه:
      "already"     - قبلاً انجام شده (نشانگر هست)
      "logged_out"  - همین الان logOut موفق بود
      "confirmed"   - ابر 401 داد (قبلاً لاگ‌اوت شده) و سرور محلی getMe رو تأیید کرد
      "failed"      - نه logOut موفق شد نه سرور محلی بات رو شناخت
    """
    marker_dir = Path(marker_dir)
    if is_logged_out(token, marker_dir):
        return "already"

    # اول سرور محلی: اگه بات رو قبول نکنه (مثلاً API_ID_PUBLISHED_FLOOD)، از ابر لاگ‌اوت
    # نمی‌کنیم - وگرنه بات هم روی محلی و هم (تا ۱۰ دقیقه) روی ابر از کار می‌افته.
    if not await local_get_me(token, local_url):
        return "failed"
    async with httpx.AsyncClient(timeout=timeout) as client:
        status, data = await _call(client, cloud_url, token, "logOut")
    _write_marker(token, marker_dir)
    if status == 200 and data.get("ok"):
        return "logged_out"
    return "confirmed"  # ابر قبلاً لاگ‌اوت بوده (401/400) و سرور محلی بات رو می‌شناسه


def iter_deletable_media_files(bot_api_dir: Path) -> Iterator[Path]:
    """فایل‌های رسانه‌ای سرور محلی که پاک‌کردن‌شون امنه (عمق ≥ ۳)."""
    base = Path(bot_api_dir)
    if not base.is_dir():
        return
    for token_dir in base.iterdir():
        if not token_dir.is_dir() or token_dir.is_symlink():
            continue
        for sub in token_dir.iterdir():
            if not sub.is_dir() or sub.is_symlink():
                continue
            for path in sub.rglob("*"):
                if path.is_symlink() or not path.is_file():
                    continue
                if path.name.endswith(_INTERNAL_SUFFIXES):
                    continue
                yield path


def _main(argv: list[str]) -> int:
    from bot.config import settings

    cmd = argv[1] if len(argv) > 1 else "ensure-logout"
    token = settings.BOT_TOKEN
    if cmd == "check-local":
        username = asyncio.run(local_get_me(token, settings.LOCAL_BOT_API_URL))
        if username:
            print(f"OK:{username}")
            return 0
        print("FAIL")
        return 1
    if cmd == "ensure-logout":
        result = asyncio.run(
            ensure_cloud_logout(token, settings.LOCAL_BOT_API_URL, Path(settings.DATA_DIR))
        )
        print(result)
        return 0 if result != "failed" else 1
    if cmd == "clear-marker":
        clear_logout_marker(token, Path(settings.DATA_DIR))
        print("cleared")
        return 0
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
