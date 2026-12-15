"""
ایجاد و مدیریت cache key‌ها
"""
import hashlib
import re
from urllib.parse import urlparse, parse_qs
from typing import Optional

from utils.url_safety import host_matches_domain, normalize_host


# دامنه‌های پلتفرمی که هویت محتوا از مسیر (path) میاد و query فقط پارامتر
# ردیابیه (si=، utm_*، t= و ...) - برای این‌ها query از کلید کش حذف می‌شه تا
# لینک‌های share‌شده‌ی متفاوتِ همون پست به یه کش برسن. برای بقیه (هاست‌های
# فایل/CDN که id فایل اغلب تو query ـه) query بخشی از کلید می‌مونه؛ بدون این
# دو فایل متفاوت با مسیر یکسان (`/dl/file.mp4?id=1` مقابل `id=2`) یه hash
# مشترک می‌گرفتن و فایلِ غلط از کش سرو می‌شد.
_QUERY_IS_NOISE_HOSTS = (
    "youtube.com", "youtu.be", "spotify.com", "soundcloud.com",
    "apple.com", "instagram.com", "tiktok.com", "twitter.com", "x.com",
    "pinterest.com", "pin.it", "aparat.com", "vimeo.com", "facebook.com",
    "github.com", "githubusercontent.com", "codeload.github.com",
    "deezer.com", "tidal.com", "audiomack.com", "anghami.com", "radiojavan.com",
    "mixcloud.com", "bandcamp.com",
)

# هاست‌هایی که فرگمنت (#...) بخشی از هویت محتواست، نه نویز
_FRAGMENT_IS_IDENTITY_HOSTS = ("mega.nz", "mega.co.nz")


def normalize_url(url: str) -> str:
    """نرمال‌کردن URL برای cache"""
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url

    # فقط scheme/host رو lowercase می‌کنیم، نه کل URL رو: آی‌دی ویدیوی
    # یوتیوب و شورت‌کد اینستاگرام case-sensitive هستن و lowercase کردن کل
    # URL دو محتوای متفاوت رو به یه cache hash می‌رسوند.
    parsed = urlparse(url)
    host = normalize_host(parsed.hostname or "")
    scheme = parsed.scheme.lower()
    # netloc از host واقعی بازسازی می‌شه (بدون userinfo، بدون نقطه‌ی انتهایی،
    # بدون پورت پیش‌فرض) تا هاست جعلی هیچ‌وقت با هاست واقعی یکی نشه.
    netloc = f"[{host}]" if ":" in host else host
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{netloc}:{port}"

    # یوتیوب: فقط وقتی host واقعاً یوتیوبه به فرم canonical می‌ریم. قبلاً چک
    # substring بود و هاست جعلیِ شبیه یوتیوب دقیقاً همون کلید کشِ ویدیوی
    # واقعی رو می‌گرفت (فایل غلط از کش سرو می‌شد).
    if host_matches_domain(host, "youtube.com") or host_matches_domain(host, "youtu.be"):
        video_id = parse_qs(parsed.query).get("v", [None])[0]
        if not video_id:
            m = re.match(r"/(?:shorts|embed|live)/([\w-]+)", parsed.path or "")
            if m:
                video_id = m.group(1)
            elif host_matches_domain(host, "youtu.be"):
                video_id = (parsed.path or "").strip("/").split("/")[0] or None
        if video_id:
            return f"https://www.youtube.com/watch?v={video_id}"

    normalized = f"{scheme}://{netloc}{(parsed.path or '').rstrip('/')}"

    if parsed.query and not any(
        host_matches_domain(host, h) for h in _QUERY_IS_NOISE_HOSTS
    ):
        normalized += "?" + "&".join(sorted(parsed.query.split("&")))
    elif parsed.query and host_matches_domain(host, "apple.com"):
        # اپل‌موزیک/اپل‌پادکست: ?i= شناسه‌ی خودِ آهنگ/قسمته (بقیه‌ی کوئری نویزه)؛
        # بدون این، همه‌ی ترک‌های یه آلبوم و خودِ آلبوم یه کلید کش می‌گرفتن
        item = parse_qs(parsed.query).get("i", [None])[0]
        if item:
            normalized += f"?i={item}"

    # فرگمنت MEGA کلید رمزگشایی فایله و بخشی از هویت لینکه؛ حذفش یعنی دو
    # لینک با کلید متفاوت یه کلید کش می‌گیرن. برای بقیه فرگمنت نویزه.
    if parsed.fragment and any(host_matches_domain(host, h) for h in _FRAGMENT_IS_IDENTITY_HOSTS):
        normalized += "#" + parsed.fragment

    return normalized


def get_cache_hash(url: str, quality: str = "best", file_type: Optional[str] = None) -> str:
    """ایجاد hash برای cache

    نکته‌ی مهم: file_type رو هم تو کلید کش وارد می‌کنیم. بدون این، یه پست
    عکسی (که همیشه با quality="best" کش می‌شه چون منوی کیفیت نداره) دقیقاً
    همون cache key رو با یه ویدیوی دیگه که کاربر روش "بهترین کیفیت" زده
    سهیم می‌شد - یعنی اگه یه لینک یه‌بار (مثلاً به‌خاطر یه باگ) اشتباهی
    عکس/ویدیو تشخیص داده می‌شد و کش می‌شد، همون نتیجه‌ی غلط برای همیشه زیر
    همون لینک گیر می‌کرد، حتی بعد از فیکس شدن باگ - چون هش کش هیچ‌وقت عوض
    نمی‌شد. اضافه‌کردن file_type هم از این تصادم جلوگیری می‌کنه، هم باعث
    می‌شه رکوردهای کشِ قدیمیِ احتمالاً آلوده (از قبل از این تغییر) دیگه
    match نشن.
    """
    norm_url = normalize_url(url)
    cache_key = f"{norm_url}|{quality}|{file_type or ''}"
    
    # SHA256 hash
    return hashlib.sha256(cache_key.encode()).hexdigest()
