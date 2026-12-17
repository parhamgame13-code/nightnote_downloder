#!/usr/bin/env bash
# =============================================================
# 🚀 نصب یک‌خطی NightNote Downloader (@NightNote_DL_bot) روی VPS (Ubuntu 22.04/24.04، Debian 12)
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/install.sh)
#
# با روت اجرا کن (یا با کاربری که sudo داره). همین دستور:
#   - بار اول: نصب کامل + چند سؤال فارسی (توکن، ادمین، انبار، کانال، api_id اختیاری)
#   - دفعه‌های بعد: آپدیت بی‌سؤال (‎.env و دیتابیس حفظ می‌شن)
#
# گزینه‌ها (بعد از دستور):  --reconfigure  --advanced  --non-interactive  --dry-run
#                           --uninstall [--purge]   --help   (بقیه: deploy/deploy.sh --help)
# غیرتعاملی:
#   curl -fsSL .../install.sh | sudo env BOT_TOKEN=123:ABC ADMIN_IDS=111 NONINTERACTIVE=1 bash
#
# این فایل فقط راه‌انداز است: deploy/deploy.sh (نصب/آپدیت) یا deploy/uninstall.sh رو از
# همون شاخه دانلود و اجرا می‌کنه. BRANCH=<شاخه> برای تست شاخه‌ی دیگه.
# =============================================================
{
set -euo pipefail
REPO_SLUG="${REPO_SLUG:-parhamgame13-code/nightnote_downloder}"
export BRANCH="${BRANCH:-main}"
export REPO_URL="${REPO_URL:-https://github.com/${REPO_SLUG}.git}"
RAW="${RAW_BASE:-https://raw.githubusercontent.com/${REPO_SLUG}/${BRANCH}}"

target="deploy/deploy.sh"
DRY=0
for a in "$@"; do
    case "$a" in
        --dry-run) DRY=1 ;;
        --uninstall) target="deploy/uninstall.sh" ;;
        -h|--help)
            if [ "$target" = "deploy/deploy.sh" ] && [ -r "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
                awk 'NR>2 && /^# =====/{exit} NR>2{sub(/^# ?/, ""); print}' "${BASH_SOURCE[0]}"; exit 0
            fi ;;
    esac
done

SUDO=()
if [ "$(id -u)" != "0" ] && [ "$DRY" != "1" ]; then
    if command -v sudo >/dev/null 2>&1; then SUDO=(sudo -E); else echo "❌ باید با روت اجرا بشه (sudo نیست)." >&2; exit 1; fi
fi
command -v curl >/dev/null 2>&1 || { "${SUDO[@]}" apt-get update -q && "${SUDO[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y -q curl ca-certificates; }

tmp="$(mktemp -d /tmp/nightnote-install.XXXXXX)"
trap 'rm -rf "$tmp"' EXIT
if [ -n "${NN_SRC_DIR:-}" ]; then                     # تست محلی: فایل‌ها از یه کلون
    cp "$NN_SRC_DIR/deploy/"{deploy.sh,free_host.sh,uninstall.sh} "$tmp/" 2>/dev/null || cp "$NN_SRC_DIR/$target" "$tmp/"
else
    for f in "$target" deploy/free_host.sh; do
        [ "$f" = "deploy/free_host.sh" ] && [ "$target" != "deploy/deploy.sh" ] && continue
        curl -fsSL --retry 3 -o "$tmp/$(basename "$f")" "$RAW/$f" \
            || { echo "❌ دانلود $RAW/$f ناموفق بود (اتصال به github رو چک کن)." >&2; exit 1; }
    done
fi
chmod 755 "$tmp"/*.sh
rc=0
"${SUDO[@]}" bash "$tmp/$(basename "$target")" "$@" || rc=$?
exit "$rc"
}
