"""
حریم خصوصیِ بخش ۱۸+ (قانون پرهام):

مدیای سایت‌های بزرگسال *هیچ‌وقت* روی دیسک یا هیچ کشی نیست تا وقتی کاربر
واقعاً دکمه‌ی آپلود رو بزنه یا لینک مستقیم بخواد:

  - موقع فرستادن لینک: هیچ پیش‌دانلودی نیست؛ کارت اطلاعات فقط از متادیتا
    (yt-dlp --dump-json با --no-cache-dir) ساخته می‌شه.
  - با زدن دکمه: دانلود → ارسال → حذف فوری. پوشه‌ی job اگه جا بشه روی RAM
    (tmpfs مثل /dev/shm) ساخته می‌شه (TEMP_DIR/<job> فقط یه symlink بهشه)،
    وگرنه فایل موقت روی دیسک که بلافاصله بعد از ارسال/شکست پاک می‌شه.
  - هیچ آینه‌ای به کانال انبار (Vault) یا هیچ کانال دیگه‌ای نمی‌ره.
  - file_id تلگرام تو دیتابیس ذخیره نمی‌شه و از کش هوشمند نه خونده نه نوشته می‌شه.
  - لینک مستقیم کوتاه‌عمره (ADULT_DIRECT_LINK_TTL_SECONDS) و با اولین دانلود
    یا انقضا (هرکدوم زودتر) فایلش پاک می‌شه؛ تمدید نداره.
  - URL/عنوان/توضیحات/اسم فایل/خطا تو دیتابیس رمزنگاری‌شده (Fernet) ذخیره
    می‌شن (پیشوند «nnx1:»)، و تو لاگ‌ها با «adult#<hash>» / «[redacted]» عوض می‌شن.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from utils.adult_sites import ADULT_DOMAINS, is_adult_url

SEAL_PREFIX = "nnx1:"
REDACTED = "[redacted]"

# ستون‌های DownloadJob که برای job بزرگسال هیچ‌وقت نباید clear تو دیتابیس باشن
SENSITIVE_JOB_FIELDS = (
    "url", "title", "description", "thumbnail_url", "file_name", "error_msg",
    "raw_domain", "artist", "album", "direct_link_filename", "direct_link_url",
)


class SealedStr(str):
    """رشته‌ی متن‌باز (plaintext) که موقع نوشتن تو دیتابیس باید رمز بشه.
    ستون‌های SealableString هر مقدار از این نوع رو رمز می‌کنن و موقع خوندن هم
    مقدار رمزشده رو به همین نوع برمی‌گردونن - پس job.title یه job بزرگسال اگه
    دوباره نوشته بشه، دوباره رمز می‌شه."""

    __slots__ = ()


# ---------------------------------------------------------------- کلید / رمز
_fernet = None
_fernet_lock = threading.Lock()


def _derive_key() -> bytes:
    raw = (os.environ.get("ADULT_SEAL_KEY") or "").strip()
    if not raw:
        tok = (os.environ.get("BOT_TOKEN") or "").strip()
        if not tok:
            try:
                from bot.config import settings
                tok = (getattr(settings, "BOT_TOKEN", "") or "").strip()
            except Exception:
                tok = ""
        raw = tok
    if not raw:
        # بدون هیچ رازی: کلید تصادفیِ همین پروسه (بعد از ری‌استارت job‌های
        # نیمه‌کاره‌ی بزرگسال خونده نمی‌شن و شکست می‌خورن - امن‌تر از clear)
        raw = base64.b64encode(os.urandom(32)).decode()
    digest = hashlib.sha256(b"nn-adult-seal|" + raw.encode()).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet():
    global _fernet
    if _fernet is None:
        with _fernet_lock:
            if _fernet is None:
                from cryptography.fernet import Fernet
                _fernet = Fernet(_derive_key())
    return _fernet


def reset_key_cache() -> None:
    """برای تست (عوض‌کردن ADULT_SEAL_KEY)."""
    global _fernet
    _fernet = None


def is_sealed(value) -> bool:
    return isinstance(value, str) and value.startswith(SEAL_PREFIX)


def _max_plain_bytes(max_len: Optional[int]) -> Optional[int]:
    """بیشترین حجم plaintext که رمزشده‌ش (با پیشوند) تو ستون max_len جا بشه."""
    if not max_len:
        return None
    budget = max_len - len(SEAL_PREFIX)
    raw = (budget // 4) * 3  # بایت‌های قبل از base64
    # Fernet: 1 نسخه + 8 زمان + 16 IV + ciphertext(padded) + 32 HMAC
    padded = raw - 57
    if padded < 16:
        return 0
    return (padded // 16) * 16 - 1


def seal(value: str, max_len: Optional[int] = None) -> str:
    if value is None:
        return None
    if is_sealed(value):
        return str(value)
    data = str(value).encode("utf-8")
    limit = _max_plain_bytes(max_len)
    if limit is not None and len(data) > limit:
        data = data[:limit].decode("utf-8", "ignore").encode("utf-8")
    remember_sensitive(str(value))
    return SEAL_PREFIX + _get_fernet().encrypt(data).decode("ascii")


def unseal(value):
    """مقدار رمزشده → SealedStr؛ بقیه دست‌نخورده. اگه کلید عوض شده باشه REDACTED."""
    if not is_sealed(value):
        return value
    try:
        plain = _get_fernet().decrypt(value[len(SEAL_PREFIX):].encode("ascii")).decode("utf-8")
    except Exception:
        return SealedStr("")
    remember_sensitive(plain)
    return SealedStr(plain)


def is_adult_value(value) -> bool:
    """یه مقدار ستون url/raw_domain بزرگسال حساب می‌شه؟ (رمزشده هم بزرگساله)"""
    if value is None:
        return False
    if isinstance(value, SealedStr) or is_sealed(value):
        return True
    s = str(value)
    if is_adult_url(s):
        return True
    if "://" not in s and "/" not in s and "." in s:
        return is_adult_url("https://" + s)
    return False


def seal_job_values(values: dict, adult: bool) -> dict:
    """برای job بزرگسال، فیلدهای حساسِ رشته‌ای رو SealedStr می‌کنه."""
    if not adult:
        return values
    out = dict(values)
    for k in SENSITIVE_JOB_FIELDS:
        v = out.get(k)
        if isinstance(v, str) and v and not isinstance(v, SealedStr):
            out[k] = SealedStr(v)
            remember_sensitive(v)
    return out


# ---------------------------------------------------------------- لاگ
_ADULT_URL_RE = re.compile(
    r"(?i)\b(?:https?://)?(?:[a-z0-9-]+\.)*(?:"
    + "|".join(re.escape(d) for d in ADULT_DOMAINS)
    + r")(?::\d+)?(?:[/?#][^\s\"'<>)\]]*)?"
)
_SENSITIVE_MAX = 512
_sensitive: "OrderedDict[str, None]" = OrderedDict()
_sens_lock = threading.Lock()
_sens_re: Optional[re.Pattern] = None


def fingerprint(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()[:10]


def redact_url(url: str) -> str:
    return f"adult#{fingerprint(url)}"


def remember_sensitive(text: str) -> None:
    """عنوان/URL یه job بزرگسال رو (فقط تو RAM، با سقف) یادش می‌مونه تا اگه
    جایی تو لاگ اومد ماسک بشه."""
    t = str(text or "").strip()
    if len(t) < 6:
        return
    global _sens_re
    with _sens_lock:
        if t in _sensitive:
            _sensitive.move_to_end(t)
            return
        _sensitive[t] = None
        while len(_sensitive) > _SENSITIVE_MAX:
            _sensitive.popitem(last=False)
        _sens_re = None


def forget_all_sensitive() -> None:
    global _sens_re
    with _sens_lock:
        _sensitive.clear()
        _sens_re = None


def _sensitive_re() -> Optional[re.Pattern]:
    global _sens_re
    with _sens_lock:
        if _sens_re is None and _sensitive:
            parts = sorted(_sensitive.keys(), key=len, reverse=True)
            _sens_re = re.compile("|".join(re.escape(p) for p in parts))
        return _sens_re


def redact_text(text: str) -> str:
    """URLهای بزرگسال → adult#<hash>، و عنوان‌های بزرگسالِ دیده‌شده → [redacted]."""
    if not text:
        return text
    rx = _sensitive_re()
    if rx is not None:
        text = rx.sub(REDACTED, text)
    return _ADULT_URL_RE.sub(lambda m: redact_url(m.group(0)), text)


# ---------------------------------------------------------------- پوشه‌ی موقت
def _ram_base() -> Optional[Path]:
    v = (os.environ.get("ADULT_RAM_DIR") or "/dev/shm").strip()
    if v.lower() in ("", "0", "off", "false", "none"):
        return None
    return Path(v)


def ram_dir_fits(max_size_mb: float, base: Optional[Path] = None) -> bool:
    """RAM‌دیسک فقط وقتی که جا داره: فایل + ادغام/پردازش (~۲.۲ برابر) + ۶۴ مگ حاشیه."""
    base = base or _ram_base()
    if base is None or not base.is_dir() or not os.access(base, os.W_OK):
        return False
    try:
        free = shutil.disk_usage(base).free
    except OSError:
        return False
    need = int((float(max_size_mb or 0) * 2.2 + 64) * 1024 * 1024)
    return free >= need


def prepare_job_dir(temp_root: str | Path, job_id: int, max_size_mb: float) -> tuple[Path, bool]:
    """پوشه‌ی کار job بزرگسال: روی RAM اگه جا بشه (TEMP_DIR/<job> symlink به
    <ram>/nn-adult/<job>)، وگرنه پوشه‌ی عادی روی دیسک. (path, in_ram)"""
    link = Path(temp_root) / str(job_id)
    link.parent.mkdir(parents=True, exist_ok=True)
    base = _ram_base()
    if base is not None and ram_dir_fits(max_size_mb, base):
        try:
            target = base / "nn-adult" / str(job_id)
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, 0o700)
            if link.is_symlink() or link.exists():
                remove_job_dir_path(link)
            os.symlink(target, link, target_is_directory=True)
            return link, True
        except OSError:
            pass
    link.mkdir(parents=True, exist_ok=True)
    return link, False


def remove_job_dir_path(path: str | Path) -> None:
    """حذف پوشه‌ی job؛ اگه symlink به RAM‌دیسک بود، هم مقصد هم خودِ لینک."""
    p = Path(path)
    if p.is_symlink():
        try:
            target = Path(os.readlink(p))
            if not target.is_absolute():
                target = (p.parent / target)
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        finally:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
        return
    if p.exists():
        shutil.rmtree(p, ignore_errors=True)


def direct_link_ttl(default_seconds: int) -> int:
    """عمر لینک مستقیم بزرگسال: min(تنظیم عمومی، ADULT_DIRECT_LINK_TTL_SECONDS=3600 = ۱ ساعت)."""
    try:
        ttl = int(os.environ.get("ADULT_DIRECT_LINK_TTL_SECONDS", "3600") or 3600)
    except ValueError:
        ttl = 3600
    ttl = max(60, ttl)
    return min(int(default_seconds or ttl), ttl) if default_seconds else ttl


# ---------------------------------------------------------------- لینک مستقیم یک‌بار مصرف
def consume_one_shot(file_path: str | Path):
    """فایل لینک مستقیم ۱۸+ رو باز می‌کنه و *همون لحظه* پوشه‌ی توکنش رو از دیسک
    پاک می‌کنه (لینوکس: fd باز تا آخر استریم خوندنی می‌مونه، ولی هیچ مسیری روی
    دیسک دیگه وجود نداره). برمی‌گردونه: (fileobj, size). Range پشتیبانی نمی‌شه -
    اولین درخواست کل فایل رو می‌گیره و لینک مصرف می‌شه."""
    p = Path(file_path)
    f = open(p, "rb")
    size = os.fstat(f.fileno()).st_size
    try:
        shutil.rmtree(p.parent, ignore_errors=True)
    except Exception:
        pass
    return f, size


def iter_and_close(f, chunk: int = 1024 * 1024):
    try:
        while True:
            b = f.read(chunk)
            if not b:
                break
            yield b
    finally:
        f.close()
