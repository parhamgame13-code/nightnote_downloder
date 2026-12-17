# 🚀 نصب و استقرار (Deployment)

## ⚡ نصب با یک دستور (Ubuntu 22.04+ / Debian 12+)

روی یه سرور تازه، با کاربر روت (یا sudo):

```bash
curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/deploy/deploy.sh | sudo bash
```

همین. اسکریپت چند سؤال می‌پرسه و بقیه‌ش خودکاره.

### حالت‌ها (Modes)

| حالت | کِی | چی فرق داره |
|------|-----|-------------|
| `normal` (پیش‌فرض) | VPS معمولی با روت | همه‌چیز کامل: Local Bot API (سرویس systemd `telegram-bot-api`)، آپلود ۲ گیگ، ورکرهای Celery جدا، logrotate. **هیچ ترفند هاست رایگانی ندارن** (`LITE_MODE=0`، `DB_SNAPSHOT=0`، بدون رله‌ی توکن/WARP مگه با `--warp`) |
| `free-hostless` | فقط هاست رایگان Hostless | `deploy/free_host.sh`: بدون روت، LITE_MODE، سقف ۱۵۰ مگ، Bot API ابری، اسنپ‌شات Redis، رله‌ی توکن |
| `serv00` | فقط Serv00 (FreeBSD) | `deploy/free_host.sh`: ورکر دوم برای فایل‌های بزرگ از صف Redis، بدون polling تلگرام، بدون پراکسی/تونل، cron keepalive |

فلگ‌های اختیاری حالت normal: `--bot-api binary|source|docker|off` (پیش‌فرض binary = باینری رسمی
بدون Docker؛ اگه نشد خودکار build از سورس)، `--workers N`، `--warp`، `--geo-proxy URL`.

English: `normal` is the default and is a clean full-capacity install for a purchased VPS.
Free-host tricks live only in `deploy/free_host.sh` and run only with an explicit `--mode`.

**سرویس‌ها بعد از نصب normal:** `telegram-bot-api`، `downloader-bot`، `downloader-worker@1..N`،
`downloader-beat` (+ `downloader-directlink` اگه لینک مستقیم روشنه)، همه زیر `downloader.target`؛
لاگ‌ها در `/opt/downloader_bot/logs/run_*.log` با چرخش روزانه (۷ روز)؛ تایمر هفتگی آپدیت yt-dlp.

### چی می‌پرسه؟

| سؤال | اجباری؟ | از کجا بیارم |
|------|---------|--------------|
| `BOT_TOKEN` | ✅ | از [@BotFather](https://t.me/BotFather) ← `/newbot` (یا `/token` برای بات موجود). همون لحظه با تلگرام چک می‌شه. |
| `ADMIN_IDS` | ✅ | آی‌دی عددی تلگرامت از [@userinfobot](https://t.me/userinfobot)؛ چندتا با کاما |
| Local Bot API Server؟ | پیش‌فرض: بله | آپلود تا ۲ گیگ (بدونش سقف ۵۰ مگه) |
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | برای Local Bot API | [my.telegram.org](https://my.telegram.org) ← با شماره‌ی تلگرامت وارد شو ← **API development tools** ← یه اپ بساز (اسم/توضیح دلخواه) ← `App api_id` (عدد) و `App api_hash` (۳۲ کاراکتر). Enter خالی = جفت عمومی کلاینت‌های رسمی تلگرام (اول Telegram Android `4`، اگه تلگرام لاگین بات رو رد کنه خودکار iOS `8` ← Desktop `17349` ← Web K ← Webogram). کار می‌کنه، ولی چون هزاران نفر ازش استفاده می‌کنن ممکنه گاهی موقتاً محدود بشه (`API_ID_PUBLISHED_FLOOD`)؛ جفت اختصاصی مطمئن‌تره. / Leave empty = public pair of Telegram's official open-source apps with automatic rotation on refusal; a personal pair is more reliable. |
| کانال معرفی / گروه‌های مجاز | اختیاری | — |
| کوکی اینستاگرام / یوتیوب | اختیاری | مسیر یه فایل کوکی Netscape روی همون سرور (مثلاً با افزونه‌ی «Get cookies.txt LOCALLY» export کن و با `scp` بفرست). خودش کپی می‌کنه به `cookies/` با دسترسی 600. |
| PostgreSQL یا SQLite | پیش‌فرض: SQLite | Postgres رو انتخاب کنی، خودش نصب و کاربر/دیتابیس/رمز تصادفی می‌سازه |
| لینک دانلود مستقیم | پیش‌فرض: خاموش | پورت + آدرس عمومی (IP خودکار تشخیص داده می‌شه) |

### چه کارهایی می‌کنه؟

1. نصب پیش‌نیازها: `git`, `python3-venv`, `ffmpeg`, `redis-server`, `curl` (+ Python 3.11 اگه سیستم قدیمی باشه)
2. clone/آپدیت پروژه در `/opt/downloader_bot`
3. ساخت `.env` (دسترسی 600) — مقادیر قبلی حفظ و به‌عنوان پیش‌فرض پیشنهاد می‌شن
4. کاربر سیستمیِ بدون لاگین `downloader` (سرویس با root اجرا نمی‌شه)
5. **Local Bot API Server**: نصب Docker، اجرای `aiogram/telegram-bot-api` در حالت `--local`
   روی `127.0.0.1:8081` (از اینترنت بسته)، با uid همون کاربر سرویس روی پوشه‌ی مشترک
   `/var/lib/telegram-bot-api` (تا بات بتونه فایل‌های دریافتی رو مستقیم بخونه/پاک کنه)؛
   api_hash تو یه فایل فقط-روت (`/etc/downloader_bot/bot-api.env`) نگه داشته می‌شه
6. **logOut یک‌باره از سرور ابری تلگرام** (طبق [مستندات رسمی](https://core.telegram.org/bots/api#logout)
   قبل از اولین استفاده از سرور محلی لازمه) — idempotent، با نشانگر؛ خودِ بات هم موقع استارت چکش می‌کنه
7. venv + `requirements.txt` + migration دیتابیس (`python -m db.migrate`)
8. **POT provider یوتیوب (اختیاری)**: اگه Docker در دسترس باشه، کانتینر
   `brainicism/bgutil-ytdlp-pot-provider` روی `127.0.0.1:4416` بالا میاد و
   `YTDLP_POT_PROVIDER_URL` تو `.env` ست می‌شه (خاموش: `POT_PROVIDER=0`). بدون
   Docker رد می‌شه و یوتیوب بدون توکن کار می‌کنه. `COOKIES_FILE` هم روی
   `/opt/downloader_bot/cookies/cookies.txt` ست می‌شه (آپلود از پنل `/admin` ← 🍪)
9. سرویس systemd `downloader-bot` (بات + ورکر Celery + beat + وب‌سرور لینک مستقیم) — استارت خودکار بعد از ریبوت
10. چک سلامت (سرویس، polling بات، getMe روی سرور محلی، وب‌سرور لینک مستقیم) و خلاصه‌ی فارسی

### آپدیت / تغییر تنظیمات

همون دستور نصب رو دوباره اجرا کن: کد `git pull` می‌شه، وابستگی‌ها و migrationها
اعمال می‌شن و سرویس ری‌استارت می‌شه. سؤال‌ها با مقادیر فعلی پیش‌پرن؛ Enter = بدون تغییر.

### غیرتعاملی (اتوماسیون)

همه‌ی مقادیر از env خونده می‌شن (`sudo env ...` تا متغیرها به اسکریپت برسن):

```bash
curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/deploy/deploy.sh | \
  sudo env NONINTERACTIVE=1 \
    BOT_TOKEN="123456789:AA..." ADMIN_IDS="111111111" \
    TELEGRAM_API_ID="1234567" TELEGRAM_API_HASH="0123456789abcdef0123456789abcdef" \
    bash
```

متغیرهای دیگه: `USE_LOCAL_BOT_API=0|1`، `DB=postgres`، `DIRECT_LINK_ENABLED=true`،
`DIRECT_LINK_PORT`، `DIRECT_LINK_PUBLIC_URL`، `INSTAGRAM_COOKIE_FILE=/path`،
`YOUTUBE_COOKIE_FILE=/path`، `CHANNEL_USERNAME`، `ALLOWED_GROUP_IDS`،
`TELEGRAM_PROXY=http://...` (پروکسی سرور محلی به تلگرام)، `BRANCH`، `INSTALL_DIR`، `REPO_URL`،
`POT_PROVIDER=0|1` (کانتینر POT یوتیوب؛ پیش‌فرض ۱ اگه Docker هست)، `POT_PORT` (پیش‌فرض 4416).

تنظیمات جدید `.env` (اختیاری، پیش‌فرض منطقی دارن): `COOKIES_FILE`،
`YTDLP_POT_PROVIDER_URL`، `MAX_DAILY_DOWNLOADS` (پیش‌فرض ۳۰؛ از پنل هم عوض می‌شه)،
`MIN_FREE_DISK_MB` (پیش‌فرض 1024)، `TEMP_ORPHAN_MAX_AGE_MINUTES` (پیش‌فرض ۴۵).
حالت تعمیر، سقف روزانه، عضویت اجباری و بخش ۱۸+ (پیش‌فرض خاموش) از `/admin` تو خودِ بات تنظیم می‌شن.

گزینه‌ها: `--dry-run` (فقط نشون می‌ده چه کاری می‌کنه)، `--non-interactive`، `--help`.

---

## 🩺 بعد از نصب

```bash
sudo systemctl status downloader-bot          # وضعیت
sudo journalctl -u downloader-bot -f          # لاگ سرویس
tail -f /opt/downloader_bot/logs/run_bot.log  # لاگ بات (run_worker.log ، run_beat.log هم هست)
sudo docker logs telegram-bot-api --tail 30   # لاگ Local Bot API
sudo systemctl restart downloader-bot         # بعد از ویرایش دستی .env
```

توکن بات در همه‌ی لاگ‌ها خودکار با `<BOT_TOKEN>` ماسک می‌شه.

---

## 📁 فایل‌های این پوشه

```
deploy/
├── deploy.sh                    # نصب/آپدیت یک‌خطی (منبع حقیقت)
├── setup_downloader_bot.sh      # میان‌بر: deploy.sh روی همین کلون (نصب/تعمیر)
└── systemd/
    ├── downloader-bot.service            # نمونه برای نصب دستی (deploy.sh خودش می‌سازه)
    └── downloader-bot-directlink.service # فقط اگه run.py رو اجرا نمی‌کنی
```

## ⚠️ محدودیت‌ها

- فقط Ubuntu/Debian (apt). روی کانتینرهای بدون systemd/Docker، نصب انجام می‌شه ولی
  سرویس ساخته نمی‌شه و Local Bot API خاموش می‌مونه (دستور اجرای دستی چاپ می‌شه).
- بعد از logOut از سرور ابری، تا ۱۰ دقیقه نمی‌شه بات رو دوباره روی api.telegram.org برد.
- برای https روی لینک مستقیم، پشت nginx/caddy با گواهی بذار و `DIRECT_LINK_PUBLIC_URL` رو https کن.
- اگه پشت nginx می‌ذاری، برای دانلود تیکه‌تیکه/رزومه (پلیر و دانلودمنیجر اندروید) بلوک `/dl/` باید
  `proxy_http_version 1.1`، هدر `Range` رو پاس بده و تایم‌اوتش طولانی باشه (مثلاً `proxy_read_timeout 3600s`).

📖 روش‌های دیگه (Docker Compose، Render/Fly): [`../docs/DEPLOYMENT.md`](../docs/DEPLOYMENT.md)
