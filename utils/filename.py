"""
پاک‌سازی اسم فایل - سه سناریوی متمایز که قبلاً پراکنده تو سه فایل بودن:

۱. sanitize_ascii_filename  - اسمِ دلخواهِ کاربر برای لینک مستقیم
   (فقط ASCII مجاز؛ فارسی/عربی/کاراکتر خاص → None)
۲. sanitize_remote_filename - اسمی که سرورِ مقصد از Content-Disposition/URL
   می‌فرسته (باید path traversal مثل ../../ و NUL رو خنثی کنه - وگرنه
   ورکرِ root دار فایل خارج از پوشه‌ی temp می‌نویسه)
۳. safe_upload_filename     - اسم فایلی که کاربر خودش به بات آپلود کرده
   (هر چیز غیرمجاز → underscore، سقف ۱۵۰ کاراکتر)

خالص و بدون وابستگی - مستقیم تست‌پذیر (tests/test_filename.py).
"""
import re
from typing import Optional

# فقط حروف/عدد انگلیسی، نقطه، خط‌تیره، زیرخط و فاصله مجازن
_ASCII_CLEAN_RE = re.compile(r'[^A-Za-z0-9._\- ]')
# برای اسم آپلودی کاربر: غیرمجازها حذف نمی‌شن، به underscore تبدیل می‌شن
_UPLOAD_UNSAFE_RE = re.compile(r'[^A-Za-z0-9._\- ]')


def sanitize_ascii_filename(raw: str) -> Optional[str]:
    """
    اسم دلخواهی که کاربر برای لینک مستقیم فرستاده رو پاک‌سازی می‌کنه: فقط
    حروف/عدد انگلیسی، فاصله، نقطه، خط‌تیره و زیرخط مجازن (بدون فارسی/عربی و
    بدون کاراکتر خاص که تو URL یا مسیر فایل مشکل‌ساز بشه).

    اگه بعد از پاک‌سازی چیزی قابل‌استفاده نمونه (مثلاً کاربر فقط فارسی
    فرستاده بود)، None برمی‌گردونه.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    cleaned = _ASCII_CLEAN_RE.sub("", raw).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = cleaned.strip("._-")
    if not cleaned:
        return None
    return cleaned[:100]


def sanitize_remote_filename(name: str) -> str:
    """
    اسم فایلِ رسیده از Content-Disposition/URL رو به یه اسم امنِ محلی تبدیل
    می‌کنه. بدون این، یه سرور مخرب می‌تونه filename="../../etc/cron.d/evil"
    بفرسته و فایل خارج از پوشه‌ی temp نوشته بشه (path traversal).
    تهی برمی‌گرده اگه چیزی باقی نمونه (caller فال‌بک می‌ذاره).
    """
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = name.split("?")[0].split("#")[0].replace("\x00", "").strip()
    name = name.lstrip(".")  # ".." و "." و فایل‌های مخفی رو هم خنثی می‌کنه
    # برش بایتی با حفظ پسوند (نه [:200] کاراکتری که «.mp4» رو می‌برید)
    return truncate_filename(name, 200) if name else name


def safe_upload_filename(raw: str) -> str:
    """
    اسم فایل آپلودیِ کاربر: هر کاراکتر غیرمجاز → underscore، سقف ۱۵۰
    کاراکتر. تهی برمی‌گرده اگه چیزی نموند (caller اسم پیش‌فرض می‌ذاره).
    """
    return _UPLOAD_UNSAFE_RE.sub("_", (raw or "").strip())[:150]


def content_disposition(disposition: str, filename: str) -> str:
    """
    هدر Content-Disposition امن برای هر اسم فایلی (RFC 6266 / RFC 5987).

    قبلاً اسم مستقیم داخل filename="..." گذاشته می‌شد: «"» یا CR/LF تو اسم
    هدر رو می‌شکست، و اسم فارسی (غیر latin-1) موقع encode هدر تو Starlette
    خطای 500 می‌داد. حالا یه نسخه‌ی ASCII امن تو filename و اسم کامل UTF-8
    تو filename* گذاشته می‌شه.
    """
    from urllib.parse import quote

    name = (filename or "").replace("\r", "").replace("\n", "")
    ascii_fallback = "".join(
        c if (c.isascii() and c.isprintable() and c not in '"\\;') else "_" for c in name
    ).strip() or "download"
    header = f'{disposition}; filename="{ascii_fallback}"'
    if ascii_fallback != name:
        header += f"; filename*=UTF-8''{quote(name, safe='')}"
    return header


# ---------------------------------------------------------------------------
# اسم‌های یونیکد (فارسی) + دیکد URL + حفظ پسوند
# ---------------------------------------------------------------------------
# کاراکترهایی که تو مسیر فایل (لینوکس/ویندوز) یا هدرها مشکل‌سازن. بقیه (حروف فارسی،
# عربی، ایموجی و ...) مجازن.
_PATH_UNSAFE_RE = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')
_PCT_RE = re.compile(r"%[0-9A-Fa-f]{2}")
# پسوند «واقعی»: نقطه + ۱ تا ۵ حرف/عدد ASCII (نه «.%D8» یا «.1080p_سایت»)
_REAL_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,5}$")
_CT_EXT = {
    "video/mp4": ".mp4",
    "video/x-matroska": ".mkv",
    "video/matroska": ".mkv",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/mp2t": ".ts",
    "video/3gpp": ".3gp",
    "video/x-flv": ".flv",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/vnd.android.package-archive": ".apk",
}


def decode_name(name: Optional[str]) -> str:
    """
    اسم/عنوانِ URL-encode شده (مثل «138237_1080p+%D8%B3%D8%A7...») رو به متن
    خوانا برمی‌گردونه. فقط وقتی %XX داره دیکد می‌کنه (اون موقع «+» هم یعنی فاصله)؛
    اسم معمولی مثل «C++ notes.pdf» دست‌نخورده می‌مونه.
    """
    from urllib.parse import unquote, unquote_plus

    s = (name or "").strip()
    if not s or not _PCT_RE.search(s):
        return s
    try:
        # یه بار و اگه هنوز encode بود (دوبار encode شده) یه بار دیگه
        for _ in range(2):
            if not _PCT_RE.search(s):
                break
            s = unquote_plus(s) if "+" in s and " " not in s else unquote(s)
    except Exception:
        return (name or "").strip()
    return s.strip()


def has_real_extension(name: str) -> bool:
    return bool(_REAL_EXT_RE.search(name or ""))


def ext_for_content_type(content_type: Optional[str]) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in _CT_EXT:
        return _CT_EXT[ct]
    if ct and ct not in ("application/octet-stream", "binary/octet-stream"):
        import mimetypes

        guess = mimetypes.guess_extension(ct) or ""
        if guess and _REAL_EXT_RE.fullmatch(guess):
            return guess
    return ""


def ensure_extension(name: str, content_type: Optional[str] = None, fallback_ext: str = "") -> str:
    """اگه اسم پسوند واقعی نداره، از روی Content-Type (یا fallback_ext) بهش اضافه می‌کنه."""
    name = name or ""
    if has_real_extension(name):
        return name
    ext = ext_for_content_type(content_type) or fallback_ext or ""
    if ext and not ext.startswith("."):
        ext = "." + ext
    return f"{name}{ext}"


def truncate_filename(name: str, max_bytes: int = 200) -> str:
    """
    اسم رو به حداکثر max_bytes بایت UTF-8 کوتاه می‌کنه ولی پسوند رو نگه می‌داره.
    (قبلاً [:200] کاراکتری بود: اسمِ URL-encode شده‌ی فارسی بیش از ۲۰۰ کاراکتر
    می‌شد و «.mp4» از تهش بریده می‌شد → تلگرام ویدیو رو سند می‌دید.)
    """
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    m = _REAL_EXT_RE.search(name)
    ext = m.group(0) if m else ""
    stem = name[: len(name) - len(ext)] if ext else name
    budget = max_bytes - len(ext.encode("utf-8"))
    out = stem.encode("utf-8")[:max(budget, 1)].decode("utf-8", errors="ignore").rstrip(" ._-")
    return (out or "file") + ext


def safe_local_filename(name: Optional[str], max_bytes: int = 200) -> str:
    """
    اسم امن روی دیسک که حروف فارسی/یونیکد رو نگه می‌داره: دیکد URL، حذف مسیر
    (path traversal)، جایگزینی فقط کاراکترهای مسیر-ناامن با «_»، و برش بایتی با
    حفظ پسوند. تهی برمی‌گرده اگه چیزی نموند.
    """
    s = decode_name(name).replace("\\", "/").split("/")[-1]
    s = s.replace("\x00", "")
    s = _PATH_UNSAFE_RE.sub("_", s)
    s = re.sub(r"\s+", " ", s).strip().lstrip(".").strip()
    if not s:
        return ""
    return truncate_filename(s, max_bytes)


def sanitize_unicode_filename(raw: Optional[str], max_chars: int = 100) -> Optional[str]:
    """
    اسم دلخواه کاربر (پرامپت «تغییر نام»): فارسی/یونیکد مجازه؛ فقط کاراکترهای
    مسیر-ناامن (/ \\ : * ? " < > | و کنترلی) حذف می‌شن. None اگه چیزی نموند.
    """
    s = (raw or "").strip()
    if not s:
        return None
    s = _PATH_UNSAFE_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip().strip(".").strip()
    if not s:
        return None
    s = s[:max_chars].strip()
    return s or None


def apply_custom_name(custom: str, real_ext: str) -> str:
    """اسم دلخواه + پسوند واقعیِ فایل (اگه کاربر خودش همون پسوند رو ننوشته باشه)."""
    custom = (custom or "").strip()
    if real_ext and not real_ext.startswith("."):
        real_ext = "." + real_ext
    if not real_ext or custom.lower().endswith(real_ext.lower()):
        return custom
    return f"{custom}{real_ext}"

_MEDIA_EXT_RE = re.compile(r"\.(mkv|mp4|avi|mov|webm|m4v|ts|mka|mp3|m4a|flac|wav|zip|rar|7z|pdf|apk)$", re.I)
_SE_RE = re.compile(r"\bS(\d{1,2})[ ._-]?E(\d{1,3})\b", re.I)
_QUAL_RE = re.compile(r"\b(2160p|1440p|1080p|720p|576p|480p|360p|4K)\b", re.I)
_JUNK_RE = re.compile(r"\b(10bit|8bit|x264|x265|h264|h265|hevc|avc|aac\d?(\.\d)?|ac3|dts|ddp?\d?(\.\d)?|bluray|blu-ray|web-?dl|webrip|hdrip|brrip|dvdrip|hdtv|hardsub|softsub|dubbed|farsi|sub|persian|zarfilm|film2media|yify|rarbg|psa|pahe|6ch|2ch|remux|proper|repack|extended|uncut)\b", re.I)


def title_from_url(url: Optional[str]) -> str:
    """
    برای لینک مستقیمی که عنوان نداره (مثل
    .../Lucifer.S02E01.1080p.10bit.BluRay.AAC5.1.HEVC.Vyndros.mkv?md5=...)
    یه عنوان خوانا می‌سازه: «Lucifer S02E01 • 1080p». اگه چیز درستی درنیاد "" برمی‌گردونه.
    """
    from urllib.parse import urlsplit, unquote

    try:
        path = urlsplit(url or "").path
    except ValueError:
        return ""
    base = unquote(path.rsplit("/", 1)[-1]).strip()
    if not base or not _MEDIA_EXT_RE.search(base):
        return ""
    stem = _MEDIA_EXT_RE.sub("", base)
    qual = _QUAL_RE.search(stem)
    se = _SE_RE.search(stem)
    cut = min([m.start() for m in (qual, se) if m] or [len(stem)])
    name = re.sub(r"[._]+", " ", stem[:cut])
    name = re.sub(r"\b(19|20)\d{2}\b\s*$", lambda m: m.group(0), name)
    name = _JUNK_RE.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" -–")
    if not name:
        return ""
    parts = [name]
    if se:
        parts[0] += f" S{int(se.group(1)):02d}E{int(se.group(2)):02d}"
    if qual:
        parts.append(qual.group(1).lower().replace("4k", "4K"))
    return " • ".join(parts)
