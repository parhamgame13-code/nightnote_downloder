"""
آرگومان‌های مشترک yt-dlp که از media-downloader پورت شدن:

  - impersonate کروم (فقط وقتی curl_cffi واقعاً نصبه - وگرنه yt-dlp با
    «Impersonate target not available» کل دانلود رو fail می‌کنه). تارگت با
    ImpersonateTarget.from_str("chrome") اعتبارسنجی می‌شه.
  - هدر Referer برابر origin خودِ لینک - خیلی از CDNها بدون Referer از همون
    سایت 403/404 می‌دن.
  - POT provider (bgutil-ytdlp-pot-provider) برای ضدبات یوتیوب. اگه
    YTDLP_POT_PROVIDER_URL خالی باشه هیچ آرگومانی اضافه نمی‌شه؛ اگه ست باشه
    ولی سرویس در دسترس نباشه، خود پلاگین فقط هشدار می‌ده و yt-dlp بدون توکن
    ادامه می‌ده (بی‌خطر).
  - فرمان ffmpeg برای «فقط آهنگ»: استخراج MP3 192k از ویدیوی دانلودشده.

همه‌چیز خالصه (بدون شبکه) تا تست بشه؛ worker/tasks.py و utils/metadata.py
مصرفش می‌کنن.
"""
from __future__ import annotations

import functools
import importlib.util
import os
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com", "youtube-nocookie.com")

# این‌ها extractor داخلیِ حساس به هدر/TLS دارن؛ Referer/impersonate سراسری
# روشون (به‌خاطر اینکه --add-header روی *همه‌ی* درخواست‌ها، حتی CDN ویدیو،
# اعمال می‌شه) بیشتر ضرر می‌زنه تا سود - همون منطق _IMPERSONATE_EXCLUDED_HOSTS
REFERER_EXCLUDED_HOSTS = YOUTUBE_HOSTS + ("instagram.com",)

MP3_BITRATE = "192k"


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def host_matches(url: str, domains) -> bool:
    host = _host(url)
    if not host:
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


def is_youtube(url: str) -> bool:
    return host_matches(url, YOUTUBE_HOSTS)


@functools.lru_cache(maxsize=1)
def curl_cffi_available() -> bool:
    return importlib.util.find_spec("curl_cffi") is not None


@functools.lru_cache(maxsize=1)
def impersonate_target() -> Optional[str]:
    """رشته‌ی تارگت impersonate برای CLI (مثلاً "chrome")، یا None وقتی
    curl_cffi/yt-dlp مناسب نصب نیست."""
    if not curl_cffi_available():
        return None
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget

        target = ImpersonateTarget.from_str("chrome")
        return str(target) if target else None
    except Exception:
        return None


def referer_for(url: str) -> Optional[str]:
    """origin خودِ لینک با / آخر - مثلاً https://www.example.com/"""
    try:
        p = urlparse(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return f"{p.scheme}://{p.netloc}/"


def referer_args(url: str) -> list[str]:
    if host_matches(url, REFERER_EXCLUDED_HOSTS):
        return []
    ref = referer_for(url)
    return ["--add-header", f"Referer:{ref}"] if ref else []


def pot_provider_args(url: str, base_url: Optional[str]) -> list[str]:
    """آرگومان extractor برای پلاگین bgutil (فقط یوتیوب و فقط اگه آدرس ست باشه)."""
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url or not is_youtube(url):
        return []
    return ["--extractor-args", f"youtubepot-bgutilhttp:base_url={base_url}"]


def resolve_cookie_file(specific: Optional[str], generic: Optional[str]) -> Optional[str]:
    """کوکی اختصاصی سایت (مثلاً INSTAGRAM_COOKIE_FILE) اگه ست باشه؛ وگرنه
    کوکی عمومی (COOKIES_FILE) فقط اگه فایلش واقعاً وجود داشته باشه."""
    if specific:
        return specific
    if generic and os.path.isfile(generic):
        return generic
    return None


def extra_ytdlp_args(url: str, *, pot_base_url: Optional[str] = None) -> list[str]:
    """Referer + POT؛ impersonate جدا (_impersonate_args) اضافه می‌شه."""
    return [*referer_args(url), *pot_provider_args(url, pot_base_url)]


def build_mp3_extract_cmd(src: Path, dst: Path, bitrate: str = MP3_BITRATE) -> list[str]:
    return [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-vn", "-map", "0:a:0?",
        "-c:a", "libmp3lame", "-b:a", bitrate,
        str(dst),
    ]


AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav", ".flac"}
TRANSIENT_EXTS = {".part", ".ytdl", ".tmp", ".jpg", ".jpeg", ".png", ".webp"}


def pick_downloaded_media(files: list[Path]) -> Optional[Path]:
    """بزرگ‌ترین فایل واقعی مدیا (نه .part/تامبنیل) تو پوشه‌ی job."""
    candidates = [f for f in files if f.is_file() and f.suffix.lower() not in TRANSIENT_EXTS]
    if not candidates:
        return None
    return max(candidates, key=lambda f: f.stat().st_size)


def extract_mp3(src: Path, timeout: int = 900) -> Optional[Path]:
    """از ویدیو (یا هر فایل صوتی/تصویری) یه MP3 192k می‌سازه. اگه خودش mp3 بود
    همون رو برمی‌گردونه. None یعنی ffmpeg موفق نشد (مثلاً فایل صدا نداشت)."""
    import subprocess

    if src.suffix.lower() == ".mp3":
        return src
    dst = src.with_suffix(".mp3")
    if dst == src:
        dst = src.with_name(src.stem + ".audio.mp3")
    try:
        res = subprocess.run(build_mp3_extract_cmd(src, dst), capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        try:
            dst.unlink()
        except OSError:
            pass
        return None
    try:
        src.unlink()  # فقط MP3 تو پوشه بمونه تا send_to_telegram فایل اشتباه برنداره
    except OSError:
        pass
    return dst
