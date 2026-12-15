"""
چرخش بین چند اکانت اینستاگرام (چند فایل کوکی Netscape).

فایل‌ها:
  - INSTAGRAM_COOKIE_FILE                (مثلاً .../instagram.txt)
  - فایل دوم کنارش با پسوند «2»          (مثلاً .../instagram2.txt)
  - هر مسیر اضافه تو INSTAGRAM_COOKIE_FILES (با کاما جدا)
  - اگه هیچ‌کدوم نبود: COOKIES_FILE عمومی (اگه وجود داشته باشه)

هر درخواست از اکانت بعدی (round-robin) شروع می‌کنه تا بار پخش بشه. اگه یه
اکانت login_required / rate-limit / چالش خورد، یه ساعت کنار گذاشته می‌شه و
تلاش بعدی با اکانت بعدی انجام می‌شه.
"""
from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 3600
_bad: dict[str, float] = {}
_rr = itertools.count()
_lock = threading.Lock()


def secondary_path(primary: Optional[str]) -> Optional[str]:
    if not primary:
        return None
    root, ext = os.path.splitext(primary)
    return f"{root}2{ext or '.txt'}"


def configured_paths() -> list[str]:
    from bot.config import settings

    paths: list[str] = []
    primary = getattr(settings, "INSTAGRAM_COOKIE_FILE", None)
    if primary:
        paths += [primary, secondary_path(primary)]
    extra = getattr(settings, "INSTAGRAM_COOKIE_FILES", "") or ""
    paths += [p.strip() for p in extra.split(",") if p.strip()]
    seen: set[str] = set()
    out = []
    for p in paths:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _has_ig_session(path: str) -> bool:
    from utils.cookies_file import has_cookie

    return has_cookie(path, "sessionid", "instagram.com")


def pool_files() -> list[str]:
    # فقط فایل‌هایی که واقعاً sessionid اینستاگرام دارن؛ یه instagram.txt
    # بی‌سشن (کوکی ناشناس) نباید فایل عمومیِ سالم رو سایه بندازه.
    files = [
        p
        for p in configured_paths()
        if os.path.isfile(p) and os.path.getsize(p) > 0 and _has_ig_session(p)
    ]
    if not files:
        from bot.config import settings

        generic = getattr(settings, "COOKIES_FILE", None)
        if generic and os.path.isfile(generic) and _has_ig_session(generic):
            files = [generic]
    return files


def ordered(preferred: Optional[str] = None) -> list[str]:
    """فایل‌ها به ترتیب تلاش: سالم‌ها با چرخش، بعد کنارگذاشته‌ها (قدیمی‌ترین اول)."""
    files = pool_files()
    if not files:
        return [preferred] if preferred and os.path.isfile(preferred) else []
    now = time.time()
    with _lock:
        for p, t in list(_bad.items()):
            if now - t > COOLDOWN_SECONDS:
                _bad.pop(p, None)
        healthy = [p for p in files if p not in _bad]
        cooling = sorted((p for p in files if p in _bad), key=lambda p: _bad[p])
        if healthy:
            k = next(_rr) % len(healthy)
            healthy = healthy[k:] + healthy[:k]
    return healthy + cooling


def mark_bad(path: Optional[str], reason: str = "") -> None:
    if not path:
        return
    with _lock:
        _bad[path] = time.time()
    logger.warning(f"🍪 اکانت اینستاگرام ({os.path.basename(path)}) موقتاً کنار رفت: {reason[:120]}")


def mark_good(path: Optional[str]) -> None:
    if path:
        with _lock:
            _bad.pop(path, None)
