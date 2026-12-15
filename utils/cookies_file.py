"""
آپلود cookies.txt از پنل ادمین: اعتبارسنجی فرمت Netscape و ذخیره‌ی اتمیک.

فرمت Netscape (همونی که افزونه‌ی «Get cookies.txt LOCALLY» و
yt-dlp --cookies می‌فهمن): هر خط ۷ فیلد جداشده با TAB:
    domain  include_subdomains(TRUE/FALSE)  path  secure(TRUE/FALSE)  expiry  name  value
خط‌های خالی و کامنت (#) مجازن؛ «#HttpOnly_» پیشوند واقعیِ دامنه‌ست نه کامنت.
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field

MAX_COOKIE_FILE_BYTES = 1024 * 1024  # ۱ مگ - cookies.txt واقعی چند ده کیلوبایته


@dataclass
class CookieCheck:
    ok: bool
    count: int = 0
    domains: list[str] = field(default_factory=list)
    error: str = ""


def validate_netscape_cookies(data: bytes) -> CookieCheck:
    if not data:
        return CookieCheck(False, error="فایل خالیه.")
    if len(data) > MAX_COOKIE_FILE_BYTES:
        return CookieCheck(False, error="فایل خیلی بزرگه (بیشتر از ۱ مگابایت).")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return CookieCheck(False, error="فایل متنی UTF-8 نیست.")

    count = 0
    domains: set[str] = set()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip("\r")
        if not line.strip():
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.lstrip().startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            return CookieCheck(False, error=f"خط {lineno} فرمت Netscape نداره (باید ۷ ستون با TAB باشه).")
        domain, flag, _path, secure, expiry, name, _value = parts
        if not domain or not name:
            return CookieCheck(False, error=f"خط {lineno}: دامنه یا اسم کوکی خالیه.")
        if flag.upper() not in ("TRUE", "FALSE") or secure.upper() not in ("TRUE", "FALSE"):
            return CookieCheck(False, error=f"خط {lineno}: ستون‌های TRUE/FALSE نامعتبرن.")
        if expiry and not expiry.lstrip("-").isdigit():
            return CookieCheck(False, error=f"خط {lineno}: زمان انقضا عدد نیست.")
        count += 1
        domains.add(domain.lstrip("."))
    if count == 0:
        return CookieCheck(False, error="هیچ کوکی‌ای تو فایل پیدا نشد.")
    return CookieCheck(True, count=count, domains=sorted(domains))


def save_cookies_atomic(data: bytes, path: str) -> None:
    """می‌نویسه تو فایل موقت کنار مقصد و بعد rename - هیچ‌وقت yt-dlp یه فایل
    نیمه‌نوشته نمی‌بینه. دسترسی 600 چون کوکی سشن لاگین‌شده‌ست."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cookies-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def has_cookie(path: str, name: str, domain_suffix: str = "") -> bool:
    """آیا فایل Netscape کوکیِ `name` (با مقدار غیرخالی) برای دامنه‌ی
    خواسته‌شده داره؟ فقط اسم/دامنه خونده می‌شه، مقدار هیچ‌جا لاگ نمی‌شه."""
    try:
        with open(path, encoding="utf-8-sig", errors="ignore") as fh:
            for raw in fh:
                line = raw.rstrip("\r\n")
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif line.lstrip().startswith("#") or not line.strip():
                    continue
                parts = line.split("\t")
                if len(parts) != 7:
                    continue
                domain, _flag, _path, _secure, _expiry, cname, value = parts
                if cname != name or not value:
                    continue
                if domain_suffix and not domain.lstrip(".").endswith(domain_suffix):
                    continue
                return True
    except OSError:
        return False
    return False


def ytdlp_cookie_args(path: str | None) -> list[str]:
    """آرگومان --cookies برای yt-dlp، ولی روی یه کپی موقت از فایل.

    yt-dlp آخر کار jar رو تو همون فایلی که بهش دادی بازنویسی می‌کنه؛ اگه
    سایت سشن رو رد/چالش کرده باشه، sessionid از فایل اصلی پاک می‌شه و
    کوکی کاملی که ادمین آپلود کرده خراب می‌شه (اتفاق 2026-12-15). کپی
    موقت با اسم ثابت per-source ساخته و هر بار از اصل تازه می‌شه.
    """
    if not path or not os.path.isfile(path):
        return []
    import hashlib
    import shutil

    digest = hashlib.sha256(os.path.abspath(path).encode()).hexdigest()[:12]
    copy_path = os.path.join(tempfile.gettempdir(), f"nn-cookies-{digest}.txt")
    try:
        shutil.copyfile(path, copy_path)
        os.chmod(copy_path, 0o600)
    except OSError:
        return ["--cookies", path]
    return ["--cookies", copy_path]
