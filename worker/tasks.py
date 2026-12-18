"""
Tasks برای Celery - دانلود و پردازش فایل‌ها
"""
import os
from utils.ytdlp_bin import YTDLP_CMD
from utils.cookies_file import ytdlp_cookie_args
import sys
import re
import json
import html
import time
import shutil
import asyncio
import contextlib
import subprocess
from collections import namedtuple
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from typing import Optional

import httpx
from loguru import logger
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import (
    FSInputFile,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReactionTypeEmoji,
    InputMediaPhoto,
    InputMediaVideo,
)

# InputRichMessage فقط تو aiogram 3.30.0+ اضافه شده. سرور فعلاً aiogram==3.29.1
# نصب داره (یا requirements.txt آپدیت نشده) که این تایپ رو نداره و باعث
# ImportError و کرش کل بات/ورکر/بیت موقع استارت می‌شد. این ایمپورت رو
# اختیاری می‌کنیم: اگه موجود بود استفاده می‌کنیم، وگرنه بی‌صدا با فال‌بک
# HTML قدیمی کار می‌کنیم (که _status_text و _StatusUpdater از قبل ساپورتش
# می‌کنن).
try:
    from aiogram.types import InputRichMessage
    RICH_MESSAGE_SUPPORTED = True
except ImportError:
    InputRichMessage = None
    RICH_MESSAGE_SUPPORTED = False
    logger.warning(
        "InputRichMessage تو نسخه‌ی نصب‌شده‌ی aiogram موجود نیست "
        "(نیاز به aiogram>=3.30.0) - نوار وضعیت با فال‌بک HTML قدیمی کار می‌کنه."
    )

from celery.signals import worker_process_init

from worker.celery_app import celery_app
from bot.config import settings, build_bot_session
from bot.premium_emoji_middleware import PremiumEmojiRequestMiddleware
from db.session import async_session_maker
from db.crud import DownloadJobCRUD, BotConfigCRUD, FileCacheCRUD, DownloadStatsCRUD, UserCRUD
from db.models import DownloadStatus, FileType
from utils.link_detector import SiteType
from utils.error_classifier import classify_download_error
from utils.fast_download import (
    FileTooLarge, download_dir_exceeds, snapshot_file_sizes,
    ytdlp_max_filesize_args,
)
from utils.url_safety import url_is_safe_to_fetch
from utils.filename import safe_upload_filename
from utils.cache_key import get_cache_hash
from utils.apk_downloader import resolve_apkpure_download
from utils.cloud_downloader import (
    resolve_pixeldrain, resolve_gofile, resolve_dropbox, resolve_filelu,
    resolve_mediafire, resolve_google_drive, download_mega_file,
)
from utils.texts import get_text
from utils.ytdlp_extra import (
    extra_ytdlp_args, impersonate_target, resolve_cookie_file, extract_mp3, pick_downloaded_media,
)
from utils.adult_sites import is_adult_url
from utils.button_style import ButtonStyleFallbackMiddleware
from utils.janitor import has_free_space, human_size, find_orphan_entries, remove_entries
from utils.rich_slideshow import build_slideshow_rich_message
from worker import concurrency


# نکته‌ی مهم: قبلاً `bot` همینجا موقع import ماژول ساخته می‌شد. چون Celery
# با pool پیش‌فرض (prefork) با os.fork() پروسه‌های worker رو می‌سازه، اون
# session/connection async (httpx) که موقع import در پروسه‌ی پدر ساخته
# می‌شد، بعد از fork به پروسه‌های فرزند کپی می‌شد. asyncio/سوکت‌های async
# فورک-سیف نیستن، پس ارسال فایل نهایی (bot.send_document/send_video/...)
# توی worker های فرزند سایلنت fail می‌کرد یا هنگ می‌کرد -> retry سه‌باره
# -> شکست بی‌صدا (حتی پیام خطا هم چون از همین bot خراب استفاده می‌کرد
# نمی‌رسید). راه‌حل: bot رو بعد از fork، جدا داخل هر پروسه‌ی worker بساز.
bot: Bot = None  # type: ignore[assignment]  # بعد از fork توسط _init_worker_bot ساخته می‌شه


@worker_process_init.connect
def _init_worker_bot(**kwargs):
    global bot
    bot = Bot(token=settings.BOT_TOKEN, session=build_bot_session())
    bot.session.middleware(PremiumEmojiRequestMiddleware())
    bot.session.middleware(ButtonStyleFallbackMiddleware())

# تارگت impersonate برای yt-dlp (نیازمند نصب curl_cffi - به requirements.txt اضافه شد)
# روی "chrome" ثابت گذاشتیم چون رایج‌ترین و پایدارترین تارگتیه که curl_cffi پشتیبانی می‌کنه
# برای دور زدن سایت‌هایی مثل PornHub که TLS fingerprint چک می‌کنن
IMPERSONATE_TARGET = "chrome"

# دامنه‌هایی که impersonate روشون *نباید* اعمال بشه.
# یوتیوب/یوتیوب‌میوزیک extractor داخلی خودشون رو دارن و impersonate کردن TLS fingerprint
# باعث می‌شه درخواست‌ها با چالش ضدبات گیر کنن یا تا سقف timeout معطل بمونن بدون خطای واضح.
# اینستاگرام هم اضافه شد: تست دستی روی سرور نشون داد بدون --impersonate (یعنی با
# urllib معمولی) دانلود موفقه، ولی با impersonate chrome (curl_cffi) اکسترکتور/API
# اینستاگرام fail می‌کنه - احتمالاً TLS fingerprint جعلی با سشن کوکی‌محورشون جور
# درنمیاد و به‌عنوان سشن نامعتبر/چالش رد می‌شه.
_IMPERSONATE_EXCLUDED_HOSTS = (
    "youtube.com", "youtu.be", "music.youtube.com",
    "instagram.com",
)


def _impersonate_args(url: str) -> list[str]:
    """آرگومان‌های --impersonate رو فقط برای سایت‌هایی که واقعاً بهش نیاز دارن برمی‌گردونه.
    برای یوتیوب خالی برمی‌گردونه."""
    if any(host in url for host in _IMPERSONATE_EXCLUDED_HOSTS):
        return []
    # بدون curl_cffi، yt-dlp با «Impersonate target not available» کل دانلود رو
    # fail می‌کنه - پس فقط وقتی واقعاً در دسترسه (ImpersonateTarget.from_str)
    target = impersonate_target()
    if not target:
        return []
    return ['--impersonate', target or IMPERSONATE_TARGET]


# کیفیت «🎵 فقط آهنگ» کارت اطلاعات: ویدیو (تا 720p) دانلود و بعد با ffmpeg
# MP3 192k ازش استخراج می‌شه - برای تیک‌تاک/ریلز خیلی مطمئن‌تر از مانیفست‌های
# صوتی جدا (که مثلاً تیک‌تاک باهاشون خطای 10101 می‌ده).
MP3_FROM_VIDEO_QUALITY = "mp3v"
MP3_FROM_VIDEO_FORMAT = "b[height<=720]/bv*[height<=720]+ba/b/bv*+ba"


def _extra_args(url: str) -> list[str]:
    """Referer (origin خودِ لینک) + POT provider یوتیوب + کوکی عمومیِ آپلودی
    ادمین (فقط برای سایت‌هایی که منطق کوکی اختصاصی خودشون رو ندارن)."""
    args = extra_ytdlp_args(url, pot_base_url=settings.YTDLP_POT_PROVIDER_URL)
    if is_adult_url(url):
        # ۱۸+: هیچ کش yt-dlp (~/.cache/yt-dlp) روی دیسک
        args += ["--no-cache-dir"]
    is_special = any(h in url for h in _IMPERSONATE_EXCLUDED_HOSTS)
    generic_cookie = resolve_cookie_file(None, settings.COOKIES_FILE)
    if generic_cookie and not is_special:
        args += ytdlp_cookie_args(generic_cookie)
    from utils.ytdlp_extra import geo_proxy_args
    _geo = geo_proxy_args(url, getattr(settings, "GEO_PROXY", None), getattr(settings, "GEO_PROXY_DOMAINS", ""))
    args += _geo
    if _geo:
        # سرور CDN پورن‌هاب از پشت پروکسی برای هر اتصال فقط ~۱.۴MB/s می‌ده (خودِ تونل
        # ~۱۴MB/s جا داره) - دانلود موازی تکه‌های HLS: تست ۵۱MB از ۴۷ ثانیه به ۱۲ ثانیه
        _n = getattr(settings, "GEO_PROXY_FRAGMENTS", 8)
    else:
        # بقیه‌ی سایت‌ها (HLS/DASH تکه‌ای مثل دیلی‌موشن/TED/توییتر): پیش‌فرض 4
        _n = getattr(settings, "YTDLP_FRAGMENTS", 4)
    try:
        _n = int(_n or 1)
    except (TypeError, ValueError):
        _n = 1
    if _n > 1:
        args += ["--concurrent-fragments", str(_n)]
    return args


def _is_youtube_url(url: str) -> bool:
    """تشخیص می‌ده لینک از دامنه‌های یوتیوب (عادی/کوتاه/میوزیک) هست یا نه،
    برای فعال کردن retry با player_client جایگزین بعد از خطای 403."""
    return any(host in url for host in ("youtube.com", "youtu.be"))


_CAPTION_TITLE_MAX_CHARS = 80


def _build_caption_header_and_body(job) -> tuple[str, str]:
    """هدرِ بولدِ caption (safe_title) و بدنه‌ی توضیحات (caption_body) رو باهم
    می‌سازه و برمی‌گردونه.

    چرا باهم؟ چون تیک‌تاک/پینترست (و مشابه‌ها) اصلاً مفهوم «عنوان کوتاه»
    ندارن - چیزی که به‌عنوان title از این سایت‌ها می‌رسه (مثلاً title از
    tikwm.com، یا title از API پینترست) در واقع کپشن کاملِ پسته، که می‌تونه
    صدها کاراکتر و پر از هشتگ باشه. قبلاً این متن کامل عیناً تو هدر بولدِ
    caption (<b>...</b>) می‌رفت - یه دیوار متن بولدِ زشت/بی‌ریخت، دقیقاً همون
    «مشکل کپشن» که تو تیک‌تاک و پینترست دیده می‌شد. حالا هدر رو کوتاه
    می‌کنیم و مطمئن می‌شیم متنِ کامل (چه از description بیاد چه خودِ title
    طولانی باشه) جایی تو بدنه از دست نره."""
    from utils.filename import decode_name, title_from_url
    # عنوان/اسمِ URL-encode شده (%D8%B3...) هیچ‌وقت خام تو کپشن نمی‌ره
    # لینک مستقیمِ بی‌عنوان (مثلاً قسمت سریال) → عنوان از اسم فایلِ لینک
    raw_title = (decode_name(job.title) or title_from_url(getattr(job, "url", "")) or "بدون عنوان").strip()
    if len(raw_title) > _CAPTION_TITLE_MAX_CHARS:
        short_title = raw_title[:_CAPTION_TITLE_MAX_CHARS].rstrip() + "…"
    else:
        short_title = raw_title
    safe_title = html.escape(short_title)

    description = (job.description or "").strip()
    header_was_truncated = short_title != raw_title

    if description and description != raw_title:
        # توضیحاتِ جدا از title داریم (مثلاً توییتر/اینستاگرام) - همون رو نشون بده
        body = f"\n{html.escape(description)}\n"
    elif header_was_truncated:
        # description جدایی نداریم (یا دقیقاً با title یکیه)، ولی هدر بریده شده -
        # پس متن کامل (description یا خودِ title) رو تو بدنه نشون بده تا گم نشه
        body = f"\n{html.escape(description or raw_title)}\n"
    else:
        body = ""
    return safe_title, body


async def _vault_info(session, job, **extra) -> dict:
    """اطلاعات کپشن پست انبار: کاربر درخواست‌دهنده + لینک/سایت/عنوان/کیفیت/حجم/مدت."""
    info = {
        "url": job.url, "site": job.detected_site, "title": job.title,
        "performer": job.artist, "quality": job.selected_quality,
        "size_mb": job.file_size_mb, "duration": job.duration,
        "adult": is_adult_url(job.url or ""),
    }
    try:
        u = await UserCRUD.get_by_pk(session, job.user_id)
        if u is not None:
            info.update(user_id=u.telegram_id, username=u.username, first_name=u.full_name)
    except Exception:
        pass
    info.update(extra)
    return info


def _remove_job_dir(job_id: int):
    """حذف پوشه مؤقت یک job بلافاصله بعد از اتمام کار (موفق یا ناموفق)
    تا فضای دیسک سرور با تجمع فایل‌های دانلودشده پر نشه"""
    try:
        temp_dir = Path(settings.TEMP_DIR) / str(job_id)
        if temp_dir.is_symlink() or temp_dir.exists():
            # symlink یعنی پوشه‌ی RAM‌دیسکِ job بزرگسال: مقصد و لینک هر دو پاک می‌شن
            from utils.adult_privacy import remove_job_dir_path
            remove_job_dir_path(temp_dir)
            logger.info(f"پوشه مؤقت job {job_id} پاک شد")
    except Exception as e:
        logger.error(f"خطا در پاک‌سازی پوشه مؤقت job {job_id}: {e}")


class _JobCancelled(Exception):
    """کاربر وسط کار لغو کرده — ارسال نباید انجام شه و پیام شکست هم نباید
    بره. جدا از خطاهای واقعی تا exceptهای عمومی اشتباهی FAILED/notify نکنن."""


async def _job_status(job_id: int) -> Optional[DownloadStatus]:
    """وضعیت تازه‌ی جاب با session جدا (نمونه‌ی کهنه‌ی session اصلی تسک
    گولمون نزنه). خطای دیتابیس این‌جا fail-open ـه (None): رفتار قبلی
    (ادامه‌ی کار) حفظ می‌شه و فقط لاگ می‌خوره — برعکسش یعنی یه خطای
    گذرای DB دانلود سالم رو بی‌صدا می‌خوره."""
    try:
        async with async_session_maker() as session:
            return await DownloadJobCRUD.get_status(session, job_id)
    except Exception as e:
        logger.warning(f"چک وضعیت job {job_id} ناموفق بود (ادامه می‌دیم): {e}")
        return None


async def _job_is_cancelled(job_id: int) -> bool:
    return await _job_status(job_id) == DownloadStatus.CANCELLED


def _classify_download_error(err) -> Optional[str]:
    """Wrapper نازک - منطق واقعی تو utils/error_classifier.py هست (بدون
    وابستگی به Celery/DB) تا بشه مستقل تستش کرد."""
    return classify_download_error(err)



_VARIANT_WORDS = (
    ("nightcore", "Nightcore"), ("slowed", "Slowed"), ("slow", "Slowed"), ("reverb", "Reverb"),
    ("sped up", "Sped Up"), ("speed up", "Sped Up"), ("8d", "8D"), ("remix", "Remix"),
    ("cover", "Cover"), ("karaoke", "Karaoke"), ("instrumental", "Instrumental"), ("live", "Live"),
)


def _variant_label(found_title: str, original_title: str) -> str:
    """برچسب نسخه‌ی جایگزین (Slowed/Remix/...) از روی عنوان فایل پیدا‌شده؛ اگه هیچی نبود «Alt Version»."""
    import re as _re
    ft, ot = (found_title or "").lower(), (original_title or "").lower()
    labels: list[str] = []
    for w, lab in _VARIANT_WORDS:
        if _re.search(rf"(?<![a-z]){_re.escape(w)}(?![a-z])", ft) and w not in ot and lab not in labels:
            labels.append(lab)
    return " + ".join(labels[:2]) or "Alt Version"

MATCH_MARKER = ".nn-match.json"


def _write_match_marker(temp_dir, content_id: Optional[str], cacheable: bool = True) -> None:
    """شناسه‌ی رسانه‌ی واقعی (مثلاً yt:<id>) برای مرحله‌ی ارسال (تسک جدا):
    کلید تکراری انبار + این‌که نتیجه کش بشه یا نه (نسخه‌ی جایگزین/پیش‌نمایش نه)."""
    try:
        (Path(temp_dir) / MATCH_MARKER).write_text(
            json.dumps({"content_id": content_id, "cacheable": bool(cacheable)}), encoding="utf-8")
    except Exception:
        pass


def _read_match_marker(file_path) -> dict:
    try:
        return json.loads((Path(file_path).parent / MATCH_MARKER).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _file_sha1(path, limit_mb: int = 2048) -> Optional[str]:
    try:
        import hashlib
        p = Path(path)
        if not p.is_file() or p.stat().st_size > limit_mb * 1024 * 1024:
            return None
        h = hashlib.sha1()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


async def _yt_flat_search(query: str, n: int = 10, timeout: int = 60) -> list[dict]:
    """نتیجه‌های جست‌وجوی یوتیوب بدون باز کردن تک‌تک ویدیوها (--flat-playlist):
    فقط صفحه‌ی جست‌وجو خونده می‌شه، نه player - پس بات‌چکِ player روش اثر نداره."""
    cmd = [*YTDLP_CMD, "--flat-playlist", "--dump-json", "--no-warnings", f"ytsearch{n}:{query}"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, _err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(Exception):
                proc.kill()
            return []
    except Exception as e:
        logger.warning(f"جست‌وجوی تخت یوتیوب ناموفق: {type(e).__name__}")
        return []
    entries = []
    for line in (out or b"").decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("id"):
            entries.append({k: d.get(k) for k in (
                "id", "title", "duration", "channel", "uploader", "channel_is_verified")})
    return entries


async def _yt_download_audio_by_id(job_id: int, video_id: str, temp_dir, outtmpl: str, status,
                                   details=None, max_size_mb=None) -> tuple[int, str]:
    """دانلود صدای یه ویدیوی مشخص یوتیوب از همون مسیری که لینک مستقیم یوتیوب می‌ره:
    متادیتا با --dump-json (MetadataExtractor، لفافه‌ی کلاینت/WARP)، بعد دانلود با
    --load-info-json (مستقیم، بعد پشت WARP)؛ اگه متادیتا نیومد، دانلود عادی با لفافه."""
    from utils import yt_info_cache as _yic
    from utils.metadata import MetadataExtractor

    url = f"https://www.youtube.com/watch?v={video_id}"
    base = [*YTDLP_CMD, "-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "0",
            "-o", outtmpl, "--no-playlist", url]

    def _ok(rc: int) -> bool:
        return rc in (0, 101) and any(Path(temp_dir).glob("*.mp3"))

    rc, err = 1, ""
    meta = None
    try:
        meta = await MetadataExtractor.extract_from_url(url, timeout=90)
    except Exception as e:
        logger.warning(f"job {job_id}: متادیتای {video_id} ناموفق: {type(e).__name__}")
    info_path = None
    if meta is not None and meta.raw_data and _yic.remember(job_id, url, meta.raw_data):
        info_path = _yic.write_for(job_id, Path(temp_dir))
    if info_path:
        tries = [[]]
        px = (os.environ.get("YT_FALLBACK_PROXY") or "").strip()
        if px:
            tries.append(["--proxy", px])
        for extra in tries:
            logger.info(f"job {job_id}: دانلود {video_id} از info-json{' از پشت WARP' if extra else ''}")
            rc, err = await _run_ytdlp_with_progress(
                _yic.load_info_cmd(base[:-1] + extra + [url], info_path), status,
                settings.DOWNLOAD_TIMEOUT, details=details, max_size_mb=max_size_mb, watch_dir=Path(temp_dir))
            if _ok(rc):
                break
        with contextlib.suppress(OSError):
            os.remove(info_path)
        _yic.forget(job_id)
        if _ok(rc):
            return 0, err
    logger.info(f"job {job_id}: دانلود مستقیم {video_id} (لفافه: کلاینت‌ها/WARP)")
    rc, err = await _run_ytdlp_with_progress(
        base, status, settings.DOWNLOAD_TIMEOUT, details=details, max_size_mb=max_size_mb,
        watch_dir=Path(temp_dir))
    if _ok(rc):
        return 0, err
    # لفافه WARP رو فقط برای بات‌چک امتحان می‌کنه؛ برای قفل کشوری هم یه بار از پشت WARP
    px = (os.environ.get("YT_FALLBACK_PROXY") or "").strip()
    if px and _is_geo_block(err):
        logger.info(f"job {job_id}: {video_id} تو کشور سرور بسته‌ست؛ تلاش از پشت WARP")
        rc, err = await _run_ytdlp_with_progress(
            base[:-1] + ["--proxy", px, url], status, settings.DOWNLOAD_TIMEOUT, details=details,
            max_size_mb=max_size_mb, watch_dir=Path(temp_dir))
        if _ok(rc):
            return 0, err
    return rc or 1, err


_GEO_MARKERS = ("not made this video available in your country", "not available in your country",
                "blocked it in your country", "available in your country")


def _is_geo_block(stderr_text: Optional[str]) -> bool:
    t = (stderr_text or "").lower()
    return any(m in t for m in _GEO_MARKERS)


def _yt_err_reason(stderr_text: Optional[str]) -> str:
    """دلیل کوتاه خطای yt-dlp برای لاگ (نه لیست کشورها)."""
    t = (stderr_text or "").replace("’", "'")
    if _is_geo_block(t):
        return "قفل کشوری"
    if "not a bot" in t:
        return "بات‌چک"
    errs = [ln for ln in t.splitlines() if "ERROR" in ln]
    return (errs[-1] if errs else t.strip()[-120:])[:160]


async def _notify_capacity_timeout(job_id: int):
    """
    وقتی یه job بیش از حد منتظر آزاد شدن یه اسلات دانلود همزمان می‌مونه
    (یعنی MAX_CONCURRENT_DOWNLOADS برای مدت طولانی پر بوده)، به‌جای اینکه
    برای همیشه تو صف بمونه، به کاربر اطلاع می‌دیم که سرور شلوغه.
    """
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            return
        if job.status == DownloadStatus.CANCELLED:
            # کاربر موقع انتظار لغو کرده — نه FAILED روش بنویس، نه پیام
            # شکست بفرست، نه پیام «لغو شد» رو پاک کن
            logger.info(f"job {job_id} موقع انتظار ظرفیت لغو شده بود، رد شد")
            _remove_job_dir(job_id)
            return
        await DownloadJobCRUD.update_status(
            session, job_id, DownloadStatus.FAILED,
            error_msg="بیش از حد در صف دانلود همزمان منتظر ظرفیت خالی موند"
        )
        logger.warning(f"job {job_id} به‌خاطر پر بودن طولانی‌مدت ظرفیت دانلود همزمان لغو شد")
        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
        await _notify_failure(
            job.chat_id, job_id,
            "⏳ سرور الان بیش از حد شلوغه و نوبت دانلودت خیلی طول کشید. لطفاً چند دقیقه دیگه دوباره امتحان کن.",
            message_id=job.message_id,
        )
        await _delete_status_message(job)
        _remove_job_dir(job_id)


async def _notify_failure(chat_id: int, job_id: int, reason: str, message_id: int | None = None, tech_detail: str | None = None):
    """
    اطلاع‌رسانی به کاربر توی تلگرام وقتی دانلود یا ارسال فایل شکست می‌خوره.
    قبلاً وقتی جاب FAILED می‌شد فقط تو دیتابیس ثبت می‌شد و کاربر هیچ پیامی
    نمی‌گرفت (نه توی صف دانلود نه توی صف آپلود) - این تابع همون خلأ رو پر می‌کنه.
    اگه tech_detail داده بشه، جزئیات فنی خام (مثل خروجی yt-dlp) پشت
    اسپویلر (<tg-spoiler>) مخفی می‌شه تا چت شلوغ نشه ولی کاربر کنجکاو بتونه
    با یه لمس ببینتش.

    اگه کاربر خودش دانلود رو لغو کرده باشه، هیچ پیام شکستی (و ری‌اکشن 👎)
    نمی‌ره — لغو انتخاب خودشه، نه خطا. این چک این‌جا متمرکزه تا همه‌ی
    شاخه‌های خطا (دانلود/آپلود/پلی‌لیست) بدون چک جدا پوشش داده بشن؛
    update_status هم CANCELLED رو با FAILED overwrite نمی‌کنه.
    """
    if await _job_is_cancelled(job_id):
        logger.info(f"job {job_id} لغو شده بود، پیام شکست ارسال نشد")
        return
    try:
        async with async_session_maker() as _text_session:
            text = await get_text(_text_session, "text_failed_wrapper", reason=reason)
        if tech_detail:
            text += f"\n\n🔍 <b>جزئیات فنی:</b> <tg-spoiler>{html.escape(tech_detail[:300])}</tg-spoiler>"
        retry_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔁 تلاش دوباره", callback_data=f"retry_dl:{job_id}", style="primary")
        ]])
        # افکت 👎 - فقط تو چت خصوصی کار می‌کنه (طبق خودِ Bot API)
        _fail_effect = {"message_effect_id": "5104858069142078462"} if chat_id > 0 else {}
        try:
            await bot.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                reply_markup=retry_keyboard,
                **_fail_effect,
            )
        except TelegramRetryAfter as e:
            # پیام شکست مهمه که به کاربر برسه - یه بار طبق retry_after
            # تلگرام صبر می‌کنیم و دوباره امتحان می‌کنیم
            wait = e.retry_after + 1
            logger.warning(f"Rate limit موقع اطلاع‌رسانی شکست (job {job_id})، {wait} ثانیه صبر می‌کنیم")
            await asyncio.sleep(wait)
            await bot.send_message(
                chat_id,
                text,
                parse_mode="HTML",
                reply_markup=retry_keyboard,
                **_fail_effect,
            )
        except Exception as e:
            if _fail_effect and "effect" in str(e).lower():
                # اگه خودِ افکت رد شد، بدون افکت دوباره امتحان کن - رسیدن پیام مهم‌تره
                await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=retry_keyboard)
            else:
                raise
    except Exception as e:
        logger.error(f"خطا در اطلاع‌رسانی شکست به کاربر (job {job_id}): {e}")

    # ری‌اکشن 👎 روی پیام اصلی کاربر بذاریم تا بفهمه لینکش با خطا مواجه شده
    if message_id:
        try:
            await bot.set_message_reaction(
                chat_id,
                message_id,
                reaction=[ReactionTypeEmoji(emoji="👎")],
            )
        except Exception as e:
            logger.warning(f"گذاشتن ری‌اکشن شکست روی پیام اصلی job {job_id} ممکن نشد: {e}")


async def _delete_status_message(job):
    """پاک کردن پیام «کیفیت ✅ / در حال دانلود...» بعد از اتمام کار (چه موفق چه ناموفق)
    تا چت یا گروپ شلوغ نشه."""
    try:
        # getattr روی نمونه‌ی expireشده (بعد از rollback) می‌تونه
        # MissingGreenlet بده — حذف پیام وضعیت هیچ‌وقت نباید تسک رو بکشه
        status_message_id = getattr(job, "status_message_id", None) if job else None
        chat_id = job.chat_id if job else None
    except Exception:
        return
    if not job or not status_message_id:
        return
    if await _job_is_cancelled(job.id):
        # پیام وضعیت الان متن «لغو شد» رو نشون می‌ده (هندلر لغو ادیتش
        # کرده) — پاکش نکن، تنها بازخورد کاربر از لغوشه
        return
    try:
        await bot.delete_message(chat_id, status_message_id)
    except Exception as e:
        logger.warning(f"حذف پیام وضعیت job {job.id} ناموفق بود: {e}")


def _extra_msgs_key(job_id: int) -> str:
    return f"sd_extra_msgs:{job_id}"


async def _track_extra_message(job_id: int, message_id: int):
    """شناسه‌ی پیام همراه جاب (مثل پیام لینک مستقیم که تو تسک دانلود
    فرستاده می‌شه) رو نگه می‌داره تا خودتخریب بتونه اون رو هم پاک کنه
    (adult 3). تو BotConfig ذخیره می‌شه چون تسک دانلود و ارسال ممکنه
    پروسه‌های جدا باشن و ستون جدا برای این نیست؛ بعد از مصرف پاک می‌شه."""
    try:
        async with async_session_maker() as session:
            raw = await BotConfigCRUD.get(session, _extra_msgs_key(job_id))
            try:
                ids = json.loads(raw) if raw else []
            except Exception:
                ids = []
            if not isinstance(ids, list):
                ids = []
            if message_id not in ids:
                ids.append(message_id)
            await BotConfigCRUD.set(session, _extra_msgs_key(job_id), json.dumps(ids))
    except Exception as e:
        logger.warning(f"ثبت پیام همراه job {job_id} برای خودتخریب ناموفق بود: {e}")


async def _pop_tracked_extra_messages(session, job_id: int) -> list:
    """پیام‌های همراه ثبت‌شده رو برمی‌گردونه و رکوردشون رو پاک می‌کنه."""
    try:
        raw = await BotConfigCRUD.get(session, _extra_msgs_key(job_id))
        if raw is None:
            return []
        await BotConfigCRUD.delete(session, _extra_msgs_key(job_id))
        ids = json.loads(raw)
        return [int(i) for i in ids] if isinstance(ids, list) else []
    except Exception as e:
        logger.warning(f"خوندن پیام‌های همراه job {job_id} ناموفق بود: {e}")
        return []


async def _send_direct_link_message(
    job_id: int, chat_id: int, reply_to: int | None, token: str, url: str,
    track: bool = False, ttl_seconds: int | None = None,
):
    """ارسال پیام لینک دانلود مستقیم همراه با دکمه‌های تمدید/آمار/QR (تابع مشترک،
    جایگزین کد تکراری تو download_file و download_uploaded_file).
    track=True یعنی شناسه‌ی پیام برای حذف خودتخریب ثبت می‌شه."""
    short_lived = ttl_seconds is not None  # فقط ۱۸+ ttl جدا می‌ده
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 حذف فایل از سرور", callback_data=f"dl_delete:{token}")],
    ]) if short_lived else InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔄 تمدید", callback_data=f"dl_renew:{token}"),
            InlineKeyboardButton(text="📊 آمار بازدید", callback_data=f"dl_stats:{token}"),
            InlineKeyboardButton(text="📷 QR", callback_data=f"dl_qr:{token}"),
        ],
        [InlineKeyboardButton(text="🗑 حذف فایل از سرور", callback_data=f"dl_delete:{token}")],
    ])
    try:
        sent = await bot.send_message(
            chat_id,
            f"🔗 <b>لینک دانلود مستقیم:</b>\n<code>{html.escape(url)}</code>\n\n"
            + (
                f"⏳ این لینک فقط <b>{max(1, ttl_seconds // 60)} دقیقه</b> معتبره و با "
                f"<b>اولین دانلود</b> از سرور پاک می‌شه."
                if short_lived else
                f"⏳ این لینک تا <b>{settings.DIRECT_LINK_EXPIRE_SECONDS // 3600} ساعت</b> دیگه معتبره."
            ),
            parse_mode="HTML",
            reply_to_message_id=reply_to,
            disable_web_page_preview=True,
            reply_markup=keyboard,
        )
        if track and sent is not None:
            await _track_extra_message(job_id, sent.message_id)
        return sent
    except Exception as e:
        logger.warning(f"ارسال پیام لینک مستقیم برای job {job_id} ناموفق بود: {e}")
        return None


async def _download_with_progress(
    file_id: str, destination: Path, total_bytes: float | None,
    status: "_StatusUpdater", details: str, max_size_mb: Optional[int] = None,
):
    """دانلود فایل کاربر از تلگرام با گزارش پیشرفت واقعی.

    نسخه‌ی قبلی این تابع bot.download() رو تو یه asyncio.Task جدا اجرا
    می‌کرد و موازی باهاش سایز فایل مقصد رو poll می‌کرد - ولی با Local Bot
    API Server کار نمی‌کرد: وقتی get_file صدا زده بشه، سرور محلی
    file_path رو به‌صورت یه مسیر مطلق روی دیسک خودش برمی‌گردونه (نه یه
    URL نسبی)، و aiogram توی این حالت به‌جای دانلود HTTP یه کپی مستقیم از
    دیسک انجام می‌ده که ظاهراً هیچ‌وقت به حلقه‌ی موازی ما فرصت اجرا نمی‌داد
    (نوار همیشه رو ۰٪ یخ می‌زد، بدون توجه به سایز فایل).

    برای اینکه دیگه به رفتار داخلی aiogram وابسته نباشیم، خودمون مستقیم
    مدیریتش می‌کنیم:
      - Local Bot API Server (file_path یه مسیر واقعی رو دیسکه): کپی رو
        تو یه ترد جدا (executor) انجام می‌دیم و هر ثانیه از رو یه متغیر
        مشترک، پیشرفت واقعی رو می‌خونیم و پیام رو آپدیت می‌کنیم.
      - غیر این حالت (Cloud API یا local server‌ای که URL می‌ده): با
        httpx استریم می‌کنیم و پیشرفت رو همون تو حلقه‌ی خوندن چانک‌ها
        گزارش می‌دیم (دقیقاً همون روشی که _download_generic_file داره).

    سقف حجم حین دریافت اعمال می‌شه (حجم اعلام‌شده قبل از شروع، شمارش
    بایت تو کپی/استریم، و poll اندازه‌ی مقصد تو فال‌بک bot.download)؛
    رد شدن از سقف FileTooLarge می‌ده و فایل ناقص پاک می‌شه.
    """
    max_bytes = _effective_max_size_mb(max_size_mb) * 1024 * 1024
    if total_bytes and total_bytes > max_bytes:
        raise FileTooLarge(max_bytes, int(total_bytes))
    try:
        t0 = time.monotonic()

        # موازی با انتظار برای get_file، هر چند ثانیه یه پیام «در حال
        # آماده‌سازی...» با زمان سپری‌شده نشون می‌دیم - تا کاربر نبینه نوار
        # وضعیت رو صفر یخ زده (این دقیقاً همون چیزی بود که تا الان اتفاق
        # می‌افتاد: این مرحله می‌تونست چند دقیقه طول بکشه بدون هیچ گزارشی).
        waiting_done = {"done": False}

        async def _waiting_ping():
            tick = 0
            while not waiting_done["done"]:
                await asyncio.sleep(5.0)
                if waiting_done["done"]:
                    break
                tick += 1
                elapsed = int(time.monotonic() - t0)
                await status.update(
                    _status_text(
                        "⏳", "در حال آماده‌سازی فایل روی سرورهای تلگرام...",
                        note=f"{elapsed} ثانیه از انتظار گذشته", details=details,
                    )
                )

        ping_task = asyncio.create_task(_waiting_ping())
        try:
            file_info = await asyncio.wait_for(
                bot.get_file(file_id), timeout=settings.TELEGRAM_GET_FILE_TIMEOUT_SECONDS
            )
        finally:
            waiting_done["done"] = True
            ping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ping_task

        logger.info(
            f"get_file برای job (file_id={file_id[:12]}...) تو {time.monotonic()-t0:.1f}s برگشت: "
            f"file_path={file_info.file_path!r} file_size={file_info.file_size}"
        )
    except asyncio.TimeoutError:
        logger.error(
            f"get_file برای file_id={file_id[:12]}... بیش از "
            f"{settings.TELEGRAM_GET_FILE_TIMEOUT_SECONDS}s طول کشید، لغو شد"
        )
        raise RuntimeError(
            "آماده‌سازی فایل روی سرورهای تلگرام بیش از حد طول کشید. لطفاً دوباره امتحان کن."
        )
    except Exception as e:
        logger.warning(f"bot.get_file برای {file_id} ناموفق بود ({e})، فال‌بک به bot.download بدون نوار پیشرفت")
        # bot.download خودش سقف حجم نداره؛ اندازه‌ی مقصد رو poll می‌کنیم و
        # به محض رد شدن از سقف دانلود رو لغو و فایل ناقص رو پاک می‌کنیم.
        download_task = asyncio.create_task(bot.download(file_id, destination=destination))
        try:
            while not download_task.done():
                await asyncio.wait({download_task}, timeout=0.5)
                if destination.exists() and destination.stat().st_size > max_bytes:
                    download_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await download_task
                    size = destination.stat().st_size if destination.exists() else max_bytes + 1
                    destination.unlink(missing_ok=True)
                    raise FileTooLarge(max_bytes, size)
            await download_task
        except FileTooLarge:
            raise
        if destination.exists() and destination.stat().st_size > max_bytes:
            size = destination.stat().st_size
            destination.unlink(missing_ok=True)
            raise FileTooLarge(max_bytes, size)
        return

    remote_path = file_info.file_path
    total = total_bytes or (file_info.file_size or None)
    if total and total > max_bytes:
        raise FileTooLarge(max_bytes, int(total))

    async def _report_loop(get_copied, is_done):
        last_shown = -1
        last_mb_shown = -1.0
        tick = 0
        while not is_done():
            await asyncio.sleep(1.0)
            tick += 1
            copied = get_copied()
            if tick <= 3 or tick % 10 == 0:
                logger.info(f"_download_with_progress tick={tick} copied={copied} total={total}")
            if total and total > 0:
                percent = min(99.0, copied / total * 100)
                if int(percent) != last_shown:
                    last_shown = int(percent)
                    await status.update(
                        _status_text("⬇️", "در حال دریافت فایل از تلگرام", percent=percent, details=details)
                    )
            else:
                mb = copied / (1024 * 1024)
                if mb - last_mb_shown >= 0.5:
                    last_mb_shown = mb
                    await status.update(
                        _status_text(
                            "⬇️", "در حال دریافت فایل از تلگرام",
                            note=f"{mb:.1f} مگابایت دریافت شد", details=details,
                        )
                    )

    if remote_path and os.path.isfile(remote_path):
        # حالت Local Bot API Server: فایل از قبل رو دیسک خودمونه، فقط کپی می‌کنیم
        logger.info(f"مسیر local پیدا شد ({remote_path})، کپی مستقیم رو دیسک شروع شد")
        progress = {"copied": 0}

        def _copy_sync():
            with open(remote_path, "rb") as src, open(destination, "wb") as dst:
                while True:
                    chunk = src.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    if progress["copied"] + len(chunk) > max_bytes:
                        raise FileTooLarge(max_bytes, progress["copied"] + len(chunk))
                    dst.write(chunk)
                    progress["copied"] += len(chunk)

        loop = asyncio.get_event_loop()
        copy_future = loop.run_in_executor(None, _copy_sync)
        try:
            await asyncio.gather(
                copy_future,
                _report_loop(lambda: progress["copied"], lambda: copy_future.done()),
            )
        except FileTooLarge:
            destination.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                os.remove(remote_path)
            raise
        logger.info(f"کپی محلی تموم شد، {progress['copied']} بایت نوشته شد")

        # همین که خودمون یه کپی کامل از فایل داریم، نسخه‌ی Local Bot API
        # Server دیگه کاملاً زائده - منتظر پاک‌سازی ساعتیِ cleanup_temp_files
        # (که بر اساس BOT_API_LOCAL_FILES_MAX_AGE_HOURS کار می‌کنه، پیش‌فرض
        # ۱۲ ساعت) نمی‌مونیم؛ فوراً پاکش می‌کنیم. دقیقاً همین تاخیر (فایل‌های
        # ۱-۲ گیگی که ساعت‌ها دوبل رو دیسک می‌موندن) باعث پر شدن دیسک سرور
        # و از کار افتادن Redis/کل صف شد.
        try:
            os.remove(remote_path)
            logger.info(f"نسخه‌ی تکراری Local Bot API Server پاک شد: {remote_path}")
        except OSError as e:
            logger.warning(f"پاک کردن نسخه‌ی تکراری Local Bot API Server ({remote_path}) ناموفق بود: {e}")
        return

    # حالت Cloud API / local server‌ای که URL نسبی می‌ده: استریم با httpx
    base = settings.LOCAL_BOT_API_URL if settings.USE_LOCAL_BOT_API_SERVER else "https://api.telegram.org"
    file_url = f"{base}/file/bot{settings.BOT_TOKEN}/{remote_path}"
    # URL خودش توکن داره - فقط مسیر نسبی لاگ می‌شه
    logger.info(f"remote_path محلی نبود، استریم با httpx ({remote_path})")

    progress = {"copied": 0}
    done_flag = {"done": False}

    async def _stream_download():
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=None)) as client:
            async with client.stream("GET", file_url) as response:
                if response.status_code >= 400:
                    # raise_for_status متن خطا رو با URL کامل (شامل توکن) می‌سازه
                    raise RuntimeError(f"دریافت فایل از Bot API ناموفق بود (HTTP {response.status_code})")
                cl = response.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise FileTooLarge(max_bytes, int(cl))
                with open(destination, "wb") as f:
                    async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                        if progress["copied"] + len(chunk) > max_bytes:
                            raise FileTooLarge(max_bytes, progress["copied"] + len(chunk))
                        f.write(chunk)
                        progress["copied"] += len(chunk)
        done_flag["done"] = True

    stream_task = asyncio.create_task(_stream_download())
    try:
        await asyncio.gather(
            stream_task,
            _report_loop(lambda: progress["copied"], lambda: done_flag["done"]),
        )
    except FileTooLarge:
        destination.unlink(missing_ok=True)
        raise
    finally:
        done_flag["done"] = True


def _url_matches_domain(url: str, domains: list) -> bool:
    """چک می‌کنه هاست یه URL دقیقاً یکی از دامنه‌های لیست هست یا زیردامنه‌ی یکیشون"""
    try:
        host = urlparse(url).netloc.lower().split("@")[-1].split(":")[0]
        if host.startswith("www."):
            host = host[4:]
    except Exception:
        return False

    for d in domains:
        d = (d or "").lower().strip()
        if d.startswith("www."):
            d = d[4:]
        if not d:
            continue
        if host == d or host.endswith("." + d):
            return True
    return False


async def _get_self_destruct_config(session):
    """
    تنظیمات «خودتخریب فایل» رو می‌خونه: لیست دامنه‌هایی که فایل‌های
    دانلودشده ازشون، بعد از ارسال، خودکار پاک می‌شن + بعد از چند ثانیه.
    این فقط برای دامنه‌هایی که ادمین صریحاً تو /selfdestruct اضافه کرده
    اعمال می‌شه - نه یوتیوب/اینستا/تیک‌تاک/آهنگ و بقیه‌ی سایت‌های عادی.
    """
    domains_raw = await BotConfigCRUD.get(session, "self_destruct_domains")
    seconds_raw = await BotConfigCRUD.get(session, "self_destruct_seconds")
    try:
        domains = json.loads(domains_raw) if domains_raw else []
    except Exception:
        domains = []
    try:
        seconds = int(seconds_raw) if seconds_raw else 90
    except Exception:
        seconds = 90
    return domains, seconds


def _progress_bar(percent: float, length: int = 14) -> str:
    """رسم نوار پیشرفت به سبک مونواسپیس، مثلاً: ▓▓▓▓▓▓░░░░░░░░  42.0%"""
    percent = max(0.0, min(100.0, percent))
    filled = int(length * percent / 100)
    return f"{'▓' * filled}{'░' * (length - filled)}  {percent:5.1f}%"


# خروجی _status_text: هم نسخه‌ی HTML قدیمی (فال‌بک) و هم نسخه‌ی Rich Message
# (Bot API 10.1 - core.telegram.org/bots/api#rich-messages، پشتیبانی شده در
# aiogram 3.29+ از طریق InputRichMessage و edit_message_text(rich_message=...))
_StatusPayload = namedtuple("_StatusPayload", ["html", "rich"])


def _status_text(
    emoji: str,
    title: str,
    percent: Optional[float] = None,
    note: Optional[str] = None,
    details: Optional[str] = None,
) -> _StatusPayload:
    """
    یه پیام وضعیت شیک می‌سازه: تیتر heading، نوار پیشرفت مونواسپیس، یه خط
    توضیح، جداکننده و جزئیات تکمیلی داخل بلاک <details> تاشو (فرمت Rich
    Message جدید تلگرام). هم‌زمان نسخه‌ی قدیمی HTML رو هم برمی‌گردونه که اگه
    Rich Message به هر دلیلی (مثلاً یه رفتار مستندنشده‌ی API خیلی تازه) رد
    شد، بی‌صدا به همون فرمت قبلی که همیشه کار می‌کرد فال‌بک کنیم.
    """
    # --- نسخه‌ی قدیمی HTML (فال‌بک) ---
    html_lines = [f"{emoji} <b>{html.escape(title)}</b>"]
    if percent is not None:
        html_lines.append(f"<code>{_progress_bar(percent)}</code>")
    if note:
        html_lines.append(f"<i>{html.escape(note)}</i>")
    if details:
        html_lines.append(f"<blockquote expandable>{details}</blockquote>")
    html_text = "\n".join(html_lines)

    # --- نسخه‌ی Rich Message (Rich Markdown) ---
    md_parts = [f"## {emoji} {title}"]
    if percent is not None:
        md_parts.append(f"`{_progress_bar(percent)}`")
    if note:
        md_parts.append(f"_{note}_")
    if details:
        md_parts.append("---")
        md_parts.append(f"<details>\n<summary>جزئیات</summary>\n\n{details}\n\n</details>")
    md_text = "\n\n".join(md_parts)
    rich = InputRichMessage(markdown=md_text, is_rtl=True) if RICH_MESSAGE_SUPPORTED else None

    return _StatusPayload(html=html_text, rich=rich)


class _StatusUpdater:
    """
    مسئول ادیت کردن پیام «در حال دانلود...» با نوار وضعیت زنده و فرمت HTML.
    برای اینکه به Rate limit تلگرام نخوریم و برای هر تغییر ۱٪ یه درخواست
    API نزنیم، ادیت‌ها throttle می‌شن (حداقل فاصله‌ی زمانی بین دو ادیت).

    نکته‌ی مهم: edit_message_text اگه reply_markup صریح پاس داده نشه، دکمه‌ی
    «❌ لغو»‌ای که موقع شروع کار زیر پیام گذاشته بودیم رو حذف می‌کنه - یعنی
    از همون اولین آپدیت نوار پیشرفت، کاربر دیگه هیچ راهی برای لغو کردن
    نداشت (دقیقاً همون چیزی که تو اسکرین‌شات‌ها هم دیده می‌شد: پیام گیر کرده
    بدون هیچ دکمه‌ای). برای همین هر ادیت، همون کیبورد لغو رو دوباره می‌فرسته.

    همزمانی (audit 18): آپدیت‌ها از چند مسیر همزمان میان (خواندن stdout
    yt-dlp، watchdog، پیشرفت آپلود با create_task). قبلاً چک throttle و
    ثبت _last_edit_at دو طرفِ await ادیت بودن، پس چند آپدیت همزمان همه از
    throttle رد می‌شدن و flood-control می‌خوردیم؛ و خوابیدن روی
    TelegramRetryAfter داخل update() خواندن خروجی yt-dlp رو متوقف می‌کرد
    (pipe پر می‌شد و دانلود stall می‌کرد). حالا:
    - ادیت‌ها با یه lock سریال می‌شن و فاصله‌ی حداقل زیر همون lock اعمال
      می‌شه؛ آپدیتی که موقع ادیت دیگری برسه صف نمی‌شه، فقط به‌عنوان
      «آخرین وضعیت» نگه داشته می‌شه (coalesce) و فوری برمی‌گرده تا
      خواننده‌ی خروجی هیچ‌وقت منتظر ادیت نمونه.
    - روی TelegramRetryAfter نمی‌خوابیم: backoff ثبت می‌شه، آپدیت‌ها تا
      پایانش سرکوب می‌شن و آخرین وضعیت با یه تسک پس‌زمینه بعد از
      retry_after فرستاده می‌شه.
    """

    def __init__(self, job, min_interval: float = 3.0):
        self.job = job
        self.min_interval = min_interval
        self._last_edit_at = 0.0
        self._last_text: Optional[str] = None
        self._cancelled = False
        self._lock = asyncio.Lock()
        self._pending = None  # (payload, force) آخرین وضعیت coalesceشده
        self._pending_task: Optional[asyncio.Task] = None
        self._backoff_until = 0.0
        self._cancel_keyboard = (
            InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job.id}", style="danger")
            ]])
            if job else None
        )

    def _schedule_pending(self, delay: float):
        """ارسال وضعیت نگه‌داشته‌شده رو بعد از delay تو پس‌زمینه زمان‌بندی
        می‌کنه (بدون بلاک کردن caller). اگه از قبل زمان‌بندی شده، همون
        تسک موقع بیدار شدن آخرین وضعیت رو برمی‌داره."""
        if self._pending is None:
            return
        if self._pending_task is not None and not self._pending_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _flush():
            try:
                await asyncio.sleep(max(0.0, delay))
                pending, self._pending = self._pending, None
                if pending is not None:
                    # فاصله‌ی لازم قبلاً صبر شده؛ force تا دوباره throttle نشه
                    # (backoff هنوز داخل update چک می‌شه و اگه لازم بود
                    # دوباره زمان‌بندی می‌کنه)
                    await self.update(pending[0], force=True)
            except asyncio.CancelledError:
                pass
            except Exception as e:  # pragma: no cover - update خودش خطا رو می‌بلعه
                logger.debug(f"ارسال وضعیت معوق job {self.job.id} ناموفق: {e}")

        self._pending_task = loop.create_task(_flush())

    async def update(self, payload, force: bool = False):
        if not self.job or not getattr(self.job, "status_message_id", None):
            return
        if self._cancelled:
            return

        # ادیت دیگری در جریانه: صف نشو (خواننده‌ی stdout yt-dlp نباید
        # منتظر بمونه)، فقط آخرین وضعیت رو نگه دار؛ دارنده‌ی lock بعد از
        # ادیتش خودش سراغش میاد.
        if self._lock.locked():
            prev_force = bool(self._pending and self._pending[1])
            self._pending = (payload, force or prev_force)
            return

        async with self._lock:
            current, current_force = payload, force
            while True:
                # سازگاری با فراخوانی‌های قدیمی که مستقیم رشته‌ی HTML بدن
                if isinstance(current, str):
                    html_text, rich = current, None
                else:
                    html_text, rich = current.html, current.rich

                if html_text == self._last_text or self._cancelled:
                    return

                now = time.monotonic()
                backoff_wait = self._backoff_until - now
                interval_wait = 0.0 if current_force else (
                    self.min_interval - (now - self._last_edit_at)
                )
                wait = max(backoff_wait, interval_wait)
                if wait > 0:
                    if current_force or backoff_wait > 0:
                        # وضعیت مهم (تغییر فاز) یا flood-control: آخرین
                        # وضعیت رو نگه دار و بعد از فاصله بفرست، ولی
                        # caller رو نخوابون.
                        prev_force = bool(self._pending and self._pending[1])
                        self._pending = (current, current_force or prev_force)
                        self._schedule_pending(wait)
                    # آپدیت پیشرفت معمولی داخل throttle: ردش کن، بعدی میاد
                    return

                # اگه کاربر لغو کرده، پیام وضعیت متن «لغو شد» رو نشون
                # می‌ده و ادیت پیشرفت نباید روش بنویسه.
                if await _job_is_cancelled(self.job.id):
                    self._cancelled = True
                    self._pending = None
                    return

                try:
                    await self._send_edit(html_text, rich)
                except TelegramRetryAfter as e:
                    # نخواب و دوباره نزن: backoff ثبت کن و آخرین وضعیت
                    # رو بعد از retry_after تو پس‌زمینه بفرست.
                    wait = float(getattr(e, "retry_after", 0) or 0) + 1
                    self._backoff_until = time.monotonic() + wait
                    logger.debug(
                        f"Rate limit ادیت وضعیت job {self.job.id}، {wait}s backoff"
                    )
                    if self._pending is None:
                        self._pending = (current, current_force)
                    self._schedule_pending(wait)
                    return
                except Exception as e:
                    logger.warning(
                        f"ادیت نوار وضعیت job {self.job.id} ناموفق: "
                        f"{type(e).__name__}: {e}"
                    )
                    return

                # فاصله از لحظه‌ی *پایان* ادیت حساب می‌شه، زیر lock
                self._last_edit_at = time.monotonic()
                self._last_text = html_text

                if self._pending is None:
                    return
                current, current_force = self._pending
                self._pending = None
                # حلقه ادامه پیدا می‌کنه؛ throttle/backoff بالا اعمال می‌شه

    async def _send_edit(self, html_text: str, rich):
        if rich is not None:
            try:
                await bot.edit_message_text(
                    chat_id=self.job.chat_id,
                    message_id=self.job.status_message_id,
                    rich_message=rich,
                    reply_markup=self._cancel_keyboard,
                )
                return
            except TelegramRetryAfter:
                raise
            except Exception as e:
                # Rich Message رد شد - فال‌بک به HTML قدیمی
                logger.debug(
                    f"ادیت Rich Message برای job {self.job.id} رد شد، فال‌بک به HTML: {e}"
                )
        await bot.edit_message_text(
            html_text,
            chat_id=self.job.chat_id,
            message_id=self.job.status_message_id,
            parse_mode="HTML",
            reply_markup=self._cancel_keyboard,
        )


class _ProgressFSInputFile(FSInputFile):
    """
    نسخه‌ی سفارشی FSInputFile که موقع آپلود، به‌جای اینکه فقط یه پیام ثابت
    «در حال آپلود...» نشون بده، با شمردن بایت‌های واقعاً خونده‌شده (همونی
    که aiogram موقع ساختن بدنه‌ی multipart برای send_document/send_video/...
    داخلی صداش می‌زنه) درصد واقعی آپلود رو گزارش می‌ده.

    توجه: امضای واقعی FSInputFile.read() تو aiogram اینه: read(self, bot).
    (نه chunk_size که تو نسخه‌ی قبلی این کلاس اشتباهاً فرض شده بود - اون
    نسخه به‌طور اتفاقی کار می‌کرد چون آرگومان bot که پوزیشنال پاس داده
    می‌شه رو با پارامتر chunk_size اشتباه می‌گرفت، ولی شکننده بود.)
    """

    def __init__(self, path, on_progress=None, filename=None, chunk_size: int = 64 * 1024):
        super().__init__(path, filename=filename, chunk_size=chunk_size)
        self._on_progress = on_progress
        try:
            self._total_size = os.path.getsize(path)
        except OSError:
            self._total_size = 0

    async def read(self, bot):
        if not self._on_progress or not self._total_size:
            async for chunk in super().read(bot):
                yield chunk
            return

        sent = 0
        last_report = 0.0
        async for chunk in super().read(bot):
            sent += len(chunk)
            now = time.monotonic()
            if now - last_report >= 2.0 or sent >= self._total_size:
                last_report = now
                percent = min(100.0, sent / self._total_size * 100)
                asyncio.create_task(self._on_progress(percent))
            yield chunk


_YTDLP_PERCENT_RE = re.compile(r'\[download\]\s+(\d{1,3}(?:\.\d+)?)%')
# خط کامل پیشرفت yt-dlp با --newline معمولاً این شکلیه:
#   [download]  45.2% of   10.00MiB at    1.20MiB/s ETA 00:08
# سرعت و ETA همیشه نیستن (مثلاً وقتی سایز کل معلوم نیست می‌نویسه
# "at Unknown speed ETA Unknown")، برای همین هر دو گروه اختیاری‌ان.
_YTDLP_SPEED_ETA_RE = re.compile(
    r'\[download\].*?\bat\s+([\d.]+\s?\w+/s|Unknown speed)(?:\s+ETA\s+(\S+))?'
)

# وقتی stdout یه پروسه به‌جای ترمینال به یه pipe وصل باشه (دقیقاً حالت
# ما اینجا)، خودِ پایتونِ داخل yt-dlp به‌طور پیش‌فرض stdout رو
# block-buffered می‌کنه، نه line-buffered - یعنی هر خط progress رو فوری
# فلاش نمی‌کنه و می‌ذاره تو بافر جمع بشه (چند KB). نتیجه‌ش این بود که
# نوار وضعیت دقیقه‌ها رو یه عدد (معمولاً ۰٪) یخ می‌زد، بعد یهو یه‌دفعه چند
# تا خط progress با هم می‌رسیدن. `stdbuf -oL -eL` این بافرینگ رو مجبور
# می‌کنه سطح OS خط‌به‌خط باشه - مستقل از اینکه خودِ yt-dlp/پایتونش چیکار
# می‌خواد بکنه. اگه stdbuf رو سیستم نبود (خیلی بعیده رو یه لینوکس با
# coreutils)، فال‌بک می‌کنیم به PYTHONUNBUFFERED که برای اسکریپت‌های
# پایتونی (حالت معمولِ نصب yt-dlp با pip) هم کافیه.
_STDBUF_PATH = shutil.which("stdbuf")


def _effective_max_size_mb(max_size_mb: Optional[int]) -> int:
    """سقف حجم مؤثر: مقدار BotConfig (/maxsize) اگه caller داده باشه، وگرنه
    تنظیمات env. پیش‌فرض هیچ مسیر دانلودی نباید «بدون سقف» باشه."""
    return settings.MAX_FILE_SIZE_MB if max_size_mb is None else max_size_mb


async def _run_ytdlp_with_progress(
    cmd: list[str], status: _StatusUpdater, timeout: int, details: Optional[str] = None,
    max_size_mb: Optional[int] = None, watch_dir: Optional[Path] = None,
):
    """
    اجرای yt-dlp به‌صورت async (به‌جای subprocess.run که تا آخر کار هیچ
    فیدبکی نمی‌ده)، با خوندن خط‌به‌خط stdout برای استخراج درصد پیشرفت
    و بروزرسانی زنده‌ی پیام وضعیت. خروجی و رفتار (returncode/stderr) با
    subprocess.run سازگاره تا بقیه‌ی کد نیازی به تغییر نداشته باشه.

    سقف حجم این‌جا متمرکز با --max-filesize به همه‌ی مسیرهای yt-dlp
    (عمومی، اسپاتیفای، ساندکلاود، ری‌تلاش‌های کوکی/player_client) اضافه
    می‌شه تا هیچ فراخوانی‌ای جا نمونه؛ yt-dlp خودش قبل/حین دانلود متوقف
    می‌شه (قبلاً فایل کامل دانلود و تازه بعدش با سقف مقایسه می‌شد) و
    stderrش با error_classifier به پیام واضح سقف حجم تبدیل می‌شه. علاوه بر
    اون، اگه watch_dir داده بشه نگهبان حجم پوشه‌ی موقت رو poll می‌کنه:
    --max-filesize برای هر استریم جداست و مجموع ویدیو+صدای ادغامی می‌تونه
    از سقف رد بشه؛ نگهبان به محض رد شدن مجموع .partها یا فایل خروجی از
    سقف، پروسه رو می‌کشه (فایل ناقص با پاک‌سازی پوشه‌ی job می‌ره).
    """
    max_bytes = _effective_max_size_mb(max_size_mb) * 1024 * 1024
    baseline = snapshot_file_sizes(watch_dir) if watch_dir else {}
    too_large = {"hit": False, "disk": False, "mem": False}
    # دیسک/RAM واقعی کانتینر (هاست رایگان): قبل از این‌که هاست کانتینر رو بکشه، خودمون
    # دانلود رو با پیام فارسی متوقف می‌کنیم (نه نوار پیشرفتی که تا ابد گیر می‌مونه)
    from utils.disk_guard import budget_from_settings, dir_bytes
    from utils import lowmem as _lowmem
    disk_budget = budget_from_settings(settings, job_dir=watch_dir) if watch_dir else None
    mem_abort_mb = int(getattr(settings, "LOWMEM_ABORT_MB", 0) or 0) if _lowmem.is_low_memory() else 0
    full_cmd = [
        *cmd,
        *ytdlp_max_filesize_args(_effective_max_size_mb(max_size_mb)),
        '--newline',
    ]
    if _STDBUF_PATH:
        full_cmd = [_STDBUF_PATH, '-oL', '-eL', *full_cmd]

    env = {**os.environ, "PYTHONUNBUFFERED": "1"}

    proc = await asyncio.create_subprocess_exec(
        *full_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )

    stderr_chunks: list[bytes] = []
    last_activity = {"t": time.monotonic(), "percent": 0.0}

    async def _read_stdout():
        async for raw_line in proc.stdout:
            line = raw_line.decode(errors="ignore").strip()
            m = _YTDLP_PERCENT_RE.search(line)
            if m:
                percent = float(m.group(1))
                last_activity["t"] = time.monotonic()
                last_activity["percent"] = percent

                # سرعت/ETA رو هم از همون خط استخراج می‌کنیم تا کاربر بدونه
                # چقدر طول می‌کشه، نه فقط درصد خام (که برای فایل‌های بزرگ
                # بدون این اطلاعات گیج‌کننده‌ست - معلوم نیست نوار داره تند
                # پیش می‌ره یا ساعت‌ها طول می‌کشه)
                note = None
                se = _YTDLP_SPEED_ETA_RE.search(line)
                if se:
                    speed, eta = se.group(1), se.group(2)
                    if speed and speed != "Unknown speed":
                        note = f"سرعت: {speed}"
                        if eta and eta != "Unknown":
                            note += f" | باقی‌مانده: {eta}"

                await status.update(
                    _status_text("⬇️", "در حال دانلود", percent=percent, note=note, details=details)
                )
            elif "[Merger]" in line or "Merging formats" in line:
                last_activity["t"] = time.monotonic()
                await status.update(
                    _status_text("🔧", "در حال ادغام ویدیو و صدا...", percent=100, details=details),
                    force=True,
                )
            elif "[ExtractAudio]" in line:
                last_activity["t"] = time.monotonic()
                await status.update(
                    _status_text("🎧", "در حال تبدیل به MP3...", percent=100, details=details),
                    force=True,
                )

    async def _read_stderr():
        async for raw_line in proc.stderr:
            stderr_chunks.append(raw_line)

    async def _stall_watchdog():
        # حتی با فیکس بافرینگ، ممکنه واقعاً چند ده ثانیه هیچ خط progress
        # جدیدی از yt-dlp نیاد (مثلاً سرعت شبکه واقعاً کنده). به‌جای اینکه
        # کاربر فکر کنه گیر کرده/کرش کرده، هر چند ثانیه یه پیام زنده
        # نشون می‌دیم که هنوز در حال کاره - با آخرین درصدی که داشتیم.
        while True:
            await asyncio.sleep(1.0)
            if disk_budget is not None and disk_budget.enabled and disk_budget.exceeded(dir_bytes(watch_dir)):
                too_large["disk"] = True
                logger.warning(
                    f"دانلود متوقف شد: دیسک سرور پر می‌شد (سهمیه {settings.DISK_BUDGET_MB}MB، "
                    f"حاشیه {settings.DISK_MARGIN_MB}MB)"
                )
                proc.kill()
                return
            if mem_abort_mb:
                _hard = _lowmem.hard_available_mb()
                if _hard is not None and _hard < mem_abort_mb:
                    too_large["mem"] = True
                    logger.warning(f"دانلود متوقف شد: RAM آزاد کانتینر {_hard}MB (< {mem_abort_mb}MB)")
                    proc.kill()
                    return
            if watch_dir and download_dir_exceeds(watch_dir, baseline, max_bytes):
                too_large["hit"] = True
                logger.warning(
                    f"دانلود yt-dlp از سقف حجم ({max_bytes // (1024 * 1024)}MB) رد شد، متوقف شد"
                )
                proc.kill()
                return
            idle = time.monotonic() - last_activity["t"]
            if idle >= 15.0:
                await status.update(
                    _status_text(
                        "⬇️", "در حال دانلود", percent=last_activity["percent"],
                        note=f"{int(idle)} ثانیه از آخرین گزارش گذشته", details=details,
                    )
                )

    watchdog_task = asyncio.create_task(_stall_watchdog())
    try:
        await asyncio.wait_for(
            asyncio.gather(_read_stdout(), _read_stderr(), proc.wait()),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        stderr_text = b"".join(stderr_chunks).decode(errors="ignore")
        return 1, (stderr_text + "\nخطا: دانلود بیش از حد مجاز طول کشید (timeout)")
    finally:
        watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watchdog_task

    stderr_text = b"".join(stderr_chunks).decode(errors="ignore")
    if too_large["disk"]:
        return 1, stderr_text + "\nERROR: NN_DISK_BUDGET: not enough server disk for this file. Aborting."
    if too_large["mem"]:
        return 1, stderr_text + "\nERROR: NN_LOW_MEMORY: server memory exhausted. Aborting."
    if too_large["hit"]:
        return 1, (
            stderr_text
            + "\nERROR: File is larger than max-filesize. Aborting."
        )
    return proc.returncode, stderr_text


# سایت‌های «کاتالوگ» (DRM؛ متادیتا از سایت، صدا از یوتیوب - DRM دور زده نمی‌شه) و
# «مستقیم» (فایل صوتی اصلی بدون DRM از API خودِ سایت) - utils/music_sources
_CATALOG_AUDIO_SITES = frozenset({
    SiteType.SPOTIFY.value, SiteType.APPLE_MUSIC.value, SiteType.DEEZER.value,
    SiteType.TIDAL.value, SiteType.ANGHAMI.value,
})
_DIRECT_AUDIO_SITES = frozenset({
    SiteType.AUDIOMACK.value, SiteType.CASTBOX.value, SiteType.APPLE_PODCASTS.value, SiteType.RADIOJAVAN.value,
})


def _SITE_FA(site: Optional[str]) -> str:
    from utils.music_sources import SITE_NAMES
    return SITE_NAMES.get(site or "", site or "این سایت")


def _audio_duration(path) -> Optional[int]:
    """مدت واقعی فایل صوتی (ثانیه) - برای send_audio؛ None اگه خونده نشد."""
    try:
        import mutagen

        f = mutagen.File(str(path))
        length = getattr(getattr(f, "info", None), "length", None)
        return int(round(length)) if length else None
    except Exception:
        return None


def _fix_audio_extension(path: Path) -> Path:
    """فایل‌هایی که از CDN پادکست بدون پسوند درست میان (مثلاً .../play/123)
    با ffprobe شناسایی و به .mp3/.m4a تغییر نام داده می‌شن تا تلگرام صوت بشناسه."""
    from utils.ytdlp_extra import AUDIO_EXTS
    if path.suffix.lower() in AUDIO_EXTS:
        return path
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=format_name", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip().lower()
    except Exception:
        out = ""
    ext = ".mp3" if "mp3" in out else ".m4a" if ("mp4" in out or "m4a" in out or "mov" in out) else (
        ".ogg" if "ogg" in out else ".mp3")
    new = path.with_suffix(ext) if path.suffix else Path(str(path) + ext)
    path.rename(new)
    return new


async def _fan_out_audio_tracks(session, job, job_id: int, track_urls: list[str]) -> int:
    """هر ترک آلبوم/پلی‌لیست یه job جدا (همون الگوی اسپاتیفای/ساندکلاود)؛
    پیام والد به پیشرفت «X از N» تبدیل می‌شه. تعداد jobهای ساخته‌شده رو برمی‌گردونه."""
    total = len(track_urls)
    batch = str(job_id)
    spawned = 0
    for idx, track_url in enumerate(track_urls, start=1):
        if await _job_is_cancelled(job_id):
            await DownloadJobCRUD.cancel_playlist(session, batch)
            return spawned
        try:
            sub_job = await DownloadJobCRUD.create(
                session,
                user_id=job.user_id, chat_id=job.chat_id, message_id=job.message_id,
                status_message_id=None, url=track_url, detected_site=job.detected_site,
                raw_domain=urlparse(track_url).netloc.lower(), file_type=FileType.AUDIO,
                playlist_id=batch, playlist_index=idx, playlist_total=total,
            )
            download_file.delay(sub_job.id, "best")
            spawned += 1
        except Exception as e:
            logger.warning(f"ساخت job جدا برای ترک {track_url} (job {job_id}) ناموفق بود: {e}")
    parent_done = await DownloadJobCRUD.update_status(session, job_id, DownloadStatus.DONE)
    if parent_done and job.status_message_id:
        try:
            if spawned:
                await bot.edit_message_text(
                    f"🎧 {spawned} تا آهنگ از این آلبوم/پلی‌لیست پیدا شد، شروع دانلود...\n{_progress_bar(0)}",
                    chat_id=job.chat_id, message_id=job.status_message_id, parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="❌ لغو همه", callback_data=f"cancel_dl:{job_id}", style="danger")
                    ]]),
                )
                poll_playlist_progress.apply_async(args=[job_id, batch], countdown=8)
            else:
                await bot.edit_message_text(
                    "❌ هیچ‌کدوم از ترک‌های این آلبوم/پلی‌لیست قابل صف‌کردن نبودن.",
                    chat_id=job.chat_id, message_id=job.status_message_id, parse_mode="HTML",
                )
        except Exception:
            pass
    return spawned


async def _download_direct_audio_source(session, job, job_id: int, temp_dir: Path, status, details,
                                        max_size_mb) -> Optional[Path]:
    """کست‌باکس / اپل‌پادکست / رادیوجوان: لینک واقعی فایل صوتی از API عمومی
    خودِ سایت، دانلود مستقیم، تگ و کاور. خطا = پیام شکست به کاربر و None.
    آلبوم/پلی‌لیست (رادیوجوان) فن‌اوت می‌شه و None برمی‌گرده (کار تمومه)."""
    from utils import music_sources as ms

    site = job.detected_site
    fa = _SITE_FA(site)

    async def _fail(reason: str, tech: Optional[str] = None):
        await DownloadJobCRUD.update_status(
            session, job_id, DownloadStatus.FAILED, error_msg=(tech or reason)[:255]
        )
        await DownloadStatsCRUD.increment_today(session, successful=False, site=site)
        await _notify_failure(job.chat_id, job_id, reason, message_id=job.message_id, tech_detail=tech)
        await _delete_status_message(job)
        _remove_job_dir(job_id)
        return None

    try:
        if ms.is_collection(site, job.url):
            urls = await ms.list_collection(site, job.url)
            if not urls:
                return await _fail(f"نتونستم لیست ترک‌های این آلبوم/پلی‌لیست رو از {fa} بگیرم.")
            await _fan_out_audio_tracks(session, job, job_id, urls)
            _remove_job_dir(job_id)
            return None

        info = await ms.fetch_info(
            site, job.url, getattr(settings, "STEEL_API_KEY", None), proxy=getattr(settings, "GEO_PROXY", None)
        )
        if not info or not info.audio_url:
            return await _fail(
                f"نتونستم فایل صوتی این لینک رو از {fa} پیدا کنم. ممکنه لینک اشتباه/حذف‌شده باشه "
                "یا فقط برای اعضای ویژه باشه.",
                f"{site}: resolver returned nothing for {job.url[:120]}",
            )
        await DownloadJobCRUD.update_status(
            session, job_id, DownloadStatus.DOWNLOADING,
            title=info.title, artist=info.artist, album=info.album,
            thumbnail_url=info.cover_url, duration=info.duration,
        )
        if info.audio_url.split("?")[0].lower().endswith(".m3u8"):
            path = await _download_hls_with_ffmpeg(info.audio_url, temp_dir, "audio.m4a", max_size_mb=max_size_mb)
        else:
            path = await _download_generic_file(
                info.audio_url, temp_dir, status=status, details=details,
                name_hint=info.title, max_size_mb=max_size_mb,
            )
        if not path or not path.exists() or path.stat().st_size == 0:
            return await _fail(f"دانلود فایل صوتی از {fa} ناموفق بود.", f"{site}: empty file")
        path = await asyncio.to_thread(_fix_audio_extension, path)
        try:
            await ms.tag_audio(path, info.title, info.artist, info.album, info.cover_url)
        except Exception as e:
            logger.warning(f"تگ‌گذاری فایل {site} برای job {job_id} ناموفق بود: {e}")
        real = _audio_duration(path)
        if real:
            await DownloadJobCRUD.update_status(session, job_id, DownloadStatus.DOWNLOADING, duration=real)
        return path
    except Exception as e:
        logger.error(f"دانلود {site} برای job {job_id} ناموفق بود: {e}")
        return await _fail(
            _classify_download_error(e) or f"دانلود از {fa} به مشکل خورد.",
            str(e),
        )


async def _probe_soundcloud_playlist_tracks(url: str) -> Optional[list[str]]:
    """با --flat-playlist می‌پرسه این لینک ساندکلاود یه ترک تکیه یا پلی‌لیست/ست.

    برخلاف اینکه بشه از روی خودِ متن URL فهمید (لینک‌های کوتاه‌شده‌ی اپ
    موبایل مثل on.soundcloud.com/xxxx هیچ نشونه‌ای تو مسیرشون ندارن)، این
    تابع واقعاً از yt-dlp می‌پرسه. اگه فقط یه ترک بود، یا probe fail/timeout
    شد، None برمی‌گردونه (یعنی: caller باید مسیر تک‌فایل معمولی رو بره).
    """
    try:
        from utils.ytdlp_extra import geo_proxy_args
        _geo = geo_proxy_args(url, getattr(settings, "GEO_PROXY", None), getattr(settings, "GEO_PROXY_DOMAINS", ""))
        list_cmd = [*YTDLP_CMD, '--flat-playlist', *_geo, '--print', '%(webpage_url)s', url]
        list_proc = await asyncio.create_subprocess_exec(
            *list_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, _ = await asyncio.wait_for(list_proc.communicate(), timeout=45)
        except asyncio.TimeoutError:
            list_proc.kill()
            await list_proc.wait()
            return None

        if list_proc.returncode != 0:
            return None

        track_urls = [
            line.strip() for line in stdout_bytes.decode(errors="ignore").splitlines()
            if line.strip()
        ]
        return track_urls or None
    except Exception as e:
        logger.debug(f"probe پلی‌لیست ساندکلاود برای {url[:60]}... ناموفق بود: {e}")
        return None


def run_async(coro):
    """اجرای async تابع در sync context"""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    
    return loop.run_until_complete(coro)


async def _download_generic_file(
    url: str, temp_dir: Path, status: Optional["_StatusUpdater"] = None, details: Optional[str] = None,
    extra_headers: Optional[dict] = None, name_hint: Optional[str] = None, refresh_url=None,
    max_size_mb: Optional[int] = None,
) -> Optional[Path]:
    """
    دانلود مستقیم فایل (Streamtape، هاست‌های فایل، لینک مستقیم ویدیو، گیت‌هاب و ...).

    حالا با utils/fast_download: اگه سرور Range قبول کنه، فایل‌های بزرگ با چند اتصال
    هم‌زمان (DIRECT_DOWNLOAD_CONNECTIONS، پیش‌فرض ۸) و resume تکه‌ای دانلود می‌شن؛
    وگرنه یه استریم تکی. حجم نهایی دقیقاً با Content-Length چک می‌شه (فایل ناقص =
    خطا). اسم فایل URL-دیکد می‌شه، حروف فارسی حفظ می‌شن و پسوند (.mp4 و ...) هیچ‌وقت
    بریده نمی‌شه. name_hint (مثلاً عنوان صفحه‌ی Streamtape) به اسم URL ترجیح داره.

    ریدایرکت‌ها دستی دنبال می‌شن و مقصد هر hop قبل از درخواست دوباره
    SSRF-check می‌شه (url_is_safe_to_fetch: شامل resolve DNS هم هست).

    سقف حجم (max_size_mb از BotConfig، پیش‌فرض تنظیمات env) حین دانلود
    اعمال می‌شه: fetch_to_file حجم اعلام‌شده رو قبل از نوشتن و بایت‌های
    واقعی رو حین استریم چک می‌کنه و با FileTooLarge (پیام فارسی آماده)
    متوقف می‌شه و فایل ناقص رو پاک می‌کنه.
    """
    from utils.fast_download import fetch_to_file

    # خیلی از CDNها درخواست‌های بدون User-Agent مرورگر رو 403 می‌کنن.
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
    }
    if extra_headers:
        headers.update(extra_headers)

    async def _progress(done: int, total: int, bps: float):
        if not status:
            return
        speed = f"{bps / (1024 * 1024):.1f} MB/s"
        if total:
            note = f"{done / 1048576:.1f} / {total / 1048576:.1f} مگابایت · ⚡ {speed}"
            await status.update(_status_text("⬇️", "در حال دانلود", percent=done / total * 100,
                                             note=note, details=details))
        else:
            note = f"{done / 1048576:.1f} مگابایت دانلود شد · ⚡ {speed}"
            await status.update(_status_text("⬇️", "در حال دانلود", note=note, details=details))

    connections = max(1, int(getattr(settings, "DIRECT_DOWNLOAD_CONNECTIONS", 8) or 1))
    limits = httpx.Limits(max_connections=connections + 4, max_keepalive_connections=connections + 4)
    timeout = httpx.Timeout(60.0, connect=20.0)
    async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, headers=headers, limits=limits) as client:
        res = await fetch_to_file(
            client, url, temp_dir,
            safety_check=url_is_safe_to_fetch,
            progress=_progress,
            name_hint=name_hint,
            connections=connections,
            refresh_url=refresh_url,
            max_bytes=_effective_max_size_mb(max_size_mb) * 1024 * 1024,
        )
    logger.info(
        f"دانلود مستقیم: {res.path.name} {res.size} بایت (انتظار {res.expected}) در {res.seconds:.1f}s "
        f"= {res.mb_per_s:.2f} MB/s، {'موازی ×' + str(res.connections) if res.parallel else 'تکی'}"
    )
    return res.path


async def _download_hls_with_ffmpeg(
    hls_url: str, temp_dir: Path, filename: str = "video.mp4",
    max_size_mb: Optional[int] = None,
) -> Optional[Path]:
    """
    دانلود یه استریم HLS (.m3u8) و mux کردنش به یه mp4 معمولی، با ffmpeg.
    برخلاف _download_generic_file (که فقط یه GET ساده می‌زنه)، این تابع برای
    لینک‌های .m3u8 لازمه - چون خودِ فایل .m3u8 فقط یه playlist متنیه که به
    سگمنت‌های واقعی ویدیو اشاره می‌کنه؛ httpx به‌تنهایی نمی‌تونه سگمنت‌ها رو
    دانلود و به هم بچسبونه. (برای Story Pin/Idea Pin پینترست لازم شد، چون
    ویدیوی این نوع پین‌ها همیشه HLS ئه، نه mp4 مستقیم.)

    سقف حجم با -fs خود ffmpeg اعمال می‌شه (یه بایت بیشتر از سقف تا فایل
    دقیقاً هم‌اندازه‌ی سقف با فایل بریده‌شده اشتباه نشه)؛ رد شدن از سقف
    فایل ناقص رو پاک و FileTooLarge پرت می‌کنه.
    """
    output_path = temp_dir / filename
    max_bytes = _effective_max_size_mb(max_size_mb) * 1024 * 1024
    try:
        result = subprocess.run(
            [
                'ffmpeg', '-y',
                '-i', hls_url,
                '-c', 'copy',
                '-bsf:a', 'aac_adtstoasc',
                '-fs', str(max_bytes + 1),
                str(output_path),
            ],
            capture_output=True,
            timeout=180,
        )
        if output_path.exists() and output_path.stat().st_size > max_bytes:
            size = output_path.stat().st_size
            output_path.unlink(missing_ok=True)
            raise FileTooLarge(max_bytes, size)
        if result.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
            return output_path
        logger.error(f"دانلود HLS با ffmpeg ناموفق بود: {result.stderr.decode(errors='ignore')[:500]}")
    except FileTooLarge:
        raise
    except Exception as e:
        logger.error(f"خطا در دانلود HLS با ffmpeg: {e}")
    return None


def _ff_threads() -> list[str]:
    """['-threads','1'] روی هاست کم‌حافظه: ffmpeg وگرنه به تعداد CPUهای *میزبان* (مثلاً ۱۲) ترد
    دیکود می‌سازه؛ تامبنیل یه 1080p با ۱۲ ترد ~۱۲۰ مگ، با ۱ ترد ~۴۰ مگ (OOM کانتینر ۵۱۲ مگی)."""
    from utils import lowmem

    return lowmem.thread_args()


def _generate_thumbnail(video_path: Path, temp_dir: Path) -> Optional[Path]:
    """
    ساخت تامبنیل (عکس پیش‌نمایش) از ویدیو با ffmpeg، تا تلگرام صفحه‌ی سیاه
    نشون نده و قبل از پخش، عکس واقعی از ویدیو دیده بشه.
    """
    thumb_path = temp_dir / "thumb.jpg"

    # اول از ثانیه ۱ امتحان می‌کنیم، اگه ویدیو کوتاه‌تر از این بود از فریم اول
    for seek_time in ("00:00:01.000", "00:00:00.000"):
        try:
            result = subprocess.run(
                [
                    'ffmpeg', '-y',
                    '-ss', seek_time,
                    *_ff_threads(),
                    '-i', str(video_path),
                    '-vframes', '1',
                    '-vf', 'scale=320:-2',
                    *_ff_threads(),
                    str(thumb_path),
                ],
                capture_output=True,
                timeout=30,
            )
            if result.returncode == 0 and thumb_path.exists() and thumb_path.stat().st_size > 0:
                return thumb_path
        except Exception as e:
            logger.warning(f"ساخت تامبنیل ناموفق ({seek_time}): {e}")

    return None


_THUMB_MAX_BYTES = 200 * 1024  # سقف thumbnail تلگرام: JPEG زیر ۲۰۰KB
_THUMB_MAX_DIM = 320           # و حداکثر ۳۲۰×۳۲۰


def _sanitize_thumbnail(src: Path, dst: Optional[Path] = None) -> Optional[Path]:
    """تامبنیل/کاور رو به محدودیت‌های تلگرام (JPEG، ≤320px، <200KB) می‌رسونه
    (audit 19). کاور خام اسپاتیفای/یوتیوب می‌تونه PNG/WebP بزرگ باشه و
    تلگرام کل send_audio رو رد کنه؛ فایل دانلودشده نباید به‌خاطر کاور از
    دست بره. خروجی نامعتبر/غیرقابل‌تبدیل = None (ارسال بدون تامبنیل)."""
    try:
        src = Path(src)
        if not src.exists() or src.stat().st_size == 0:
            return None
        dst = Path(dst) if dst else src.with_name(src.stem + "_tg.jpg")
        try:
            from PIL import Image
        except ImportError:
            # بدون Pillow فقط JPEGِ از قبل معتبر رو قبول کن
            data = src.read_bytes()[:3]
            if data[:2] == b"\xff\xd8" and src.stat().st_size <= _THUMB_MAX_BYTES:
                return src
            return None
        with Image.open(src) as img:
            img = img.convert("RGB")
            img.thumbnail((_THUMB_MAX_DIM, _THUMB_MAX_DIM))
            for quality in (85, 70, 55, 40):
                img.save(dst, "JPEG", quality=quality)
                if dst.stat().st_size <= _THUMB_MAX_BYTES:
                    return dst
            # هنوز بزرگه: ابعاد رو نصف کن و دوباره
            img.thumbnail((_THUMB_MAX_DIM // 2, _THUMB_MAX_DIM // 2))
            img.save(dst, "JPEG", quality=60)
            if dst.stat().st_size <= _THUMB_MAX_BYTES:
                return dst
        return None
    except Exception as e:
        logger.warning(f"اعتبارسنجی/تبدیل تامبنیل {src} ناموفق بود: {e}")
        return None


def _prepare_video_note(video_path: Path, temp_dir: Path) -> Optional[Path]:
    """
    تبدیل ویدیوی دانلودشده به فرمت «پیام ویدیویی» (گرد) تلگرام:
    - کراپ مربعی از وسط فریم (چون تلگرام فقط ویدیوی مربعی رو به‌صورت گرد نشون می‌ده)
    - ریسایز به 384x384 (برای حجم و سرعت ارسال مناسب)
    - محدود کردن به حداکثر 60 ثانیه (محدودیت پیام‌های ویدیویی تلگرام)
    """
    output_path = temp_dir / "video_note.mp4"
    try:
        result = subprocess.run(
            [
                'ffmpeg', '-y',
                *_ff_threads(),
                '-i', str(video_path),
                '-t', '60',
                '-vf', "crop='min(iw,ih)':'min(iw,ih)',scale=384:384",
                '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
                '-c:a', 'aac', '-b:a', '128k', *_ff_threads(),
                '-movflags', '+faststart',
                str(output_path),
            ],
            capture_output=True,
            timeout=180,
        )
        if result.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
            return output_path
        logger.error(f"خطا در ساخت پیام ویدیویی: {result.stderr}")
    except Exception as e:
        logger.error(f"خطا در ساخت پیام ویدیویی: {e}")
    return None


LOW_DISK_ALERT_KEY = "low_disk_alert_at"
LOW_DISK_ALERT_INTERVAL = 3600  # حداکثر ساعتی یک هشدار به ادمین‌ها


async def _alert_admins_low_disk(session, free) -> None:
    now = int(time.time())
    try:
        last = await BotConfigCRUD.get_int(session, LOW_DISK_ALERT_KEY, 0)
    except Exception:
        last = 0
    if now - last < LOW_DISK_ALERT_INTERVAL:
        return
    await BotConfigCRUD.set(session, LOW_DISK_ALERT_KEY, str(now))
    text = (
        f"⚠️ <b>فضای دیسک کمه</b>: فقط {human_size(free)} آزاده "
        f"(حداقل لازم: {settings.MIN_FREE_DISK_MB} MB).\n"
        "دانلودهای جدید تا آزاد شدن فضا شروع نمی‌شن."
    )
    for admin_id in settings.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception as e:
            logger.warning(f"ارسال هشدار کمبود دیسک به ادمین {admin_id} ناموفق بود: {e}")


@celery_app.task(bind=True, queue='download')
def download_file(self, job_id: int, quality: str = "best"):
    """دانلود فایل"""
    logger.info(f"شروع دانلود job {job_id} با کیفیت {quality}")

    # قبل از شروع، منتظر یه اسلات خالی از سقف MAX_CONCURRENT_DOWNLOADS می‌مونیم.
    # بدون این، اگه مثلاً ۵۰۰ نفر همزمان لینک بفرستن، همه‌شون همزمان
    # yt-dlp/ffmpeg رو استارت می‌کنن و کل CPU/پهنای‌باند سرور اشغال می‌شه.
    limit = settings.MAX_CONCURRENT_DOWNLOADS
    poll_interval = 3
    max_wait = settings.DOWNLOAD_TIMEOUT  # بیشتر از این یعنی صف واقعاً گیر کرده
    waited = 0
    while not concurrency.try_acquire(job_id, limit):
        if waited == 0:
            logger.info(f"ظرفیت دانلود همزمان پره (سقف {limit})، job {job_id} منتظر موند")
        if waited >= max_wait:
            run_async(_notify_capacity_timeout(job_id))
            return None
        time.sleep(poll_interval)
        waited += poll_interval

    async def _download():
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_id(session, job_id)
            if not job:
                return None

            if job.status in (DownloadStatus.CANCELLED, DownloadStatus.DONE):
                logger.info(f"job {job_id} قبل از شروع لغو/تموم شده بود، رد شد")
                return None

            # چک فضای آزاد دیسک *قبل* از هر دانلود (نه فقط هر ۱۵ دقیقه): دانلود
            # روی دیسکِ تقریباً پر، هم خودش نصفه می‌مونه هم بقیه‌ی jobها رو خراب می‌کنه
            enough, free = has_free_space(settings.TEMP_DIR, settings.MIN_FREE_DISK_MB)
            if not enough:
                logger.warning(f"job {job_id}: فضای آزاد دیسک کمه ({human_size(free)})، دانلود شروع نشد")
                await DownloadJobCRUD.update_status(
                    session, job_id, DownloadStatus.FAILED, error_msg="low disk space"
                )
                await _notify_failure(
                    job.chat_id, job_id,
                    "💾 فضای سرور موقتاً پره و دانلود شروع نشد. چند دقیقه دیگه دوباره امتحان کن.",
                    message_id=job.message_id,
                )
                await _delete_status_message(job)
                await _alert_admins_low_disk(session, free)
                return None

            # بروزرسانی وضعیت — مشروط/اتمیک: اگه بین چک بالا و این‌جا لغو
            # شده باشه (یا DONE)، آپدیت رد می‌شه و دانلود اصلاً شروع نمی‌شه.
            # FAILED (stale-check اشتباهی) هم رد می‌شه ولی اون‌جا ادامه
            # می‌دیم: فایل که رسید DONE روش می‌نویسه، بهتر از هیچی.
            if not await DownloadJobCRUD.update_status(
                session, job_id, DownloadStatus.DOWNLOADING
            ) and await _job_status(job_id) in (
                DownloadStatus.CANCELLED, DownloadStatus.DONE,
            ):
                logger.info(f"job {job_id} قبل از شروع دانلود لغو/تموم شده بود، رد شد")
                return None

            # نوار وضعیت زنده - همون پیام «در حال دانلود...» رو با درصد پیشرفت آپدیت می‌کنه
            status = _StatusUpdater(job)
            _details = (
                f"🌐 سایت: {html.escape(job.detected_site or '-')}\n"
                f"🎚 کیفیت: {html.escape(quality)}\n"
                f"🔗 لینک: {html.escape(job.url[:70])}{'…' if len(job.url) > 70 else ''}"
            )
            await status.update(
                _status_text("⬇️", "در حال دانلود", percent=0, details=_details), force=True
            )

            try:
                # ایجاد پوشه مؤقت
                temp_dir = Path(settings.TEMP_DIR) / str(job_id)
                temp_dir.mkdir(parents=True, exist_ok=True)

                # سقف حجم رو یه بار اول کار می‌خونیم و به همه‌ی شاخه‌های
                # دانلود پاس می‌دیم تا حین دانلود اعمال بشه (نه فقط چک
                # بعد از تموم شدن دانلود که دیسک رو قبلش پر کرده بود).
                # هر ترک پلی‌لیست job جداست و سقف برای هر فایل اعمال می‌شه.
                max_size_mb = await BotConfigCRUD.get_int(
                    session, "max_file_size_mb", settings.MAX_FILE_SIZE_MB
                )
                # سقف تلگرام (۲ گیگ) فقط برای آپلود تو تلگرامه. وقتی کاربر لینک
                # مستقیم خواسته، دانلود تا جای خالی دیسک ادامه پیدا می‌کنه و اگه
                # فایل از سقف تلگرام بزرگ‌تر شد فقط لینک مستقیم می‌گیره.
                tg_cap_mb = max_size_mb
                if getattr(job, "want_direct_link", False) and settings.DIRECT_LINK_ENABLED and not is_adult_url(job.url):
                    max_size_mb = max(max_size_mb, int(getattr(settings, "DIRECT_LINK_MAX_MB", 0) or 50000))
                if is_adult_url(job.url):
                    # ۱۸+: پوشه‌ی کار اگه جا بشه روی RAM (tmpfs)، وگرنه دیسک؛
                    # در هر دو حالت بلافاصله بعد از ارسال/شکست پاک می‌شه
                    from utils.adult_privacy import prepare_job_dir
                    temp_dir, _in_ram = prepare_job_dir(settings.TEMP_DIR, job_id, max_size_mb)
                    logger.info(f"job {job_id}: ۱۸+ - پوشه‌ی کار {'RAM' if _in_ram else 'دیسک موقت'}")

                # این متغیر رو هر شاخه (توییتر/پینترست/اینستاگرام/تیک‌تاک/yt-dlp
                # عمومی) موقع موفقیت پر می‌کنه، تا تو لاگ نهایی دقیقاً معلوم باشه
                # فایل از کدوم روش دانلود شده - قبلاً همه‌جا فقط "دانلود موفق"
                # می‌نوشت و برای فهمیدن مسیر واقعی باید کل لاگ رو دستی می‌گشتی.
                download_method = "yt-dlp"

                if job.detected_site == SiteType.TWITTER.value:
                    # مسیر مخصوص توییتر/ایکس - بدون yt-dlp، مستقیم از GraphQL توییتر
                    # (چون این‌روزها اکسترکتور توییتر تو yt-dlp خیلی ناپایداره)
                    try:
                        from utils.twitter_downloader import fetch_tweet

                        tweet = await fetch_tweet(job.url)
                        if not tweet or not tweet.medias:
                            raise RuntimeError("مدیایی برای این توییت پیدا نشد")

                        wanted_type = "video" if job.file_type == FileType.VIDEO else "photo"
                        media = next((m for m in tweet.medias if m.type == wanted_type), tweet.medias[0])

                        download_method = "twitter-graphql"
                        file_path = await _download_generic_file(media.url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb)

                        # لینک‌های مدیای توییتر معمولاً تو مسیرشون پسوند درست دارن،
                        # ولی برای اطمینان، اگه پسوند نداشت دستی اضافه می‌کنیم
                        if file_path and not file_path.suffix:
                            ext = ".mp4" if media.type == "video" else ".jpg"
                            new_path = file_path.with_suffix(ext)
                            file_path.rename(new_path)
                            file_path = new_path
                    except Exception as e:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg=f"خطا در دانلود از توییتر: {str(e)[:255]}"
                        )
                        logger.error(f"خطا در دانلود توییتر برای job {job_id}: {e}")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        _reason = _classify_download_error(e) or (
                            "دانلود از توییتر/X با خطا مواجه شد. ممکنه توییت حذف شده، خصوصی باشه یا "
                            "توییتر موقتاً محدودیت گذاشته باشه."
                        )
                        await _notify_failure(
                            job.chat_id, job_id,
                            _reason,
                            message_id=job.message_id,
                            tech_detail=str(e),
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                    if not file_path or not file_path.exists():
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="فایلی پیدا نشد"
                        )
                        logger.error(f"فایلی برای job {job_id} بعد از دانلود توییتر پیدا نشد")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "دانلود از توییتر به مشکل خورد و چیزی روی سرور پیدا نشد.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                elif job.detected_site == SiteType.PINTEREST.value:
                    # مسیر مخصوص پینترست - بدون yt-dlp (اکسترکتورش پین عکسی رو
                    # پشتیبانی نمی‌کنه و برای ویدیو هم گاهی ۴۰۴ تقلبی می‌ده)،
                    # مستقیم لینک واقعیِ عکس/ویدیوی پین رو می‌گیریم و دانلود می‌کنیم.
                    try:
                        from utils.pinterest_downloader import fetch_pinterest_pin

                        pin_media = await fetch_pinterest_pin(job.url)
                        if not pin_media:
                            raise RuntimeError("مدیایی برای این پین پیدا نشد")

                        download_method = f"pinterest-direct ({pin_media.type}{'/hls' if pin_media.is_hls else ''})"
                        if pin_media.is_hls:
                            # Story Pin/Idea Pin - لینک .m3u8 ئه، با httpx معمولی
                            # قابل دانلود نیست، باید با ffmpeg mux بشه
                            await status.update(
                                _status_text("⬇️", "در حال دانلود ویدیوی Story Pin...", details=_details),
                                force=True,
                            )
                            file_path = await _download_hls_with_ffmpeg(
                                pin_media.url, temp_dir, max_size_mb=max_size_mb
                            )
                        else:
                            file_path = await _download_generic_file(
                                pin_media.url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                            )
                        if file_path and not file_path.suffix:
                            ext = ".mp4" if pin_media.type == "video" else ".jpg"
                            new_path = file_path.with_suffix(ext)
                            file_path.rename(new_path)
                            file_path = new_path

                        if pin_media.title and not job.title:
                            await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DOWNLOADING, title=pin_media.title
                            )
                    except Exception as e:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg=f"خطا در دانلود از پینترست: {str(e)[:255]}"
                        )
                        logger.error(f"خطا در دانلود پین پینترست برای job {job_id}: {e}")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        _reason = _classify_download_error(e) or (
                            "نتونستم این پین رو از پینترست دانلود کنم. ممکنه پین حذف شده یا "
                            "لینک منقضی شده باشه."
                        )
                        await _notify_failure(
                            job.chat_id, job_id,
                            _reason,
                            message_id=job.message_id,
                            tech_detail=str(e),
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                    if not file_path or not file_path.exists():
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="فایلی پیدا نشد"
                        )
                        logger.error(f"فایلی برای job {job_id} بعد از دانلود پین پینترست پیدا نشد")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "دانلود از پینترست به مشکل خورد و چیزی روی سرور پیدا نشد.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                elif (
                    job.detected_site in (SiteType.INSTAGRAM.value, SiteType.INSTAGRAM_REEL.value)
                    and job.file_type == FileType.PHOTO
                ):
                    # پست عکسی/کاروسل اینستاگرام - yt-dlp این‌ها رو پشتیبانی
                    # نمی‌کنه (فقط ویدیو/ریلز)، برای همین مستقیم از API داخلی
                    # اینستاگرام می‌گیریم. اگه موزیک پس‌زمینه هم داشته باشه،
                    # جدا دانلود و به‌عنوان فایل صوتی جدا ارسال می‌شه.
                    ig_album_sent = False
                    try:
                        from utils.instagram_downloader import fetch_instagram_post

                        ig_post = await fetch_instagram_post(job.url, cookie_file=settings.INSTAGRAM_COOKIE_FILE)
                        if not ig_post or not ig_post.items:
                            raise RuntimeError("مدیایی برای این پست اینستاگرام پیدا نشد")

                        if len(ig_post.items) > 1:
                            # کاروسل چند‌آیتمی - چون یه job فقط یه فایل اصلی رو از طریق
                            # صفِ آپلود معمولی می‌فرسته، همه‌ی آیتم‌ها رو همین‌جا دانلود
                            # و یه‌جا به‌صورت آلبوم (media group) می‌فرستیم
                            downloaded = []
                            for idx, sub_item in enumerate(ig_post.items[:20]):  # سقف کاروسل اینستاگرام: ۲۰ آیتم (Rich Message تا ۵۰ مدیا می‌گیره)
                                try:
                                    sub_path = await _download_generic_file(
                                        sub_item.url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                                    )
                                    if sub_path and not sub_path.suffix:
                                        ext = ".mp4" if sub_item.type == "video" else ".jpg"
                                        renamed = sub_path.with_name(f"{sub_path.name}_{idx}{ext}")
                                        sub_path.rename(renamed)
                                        sub_path = renamed
                                    if sub_path and sub_path.exists():
                                        downloaded.append((sub_item.type, sub_path))
                                except Exception as e:
                                    logger.warning(
                                        f"دانلود آیتم {idx} کاروسل اینستاگرام ناموفق بود (job {job_id}): {e}"
                                    )

                            if not downloaded:
                                raise RuntimeError("هیچ‌کدوم از آیتم‌های کاروسل دانلود نشدن")

                            if await _job_is_cancelled(job_id):
                                logger.info(f"job {job_id} موقع دانلود کاروسل لغو شده بود، ارسال نشد")
                                _remove_job_dir(job_id)
                                return None

                            safe_title, caption_body = _build_caption_header_and_body(job)

                            # فرمت اصلی: Rich Message اسلایدی (tg-slideshow) -
                            # مثل کاروسل اینستاگرام ورق می‌خوره. اگه به هر
                            # دلیلی رد شد (نسخه‌ی Local Bot API، سینتکس،
                            # فایل خراب)، فال‌بک به آلبوم معمولی قدیمی.
                            sent_as_slideshow = False
                            rich_message = build_slideshow_rich_message(
                                safe_title, caption_body, downloaded,
                                site_label=job.detected_site or "instagram",
                            )
                            if rich_message is not None:
                                try:
                                    await bot.send_rich_message(job.chat_id, rich_message)
                                    sent_as_slideshow = True
                                    ig_album_sent = True
                                except Exception as e:
                                    logger.warning(
                                        f"ارسال اسلایدشوی Rich Message برای job {job_id} رد شد، "
                                        f"فال‌بک به آلبوم: {e}"
                                    )
                            if not sent_as_slideshow:
                                album_caption = f"<b>🖼 {safe_title}</b>\n{caption_body}"
                                media_group = []
                                for i, (m_type, m_path) in enumerate(downloaded[:10]):
                                    cap = album_caption if i == 0 else None
                                    cap_kwargs = {"caption": cap, "parse_mode": "HTML"} if cap else {}
                                    if m_type == "video":
                                        media_group.append(InputMediaVideo(media=FSInputFile(str(m_path)), **cap_kwargs))
                                    else:
                                        media_group.append(InputMediaPhoto(media=FSInputFile(str(m_path)), **cap_kwargs))
                                await bot.send_media_group(job.chat_id, media=media_group)
                                ig_album_sent = True

                            if job.message_id:
                                try:
                                    await bot.set_message_reaction(
                                        job.chat_id, job.message_id,
                                        reaction=[ReactionTypeEmoji(emoji="👍")],
                                    )
                                except Exception as e:
                                    logger.warning(f"گذاشتن ری‌اکشن برای job {job_id} ممکن نشد: {e}")

                            # موزیک پس‌زمینه (اگه پست داشته باشه)
                            if ig_post.music_url and not await _job_is_cancelled(job_id):
                                try:
                                    music_path = await _download_generic_file(
                                        ig_post.music_url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                                    )
                                    if music_path and music_path.exists():
                                        music_caption = (
                                            f"🎵 {html.escape(ig_post.music_title)}" if ig_post.music_title else None
                                        )
                                        _ig_msg = await bot.send_audio(
                                            job.chat_id,
                                            FSInputFile(str(music_path)),
                                            caption=music_caption,
                                            parse_mode="HTML" if music_caption else None,
                                        )
                                        from worker.vault_jobs import mirror_media_now
                                        await mirror_media_now(bot, _ig_msg, await _vault_info(
                                            session, job, title=ig_post.music_title or "", quality="audio",
                                            size_mb=None, duration=None))
                                except Exception as e:
                                    logger.warning(
                                        f"دانلود/ارسال موزیک پس‌زمینه‌ی پست اینستاگرام ناموفق بود (job {job_id}): {e}"
                                    )

                            total_size_mb = sum(p.stat().st_size for _, p in downloaded) / (1024 * 1024)
                            await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DONE, file_size_mb=total_size_mb
                            )
                            await DownloadStatsCRUD.increment_today(
                                session, successful=True, size_mb=total_size_mb, site=job.detected_site
                            )
                            logger.info(f"✅ {'اسلایدشو' if sent_as_slideshow else 'آلبوم'} اینستاگرام ارسال شد (job {job_id}, {len(downloaded)} آیتم)")
                            await _delete_status_message(job)
                            _remove_job_dir(job_id)
                            return "album_sent"

                        main_item = ig_post.items[0]
                        download_method = f"instagram-api ({main_item.type})"
                        file_path = await _download_generic_file(
                            main_item.url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                        )
                        if file_path and not file_path.suffix:
                            ext = ".mp4" if main_item.type == "video" else ".jpg"
                            new_path = file_path.with_suffix(ext)
                            file_path.rename(new_path)
                            file_path = new_path
                        # پیش‌نمایش کوچیک (کاور/تامبنیل چند کیلوبایتی) موفقیت نیست
                        if (
                            main_item.type == "photo" and file_path and file_path.exists()
                            and file_path.stat().st_size < 20 * 1024
                        ):
                            raise RuntimeError(
                                "اینستاگرام فقط یه پیش‌نمایش کوچیک داد (احتمالاً محدودیت موقت IP)؛ "
                                "دوباره بفرست یا ادمین کوکی رو از /admin ← 🍪 تازه کنه"
                            )

                        # موزیک پس‌زمینه (اگه پست داشته باشه) - چون یه job فقط یه
                        # فایل اصلی داره، این رو جدا از صفِ آپلود معمولی، همین‌جا
                        # به‌عنوان یه پیام صوتی اضافه می‌فرستیم
                        if ig_post.music_url and not await _job_is_cancelled(job_id):
                            try:
                                music_path = await _download_generic_file(
                                    ig_post.music_url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                                )
                                if music_path and music_path.exists():
                                    music_caption = f"🎵 {html.escape(ig_post.music_title)}" if ig_post.music_title else None
                                    _ig_msg = await bot.send_audio(
                                        job.chat_id,
                                        FSInputFile(str(music_path)),
                                        caption=music_caption,
                                        parse_mode="HTML" if music_caption else None,
                                    )
                                    from worker.vault_jobs import mirror_media_now
                                    await mirror_media_now(bot, _ig_msg, await _vault_info(
                                        session, job, title=ig_post.music_title or "", quality="audio",
                                        size_mb=None, duration=None))
                            except Exception as e:
                                logger.warning(
                                    f"دانلود/ارسال موزیک پس‌زمینه‌ی پست اینستاگرام ناموفق بود (job {job_id}): {e}"
                                )
                    except Exception as e:
                        if ig_album_sent:
                            # آلبوم به کاربر رسیده؛ خطای بعدی (DB/آمار) نباید
                            # FAILED + پیام شکست + تلاش‌دوباره (تکراری) بسازه
                            logger.error(
                                f"خطا بعد از ارسال آلبوم اینستاگرام job {job_id} "
                                f"(فایل رسیده، FAILED ثبت نمی‌شه): {e}"
                            )
                            try:
                                await session.rollback()
                                await DownloadJobCRUD.update_status(
                                    session, job_id, DownloadStatus.DONE
                                )
                                await session.refresh(job)
                            except Exception:
                                pass
                            await _delete_status_message(job)
                            _remove_job_dir(job_id)
                            return "album_sent"
                        if await _job_is_cancelled(job_id):
                            logger.info(f"job {job_id} لغو شده بود، خطای اینستاگرام نادیده گرفته شد: {e}")
                            _remove_job_dir(job_id)
                            return None
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg=f"خطا در دانلود پست اینستاگرام: {str(e)[:255]}"
                        )
                        logger.error(f"خطا در دانلود پست عکسی اینستاگرام برای job {job_id}: {e}")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        _reason = _classify_download_error(e) or (
                            "نتونستم این پست اینستاگرام رو دانلود کنم. ممکنه پست حذف شده، خصوصی "
                            "باشه یا اینستاگرام موقتاً محدودیت گذاشته باشه."
                        )
                        await _notify_failure(
                            job.chat_id, job_id,
                            _reason,
                            message_id=job.message_id,
                            tech_detail=str(e),
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                    if not file_path or not file_path.exists():
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="فایلی پیدا نشد"
                        )
                        logger.error(f"فایلی برای job {job_id} بعد از دانلود پست اینستاگرام پیدا نشد")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "دانلود از اینستاگرام به مشکل خورد و چیزی روی سرور پیدا نشد.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                elif job.file_type == FileType.DOCUMENT:
                    # لینک‌های مستقیم فایل (گیت‌هاب و مشابه) - yt-dlp نمی‌فهمدشون
                    try:
                        download_url = job.url
                        apk_title = None
                        extra_headers = None
                        name_hint = None
                        refresh_url = None
                        if job.detected_site == SiteType.APKPURE.value:
                            # این یکی لینک صفحه‌ی اپه، نه خودِ فایل؛ اول باید لینک
                            # مستقیم دانلود رو از تو HTML صفحه پیدا کنیم.
                            await status.update(
                                _status_text("🔍", "در حال پیدا کردن لینک مستقیم دانلود...", details=_details),
                                force=True,
                            )
                            apk_info = await resolve_apkpure_download(job.url)
                            if not apk_info:
                                raise RuntimeError(
                                    "لینک مستقیم دانلود پیدا نشد (احتمالاً ساختار صفحه‌ی "
                                    "APKPure عوض شده یا اپ حذف شده)"
                                )
                            download_url = apk_info.download_url
                            apk_title = apk_info.title

                        elif job.detected_site == SiteType.PIXELDRAIN.value:
                            await status.update(
                                _status_text("🔍", "در حال پیدا کردن فایل...", details=_details), force=True,
                            )
                            pd_info = await resolve_pixeldrain(job.url)
                            if not pd_info:
                                raise RuntimeError("فایل روی Pixeldrain پیدا نشد (احتمالاً حذف شده یا لینک اشتباهه)")
                            download_url = pd_info.download_url
                            apk_title = pd_info.title

                        elif job.detected_site == SiteType.DROPBOX.value:
                            db_info = resolve_dropbox(job.url)
                            if not db_info:
                                raise RuntimeError("لینک Dropbox قابل تبدیل به لینک مستقیم نبود")
                            download_url = db_info.download_url
                            apk_title = db_info.title

                        elif job.detected_site == SiteType.GOFILE.value:
                            await status.update(
                                _status_text("🔍", "در حال خوندن محتوای پوشه‌ی Gofile...", details=_details), force=True,
                            )
                            gf_files = await resolve_gofile(job.url)
                            if not gf_files:
                                raise RuntimeError(
                                    "محتوای این لینک Gofile پیدا نشد (ممکنه پوشه پسورد داشته باشه یا API سایت عوض شده باشه)"
                                )
                            if len(gf_files) > 1:
                                logger.warning(
                                    f"لینک Gofile job {job_id} یه پوشه با {len(gf_files)} فایله؛ "
                                    f"فعلاً فقط اولین فایل دانلود می‌شه (ارسال چندفایلی هنوز پیاده نشده)."
                                )
                            gf_info = gf_files[0]
                            download_url = gf_info.download_url
                            apk_title = gf_info.title
                            extra_headers = gf_info.extra_headers

                        elif job.detected_site == SiteType.FILELU.value:
                            await status.update(
                                _status_text("🔍", "در حال گرفتن لینک مستقیم از FileLu...", details=_details), force=True,
                            )
                            fl_info = await resolve_filelu(job.url, settings.FILELU_API_KEY)
                            if not fl_info:
                                raise RuntimeError(
                                    "دانلود از FileLu ناموفق بود (کلید API تنظیم نشده، اعتبارش تموم شده، یا فایل حذف شده)"
                                )
                            download_url = fl_info.download_url
                            apk_title = fl_info.title

                        elif job.detected_site == SiteType.MEDIAFIRE.value:
                            await status.update(
                                _status_text("🔍", "در حال پیدا کردن لینک مستقیم دانلود...", details=_details), force=True,
                            )
                            mf_info = await resolve_mediafire(job.url)
                            if not mf_info:
                                raise RuntimeError("لینک مستقیم دانلود از MediaFire پیدا نشد (احتمالاً فایل حذف شده)")
                            download_url = mf_info.download_url
                            apk_title = mf_info.title

                        elif job.detected_site == SiteType.GOOGLE_DRIVE.value:
                            await status.update(
                                _status_text("🔍", "در حال آماده‌سازی لینک Google Drive...", details=_details), force=True,
                            )
                            gd_info = await resolve_google_drive(job.url)
                            if not gd_info:
                                raise RuntimeError("لینک Google Drive قابل پردازش نبود (شاید private باشه)")
                            download_url = gd_info.download_url
                            apk_title = gd_info.title

                        elif job.detected_site == SiteType.STREAMTAPE.value:
                            # yt-dlp اکسترکتور Streamtape نداره. توکن get_video به IP
                            # گره خورده، پس همین‌جا (روی همون ماشینی که دانلود می‌کنه)
                            # صفحه رو می‌گیریم و بلافاصله دانلود می‌کنیم.
                            from utils.streamtape import download_headers, resolve_streamtape
                            await status.update(
                                _status_text("🔍", "در حال گرفتن لینک دانلود از Streamtape...", details=_details),
                                force=True,
                            )
                            st_video = await resolve_streamtape(job.url)
                            download_url = st_video.download_url
                            from utils.filename import decode_name
                            apk_title = decode_name(st_video.title)
                            extra_headers = download_headers(st_video)
                            name_hint = apk_title

                            async def refresh_url(_u=job.url):
                                from utils.streamtape import resolve_final_url
                                return await resolve_final_url(_u)

                        elif job.detected_site == SiteType.MEGA.value:
                            # MEGA فرق داره: چون فایل رمزنگاری‌شده‌ست، خودِ mega.py هم‌زمان
                            # دانلود و رمزگشایی می‌کنه و مستقیم فایل رو تو temp_dir می‌ذاره
                            # (نه اینکه یه لینک بده تا _download_generic_file دانلودش کنه).
                            await status.update(
                                _status_text("⬇️", "در حال دانلود و رمزگشایی از MEGA...", details=_details), force=True,
                            )
                            mega_info = await download_mega_file(
                                job.url, str(temp_dir),
                                max_bytes=max_size_mb * 1024 * 1024,
                            )
                            if not mega_info:
                                raise RuntimeError(
                                    "دانلود از MEGA ناموفق بود (لینک نامعتبره یا کتابخونه‌ی mega.py نصب نیست)"
                                )
                            file_path = Path(mega_info.download_url)  # این‌جا مسیر فایله نه URL
                            apk_title = mega_info.title
                            download_url = None  # دیگه نیازی به _download_generic_file نیست

                        if download_url is not None:
                            file_path = await _download_generic_file(
                                download_url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb, extra_headers=extra_headers,
                                name_hint=name_hint, refresh_url=refresh_url,
                            )
                        # اگه download_url خالی مونده (فقط برای MEGA اتفاق می‌افته)، یعنی
                        # file_path از قبل (تو branch مربوط به MEGA بالا) مستقیم ست شده.

                        if apk_title and not job.title:
                            await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DOWNLOADING, title=apk_title
                            )
                    except Exception as e:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg=f"خطا در دانلود فایل: {str(e)[:255]}"
                        )
                        logger.exception(f"خطا در دانلود فایل مستقیم (job {job_id}, url={job.url}): {e}")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        _reason = getattr(e, "user_message", None) or _classify_download_error(e) or (
                            "نتونستم لینک رو دانلود کنم. ممکنه لینک منقضی شده یا از دسترس خارج شده باشه."
                        )
                        await _notify_failure(
                            job.chat_id, job_id,
                            _reason,
                            message_id=job.message_id,
                            tech_detail=str(e),
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                    if not file_path or not file_path.exists():
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="فایلی پیدا نشد"
                        )
                        logger.error(f"فایلی برای job {job_id} بعد از دانلود مستقیم پیدا نشد")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "دانلود فایل به مشکل خورد و چیزی روی سرور پیدا نشد.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                elif job.detected_site in _CATALOG_AUDIO_SITES:
                    # همین مسیر برای سایت‌های «کاتالوگ» دیگه هم هست (اپل‌موزیک،
                    # دیزر، تایدال، انغامی - utils/music_sources): همه DRM
                    # دارن، متادیتا از خودِ سایت و صدا از یوتیوب/ساندکلاود.
                    # اسپاتیفای DRM داره - نمی‌شه مستقیم ازش صدا گرفت. متادیتای
                    # واقعی (اسم/خواننده/کاور) رو از تگ‌های meta خودِ صفحه
                    # می‌گیریم (utils/spotify_downloader.py)، و خودِ صدا رو با
                    # جست‌وجوی همون آهنگ تو یوتیوب دانلود می‌کنیم.
                    try:
                        from utils import music_sources as _ms
                        from utils.spotify_downloader import (
                            fetch_spotify_track, is_playlist_or_album,
                            build_search_query,
                        )

                        _is_spotify = job.detected_site == SiteType.SPOTIFY.value
                        _site_fa = _ms.SITE_NAMES.get(job.detected_site, job.detected_site)
                        _steel_key = getattr(settings, "STEEL_API_KEY", None)
                        _cat_url = job.url if _is_spotify else await _ms.canonicalize(job.detected_site, job.url)
                        if (is_playlist_or_album(job.url) if _is_spotify
                                else _ms.is_collection(job.detected_site, _cat_url)):
                            if _is_spotify:
                                from utils.spotify_downloader import fetch_spotify_playlist_tracks

                                track_urls = await fetch_spotify_playlist_tracks(job.url)
                            else:
                                track_urls = await _ms.list_collection(job.detected_site, _cat_url, _steel_key)
                            if not track_urls:
                                raise RuntimeError(
                                    f"نتونستم لیست ترک‌های این پلی‌لیست/آلبوم رو از {_site_fa} "
                                    "بگیرم. ممکنه لینک خصوصی/نامعتبر باشه یا سایت صفحه‌ش "
                                    "رو عوض کرده باشه."
                                )

                            # هر ترک یه job جدا و مستقل می‌شه (دقیقاً همون مسیر تک‌آهنگ
                            # بالا رو طی می‌کنه)، چون کل معماری این پروژه بر پایه‌ی
                            # «یه job = یه فایل»ـه، نه دسته‌ای. برای اینکه بشه پیشرفت
                            # کلیِ پلی‌لیست رو (X از N دانلود شد) بعداً جمع زد، همه‌ی
                            # این job‌های فرزند یه playlist_id مشترک (خودِ id این
                            # job والد) می‌گیرن.
                            total_tracks = len(track_urls)
                            playlist_batch_id = str(job_id)
                            spawned = 0
                            for idx, track_url in enumerate(track_urls, start=1):
                                # لغو والد وسط فن‌اوت: ترک جدید نساز و
                                # ساخته‌شده‌ها رو هم لغو کن (cancel_playlist
                                # هندلر فقط ترک‌های موجودِ اون لحظه رو می‌گیره)
                                if await _job_is_cancelled(job_id):
                                    await DownloadJobCRUD.cancel_playlist(session, playlist_batch_id)
                                    logger.info(f"پلی‌لیست job {job_id} وسط فن‌اوت لغو شد، ترک جدید ساخته نشد")
                                    _remove_job_dir(job_id)
                                    return None
                                try:
                                    # پیام وضعیت جدا برای هر ترک نمی‌فرستیم؛
                                    # گروه با ده‌ها «تو صف دانلود» پر می‌شد و
                                    # flood control تلگرام بعضی ترک‌ها رو
                                    # کلاً از صف حذف می‌کرد. فقط پیام والد
                                    # پیشرفت کلی (X از N) رو نشون می‌ده و
                                    # فایل‌ها وقتی آماده شدن میان.
                                    sub_job = await DownloadJobCRUD.create(
                                        session,
                                        user_id=job.user_id,
                                        chat_id=job.chat_id,
                                        message_id=job.message_id,
                                        status_message_id=None,
                                        url=track_url,
                                        detected_site=job.detected_site,
                                        raw_domain=urlparse(track_url).netloc.lower(),
                                        file_type=FileType.AUDIO,
                                        playlist_id=playlist_batch_id,
                                        playlist_index=idx,
                                        playlist_total=total_tracks,
                                    )
                                    download_file.delay(sub_job.id, "best")
                                    spawned += 1
                                except Exception as e:
                                    logger.warning(
                                        f"ساخت job جدا برای ترک {track_url} "
                                        f"(پلی‌لیست job {job_id}) ناموفق بود: {e}"
                                    )

                            # خودِ job والد کاری برای دانلود نداره - فقط پیام وضعیتش
                            # رو به یه گزارش زنده‌ی «X/N دانلود شد» تبدیل می‌کنیم که
                            # poll_playlist_progress دوره‌ای آپدیتش می‌کنه.
                            # اگه والد لحظه‌ی آخر لغو شده باشه DONE رد می‌شه و
                            # پیام «لغو شد» نباید با گزارش پیشرفت overwrite شه؛
                            # ترک‌ها رو هندلر لغو (cancel_playlist) گرفته
                            parent_done = await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DONE
                            )
                            if parent_done and job.status_message_id and spawned > 0:
                                try:
                                    await bot.edit_message_text(
                                        f"🎧 {spawned} تا آهنگ از این پلی‌لیست/آلبوم پیدا شد، "
                                        f"شروع دانلود...\n{_progress_bar(0)}",
                                        chat_id=job.chat_id, message_id=job.status_message_id,
                                        parse_mode="HTML",
                                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                            InlineKeyboardButton(
                                                text="❌ لغو همه",
                                                callback_data=f"cancel_dl:{job_id}",
                                                style="danger",
                                            )
                                        ]]),
                                    )
                                except Exception:
                                    pass
                                poll_playlist_progress.apply_async(
                                    args=[job_id, playlist_batch_id], countdown=8
                                )
                            elif parent_done and job.status_message_id:
                                try:
                                    await bot.edit_message_text(
                                        "❌ هیچ‌کدوم از ترک‌های این پلی‌لیست/آلبوم قابل صف‌کردن نبودن.",
                                        chat_id=job.chat_id, message_id=job.status_message_id,
                                        parse_mode="HTML",
                                    )
                                except Exception:
                                    pass
                            _remove_job_dir(job_id)
                            return None

                        if _is_spotify:
                            track = await fetch_spotify_track(job.url)
                        else:
                            track = await _ms.fetch_info(job.detected_site, _cat_url, _steel_key)
                        if not track or not track.title:
                            raise RuntimeError(f"اطلاعات این آهنگ از {_site_fa} گرفته نشد")
                        # عنوان/خواننده‌ی واقعی همون اول تو پیام وضعیت و دیتابیس
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.DOWNLOADING,
                            title=track.title, artist=track.artist,
                            album=getattr(track, "album", None),
                            thumbnail_url=getattr(track, "cover_url", None),
                        )

                        # صدای واقعی رو از یوتیوب (با جست‌وجوی نام آهنگ+خواننده)
                        # دانلود می‌کنیم - اسپاتیفای DRM داره و نمی‌شه مستقیم ازش
                        # صدا گرفت. تگ‌های فایل نهایی با متادیتای واقعیِ اسپاتیفای
                        # (نه عنوان خامِ ویدیوی یوتیوب) جایگزین می‌شن.
                        search_query = build_search_query(track)
                        outtmpl = str(temp_dir / '%(title)s.%(ext)s')
                        # نسخه‌های دست‌کاری‌شده (slowed/reverb/speed up/8D/nightcore/remix/cover)
                        # رد می‌شن، مگر خودِ عنوان اسپاتیفای همینو بگه؛ از ۵ نتیجه اولین سالم برداشته می‌شه
                        _bad = [w for w in ("slow", "reverb", "sped", "speed", "8d", "nightcore",
                                            "remix", "cover", "karaoke", "instrumental", "live",
                                            "flip", "mashup", "bootleg", "rework", "type beat")
                                if w not in (track.title or "").lower()]
                        # \b اولِ کلمه: «live» دیگه «Oliver» رو رد نمی‌کنه، «slow» هنوز «slowed» رو می‌گیره
                        _mf = "title !~= '(?i)\\b(" + "|".join(_bad) + ")'" if _bad else None
                        # مدت واقعی ترک (اگه سایت داد): نسخه‌های ۱۰ ساعته/تیزر رد می‌شن
                        _dur_f = _ms.duration_filter(getattr(track, "duration", None))
                        # عنوان نتیجه باید اسم خودِ آهنگ رو داشته باشه (نه یه آهنگ دیگه‌ی همون خواننده)
                        _title_f = _ms.title_filter(track.title)
                        # فیلترهایی که تو فال‌بکِ «نسخه‌ی جایگزین» هم می‌مونن (فقط فیلتر کلمه‌های بد برداشته می‌شه)
                        _keep_f = " & ".join(f for f in (_dur_f, _title_f) if f) or None
                        if _keep_f:
                            _mf = f"{_mf} & {_keep_f}" if _mf else _keep_f
                        _filter_args = (["--match-filter", _mf] if _mf else []) + ["--max-downloads", "1"]
                        cmd = [
                            *YTDLP_CMD,
                            f'ytsearch5:{search_query} audio',
                            '-x', '--audio-format', 'mp3', '--audio-quality', '0',
                            '-o', outtmpl, '--no-playlist', *_filter_args,
                        ]
                        # اول: لیست تختِ نتیجه‌های یوتیوب (فقط صفحه‌ی جست‌وجو، بدون player
                        # هر ویدیو که روی این IP بات‌چک می‌خوره)، انتخاب تو پایتون (اسم آهنگ +
                        # خواننده + مدت ±۱۰ ثانیه، ترجیح Official Audio/Topic/کانال خواننده) و
                        # دانلود همون یه ویدیو از مسیر لینک مستقیم یوتیوب (info-json → WARP)
                        _match_id = None
                        _flat = await _yt_flat_search(f"{search_query} audio")
                        _ranked = _ms.rank_youtube_matches(
                            _flat, track.title, track.artist, getattr(track, "duration", None))
                        _tried: set = set()
                        returncode, stderr_text = 1, ""
                        # تا ۴ نامزد به ترتیب (بعد از قفل کشوری، اول کانال دیگه): آپلود رسمی خواننده گاهی تو کشورِ IP سرور
                        # بسته‌ست («not made this video available in your country»)
                        _geo_ch: set = set()
                        for _ in range(4):
                            _pick = _ms.next_youtube_candidate(_ranked, _tried, _geo_ch)
                            if not _pick:
                                break
                            _tried.add(_pick["id"])
                            logger.info(
                                f"job {job_id}: تطبیق یوتیوب {_pick['id']} «{str(_pick.get('title'))[:80]}» "
                                f"{_pick.get('duration')}s کانال={str(_pick.get('channel') or _pick.get('uploader'))[:40]} "
                                f"(اسپاتیفای {getattr(track, 'duration', None)}s، از {len(_flat)} نتیجه)"
                            )
                            returncode, stderr_text = await _yt_download_audio_by_id(
                                job_id, _pick["id"], temp_dir, outtmpl, status,
                                details=_details, max_size_mb=max_size_mb,
                            )
                            if returncode == 0:
                                _match_id = f"yt:{_pick['id']}"
                                break
                            if _is_geo_block(stderr_text):
                                _geo_ch.add(_ms._norm(_pick.get("channel") or _pick.get("uploader")))
                            logger.warning(f"job {job_id}: دانلود {_pick['id']} ناموفق "
                                           f"({_yt_err_reason(stderr_text)})؛ نامزد بعدی")
                        if not _ranked:
                            logger.info(f"job {job_id}: تو {len(_flat)} نتیجه‌ی تخت یوتیوب تطبیق دقیق نبود")
                        if returncode != 0:
                            returncode, stderr_text = await _run_ytdlp_with_progress(
                                cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                            )
                        if returncode == 101:  # --max-downloads رسید = موفق
                            returncode = 0
                        if returncode != 0 or not any(temp_dir.glob("*.mp3")):
                            # برای عیب‌یابی: فقط پسوند فایل‌های باقی‌مونده و خط آخر خطای yt-dlp
                            _left = sorted({p.suffix for p in temp_dir.iterdir() if p.is_file()}) if temp_dir.exists() else []
                            _last = [ln for ln in (stderr_text or "").splitlines() if ln.strip()][-2:]
                            logger.info(f"job {job_id}: جست‌وجوی اول {job.detected_site} rc={returncode} "
                                        f"فایل‌ها={_left} stderr={' | '.join(_last)[:300]}")
                        if returncode == 0 and not any(temp_dir.glob("*.mp3")):
                            returncode, stderr_text = 1, "همه‌ی نتیجه‌ها فیلتر شدن (نسخه‌ی دست‌کاری‌شده)"

                        # همون باگی که قبلاً پیدا شد: چون job.url خودِ لینک
                        # اسپاتیفایه (نه یوتیوب)، این مسیر وارد بلوک retry عمومی
                        # پایین‌تر (که فقط با _is_youtube_url(job.url) فعال می‌شه)
                        # نمی‌شه؛ برای همین زنجیره‌ی player_client رو مستقل اینجا
                        # هم تکرار می‌کنیم.
                        if returncode != 0 and "403" in (stderr_text or ""):
                            for client in ("mweb", "android", "tv"):
                                logger.warning(
                                    f"job {job_id}: جست‌وجوی یوتیوب برای آهنگ اسپاتیفای با "
                                    f"403 جواب داد، تلاش دوباره با player_client={client}"
                                )
                                await status.update(
                                    _status_text(
                                        "🔁", "یوتیوب موقتاً درخواست رو رد کرد، تلاش دوباره...",
                                        percent=0, details=_details,
                                    ),
                                    force=True,
                                )
                                retry_args = ['--extractor-args', f'youtube:player_client={client}']
                                _yt_cookie = resolve_cookie_file(settings.YOUTUBE_COOKIE_FILE, settings.COOKIES_FILE)
                                if _yt_cookie:
                                    retry_args += ytdlp_cookie_args(_yt_cookie)
                                # آپشن‌ها باید بعد از «python -m yt_dlp» بیان، نه بعد از python
                                _n0 = len(YTDLP_CMD)
                                retry_cmd = cmd[:_n0] + retry_args + cmd[_n0:]
                                returncode, stderr_text = await _run_ytdlp_with_progress(
                                    retry_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                                )
                                if returncode == 101:
                                    returncode = 0
                                if returncode == 0 and not any(temp_dir.glob("*.mp3")):
                                    returncode = 1
                                if returncode == 0:
                                    break

                        # خطای گذرای یوتیوب (نه «همه فیلتر شدن» و نه 403): یه بار دیگه همون
                        # جست‌وجو - تو تست واقعی یه اجرای اول بی‌دلیل fail شد و کار به
                        # فال‌بک‌ها و نسخه‌ی اشتباه کشید
                        if (returncode != 0 and "403" not in (stderr_text or "")
                                and "فیلتر" not in (stderr_text or "")):
                            returncode, stderr_text = await _run_ytdlp_with_progress(
                                cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                            )
                            if returncode == 101:
                                returncode = 0
                            if returncode == 0 and not any(temp_dir.glob("*.mp3")):
                                returncode, stderr_text = 1, "همه‌ی نتیجه‌ها فیلتر شدن (نسخه‌ی دست‌کاری‌شده)"

                        # فال‌بک ۱: ساندکلاود (scsearch) - وقتی یوتیوب به هر دلیلی
                        # (403/چالش ضدربات/بدون نتیجه) جواب نداد، همون جست‌وجو رو
                        # تو ساندکلاود امتحان می‌کنیم - منبع کاملاً متفاوت
                        if returncode != 0:
                            logger.warning(
                                f"job {job_id}: جست‌وجوی یوتیوب برای اسپاتیفای ناموفق بود "
                                f"({(stderr_text or '')[:120]})، تلاش با ساندکلاود..."
                            )
                            await status.update(
                                _status_text(
                                    "🔁", "یوتیوب جواب نداد، امتحان با ساندکلاود...",
                                    percent=0, details=_details,
                                ),
                                force=True,
                            )
                            _n = len(YTDLP_CMD)
                            sc_cmd = cmd[:_n] + [f"scsearch5:{search_query}"] + cmd[_n + 1:]
                            returncode, stderr_text = await _run_ytdlp_with_progress(
                                sc_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                            )
                            if returncode == 101:
                                returncode = 0
                            if returncode == 0 and not any(temp_dir.glob("*.mp3")):
                                returncode = 1

                        # فال‌بک: اگه نسخه‌ی اصلی هیچ‌جا پیدا نشد، همون نسخه‌ی slowed/remix/... هم قبوله
                        _variant = None
                        # آخرین راه قبل از فال‌بک قدیمی: نسخه‌ی جایگزین (instrumental/live/...) از
                        # همون لیست تخت، با همون فیلتر اسم آهنگ و مدت؛ با برچسب واضح تو عنوان
                        if returncode != 0 and _flat:
                            _vpick = next((e for e in _ms.rank_youtube_matches(
                                _flat, track.title, track.artist, getattr(track, "duration", None),
                                allow_variants=True) if e["id"] not in _tried), None)
                            if _vpick:
                                logger.info(f"job {job_id}: نسخه‌ی اصلی نبود؛ نسخه‌ی جایگزین یوتیوب "
                                            f"{_vpick['id']} «{str(_vpick.get('title'))[:80]}»")
                                returncode, stderr_text = await _yt_download_audio_by_id(
                                    job_id, _vpick["id"], temp_dir, outtmpl, status,
                                    details=_details, max_size_mb=max_size_mb,
                                )
                                if returncode == 0:
                                    _match_id = f"yt:{_vpick['id']}"
                                    _variant = _variant_label(str(_vpick.get("title") or ""), track.title)
                        if returncode != 0 and _mf:
                            # فیلتر مدت (اگه داریم) تو فال‌بک هم می‌مونه؛ فقط فیلتر عنوان
                            # برداشته می‌شه - وگرنه مثلاً نسخه‌ی ۱۲ دقیقه‌ای «full» میومد
                            _k = 5 if _keep_f else 1
                            for _src in (f"ytsearch{_k}:{search_query} audio", f"scsearch{_k}:{search_query}"):
                                _n = len(YTDLP_CMD)
                                _loose = [c for c in cmd if c not in (_mf, "--match-filter")]
                                _loose = _loose[:_n] + [_src] + _loose[_n + 1:]
                                if _keep_f:
                                    _loose = _loose[:_n + 1] + ["--match-filter", _keep_f] + _loose[_n + 1:]
                                returncode, stderr_text = await _run_ytdlp_with_progress(
                                    _loose, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                                )
                                if returncode == 101:
                                    returncode = 0
                                if returncode == 0 and any(temp_dir.glob("*.mp3")):
                                    logger.info(f"job {job_id}: نسخه‌ی اصلی پیدا نشد، نسخه‌ی جایگزین ({_src.split(':')[0]}) گرفته شد")
                                    _variant = _variant_label(
                                        " ".join(p.stem for p in temp_dir.glob("*.mp3")), track.title
                                    )
                                    break
                                returncode = returncode or 1

                        # فال‌بک ۲: spotidown.co با مرورگر ابری Steel (MP3 کامل ۳۲۰)
                        if returncode != 0 and settings.STEEL_API_KEY and _is_spotify:
                            await status.update(
                                _status_text(
                                    "🔁", "امتحان با spotidown (مرورگر ابری)...",
                                    percent=0, details=_details,
                                ),
                                force=True,
                            )
                            from utils import spotidown_steel
                            sd_path = await spotidown_steel.download(
                                job.url, temp_dir, settings.STEEL_API_KEY,
                                max_bytes=max_size_mb * 1024 * 1024,
                            )
                            if sd_path:
                                returncode = 0
                                download_method = "spotidown-steel"
                            else:
                                logger.warning(f"job {job_id}: spotidown/steel هم ناموفق بود")

                        # فال‌بک ۲ (آخر): پیش‌نمایش رسمی ۳۰ ثانیه‌ای خود اسپاتیفای -
                        # mp3 آزاد روی CDN عمومی‌شون؛ صادقانه با پسوند «پیش‌نمایش»
                        # تو عنوان ارسال می‌شه تا کاربر بدونه فایل کامل نیست
                        preview_used = False
                        if returncode != 0 and track.preview_url:
                            logger.warning(
                                f"job {job_id}: ساندکلاود هم ناموفق بود "
                                f"({(stderr_text or '')[:120]})، استفاده از پیش‌نمایش رسمی اسپاتیفای..."
                            )
                            await status.update(
                                _status_text(
                                    "🔁", "فایل کامل در دسترس نبود؛ پیش‌نمایش رسمی می‌فرستم...",
                                    percent=0, details=_details,
                                ),
                                force=True,
                            )
                            try:
                                prev_path = await _download_generic_file(
                                    track.preview_url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                                )
                            except Exception as e:
                                logger.warning(f"دانلود پیش‌نمایش اسپاتیفای برای job {job_id} ناموفق بود: {e}")
                                prev_path = None
                            if prev_path and prev_path.exists() and prev_path.stat().st_size > 0:
                                if prev_path.suffix != ".mp3":
                                    prev_path = prev_path.rename(prev_path.with_suffix(".mp3"))
                                file_path = prev_path
                                preview_used = True
                                download_method = "spotify-preview-30s"
                                await DownloadJobCRUD.update_status(
                                    session, job_id, DownloadStatus.DOWNLOADING,
                                    title=f"{track.title} (پیش‌نمایش ۳۰ ثانیه‌ای)",
                                    artist=track.artist,
                                )

                        if returncode != 0 and not preview_used:
                            raise RuntimeError(
                                "دانلود صدا از یوتیوب و ساندکلاود ناموفق بود: "
                                f"{(stderr_text or '')[:200]}"
                            )

                        if not preview_used:
                            mp3_candidates = sorted(
                                temp_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True
                            )
                            if not mp3_candidates:
                                raise RuntimeError("فایل صوتی بعد از دانلود پیدا نشد")
                            file_path = mp3_candidates[0]

                        # برای مرحله‌ی ارسال: شناسه‌ی رسانه‌ی واقعی (کلید انبار) و این‌که کش بشه
                        # یا نه - نسخه‌ی جایگزین/پیش‌نمایش کش نمی‌شه تا دفعه‌ی بعد اصلش امتحان شه
                        _write_match_marker(
                            temp_dir,
                            _match_id or (f"{download_method}:{job_id}" if preview_used else None),
                            cacheable=not (_variant or preview_used),
                        )
                        if _variant and not preview_used:
                            track.title = f"{track.title} ({_variant})"
                            try:
                                job.title = track.title
                            except Exception:
                                pass
                            await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DOWNLOADING, title=track.title,
                            )

                        try:
                            await _ms.tag_audio(
                                file_path, track.title, track.artist,
                                getattr(track, "album", None), getattr(track, "cover_url", None),
                            )
                        except Exception as e:
                            logger.warning(f"تگ‌گذاری فایل {job.detected_site} برای job {job_id} ناموفق بود: {e}")

                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.DOWNLOADING,
                            title=track.title, artist=track.artist,
                            album=getattr(track, "album", None),
                            thumbnail_url=getattr(track, "cover_url", None),
                            duration=_audio_duration(file_path),
                        )
                    except Exception as e:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg=f"خطا در دانلود از {job.detected_site}: {str(e)[:255]}"
                        )
                        logger.error(f"خطا در دانلود {job.detected_site} برای job {job_id}: {e}")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        is_playlist_error = "پلی‌لیست" in str(e) or "آلبوم" in str(e)
                        await _notify_failure(
                            job.chat_id, job_id,
                            # سقف حجم و بقیه‌ی خطاهای طبقه‌بندی‌شده دلیل واقعی
                            # رو نشون می‌دن، نه پیام کلی اسپاتیفای
                            _classify_download_error(e)
                            or (str(e) if is_playlist_error else (
                                f"نتونستم این آهنگ رو از {_SITE_FA(job.detected_site)} دانلود کنم. ممکنه لینک اشتباه "
                                "باشه یا این آهنگ تو یوتیوب پیدا نشه."
                            )),
                            message_id=job.message_id,
                            tech_detail=str(e),
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                    if not file_path or not file_path.exists():
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="فایلی پیدا نشد"
                        )
                        logger.error(f"فایلی برای job {job_id} بعد از دانلود اسپاتیفای پیدا نشد")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            f"دانلود از {_SITE_FA(job.detected_site)} به مشکل خورد و چیزی روی سرور پیدا نشد.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                elif job.detected_site in _DIRECT_AUDIO_SITES:
                    # آدیومک / کست‌باکس / اپل‌پادکست / رادیوجوان: فایل صوتی اصلی از API
                    # عمومی خودشون (utils/music_sources)، نه yt-dlp
                    file_path = await _download_direct_audio_source(
                        session, job, job_id, temp_dir, status, _details, max_size_mb
                    )
                    if file_path is None:
                        return None
                    download_method = f"{job.detected_site}-api"

                else:
                    # تنظیمات yt-dlp بر اساس نوع فایل
                    outtmpl = str(temp_dir / '%(title)s.%(ext)s')

                    # پلی‌لیست/ست ساندکلاود - چک با روی خودِ ساختار URL کافی نیست،
                    # چون لینک‌های کوتاه‌شده‌ی اپ موبایل (on.soundcloud.com/xxxx)
                    # هیچ نشونه‌ای تو خودِ متن لینک ندارن که ترکه یا پلی‌لیست -
                    # فقط بعد از resolve شدن توسط yt-dlp معلوم می‌شه. برای همین به‌جای
                    # پارس کردن URL، همیشه (برای هر لینک ساندکلاودی) اول با
                    # --flat-playlist می‌پرسیم؛ اگه بیش از یه ترک برگردوند، یعنی
                    # واقعاً پلی‌لیست/ست بوده و فن‌اوت می‌کنیم (دقیقاً الگوی پلی‌لیست
                    # اسپاتیفای بالا)؛ اگه فقط یه ترک بود (یا probe fail شد)، ادامه
                    # می‌دیم به همون مسیر دانلود تک‌فایلِ زیر - بدون هیچ تغییری.
                    if job.detected_site in (
                        SiteType.SOUNDCLOUD.value, SiteType.BANDCAMP.value, SiteType.MIXCLOUD.value,
                    ):
                        playlist_track_urls = await _probe_soundcloud_playlist_tracks(job.url)
                        if playlist_track_urls and len(playlist_track_urls) > 1:
                            total_tracks = len(playlist_track_urls)
                            playlist_batch_id = str(job_id)
                            spawned = 0
                            for idx, track_url in enumerate(playlist_track_urls, start=1):
                                # لغو والد وسط فن‌اوت: ترک جدید نساز و
                                # ساخته‌شده‌ها رو هم لغو کن (cancel_playlist
                                # هندلر فقط ترک‌های موجودِ اون لحظه رو می‌گیره)
                                if await _job_is_cancelled(job_id):
                                    await DownloadJobCRUD.cancel_playlist(session, playlist_batch_id)
                                    logger.info(f"پلی‌لیست job {job_id} وسط فن‌اوت لغو شد، ترک جدید ساخته نشد")
                                    _remove_job_dir(job_id)
                                    return None
                                try:
                                    # پیام وضعیت جدا برای هر ترک نمی‌فرستیم؛
                                    # گروه با ده‌ها «تو صف دانلود» پر می‌شد و
                                    # flood control تلگرام بعضی ترک‌ها رو
                                    # کلاً از صف حذف می‌کرد. فقط پیام والد
                                    # پیشرفت کلی (X از N) رو نشون می‌ده و
                                    # فایل‌ها وقتی آماده شدن میان.
                                    sub_job = await DownloadJobCRUD.create(
                                        session,
                                        user_id=job.user_id,
                                        chat_id=job.chat_id,
                                        message_id=job.message_id,
                                        status_message_id=None,
                                        url=track_url,
                                        detected_site=job.detected_site,
                                        raw_domain=urlparse(track_url).netloc.lower(),
                                        file_type=FileType.AUDIO,
                                        playlist_id=playlist_batch_id,
                                        playlist_index=idx,
                                        playlist_total=total_tracks,
                                    )
                                    download_file.delay(sub_job.id, "best")
                                    spawned += 1
                                except Exception as e:
                                    logger.warning(
                                        f"ساخت job جدا برای ترک {track_url} "
                                        f"(پلی‌لیست ساندکلاود job {job_id}) ناموفق بود: {e}"
                                    )

                            # اگه والد لحظه‌ی آخر لغو شده باشه DONE رد می‌شه و
                            # پیام «لغو شد» نباید با گزارش پیشرفت overwrite شه؛
                            # ترک‌ها رو هندلر لغو (cancel_playlist) گرفته
                            parent_done = await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DONE
                            )
                            if parent_done and job.status_message_id and spawned > 0:
                                try:
                                    await bot.edit_message_text(
                                        f"☁️ {spawned} تا آهنگ از این پلی‌لیست/آلبوم پیدا شد، "
                                        f"شروع دانلود...\n{_progress_bar(0)}",
                                        chat_id=job.chat_id, message_id=job.status_message_id,
                                        parse_mode="HTML",
                                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                            InlineKeyboardButton(
                                                text="❌ لغو همه",
                                                callback_data=f"cancel_dl:{job_id}",
                                                style="danger",
                                            )
                                        ]]),
                                    )
                                except Exception:
                                    pass
                                poll_playlist_progress.apply_async(
                                    args=[job_id, playlist_batch_id], countdown=8
                                )
                            elif parent_done and job.status_message_id:
                                try:
                                    await bot.edit_message_text(
                                        "❌ هیچ‌کدوم از ترک‌های این پلی‌لیست ساندکلاود قابل صف‌کردن نبودن.",
                                        chat_id=job.chat_id, message_id=job.status_message_id,
                                        parse_mode="HTML",
                                    )
                                except Exception:
                                    pass
                            _remove_job_dir(job_id)
                            return None
                        # اگه playlist_track_urls خالی/None بود یا فقط یه ترک داشت،
                        # عمداً return نمی‌کنیم - می‌ریم پایین، مسیر عادیِ تک‌فایل

                    # کوکی برای اینستاگرام (پست‌هایی که بدون لاگین قابل مشاهده نیستن)
                    #
                    # نکته‌ی مهم: کوکی لاگین‌شده (sessionid) اینستاگرام رو مجبور می‌کنه
                    # yt-dlp از یه اندپوینت خصوصی دیگه استفاده کنه (که این‌روزها اغلب
                    # ۴۰۴/۴۰۰ می‌ده)، در حالی که همون پست بدون کوکی (مسیر anonymous)
                    # مشکلی نداره. خودِ ریپوی yt-dlp هم این رو به‌عنوان known issue
                    # ثبت کرده: «اگه با کوکی لاگین‌شده fail شد، بدون کوکی امتحان کن».
                    # برای همین حالت اول رو همیشه بدون کوکی می‌زنیم و کوکی رو فقط
                    # به‌عنوان تلاش دوم (وقتی واقعاً پیام login/رِیت‌لیمیت گرفتیم) میاریم.
                    is_instagram_job = job.detected_site in (
                        SiteType.INSTAGRAM.value, SiteType.INSTAGRAM_REEL.value
                    )
                    cookie_args = []
                    _ig_cookie = resolve_cookie_file(settings.INSTAGRAM_COOKIE_FILE, settings.COOKIES_FILE)
                    instagram_cookie_args = (
                        ytdlp_cookie_args(_ig_cookie)
                        if is_instagram_job and _ig_cookie
                        else []
                    )

                    # مقداردهی اولیه بیرون از if/else تا تو مسیر صوتی هم تعریف
                    # شده باشه - قبلاً فقط تو مسیر ویدیو ست می‌شد و اگه دانلود
                    # صوتی با "Requested format is not available" مواجه می‌شد،
                    # چک پایین‌تر (video_format != "best") با NameError کرش می‌کرد
                    video_format = None

                    if job.file_type == FileType.AUDIO and quality == MP3_FROM_VIDEO_QUALITY:
                        # «فقط آهنگ» از کارت اطلاعات: اول خودِ ویدیو، بعد ffmpeg
                        # (پایین‌تر، بعد از پیدا کردن فایل) MP3 192k ازش درمیاره
                        cmd = [
                            *YTDLP_CMD,
                            '--format', MP3_FROM_VIDEO_FORMAT,
                            '--merge-output-format', 'mp4',
                            '-o', outtmpl,
                            '--no-playlist',
                            *_impersonate_args(job.url),
                            *_extra_args(job.url),
                            *cookie_args,
                            job.url
                        ]
                    elif job.file_type == FileType.AUDIO:
                        # استخراج فقط صدا و تبدیل به mp3
                        # --embed-thumbnail: تامبنیل خودِ ویدیو (که yt-dlp همینجوری
                        # هم برای هر لینک می‌گیره) رو به‌عنوان کاور/عکس پوشه تو خودِ
                        # فایل mp3 (تگ APIC) جاسازی می‌کنه، تا فایل صوتی تحویلی هم
                        # مثل یه موزیک عادی عکس داشته باشه، نه بدون هیچ کاوری.
                        # --convert-thumbnail jpg چون بعضی سایت‌ها (از جمله خودِ
                        # یوتیوب) تامبنیل رو webp می‌دن که جاسازیش تو ID3 همیشه
                        # پشتیبانی نمی‌شه؛ jpg سازگاری کامل داره.
                        # ساندکلاود/بندکمپ/میکس‌کلاد: خودِ استریم اصلی سایت بدون تبدیل
                        # (AAC→m4a، MP3→mp3 فقط remux)؛ فقط فرمت‌های دیگه (opus/...) mp3
                        # می‌شن. قبلاً AAC ۳۲ مگی یه میکس یه‌ساعته ۴ دقیقه re-encode
                        # می‌شد و ۱۰۹ مگ mp3 تحویل می‌داد (کیفیت پایین‌تر از اصل).
                        _src_direct = job.detected_site in (
                            SiteType.SOUNDCLOUD.value, SiteType.BANDCAMP.value, SiteType.MIXCLOUD.value,
                        )
                        _afmt = (['-f', 'ba[ext=m4a]/ba[ext=mp3]/ba/b', '--audio-format', 'm4a>m4a/mp3>mp3/mp3']
                                 if _src_direct else ['--audio-format', 'mp3'])
                        cmd = [
                            *YTDLP_CMD,
                            '-x',
                            *_afmt,
                            '--audio-quality', '0',
                            '--embed-thumbnail',
                            '--convert-thumbnail', 'jpg',
                            '-o', outtmpl,
                            '--no-playlist',
                            *_impersonate_args(job.url),
                            *_extra_args(job.url),
                            *cookie_args,
                            job.url
                        ]
                    else:
                        # دانلود ویدیو با کیفیت انتخاب‌شده.
                        #
                        # نکته‌ی مهم: قبلاً فرمت فقط "bestvideo+bestaudio" بود، بدون
                        # هیچ محدودیتی رو کدک. yt-dlp خیلی وقتا "بهترین" استریم رو
                        # VP9 یا AV1 انتخاب می‌کنه (کیفیت/حجم بهتر) و بدون تبدیل توی
                        # container با پسوند mp4 می‌ذارتش. آیفون VP9 رو اصلاً دیکود
                        # نمی‌کنه (و AV1 رو فقط گوشی‌های خیلی جدید) - نتیجه‌ش دقیقاً
                        # همون چیزیه که تو تست دیده شد: صدا پخش می‌شه ولی تصویر نه،
                        # چون AAC قابل‌فهمه ولی ویدیوی VP9/AV1 نه.
                        #
                        # با --format-sort (-S) به‌جای فیلتر []، به yt-dlp می‌گیم
                        # "اگه h264/aac بود اونو ترجیح بده" نه "فقط h264/aac قبول
                        # کن" - یعنی برخلاف فیلتر []، اگه یه سایت اصلاً h264 نداشته
                        # باشه، دانلود fail نمی‌شه؛ فقط با بهترین گزینه‌ی بعدی ادامه
                        # می‌ده. این دقیقاً روش پیشنهادی خودِ مستندات yt-dlp برای
                        # سازگاری حداکثری با پلیرهای موبایل (آیفون/تلگرام/اندروید) هست.
                        format_sort_args = ['-S', 'vcodec:h264,acodec:aac']
                        quality_format_map = {
                            "best": "bv*+ba/b",
                            "1080p": "bv*[height<=1080]+ba/b[height<=1080]",
                            "720p": "bv*[height<=720]+ba/b[height<=720]",
                            "480p": "bv*[height<=480]+ba/b[height<=480]",
                            "360p": "bv*[height<=360]+ba/b[height<=360]",
                            "240p": "bv*[height<=240]+ba/b[height<=240]",
                            # پیام ویدیویی به‌هرحال به 384x384 ریسایز می‌شه، پس دانلود با
                            # کیفیت بالاتر لازم نیست و فقط دانلود رو کند می‌کنه
                            "video_note": "bv*[height<=720]+ba/b[height<=720]",
                        }
                        video_format = quality_format_map.get(quality, "bv*+ba/b")
                        cmd = [
                            *YTDLP_CMD,
                            '--format', video_format,
                            *format_sort_args,
                            '--merge-output-format', 'mp4',
                            '-o', outtmpl,
                            '--no-playlist',
                            *_impersonate_args(job.url),
                            *_extra_args(job.url),
                            *cookie_args,
                            job.url
                        ]

                    returncode, stderr_text = await _run_ytdlp_with_progress(
                        cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                    )
                    result = type("_Result", (), {"returncode": returncode, "stderr": stderr_text})()

                    # بعضی پست‌ها (مخصوصاً اینستاگرام) فرمت جدا برای هر کیفیت ندارن
                    # و ترکیب height<=X ارور "Requested format is not available" می‌ده.
                    # یه بار با فرمت "best" (هر چی که خودِ سایت داره) دوباره امتحان می‌کنیم.
                    if (result.returncode != 0
                            and "Requested format is not available" in (result.stderr or "")
                            and video_format is not None
                            and video_format != "bv*+ba/b"):
                        logger.warning(
                            f"فرمت {quality} برای job {job_id} در دسترس نبود، تلاش دوباره با best"
                        )
                        fallback_cmd = [
                            *YTDLP_CMD,
                            '--format', 'bv*+ba/b',
                            '-S', 'vcodec:h264,acodec:aac',
                            '--merge-output-format', 'mp4',
                            '-o', outtmpl,
                            '--no-playlist',
                            *_impersonate_args(job.url),
                            *_extra_args(job.url),
                            *cookie_args,
                            job.url
                        ]
                        await status.update(
                            _status_text(
                                "🔁", "کیفیت انتخابی در دسترس نبود، تلاش با بهترین کیفیت موجود...",
                                percent=0, details=_details,
                            ),
                            force=True,
                        )
                        returncode, stderr_text = await _run_ytdlp_with_progress(
                            fallback_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                        )
                        result = type("_Result", (), {"returncode": returncode, "stderr": stderr_text})()

                    # اگه بدون کوکی fail شد و علامت‌های نیاز به لاگین/رِیت‌لیمیت رو
                    # داشت (login_required، ۴۰۰/۴۰۱/۴۰۴ روی video info)، یه بار دیگه
                    # با کوکی امتحان می‌کنیم - این پستی که واقعاً private/سن‌محدوده رو
                    # می‌گیره، بدون اینکه پست‌های عمومی رو با کوکی خراب‌شده fail کنه.
                    if (
                        result.returncode != 0
                        and is_instagram_job
                        and instagram_cookie_args
                        and not cookie_args
                        and any(
                            marker in (result.stderr or "")
                            for marker in (
                                "login_required", "login required", "rate-limit",
                                "HTTP Error 400", "HTTP Error 401", "HTTP Error 404",
                            )
                        )
                    ):
                        logger.warning(
                            f"job {job_id}: yt-dlp بدون کوکی fail شد، تلاش دوباره با کوکی اینستاگرام"
                        )
                        await status.update(
                            _status_text(
                                "🔁", "تلاش دوباره با اکانت لاگین‌شده...",
                                percent=0, details=_details,
                            ),
                            force=True,
                        )
                        # cmd قبلاً بدون کوکی ساخته شده و job.url همیشه آخرین آیتمشه؛
                        # کوکی رو درست قبل از URL تزریق می‌کنیم بدون بازسازی کل cmd.
                        from utils import ig_pool as _ig_pool

                        _ig_markers = (
                            "login_required", "login required", "rate-limit",
                            "HTTP Error 400", "HTTP Error 401", "HTTP Error 404",
                            "checkpoint", "challenge",
                        )
                        _ig_files = _ig_pool.ordered(_ig_cookie) or [_ig_cookie]
                        for _cf in _ig_files:
                            cookie_args = ytdlp_cookie_args(_cf)
                            retry_cmd = cmd[:-1] + [*cookie_args, cmd[-1]]
                            returncode, stderr_text = await _run_ytdlp_with_progress(
                                retry_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                            )
                            result = type("_Result", (), {"returncode": returncode, "stderr": stderr_text})()
                            if returncode == 0:
                                _ig_pool.mark_good(_cf)
                                break
                            if any(m in (stderr_text or "") for m in _ig_markers):
                                _ig_pool.mark_bad(_cf, stderr_text or "")
                                continue
                            break

                    # یوتیوب این‌روزها گاهی IP سرورهای دیتاسنتری رو با 403 رد
                    # می‌کنه (حتی برای ویدیوهای کاملاً عمومی)، چون player_client
                    # پیش‌فرض («web») این IPها رو مشکوک تشخیص می‌ده. اگه به این
                    # خطا خوردیم و لینک واقعاً یوتیوبه (youtube.com/youtu.be/
                    # music.youtube.com)، به‌ترتیب با player_client=mweb،
                    # player_client=android و در آخر player_client=tv دوباره
                    # امتحان می‌کنیم؛ اگه کوکی اختیاری (YOUTUBE_COOKIE_FILE)
                    # هم ست شده باشه، به هر تلاش اضافه می‌شه.
                    if (
                        result.returncode != 0
                        and _is_youtube_url(job.url)
                        and "403" in (result.stderr or "")
                    ):
                        # "tv" رو به‌عنوان تلاش سوم اضافه کردیم: این کلاینت برای
                        # خیلی از ویدیوهای عمومی حتی بدون کوکی/لاگین گیت بات-چک
                        # نمی‌خوره (چون یوتیوب رفتار دستگاه‌های تلویزیونی رو با
                        # سخت‌گیری کمتری بررسی می‌کنه)، برخلاف mweb/android که
                        # این‌روزها گاهی خودشون هم به همون 403 می‌خورن.
                        for client in ("mweb", "android", "tv"):
                            logger.warning(
                                f"job {job_id}: یوتیوب با 403 جواب داد، تلاش دوباره با "
                                f"player_client={client}"
                            )
                            await status.update(
                                _status_text(
                                    "🔁", "یوتیوب موقتاً درخواست رو رد کرد، تلاش دوباره...",
                                    percent=0, details=_details,
                                ),
                                force=True,
                            )
                            youtube_retry_args = ['--extractor-args', f'youtube:player_client={client}']
                            _yt_cookie = resolve_cookie_file(settings.YOUTUBE_COOKIE_FILE, settings.COOKIES_FILE)
                            if _yt_cookie:
                                youtube_retry_args += ytdlp_cookie_args(_yt_cookie)
                            retry_cmd = cmd[:-1] + youtube_retry_args + [cmd[-1]]
                            returncode, stderr_text = await _run_ytdlp_with_progress(
                                retry_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details, max_size_mb=max_size_mb,
                                watch_dir=temp_dir
                            )
                            result = type("_Result", (), {"returncode": returncode, "stderr": stderr_text})()
                            if result.returncode == 0:
                                break

                    # بات‌چک یوتیوب موقع دانلود (هر ۴ تلاش لفافه رد شد) در حالی که چند ثانیه
                    # قبل متادیتا گرفته شده: از همون --dump-json (لینک‌های googlevideo معتبر)
                    # با --load-info-json دانلود کن، بدون درخواست دوباره به player یوتیوب
                    if (
                        result.returncode != 0
                        and _is_youtube_url(job.url)
                        and not is_adult_url(job.url)
                        and "not a bot" in (result.stderr or "").replace("’", "'")
                    ):
                        from utils import yt_info_cache as _yic

                        _info_path = _yic.write_for(job_id, temp_dir)
                        if _info_path:
                            _tries = [[]]
                            _px = (os.environ.get("YT_FALLBACK_PROXY") or "").strip()
                            if _px and "--proxy" not in cmd:
                                _tries.append(["--proxy", _px])
                            for _extra in _tries:
                                logger.warning(
                                    f"job {job_id}: بات‌چک یوتیوب؛ دانلود از info-json متادیتا"
                                    f"{' از پشت WARP' if _extra else ''}"
                                )
                                retry_cmd = _yic.load_info_cmd(cmd[:-1] + _extra + [cmd[-1]], _info_path)
                                returncode, stderr_text = await _run_ytdlp_with_progress(
                                    retry_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details,
                                    max_size_mb=max_size_mb, watch_dir=temp_dir
                                )
                                result = type("_Result", (), {"returncode": returncode, "stderr": stderr_text})()
                                if returncode == 0:
                                    break
                            try:
                                os.remove(_info_path)
                            except OSError:
                                pass

                    if result.returncode != 0:
                        tiktok_fallback_ok = False
                        tiktok_fallback_detail = None
                        if job.detected_site == SiteType.TIKTOK.value:
                            # اکسترکتور وب یت-دی‌ال‌پی برای تیک‌تاک این‌روزها به‌خاطر
                            # تغییرات مکرر مکانیزم challenge/anti-bot خودِ تیک‌تاک
                            # زیاد fail می‌شه (خطای "Unexpected response from webpage
                            # request") - این یه مشکل شناخته‌شده‌ی سمت خودِ یت-دی‌ال‌پیه
                            # که تیمشون معمولاً طی چند روز پچ می‌کنن، نه چیزی که با
                            # کوکی/نسخه/سرور ما درست بشه. قبل از اعلام خطا، از یه
                            # API واسط عمومی (tikwm.com) که مستقیم از API اپ موبایل
                            # می‌خونه (نه صفحه‌ی وب) یه بار دیگه امتحان می‌کنیم.
                            try:
                                from utils.tiktok_downloader import fetch_tiktok_video

                                logger.warning(
                                    f"yt-dlp برای job {job_id} (تیک‌تاک) fail شد "
                                    f"({(result.stderr or '')[:200]})، تلاش با tikwm.com..."
                                )
                                await status.update(
                                    _status_text(
                                        "🔁", "تلاش دوباره با یه روش دیگه...",
                                        percent=0, details=_details,
                                    ),
                                    force=True,
                                )
                                tt_media = await fetch_tiktok_video(job.url)
                                media_url = None
                                if tt_media and job.file_type == FileType.AUDIO and quality == MP3_FROM_VIDEO_QUALITY:
                                    # ویدیو رو می‌گیریم و پایین‌تر با ffmpeg MP3 می‌سازیم
                                    media_url = tt_media.video_url or tt_media.audio_url
                                elif tt_media and job.file_type == FileType.AUDIO:
                                    media_url = tt_media.audio_url or tt_media.video_url
                                elif tt_media:
                                    media_url = tt_media.video_url

                                if media_url:
                                    fb_path = await _download_generic_file(
                                        media_url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                                    )
                                    if fb_path and not fb_path.suffix:
                                        ext = (
                                            ".mp3" if job.file_type == FileType.AUDIO
                                            and quality != MP3_FROM_VIDEO_QUALITY else ".mp4"
                                        )
                                        fb_path = fb_path.rename(fb_path.with_suffix(ext))
                                    if fb_path and fb_path.exists():
                                        tiktok_fallback_ok = True
                                        download_method = "tiktok-tikwm-fallback"
                                        if tt_media.title and not job.title:
                                            await DownloadJobCRUD.update_status(
                                                session, job_id, DownloadStatus.DOWNLOADING,
                                                title=tt_media.title,
                                            )
                                    else:
                                        tiktok_fallback_detail = "دانلود فایل از لینک tikwm.com شکست خورد"
                                elif tt_media and tt_media.is_image_post:
                                    tiktok_fallback_detail = (
                                        "این پست یه اسلایدشوی عکسیه، فعلاً برای این نوع پست از "
                                        "tikwm.com پشتیبانی نداریم"
                                    )
                                else:
                                    tiktok_fallback_detail = (
                                        "tikwm.com هم لینکی برنگردوند (احتمالاً پست حذف‌شده/"
                                        "خصوصیه یا خودِ tikwm.com موقتاً از کار افتاده)"
                                    )
                            except Exception as e:
                                tiktok_fallback_detail = str(e)[:200]
                                logger.warning(
                                    f"فال‌بک tikwm.com هم برای job {job_id} ناموفق بود: {e}"
                                )
                                tiktok_fallback_ok = False

                            if not tiktok_fallback_ok:
                                logger.error(
                                    f"هر دو روش دانلود تیک‌تاک برای job {job_id} fail شدن - "
                                    f"yt-dlp: {(result.stderr or '')[:200]} | "
                                    f"tikwm.com: {tiktok_fallback_detail}"
                                )

                        instagram_fallback_ok = False
                        instagram_fallback_detail = None
                        if (
                            not tiktok_fallback_ok
                            and job.detected_site in (SiteType.INSTAGRAM.value, SiteType.INSTAGRAM_REEL.value)
                            and (job.file_type != FileType.AUDIO or quality == MP3_FROM_VIDEO_QUALITY)
                        ):
                            # اکسترکتور ویدیوی yt-dlp برای اینستاگرام این‌روزها زیاد با
                            # "HTTP Error 400" (کوکی منقضی/rate limit) fail می‌شه. قبل
                            # از اعلام خطا، با همون API داخلی اینستاگرام (که برای
                            # پست‌های عکسی هم استفاده می‌کنیم) یه بار دیگه امتحان می‌کنیم.
                            try:
                                from utils.instagram_downloader import fetch_instagram_post

                                logger.warning(
                                    f"yt-dlp برای job {job_id} fail شد ({(result.stderr or '')[:200]})، "
                                    f"تلاش با API داخلی اینستاگرام..."
                                )
                                await status.update(
                                    _status_text(
                                        "🔁", "تلاش دوباره با یه روش دیگه...",
                                        percent=0, details=_details,
                                    ),
                                    force=True,
                                )
                                ig_post = await fetch_instagram_post(
                                    job.url, cookie_file=settings.INSTAGRAM_COOKIE_FILE
                                )
                                if ig_post and ig_post.items:
                                    main_item = ig_post.items[0]
                                    fb_path = await _download_generic_file(
                                        main_item.url, temp_dir, status=status, details=_details, max_size_mb=max_size_mb
                                    )
                                    if fb_path and not fb_path.suffix:
                                        ext = ".mp4" if main_item.type == "video" else ".jpg"
                                        fb_path = fb_path.rename(fb_path.with_suffix(ext))
                                    if fb_path and fb_path.exists():
                                        instagram_fallback_ok = True
                                        download_method = f"instagram-api-fallback ({main_item.type})"
                                    else:
                                        instagram_fallback_detail = "دانلود فایل از لینک API داخلی شکست خورد"
                                else:
                                    # fetch_instagram_post خودش استثنا پرت نکرد ولی چیزی هم
                                    # برنگردوند - یعنی پست پیدا نشد یا private/حذف‌شده‌ست یا
                                    # کوکی دیگه واسه‌ی این محتوا کافی نیست
                                    instagram_fallback_detail = (
                                        "API داخلی هم پستی برنگردوند (احتمالاً پست خصوصی/حذف‌شده "
                                        "یا کوکی دیگه کافی نیست)"
                                    )
                            except Exception as e:
                                instagram_fallback_detail = str(e)[:200]
                                logger.warning(
                                    f"فال‌بک API داخلی اینستاگرام هم برای job {job_id} ناموفق بود: {e}"
                                )
                                instagram_fallback_ok = False

                            if not instagram_fallback_ok:
                                logger.error(
                                    f"هر دو روش دانلود اینستاگرام برای job {job_id} fail شدن - "
                                    f"yt-dlp: {(result.stderr or '')[:200]} | "
                                    f"API داخلی: {instagram_fallback_detail}"
                                )

                        # ساندکلاود: بعضی ترک‌ها (معمولاً Go+/پریمیوم) با HLS
                        # رمزنگاری‌شده سرو می‌شن و yt-dlp درست تشخیص می‌ده که
                        # DRM داره - این قابل‌دور زدن نیست و نباید باشه. ولی به‌جای
                        # همون‌جا شکست اعلام کردن، دقیقاً مثل مسیر اسپاتیفای بالا،
                        # اسم/خواننده‌ی ترک رو از متادیتای خودِ ساندکلاود می‌گیریم و
                        # همون آهنگ رو (اگه پیدا بشه) از یوتیوب دانلود می‌کنیم - یه
                        # منبع کاملاً متفاوت و بدون DRM، نه دور زدن حفاظت خودِ ساندکلاود.
                        soundcloud_fallback_ok = False
                        soundcloud_fallback_detail = None
                        if (
                            not tiktok_fallback_ok
                            and not instagram_fallback_ok
                            and job.detected_site == SiteType.SOUNDCLOUD.value
                            and "drm" in (result.stderr or "").lower()
                        ):
                            try:
                                logger.warning(
                                    f"yt-dlp برای job {job_id} (ساندکلاود) DRM داد، "
                                    f"تلاش جست‌وجو رو یوتیوب..."
                                )
                                await status.update(
                                    _status_text(
                                        "🔁", "این ترک محافظت‌شده‌ست، تلاش با یه منبع دیگه...",
                                        percent=0, details=_details,
                                    ),
                                    force=True,
                                )
                                # متادیتا از oEmbed رسمی ساندکلاود (yt-dlp برای ترک DRM
                                # حتی عنوان هم نمی‌ده)؛ DRM دور زده نمی‌شه، صدا از یوتیوب
                                from utils import music_sources as _ms
                                sc_info = await _ms.soundcloud_info(job.url)
                                search_query = _ms.search_query(sc_info) if sc_info else None

                                if search_query:
                                    outtmpl_sc = str(temp_dir / '%(title)s.%(ext)s')
                                    _bad_sc = [w for w in ("slow", "reverb", "sped", "speed", "8d", "nightcore",
                                                           "remix", "cover", "karaoke", "instrumental")
                                               if w not in sc_info.title.lower()]
                                    _mf_sc = "title !~= '(?i)(" + "|".join(_bad_sc) + ")'"
                                    sc_returncode, sc_stderr = 1, ""
                                    for _args in (["--match-filter", _mf_sc], []):
                                        sc_cmd = [
                                            *YTDLP_CMD, f'ytsearch5:{search_query} audio', *_args,
                                            '--max-downloads', '1',
                                            '-x', '--audio-format', 'mp3', '--audio-quality', '0',
                                            '-o', outtmpl_sc, '--no-playlist',
                                        ]
                                        sc_returncode, sc_stderr = await _run_ytdlp_with_progress(
                                            sc_cmd, status, settings.DOWNLOAD_TIMEOUT, details=_details,
                                            max_size_mb=max_size_mb, watch_dir=temp_dir
                                        )
                                        if sc_returncode == 101:
                                            sc_returncode = 0
                                        if sc_returncode == 0 and any(temp_dir.glob("*.mp3")):
                                            break
                                        sc_returncode = sc_returncode or 1
                                    if sc_returncode == 0:
                                        mp3_candidates = sorted(
                                            temp_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True
                                        )
                                        if mp3_candidates:
                                            soundcloud_fallback_ok = True
                                            download_method = "soundcloud-drm-youtube-match"
                                            try:
                                                await _ms.tag_audio(
                                                    mp3_candidates[0], sc_info.title, sc_info.artist,
                                                    None, sc_info.cover_url,
                                                )
                                            except Exception as _te:
                                                logger.warning(f"تگ فایل ساندکلاود job {job_id}: {_te}")
                                            await DownloadJobCRUD.update_status(
                                                session, job_id, DownloadStatus.DOWNLOADING,
                                                title=sc_info.title, artist=sc_info.artist,
                                                thumbnail_url=sc_info.cover_url,
                                                duration=_audio_duration(mp3_candidates[0]),
                                            )
                                        else:
                                            soundcloud_fallback_detail = "دانلود از یوتیوب تموم شد ولی فایلی پیدا نشد"
                                    else:
                                        soundcloud_fallback_detail = (
                                            f"جست‌وجوی یوتیوب هم fail شد: {(sc_stderr or '')[:150]}"
                                        )
                                else:
                                    soundcloud_fallback_detail = "نتونستم اسم ترک رو از ساندکلاود برای جست‌وجو بگیرم"
                            except Exception as e:
                                soundcloud_fallback_detail = str(e)[:200]
                                logger.warning(
                                    f"فال‌بک یوتیوب برای ساندکلاود job {job_id} ناموفق بود: {e}"
                                )
                                soundcloud_fallback_ok = False

                            if not soundcloud_fallback_ok:
                                logger.error(
                                    f"فال‌بک یوتیوب برای ترک DRM-دار ساندکلاود (job {job_id}) هم ناموفق بود: "
                                    f"{soundcloud_fallback_detail}"
                                )

                        if not instagram_fallback_ok and not tiktok_fallback_ok and not soundcloud_fallback_ok:
                            error_msg = result.stderr or "خطا نامشخص"
                            if instagram_fallback_detail:
                                error_msg = (
                                    f"yt-dlp: {error_msg[:150]}\n"
                                    f"API داخلی اینستاگرام: {instagram_fallback_detail}"
                                )
                            elif tiktok_fallback_detail:
                                error_msg = (
                                    f"yt-dlp: {error_msg[:150]}\n"
                                    f"tikwm.com: {tiktok_fallback_detail}"
                                )
                            elif soundcloud_fallback_detail:
                                error_msg = (
                                    f"yt-dlp: {error_msg[:150]}\n"
                                    f"فال‌بک یوتیوب: {soundcloud_fallback_detail}"
                                )
                            await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.FAILED,
                                error_msg=error_msg[:255]
                            )
                            logger.error(f"خطا در دانلود: {error_msg}")
                            await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                            _reason = _classify_download_error(error_msg) or (
                                "دانلود این لینک با خطا مواجه شد. ممکنه لینک منقضی شده، محدود به کشور خاصی باشه یا از این سایت پشتیبانی نشه."
                            )
                            await _notify_failure(
                                job.chat_id, job_id,
                                _reason,
                                message_id=job.message_id,
                                tech_detail=error_msg,
                            )
                            await _delete_status_message(job)
                            _remove_job_dir(job_id)
                            return None

                    # یافتن فایل دانلود شده
                    files = list(temp_dir.glob('*'))
                    # .part/.ytdl ناقص یا تامبنیل نباید جای فایل واقعی
                    # برداشته بشه (audit 20)؛ پسوند موردانتظار از نوع جاب
                    from utils.ytdlp_extra import AUDIO_EXTS, IMAGE_EXTS, VIDEO_EXTS
                    if quality == MP3_FROM_VIDEO_QUALITY:
                        _expected = VIDEO_EXTS | AUDIO_EXTS
                    elif job.file_type == FileType.AUDIO:
                        _expected = AUDIO_EXTS
                    elif job.file_type in (FileType.VIDEO, FileType.VIDEO_NOTE):
                        _expected = VIDEO_EXTS
                    elif job.file_type == FileType.PHOTO:
                        _expected = IMAGE_EXTS
                    else:
                        _expected = None
                    file_path = pick_downloaded_media(files, _expected)
                    if not file_path:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="فایلی پیدا نشد"
                        )
                        logger.error(f"دانلود job {job_id} با yt-dlp تموم شد ولی فایلی توی پوشه مؤقت پیدا نشد")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "دانلود تموم شد ولی فایلی پیدا نشد. لطفاً دوباره امتحان کن.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None

                if job.file_type == FileType.AUDIO and quality == MP3_FROM_VIDEO_QUALITY:
                    await status.update(
                        _status_text("🎵", "در حال جدا کردن آهنگ (MP3 192k)...", percent=100, details=_details),
                        force=True,
                    )
                    mp3_path = await asyncio.to_thread(extract_mp3, file_path)
                    if not mp3_path:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="استخراج MP3 با ffmpeg ناموفق بود"
                        )
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "جدا کردن آهنگ از این ویدیو ممکن نشد (شاید ویدیو صدا نداره).",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None
                    file_path = mp3_path

                if job.file_type == FileType.VIDEO_NOTE:
                    await status.update(
                        _status_text("🎞", "در حال آماده‌سازی پیام ویدیویی (گرد)...", percent=100, details=_details),
                        force=True,
                    )
                    note_path = _prepare_video_note(file_path, temp_dir)
                    if not note_path:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.FAILED,
                            error_msg="خطا در ساخت پیام ویدیویی"
                        )
                        logger.error(f"ساخت پیام ویدیویی برای job {job_id} ناموفق بود")
                        await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                        await _notify_failure(
                            job.chat_id, job_id,
                            "تبدیل ویدیو به پیام ویدیویی (گرد) ناموفق بود. لطفاً دوباره امتحان کن یا کیفیت دیگه‌ای رو انتخاب کن.",
                            message_id=job.message_id
                        )
                        await _delete_status_message(job)
                        _remove_job_dir(job_id)
                        return None
                    file_path = note_path

                # ویدیوی مستقیم (Streamtape/هاست فایل) یا ویدیوی yt-dlp: پسوند گم‌شده رو
                # برمی‌گردونیم، moov رو جلو می‌بریم (faststart) و mkv/avi سازگار رو با
                # -c copy به mp4 تبدیل می‌کنیم تا تلگرام پلیرِ قابل‌استریم نشون بده.
                if job.file_type in (FileType.VIDEO, FileType.DOCUMENT) and _should_probe_video(file_path):
                    try:
                        from utils.video_prep import prepare_for_telegram
                        if job.file_type == FileType.DOCUMENT:
                            await status.update(
                                _status_text("🎞", "در حال آماده‌سازی ویدیو برای پخش در تلگرام...",
                                             percent=100, details=_details),
                                force=True,
                            )
                        file_path, _vinfo = await asyncio.to_thread(
                            prepare_for_telegram, file_path, None,
                            float(getattr(settings, "VIDEO_REGOP_BUDGET_SECONDS", 0) or 0),
                        )
                        # مدت واقعی فایل (نه metadata سایت) تا نوار seek تلگرام درست باشه
                        if _vinfo and _vinfo.duration and _vinfo.duration != job.duration:
                            job.duration = _vinfo.duration
                            await DownloadJobCRUD.update_status(
                                session, job_id, DownloadStatus.DOWNLOADING, duration=_vinfo.duration
                            )
                    except Exception as e:
                        logger.warning(f"آماده‌سازی ویدیو برای job {job_id} ناموفق بود (همون فایل می‌ره): {e}")

                file_size_mb = file_path.stat().st_size / (1024 * 1024)
                
                # بررسی سایز نهایی (نگهبان دوم؛ سقف اصلی حین دانلود اعمال شده،
                # این‌جا خروجی ادغام/تبدیل‌شده‌ای رو می‌گیره که از سقف رد شده)
                max_size = max_size_mb
                if file_size_mb > max_size:
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.FAILED,
                        error_msg=f"فایل بیش از حد بزرگ است ({file_size_mb:.2f} MB)"
                    )
                    logger.warning(f"job {job_id} رد شد: حجم {file_size_mb:.2f}MB بیشتر از سقف {max_size}MB")
                    await DownloadStatsCRUD.increment_today(session, successful=False, size_mb=file_size_mb, site=job.detected_site)
                    await _notify_failure(
                        job.chat_id, job_id,
                        f"📦 حجم فایل <b>{file_size_mb:.1f} مگابایت</b> شده که بیشتر از سقف مجاز "
                        f"(<b>{max_size} مگابایت</b>) هست.\nمی‌تونی کیفیت پایین‌تری رو امتحان کنی.",
                        message_id=job.message_id
                    )
                    await _delete_status_message(job)
                    _remove_job_dir(job_id)
                    return None
                
                # بروزرسانی کار — گیت اصلی لغو وسط دانلود: اگه کاربر موقع
                # دانلود لغو کرده باشه، آپدیت UPLOADING رد می‌شه (CANCELLED
                # overwrite نمی‌شه) و فایل نه ارسال می‌شه نه لینک مستقیم
                # می‌گیره و پیام شکستی هم نمی‌ره. FAILED (stale اشتباهی)
                # جلوی ارسال رو نمی‌گیره؛ DONE نهایی روش می‌نویسه.
                if not await DownloadJobCRUD.update_status(
                    session, job_id, DownloadStatus.UPLOADING,
                    file_name=file_path.name,
                    file_size_mb=file_size_mb
                ) and await _job_status(job_id) in (
                    DownloadStatus.CANCELLED, DownloadStatus.DONE,
                ):
                    logger.info(f"job {job_id} موقع دانلود لغو شده بود، ارسال نشد")
                    _remove_job_dir(job_id)
                    return None
                await status.update(
                    _status_text(
                        "📤", "در حال آپلود به تلگرام...", percent=100,
                        note=f"💾 حجم فایل: {file_size_mb:.1f} مگابایت",
                        details=_details,
                    ),
                    force=True,
                )

                if job.file_type == FileType.VIDEO or (job.file_type == FileType.DOCUMENT and _is_video_file(file_path)):
                    # تامبنیل بسازیم تا تلگرام صفحه‌ی سیاه نشون نده
                    await asyncio.to_thread(_generate_thumbnail, file_path, temp_dir)

                logger.info(
                    f"دانلود موفق: {file_path.name} ({file_size_mb:.2f} MB) - "
                    f"روش: {download_method} - job {job_id}"
                )

                # اگه کاربر علاوه بر آپلود تلگرام لینک دانلود مستقیم هم خواسته بود،
                # همین‌جا (قبل از شروع آپلود تلگرام که ممکنه طولانی بشه) لینکش رو
                # می‌سازیم و جدا می‌فرستیم - این‌جوری برای فایل‌های حجیم، کاربر مجبور
                # نیست منتظر تموم‌شدن آپلود تلگرام بمونه تا لینک مستقیمش رو بگیره.
                link_result = None
                if getattr(job, "want_direct_link", False) and not await _job_is_cancelled(job_id):
                    from utils.direct_links import create_direct_link

                    link_result = create_direct_link(
                        job_id, file_path, custom_filename=getattr(job, "direct_link_filename", None)
                    )
                    if link_result:
                        token, url = link_result
                        _ttl = settings.DIRECT_LINK_EXPIRE_SECONDS
                        if is_adult_url(job.url):
                            # ۱۸+: کوتاه‌عمر، تمدیدناپذیر، با اولین دانلود هم پاک می‌شه
                            from utils.adult_privacy import direct_link_ttl
                            _ttl = direct_link_ttl(_ttl)
                        expires_at = datetime.utcnow() + timedelta(seconds=_ttl)
                        await DownloadJobCRUD.set_direct_link(session, job_id, token, url, expires_at)
                        await _send_direct_link_message(
                            job_id, job.chat_id, job.message_id or None, token, url, track=True,
                            ttl_seconds=_ttl if is_adult_url(job.url) else None,
                        )
                        cleanup_direct_link.apply_async(
                            args=[token], countdown=_ttl
                        )
                    else:
                        try:
                            await bot.send_message(
                                job.chat_id,
                                "⚠️ ساخت لینک دانلود مستقیم ممکن نشد؛ فایل فقط از طریق تلگرام ارسال می‌شه.",
                                parse_mode="HTML",
                                reply_to_message_id=job.message_id or None,
                            )
                        except Exception as e:
                            logger.warning(f"ارسال پیام خطای لینک مستقیم برای job {job_id} ناموفق بود: {e}")

                # فایل بزرگ‌تر از سقف تلگرام: فقط لینک مستقیم (که بالا ساخته شد)
                if file_size_mb > tg_cap_mb:
                    _link_ok = bool(getattr(job, "want_direct_link", False)) and bool(link_result)
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.DONE if _link_ok else DownloadStatus.FAILED,
                        **({} if _link_ok else {"error_msg": f"فایل بیش از حد بزرگ است ({file_size_mb:.2f} MB)"}),
                    )
                    await DownloadStatsCRUD.increment_today(session, successful=_link_ok, size_mb=file_size_mb, site=job.detected_site)
                    if _link_ok:
                        try:
                            await bot.send_message(
                                job.chat_id,
                                f"📦 حجم فایل <b>{file_size_mb / 1024:.2f} گیگ</b>ـه و تلگرام بیشتر از "
                                f"<b>{tg_cap_mb / 1024:.0f} گیگ</b> قبول نمی‌کنه؛ برای همین فقط لینک مستقیمش رو فرستادم ☝️",
                                parse_mode="HTML", reply_to_message_id=job.message_id or None,
                            )
                        except Exception as e:
                            logger.warning(f"پیام فایل بزرگ برای job {job_id} ناموفق: {e}")
                    else:
                        await _notify_failure(
                            job.chat_id, job_id,
                            f"📦 حجم فایل <b>{file_size_mb:.1f} مگابایت</b> از سقف تلگرام بیشتره و لینک مستقیم ساخته نشد.",
                            message_id=job.message_id,
                        )
                    await _delete_status_message(job)
                    _remove_job_dir(job_id)
                    return None

                # ارسال به صف آپلود — آخرین چک لغو قبل از dispatch (تسک
                # ارسال خودش هم قبل از فرستادن دوباره چک می‌کنه)
                if await _job_is_cancelled(job_id):
                    logger.info(f"job {job_id} قبل از ارسال لغو شده بود، ارسال نشد")
                    _remove_job_dir(job_id)
                    return None
                send_to_telegram.delay(job_id, str(file_path))

                return str(file_path)
            
            except Exception as e:
                if await _job_is_cancelled(job_id):
                    # لغو وسط دانلود (مثلاً revoke تسک رو کشته) — نه FAILED،
                    # نه آمار شکست، نه پیام به کاربر
                    logger.info(f"job {job_id} لغو شده بود، خطای دانلود نادیده گرفته شد: {e}")
                    _remove_job_dir(job_id)
                    return None
                logger.error(f"خطا در دانلود: {e}", exc_info=True)
                await DownloadJobCRUD.update_status(
                    session, job_id, DownloadStatus.FAILED,
                    error_msg=str(e)[:255]
                )
                await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                _reason = _classify_download_error(e) or "یه خطای غیرمنتظره پیش اومد و دانلود انجام نشد."
                await _notify_failure(
                    job.chat_id, job_id,
                    _reason,
                    message_id=job.message_id,
                    tech_detail=str(e),
                )
                await _delete_status_message(job)
                _remove_job_dir(job_id)
                return None
    
    try:
        return run_async(_download())
    finally:
        concurrency.release(job_id)


@celery_app.task(bind=True, queue='download')
def download_uploaded_file(self, job_id: int, file_id: str):
    """
    مسیر جدید: کاربر خودش مستقیم یه فایل/ویدیو/... به بات فرستاده (نه لینک).
    برخلاف download_file، اینجا نیازی به yt-dlp/دانلود از سایت خارجی نیست -
    فایل از قبل تو تلگراف هست، فقط باید از سرورهای تلگرام (یا مستقیم از
    دیسک، اگه Local Bot API Server باشه) بگیریمش رو دیسک خودمون تا بتونیم
    براش لینک دانلود مستقیم بسازیم. بعدش (چون از قبل تو تلگرام هست) نیازی
    به آپلود دوباره نیست - فقط لینک رو می‌فرستیم.
    """
    logger.info(f"شروع دانلود فایلِ آپلودیِ کاربر برای job {job_id}")

    limit = settings.MAX_CONCURRENT_DOWNLOADS
    poll_interval = 3
    max_wait = settings.DOWNLOAD_TIMEOUT
    waited = 0
    while not concurrency.try_acquire(job_id, limit):
        if waited == 0:
            logger.info(f"ظرفیت دانلود همزمان پره (سقف {limit})، job {job_id} منتظر موند")
        if waited >= max_wait:
            run_async(_notify_capacity_timeout(job_id))
            return None
        time.sleep(poll_interval)
        waited += poll_interval

    async def _process():
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_id(session, job_id)
            if not job:
                return None

            if job.status in (DownloadStatus.CANCELLED, DownloadStatus.DONE):
                logger.info(f"job {job_id} قبل از شروع لغو/تموم شده بود، رد شد")
                return None

            if not await DownloadJobCRUD.update_status(
                session, job_id, DownloadStatus.DOWNLOADING
            ) and await _job_status(job_id) in (
                DownloadStatus.CANCELLED, DownloadStatus.DONE,
            ):
                logger.info(f"job {job_id} قبل از شروع لغو/تموم شده بود، رد شد")
                return None

            status = _StatusUpdater(job)
            _details = "📥 منبع: فایل ارسالی خود کاربر"
            await status.update(
                _status_text("⬇️", "در حال دریافت فایل از تلگرام", percent=0, details=_details),
                force=True,
            )

            temp_dir = Path(settings.TEMP_DIR) / str(job_id)
            temp_dir.mkdir(parents=True, exist_ok=True)

            link_sent = False
            try:
                # اسم فایل موقتی رو از عنوان ذخیره‌شده (که تو بات از فایل اصلی
                # گرفته شده) می‌سازیم؛ اگه نبود، اسم عمومی می‌ذاریم.
                raw_name = job.title or f"upload_{job_id}"
                safe_name = safe_upload_filename(raw_name) or f"upload_{job_id}"
                dest_path = temp_dir / safe_name
                _expected_total_bytes = (job.file_size_mb * 1024 * 1024) if job.file_size_mb else None
                max_size = await BotConfigCRUD.get_int(
                    session, "max_file_size_mb", settings.MAX_FILE_SIZE_MB
                )

                try:
                    await _download_with_progress(
                        file_id, dest_path, _expected_total_bytes, status, _details,
                        max_size_mb=max_size,
                    )
                except Exception as e:
                    logger.error(f"دریافت فایل آپلودی از تلگرام برای job {job_id} ناموفق بود: {e}")
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.FAILED,
                        error_msg=str(e)[:255]
                    )
                    await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                    await _notify_failure(
                        job.chat_id, job_id,
                        _classify_download_error(e)
                        or "دریافت فایل از تلگرام ناموفق بود. لطفاً دوباره امتحان کن.",
                        message_id=job.message_id,
                        tech_detail=str(e),
                    )
                    await _delete_status_message(job)
                    _remove_job_dir(job_id)
                    return None

                if not dest_path.exists() or dest_path.stat().st_size == 0:
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.FAILED,
                        error_msg="فایلی دریافت نشد"
                    )
                    await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                    await _notify_failure(
                        job.chat_id, job_id,
                        "فایل دریافت نشد. لطفاً دوباره امتحان کن.",
                        message_id=job.message_id,
                    )
                    await _delete_status_message(job)
                    _remove_job_dir(job_id)
                    return None

                file_size_mb = dest_path.stat().st_size / (1024 * 1024)

                if file_size_mb > max_size:
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.FAILED,
                        error_msg=f"فایل بیش از حد بزرگ است ({file_size_mb:.2f} MB)"
                    )
                    await DownloadStatsCRUD.increment_today(session, successful=False, size_mb=file_size_mb, site=job.detected_site)
                    await _notify_failure(
                        job.chat_id, job_id,
                        f"📦 حجم فایل <b>{file_size_mb:.1f} مگابایت</b> شده که بیشتر از سقف مجاز "
                        f"(<b>{max_size} مگابایت</b>) هست.",
                        message_id=job.message_id,
                    )
                    await _delete_status_message(job)
                    _remove_job_dir(job_id)
                    return None

                await status.update(
                    _status_text(
                        "🔗", "در حال ساخت لینک دانلود مستقیم...", percent=100,
                        note=f"💾 حجم فایل: {file_size_mb:.1f} مگابایت",
                        details=_details,
                    ),
                    force=True,
                )

                if await _job_is_cancelled(job_id):
                    logger.info(f"job {job_id} موقع دریافت فایل آپلودی لغو شده بود، لینک ساخته نشد")
                    _remove_job_dir(job_id)
                    return None

                from utils.direct_links import create_direct_link

                link_result = create_direct_link(
                    job_id, dest_path, custom_filename=getattr(job, "direct_link_filename", None)
                )

                if not link_result:
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.FAILED,
                        error_msg="ساخت لینک دانلود مستقیم ناموفق بود",
                        file_name=dest_path.name, file_size_mb=file_size_mb,
                    )
                    await DownloadStatsCRUD.increment_today(session, successful=False, size_mb=file_size_mb, site=job.detected_site)
                    await _notify_failure(
                        job.chat_id, job_id,
                        "⚠️ ساخت لینک دانلود مستقیم ممکن نشد. لطفاً دوباره امتحان کن.",
                        message_id=job.message_id,
                    )
                    await _delete_status_message(job)
                    _remove_job_dir(job_id)
                    return None

                token, url = link_result
                expires_at = datetime.utcnow() + timedelta(seconds=settings.DIRECT_LINK_EXPIRE_SECONDS)
                await DownloadJobCRUD.set_direct_link(session, job_id, token, url, expires_at)

                if not await DownloadJobCRUD.update_status(
                    session, job_id, DownloadStatus.DONE,
                    file_name=dest_path.name, file_size_mb=file_size_mb,
                ) and await _job_is_cancelled(job_id):
                    # لغو لحظه‌ی آخر: لینک ساخته شده ولی برای کاربر ارسال
                    # نمی‌شه و وضعیت CANCELLED می‌مونه
                    logger.info(f"job {job_id} قبل از ارسال لینک لغو شده بود، لینک ارسال نشد")
                    _remove_job_dir(job_id)
                    return None
                await DownloadStatsCRUD.increment_today(session, successful=True, size_mb=file_size_mb, site=job.detected_site)

                await _send_direct_link_message(job_id, job.chat_id, job.message_id or None, token, url)
                link_sent = True

                cleanup_direct_link.apply_async(
                    args=[token], countdown=settings.DIRECT_LINK_EXPIRE_SECONDS
                )

                await _delete_status_message(job)
                # فایل موقتِ محلی رو بلافاصله پاک می‌کنیم - نسخه‌ی قابل‌سرو
                # از قبل با هاردلینک/کپی زیر DIRECT_LINK_DIR ساخته شده، پس
                # این پوشه‌ی موقت (temp_dir) دیگه لازم نیست و نباید دیسک رو
                # اشغال نگه داره (برخلاف مسیر معمولی که فایل تا آپلودِ
                # موفق به تلگرام لازمه).
                _remove_job_dir(job_id)
                return str(dest_path)

            except Exception as e:
                if link_sent:
                    # لینک به کاربر رسیده؛ خطای بعدی نباید FAILED + پیام
                    # شکست بسازه (DONE قبلاً ثبت شده)
                    logger.error(f"خطا بعد از ارسال لینک مستقیم job {job_id} (لینک رسیده): {e}")
                    _remove_job_dir(job_id)
                    return str(dest_path)
                if await _job_is_cancelled(job_id):
                    logger.info(f"job {job_id} لغو شده بود، خطای پردازش آپلود نادیده گرفته شد: {e}")
                    _remove_job_dir(job_id)
                    return None
                logger.error(f"خطا در پردازش فایل آپلودی: {e}", exc_info=True)
                await DownloadJobCRUD.update_status(
                    session, job_id, DownloadStatus.FAILED,
                    error_msg=str(e)[:255]
                )
                await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                await _notify_failure(
                    job.chat_id, job_id,
                    "یه خطای غیرمنتظره پیش اومد و لینک ساخته نشد.",
                    message_id=job.message_id,
                    tech_detail=str(e),
                )
                await _delete_status_message(job)
                _remove_job_dir(job_id)
                return None

    try:
        return run_async(_process())
    finally:
        concurrency.release(job_id)


def _is_image_file(file_path: str) -> bool:
    """آیا فایل دانلود‌شده یه عکسه (مثلاً یه پین عکسی از Pinterest)، نه ویدیو"""
    image_ext = ('.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp')
    return str(file_path).lower().endswith(image_ext)


def _should_probe_video(file_path) -> bool:
    """فایل‌هایی که ارزش ffprobe دارن: پسوند ویدیویی، یا بدون پسوندِ واقعی."""
    from utils.filename import has_real_extension
    return _is_video_file(file_path) or not has_real_extension(Path(file_path).name)


def _is_video_file(file_path) -> bool:
    """
    آیا فایلِ دانلودشده (از یه لینک مستقیم/cloud-host مثل dropbox/gofile/
    pixeldrain/filelu که با FileType.DOCUMENT دانلود می‌شن) واقعاً یه ویدیوئه.
    اگه آره، به‌جای send_document باید با send_video بره تا تو تلگرام پلیر
    این‌لاین/thumbnail داشته باشه، نه یه کارت دانلود خام.
    """
    from utils.video_prep import VIDEO_EXTS
    return str(file_path).lower().endswith(VIDEO_EXTS)


def _local_file_ref(file_path, custom_name: Optional[str] = None):
    """
    اگه بات به Local Bot API Server روی همین ماشین (--local) وصله، ("file://...", مسیر)
    برمی‌گردونه تا فایل بدون multipart فرستاده بشه؛ وگرنه None. اگه custom_name داده
    بشه، فایل روی دیسک به همون اسم (تو همون پوشه) تغییر نام می‌گیره چون تلگرام اسم
    فایل رو از مسیر برمی‌داره.
    """
    try:
        if not (settings.USE_LOCAL_BOT_API_SERVER and getattr(settings, "LOCAL_FILE_UPLOAD", True)):
            return None
        from urllib.parse import quote, urlparse
        from utils.bot_api_server import is_local_host
        if not is_local_host(urlparse(settings.LOCAL_BOT_API_URL).hostname or ""):
            return None
        p = Path(file_path).resolve()
        if custom_name and custom_name != p.name:
            target = p.with_name(custom_name)
            if not target.exists():
                p.rename(target)
                p = target
        return "file://" + quote(str(p)), str(p)
    except Exception as e:
        logger.warning(f"آپلود محلی file:// ممکن نشد، multipart استفاده می‌شه: {e}")
        return None


async def _send_with_local_fallback(send_media, local_ref, file_obj, make_call, job_id, **send_kwargs):
    """اول با file:// (Local Bot API)؛ اگه سرور قبول نکرد، همون multipart قبلی.
    send_kwargs (مثل thumbnail) به _send_media می‌رسه تا fallbackهای اون
    (حذف تامبنیل ردشده و...) روش اعمال بشن."""
    if local_ref:
        try:
            return await send_media(lambda **kw: make_call(local_ref[0], **kw), **send_kwargs)
        except (TelegramRetryAfter, _JobCancelled):
            # لغو یعنی اصلاً نباید با multipart دوباره تلاش شه
            raise
        except Exception as e:
            logger.warning(f"ارسال file:// برای job {job_id} رد شد، با multipart دوباره: {e}")
            if not os.path.exists(local_ref[1]):
                raise
            file_obj = _ProgressFSInputFile(local_ref[1], on_progress=getattr(file_obj, "_on_progress", None),
                                            filename=getattr(file_obj, "filename", None))
    return await send_media(lambda **kw: make_call(file_obj, **kw), **send_kwargs)


@celery_app.task(bind=True, queue='upload')
def send_to_telegram(self, job_id: int, file_path: str):
    """ارسال فایل به تلگرام"""
    logger.info(f"ارسال فایل برای job {job_id}")
    
    async def _send():
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_id(session, job_id)
            if job and job.status in (DownloadStatus.CANCELLED, DownloadStatus.DONE):
                # لغوشده: ارسال نشه و پیام شکست هم نره. DONE: تسک ارسال
                # تکراریه، فایل قبلاً رسیده و نباید دوبار بره.
                # (FAILED این‌جا جلوی ارسال رو نمی‌گیره: ممکنه stale-check
                # اشتباهی FAILED کرده باشه و فایل آماده‌ی ارسال باشه؛ DONE
                # نهایی روش می‌نویسه.)
                logger.info(f"job {job_id} لغو/تموم شده بود، ارسال نشد")
                _remove_job_dir(job_id)
                return None

            if not job or not os.path.exists(file_path):
                logger.error(f"فایل نیافت: {file_path}")
                if job:
                    await DownloadJobCRUD.update_status(
                        session, job_id, DownloadStatus.FAILED,
                        error_msg="فایل روی سرور پیدا نشد"
                    )
                    await DownloadStatsCRUD.increment_today(session, successful=False, site=job.detected_site)
                    await _notify_failure(
                        job.chat_id, job_id,
                        "فایل دانلود شده روی سرور پیدا نشد و ارسال نشد.",
                        message_id=job.message_id
                    )
                    await _delete_status_message(job)
                return None

            # تنظیمات شخصی کاربر (منوی /settings): افکت اسپویلر، آپلود اجباری
            # به‌صورت سند، و thumbnail دلخواه. اگه کاربر پیدا نشد (نباید پیش
            # بیاد، ولی محکم‌کاری) هر سه رو خاموش/خالی فرض می‌کنیم.
            user_spoiler = False
            user_force_document = False
            user_thumb_file_id = None
            user_receive_screenshots = True  # پیش‌فرض روشن (None تو دیتابیس هم یعنی روشن)
            try:
                _settings_user = await UserCRUD.get_by_pk(session, job.user_id)
                if _settings_user:
                    user_spoiler = bool(_settings_user.spoiler_effect)
                    user_force_document = bool(_settings_user.upload_as_document)
                    user_thumb_file_id = _settings_user.custom_thumbnail_file_id
                    if _settings_user.receive_screenshots is not None:
                        user_receive_screenshots = bool(_settings_user.receive_screenshots)
            except Exception as e:
                logger.warning(f"خوندن تنظیمات کاربر برای job {job_id} ناموفق بود: {e}")

            # پیام فایل ارسال‌شده؛ except پایین با همین می‌فهمه فایل به
            # کاربر رسیده یا نه (خطای بعد از ارسال نباید FAILED بسازه)
            message = None
            try:
                # نوار وضعیت این تسک - قبلاً send_to_telegram هیچ _StatusUpdater
                # نمی‌ساخت، برای همین پیام «در حال آپلود...» که تو download_file
                # فرستاده می‌شد تا آخر کار ثابت می‌موند. همین status_message_id
                # رو این‌جا هم استفاده می‌کنیم تا آپدیت‌های آپلود روی همون پیام برن.
                status = _StatusUpdater(job)
                _details = (
                    f"🌐 سایت: {html.escape(job.detected_site or '-')}\n"
                    f"📦 حجم: {(job.file_size_mb or 0):.1f} مگابایت"
                )

                async def _report_upload_progress(percent: float):
                    await status.update(
                        _status_text(
                            "📤", "در حال آپلود به تلگرام...", percent=percent,
                            details=_details,
                        )
                    )

                # اگه کاربر از پرامپت «تغییر نام فایل» یه اسم دلخواه فرستاده باشه
                # (job.direct_link_filename - همون فیلدی که برای لینک مستقیم هم
                # استفاده می‌شه، صرف‌نظر از این‌که لینک مستقیم خواسته باشه یا نه)،
                # اسم نمایشیِ فایل تو تلگرام رو با همون می‌سازیم؛ پسوند واقعی
                # فایل رو حفظ می‌کنیم تا تلگرام نوع فایل رو درست تشخیص بده.
                custom_upload_filename = None
                if getattr(job, "direct_link_filename", None):
                    from utils.filename import apply_custom_name, safe_local_filename
                    real_ext = Path(file_path).suffix
                    custom_upload_filename = safe_local_filename(
                        apply_custom_name(job.direct_link_filename, real_ext)
                    ) or None

                file_obj = _ProgressFSInputFile(
                    file_path, on_progress=_report_upload_progress, filename=custom_upload_filename
                )
                # Local Bot API (--local): به‌جای ساختن بدنه‌ی multipart (کپی کامل فایل از
                # پایتون به سرور)، مسیر فایل رو با file:// می‌دیم و خودِ سرور مستقیم از دیسک
                # می‌خونه. اسم نمایشی = اسم فایل روی دیسک، پس اسم دلخواه رو روی دیسک ست می‌کنیم.
                # (فقط برای سند/ویدیو؛ پایین‌تر تو همون شاخه‌ها ساخته می‌شه)

                # ارسال بر اساس نوع فایل
                caption = None
                # عنوان/کپشن رو escape می‌کنیم چون خام از سایت میاد و ممکنه کاراکترهای
                # HTML (< > &) داشته باشه که با parse_mode="HTML" فرمت رو خراب می‌کنه.
                # هدر بولد رو کوتاه نگه می‌داریم (سایت‌هایی مثل تیک‌تاک/پینترست به‌جای
                # عنوان واقعی، کل کپشن رو تو همین فیلد می‌فرستن) و بدنه‌ی کپشن (توضیحات
                # کامل پست) رو جدا از بلوک متادیتا (هنرمند/مدت/سایت) می‌سازیم
                safe_title, caption_body = _build_caption_header_and_body(job)

                is_image = job.file_type == FileType.PHOTO or _is_image_file(file_path)
                # فایل مستقیم (dropbox/gofile/pixeldrain/filelu/...) که واقعاً ویدیوئه
                # باید مثل ویدیوی معمولی رفتار کنه (پلیر این‌لاین)، نه کارت دانلود سند
                is_direct_video_file = job.file_type == FileType.DOCUMENT and _is_video_file(file_path)
                if is_image:
                    # پین عکسی (مثلاً Pinterest) - همیشه بر اساس پسوند واقعیِ فایل تشخیص
                    # داده می‌شه، چون تا قبل از دانلود واقعی نمی‌شه مطمئن بود پین
                    # عکسه یا ویدیو
                    caption = f"<b>🖼 {safe_title}</b>\n"
                    caption += caption_body
                    if job.detected_site:
                        caption += f"🔗 {job.detected_site}\n"
                elif job.file_type == FileType.AUDIO:
                    # ساخت caption برای موسیقی: فقط اطلاعات خودِ آهنگ (اسم/خواننده/
                    # آلبوم/مدت)، بدون caption_body. چون caption_body توضیحات کامل
                    # منبع اصلیه (مثلاً برای لینک‌های یوتیوب/یوتیوب‌میوزیک، کل
                    # توضیحات ویدیو با لینک‌های شبکه‌های اجتماعی، اعتبارات و
                    # هشتگ‌ها) که برای یه فایل موزیک معمولی به‌جای کپشن مفید،
                    # فقط شلوغی بی‌ربطه؛ کاربر این‌جا فقط اسم آهنگ رو می‌خواد.
                    caption = (
                        f"<b>🎵 {safe_title}</b>\n"
                        f"👤 {html.escape(job.artist or 'هنرمند نامشخص')}\n"
                    )
                    if job.album:
                        caption += f"💿 {html.escape(job.album)}\n"
                    if job.duration:
                        from datetime import timedelta
                        td = str(timedelta(seconds=job.duration))
                        caption += f"⏱ {td}\n"
                elif job.file_type == FileType.DOCUMENT and not is_direct_video_file:
                    # ساخت caption برای فایل مستقیم (گیت‌هاب و مشابه)
                    from utils.filename import decode_name as _dn
                    caption = f"<b>📦 {html.escape(_dn(job.title or job.file_name) or 'فایل')}</b>\n"
                    caption += caption_body
                    if job.detected_site:
                        caption += f"🔗 {job.detected_site}\n"
                elif job.file_type == FileType.VIDEO_NOTE:
                    # پیام ویدیویی (گرد) توی تلگرام caption قبول نمی‌کنه
                    caption = None
                else:
                    # ساخت caption برای ویدیو (شامل ویدیوهای مستقیمِ dropbox/gofile/... هم می‌شه)
                    caption = f"<b>🎬 {safe_title}</b>\n"
                    if job.artist:
                        caption += f"👤 {html.escape(job.artist)}\n"
                    if job.duration:
                        from datetime import timedelta
                        td = str(timedelta(seconds=job.duration))
                        caption += f"⏱ {td}\n"
                    caption += caption_body
                    if job.detected_site:
                        caption += f"🔗 {job.detected_site}\n"

                # سقف واقعی کپشن تلگرام ۱۰۲۴ کاراکتره؛ اگه کل caption (تگ‌های HTML هم
                # حساب می‌شن) از این بیشتر بشه، ارسال فایل با ارور fail می‌کنه.
                # قبلاً این‌جا فقط برش می‌خورد و بقیه‌ی متن برای همیشه گم می‌شد؛
                # الان متن کامل رو نگه می‌داریم تا بعد از ارسال فایل، جدا (به‌عنوان
                # پیام متنی ریپلای‌شده) بفرستیمش - هیچ‌چیزی از کپشن واقعاً گم نمی‌شه.
                full_caption = caption
                if caption and len(caption) > 1024:
                    caption = caption[:1010].rstrip() + "…"
                
                # ارسال
                # اگه پیام اصلی کاربر هنوز موجود باشه، به همون ریپلای می‌زنیم تا تو گروه‌های
                # شلوغ معلوم باشه این فایل مالِ کدوم لینکه. اگه پیام اصلی پاک شده باشه
                # (خطای «message to be replied not found»)، بدون ریپلای می‌فرستیم.
                reply_to_message_id = job.message_id or None

                # افکت پیام (🎉 کانفتی) - از قابلیت‌های جدید تلگرامه، فقط توی چت خصوصی
                # کار می‌کنه (نه گروه/کانال)، برای همینم فقط وقتی chat_id مثبته
                # (یعنی چت خصوصیه، نه گروه/سوپرگروپ/کانال که ID منفی دارن) فعالش می‌کنیم.
                _CONFETTI_EFFECT_ID = "5046509860389126442"
                _effect_kwargs = {"message_effect_id": _CONFETTI_EFFECT_ID} if job.chat_id > 0 else {}

                async def _send_media(send_func, **kwargs):
                    """
                    ارسال فایل با سه تا fallback مستقل که تو یه حلقه‌ی واحد
                    مدیریت می‌شن (به‌جای تو‌درتو کردن try/except):
                    - اگه ریپلای به پیام اصلی رد شد (پاک شده)، بدون ریپلای امتحان می‌کنه
                    - اگه افکت کانفتی رد شد، بدون افکت امتحان می‌کنه
                    - اگه تلگرام Rate limit داد (TelegramRetryAfter)، طبق retry_after
                      صبر می‌کنه و دوباره امتحان می‌کنه (حداکثر ۳ بار)، به‌جای اینکه
                      آپلود رو بی‌سر و صدا از دست بده
                    """
                    use_reply = bool(reply_to_message_id)
                    use_effect = bool(_effect_kwargs)
                    # تامبنیل از kwargs میاد تا اگه تلگرام به‌خاطرش رد کرد
                    # (بزرگ/فرمت اشتباه/file_id نامعتبر) بدون اون دوباره
                    # بفرستیم - فایل نباید به‌خاطر کاور از دست بره (audit 19)
                    use_thumbnail = kwargs.get("thumbnail") is not None
                    base_kwargs = {**_effect_kwargs, **kwargs}

                    for attempt in range(6):
                        # آخرین لحظه قبل از ارسال واقعی (و قبل از هر retry
                        # بعد از rate-limit): لغو یعنی فایل اصلاً نره.
                        # لغویی که وسط خودِ آپلود برسه رو نمی‌شه برگردوند،
                        # ولی وضعیت CANCELLED می‌مونه و پیام شکست نمی‌ره.
                        if await _job_is_cancelled(job_id):
                            raise _JobCancelled(f"job {job_id} قبل از ارسال لغو شد")
                        call_kwargs = dict(base_kwargs)
                        if not use_effect:
                            call_kwargs.pop("message_effect_id", None)
                        if not use_thumbnail:
                            call_kwargs.pop("thumbnail", None)
                        if use_reply:
                            call_kwargs["reply_to_message_id"] = reply_to_message_id
                        try:
                            return await send_func(**call_kwargs)
                        except TelegramRetryAfter as e:
                            wait = e.retry_after + 1
                            logger.warning(
                                f"Rate limit تلگرام موقع ارسال فایل job {job_id}، {wait} ثانیه صبر می‌کنیم (تلاش {attempt + 1})"
                            )
                            await asyncio.sleep(wait)
                            continue
                        except Exception as e:
                            err = str(e).lower()
                            if use_reply and ("not found" in err or "reply" in err):
                                logger.warning(
                                    f"ریپلای به پیام اصلی job {job_id} ممکن نشد، بدون ریپلای امتحان می‌شه: {e}"
                                )
                                use_reply = False
                                continue
                            if use_effect and "effect" in err:
                                logger.warning(f"افکت پیام برای job {job_id} رد شد، بدون افکت امتحان می‌شه: {e}")
                                use_effect = False
                                continue
                            if use_thumbnail and "thumbnail" in err:
                                logger.warning(
                                    f"تامبنیل job {job_id} رد شد، بدون تامبنیل امتحان می‌شه: {e}"
                                )
                                use_thumbnail = False
                                continue
                            raise
                    raise RuntimeError(f"ارسال فایل job {job_id} بعد از چند بار تلاش (rate limit) شکست خورد")

                # اگه کاربر «ارسال به‌صورت فایل/سند» رو روشن کرده، ویدیوهای معمولی
                # (نه عکس/صدا/video_note که معنی نداره) رو به‌جای پلیر این‌لاین
                # به‌صورت سند می‌فرستیم.
                force_document = (
                    user_force_document
                    and not is_image
                    and job.file_type not in (FileType.AUDIO, FileType.VIDEO_NOTE)
                )
                # پیام‌های همراه (پیش‌نمایش، ادامه‌ی کپشن) برای حذف خودتخریب
                extra_message_ids: list[int] = []

                message = None
                if is_image:
                    message = await _send_media(
                        lambda **kw: bot.send_photo(
                            job.chat_id,
                            file_obj,
                            caption=caption,
                            parse_mode="HTML",
                            has_spoiler=user_spoiler,
                            **kw,
                        )
                    )
                elif job.file_type == FileType.AUDIO:
                    # عکس کاور برای پیش‌نمایش صوت تو تلگرام (جدا از --embed-thumbnail
                    # که تو خودِ فایل mp3 جاسازی شده). قبلاً job.thumbnail_url اصلاً
                    # این‌جا استفاده نمی‌شد، برای همین فایل صوتی تو چت بدون هیچ
                    # عکسی نشون داده می‌شد.
                    audio_thumb = None
                    if job.thumbnail_url:
                        try:
                            raw_thumb = Path(file_path).parent / "audio_thumb_raw"
                            async with httpx.AsyncClient(timeout=15.0) as client:
                                resp = await client.get(job.thumbnail_url)
                                if resp.status_code == 200 and resp.content:
                                    raw_thumb.write_bytes(resp.content)
                                    # کاور خام می‌تونه PNG/WebP بزرگ باشه و
                                    # کل ارسال رو رد کنه؛ اول به JPEG ≤320px
                                    # و <200KB تبدیلش می‌کنیم (audit 19)
                                    clean = await asyncio.to_thread(
                                        _sanitize_thumbnail, raw_thumb,
                                        Path(file_path).parent / "audio_thumb.jpg",
                                    )
                                    if clean:
                                        audio_thumb = FSInputFile(clean)
                        except Exception as e:
                            logger.warning(f"دانلود کاور صوت برای job {job_id} ناموفق بود: {e}")

                    message = await _send_media(
                        lambda **kw: bot.send_audio(
                            job.chat_id,
                            file_obj,
                            caption=caption,
                            parse_mode="HTML",
                            performer=job.artist or None,
                            title=job.title or file_path.rsplit('/', 1)[-1],
                            duration=job.duration or None,
                            **kw,
                        ),
                        thumbnail=audio_thumb,
                    )
                elif force_document or (job.file_type == FileType.DOCUMENT and not is_direct_video_file):
                    # thumbnail سند: اول ترجیح با thumbnail دلخواه کاربره (منوی /settings)،
                    # وگرنه اگه ویدیویی بود که به‌زور به‌صورت سند می‌فرستیم (force_document)
                    # از thumb.jpg استخراج‌شده استفاده می‌کنیم.
                    thumb_path = Path(file_path).parent / "thumb.jpg"
                    if not user_thumb_file_id and thumb_path.exists():
                        _clean = await asyncio.to_thread(_sanitize_thumbnail, thumb_path)
                        thumb_path = _clean or thumb_path
                    doc_thumbnail = (
                        user_thumb_file_id if user_thumb_file_id
                        else (FSInputFile(thumb_path) if thumb_path.exists() else None)
                    )
                    local_ref = _local_file_ref(file_path, custom_upload_filename)
                    message = await _send_with_local_fallback(
                        _send_media, local_ref, file_obj,
                        lambda media, **kw: bot.send_document(
                            job.chat_id,
                            media,
                            caption=caption,
                            parse_mode="HTML",
                            **kw,
                        ),
                        job_id,
                        thumbnail=doc_thumbnail,
                    )
                elif job.file_type == FileType.VIDEO_NOTE:
                    message = await _send_media(
                        lambda **kw: bot.send_video_note(
                            job.chat_id,
                            file_obj,
                            length=384,
                            duration=job.duration if job.duration and job.duration <= 60 else None,
                            **kw,
                        )
                    )
                else:
                    # شامل ویدیوی معمولی و هم فایل مستقیمِ ویدیویی (dropbox/gofile/...)
                    # thumbnail دلخواه کاربر (اگه ست کرده باشه) اولویت داره، وگرنه
                    # همون thumb.jpg که موقع دانلود استخراج شده.
                    thumb_path = Path(file_path).parent / "thumb.jpg"
                    # مدت/ابعاد واقعی از ffprobe تا تلگرام پلیر درست (نه مربع/۰:۰۰) نشون بده
                    local_ref = _local_file_ref(file_path, custom_upload_filename)
                    cur_path = local_ref[1] if local_ref else file_path
                    _vinfo = None
                    try:
                        from utils.video_prep import make_thumbnail, probe as _probe_video
                        _vinfo = await asyncio.to_thread(_probe_video, cur_path)
                        if not thumb_path.exists() and not user_thumb_file_id:
                            await asyncio.to_thread(
                                make_thumbnail, cur_path, thumb_path, (_vinfo.duration if _vinfo else None)
                            )
                    except Exception as e:
                        logger.warning(f"ffprobe/thumbnail برای job {job_id} ناموفق بود: {e}")
                    if not user_thumb_file_id and thumb_path.exists():
                        _clean = await asyncio.to_thread(_sanitize_thumbnail, thumb_path)
                        if _clean:
                            thumb_path = _clean
                    thumbnail = (
                        user_thumb_file_id if user_thumb_file_id
                        else (FSInputFile(thumb_path) if thumb_path.exists() else None)
                    )
                    _v_duration = (_vinfo.duration if _vinfo else None) or job.duration or None
                    _v_width = (_vinfo.width if _vinfo else None) or None
                    _v_height = (_vinfo.height if _vinfo else None) or None
                    message = await _send_with_local_fallback(
                        _send_media, local_ref, file_obj,
                        lambda media, **kw: bot.send_video(
                            job.chat_id,
                            media,
                            caption=caption,
                            parse_mode="HTML",
                            supports_streaming=True,
                            duration=_v_duration,
                            width=_v_width,
                            height=_v_height,
                            has_spoiler=user_spoiler,
                            **kw,
                        ),
                        job_id,
                        thumbnail=thumbnail,
                    )

                    # 📸 اسکرین‌شات پیش‌نمایش: علاوه بر خودِ ویدیو، همون فریمی که
                    # yt-dlp به‌عنوان thumbnail استخراج کرده رو (اگه کاربر تو
                    # /settings این گزینه رو روشن نگه داشته - پیش‌فرض روشنه) به‌صورت
                    # یه عکس جدا هم می‌فرستیم. اگه thumbnail دلخواه کاربر ست شده
                    # باشه، همونو نمی‌فرستیم (چون خودش قبلاً می‌دونه اون عکس چیه)،
                    # فقط وقتی از thumb.jpg خودِ ویدیو استفاده شده معنی داره.
                    if message and user_receive_screenshots and not user_thumb_file_id and thumb_path.exists() and not await _job_is_cancelled(job_id):
                        try:
                            preview_msg = await bot.send_photo(
                                job.chat_id,
                                FSInputFile(thumb_path),
                                caption="📸 پیش‌نمایش",
                                reply_to_message_id=message.message_id,
                            )
                            if preview_msg is not None:
                                extra_message_ids.append(preview_msg.message_id)
                        except Exception as e:
                            logger.warning(f"ارسال اسکرین‌شات پیش‌نمایش برای job {job_id} ناموفق بود: {e}")

                # ری‌اکشن 👍 روی پیام اصلی کاربر بذاریم تا بفهمه لینکش پردازش شده
                # (اگه وسط آپلود لغو کرده، ری‌اکشن موفقیت نذار)
                if reply_to_message_id and message and not await _job_is_cancelled(job_id):
                    try:
                        await bot.set_message_reaction(
                            job.chat_id,
                            reply_to_message_id,
                            reaction=[ReactionTypeEmoji(emoji="👍")],
                        )
                    except Exception as e:
                        logger.warning(f"گذاشتن ری‌اکشن روی پیام اصلی job {job_id} ممکن نشد: {e}")

                # اگه کپشن واقعی از سقف ۱۰۲۴ کاراکتریِ کپشن تلگرام بلندتر بود و
                # بالاتر برش خورد، بقیه‌ش رو گم نمی‌کنیم - فقط ادامه‌ش (نه کل
                # کپشن از اول، که تکراری/عجیب می‌شد) رو جدا به‌عنوان پیام متنی
                # (ریپلای به همون فایل) می‌فرستیم. تلگرام رو پیام متنیِ معمولی
                # سقفش ۴۰۹۶ کاراکتره، پس اگه لازم بود چند تکه می‌کنیم.
                if message and full_caption and len(full_caption) > 1024 and not await _job_is_cancelled(job_id):
                    remainder = full_caption[1010:].lstrip("… \n")
                    if remainder:
                        try:
                            first_chunk = True
                            for i in range(0, len(remainder), 4096):
                                chunk = remainder[i:i + 4096]
                                text = ("📝 <b>ادامه‌ی کپشن:</b>\n\n" + chunk) if first_chunk else chunk
                                first_chunk = False
                                caption_msg = await bot.send_message(
                                    job.chat_id,
                                    text,
                                    parse_mode="HTML",
                                    reply_to_message_id=message.message_id,
                                )
                                if caption_msg is not None:
                                    extra_message_ids.append(caption_msg.message_id)
                        except Exception as e:
                            logger.warning(f"ارسال ادامه‌ی کپشنِ بلند برای job {job_id} ناموفق بود: {e}")

                # «خودتخریب» فایل - فقط برای دامنه‌هایی که ادمین صریحاً تو
                # /selfdestruct اضافه کرده (نه یوتیوب/اینستا/تیک‌تاک/آهنگ و بقیه)
                self_destruct_seconds = None
                if message:
                    # پیام‌های همراه ثبت‌شده از تسک دانلود (لینک مستقیم)
                    # در هر حال مصرف/پاک می‌شن تا رکوردشون نمونه
                    tracked_ids = await _pop_tracked_extra_messages(session, job_id)
                    sd_domains, sd_seconds = await _get_self_destruct_config(session)
                    if sd_domains and _url_matches_domain(job.url, sd_domains):
                        self_destruct_seconds = sd_seconds
                        try:
                            warn_msg = await bot.send_message(
                                job.chat_id,
                                f"⚠️ به‌دلایل امنیتی، این فایل تا <b>{self_destruct_seconds}</b> ثانیه‌ی "
                                f"دیگه خودکار از این چت پاک می‌شه.\n"
                                f"اگه لازمش داری، همین الان با «Forward» به Saved Messages "
                                f"(پیام‌های ذخیره‌شده‌ی خودت) بفرستش.",
                                reply_to_message_id=message.message_id,
                            )
                            # فقط فایل نه: پیش‌نمایش، ادامه‌ی کپشن و پیام
                            # لینک مستقیم هم پاک می‌شن (adult 3)
                            delete_ids = {
                                message.message_id,
                                warn_msg.message_id,
                                *extra_message_ids,
                                *tracked_ids,
                            }
                            for mid in delete_ids:
                                delete_message_task.apply_async(
                                    args=[job.chat_id, mid], countdown=self_destruct_seconds
                                )
                            # فایل/توکن لینک مستقیم هم همون موقع حذف می‌شه،
                            # نه فقط پیامش
                            direct_token = getattr(job, "direct_link_token", None)
                            if direct_token:
                                delete_direct_link_task.apply_async(
                                    args=[direct_token], countdown=self_destruct_seconds
                                )
                        except Exception as e:
                            logger.warning(f"زمان‌بندی خودتخریب برای job {job_id} ناموفق بود: {e}")

                if message:
                    # ذخیره file_id
                    file_id = None
                    if hasattr(message, 'audio') and message.audio:
                        file_id = message.audio.file_id
                    elif hasattr(message, 'video') and message.video:
                        file_id = message.video.file_id
                    elif hasattr(message, 'document') and message.document:
                        file_id = message.document.file_id
                    elif hasattr(message, 'photo') and message.photo:
                        file_id = message.photo[-1].file_id
                    elif hasattr(message, 'video_note') and message.video_note:
                        file_id = message.video_note.file_id
                    
                    # نوع واقعیِ فایل (چون برای Pinterest تا قبل از دانلود واقعی
                    # نمی‌شه مطمئن بود پین عکسه یا ویدیو)
                    actual_file_type = FileType.PHOTO if is_image else job.file_type
                    if is_adult_url(job.url):
                        # ۱۸+: file_id تلگرام هیچ‌جا نگه داشته نمی‌شه (نه job نه کش)
                        file_id = None

                    # بروزرسانی کار
                    try:
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.DONE,
                            telegram_file_id=file_id,
                            file_type=actual_file_type,
                        )
                    except Exception as e:
                        # روی دیتابیس‌های قدیمی ستون telegram_file_id هنوز UNIQUE
                        # هست؛ دو job که همزمان همون مدیا رو فرستادن file_id یکسان
                        # می‌گیرن و آپدیت دوم IntegrityError می‌خوره. فایل به کاربر
                        # رسیده پس job باید DONE بشه نه FAILED - بدون file_id.
                        await session.rollback()
                        logger.warning(
                            f"ذخیره‌ی telegram_file_id برای job {job_id} ناموفق بود "
                            f"(احتمالاً constraint قدیمی UNIQUE): {e}"
                        )
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.DONE,
                            file_type=actual_file_type,
                        )
                    
                    # ثبت در cache - به‌جز محتوای خودتخریب، چون کش کردنش دقیقاً هدف
                    # خودتخریب (کم‌کردن ردپا/جلوگیری از توزیع آسون‌تر) رو خنثی می‌کنه
                    # بخش ۱۸+ هم هیچ‌وقت کش نمی‌شه (فایل بین کاربرها به اشتراک گذاشته نشه)
                    # شناسه‌ی محتوای واقعیِ همین فایل (yt:<id> از تطبیق اسپاتیفای، وگرنه sha1):
                    # انبار فقط وقتی پست قبلی رو دوباره استفاده می‌کنه که فایل واقعاً همون باشه
                    _marker = {} if is_adult_url(job.url) else _read_match_marker(file_path)
                    _content_id = None
                    if not is_adult_url(job.url):
                        _content_id = _marker.get("content_id") or (
                            (lambda h: f"sha1:{h}" if h else None)(_file_sha1(file_path)))
                    if not self_destruct_seconds and not is_adult_url(job.url):
                        if _marker.get("cacheable", True):
                            cache_hash = get_cache_hash(job.url, job.selected_quality or "best", actual_file_type.value)
                            await FileCacheCRUD.create(
                                session,
                                url_hash=cache_hash,
                                source_url=job.url,
                                quality=job.selected_quality or "best",
                                telegram_file_id=file_id,
                                file_type=actual_file_type,
                                file_name=job.file_name,
                                title=job.title,
                                artist=job.artist,
                                album=job.album,
                                duration=job.duration,
                                description=job.description,
                            )
                    
                    # آمار
                    await DownloadStatsCRUD.increment_today(
                        session,
                        successful=True,
                        size_mb=job.file_size_mb or 0,
                        site=job.detected_site
                    )
                    
                    logger.info(f"✅ فایل ارسال شد (job {job_id})")
                    if not is_adult_url(job.url) and _marker.get("cacheable", True):
                        # انبار با کپشن کامل؛ ۱۸+ و نسخه‌ی جایگزین/پیش‌نمایش هرگز
                        try:
                            # await (نه تسک پس‌زمینه): لوپ این thread بعد از جاب دیگه نمی‌چرخه
                            from worker.vault_jobs import mirror_media_now
                            await mirror_media_now(bot, message, await _vault_info(
                                session, job, content_id=_content_id))
                        except Exception as e:
                            logger.warning(f"آینه‌ی انبار برای job {job_id} شروع نشد: {e}")
                    await _delete_status_message(job)
                    try:
                        # تست خودکار (selftest با purge): هیچ فایلی تو چت ادمین نمونه
                        from bot import selftest as _st
                        if _st.should_purge(job_id):
                            for _mid in {message.message_id, *extra_message_ids}:
                                try:
                                    await bot.delete_message(job.chat_id, _mid)
                                except Exception:
                                    pass
                    except Exception:
                        pass
                    return file_id
            
            except _JobCancelled:
                # لغو قبل از ارسال واقعی — نه FAILED، نه پیام شکست
                logger.info(f"job {job_id} قبل از ارسال لغو شده بود، فایل ارسال نشد")
                return None
            except Exception as e:
                if message is not None:
                    # فایل به کاربر رسیده و خطا بعد از ارساله (ثبت DONE/کش/
                    # آمار/خودتخریب). قبلاً این‌جا FAILED + پیام شکست +
                    # دکمه‌ی تلاش‌دوباره می‌رفت و کاربر با retry فایل
                    # تکراری می‌گرفت. حالا: بهترین تلاش برای DONE (اگه
                    # لغو وسط آپلود رسیده باشه update رد می‌شه و CANCELLED
                    # می‌مونه) و هیچ پیام شکستی نمی‌ره.
                    logger.error(
                        f"خطا بعد از ارسال فایل job {job_id} "
                        f"(فایل رسیده، FAILED ثبت نمی‌شه): {e}",
                        exc_info=True,
                    )
                    try:
                        await session.rollback()
                        await DownloadJobCRUD.update_status(
                            session, job_id, DownloadStatus.DONE
                        )
                        await session.refresh(job)
                    except Exception as done_err:
                        logger.warning(
                            f"ثبت DONE بعد از ارسال job {job_id} ممکن نشد: {done_err}"
                        )
                    await _delete_status_message(job)
                    return None
                if await _job_is_cancelled(job_id):
                    logger.info(f"job {job_id} لغو شده بود، خطای ارسال نادیده گرفته شد: {e}")
                    return None
                logger.error(f"خطا در ارسال: {e}", exc_info=True)
                await DownloadJobCRUD.update_status(
                    session, job_id, DownloadStatus.FAILED,
                    error_msg=f"خطا در ارسال: {str(e)[:255]}"
                )
                await DownloadStatsCRUD.increment_today(session, successful=False, size_mb=job.file_size_mb or 0, site=job.detected_site)

                # اگه خطا مربوط به رد شدن از سقف حجم خودِ تلگراف باشه، پیام واضح‌تری بدیم
                err_text = str(e).lower()
                if "entity too large" in err_text or "too big" in err_text or "413" in err_text:
                    reason = (
                        f"📦 فایل (<b>{job.file_size_mb:.1f} مگابایت</b> بود، ولی) "
                        "بیشتر از سقفی هست که تلگرام برای ارسال بات‌ها اجازه می‌ده.\n"
                        "لطفاً کیفیت پایین‌تری رو امتحان کن."
                    )
                else:
                    reason = "فایل دانلود شد ولی توی ارسال به تلگرام خطا پیش اومد."
                await _notify_failure(job.chat_id, job_id, reason, message_id=job.message_id)
                await _delete_status_message(job)

            finally:
                # فایل چه با موفقیت ارسال بشه چه نشه، دیگه لازم نیست روی دیسک
                # سرور بمونه - همینجا پاکش می‌کنیم تا فضا پر نشه
                _remove_job_dir(job_id)

    return run_async(_send())


@celery_app.task(queue='default')
def delete_message_task(chat_id: int, message_id: int):
    """
    حذف یه پیام خاص با تأخیر (برای قابلیت «خودتخریب» فایل‌های حساس).
    یه تسک سبک و جدا از تسک اصلی دانلود/آپلوده، چون با apply_async(countdown=...)
    زمان‌بندی می‌شه و نباید ورکر اصلی رو برای چند دقیقه صرفاً منتظر نگه داره.
    """
    async def _delete():
        try:
            await bot.delete_message(chat_id, message_id)
        except Exception as e:
            logger.debug(f"حذف خودکار پیام {message_id} تو چت {chat_id} ممکن نشد (شاید قبلاً پاک شده): {e}")

    return run_async(_delete())


@celery_app.task(queue='default')
def delete_direct_link_task(token: str):
    """حذف فوری فایل/توکن لینک مستقیم (خودتخریب، adult 3) - برخلاف
    cleanup_direct_link که تا انقضا صبر می‌کنه/تمدید رو چک می‌کنه."""
    from utils.direct_links import delete_direct_link

    async def _clear_db():
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
            if job:
                await DownloadJobCRUD.clear_direct_link(session, job.id)

    try:
        run_async(_clear_db())
    except Exception as e:
        logger.warning(f"پاک‌کردن توکن لینک مستقیم از دیتابیس ناموفق بود: {e}")
    delete_direct_link(token)


@celery_app.task(queue='default')
def cleanup_direct_link(token: str):
    """پاک‌سازی خودکارِ یه لینک دانلود مستقیم بعد از انقضا (DIRECT_LINK_EXPIRE_SECONDS).

    قبل از پاک کردن واقعی، از دیتابیس چک می‌کنه که آیا کاربر دستی تمدیدش کرده
    (دکمه‌ی «تمدید لینک») - اگه زمان انقضای ذخیره‌شده هنوز نرسیده، به‌جای پاک
    کردن، خودش رو دوباره برای همون زمان باقی‌مونده زمان‌بندی می‌کنه. این‌جوری
    برای تمدید نیازی به لغو/ردیابی دستیِ تسک celery اصلی نیست."""
    from datetime import datetime
    from utils.direct_links import delete_direct_link

    async def _check_and_maybe_reschedule() -> bool:
        """True یعنی رزرو دوباره شد (پاک نکن)، False یعنی واقعاً منقضی شده."""
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
            if not job or not job.direct_link_expires_at:
                return False
            remaining = (job.direct_link_expires_at - datetime.utcnow()).total_seconds()
            if remaining > 5:
                cleanup_direct_link.apply_async(args=[token], countdown=int(remaining) + 5)
                return True
            await DownloadJobCRUD.clear_direct_link(session, job.id)
            return False

    rescheduled = run_async(_check_and_maybe_reschedule())
    if not rescheduled:
        delete_direct_link(token)


@celery_app.task(queue='default')
def poll_playlist_progress(playlist_job_id: int, playlist_batch_id: str, _tick: int = 0):
    """
    گزارش پیشرفت تجمیعی یه پلی‌لیست/آلبوم اسپاتیفای (X از N دانلود شد، Y ناموفق).

    چون معماری پروژه «یه job = یه فایل»ـه، هر ترک پلی‌لیست خودش یه job و یه
    پیام وضعیت جدا داره - بدون این تسک، هیچ‌جا خلاصه‌ی کل پلی‌لیست دیده
    نمی‌شد و کاربر باید دستی همه‌ی پیام‌ها رو می‌شمرد. این تسک هر ۸ ثانیه
    خودش رو با apply_async(countdown=...) دوباره زمان‌بندی می‌کنه (دقیقاً
    همون الگوی cleanup_direct_link) تا وقتی همه‌ی ترک‌ها به وضعیت نهایی
    (done/failed/cancelled) برسن، یا یه سقف ایمنی (۱۵ دقیقه) رد بشه - که
    جلوی حلقه‌ی ابدی رو می‌گیره اگه یه job به هر دلیلی گیر کنه و هیچ‌وقت
    finalize نشه.
    """
    _MAX_TICKS = 450  # ~60 دقیقه با فاصله‌ی ۸ ثانیه‌ای (پلی‌لیست‌های بزرگ)

    async def _update():
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_id(session, playlist_job_id)
            if not job or not job.status_message_id:
                return False  # job والد یا پیام وضعیتش دیگه وجود نداره، ادامه نده

            progress = await DownloadJobCRUD.get_playlist_progress(session, playlist_batch_id)
            total = progress["total"]
            done = progress["done"]
            failed = progress["failed"]
            cancelled = progress["cancelled"]
            finished = progress["finished"]

            if total == 0:
                return False

            # نوار پیشرفت بر اساس دانلودشده‌هاست، نه فقط ارسال‌شده‌ها؛
            # وگرنه تا شروع ارسال‌ها روی ۰٪ می‌موند و کاربر فکر می‌کرد
            # هیچی دانلود نشده.
            percent = ((progress["downloaded"] + failed + cancelled) / total) * 100
            is_complete = finished >= total or _tick >= _MAX_TICKS

            lines = [
                f"⬇️ دانلود شده: {progress['downloaded']} از {total}",
                f"📤 ارسال شده: {done}"
                + (f" | در صف ارسال: {progress['uploading']}" if progress["uploading"] else ""),
            ]
            if progress["downloading"] or progress["pending"]:
                lines.append(
                    f"⏳ در صف دانلود: {progress['pending']}"
                    + (f" | در حال دانلود: {progress['downloading']}" if progress["downloading"] else "")
                )
            if failed or cancelled:
                lines.append(
                    "❌ "
                    + " | ".join(
                        part
                        for part in (
                            f"ناموفق: {failed}" if failed else "",
                            f"لغو شده: {cancelled}" if cancelled else "",
                        )
                        if part
                    )
                )
            title = (
                "🎧 دانلود پلی‌لیست/آلبوم تموم شد"
                if is_complete
                else "🎧 در حال دانلود پلی‌لیست/آلبوم..."
            )
            text = f"{title}\n{_progress_bar(100 if finished >= total else percent)}\n" + "\n".join(lines)

            try:
                await bot.edit_message_text(
                    text, chat_id=job.chat_id, message_id=job.status_message_id,
                    parse_mode="HTML",
                    reply_markup=None if is_complete else InlineKeyboardMarkup(
                        inline_keyboard=[[
                            InlineKeyboardButton(
                                text="❌ لغو همه",
                                callback_data=f"cancel_dl:{playlist_job_id}",
                                style="danger",
                            )
                        ]]
                    ),
                )
            except Exception:
                pass  # متن فرقی نکرده یا پیام پاک شده - مهم نیست

            return not is_complete  # True یعنی باید دوباره زمان‌بندی بشه

    should_continue = run_async(_update())
    if should_continue:
        poll_playlist_progress.apply_async(
            args=[playlist_job_id, playlist_batch_id, _tick + 1], countdown=8
        )


INTERRUPTED_REASON = (
    "🔄 سرور وسط کار ری‌استارت شد (به‌روزرسانی یا کمبود منابع) و این دانلود نیمه‌کاره موند. "
    "دکمه‌ی «تلاش دوباره» رو بزن یا لینک رو دوباره بفرست."
)


async def recover_interrupted_jobs(max_age_hours: int = 24) -> int:
    """بعد از ری‌استارت پروسه‌ی بات در LITE_MODE (دانلودها داخل همین پروسه‌ان) هیچ جابی
    نمی‌تونه واقعاً در حال اجرا باشه؛ جاب‌های DETECTING/DOWNLOADING/UPLOADING (که با
    اسنپ‌شات دیتابیس برگشتن) نیمه‌کاره‌ان: FAILED + پیام وضعیت گیرکرده پاک + پیام فارسی
    با «تلاش دوباره» به کاربر. محتوای ۱۸+ تو پیام نمیاد (فقط متن عمومی)."""
    from datetime import datetime, timedelta
    from sqlalchemy import select
    from db.models import DownloadJob

    cutoff = datetime.utcnow() - timedelta(hours=max_age_hours)
    async with async_session_maker() as session:
        res = await session.execute(
            select(DownloadJob).where(
                DownloadJob.status.in_(
                    (DownloadStatus.DETECTING, DownloadStatus.DOWNLOADING, DownloadStatus.UPLOADING)
                ),
                DownloadJob.created_at >= cutoff,
            )
        )
        jobs = list(res.scalars().all())
    n = 0
    for job in jobs:
        try:
            async with async_session_maker() as session:
                ok = await DownloadJobCRUD.update_status(
                    session, job.id, DownloadStatus.FAILED, error_msg="interrupted: server restarted"
                )
            if not ok:
                continue
            n += 1
            try:
                # پیام وضعیت (نوار پیشرفت گیرکرده) - خود _delete_status_message چک لغو رو داره
                if job.status_message_id:
                    await bot.delete_message(job.chat_id, job.status_message_id)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"حذف پیام وضعیت گیرکرده‌ی job {job.id}: {type(e).__name__}")
            await _notify_failure(job.chat_id, job.id, INTERRUPTED_REASON, message_id=job.message_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"بازیابی job {job.id} بعد از ری‌استارت ناموفق: {type(e).__name__}")
    if n:
        logger.info(f"{n} جاب نیمه‌کاره بعد از ری‌استارت FAILED شد و به کاربر خبر داده شد")
    return n


async def _fail_stale_jobs_async(older_than_minutes: int = 180) -> int:
    async with async_session_maker() as session:
        return await DownloadJobCRUD.fail_stale_jobs(session, older_than_minutes=older_than_minutes)


async def _direct_link_expiries(tokens: list) -> dict:
    """{token: direct_link_expires_at} از دیتابیس برای توکن‌های داده‌شده؛
    پاک‌ساز ساعتی باهاش لینک تمدیدشده رو از یتیم تشخیص می‌ده."""
    from sqlalchemy import select

    from db.models import DownloadJob

    if not tokens:
        return {}
    async with async_session_maker() as session:
        rows = await session.execute(
            select(DownloadJob.direct_link_token, DownloadJob.direct_link_expires_at).where(
                DownloadJob.direct_link_token.in_(tokens)
            )
        )
        return {token: expires for token, expires in rows.all() if token}


@celery_app.task(queue='default')
def cleanup_temp_files():
    """پاک‌سازی فایل‌های مؤقت قدیم"""
    logger.info("شروع پاک‌سازی فایل‌های مؤقت...")

    import shutil
    from datetime import datetime, timedelta

    # جاب‌های زامبی: فقط جاب‌هایی که واقعاً وسط پردازش گیر کردن (دانلود
    # شروع‌شده‌ی بیش از ۳ ساعت، یا آپلود بیش از ۲۴ ساعت) FAILED می‌شن —
    # جاب‌های تو صف (PENDING/منتظر شروع) هرگز، چون ترک‌های پلی‌لیست
    # بزرگ قانوناً ساعت‌ها تو صف می‌مونن. جزئیات تو fail_stale_jobs.
    try:
        stale_count = run_async(_fail_stale_jobs_async())
        if stale_count:
            logger.info(f"{stale_count} جاب زامبی/گیرکرده FAILED شد")
    except Exception as e:
        logger.error(f"خطا در پاک‌سازی جاب‌های زامبی: {e}")

    temp_dir = Path(settings.TEMP_DIR)
    # نبودن TEMP_DIR نباید پاک‌سازی لینک‌های مستقیم رو هم رد کنه
    # حذف پوشه‌هایی که بیش از 24 ساعت قدیمی‌تر هستند
    cutoff_time = datetime.now() - timedelta(hours=24)

    for folder in temp_dir.iterdir() if temp_dir.exists() else []:
        if folder.is_dir():
            mtime = datetime.fromtimestamp(folder.stat().st_mtime)
            if mtime < cutoff_time:
                try:
                    from utils.adult_privacy import remove_job_dir_path
                    remove_job_dir_path(folder)
                    logger.info(f"حذف شد: {folder.name}")
                except Exception as e:
                    logger.error(f"خطا در حذف {folder.name}: {e}")

    # سیف‌نت برای لینک‌های دانلود مستقیم: پاک‌سازی هر لینک معمولاً با یه Celery
    # task زمان‌بندی‌شده (apply_async countdown=DIRECT_LINK_EXPIRE_SECONDS) انجام
    # می‌شه، اما اگه Redis ری‌استارت بشه یا اون تسک قبل از موعدش گم بشه، فایل
    # رو دیسک می‌مونه برای همیشه. اینجا هر پوشه‌ی توکن‌دار قدیمی‌تر از انقضا
    # (+ یه حاشیه‌ی امن) رو مستقل از اون تسک، به‌صورت دستی پاک می‌کنیم —
    # ولی فقط وقتی انقضای دیتابیسش (direct_link_expires_at) هم گذشته باشه:
    # لینک تمدیدشده سن پوشه‌ش قدیمیه ولی هنوز معتبره و نباید 404 بشه.
    # DIRECT_LINK_ENABLED ملاک نیست چون فایل‌های وب هم زیر همین پوشه‌ان.
    if settings.DIRECT_LINK_DIR and settings.DIRECT_LINK_EXPIRE_SECONDS > 0:
        direct_link_dir = Path(settings.DIRECT_LINK_DIR)
        if direct_link_dir.exists():
            from utils.logger import mask_token

            expire_cutoff = datetime.now() - timedelta(seconds=settings.DIRECT_LINK_EXPIRE_SECONDS + 600)
            candidates = []
            for folder in direct_link_dir.iterdir():
                # پوشه‌های مخفی (کش وب .webcache) مال پاک‌ساز خود وب‌ان
                if not folder.is_dir() or folder.name.startswith("."):
                    continue
                try:
                    if datetime.fromtimestamp(folder.stat().st_mtime) < expire_cutoff:
                        candidates.append(folder)
                except Exception as e:
                    logger.error(f"خطا در پاک‌سازی لینک مستقیم {mask_token(folder.name)}: {e}")
            expiries = None
            if candidates:
                try:
                    expiries = run_async(_direct_link_expiries([f.name for f in candidates]))
                except Exception as e:
                    # بدون انقضای دیتابیس نمی‌شه تمدیدشده رو از یتیم تشخیص داد؛
                    # این دور هیچ لینکی پاک نمی‌شه (سیف‌نته، عجله‌ای نیست).
                    logger.warning(f"چک انقضای لینک‌های مستقیم ناموفق بود، پاک‌سازی رد شد: {e}")
            if expiries is not None:
                now_utc = datetime.utcnow()
                for folder in candidates:
                    expires_at = expiries.get(folder.name)
                    if expires_at is not None and expires_at > now_utc:
                        continue  # تمدید شده؛ هنوز معتبره
                    try:
                        shutil.rmtree(folder)
                        logger.info(f"لینک مستقیم یتیم/جاماندە پاک شد: {mask_token(folder.name)}")
                    except Exception as e:
                        logger.error(f"خطا در پاک‌سازی لینک مستقیم {mask_token(folder.name)}: {e}")

    # Local Bot API Server هر فایل آپلودی/دانلودی رو زیر
    # BOT_API_LOCAL_FILES_DIR/<token>/(videos|documents|photos|...)‌ برای
    # همیشه نگه می‌داره و خودش هیچ‌وقت پاکش نمی‌کنه. اگه پاکش نکنیم، دقیقاً
    # همون فایلی که تو TEMP_DIR/DIRECT_LINK_DIR داریم، اینجا هم یه کپی داره
    # و دیسک رو دوبرابر سریع‌تر پر می‌کنه. فایل‌های قدیمی‌تر از
    # BOT_API_LOCAL_FILES_MAX_AGE_HOURS رو پاک می‌کنیم (فقط فایل، نه خود
    # پوشه‌ها، چون خود سرور به ساختار پوشه‌ها نیاز داره).
    if settings.USE_LOCAL_BOT_API_SERVER and settings.BOT_API_LOCAL_FILES_DIR:
        bot_api_dir = Path(settings.BOT_API_LOCAL_FILES_DIR)
        if bot_api_dir.exists():
            from utils.local_bot_api import iter_deletable_media_files

            bot_api_cutoff = datetime.now() - timedelta(hours=settings.BOT_API_LOCAL_FILES_MAX_AGE_HOURS)
            # قبلاً rglob("*") روی کل پوشه بود و دیتابیس‌های داخلی خودِ سرور
            # (td.binlog/tqueue.binlog که بیش از ۲ ساعت دست نخورده بودن) رو هم
            # پاک می‌کرد و Local Bot API Server رو خراب می‌کرد؛ حالا فقط
            # فایل‌های رسانه‌ای داخل زیرپوشه‌های هر بات.
            for file_path in list(iter_deletable_media_files(bot_api_dir)):
                if file_path.is_file():
                    try:
                        mtime = datetime.fromtimestamp(file_path.stat().st_mtime)
                        if mtime < bot_api_cutoff:
                            file_path.unlink()
                            logger.info(f"فایل کشِ Local Bot API پاک شد: {file_path}")
                    except Exception as e:
                        logger.error(f"خطا در پاک‌سازی فایل کش Local Bot API {file_path}: {e}")


async def _active_job_ids() -> list[int]:
    from sqlalchemy import select
    from db.models import DownloadJob

    active = (DownloadStatus.PENDING, DownloadStatus.DETECTING, DownloadStatus.DOWNLOADING, DownloadStatus.UPLOADING)
    async with async_session_maker() as session:
        rows = await session.execute(select(DownloadJob.id).where(DownloadJob.status.in_(active)))
        return [r[0] for r in rows.all()]


@celery_app.task(queue='default')
def sweep_orphan_temp_files():
    """جاروی دوره‌ای (هر ۱۵ دقیقه، beat): فایل/پوشه‌های TEMP_DIR که بیشتر از
    TEMP_ORPHAN_MAX_AGE_MINUTES دست نخوردن و مال هیچ job فعالی نیستن - مثلاً
    باقی‌مونده‌ی ورکری که وسط دانلود کرش کرد. (cleanup_temp_files ساعتی فقط
    پوشه‌های بالای ۲۴ ساعت رو پاک می‌کنه.)"""
    temp_dir = Path(settings.TEMP_DIR)
    if not temp_dir.exists():
        return 0
    try:
        active = run_async(_active_job_ids())
    except Exception as e:
        # بدون لیست jobهای فعال ریسک پاک کردن دانلود در جریان هست - این دور رد می‌شه
        logger.warning(f"جاروی فایل‌های یتیم: گرفتن jobهای فعال ناموفق بود، رد شد: {e}")
        return 0
    stale = find_orphan_entries(
        temp_dir, max_age=settings.TEMP_ORPHAN_MAX_AGE_MINUTES * 60, active_job_ids=active,
    )
    removed, freed = remove_entries(stale)
    if removed:
        logger.info(f"جاروی فایل‌های یتیم: {removed} مورد ({human_size(freed)}) پاک شد")
    return removed


def _disk_usage_percent_for(paths: list[str]) -> Optional[float]:
    """بیشترین درصدِ پر بودن دیسکِ میزبانِ مسیرهای داده‌شده (فقط مسیرهای
    قابل‌اندازه‌گیری). None یعنی هیچ مسیری قابل اندازه‌گیری نبود."""
    percents = []
    for raw in paths:
        if not raw:
            continue
        try:
            p = Path(raw)
            p.mkdir(parents=True, exist_ok=True)
            total, used, _free = shutil.disk_usage(p)
            if total > 0:
                percents.append(used / total * 100)
        except Exception as e:
            logger.debug(f"اندازه‌گیری فضای دیسک برای {raw} ناموفق بود: {e}")
    return max(percents) if percents else None


@celery_app.task(queue='default')
def check_disk_space():
    """نگهبان فضای دیسک - هر ۱۵ دقیقه (beat).

    این پروژه دو بار واقعاً به‌خاطر «دیسک پر شد» از کار افتاد (کامنت‌های
    _download_with_progress و cleanup_temp_files رو ببین)؛ پاک‌سازی‌های خودکار
    علت‌ها رو کم کردن، ولی هیچ‌چیز «پیش از فاجعه» خبر نمی‌داد. این تسک:
      - بالای DISK_WARN_PERCENT (پیش‌فرض ۸۵٪): یه‌بار به ادمین‌ها هشدار می‌ده
      - بالای DISK_CRITICAL_PERCENT (پیش‌فرض ۹۵٪): state رو critical می‌کنه -
        بات (bot/main.py) بر اساس همین state، دانلودهای جدید رو موقتاً می‌بنده
      - زیر DISK_RESUME_PERCENT (پیش‌فرض ۸۰٪): برگشت به عادی + پیام
    فقط روی *تغییر* state پیام می‌ده (هیسترزیس + بدون اسپم)."""
    async def _run():
        paths = [settings.TEMP_DIR]
        if settings.DIRECT_LINK_ENABLED and settings.DIRECT_LINK_DIR:
            paths.append(settings.DIRECT_LINK_DIR)
        if settings.USE_LOCAL_BOT_API_SERVER and settings.BOT_API_LOCAL_FILES_DIR:
            paths.append(settings.BOT_API_LOCAL_FILES_DIR)

        worst = _disk_usage_percent_for(paths)
        if worst is None:
            logger.warning("نگهبان دیسک: هیچ مسیری برای اندازه‌گیری فضای دیسک در دسترس نبود")
            return

        async with async_session_maker() as session:
            prev = await BotConfigCRUD.get(session, "disk_space_state") or "ok"

            if worst >= settings.DISK_CRITICAL_PERCENT:
                new_state, msg = "critical", None
            elif worst >= settings.DISK_WARN_PERCENT:
                new_state, msg = "warn", None
            elif worst <= settings.DISK_RESUME_PERCENT:
                new_state, msg = "ok", None
            else:
                # بین آستانه‌ی برگشت و آستانه‌ی هشدار - state فعلی بمونه، پیامی هم نرو
                return

            if new_state == prev:
                return
            await BotConfigCRUD.set(session, "disk_space_state", new_state)

        if new_state == "critical":
            msg = (
                f"🚨 دیسک سرور به {worst:.0f}% پریده! دانلودهای جدید موقتاً بسته شد.\n"
                "پاک‌سازی کن (فایل‌های Local Bot API / direct_links / TEMP_DIR) یا فضا اضافه کن."
            )
        elif new_state == "warn":
            msg = f"⚠️ فضای دیسک سرور به {worst:.0f}% رسیده - بهتره قبل از پر شدن پاک‌سازی کنی."
        elif new_state == "ok":
            msg = f"✅ فضای دیسک سرور به حالت عادی برگشت ({worst:.0f}%). دانلودها دوباره بازه."

        logger.warning(f"نگهبان دیسک: state={new_state} (پرترین دیسک: {worst:.1f}%)")
        for admin_id in settings.ADMIN_IDS:
            try:
                await bot.send_message(admin_id, msg)
            except Exception as e:
                logger.warning(f"ارسال هشدار دیسک به ادمین {admin_id} ناموفق بود: {e}")

    run_async(_run())


@celery_app.task(queue='default')
def cleanup_old_jobs():
    """حذف خودکار تاریخچه‌ی قدیمی (روزانه، beat).

    جدول download_jobs با هر پیام لینک INSERT و چند SELECT می‌خوره؛ بدون
    پاک‌سازی، بعد از چند صد هزار رکورد SQLite به‌مرور کند می‌شه. نگه‌داری با
    JOB_RETENTION_DAYS کنترل می‌شه (پیش‌فرض ۹۰ روز؛ ۰ = غیرفعال). آمار روزانه
    و کش فایل‌ها دست‌نخورده می‌مونن."""
    if settings.JOB_RETENTION_DAYS <= 0:
        return

    async def _run():
        async with async_session_maker() as session:
            deleted = await DownloadJobCRUD.archive_old_jobs(
                session, older_than_days=settings.JOB_RETENTION_DAYS
            )
        if deleted:
            logger.info(
                f"{deleted} job قدیمی‌تر از {settings.JOB_RETENTION_DAYS} روز حذف شد "
                f"(نگه‌داری تاریخچه)"
            )

    run_async(_run())


@celery_app.task(queue='default')
def daily_error_digest():
    """گزارش روزانه‌ی خطاهای سرور برای ادمین‌ها (beat، هر روز ۹:۰۰ UTC).

    فایل errors_دیروز.log (که loguru با سطح ERROR پر می‌کنه) رو می‌خونه،
    خطاها رو بر اساس «ماژول:خط + شروع پیام» گروه‌بندی می‌کنه و ۵ الگوی
    پربسامد رو با شمارش می‌فرسته.

    - روزِ بی‌خطا پیامی نمی‌فرسته (بدون اسپم) - یعنی سکوت = همه‌چیز سالمه
    - تو حالت Docker، پوشه‌ی logs بین bot و worker مشترکه (ولوم logs_data)
      تا خطاهای بات هم دیده بشن"""
    from collections import Counter

    yesterday = (datetime.utcnow().date() - timedelta(days=1)).isoformat()
    log_path = Path("logs") / f"errors_{yesterday}.log"
    if not log_path.exists():
        return

    groups: Counter = Counter()
    total = 0
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                # فرمت loguru: time | LEVEL | name:line | message
                # خطوط ادامه‌ی backtrace شکل استاندارد ندارن و رد می‌شن
                parts = [p.strip() for p in line.split("|", 3)]
                if len(parts) != 4 or parts[1] not in ("ERROR", "CRITICAL"):
                    continue
                total += 1
                key = f"{parts[2]} — {parts[3][:100]}".replace("\n", " ")
                groups[key] += 1
    except Exception as e:
        logger.warning(f"خوندن فایل خطاهای دیروز ({log_path}) ناموفق بود: {e}")
        return

    if total == 0:
        return

    lines = [
        f"🛠 <b>گزارش خطاهای {yesterday}</b>",
        f"مجموع: <b>{total}</b> خطا",
        "",
    ]
    for key, count in groups.most_common(5):
        lines.append(f"• {count}× <code>{html.escape(key)}</code>")
    if len(groups) > 5:
        lines.append(f"… و {len(groups) - 5} الگوی دیگر")
    digest_text = "\n".join(lines)

    async def _send():
        for admin_id in settings.ADMIN_IDS:
            try:
                await bot.send_message(admin_id, digest_text)
            except Exception as e:
                logger.warning(f"ارسال گزارش خطای روزانه به ادمین {admin_id} ناموفق بود: {e}")

    run_async(_send())


@celery_app.task(queue='default')
def update_ytdlp():
    """
    آپدیت خودکار ابزارهای دانلود روی خودِ سرور (بدون Docker).
    چون این پروژه با systemd/run.py مستقیم رو سرور اجرا می‌شه (نه ایمیج Docker
    که هر بار از نو build بشه)، نسخه‌ی این ابزارهای پین‌شده تو requirements.txt
    با گذشت زمان قدیمی می‌مونن و همون خطاهای آشنای «login required» / 403 برای
    ساندکلود، اینستاگرام، اسپاتیفای و غیره برمی‌گرده - چون این پلتفرم‌ها مدام
    ساختار سایتشون رو عوض می‌کنن و این ابزارها باید مدام دنبالشون آپدیت بشن.

    - yt-dlp: اصلی‌ترین موتور دانلود، برای همه‌ی سایت‌ها از جمله دانلود صدا
      از یوتیوب برای اسپاتیفای (متادیتای اسپاتیفای از تگ‌های meta خودِ صفحه
      گرفته می‌شه، نه از این ابزار).
    - curl_cffi: برای گرفتن HTML صفحه‌ی اسپاتیفای با TLS fingerprint مرورگر
      واقعی - چون اسپاتیفای/Akamai مدام مکانیزم ضد-بات‌شون رو تغییر می‌دن.

    با تنظیم AUTO_UPDATE_YTDLP=false در .env قابل خاموش‌کردنه - اگه می‌خواید
    نسخه‌ها کاملاً پین بمونن (آپگرید وسط اجرا ممکنه رفتار دانلود رو عوض کنه).

    ffmpeg رو عمداً اینجا آپدیت نمی‌کنیم: رو لینوکس معمولاً از پکیج‌منیجر
    سیستم (apt/dnf) نصب می‌شه، نه pip، و آپدیت خودکارش از داخل یه تسک
    Celery بدون sudo عملاً ممکن نیست؛ نسخه‌ش رو فقط برای دیدِ ادمین لاگ
    می‌کنیم تا اگه خیلی قدیمی بود، دستی آپدیتش کنه.

    این تسک با همون venv/pythonی که خود ربات باهاش اجرا می‌شه (sys.executable)
    آپدیتشون می‌کنه، بدون نیاز به دخالت دستی. ادمین‌ها فقط وقتی نسخه‌ی
    yt-dlp واقعاً عوض شده باشه مطلع می‌شن (نه هر ۶ ساعت که هیچ تغییری نبوده)،
    تا اسپم نشن.
    """
    import subprocess as sp

    if not settings.AUTO_UPDATE_YTDLP:
        logger.info("AUTO_UPDATE_YTDLP خاموش است - آپدیت خودکار ابزارها رد شد")
        return

    def _pip_upgrade(package: str) -> tuple[bool, str]:
        try:
            result = sp.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", "--no-input", package],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode == 0:
                return True, result.stdout[-500:]
            return False, result.stderr[-500:]
        except Exception as e:
            return False, str(e)

    def _ytdlp_version() -> Optional[str]:
        try:
            result = sp.run(
                [sys.executable, "-m", "yt_dlp", "--version"],
                capture_output=True, text=True, timeout=30,
            )
            return result.stdout.strip() if result.returncode == 0 else None
        except Exception:
            return None

    logger.info("شروع آپدیت خودکار ابزارهای دانلود (yt-dlp, curl_cffi)...")

    old_version = _ytdlp_version()
    ok, output = _pip_upgrade("yt-dlp")
    if ok:
        logger.info(f"آپدیت yt-dlp موفق:\n{output}")
    else:
        logger.warning(f"آپدیت yt-dlp ناموفق:\n{output}")
    new_version = _ytdlp_version()

    ok_sp, output_sp = _pip_upgrade("curl_cffi")
    if ok_sp:
        logger.info(f"آپدیت curl_cffi موفق:\n{output_sp}")
    else:
        logger.warning(f"آپدیت curl_cffi ناموفق:\n{output_sp}")

    # لاگ نسخه‌ی ffmpeg برای دید ادمین (بدون تلاش برای آپدیت خودکارش)
    try:
        ffmpeg_result = sp.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=10)
        ffmpeg_first_line = (ffmpeg_result.stdout or "").splitlines()[0] if ffmpeg_result.stdout else "نامشخص"
        logger.info(f"نسخه‌ی فعلی ffmpeg: {ffmpeg_first_line}")
    except Exception as e:
        logger.warning(f"چک نسخه‌ی ffmpeg ناموفق بود: {e}")

    if old_version and new_version and old_version != new_version:
        logger.info(f"yt-dlp از نسخه‌ی {old_version} به {new_version} آپدیت شد")

        async def _notify():
            for admin_id in settings.ADMIN_IDS:
                try:
                    await bot.send_message(
                        admin_id,
                        f"🔄 yt-dlp خودکار آپدیت شد: {old_version} ← {new_version}",
                    )
                except Exception as e:
                    logger.warning(f"اطلاع‌رسانی آپدیت yt-dlp به ادمین {admin_id} ناموفق بود: {e}")

        run_async(_notify())


@celery_app.task(queue='default')
def check_instagram_cookie():
    """
    چک فعال سلامت کوکی اینستاگرام (نه فقط سن فایل - چون یه کوکی ۲روزه هم
    مرده دیده شده). این تسک هر چند ساعت یه‌بار واقعاً با اینستاگرام تست
    می‌کنه و فقط وقتی وضعیت از سالم به خراب (یا برعکس) عوض بشه به ادمین‌ها
    پیام می‌ده - نه هر بار - تا اسپم نشه.
    """
    if not settings.INSTAGRAM_COOKIE_FILE:
        return

    from utils.instagram_downloader import check_cookie_health

    async def _check():
        from utils.ig_pool import pool_files as _ig_pool_files

        _pool = _ig_pool_files()
        if _pool:
            healthy, detail = await check_cookie_health(_pool[0])
        else:
            healthy, detail = False, "هیچ فایل کوکی اینستاگرام با sessionid نیست"
        async with async_session_maker() as session:
            was_broken = await BotConfigCRUD.get_bool(session, "instagram_cookie_broken", False)
            if not healthy and not was_broken:
                logger.warning(f"کوکی اینستاگرام خراب شد: {detail}")
                await BotConfigCRUD.set(session, "instagram_cookie_broken", "true")
                for admin_id in settings.ADMIN_IDS:
                    try:
                        await bot.send_message(
                            admin_id,
                            f"🍪 کوکی اینستاگرام از کار افتاد: {detail}\n"
                            "لطفاً از یه مرورگر لاگین‌شده export کن و رو سرور جایگزین کن."
                        )
                    except Exception as e:
                        logger.warning(f"ارسال هشدار کوکی اینستاگرام به ادمین {admin_id} ناموفق بود: {e}")
            elif healthy and was_broken:
                logger.info("کوکی اینستاگرام دوباره سالم شد")
                await BotConfigCRUD.set(session, "instagram_cookie_broken", "false")
                for admin_id in settings.ADMIN_IDS:
                    try:
                        await bot.send_message(admin_id, "✅ کوکی اینستاگرام دوباره سالم شد.")
                    except Exception as e:
                        logger.warning(f"ارسال پیام سلامت کوکی اینستاگرام به ادمین {admin_id} ناموفق بود: {e}")

    run_async(_check())
