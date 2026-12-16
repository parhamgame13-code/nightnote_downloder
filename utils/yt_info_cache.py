"""
کش کوتاه‌مدتِ داخل حافظه‌ی خروجی --dump-json یوتیوب برای دور زدن بات‌چکِ لحظه‌ی دانلود.

روی IP دیتاسنتر گاهی مرحله‌ی متادیتا (کارت اطلاعات/منوی کیفیت) موفقه ولی چند ثانیه
بعد خود دانلود با «Sign in to confirm you're not a bot» رد می‌شه (هر ۴ تلاش لفافه).
لینک‌های googlevideo داخل همون JSON هنوز معتبرن (چند ساعت)، پس yt-dlp با
--load-info-json بدون درخواست دوباره به player یوتیوب مستقیم از اون‌ها دانلود می‌کنه.

فقط یوتیوبِ غیر ۱۸+؛ فقط تو RAM (حداکثر چند مورد، ۵ ساعت)؛ فایل JSON فقط موقع
همین fallback داخل پوشه‌ی موقت همون job نوشته می‌شه که بعد از ارسال/خطا پاک می‌شه.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

_MAX = 4
_TTL = 5 * 3600
_STORE: dict[int, tuple[float, str]] = {}
_YT = ("youtube.com", "youtu.be", "youtube-nocookie.com")


def _is_yt(url: str) -> bool:
    return any(h in (url or "") for h in _YT)


def remember(job_id: int, url: str, info: dict) -> bool:
    try:
        from utils.adult_sites import is_adult_url
        if not _is_yt(url) or is_adult_url(url) or not info or not info.get("formats"):
            return False
        now = time.time()
        for k in [k for k, (t, _) in _STORE.items() if now - t > _TTL]:
            _STORE.pop(k, None)
        while len(_STORE) >= _MAX:
            _STORE.pop(min(_STORE, key=lambda k: _STORE[k][0]), None)
        _STORE[int(job_id)] = (now, json.dumps(info, separators=(",", ":"), ensure_ascii=False))
        return True
    except Exception:
        return False


def has(job_id: int) -> bool:
    v = _STORE.get(int(job_id))
    return bool(v and time.time() - v[0] <= _TTL)


def write_for(job_id: int, temp_dir) -> Optional[str]:
    """JSON رو تو پوشه‌ی موقت job می‌نویسه و مسیرش رو برمی‌گردونه (None اگه نبود)."""
    if not has(job_id):
        return None
    try:
        p = Path(temp_dir) / ".yt-info.json"
        p.write_text(_STORE[int(job_id)][1], encoding="utf-8")
        return str(p)
    except Exception:
        return None


def load_info_cmd(cmd: list[str], info_path: str) -> list[str]:
    """همون دستور دانلود، با --load-info-json به‌جای لینک (آخرین آرگومان)."""
    return [*cmd[:-1], "--load-info-json", info_path]


def forget(job_id: int) -> None:
    _STORE.pop(int(job_id), None)
