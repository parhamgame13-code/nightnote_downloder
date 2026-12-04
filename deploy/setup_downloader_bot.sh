#!/usr/bin/env bash
# =============================================================
# نصب/تعمیر Downloader Bot روی سرور (پروژه از قبل در /opt/downloader_bot هست)
#
# این اسکریپت حالا فقط deploy.sh رو در حالت آپدیت/تعمیر اجرا می‌کنه تا یک
# منبع حقیقت واحد برای نصب وجود داشته باشه (قبلاً دو اسکریپت جدا با منطق
# متفاوت Local Bot API/venv/systemd داشتیم که از هم جدا افتاده بودن).
#
#   sudo bash deploy/setup_downloader_bot.sh            # تعاملی
#   sudo NONINTERACTIVE=1 bash deploy/setup_downloader_bot.sh
#
# همه‌ی متغیرهای deploy.sh (INSTALL_DIR، BRANCH، BOT_TOKEN، ...) این‌جا هم کار می‌کنن.
# =============================================================
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# اگه از داخل یه کلون اجرا شده، همون‌جا رو مسیر نصب در نظر بگیر
if [ -z "${INSTALL_DIR:-}" ] && [ -f "$SCRIPT_DIR/../bot/main.py" ]; then
    INSTALL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
    export INSTALL_DIR
fi
exec bash "$SCRIPT_DIR/deploy.sh" "$@"
