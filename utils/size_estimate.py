"""
تخمین حجم هر کیفیت قبل از دانلود (از خروجی yt-dlp --dump-json، بدون دانلود هیچ بایتی).

چرا: فایل ۳ گیگی پورن‌هاب با سقف ۲۰۰ مگ تا وسط دانلود رفت و کانتینر رو کشت. حالا قبل از
شروع، حجم کیفیت انتخاب‌شده تخمین زده می‌شه و اگه از سقف بیشتر بود اصلاً شروع نمی‌شه و
کیفیت‌هایی که جا می‌شن به کاربر نشون داده می‌شن.

حجم هر فرمت: filesize → filesize_approx → tbr(kbps) × مدت. انتخاب فرمت مثل دستور خودِ
worker: «bv*[height<=H]+ba/b[height<=H]» با ترجیح h264/aac (-S vcodec:h264,acodec:aac).
"""
from __future__ import annotations

import time
from typing import Optional

QUALITY_MAX_HEIGHT: dict[str, Optional[int]] = {
    "best": None, "1080p": 1080, "720p": 720, "480p": 480, "360p": 360, "240p": 240, "video_note": 720,
}
VIDEO_QUALITIES = ("best", "1080p", "720p", "480p", "360p", "240p")
# یه کم حاشیه برای سربار کانتینر MP4 بعد از ادغام
OVERHEAD = 1.02


def format_bytes(f: dict, duration: Optional[float]) -> Optional[int]:
    for k in ("filesize", "filesize_approx"):
        v = f.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    tbr = f.get("tbr") or ((f.get("vbr") or 0) + (f.get("abr") or 0)) or None
    if tbr and duration:
        return int(float(tbr) * 1000 / 8 * float(duration))
    return None


def _has_video(f: dict) -> bool:
    vc = f.get("vcodec")
    if vc == "none":
        return False
    if vc:
        return True
    return bool(f.get("height") or f.get("width"))


def _has_audio(f: dict) -> bool:
    ac = f.get("acodec")
    if ac == "none":
        return False
    if ac:
        return True
    # HLS ترکیبی‌ها گاهی acodec ندارن؛ فرمت ویدیوییِ بدون اطلاعات کدک صدا رو ترکیبی فرض کن
    return _has_video(f) and f.get("vcodec") in (None, "")


def _is_h264(f: dict) -> bool:
    return str(f.get("vcodec") or "").startswith(("avc", "h264"))


def _vkey(f: dict):
    return (1 if _is_h264(f) else 0, f.get("height") or 0, f.get("tbr") or 0)


def _akey(f: dict):
    ac = str(f.get("acodec") or "")
    return (1 if ac.startswith(("mp4a", "aac")) else 0, f.get("abr") or f.get("tbr") or 0)


def estimate_bytes(info: dict, quality: str) -> Optional[int]:
    """حجم تخمینی فایل نهایی برای یه کیفیت؛ None یعنی معلوم نیست (دانلود با نگهبان حین کار)."""
    if not isinstance(info, dict):
        return None
    duration = info.get("duration")
    formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
    if not formats:
        b = format_bytes(info, duration)
        return int(b * OVERHEAD) if b else None
    formats = [f for f in formats if str(f.get("protocol") or "") not in ("mhtml",) and f.get("ext") != "mhtml"]
    audio_only = [f for f in formats if _has_audio(f) and not _has_video(f)]
    if quality in ("audio", "mp3v"):
        if not audio_only:
            return None
        b = format_bytes(max(audio_only, key=_akey), duration)
        return int(b * OVERHEAD) if b else None
    maxh = QUALITY_MAX_HEIGHT.get(quality)
    videos = [f for f in formats if _has_video(f) and (maxh is None or (f.get("height") or 0) <= maxh)]
    if not videos:
        return None
    best = max(videos, key=_vkey)
    vb = format_bytes(best, duration)
    if vb is None:
        return None
    if not _has_audio(best) and audio_only:
        ab = format_bytes(max(audio_only, key=_akey), duration)
        if ab is None:
            return None
        vb += ab
    return int(vb * OVERHEAD)


def size_table(info: dict) -> dict[str, Optional[int]]:
    return {q: estimate_bytes(info, q) for q in (*VIDEO_QUALITIES, "audio")}


def fitting_qualities(table: dict, cap_bytes: int) -> list[str]:
    """کیفیت‌های ویدیویی‌ای که حجمشون معلومه و زیر سقف‌ان، از بالا به پایین. اگه دو برچسب
    به یه فرمت می‌رسن (مثلاً 360p وقتی سایت فقط 240p داره) برچسب پایین‌تر (واقعی) می‌مونه."""
    picked: dict = {}
    for q in reversed(VIDEO_QUALITIES[1:]):
        b = table.get(q)
        if b is not None and b <= cap_bytes and b not in picked:
            picked[b] = q
    return [q for q in VIDEO_QUALITIES[1:] if q in picked.values()]


def human_mb(b: Optional[int]) -> str:
    if b is None:
        return "?"
    mb = b / (1024 * 1024)
    return f"{mb / 1024:.1f} گیگ" if mb >= 1024 else f"{mb:.0f} مگ"


# --- کش موقتِ داخل حافظه (فقط عدد، نه لینک/عنوان؛ برای ۱۸+ هم امنه) -----------------
_HINTS: dict[int, tuple[float, dict]] = {}
_TTL = 6 * 3600


def remember(job_id: int, info: dict) -> dict:
    now = time.time()
    for k in [k for k, (t, _) in _HINTS.items() if now - t > _TTL]:
        _HINTS.pop(k, None)
    table = size_table(info)
    _HINTS[int(job_id)] = (now, table)
    return table


def hints(job_id: int) -> Optional[dict]:
    v = _HINTS.get(int(job_id))
    if not v or time.time() - v[0] > _TTL:
        return None
    return v[1]


def check(job_id: int, quality: str, cap_mb: int, room_bytes: Optional[int] = None) -> tuple[bool, Optional[int], list[str]]:
    """(اجازه‌ی شروع؟, حجم تخمینی, کیفیت‌های مناسب). بدون تخمین → اجازه (نگهبان حین دانلود).

    room_bytes: فضای خالی سهمیه‌ی دیسک (utils/disk_guard)؛ ادغام/remux موقتاً ~۲ برابر فایل
    نهایی جا می‌گیره، پس سقف مؤثر = min(سقف حجم، نصف فضای خالی)."""
    table = hints(job_id)
    if not table or cap_mb is None:
        return True, None, []
    est = table.get(quality)
    cap = effective_cap_bytes(cap_mb, room_bytes)
    if est is None or est <= cap:
        return True, est, []
    return False, est, fitting_qualities(table, cap)


def effective_cap_bytes(cap_mb: int, room_bytes: Optional[int] = None) -> int:
    cap = int(cap_mb) * 1024 * 1024
    if room_bytes is not None:
        cap = min(cap, room_bytes // 2)
    return cap
