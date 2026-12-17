#!/usr/bin/env bash
# =============================================================
# حذف NightNote Downloader از سرور
#
#   sudo nightnote uninstall            سرویس‌ها و دستور nightnote حذف می‌شن؛ کد، .env و دیتابیس می‌مونن
#   sudo nightnote uninstall --purge    همه‌چیز: کد، .env، دیتابیس، فایل‌های Local Bot API، کاربر سرویس
#   bash <(curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/install.sh) --uninstall [--purge]
#
# پکیج‌های سیستمی (redis، ffmpeg، python، Node.js) حذف نمی‌شن چون ممکنه چیز دیگه‌ای هم ازشون استفاده کنه.
# =============================================================
{
set -uo pipefail
CONF=/etc/nightnote.conf
INSTALL_DIR="${INSTALL_DIR:-/opt/downloader_bot}"
DATA_DIR="${DATA_DIR:-/var/lib/downloader_bot}"
BOT_API_DIR="${BOT_API_DIR:-/var/lib/telegram-bot-api}"
SERVICE_USER="${SERVICE_USER:-downloader}"
BOT_API_UNIT=telegram-bot-api
# shellcheck disable=SC1090
[ -r "$CONF" ] && . "$CONF"
PURGE=0; YES=0
for a in "$@"; do
    case "$a" in
        --purge) PURGE=1 ;;
        -y|--yes|--non-interactive) YES=1 ;;
        --uninstall) ;;
        *) echo "آرگومان ناشناخته: $a (--purge | -y)" >&2; exit 2 ;;
    esac
done
[ "$(id -u)" = "0" ] || { echo "❌ با روت اجرا کن: sudo nightnote uninstall" >&2; exit 1; }

if [ "$YES" != "1" ] && (exec </dev/tty) 2>/dev/null; then
    if [ "$PURGE" = "1" ]; then q="همه‌چیز (کد، .env با توکن، دیتابیس کاربرها) پاک بشه؟ برگشت‌ناپذیره [y/N]: "
    else q="سرویس‌های NightNote حذف بشن؟ (کد، .env و دیتابیس می‌مونن) [y/N]: "; fi
    IFS= read -r -p "$q" ans </dev/tty || ans=""
    case "$ans" in [yY]|[yY][eE][sS]|بله|آره) ;; *) echo "لغو شد."; exit 0 ;; esac
fi

echo "🛑 توقف سرویس‌ها ..."
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    units="downloader.target downloader-bot.service downloader-beat.service downloader-directlink.service \
downloader-bot-directlink.service downloader-ytdlp-update.timer downloader-ytdlp-update.service $BOT_API_UNIT.service"
    for u in $(systemctl list-units --all --plain --no-legend 'downloader-worker@*' 2>/dev/null | awk '{print $1}'); do units="$units $u"; done
    for u in $units; do systemctl disable --now "$u" >/dev/null 2>&1 || true; done
    rm -f /etc/systemd/system/downloader.target /etc/systemd/system/downloader-*.service \
          /etc/systemd/system/downloader-*.timer "/etc/systemd/system/$BOT_API_UNIT.service"
    rm -rf /etc/systemd/system/downloader.target.wants
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl reset-failed >/dev/null 2>&1 || true
fi
if [ -x /usr/local/bin/nightnote ]; then RUN_MODE=supervise /usr/local/bin/nightnote stop >/dev/null 2>&1 || true; fi
pkill -f "$INSTALL_DIR/venv/bin/python" >/dev/null 2>&1 || true
pkill -f "$DATA_DIR/telegram-bot-api/" >/dev/null 2>&1 || true
if command -v docker >/dev/null 2>&1; then
    for c in telegram-bot-api bgutil-pot-provider; do
        if [ -n "$(docker inspect -f '{{.Name}}' "$c" 2>/dev/null)" ]; then docker rm -f "$c" >/dev/null 2>&1 || true; fi
    done
fi
rm -f /usr/local/bin/nightnote "$CONF" /etc/cron.d/nightnote /etc/logrotate.d/downloader-bot
rm -rf /etc/downloader_bot
echo "✅ سرویس‌ها و دستور nightnote حذف شدن."

if [ "$PURGE" = "1" ]; then
    rm -rf "$INSTALL_DIR" "$DATA_DIR" "$BOT_API_DIR" /opt/telegram-bot-api /var/tmp/telegram-bot-api /opt/nightnote-python
    id "$SERVICE_USER" >/dev/null 2>&1 && userdel "$SERVICE_USER" >/dev/null 2>&1 || true
    echo "✅ کد، تنظیمات، دیتابیس و کاربر $SERVICE_USER هم پاک شدن."
else
    echo "ℹ️  کد و تنظیمات و دیتابیس سر جاشون موندن: $INSTALL_DIR (.env)، $DATA_DIR (bot.db)"
    echo "   برای پاک‌کردن کامل: همین دستور با --purge"
fi
exit 0
}
