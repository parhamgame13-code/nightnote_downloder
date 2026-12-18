"""
شناسایی نوع لینک و سایت پشتیبان
"""
import re
from enum import Enum
from typing import Optional
from urllib.parse import urlparse

from utils.streamtape import is_streamtape_url
from utils.url_safety import host_matches_domain, parse_host


class SiteType(str, Enum):
    """نوع سایت پشتیبان"""
    YOUTUBE = "youtube"
    YOUTUBE_MUSIC = "youtube_music"
    YOUTUBE_SHORTS = "youtube_shorts"

    SPOTIFY = "spotify"
    SOUNDCLOUD = "soundcloud"
    APPLE_MUSIC = "apple_music"
    APPLE_PODCASTS = "apple_podcasts"
    DEEZER = "deezer"
    TIDAL = "tidal"
    ANGHAMI = "anghami"
    AUDIOMACK = "audiomack"
    CASTBOX = "castbox"
    RADIOJAVAN = "radiojavan"
    BANDCAMP = "bandcamp"
    MIXCLOUD = "mixcloud"

    INSTAGRAM = "instagram"
    INSTAGRAM_REEL = "instagram_reel"

    TIKTOK = "tiktok"
    TWITTER = "twitter"
    FACEBOOK = "facebook"

    APARAT = "aparat"
    VIMEO = "vimeo"

    PINTEREST = "pinterest"

    APKPURE = "apkpure"

    GITHUB = "github"

    PIXELDRAIN = "pixeldrain"
    GOFILE = "gofile"
    DROPBOX = "dropbox"
    FILELU = "filelu"
    MEDIAFIRE = "mediafire"
    GOOGLE_DRIVE = "google_drive"
    MEGA = "mega"
    STREAMTAPE = "streamtape"

    DIRECT_AUDIO = "direct_audio"
    DIRECT_VIDEO = "direct_video"
    DIRECT_FILE = "direct_file"   # فایل‌های اپلیکیشن و آرشیو (apk/exe/zip/...)

    UNKNOWN = "unknown"


class ContentType(str, Enum):
    """نوع محتوا"""
    VIDEO = "video"
    AUDIO = "audio"
    PLAYLIST = "playlist"
    CHANNEL = "channel"
    FILE = "file"


# سایت‌هایی که خروجی‌شون صوته (فایل صوتی با تگ و کاور فرستاده می‌شه، نه منوی کیفیت ویدیو)
AUDIO_SITE_TYPES = (
    SiteType.SPOTIFY, SiteType.YOUTUBE_MUSIC, SiteType.SOUNDCLOUD, SiteType.APPLE_MUSIC,
    SiteType.APPLE_PODCASTS, SiteType.DEEZER, SiteType.TIDAL, SiteType.ANGHAMI,
    SiteType.AUDIOMACK, SiteType.CASTBOX, SiteType.RADIOJAVAN, SiteType.BANDCAMP,
    SiteType.MIXCLOUD,
)
# سایت‌هایی که متادیتا/صداشون با resolver خودمون (utils/music_sources) گرفته می‌شه،
# نه yt-dlp - کارت اطلاعات yt-dlp براشون فقط وقت تلف می‌کنه (Unsupported URL)
RESOLVER_AUDIO_SITE_TYPES = (
    SiteType.SPOTIFY, SiteType.APPLE_MUSIC, SiteType.APPLE_PODCASTS, SiteType.DEEZER,
    SiteType.TIDAL, SiteType.ANGHAMI, SiteType.AUDIOMACK, SiteType.CASTBOX, SiteType.RADIOJAVAN,
)


class LinkDetector:
    """شناسایی لینک و سایت"""

    # پسوندهای فایل اپلیکیشن/آرشیو که مستقیم دانلود می‌شن
    APP_EXTENSIONS = (
        '.apk', '.xapk', '.apks',          # اندروید
        '.exe', '.msi', '.msix',             # ویندوز
        '.dmg', '.pkg',                      # مک
        '.ipa',                              # iOS (sideload)
        '.deb', '.rpm', '.snap', '.flatpak', # لینوکس
        '.zip', '.rar', '.7z',               # آرشیو عمومی
        '.tar', '.tar.gz', '.tgz',
        '.tar.bz2', '.tar.xz', '.gz', '.xz',
        '.AppImage',                         # لینوکس پرتابل
    )

    # دامنه‌ی واقعی هر سایت. تشخیص فقط بر اساس hostname پارس‌شده‌ست (خودِ
    # دامنه یا زیردامنه‌ی واقعی‌ش) - نه substring تو کل URL، وگرنه هاست‌های
    # جعلیِ شبیه دامنه‌ی واقعی هم همون سایت تشخیص داده می‌شدن و با کشِ
    # لینک واقعی تصادم می‌کردن.
    HOSTS = {
        SiteType.YOUTUBE: ("youtube.com", "youtu.be"),
        SiteType.YOUTUBE_MUSIC: ("music.youtube.com",),
        SiteType.SPOTIFY: ("spotify.com", "spotify.link", "spoti.fi", "spotify.app.link"),
        SiteType.SOUNDCLOUD: ("soundcloud.com",),
        SiteType.APPLE_MUSIC: ("music.apple.com", "itunes.apple.com"),
        SiteType.APPLE_PODCASTS: ("podcasts.apple.com",),
        SiteType.DEEZER: ("deezer.com", "deezer.page.link", "link.deezer.com", "dzr.page.link"),
        SiteType.TIDAL: ("tidal.com",),
        SiteType.ANGHAMI: ("anghami.com", "anghami.app.link"),
        SiteType.AUDIOMACK: ("audiomack.com",),
        SiteType.CASTBOX: ("castbox.fm",),
        SiteType.RADIOJAVAN: ("radiojavan.com", "rj.app"),
        SiteType.BANDCAMP: ("bandcamp.com",),
        SiteType.MIXCLOUD: ("mixcloud.com",),
        SiteType.INSTAGRAM: ("instagram.com",),
        SiteType.TIKTOK: ("tiktok.com",),
        SiteType.TWITTER: ("twitter.com", "x.com"),
        SiteType.FACEBOOK: ("facebook.com",),
        SiteType.APARAT: ("aparat.com",),
        SiteType.VIMEO: ("vimeo.com",),
        SiteType.PINTEREST: ("pin.it",),
        SiteType.APKPURE: ("apkpure.com",),
        SiteType.GITHUB: ("github.com", "githubusercontent.com"),
        SiteType.PIXELDRAIN: ("pixeldrain.com",),
        SiteType.GOFILE: ("gofile.io",),
        SiteType.DROPBOX: ("dropbox.com",),
        SiteType.FILELU: ("filelu.com", "file.lu"),
        SiteType.MEDIAFIRE: ("mediafire.com",),
        SiteType.GOOGLE_DRIVE: ("drive.google.com",),
        SiteType.MEGA: ("mega.nz", "mega.co.nz"),
    }

    # دامنه‌هایی که خودشون host فایل با share-link هستن (نه لینک مستقیم فایل).
    # این‌ها باید قبل از چک پسوند بررسی بشن، چون مسیر لینک‌شون می‌تونه به یه
    # پسوند فایل واقعی (مثل .mp4) ختم بشه ولی خودِ لینک یه صفحه‌ی پیش‌نمایش/API
    # جداگونه‌ست، نه لینک مستقیم قابل GET زدن.
    _CLOUD_HOSTS = (
        SiteType.DROPBOX, SiteType.GOFILE, SiteType.PIXELDRAIN, SiteType.FILELU,
        SiteType.MEDIAFIRE, SiteType.GOOGLE_DRIVE, SiteType.MEGA,
    )

    @staticmethod
    def _host_matches(host: str, site_type: SiteType) -> bool:
        if site_type == SiteType.PINTEREST and LinkDetector.is_pinterest_host(host):
            return True
        return any(host_matches_domain(host, d) for d in LinkDetector.HOSTS.get(site_type, ()))

    @staticmethod
    def is_pinterest_host(host: str) -> bool:
        # pinterest با TLDهای کشوری - ولی نه هاست جعلی که pinterest فقط
        # یه برچسب وسطشه: پسوند بعد از pinterest یا یه برچسبه (com/de/fr)
        # یا فرم com.au/co.uk (برچسب دوم کد کشور دوحرفی).
        labels = host.split(".")
        if "pinterest" not in labels:
            return False
        i = labels.index("pinterest")
        prefix, suffix = labels[:i], labels[i + 1:]
        if len(prefix) > 1 or (prefix and not (2 <= len(prefix[0]) <= 3 and prefix[0].isalpha())):
            return False
        if len(suffix) == 1:
            return 2 <= len(suffix[0]) <= 3 and suffix[0].isalpha()
        if len(suffix) == 2:
            return suffix[0] in ("com", "co", "org", "net") and len(suffix[1]) == 2 and suffix[1].isalpha()
        return False

    @staticmethod
    def detect_site(url: str) -> SiteType:
        """تشخیص سایت از لینک - فقط بر اساس hostname واقعی، نه substring."""
        url_lower = url.lower().strip()
        host = parse_host(url_lower)
        try:
            parsed = urlparse(url_lower if "://" in url_lower else "https://" + url_lower)
            path = parsed.path or ""
        except ValueError:
            path = ""

        if is_streamtape_url(url_lower):
            return SiteType.STREAMTAPE

        # اول دامنه‌های cloud-host (بالاترین اولویت - قبل از چک پسوند)
        for site_type in LinkDetector._CLOUD_HOSTS:
            if LinkDetector._host_matches(host, site_type):
                return site_type

        if LinkDetector._is_direct_app_file(url_lower):
            return SiteType.DIRECT_FILE
        if LinkDetector._is_direct_audio(url_lower):
            return SiteType.DIRECT_AUDIO
        if LinkDetector._is_direct_video(url_lower):
            return SiteType.DIRECT_VIDEO

        if host_matches_domain(host, "youtu.be") or (
            host_matches_domain(host, "youtube.com") and path.startswith("/shorts/")
        ):
            return SiteType.YOUTUBE_SHORTS
        if host_matches_domain(host, "music.youtube.com"):
            return SiteType.YOUTUBE_MUSIC
        if host_matches_domain(host, "instagram.com") and re.search(r"/(?:reel|reels)(?:/|$)", path):
            return SiteType.INSTAGRAM_REEL

        for site_type in LinkDetector.HOSTS:
            if LinkDetector._host_matches(host, site_type):
                return site_type
        return SiteType.UNKNOWN

    @staticmethod
    def _is_direct_app_file(url: str) -> bool:
        """آیا لینک مستقیم به فایل اپلیکیشن یا آرشیو است"""
        clean = url.lower().split('?')[0].split('#')[0]
        return any(clean.endswith(ext.lower()) for ext in LinkDetector.APP_EXTENSIONS)

    @staticmethod
    def _is_direct_audio(url: str) -> bool:
        audio_ext = ('.mp3', '.wav', '.flac', '.aac', '.m4a', '.ogg', '.wma', '.opus')
        clean = url.lower().split('?')[0].split('#')[0]
        return clean.endswith(audio_ext)

    @staticmethod
    def _is_direct_video(url: str) -> bool:
        video_ext = ('.mp4', '.mkv', '.webm', '.avi', '.mov', '.flv', '.m3u8', '.ts')
        clean = url.lower().split('?')[0].split('#')[0]
        return clean.endswith(video_ext)

    @staticmethod
    def _is_direct_file(url: str) -> bool:
        """آیا لینک مستقیم به فایل است (صوتی، ویدیویی یا اپلیکیشن)"""
        return (
            LinkDetector._is_direct_audio(url)
            or LinkDetector._is_direct_video(url)
            or LinkDetector._is_direct_app_file(url)
        )

    @staticmethod
    def extract_id(url: str, site_type: SiteType) -> Optional[str]:
        """استخراج شناسه محتوا از لینک - فقط وقتی host واقعاً مال همون سایته."""
        host = parse_host(url)
        try:
            parsed = urlparse(url if "://" in url else "https://" + url)
        except ValueError:
            return None
        path = (parsed.path or "").lower()

        if site_type in (SiteType.YOUTUBE, SiteType.YOUTUBE_SHORTS):
            if host_matches_domain(host, "youtu.be"):
                seg = path.strip("/").split("/")[0]
                return seg or None
            if host_matches_domain(host, "youtube.com"):
                m = re.match(r"/(?:shorts|embed|live)/([\w-]+)", path)
                if m:
                    return m.group(1)
                from urllib.parse import parse_qs
                v = parse_qs(parsed.query).get("v", [None])[0]
                return v.lower() if v else None
            return None

        if site_type == SiteType.YOUTUBE_MUSIC:
            if not host_matches_domain(host, "music.youtube.com"):
                return None
            from urllib.parse import parse_qs
            v = parse_qs(parsed.query).get("v", [None])[0]
            return v.lower() if v else None

        if site_type == SiteType.SPOTIFY:
            if not host_matches_domain(host, "spotify.com"):
                return None
            m = re.match(r"/(?:intl-[\w-]+/)?(?:track|playlist|album)/([A-Za-z0-9]+)", parsed.path or "")
            return m.group(1) if m else None

        if site_type == SiteType.SOUNDCLOUD:
            return url if host_matches_domain(host, "soundcloud.com") else None

        if site_type in (SiteType.INSTAGRAM, SiteType.INSTAGRAM_REEL):
            if not host_matches_domain(host, "instagram.com"):
                return None
            m = re.search(r"/(?:p|reel|reels|tv)/([a-z0-9_-]+)", path)
            return m.group(1) if m else None

        if site_type == SiteType.TIKTOK:
            if not host_matches_domain(host, "tiktok.com"):
                return None
            m = re.search(r"/@\w+/video/(\d+)", path) or re.match(r"/(\d+)", path)
            return m.group(1) if m else None

        if site_type == SiteType.APARAT:
            if not host_matches_domain(host, "aparat.com"):
                return None
            m = re.match(r"/v/([a-z0-9]+)", path)
            return m.group(1) if m else None

        return None

    @staticmethod
    def is_playlist(url: str, site_type: SiteType) -> bool:
        """آیا لینک برای پلی‌لیست است - با چک host واقعی."""
        host = parse_host(url)
        try:
            path = (urlparse(url if "://" in url else "https://" + url).path or "").lower()
        except ValueError:
            return False

        if site_type == SiteType.YOUTUBE:
            return host_matches_domain(host, "youtube.com") and path.rstrip("/") == "/playlist"
        if site_type == SiteType.SPOTIFY:
            return host_matches_domain(host, "spotify.com") and "/playlist/" in path
        if site_type == SiteType.SOUNDCLOUD:
            return host_matches_domain(host, "soundcloud.com") and "/sets/" in path
        if site_type == SiteType.APPLE_MUSIC:
            return host_matches_domain(host, "music.apple.com") and "/playlist/" in path
        return False

    @staticmethod
    def get_content_type(site_type: SiteType, is_playlist: bool = False) -> ContentType:
        """نوع محتوا را تعیین کن"""
        if is_playlist:
            return ContentType.PLAYLIST

        if site_type in AUDIO_SITE_TYPES or site_type == SiteType.DIRECT_AUDIO:
            return ContentType.AUDIO

        if site_type in (SiteType.YOUTUBE, SiteType.YOUTUBE_SHORTS,
                         SiteType.INSTAGRAM, SiteType.INSTAGRAM_REEL,
                         SiteType.TIKTOK, SiteType.APARAT, SiteType.VIMEO,
                         SiteType.DIRECT_VIDEO, SiteType.STREAMTAPE):
            return ContentType.VIDEO

        if site_type in (SiteType.GITHUB, SiteType.DIRECT_FILE, SiteType.APKPURE,
                         SiteType.PIXELDRAIN, SiteType.GOFILE, SiteType.DROPBOX,
                         SiteType.FILELU, SiteType.MEDIAFIRE, SiteType.GOOGLE_DRIVE,
                         SiteType.MEGA):
            return ContentType.FILE

        return ContentType.VIDEO

    DISPLAY_INFO = {
        SiteType.YOUTUBE: ("🎬", "یوتیوب"),
        SiteType.YOUTUBE_MUSIC: ("🎵", "یوتیوب میوزیک"),
        SiteType.YOUTUBE_SHORTS: ("🎬", "یوتیوب شورتز"),
        SiteType.SPOTIFY: ("🎧", "اسپاتیفای"),
        SiteType.SOUNDCLOUD: ("☁️", "ساندکلاود"),
        SiteType.APPLE_MUSIC: ("🍎", "اپل میوزیک"),
        SiteType.APPLE_PODCASTS: ("🎙", "اپل پادکست"),
        SiteType.DEEZER: ("🎧", "دیزر"),
        SiteType.TIDAL: ("🌊", "تایدال"),
        SiteType.ANGHAMI: ("🎶", "انغامی"),
        SiteType.AUDIOMACK: ("🎧", "آدیومک"),
        SiteType.CASTBOX: ("🎙", "کست‌باکس"),
        SiteType.RADIOJAVAN: ("📻", "رادیوجوان"),
        SiteType.BANDCAMP: ("💿", "بندکمپ"),
        SiteType.MIXCLOUD: ("☁️", "میکس‌کلاد"),
        SiteType.INSTAGRAM: ("📸", "اینستاگرام"),
        SiteType.INSTAGRAM_REEL: ("🎞", "اینستاگرام ریلز"),
        SiteType.TIKTOK: ("🎶", "تیک‌تاک"),
        SiteType.TWITTER: ("🐦", "توییتر / X"),
        SiteType.FACEBOOK: ("📘", "فیسبوک"),
        SiteType.APARAT: ("📺", "آپارات"),
        SiteType.VIMEO: ("🎥", "ویمیو"),
        SiteType.PINTEREST: ("📌", "پینترست"),
        SiteType.APKPURE: ("🤖", "APKPure"),
        SiteType.GITHUB: ("🐙", "گیت‌هاب"),
        SiteType.PIXELDRAIN: ("💧", "Pixeldrain"),
        SiteType.GOFILE: ("📁", "Gofile"),
        SiteType.DROPBOX: ("📦", "Dropbox"),
        SiteType.FILELU: ("🗂", "FileLu"),
        SiteType.MEDIAFIRE: ("🔥", "MediaFire"),
        SiteType.GOOGLE_DRIVE: ("🇬", "Google Drive"),
        SiteType.MEGA: ("☁️", "MEGA"),
        SiteType.STREAMTAPE: ("📼", "Streamtape"),
        SiteType.DIRECT_AUDIO: ("🎼", "فایل صوتی مستقیم"),
        SiteType.DIRECT_VIDEO: ("🎞", "فایل ویدیویی مستقیم"),
        SiteType.DIRECT_FILE: ("📦", "فایل مستقیم (APK/EXE/ZIP/...)"),
    }

    @staticmethod
    def get_display_name(url: str, site_type: "SiteType") -> str:
        """
        اسم نمایشی + ایموجی سایت رو برمی‌گردونه.
        اگه سایت جزو لیست شناخته‌شده‌ها نبود (UNKNOWN)، به‌جای رد کردن،
        از خود دامنه‌ی لینک یه اسم عمومی می‌سازه تا 'download all' واقعی باشه.
        """
        info = LinkDetector.DISPLAY_INFO.get(site_type)
        if info:
            emoji, name = info
            return f"{emoji} {name}"

        try:
            parsed = urlparse(url if '://' in url else f"http://{url}")
            domain = parsed.netloc or parsed.path.split('/')[0]
            domain = domain.replace('www.', '')
        except Exception:
            domain = "لینک عمومی"

        return f"🔗 {domain or 'لینک عمومی'}"

    @staticmethod
    def extract_url(text: str) -> Optional[str]:
        """
        فقط خودِ لینک رو از وسط متن پیام بیرون می‌کشه (مثلاً وقتی کاربر یه توضیح
        قبل یا بعد لینک هم می‌نویسه: 'ایول\nhttps://instagram.com/...').
        اگه هیچ لینکی تو متن نبود None برمی‌گرده.
        """
        # # هم جزو لینکه: کلید رمزگشایی MEGA بعد از # میاد و بدون اون لینک بی‌مصرفه
        url_pattern = r'http[s]?://(?:[a-zA-Z]|[0-9]|[#$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'
        match = re.search(url_pattern, text)
        if match:
            return match.group(0).strip().rstrip('.,)\u200c')

        bare_domain_pattern = r'[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+\.[a-zA-Z]{2,}(/\S*)?'
        match = re.search(bare_domain_pattern, text.strip())
        if match:
            return match.group(0).strip().rstrip('.,)\u200c')

        return None

    @staticmethod
    def extract_urls(text: str) -> list[str]:
        """همه‌ی لینک‌های متن (برای پیام‌های گروهی چندلینکه مثل اطلاعیه‌ها)."""
        url_pattern = r'http[s]?://(?:[a-zA-Z]|[0-9]|[#$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'
        urls = [u.strip().rstrip('.,)\u200c') for u in re.findall(url_pattern, text)]
        if urls:
            return urls
        single = LinkDetector.extract_url(text)
        return [single] if single else []

    @staticmethod
    def is_downloadable_link(url: str) -> bool:
        """آیا این لینک واقعاً یه محتوای قابل دانلوده (نه صفحه‌ی پروفایل/کانال/
        اطلاعیه)؟ برای گروه‌ها: بات فقط به این‌ها جواب می‌ده و بقیه‌ی لینک‌ها
        (کانال بله، دعوت تلگرام، سایت دانشگاه، پروفایل اینستا و...) رو کاملاً
        نادیده می‌گیره. تو پیوی این فیلتر اعمال نمی‌شه (download-all با yt-dlp)."""
        site = LinkDetector.detect_site(url)
        if site == SiteType.UNKNOWN:
            return False
        try:
            parsed = urlparse(url if "://" in url else "https://" + url)
            path = (parsed.path or "").lower()
            query = parsed.query or ""
        except ValueError:
            return False
        segments = [s for s in path.split("/") if s]

        if site in (SiteType.INSTAGRAM, SiteType.INSTAGRAM_REEL):
            return bool(re.search(r"/(?:p|reel|reels|tv|stories)/[^/]+", path))
        if site in (SiteType.YOUTUBE, SiteType.YOUTUBE_SHORTS, SiteType.YOUTUBE_MUSIC):
            return bool(
                "v=" in query or "list=" in query
                or re.search(r"/(?:shorts|live|embed|playlist)/?", path)
                or (segments and host_matches_domain(parse_host(url), "youtu.be"))
            )
        if site == SiteType.SPOTIFY:
            return bool(re.search(r"/(?:track|album|playlist|episode|show)/", path)) or not segments
        if site == SiteType.SOUNDCLOUD:
            return len(segments) >= 2  # /artist/track یا /artist/sets/name؛ پروفایل تک‌بخشی نه
        if site == SiteType.APPLE_MUSIC:
            return bool(re.search(r"/(?:album|song|playlist|music-video)/", path))
        if site == SiteType.TIKTOK:
            return "/video/" in path or "/photo/" in path or len(segments) == 1
        if site == SiteType.TWITTER:
            return "/status/" in path
        if site == SiteType.FACEBOOK:
            return bool(re.search(r"/(?:watch|reel|reels|videos|share|photo|story)/?", path)) or "v=" in query
        if site == SiteType.APARAT:
            return path.startswith("/v/")
        if site == SiteType.VIMEO:
            return bool(segments and segments[-1].isdigit())
        if site == SiteType.PINTEREST:
            return "/pin/" in path or host_matches_domain(parse_host(url), "pin.it")
        # فایل مستقیم و هاست‌های اشتراک فایل و بقیه‌ی سایت‌های شناخته‌شده
        return True

    @staticmethod
    def find_group_download_url(text: str) -> Optional[str]:
        """اولین لینک قابل دانلود تو متن پیام گروه؛ اگه هیچ‌کدوم نبود None
        یعنی بات باید ساکت بمونه."""
        for url in LinkDetector.extract_urls(text):
            if LinkDetector.is_downloadable_link(url):
                return url
        return None

    @staticmethod
    def is_valid_url(text: str) -> bool:
        """آیا متن یک لینک معتبر است"""
        # # هم جزو لینکه: کلید رمزگشایی MEGA بعد از # میاد و بدون اون لینک بی‌مصرفه
        url_pattern = r'http[s]?://(?:[a-zA-Z]|[0-9]|[#$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+'

        if re.search(url_pattern, text):
            return True

        bare_domain_pattern = r'^[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)+\.[a-zA-Z]{2,}(/\S*)?$'
        if re.match(bare_domain_pattern, text.strip()):
            return True

        return False


def detect_link(text: str) -> tuple[SiteType, ContentType]:
    """
    شناسایی سایت و نوع محتوا

    بازگشت: (SiteType, ContentType)
    """
    detector = LinkDetector()

    site = detector.detect_site(text)
    is_pl = detector.is_playlist(text, site)
    content = detector.get_content_type(site, is_pl)

    return site, content
