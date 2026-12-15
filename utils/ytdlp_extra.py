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


def geo_proxy_args(url: str, proxy: Optional[str], domains: str) -> list[str]:
    """--proxy برای دامنه‌هایی که IP سرور رو منطقه‌ای بلاک می‌کنن (اگه GEO_PROXY ست باشه)."""
    proxy = (proxy or "").strip()
    if not proxy:
        return []
    doms = [d.strip().lower() for d in (domains or "").split(",") if d.strip()]
    if doms and host_matches(url, doms):
        return ["--proxy", proxy]
    return []


def build_mp3_extract_cmd(src: Path, dst: Path, bitrate: str = MP3_BITRATE) -> list[str]:
    return [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src),
        "-vn", "-map", "0:a:0?",
        "-c:a", "libmp3lame", "-b:a", bitrate,
        str(dst),
    ]


AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".opus", ".ogg", ".wav", ".flac"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".3gp", ".ts", ".flv", ".wmv"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
# پسوندهای موقت/ناقص و سایدکارهایی که هیچ‌وقت خودِ فایل دانلودشده نیستن.
# (عکس‌ها این‌جا نیستن: برای جاب عکسی خودِ عکس فایل اصلیه؛ تامبنیل کنار
# ویدیو با expected_exts و رتبه‌بندی مدیا کنار گذاشته می‌شه.)
TRANSIENT_EXTS = {
    ".part", ".ytdl", ".tmp", ".temp", ".download", ".crdownload",
    ".aria2", ".!qb", ".opdownload",
}
SIDECAR_EXTS = {".json", ".description", ".srt", ".vtt", ".ass", ".lrc", ".nfo"}


def _is_transient_name(name: str) -> bool:
    """نام‌های ناقص yt-dlp/دانلودرها: file.mp4.part، file.part-Frag3،
    file.f137.mp4.part، file.mp4.ytdl و مشابه - نه فقط پسوند نهایی."""
    lower = name.lower()
    if ".part" in lower or ".ytdl" in lower:
        return True
    return Path(lower).suffix in TRANSIENT_EXTS


def pick_downloaded_media(
    files: list[Path], expected_exts: Optional[set] = None
) -> Optional[Path]:
    """بهترین فایل کاملِ دانلودشده تو پوشه‌ی job (audit 20).

    قبلاً caller اولین فایل پوشه رو برمی‌داشت و .part ناقص می‌تونست جای
    فایل واقعی ارسال بشه. حالا: فایل‌های موقت/ناقص و سایدکار و صفر‌بایتی
    حذف می‌شن؛ بین بقیه اول پسوند موردانتظار (اگه caller گفته)، بعد
    مدیای واقعی (ویدیو/صدا/عکس)، و در نهایت بزرگ‌ترین فایل برنده‌ست.
    اگه فقط فایل ناقص مونده باشه None برمی‌گرده تا caller خطا بده، نه
    اینکه فایل ناقص بفرسته."""
    candidates = []
    for f in files:
        try:
            if not f.is_file() or f.stat().st_size <= 0:
                continue
        except OSError:
            continue
        if _is_transient_name(f.name):
            continue
        suffix = f.suffix.lower()
        if suffix in SIDECAR_EXTS and not (expected_exts and suffix in expected_exts):
            continue
        candidates.append(f)
    if not candidates:
        return None

    def _rank(f: Path):
        suffix = f.suffix.lower()
        expected = 1 if expected_exts and suffix in expected_exts else 0
        # ویدیو/صدا بالاتر از عکس (تامبنیل/کاور کنار مدیا نباید برنده بشه)؛
        # برای جاب عکسی expected خودش عکس رو بالا میاره
        if suffix in (VIDEO_EXTS | AUDIO_EXTS):
            media = 2
        elif suffix in IMAGE_EXTS:
            media = 1
        else:
            media = 0
        return (expected, media, f.stat().st_size)

    return max(candidates, key=_rank)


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
