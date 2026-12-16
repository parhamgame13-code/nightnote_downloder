from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, NoDecode
from typing import Optional, Annotated


def normalize_database_url(url: str) -> str:
    """درایور async رو به DATABASE_URL اضافه می‌کنه اگه کاربر ننوشته باشه.

    همه‌ی مصرف‌کننده‌ها (db/session, db/migrate) async‌ان؛ ولی URL رایج
    «postgresql://...» (مثل خروجی اکثر پنل‌های هاستینگ) بدون +asyncpg
    باعث می‌شد create_async_engine دنبال psycopg2 بگرده و نصب تازه‌ی
    Postgres همون اول کرش کنه. فقط پیشوند scheme دست می‌خوره — رمز و
    بقیه‌ی URL عیناً می‌مونن. (بدون import sqlalchemy: این ماژول تو
    مسیر VAULT_ONLY هم لود می‌شه و باید سبک بمونه.)"""
    if not url:
        return url
    for plain, async_ in (
        ("postgresql://", "postgresql+asyncpg://"),
        ("postgres://", "postgresql+asyncpg://"),
        ("sqlite://", "sqlite+aiosqlite://"),
    ):
        if url.startswith(plain):
            return async_ + url[len(plain):]
    return url


class Settings(BaseSettings):
    """تنظیمات بات از .env"""
    model_config = SettingsConfigDict(
        env_file=".env", 
        env_file_encoding="utf-8",
        extra="ignore"
    )

    # تلگرام
    BOT_TOKEN: str
    BOT_USERNAME: str = ""  # یوزرنیم بات (بدون @) - اختیاری؛ فعلاً هیچ‌جای کد مصرف نمی‌شه
    
    # کانال‌ها/گروپ‌ها
    CHANNEL_USERNAME: str = ""  # کانال معرفی‌شده (بدون @) - اختیاری؛ خالی = بدون اشاره به کانال
    ALLOWED_GROUP_IDS: Annotated[list[int], NoDecode] = []  # "123,456" در .env
    
    # ادمین
    ADMIN_IDS: Annotated[list[int], NoDecode] = []  # "123,456" در .env
    
    # اینستاگرام
    INSTAGRAM_COOKIE_FILE: Optional[str] = None
    # اکانت‌های اضافه برای چرخش (مسیرها با کاما). فایل دومِ کنار
    # INSTAGRAM_COOKIE_FILE (مثلاً instagram2.txt) خودکار حساب می‌شه.
    INSTAGRAM_COOKIE_FILES: str = ""
    # کلید Steel (steel.dev) برای فال‌بک اسپاتیفای از spotidown.co
    STEEL_API_KEY: Optional[str] = None
    # یوتیوب - اختیاری. IP سرورهای دیتاسنتری این‌روزها بعضی‌وقتا از سمت
    # یوتیوب با 403 رد می‌شن (حتی برای ویدیوهای کاملاً عمومی)؛ کوکی یه
    # اکانت لاگین‌شده (فایل Netscape-format، مثل INSTAGRAM_COOKIE_FILE) اگه
    # ست بشه، به‌عنوان یکی از تلاش‌های fallback بعد از 403 استفاده می‌شه.
    # اختیاریه - اگه ست نشه، فقط با player_client جایگزین (بدون کوکی) تلاش می‌شه.
    YOUTUBE_COOKIE_FILE: Optional[str] = None
    # کوکی عمومی (Netscape) که ادمین از پنل (/admin ← 🍪) آپلود می‌کنه. اگه
    # فایلش وجود داشته باشه، برای همه‌ی اکسترکتورهای yt-dlp استفاده می‌شه و
    # برای اینستاگرام/یوتیوب هم وقتی کوکی اختصاصی‌شون ست نشده، جایگزینه.
    COOKIES_FILE: str = "/var/lib/downloader_bot/cookies/cookies.txt"

    # آدرس سرویس POT provider (bgutil-ytdlp-pot-provider) برای ضدبات یوتیوب -
    # مثلاً http://127.0.0.1:4416 یا تو docker-compose http://pot:4416.
    # خالی = غیرفعال. اگه ست باشه ولی سرویس بالا نباشه، فقط هشدار و ادامه.
    YTDLP_POT_PROVIDER_URL: str = ""

    # FileLu - کلید API اکانت (اختیاری). بدون این، لینک‌های filelu.com پشتیبانی
    # نمی‌شن چون دانلود مستقیم رایگان از خودِ سایت مسدوده و فقط از طریق API
    # اکانت (پولی/premium) قابل دسترسیه.
    FILELU_API_KEY: Optional[str] = None
    
    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_DB_JOBS: int = 2
    
    # دیتابیس
    DATABASE_URL: str = "sqlite+aiosqlite:///./bot.db"
    # DATABASE_URL: str = "postgresql+asyncpg://user:pass@localhost/downloader_bot"
    
    # Celery
    CELERY_BROKER_URL: Optional[str] = None  # اگه None باشه از REDIS_URL استفاده میشه
    CELERY_RESULT_BACKEND: Optional[str] = None
    
    # فایل‌ها
    TEMP_DIR: str = "/tmp/downloader_bot"
    MAX_FILE_SIZE_MB: int = 2000  # سقف Local Bot API Server (تا ۲ گیگ)
    # تعداد اتصال‌های هم‌زمان HTTP Range برای دانلود فایل‌های مستقیم (Streamtape و ...)
    DIRECT_DOWNLOAD_CONNECTIONS: int = 8
    # با Local Bot API (--local) فایل با مسیر file:// فرستاده بشه (بدون multipart)
    LOCAL_FILE_UPLOAD: bool = True
    MAX_WARN_SIZE_MB: int = 700  # بالاتر از این حجم برای لینک‌های فایل مستقیم، قبل از دانلود از کاربر تاییدیه می‌گیریم
    USE_LOCAL_BOT_API_SERVER: bool = True
    LOCAL_BOT_API_URL: str = "http://localhost:8081"
    # aiogram's AiohttpSession defaults to 60s؛ برای فایل‌های حجیم
    # (مثلاً ویدیوی ۱.۵ گیگ) آپلود راحت بیشتر از این طول می‌کشه و
    # کانکشن قبل از تمومِ آپلود timeout می‌خوره. این مقدار رو بزرگ‌تر
    # می‌کنیم (پیش‌فرض ۳۰ دقیقه) تا برای فایل‌های بزرگ هم کار کنه.
    BOT_SESSION_TIMEOUT: int = 1800  # 30 دقیقه

    # پروکسی اختیاری برای اتصال بات به Telegram API (خالی = مستقیم).
    # نکته: aiohttp (برخلاف curl/yt-dlp) متغیرهای پروکسی محیط رو نادیده
    # می‌گیره؛ build_bot_session اگه این ست نباشه خودش HTTPS_PROXY/HTTP_PROXY
    # محیط رو هم چک می‌کنه و به سشن پاس می‌ده.
    TELEGRAM_PROXY: Optional[str] = None

    # Local Bot API Server خودش هر فایلی که آپلود/دانلود می‌شه رو زیر
    # /var/lib/telegram-bot-api/<token>/... برای همیشه نگه می‌داره (خودش
    # هیچ‌وقت پاکش نمی‌کنه) - این باعث می‌شه هر فایل عملاً دوبار رو دیسک
    # باشه (یه بار اینجا، یه بار تو DIRECT_LINK_DIR/TEMP_DIR). پاک‌سازیش
    # مسئولیت خودمونه، تو cleanup_temp_files انجام می‌شه.
    BOT_API_LOCAL_FILES_DIR: str = "/var/lib/telegram-bot-api"
    BOT_API_LOCAL_FILES_MAX_AGE_HOURS: int = 2
    # پوشه‌ی داده‌ی پایدار بات (نشانگر logOut از سرور ابری و ...)
    DATA_DIR: str = "/var/lib/downloader_bot"

    # بعضی فایل‌های فوروارد شده‌ی حجیم (۱-۲ گیگ) رو Local Bot API Server
    # موقع صدا زدن get_file باید اول از سرورهای تلگرام بگیره و رو دیسک خودش
    # بنویسه - این مرحله قبل از این‌که ما اصلاً شروع کنیم به کپی/گزارش
    # پیشرفت اتفاق می‌افته، پس نوار وضعیت طی این مدت رو صفر ثابت می‌مونه.
    # اگه این مرحله بیش از حد طول بکشه (شبکه/سرور تلگرام کند باشه)، به‌جای
    # این‌که بذاریم Celery بعد از یک ساعت (task_time_limit) با SIGKILL
    # بکشتش (که یعنی هیچ کد پاک‌سازی/پیام خطایی اجرا نمی‌شه)، خودمون با یه
    # timeout مشخص و کوتاه‌تر، تمیز failure می‌دیم.
    TELEGRAM_GET_FILE_TIMEOUT_SECONDS: int = 1200
    
    # لینک دانلود مستقیم (علاوه بر آپلود در تلگرام)
    DIRECT_LINK_ENABLED: bool = False
    # آدرس عمومی که فایل‌ها ازش سرو می‌شن، بدون / آخر (مثلاً https://dl.nightnote.ir یا http://1.2.3.4:8090)
    DIRECT_LINK_PUBLIC_URL: str = ""
    # پوشه‌ای که کپی/هاردلینک فایل‌های قابل‌دانلود مستقیم توش نگه‌داری می‌شه
    DIRECT_LINK_DIR: str = "/var/lib/downloader_bot/direct_links"
    # پورتی که وب‌سرور اختصاصی لینک مستقیم (webserver/direct_link_server.py) روش بالا میاد
    DIRECT_LINK_PORT: int = 8090
    # بعد از چند ثانیه لینک/فایل مستقیم خودکار پاک بشه (پیش‌فرض ۶ ساعت)
    DIRECT_LINK_EXPIRE_SECONDS: int = 14400

    # ---------- نسخه‌ی وب (webapp/) ----------
    # همه‌ی این‌ها پیش‌فرض امن دارن و وقتی ست نشدن، رفتار بات هیچ تغییری
    # نمی‌کنه. وب‌اپ از همین Settings استفاده می‌کنه تا دیتابیس/محدودیت‌ها
    # بین بات و سایت مشترک بمونن.
    # سقف دانلودهای همزمانِ وب (درونِ خودِ پروسه‌ی وب؛ جدا از سقف Celery بات)
    WEB_MAX_CONCURRENT_DOWNLOADS: int = 2
    # محدودیت نرخ درخواست‌های API وب به‌ازای هر IP (در دقیقه)؛ ۰ = غیرفعال
    WEB_RATE_LIMIT_PER_MINUTE: int = 60
    # تایم‌اوت استخراج متادیتا در وب (ثانیه)
    WEB_INSPECT_TIMEOUT: int = 30
    # آدرس عمومی سایت (بدون / آخر) برای ساخت لینک دانلود؛ خالی = آدرس
    # همون درخواستی که به سرور رسیده استفاده می‌شه
    WEB_PUBLIC_URL: str = ""
    # مبداهای مجاز CORS (جدا با کاما) برای حالتی که رابط وب جدا از بک‌اند
    # سرو می‌شه (مثلاً نسخه‌ی استاتیک Cloudzyro)؛ خالی = فقط same-origin
    # و "*" = همه‌ی مبداها (فقط برای تست/دپلوی شخصی)
    CORS_ORIGINS: str = ""
    # رمز پنل ادمین وب؛ خالی = پنل ادمین وب کاملاً غیرفعاله
    ADMIN_PASSWORD: str = ""
    # کلید امضای کوکی‌های وب (هویت + سشن ادمین)؛ خالی = کلید پایدار تو
    # DATA_DIR/.web_signing_secret ساخته/خونده می‌شه (اگه DATA_DIR
    # غیرقابل‌نوشتن بود کلید موقت هر-استارت) - برای پروداکشن ست کن
    WEB_SECRET_KEY: str = ""
    # SameSite کوکی هویت وب (lax/none)؛ برای حالت cross-origin (رابط جدا)
    # باید "none" باشه و سایت حتماً روی HTTPS سرو بشه
    WEB_COOKIE_SAMESITE: str = "lax"

    # موسیقی - حذف شد: MUSIC_EXTRACT_METADATA/MUSIC_FALLBACK_TITLE_ON_EMPTY/
    # MUSIC_TIMEOUT هیچ‌جا خونده نمی‌شدن (متادیتای موسیقی همیشه از yt-dlp/
    # اسکرپرها میاد).

    # لیمیت‌ها
    # سقف روزانه‌ی «دانلود از لینک» (سایت‌های خارجی) - پیش‌فرض؛ ادمین از پنل
    # (/admin یا /setlimit) عوضش می‌کنه (BotConfig: daily_download_limit).
    # کاربرهای پرمیوم و ادمین‌ها سقف ندارن. ۰ = بی‌سقف.
    MAX_DAILY_DOWNLOADS: int = 30
    # سقف روزانه‌ی جداگانه‌ی «آپلود مستقیم» (کاربر خودش فایل می‌فرسته، فقط لینک
    # می‌گیره) - چون این مسیر پهنای‌باند دانلود خارجی مصرف نمی‌کنه (فقط دیسک/کپی
    # محلی)، منطقی نیست از همون سهمیه‌ی MAX_DAILY_DOWNLOADS کم بشه.
    MAX_DAILY_DIRECT_UPLOADS: int = 50
    MAX_CONCURRENT_DOWNLOADS: int = 100  # سقف واقعی دانلود همزمان (اجرا می‌شه، نه فقط تنظیمات مرده)
    DOWNLOAD_TIMEOUT: int = 1800  # 30 دقیقه
    
    # لاگینگ
    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "logs/bot.log"

    # نگهبان فضای دیسک (تسک دوره‌ای check_disk_space): آستانه‌ها به درصدِ
    # پر بودن دیسکِ میزبانِ TEMP_DIR/DIRECT_LINK_DIR. بالای WARN به ادمین‌ها
    # هشدار می‌ره؛ بالای CRITICAL دانلودهای جدید موقتاً بسته می‌شه (چک در
    # bot/main.py)؛ برگشت به عادی با هیسترزیس (RESUME) که روی مرز نلرزه.
    DISK_WARN_PERCENT: int = 85
    DISK_CRITICAL_PERCENT: int = 95
    DISK_RESUME_PERCENT: int = 80
    # حداقل فضای آزاد (مگابایت) که قبل از *هر* دانلود چک می‌شه؛ کمتر از این،
    # دانلود شروع نمی‌شه و (حداکثر ساعتی یک بار) به ادمین‌ها هشدار می‌ره. ۰ = خاموش
    MIN_FREE_DISK_MB: int = 1024
    # فایل/پوشه‌های یتیمِ TEMP_DIR که بیش از این (دقیقه) دست نخوردن و مال job
    # فعالی نیستن، هر ۱۵ دقیقه پاک می‌شن
    TEMP_ORPHAN_MAX_AGE_MINUTES: int = 45

    # نگه‌داری تاریخچه‌ی jobها (روز) - تسک دوره‌ای cleanup_old_jobs رکوردهای
    # قدیمی‌تر رو حذف می‌کنه تا download_jobs بی‌نهایت رشد نکنه. ۰ یعنی غیرفعال.
    JOB_RETENTION_DAYS: int = 90

    # آپدیت خودکار yt-dlp/curl_cffi توسط تسک دوره‌ای beat (هر ۶ ساعت).
    # خاموشش کنید اگه می‌خواید نسخه‌ها کاملاً پین بمونن - آپگرید وسط اجرا
    # ممکنه رفتار دانلود رو بدون اطلاع عوض کنه.
    AUTO_UPDATE_YTDLP: bool = True

    # پروکسی منطقه‌ای (اختیاری) برای سایت‌هایی که IP سرور رو منطقه‌ای بلاک کردن.
    # مثال: Pornhub و بقیه‌ی شبکه‌ی Aylo برای IPهای ایالت‌های آمریکا که قانون
    # تأیید سن دارن (سرورهای Smol تو آیووا) صفحه‌ی ویدیو رو به صفحه‌ی اصلی
    # ریدایرکت می‌کنن و yt-dlp خطای «Redirection detected» می‌ده.
    # فرمت yt-dlp --proxy: http://user:pass@host:port یا socks5h://host:port
    # خالی = خاموش (رفتار قبلی). فقط برای دامنه‌های GEO_PROXY_DOMAINS اعمال می‌شه.
    GEO_PROXY: Optional[str] = None
    GEO_PROXY_DOMAINS: str = (
        "pornhub.com,pornhub.org,youporn.com,redtube.com,tube8.com,thumbzilla.com,"
        # بندکمپ (406) و میکس‌کلاد (403) IP دیتاسنتر آیووا رو رد می‌کنن؛ از هلسینکی باز می‌شن
        "bandcamp.com,mixcloud.com"
    )
    # تعداد تکه‌های HLS که هم‌زمان از پشت GEO_PROXY دانلود می‌شن (yt-dlp -N). 1 = خاموش
    GEO_PROXY_FRAGMENTS: int = 8
    # تعداد تکه‌های HLS/DASH هم‌زمان برای بقیه‌ی سایت‌ها (بدون پروکسی، yt-dlp -N). 1 = خاموش.
    # تست روی مستر (1vCPU/1GB): دیلی‌موشن 145MB از 38.6s به 21.8s، TED از 12.0s به 8.1s؛
    # 8 فقط ~۸٪ سریع‌تر از 4 بود با ~60MB رم بیشتر، پس 4. روی لینک مستقیم (یوتیوب https) اثری نداره.
    YTDLP_FRAGMENTS: int = 4
    # ویدیوهایی که keyframe‌هاشون بیش از ۵ ثانیه فاصله داره (مثل پورن‌هاب ~۱۰.۷s) تو پلیر
    # تلگرام موقع seek پرش/کرش دارن؛ اگه re-encode تخمینی کمتر از این‌قدر ثانیه‌ی CPU باشه
    # با keyframe هر ۲ ثانیه دوباره encode می‌شن. 0 = خاموش (فقط remux تمیز بدون re-encode).
    VIDEO_REGOP_BUDGET_SECONDS: int = 150
    # سقف کل دیسکی که بات می‌تونه پر کنه (مگ؛ 0 = خاموش). روی هاستی که df حجم واقعی رو
    # نشون نمی‌ده (Hostless: df می‌گه ۲۰۰ گیگ آزاده ولی سهمیه‌ی کانتینر ~۵۱۲ مگه) df بی‌فایده‌ست:
    # مصرف پوشه‌ی DISK_BUDGET_ROOT (پیش‌فرض والد TEMP_DIR) + حجم دانلود جاری نباید از
    # «سقف منهای DISK_MARGIN_MB» رد بشه، وگرنه دانلود با پیام فارسی متوقف می‌شه.
    DISK_BUDGET_MB: int = 0
    DISK_BUDGET_ROOT: str = ""
    DISK_MARGIN_MB: int = 40
    # حالت کم‌حافظه: اگه حین دانلود RAM آزاد cgroup از این کمتر شد، yt-dlp کشته می‌شه
    # (پیام فارسی) قبل از این‌که OOM کل کانتینر رو ری‌استارت کنه. 0 = خاموش
    LOWMEM_ABORT_MB: int = 24
    
    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def _normalize_database_url(cls, value):
        return normalize_database_url(value or "")

    @field_validator("ADMIN_IDS", "ALLOWED_GROUP_IDS", mode="before")
    @classmethod
    def _parse_id_list(cls, value):
        """تبدیل رشته‌ی جدا شده با کاما (مثل '123,456') به لیست int
        قبل از این‌که pydantic-settings سعی کنه با json.loads پارسش کنه"""
        if isinstance(value, str):
            return [int(x.strip()) for x in value.split(",") if x.strip()]
        return value or []


settings = Settings()


_bot_api_checked = False


def ensure_bot_api_once() -> None:
    """یک بار در هر پروسه: اگه Local Bot API روشنه ولی لانچر (run_all/run.py) چکش
    نکرده، utils.bot_api_server سرور رو دانلود/اجرا می‌کنه یا settings رو به ابری
    (۵۰ مگ) برمی‌گردونه. هیچ‌وقت exception نمی‌ده."""
    global _bot_api_checked
    if _bot_api_checked:
        return
    _bot_api_checked = True
    try:
        from utils.bot_api_server import apply_to_settings

        apply_to_settings(settings)
    except Exception:
        pass


def build_bot_session():
    """یه AiohttpSession می‌سازه با timeout بزرگ‌تر از پیش‌فرض ۶۰ ثانیه‌ی
    aiogram (که برای آپلود فایل‌های حجیم مثل ویدیوی ۱.۵ گیگ کافی نیست).
    اگه USE_LOCAL_BOT_API_SERVER روشن باشه، به Local Bot API Server
    (به‌جای api.telegram.org) هم وصل می‌شه."""
    import os

    from aiogram.client.session.aiohttp import AiohttpSession

    kwargs = {"timeout": settings.BOT_SESSION_TIMEOUT}

    # اجرای مستقیم (بدون run_all/run.py): خودش Local Bot API رو بالا میاره یا به ابر برمی‌گرده
    ensure_bot_api_once()

    if not settings.USE_LOCAL_BOT_API_SERVER:
        proxy = (
            settings.TELEGRAM_PROXY
            or os.getenv("HTTPS_PROXY")
            or os.getenv("https_proxy")
            or os.getenv("HTTP_PROXY")
            or os.getenv("http_proxy")
        )
        if proxy:
            kwargs["proxy"] = proxy
        return AiohttpSession(**kwargs)

    # با Local Bot API Server، بات فقط با localhost حرف می‌زنه - پروکسی محیط
    # (HTTPS_PROXY) نباید روی ترافیک localhost:8081 اعمال بشه (قبلاً می‌شد و
    # یا درخواست‌ها به پروکسی می‌رفتن یا بدون aiohttp-socks کل بات موقع import
    # کرش می‌کرد). اتصال خودِ سرور محلی به تلگرام، اگه لازم باشه، با
    # TELEGRAM_PROXY روی کانتینر telegram-bot-api (--proxy) تنظیم می‌شه.

    from aiogram.client.telegram import TelegramAPIServer

    server = TelegramAPIServer.from_base(settings.LOCAL_BOT_API_URL, is_local=True)
    return AiohttpSession(api=server, **kwargs)
