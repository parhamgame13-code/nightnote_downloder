# 🤖 ربات دانلودر گروپی

ربات تلگرامی پیشرفته برای دانلود محتوا از یوتیوب، اسپاتیفای، اینستاگرام، تیک‌تاک و بیش از 1800+ سایت دیگر!

## 🚀 نصب روی VPS خودت با یک خط

روی سرور تازه‌ی **Ubuntu 22.04 / 24.04** یا **Debian 12** (با روت، یا کاربری که sudo داره) فقط همین رو بزن:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/install.sh)
```

> ⚠️ **قبل از روشن‌شدن این نسخه، بات قدیمی روی Hostless رو خاموش کن.** تلگرام اجازه نمی‌ده یه توکن
> هم‌زمان دو جا پیام بگیره (خطای `Conflict`)؛ اگه هر دو روشن باشن هیچ‌کدوم درست کار نمی‌کنه.

**فقط این‌ها رو می‌پرسه** (بقیه‌ش خودکاره):

| سؤال | توضیح |
|------|-------|
| `BOT_TOKEN` | توکن بات از [@BotFather](https://t.me/BotFather) — موقع تایپ دیده نمی‌شه و آنلاین چک می‌شه |
| `ADMIN_IDS` | آی‌دی عددی تلگرام ادمین — Enter = `8263223680` (چندتا با کاما) |
| `VAULT_CHAT_ID` | آی‌دی کانال خصوصی انبار، شبیه `-1001234567890` (اختیاری؛ بات باید ادمین کانال باشه) |
| `CHANNEL_USERNAME` | کانالی که بات معرفی می‌کنه — Enter = `NightNote_official`، `-` = هیچ |
| `api_id` / `api_hash` | اختیاری، از [my.telegram.org](https://my.telegram.org) — Enter = جفت عمومی تلگرام |

**خودش نصب می‌کنه:** Python + venv (اگه Python سیستم مثل Debian 12 باگ typing داشته باشه، Python 3.12 مستقل جدا)، ffmpeg، Node.js v22 (رانتایم JS برای yt-dlp/یوتیوب)، Redis،
**Local Bot API Server** (آپلود تا ۲ گیگ)، سرویس‌های systemd (بات + ورکر دانلود + beat) که موقع بوت
خودکار بالا میان و بعد از کرش خودشون ری‌استارت می‌شن، logrotate و آپدیت هفتگی yt-dlp.
هیچ ترفند هاست رایگانی روشن نیست (نه سقف ۲۰۰ مگ، نه LITE_MODE)؛ محدودیت‌ها از دیسک واقعی سرور میان.
اگه توکن اشتباه باشه، نصب‌کننده همون اول با پیام فارسی می‌گه و بات هم تو حلقه‌ی ری‌استارت نمی‌افته.

**دستور `nightnote` (بعد از نصب):**

```bash
nightnote status            # وضعیت سرویس‌ها + آخرین خطا
nightnote logs              # لاگ زنده‌ی بات   (nightnote logs worker | beat | api | all)
sudo nightnote restart      # ری‌استارت
sudo nightnote update       # آپدیت به آخرین نسخه (‎.env و دیتابیس حفظ می‌شن)
sudo nightnote config       # عوض‌کردن توکن / ادمین / انبار / کانال
sudo nightnote uninstall    # حذف سرویس‌ها (--purge = پاک‌کردن کامل با دیتابیس)
```

**آپدیت:** `sudo nightnote update` — یا همون دستور نصب رو دوباره بزن؛ بار دوم هیچی نمی‌پرسه، فقط
`git pull` + وابستگی‌ها + migration + ری‌استارت. تنظیمات (`/opt/downloader_bot/.env`) و دیتابیس
(`/var/lib/downloader_bot/bot.db`) دست نمی‌خورن. برای تغییر جواب‌ها: `--reconfigure`.

**لاگ‌ها:** `nightnote logs` یا مستقیم `tail -f /opt/downloader_bot/logs/run_bot.log`
(ورکر: `run_worker-1.log`، Local Bot API: `journalctl -u telegram-bot-api -f`).

**کوکی یوتیوب / اینستاگرام:** تو تلگرام به بات `/admin` بده ← دکمه‌ی **🍪** ← فایل `cookies.txt`
(فرمت Netscape، از افزونه‌ی «Get cookies.txt LOCALLY» روی مرورگری که لاگینه) رو بفرست. فایل تو
`/opt/downloader_bot/cookies/cookies.txt` ذخیره می‌شه و برای همه‌ی سایت‌ها استفاده می‌شه؛ ری‌استارت لازم نیست.

**بدون سؤال (اسکریپت/اتوماسیون):**

```bash
curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/install.sh | sudo env \
  BOT_TOKEN="123456:ABC..." ADMIN_IDS="8263223680" VAULT_CHAT_ID="-100..." CHANNEL_USERNAME="NightNote_official" \
  NONINTERACTIVE=1 bash
```

گزینه‌های دیگه (بعد از دستور): `--advanced` (PostgreSQL، لینک مستقیم، گروه‌های مجاز، فایل کوکی)،
`--warp`، `--geo-proxy URL`، `--workers N`، `--bot-api binary|source|docker|off`، `--dry-run`،
`--uninstall [--purge]`. همه‌ی متغیرهای `.env` با توضیح: [`.env.example`](.env.example).

---

---

## 📁 نقشه‌ی پروژه

```
nightnote_downloder/
├── bot/  db/  utils/  worker/  webserver/  migrations/   ← کد اصلی
├── install.sh                                           ← 🚀 نصب یک‌خطی
├── tests/                                               ← تست‌ها
├── deploy/                                              ← 🚀 استقرار
│   ├── deploy.sh                                        ←   نصب/آپدیت (install.sh همین رو اجرا می‌کنه)
│   ├── nightnote  uninstall.sh                          ←   دستور مدیریت + حذف
│   ├── setup_downloader_bot.sh                          ←   نصب/تعمیر
│   ├── free_host.sh                                     ←   فقط هاست رایگان (--mode free-hostless|serv00)
│   └── systemd/                                         ←   unit های سرویس
├── docs/                                                ← 📚 مستندات
│   ├── INDEX.md  QUICKSTART.md  DEPLOYMENT.md
│   ├── PROJECT_STRUCTURE.md  COMPLETE_SUMMARY.md
│   └── CHANGELOG.md  replit.md
├── requirements.txt  requirements-dev.txt
├── Dockerfile  docker-compose.yml
├── alembic.ini  pytest.ini  ruff.toml
└── .env.example
```

### ⚡ نصب سریع روی سرور (یک دستور) — حالت عادی (normal)

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/install.sh)
```

**فارسی:** برای یه VPS معمولیِ خریده‌شده (Ubuntu 22.04+/Debian 12+ با روت). پیش‌فرض همین حالت
`normal` ـه: پایتون/venv، ffmpeg، Redis، Deno (برای yt-dlp)، **Local Bot API Server به‌صورت سرویس
systemd** (آپلود تا ۲ گیگ، `MAX_FILE_SIZE_MB=2000`)، سرویس‌های جدای بات + ورکر(ها) + beat،
logrotate و آپدیت هفتگی yt-dlp. `BOT_TOKEN`، `ADMIN_IDS` و `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`
(از [my.telegram.org](https://my.telegram.org)) رو می‌پرسه. هیچ ترفند هاست رایگانی (LITE_MODE، سقف
۱۵۰ مگ، رله‌ی توکن، اسنپ‌شات Redis، WARP) تو این حالت نیست؛ اونا فقط با فلگ صریح:

```bash
... | sudo bash -s -- --warp                 # اختیاری: WARP برای بات‌چک یوتیوب
... | sudo bash -s -- --geo-proxy socks5h://host:port   # اختیاری: پراکسی سایت‌های منطقه‌ای
... | sudo bash -s -- --bot-api source       # build از سورس به‌جای باینری رسمی
bash deploy/free_host.sh --mode free-hostless   # فقط هاست رایگان Hostless
bash deploy/free_host.sh --mode serv00          # فقط Serv00 (ورکر دوم، بدون polling)
```

**English:** One command on a normal root VPS (Ubuntu/Debian). Default `--mode normal` installs
all deps, runs the local Telegram Bot API server as a systemd service (2 GB uploads), the bot,
download workers and beat as separate systemd units, log rotation and a weekly yt-dlp update.
Free-host workarounds are never applied unless you pass `--mode free-hostless` or `--mode serv00`.
Re-running the command updates in place. Details: [`deploy/README.md`](deploy/README.md)

### 📚 مستندات

| موضوع | فایل |
|-------|------|
| شاخص کل | [`docs/INDEX.md`](docs/INDEX.md) |
| شروع سریع | [`docs/QUICKSTART.md`](docs/QUICKSTART.md) |
| استقرار | [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) |
| اسکریپت‌های deploy | [`deploy/README.md`](deploy/README.md) |
| ساختار فایل‌ها | [`docs/PROJECT_STRUCTURE.md`](docs/PROJECT_STRUCTURE.md) |
| تغییرات | [`docs/CHANGELOG.md`](docs/CHANGELOG.md) |

---

## ✨ ویژگی‌ها

✅ **دریافت لینک در گروپ یا خصوصی** - لینک رو بفرستید تا خودکار دانلود شود
✅ **اطلاعات کامل موسیقی** - هنرمند، آلبوم، مدت زمان، پوستر
✅ **انتخاب کیفیت** - انتخاب بین کیفیت‌های مختلف ویدیو
✅ **پشتیبانی پلی‌لیست** - دانلود چندین ویدیو (از طریق yt-dlp)
✅ **کش هوشمند** - عدم دانلود تکراری، ارسال فوری از کش
✅ **آمار روزانه** - تعداد دانلود، حجم، سایت محبوب
✅ **پاک‌سازی خودکار چت** - پیام «در حال دانلود» بعد از اتمام کار پاک می‌شه
✅ **ریپلای + ری‌اکشن** - فایل به پیام اصلی کاربر ریپلای می‌شه، موفقیت 👍 و شکست 👎
✅ **دکمه‌ی تلاش دوباره** - رو خطاها یه دکمه‌ی retry هست
✅ **معرفی خودکار در گروه** - وقتی بات به گروه اضافه می‌شه خودش رو معرفی می‌کنه
✅ **استخراج لینک از متن آزاد** - اگه کاربر قبل/بعد لینک یه توضیح هم بنویسه، مشکلی نیست
✅ **پشتیبانی 1800+ سایت** - با yt-dlp، به‌علاوه‌ی یه اسکرپر جدا برای APKPure
✅ **تنظیمات شخصی هر کاربر** - `/settings`: thumbnail دلخواه، افکت اسپویلر، ارسال به‌صورت فایل/سند، تغییر نام فایل (برای لینک‌های مستقیم/فایل‌های غیرپلتفرمی)، اسکرین‌شات پیش‌نمایش، timezone
✅ **پلی‌لیست ساندکلاود** - لینک یه ست (`soundcloud.com/.../sets/...`) رو بفرست، تک‌تک آهنگ‌هاش جدا دانلود و فرستاده می‌شن (دقیقاً مثل پلی‌لیست/آلبوم اسپاتیفای)
✅ **هشدار حجم قبل از دانلود** - برای لینک‌های فایل مستقیم (گوفایل/دراپ‌باکس/...)، اگه حجم بالای سقف تنظیم‌شده بود، قبل از دانلود تاییدیه می‌گیره
✅ **نمایش جایگاه صف** - وقتی چند دانلود هم‌زمان در جریانه، به کاربر نشون داده می‌شه
✅ **پاک‌سازی خودکار جاب‌های زامبی** - دانلودهایی که به‌خاطر کرش worker گیر کردن، خودکار بعد از مدتی FAILED می‌شن
✅ **کارت اطلاعات قبل از دانلود** - پلتفرم، صاحب پست (اسم/هندل)، تاریخ، عنوان، کپشن (کوتاه‌شده)، بازدید/لایک/کامنت و مدت؛ با دو دکمه‌ی «🎬 دانلود ویدیو» (همون منوی کیفیت/کش/لینک مستقیم) و «🎵 فقط آهنگ»
✅ **🎵 فقط آهنگ (MP3 192k)** - ویدیو دانلود و با ffmpeg صداش جدا می‌شه؛ برای تیک‌تاک/ریلز خیلی مطمئن‌تر از مانیفست‌های صوتی جدا
✅ **ضدبات یوتیوب (POT provider)** - پلاگین `bgutil-ytdlp-pot-provider` + سرویس کناری (docker-compose/deploy.sh)؛ اگه سرویس در دسترس نباشه بی‌خطره
✅ **رفع 403/404** - impersonate کروم (وقتی curl_cffi نصبه) + هدر Referer برابر origin خودِ لینک
✅ **عضویت اجباری چندکاناله** - افزودن/حذف/لیست، سوییچ سراسری، دکمه‌ی «✅ عضو شدم»؛ ادمین‌ها چک نمی‌شن، کانالی که بات توش ادمین نیست کسی رو قفل نمی‌کنه، لینک دعوت خصوصی فقط تو دکمه
✅ **سقف دانلود روزانه** - پیش‌فرض ۳۰، قابل‌تنظیم از پنل ادمین؛ کاربرهای ⭐️ پرمیوم بی‌سقف
✅ **پشتیبانی** - کاربر با دکمه‌ی 🆘 به ادمین پیام می‌ده؛ همه‌ی پیام‌ها ذخیره می‌شن و ادمین از پنل دیده‌نشده‌ها رو می‌بینه
✅ **دکمه‌های رنگی** - `style` (success/primary/danger) با فال‌بک خودکار بدون رنگ اگه Bot API ردش کنه
✅ **پایداری** - جاروی ۱۵ دقیقه‌ای فایل‌های موقت یتیم (> ۴۵ دقیقه)، چک فضای آزاد قبل از هر دانلود + هشدار به ادمین، healthcheck و mem_limit در docker-compose
✅ **بخش ۱۸+ (اختیاری، پیش‌فرض خاموش)** - Pornhub، XVideos، XNXX، XHamster، RedTube، YouPorn، SpankBang، Eporner و ... از طریق yt-dlp؛ فقط تو چت خصوصی، با تأیید یک‌باره‌ی «۱۸+» برای هر کاربر، بدون کش مشترک بین کاربرها؛ حجم مثل بقیه‌ی بات (سقف عادی + لینک مستقیم)

### 👑 پنل ادمین
- `/stats` - آمار امروز
- `/topsites` - پرکاربردترین سایت‌ها (کل تاریخچه) + دامنه‌هایی که «unknown» تشخیص داده شدن
- `/userinfo <telegram_id>` (یا ریپلای رو پیام فوروارد شده‌ی کاربر) - breakdown سایت‌های یه کاربر خاص
- `/broadcast` - پیام همگانی به همه‌ی کاربرها یا فقط فعال‌های ۷ روز اخیر
- `/toggle` - روشن/خاموش کردن کلی بات
- `/admin` - پنل یکپارچه: 🔧 حالت تعمیر، 📢 عضویت اجباری، 🔢 سقف روزانه، 🍪 آپلود cookies.txt، 📮 پیام‌های پشتیبانی، 🔞 بخش ۱۸+
- `/maintenance` - حالت تعمیر (فقط ادمین‌ها رد می‌شن)
- `/setlimit <n>` - سقف دانلود روزانه (۰ = بی‌سقف)
- `/premium <id>` / `/unpremium <id>` - کاربر پرمیوم (بدون سقف روزانه)
- `/support` - پیام‌های پشتیبانی دیده‌نشده
- `/adult` - روشن/خاموش بخش ۱۸+
- `/forcejoin` - مدیریت کانال‌های عضویت اجباری (+ سوییچ سراسری)

### 🔐 امنیت
- چک مالکیت رو دکمه‌های حساس (لغو/تلاش‌دوباره/تغییر کیفیت/تغییر نام) - جلوگیری از دستکاری دانلود کاربر دیگه با حدس زدن job_id
- فیلتر SSRF - رد کردن لینک‌هایی که به IP داخلی/لوکال سرور اشاره می‌کنن

### 🌐 سایت‌های تست‌شده و پشتیبانی‌شده

| سایت | نوع محتوا |
|------|-----------|
| یوتیوب (ویدیو/شورتز/موزیک) | ویدیو + کیفیت‌های مختلف، صوت |
| اینستاگرام (پست/ریلز) | ویدیو (نیاز به کوکی لاگین‌شده) |
| تیک‌تاک | ویدیو |
| اسپاتیفای، ساندکلاود، اپل‌میوزیک | صوت (اسپاتیفای و ساندکلاود: پلی‌لیست/آلبوم هم پشتیبانی می‌شه - هر ترک جدا فرستاده می‌شه؛ اسپاتیفای: زنجیره‌ی منبع یوتیوب → ساندکلاود → پیش‌نمایش رسمی ۳۰ ثانیه‌ای) |
| آپارات | ویدیو + پلی‌لیست |
| Pinterest (و `pin.it`) | عکس یا ویدیو - خودکار تشخیص داده می‌شه |
| APKPure | فایل APK (اسکرپینگ صفحه، نه yt-dlp) |
| گیت‌هاب / لینک مستقیم فایل | دانلود مستقیم (apk/exe/zip/mp3/mp4/...) |
| توییتر/X | اسکرپر اختصاصی (`utils/twitter_downloader.py`, GraphQL داخلی X)، نه yt-dlp |
| فیسبوک، ویمیو | از طریق yt-dlp (تست کامل نشده) |

⚠️ **APKMirror فعلاً پشتیبانی نمی‌شه** - سایتش لایه‌ی ضد-بات و توکن پویا داره که نیاز به کار بیشتری داره.

## 🔧 فناوری

| بخش | فناوری |
|-----|--------|
| فریم‌ورک | `aiogram 3.29.1` |
| دانلود | `yt-dlp 2026.7.4` + `httpx 0.28.1` + `curl_cffi 0.15.0` (برای توییتر/پینترست اسکرپر اختصاصی داریم، نه yt-dlp) |
| صف کار | `Celery 5.6.3` + `Redis` (کلاینت پایتون: `redis-py` <8.0 - نسخه‌ی 8 هنوز تست نشده) |
| دیتابیس | `SQLite` / `PostgreSQL` |
| ORM | `SQLAlchemy 2.0.51` (async) + `alembic 1.18.5` (فعلاً فعال نشده، پایین‌تر توضیح داده شده) |
| لاگینگ | `loguru 0.7.3` |
| سرور | Python 3.11+

## 📦 نصب

### 1. Clone کردن پروژه
```bash
git clone <repo>
cd downloader_bot
```

### 2. محیط مجازی
```bash
python -m venv venv
source venv/bin/activate  # Linux/Mac
# یا
venv\Scripts\activate  # Windows
```

### 3. نصب وابستگی‌ها
```bash
pip install -r requirements.txt
```

### 4. تنظیمات
```bash
cp .env.example .env
# .env را ویرایش کنید و BOT_TOKEN خود را وارد کنید
nano .env
```

### 5. دیتابیس
```bash
# SQLite خودکار ایجاد می‌شود
alembic upgrade head
```


### 6. Redis (اختیاری برای Celery)
```bash
# Redis را نصب و اجرا کنید
# Ubuntu/Debian:
sudo apt-get install redis-server
sudo systemctl start redis-server

# macOS:
brew install redis
brew services start redis

# یا Docker:
docker run -d -p 6379:6379 redis:latest
```

## 🚀 اجرا

### روش 1: ساده (بدون Celery - برای تست)
```bash
python -m bot.main
```

### روش 2: با Celery (پروداکشن)

**ترمینال 1 - بات:**
```bash
python -m bot.main
```

**ترمینال 2 - Worker:**
```bash
celery -A worker.celery_app worker --loglevel=info -Q download,upload,default --pool=solo
```

**ترمینال 3 - Scheduler (اختیاری):**
```bash
celery -A worker.celery_app beat --loglevel=info
```

## 📋 دستورات بات

| دستور | توضیح |
|-------|-------|
| `/start` | شروع بات |
| `/help` | راهنما (منوی تنظیمات بات) |
| `/settings` | تنظیمات شخصی (thumbnail، اسپویلر، حالت سند، رنیم، timezone) |
| `/history` | 📋 تاریخچه‌ی ۱۰ دانلود آخر تو (با وضعیت و تاریخ به وقت خودت) |
| `/set_thumb` | تنظیم thumbnail دلخواه برای فایل‌ها |
| `/cancel` | لغو هر حالت انتظاریِ در جریان |
| `لینک` | دانلود فایل |

### دستورات فقط-ادمین
| دستور | توضیح |
|-------|-------|
| `/stats` | آمار امروز |
| `/topsites` | پرکاربردترین سایت‌ها + دامنه‌های unknown |
| `/userinfo <id>` | اطلاعات و breakdown سایت‌های یه کاربر خاص |
| `/ban <id> [دلیل]` | 🚫 بن کاربر (یا ریپلای روی پیام فورواردشده‌ش) - بن‌شده‌ها نمی‌تونن دانلود کنن |
| `/unban <id>` | ✅ رفع بن کاربر |
| `/broadcast` | پیام همگانی |
| `/toggle` | روشن/خاموش کلی بات |
| `/admin` | 🛠 پنل ادمین (تعمیر، عضویت اجباری، سقف روزانه، کوکی، پشتیبانی، ۱۸+) |
| `/maintenance` | 🔧 حالت تعمیر روشن/خاموش |
| `/setlimit <n>` | 🔢 سقف دانلود روزانه (۰ = بی‌سقف) |
| `/premium <id>` · `/unpremium <id>` | ⭐️ پرمیوم کردن/برداشتن |
| `/support` | 📮 پیام‌های پشتیبانی دیده‌نشده |
| `/adult` | 🔞 بخش ۱۸+ روشن/خاموش (پیش‌فرض خاموش) |

## 🎯 نحوه کار

### گروپ
1. **لینک فرستادن** - در گروپ یا چت خصوصی لینک ارسال کنید
2. **شناسایی** - بات نوع محتوا را تشخیص می‌دهد
3. **استخراج اطلاعات** - متادیتا (عنوان، هنرمند، آلبوم) استخراج می‌شود
4. **دانلود** - فایل به صورت موازی دانلود می‌شود
5. **ارسال** - فایل به گروپ یا چت شما ارسال می‌شود

### موسیقی
```
📌 عنوان: کوچه باغ
👤 هنرمند: بابک جهانبخش
💿 آلبوم: شاهراه
⏱ مدت: 04:32
```

## ⚙️ تنظیمات

### تنظیمات پایه (.env)

```env
BOT_TOKEN=YOUR_TOKEN
ADMIN_IDS=123,456,789
MAX_DAILY_DOWNLOADS=50
MAX_FILE_SIZE_MB=2000
```

### تنظیمات دینامیک (پنل ادمین)
- حداکثر دانلود روزانه
- حداکثر حجم فایل
- لیست ادمین‌ها
- فعال/غیرفعال کیفیت‌ها

## 🔒 امنیت

- ✅ ریل‌تایم throttle (آنتی‌فلاد)
- ✅ محدودیت روزانه برای هر کاربر
- ✅ بن کاربران مشکوک
- ✅ لاگ کامل تمام عملیات
- ✅ حذف فایل‌های موقت خودکار + پاک‌سازی جاب‌های زامبی
- ✅ چک مالکیت رو دکمه‌های حساس (جلوگیری از دستکاری job_id کاربر دیگه)
- ✅ فیلتر SSRF (رد کردن لینک به IP داخلی سرور)

## 📊 آمار و گزارش

```
📈 آمار امروز:
   ✅ دانلود موفق: 42
   ❌ دانلود ناموفق: 2
   💾 حجم کل: 1024 MB
   👥 کاربران: 156
   🔝 محبوب‌ترین: یوتیوب
```

## 🛠️ دیباگینگ

لاگ‌ها در `logs/bot.log` ذخیره می‌شوند.

### تنظیم سطح لاگینگ
```env
LOG_LEVEL=DEBUG  # برای دیباگینگ
LOG_LEVEL=INFO   # برای معمولی
```

### نمایش لاگ‌های Celery
```bash
celery -A worker.celery_app worker --loglevel=debug
```

## 🚀 استقرار

### systemd (Linux)

1. فایل service ایجاد کنید:
```bash
sudo nano /etc/systemd/system/downloader-bot.service
```

2. محتوا:
```ini
[Unit]
Description=Downloader Bot
After=network.target

[Service]
Type=simple
User=your_user
WorkingDirectory=/path/to/downloader_bot
ExecStart=/path/to/venv/bin/python -m bot.main
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

3. اجرا:
```bash
sudo systemctl enable downloader-bot
sudo systemctl start downloader-bot
sudo systemctl status downloader-bot
```

### Docker

یه `docker-compose.yml` کامل تو ریشه‌ی پروژه هست (redis + postgres + bot + worker + beat، به‌علاوه‌ی سرویس **telegram-bot-api** که پیش‌فرض فعاله - سرور محلی Bot API برای فایل‌های تا ۲ گیگ؛ کلیدهای api_id/hash پیش‌فرضِ عمومی دارن و از `.env` قابل بازنویسی‌ان):
```bash
docker compose up -d --build
```

یا دستی:
```dockerfile
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
CMD ["python", "-m", "bot.main"]
```

## 🌐 نسخه وب

همون دانلودر، به‌صورت سایت فارسی (RTL) با دیتابیس مشترک با بات: لینک رو
می‌چسبونی، کیفیت رو انتخاب می‌کنی، فایل رو مستقیم دانلود می‌کنی. با
دپلوی روی Render/Railway/Fly.io/VPS، هم سایت بالا میاد و هم بات تلگرام
(همه‌چیز با `python run_all.py`). راهنمای کامل معماری و دپلوی:

👉 **[docs/WEB_DEPLOYMENT.md](docs/WEB_DEPLOYMENT.md)**

## 📝 نکات

- ✅ پشتیبانی از پلی‌لیست/آلبوم (یوتیوب از طریق yt-dlp، اسپاتیفای و ساندکلاود با فن‌اوت به job جدا برای هر ترک)
- ✅ فایل‌های تا ۲ گیگابایت (با Local Bot API Server)
- ✅ کش آپتیمال (دانلود نشود دوباره)
- ✅ Redis برای session و cache
- ✅ Alembic فعال و پیکربندی‌شده - تغییرات دیتابیس با `alembic upgrade head` اعمال می‌شن

## ❓ سوالات متداول

### بات در گروپ کار نمی‌کند
✅ مطمئن شوید بات **Admin** در گروپ است و دسترسی «حذف پیام‌ها» رو داره (وگرنه پیام‌های وضعیت پاک نمی‌شن)

### فایل خیلی بزرگ است
✅ حداکثر ۲۰۰۰ مگابایت تنظیم شده (با Local Bot API Server)

### موسیقی بدون "Unknown Artist" چطور؟
✅ yt-dlp متادیتا را بطور خودکار استخراج می‌کند

### اینستاگرام «empty media response» یا 404 می‌ده
⚠️ معمولاً یعنی کوکی `cookies/instagram.txt` منقضی شده. باید از یه مرورگر لاگین‌شده
دوباره export بشه (کوکی‌های اینستاگرام هر چند هفته منقضی می‌شن، این یه کار تکرارشونده‌ست).

### لینک APKPure کار نمی‌کنه
⚠️ این بخش وابسته به ساختار HTML صفحه‌ی APKPure هست و ممکنه با تغییر سایت خراب بشه.
اگه خطا داد، پیام دقیق خطا رو نگه دار تا الگوی استخراج لینک آپدیت بشه.

### لینک پلی‌لیست/ست ساندکلاود چطور کار می‌کنه؟
✅ به‌جای دانلود کل پلی‌لیست به‌صورت یه فایل، بات لیست تک‌تک ترک‌ها رو می‌گیره و
برای هر کدوم یه دانلود جدا (job مستقل) می‌سازه؛ پیام وضعیت اصلی به‌صورت زنده
«X از N دانلود شد» آپدیت می‌شه تا همه‌ی ترک‌ها برسن. تشخیص «پلی‌لیسته یا نه»
از روی خودِ URL نیست (لینک‌های کوتاه‌شده‌ی اپ موبایل مثل `on.soundcloud.com/xxx`
هیچ نشونه‌ای تو متن لینک ندارن)، بلکه واقعاً از yt-dlp پرسیده می‌شه - پس هر
شکل لینکی (کوتاه‌شده یا کامل با `/sets/`) درست کار می‌کنه.

## 👤 نویسنده

ساخته شده با ❤️ برای دانلود آسان

## 📜 لایسنس

MIT License

---

## 🏆 اسپانسر و تولیدکننده

این پروژه با حمایت و توسط **کانال NightNote** تولید و منتشر می‌شه:

- 📣 کانال: [@NightNote_official](https://t.me/NightNote_official)

## NightNote Vault (صف آهنگ‌های Dash AI)
`worker/vault_jobs.py` داخل همون پروسه‌ی بات (asyncio، سازگار با LITE_MODE) لیست Redis `vault:jobs` رو با BRPOP می‌خونه.
Dash AI (@NightNoteai) وقتی آهنگی رو نه تو انبار داره نه تو سایت‌ها، ولی مچ یوتیوب/اسپاتیفای داره، job می‌ذاره:
`{job_id, url, title, performer, chat_id, reply_to_message_id, key, ts}`. دانلودر MP3 رو با yt-dlp می‌گیره
(یوتیوب → player_clientهای mweb/android/tv → ساندکلاود)، با عنوان/خواننده/کاور ۳۲۰ تو کانال خصوصی «NightNote Vault»
می‌ذاره (هر دو بات ادمین‌ان) و به `POST https://dashai-bot.livershit.kdns.fr/vault/done` با هدر `X-Vault-Secret` خبر می‌ده.
- heartbeat: کلید `vault:hb` هر ۴۰ ثانیه (TTL ۱۲۰)؛ Dash AI فقط وقتی این کلید هست job می‌ذاره (وگرنه همون دکمه‌های لینک).
- `vault:k2m` (hash): کلید نرمال‌شده‌ی «عنوان|خواننده» → message_id تو انبار (ضدتکرار).
- `vault:chat_id`، `vault:secret`، `vault:done_url` رو Dash AI می‌نویسه؛ env های `VAULT_*` فقط override ان.
- خاموش کردن: `VAULT_JOBS_ENABLED=0`.
