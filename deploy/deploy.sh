#!/usr/bin/env bash
# =============================================================
# 🚀 نصب یک‌خطی NightDownloaderBot روی سرور تازه‌ی Ubuntu/Debian
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/install.sh)
#   (install.sh همین فایل رو دانلود و اجرا می‌کنه؛ مستقیم هم می‌شه: curl -fsSL .../deploy/deploy.sh | sudo bash)
#
# همه‌کار رو خودش انجام می‌ده:
#   ۱) نصب پیش‌نیازها (git, python3-venv, ffmpeg, redis, curl و Docker)
#   ۲) دانلود/آپدیت پروژه در /opt/downloader_bot
#   ۳) پرسیدن تنظیمات (توکن بات، ادمین‌ها، API_ID/API_HASH تلگرام، کوکی‌ها، ...)
#      و نوشتن .env — مقادیر قبلی .env حفظ و به‌عنوان پیش‌فرض پیشنهاد می‌شن
#   ۴) راه‌اندازی Local Bot API Server (آپلود تا ۲ گیگ) با Docker + logOut
#      یک‌باره‌ی بات از سرور ابری تلگرام (طبق مستندات رسمی، idempotent)
#   ۵) venv + requirements + migration دیتابیس
#   ۶) سرویس systemd (بات + ورکر + beat + وب‌سرور لینک مستقیم) با استارت خودکار
#   ۷) چک سلامت و خلاصه‌ی فارسی
#
# اجرای دوباره = آپدیت (git pull + نصب وابستگی‌ها + migration + ری‌استارت)
# بدون از دست رفتن تنظیمات.
#
# سؤال‌ها (فقط چیزهایی که خودش نمی‌تونه بفهمه): توکن بات، آی‌دی ادمین، آی‌دی کانال
# انبار (اختیاری)، کانال معرفی (اختیاری)، api_id/api_hash (اختیاری). بقیه پیش‌فرض.
# اجرای دوباره = آپدیت بی‌سؤال (‎.env و دیتابیس حفظ)؛ تغییر تنظیمات: --reconfigure
#
# غیرتعاملی (همه‌ی مقادیر از env):
#   curl -fsSL .../install.sh | sudo env BOT_TOKEN="123:ABC" ADMIN_IDS="111" \
#       VAULT_CHAT_ID="-100123" CHANNEL_USERNAME="NightNote_official" NONINTERACTIVE=1 bash
#
# گزینه‌ها:  --dry-run (فقط نمایش کارها، بدون تغییر سیستم)  --non-interactive  --help
#   --reconfigure          روی نصب قبلی هم سؤال‌ها رو دوباره بپرس (Enter = مقدار فعلی)
#   --advanced             سؤال‌های بیشتر: PostgreSQL، لینک مستقیم، گروه‌های مجاز، فایل کوکی
#   --mode normal          (پیش‌فرض) سرور معمولی/VPS خریده‌شده با روت: همه‌چیز با
#                          ظرفیت کامل (Local Bot API = آپلود ۲ گیگ، بدون هیچ ترفند هاست رایگان)
#   --mode free-hostless   هاست رایگان Hostless (بدون روت/دیسک دائمی): LITE_MODE، سقف ۱۵۰ مگ،
#   --mode serv00          اسنپ‌شات Redis، ... ← deploy/free_host.sh (فقط با همین فلگ‌ها)
#   --bot-api binary|source|docker|off   روش نصب Local Bot API (پیش‌فرض: binary = باینری
#                          رسمی telegram-bot-api به‌صورت سرویس systemd؛ source = build از سورس)
#   --workers N            تعداد ورکرهای دانلود (پیش‌فرض: خودکار بر اساس CPU)
#   --warp                 (اختیاری) پراکسی Cloudflare WARP برای یوتیوب وقتی IP بات‌چک می‌خوره
#   --geo-proxy URL        (اختیاری) پراکسی سایت‌های جغرافیایی (GEO_PROXY)
#
# English: default `--mode normal` = clean install for a normal root VPS (deps, local
# Bot API as a systemd service, bot + workers + beat as systemd units, logrotate, 2 GB
# uploads). Free-host tricks only with an explicit `--mode free-hostless|serv00`.
# =============================================================

if [ -z "${BASH_VERSION:-}" ]; then
    echo "این اسکریپت به bash نیاز داره: curl ... | sudo bash" >&2
    exit 1
fi

# کل اسکریپت داخل یه بلاک { ... } هست: زیر «curl | bash» خودِ bash اسکریپت رو
# از stdin می‌خونه؛ بدون بلاک، هر زیرپروسه‌ای که stdin بخونه (apt، docker،
# get-docker.sh، ...) باقی‌مونده‌ی اسکریپت رو می‌خورد و نصب نیمه‌کاره می‌موند.
# با بلاک، bash اول کل متن رو پارس می‌کنه بعد اجرا.
{
set -Eeuo pipefail

# ---------------------------------------------------------------- پیش‌فرض‌ها
REPO_URL_DEFAULT="https://github.com/parhamgame13-code/nightnote_downloder.git"
REPO_URL="${REPO_URL:-$REPO_URL_DEFAULT}"
BRANCH="${BRANCH:-main}"
INSTALL_DIR="${INSTALL_DIR:-/opt/downloader_bot}"
DATA_DIR="${DATA_DIR:-/var/lib/downloader_bot}"
BOT_API_DIR="${BOT_API_DIR:-/var/lib/telegram-bot-api}"
SERVICE_USER="${SERVICE_USER:-downloader}"
BOT_API_CONTAINER="telegram-bot-api"
BOT_API_IMAGE="${BOT_API_IMAGE:-aiogram/telegram-bot-api:latest}"
BOT_API_PORT="${BOT_API_PORT:-8081}"
# POT provider یوتیوب (bgutil-ytdlp-pot-provider) - ضدبات «Sign in to confirm
# you're not a bot». پیش‌فرض: اگه Docker هست، کانتینرش بالا میاد. خاموش: POT_PROVIDER=0
POT_PROVIDER="${POT_PROVIDER:-1}"
POT_CONTAINER="bgutil-pot-provider"
POT_IMAGE="${POT_IMAGE:-brainicism/bgutil-ytdlp-pot-provider:latest}"
POT_PORT="${POT_PORT:-4416}"
NONINTERACTIVE="${NONINTERACTIVE:-0}"
RECONFIGURE="${RECONFIGURE:-0}"
ADVANCED="${ADVANCED:-0}"
# پیشنهادهای پیش‌فرض (فقط تو حالت تعاملی نشون داده می‌شن؛ Enter = قبول)
ADMIN_HINT="${ADMIN_HINT:-8263223680}"
CHANNEL_HINT="${CHANNEL_HINT:-NightNote_official}"
NODE_MAJOR="${NODE_MAJOR:-22}"
DRY_RUN="${DRY_RUN:-0}"
SKIP_TOKEN_CHECK="${SKIP_TOKEN_CHECK:-0}"
# جفت‌های عمومی api_id/api_hash که خود تلگرام تو سورس باز کلاینت‌های رسمیش منتشر کرده
# (همون utils/bot_api_server.py:PUBLIC_API_PAIRS) - فقط وقتی کاربر جفت اختصاصی خودش رو
# نده. اگه تلگرام لاگین بات رو با یکی رد کنه (401، مثلاً API_ID_PUBLISHED_FLOOD)، بعدی.
#   Android (DrKLO/Telegram)، iOS (Telegram-iOS)، Desktop (tdesktop)، Web K (tweb)، Webogram
PUBLIC_API_PAIRS=(
    "4:014b35b6184100b085b0d0572f9b5103:Telegram Android"
    "8:7245de8e747a0d6fbe11f7cc14fcc0bb:Telegram iOS"
    "17349:344583e45741c457fe1862106095a5eb:Telegram Desktop"
    "1025907:452b0359b988148995f22ff0f4229750:Telegram Web K"
    "2496:8da85b0d5bfe62527e5b244c209159c3:Webogram"
)
PUBLIC_API_ID="${PUBLIC_API_PAIRS[0]%%:*}"
_p="${PUBLIC_API_PAIRS[0]#*:}"; PUBLIC_API_HASH="${_p%%:*}"; unset _p
is_public_api_id() { local p; for p in "${PUBLIC_API_PAIRS[@]}"; do [ "${p%%:*}" = "$1" ] && return 0; done; return 1; }

# حالت نصب: normal (پیش‌فرض) | free-hostless | serv00 — ترفندهای هاست رایگان فقط
# با فلگ صریح؛ سرور معمولی هیچ‌وقت LITE_MODE/سقف ۱۵۰ مگ/رله‌ی توکن/WARP نمی‌گیره
MODE="${DEPLOY_MODE:-normal}"
BOT_API_METHOD="${BOT_API_METHOD:-binary}"
WORKERS="${WORKERS:-auto}"
WARP="${WARP:-0}"
GEO_PROXY_ARG="${GEO_PROXY:-}"
ALL_ARGS=("$@")
REDIS_URL_ENV="${REDIS_URL:-}"   # Redis ابری که شاید با env داده شده (← VAULT_REDIS_URL)
while [ $# -gt 0 ]; do
    arg="$1"
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        --non-interactive|-y) NONINTERACTIVE=1 ;;
        --mode=*) MODE="${arg#--mode=}" ;;
        --mode) shift; MODE="${1:-}" ;;
        --bot-api=*) BOT_API_METHOD="${arg#--bot-api=}" ;;
        --bot-api) shift; BOT_API_METHOD="${1:-}" ;;
        --workers=*) WORKERS="${arg#--workers=}" ;;
        --workers) shift; WORKERS="${1:-}" ;;
        --warp) WARP=1 ;;
        --geo-proxy=*) GEO_PROXY_ARG="${arg#--geo-proxy=}" ;;
        --geo-proxy) shift; GEO_PROXY_ARG="${1:-}" ;;
        -h|--help)
            awk 'NR>2 && /^# =====/{exit} NR>2{sub(/^# ?/, ""); print}' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null
            exit 0 ;;
        --reconfigure) RECONFIGURE=1 ;;
        --advanced) ADVANCED=1; RECONFIGURE=1 ;;
        http*://*|git@*) REPO_URL="$arg" ;;   # سازگاری با نسخه‌ی قبلی: آدرس مخزن به‌عنوان آرگومان
        *) echo "آرگومان ناشناخته: $arg (--help)" >&2; exit 2 ;;
    esac
    shift
done
case "$MODE" in
    normal|"") MODE=normal ;;
    free-hostless|hostless|serv00)
        # هاست‌های رایگان: نصب‌کننده‌ی جدا و بدون روت (deploy/free_host.sh)
        [ "$MODE" = "hostless" ] && MODE=free-hostless
        HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd || echo .)"
        if [ -f "$HERE/free_host.sh" ]; then exec bash "$HERE/free_host.sh" "${ALL_ARGS[@]}"; fi
        RAW="${REPO_URL%.git}"; RAW="${RAW/github.com/raw.githubusercontent.com}/${BRANCH}/deploy/free_host.sh"
        TMP_FH="$(mktemp)"; curl -fsSL --retry 3 -o "$TMP_FH" "$RAW" || { echo "دانلود free_host.sh ناموفق بود" >&2; exit 1; }
        exec bash "$TMP_FH" "${ALL_ARGS[@]}" ;;
    *) echo "حالت ناشناخته: $MODE (normal | free-hostless | serv00)" >&2; exit 2 ;;
esac
case "$BOT_API_METHOD" in binary|source|docker|off) ;; *) echo "--bot-api باید binary|source|docker|off باشه" >&2; exit 2 ;; esac
if [ "$WORKERS" != "auto" ] && ! [[ "$WORKERS" =~ ^[1-9][0-9]?$ ]]; then echo "--workers باید عدد ۱ تا ۹۹ باشه" >&2; exit 2; fi
if [ "$BOT_API_METHOD" = "off" ]; then USE_LOCAL_BOT_API=0; fi

ENV_FILE="$INSTALL_DIR/.env"
if [ "$DRY_RUN" = "1" ]; then
    DRY_DIR="$(mktemp -d /tmp/nightnote-dryrun.XXXXXX)"
    ENV_FILE="$DRY_DIR/.env"
fi

# ---------------------------------------------------------------- خروجی
if [ -t 1 ]; then C_G=$'\e[32m'; C_Y=$'\e[33m'; C_R=$'\e[31m'; C_B=$'\e[36m'; C_0=$'\e[0m'; else C_G=""; C_Y=""; C_R=""; C_B=""; C_0=""; fi
ok()   { printf '%s✅ %s%s\n' "$C_G" "$1" "$C_0"; }
warn() { printf '%s⚠️  %s%s\n' "$C_Y" "$1" "$C_0"; }
info() { printf '%s🔹 %s%s\n' "$C_B" "$1" "$C_0"; }
fail() { printf '%s❌ %s%s\n' "$C_R" "$1" "$C_0" >&2; }
die()  { fail "$1"; exit 1; }
step() { printf '\n%s━━━ %s ━━━%s\n' "$C_B" "$1" "$C_0"; }

# shellcheck disable=SC2329  # از طریق trap صدا زده می‌شه
on_error() {
    local code=$? line=${1:-?}
    fail "نصب در خط $line با کد $code متوقف شد. اسکریپت رو دوباره اجرا کن؛ idempotent هست و از همون‌جا ادامه می‌ده."
    exit "$code"
}
trap 'on_error $LINENO' ERR

# اجرای دستورهایی که سیستم رو تغییر می‌دن (در dry-run فقط چاپ می‌شن)
run() {
    if [ "$DRY_RUN" = "1" ]; then
        printf '   [dry-run] %s\n' "$*" >&2
        return 0
    fi
    "$@"
}

# اجرای دستور با کاربر سرویس (runuser همیشه هست؛ sudo روی Debian مینیمال نیست)
as_svc() {
    if [ "$DRY_RUN" = "1" ]; then printf '   [dry-run] (%s) %s\n' "$SERVICE_USER" "$*"; return 0; fi
    runuser -u "$SERVICE_USER" -- env HOME="$DATA_DIR" "$@"
}

has_systemd() { command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; }

# ---------------------------------------------------------------- پرسش (از /dev/tty تا زیر curl|bash هم کار کنه)
TTY_OK=0
if [ "$NONINTERACTIVE" != "1" ] && (exec </dev/tty) 2>/dev/null; then TTY_OK=1; fi
if [ "$NONINTERACTIVE" != "1" ] && [ "$TTY_OK" != "1" ]; then
    warn "ترمینال تعاملی در دسترس نیست — حالت غیرتعاملی (مقادیر از env/‎.env قبلی)."
    NONINTERACTIVE=1
fi

ANSWER=""
ask() {  # ask "سوال" [پیش‌فرض] [secret]
    local q="$1" def="${2:-}" secret="${3:-}" shown
    if [ "$NONINTERACTIVE" = "1" ]; then ANSWER="$def"; return 0; fi
    shown="$def"
    if [ -n "$secret" ] && [ -n "$def" ]; then shown="(مقدار فعلی حفظ می‌شه)"; fi
    if [ -n "$shown" ]; then q="$q [$shown]"; fi
    if [ -n "$secret" ]; then
        IFS= read -r -s -p "$q: " ANSWER </dev/tty || ANSWER=""
        printf '\n' >/dev/tty
    else
        IFS= read -r -p "$q: " ANSWER </dev/tty || ANSWER=""
    fi
    ANSWER="$(printf '%s' "$ANSWER" | sed -E 's/^[[:space:]]+|[[:space:]]+$//g')"
    if [ -z "$ANSWER" ]; then ANSWER="$def"; fi
}
ask_yn() {  # ask_yn "سوال" 1|0  -> ANSWER=1|0
    local q="$1" def="${2:-1}" hint="[Y/n]"
    if [ "$def" = "0" ]; then hint="[y/N]"; fi
    if [ "$NONINTERACTIVE" = "1" ]; then ANSWER="$def"; return 0; fi
    IFS= read -r -p "$q $hint: " ANSWER </dev/tty || ANSWER=""
    case "$ANSWER" in [yY]|[yY][eE][sS]|بله|آره) ANSWER=1 ;; [nN]|[nN][oO]|نه|خیر) ANSWER=0 ;; *) ANSWER="$def" ;; esac
}
bool_to_num() { case "${1,,}" in 1|true|yes|on) echo 1 ;; *) echo 0 ;; esac; }

# ---------------------------------------------------------------- .env
envget() {  # envget KEY -> مقدار خط فعال (نه کامنت‌شده) یا خالی
    [ -f "$ENV_FILE" ] || return 0
    awk -v k="$1" '
        { line=$0; sub(/^[ \t]+/, "", line) }
        index(line, k "=") == 1 { v = substr(line, length(k) + 2) }
        END { gsub(/^[ \t]+|[ \t]+$/, "", v); if (v ~ /^".*"$/) v = substr(v, 2, length(v) - 2); printf "%s", v }
    ' "$ENV_FILE"
}
upsert_env() {  # upsert_env KEY VALUE — بدون sed روی مقدار (کاراکترهای & | / امن‌ان)
    local key="$1" value="$2" tmp
    tmp="$(mktemp "${ENV_FILE}.XXXXXX")"
    if [ -f "$ENV_FILE" ]; then
        K="$key" V="$value" awk '
            BEGIN { k = ENVIRON["K"]; v = ENVIRON["V"]; done = 0 }
            {
                line = $0; sub(/^[ \t]*#?[ \t]*/, "", line)
                if (index(line, k "=") == 1) { if (!done) { print k "=" v; done = 1 } ; next }
                print
            }
            END { if (!done) print k "=" v }
        ' "$ENV_FILE" > "$tmp"
    else
        printf '%s=%s\n' "$key" "$value" > "$tmp"
    fi
    cat "$tmp" > "$ENV_FILE"
    rm -f "$tmp"
}
mask() { local s="$1"; if [ ${#s} -le 4 ]; then echo "****"; else echo "${s:0:2}…${s: -2}"; fi; }

# ---------------------------------------------------------------- تلگرام
# getMe روی سرور ابری؛ اگه بات قبلاً logOut شده باشه ابر 401 می‌ده، پس
# سرور محلی هم امتحان می‌شه. خروجی: OK:<username> | INVALID | UNREACHABLE
tg_get_me() {
    local token="$1" resp code
    if [ "$SKIP_TOKEN_CHECK" = "1" ]; then echo "OK:unverified"; return 0; fi
    for base in "https://api.telegram.org" "http://127.0.0.1:${BOT_API_PORT}"; do
        resp="$(curl -sS -m 15 -w '\n%{http_code}' "$base/bot${token}/getMe" 2>/dev/null)" || { [ "$base" = "https://api.telegram.org" ] && code="000"; continue; }
        code="${resp##*$'\n'}"
        resp="${resp%$'\n'*}"
        if [ "$code" = "200" ] && grep -q '"ok":true' <<<"$resp"; then
            echo "OK:$(printf '%s' "$resp" | sed -nE 's/.*"username":"([^"]+)".*/\1/p')"
            return 0
        fi
    done
    if [ "${code:-000}" = "000" ]; then echo "UNREACHABLE"; else echo "INVALID"; fi
}

# ================================================================ شروع
printf '%s\n' "=============================================="
printf '%s\n' " 🚀 نصب خودکار NightDownloaderBot"
[ "$DRY_RUN" = "1" ] && printf '%s\n' "    (حالت dry-run: هیچ تغییری روی سیستم اعمال نمی‌شه)"
printf '%s\n' "=============================================="

if [ "$DRY_RUN" != "1" ] && [ "$(id -u)" != "0" ]; then
    die "باید با روت اجرا بشه:  curl -fsSL <آدرس> | sudo bash"
fi

# ---------------------------------------------------------------- ۱) بررسی سیستم
step "۱) بررسی سیستم"
OS_ID="unknown"; OS_VER=""
if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    OS_ID="${ID:-unknown}"; OS_VER="${VERSION_ID:-}"
fi
case "$OS_ID" in
    ubuntu|debian) ok "سیستم‌عامل: $OS_ID $OS_VER" ;;
    *) if [ -n "${ID_LIKE:-}" ] && [[ "$ID_LIKE" == *debian* ]]; then ok "سیستم‌عامل: $OS_ID (مشتق Debian)"
       else warn "سیستم‌عامل $OS_ID رسماً پشتیبانی نمی‌شه (Ubuntu/Debian) — ادامه با ریسک خودت."; fi ;;
esac
command -v apt-get >/dev/null 2>&1 || [ "$DRY_RUN" = "1" ] || die "apt-get پیدا نشد — فقط Ubuntu/Debian پشتیبانی می‌شه."
FREE_GB=$(df -Pk / 2>/dev/null | awk 'NR==2{printf "%d", $4/1024/1024}')
if [ "${FREE_GB:-0}" -lt 5 ]; then warn "فضای خالی دیسک فقط ${FREE_GB:-?}GB — برای فایل‌های ۲ گیگی حداقل ۱۰GB پیشنهاد می‌شه."; fi

# ---------------------------------------------------------------- ۲) پیش‌نیازها
step "۲) نصب پیش‌نیازها"
export DEBIAN_FRONTEND=noninteractive
apt_install() {
    local i
    for i in 1 2 3; do
        if run apt-get install -y -q --no-install-recommends "$@"; then return 0; fi
        warn "apt-get install ناموفق بود (تلاش $i/3) — دوباره امتحان می‌کنم..."
        run apt-get update -q || true
        sleep 5
    done
    return 1
}
run apt-get update -q || warn "apt-get update با خطا تموم شد — ادامه می‌دم."
apt_install ca-certificates curl git unzip xz-utils ffmpeg redis-server python3 python3-venv python3-pip util-linux logrotate procps \
    || die "نصب پیش‌نیازها ناموفق بود (اتصال اینترنت/مخزن apt رو چک کن)."

PYTHON_BIN="python3"
py_ok() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; }
if [ "$DRY_RUN" != "1" ] && ! py_ok python3; then
    warn "python3 سیستم قدیمیه (باید ≥ 3.10 باشه) — تلاش برای نصب python3.11 ..."
    if [ "$OS_ID" = "ubuntu" ]; then
        apt_install software-properties-common || true
        run add-apt-repository -y ppa:deadsnakes/ppa || true
        run apt-get update -q || true
    fi
    apt_install python3.11 python3.11-venv || true
    if command -v python3.11 >/dev/null 2>&1 && py_ok python3.11; then PYTHON_BIN="python3.11"
    else die "Python 3.10+ پیدا نشد. روی Ubuntu 22.04+/Debian 12+ نصب کن."; fi
fi
# باگ typing در Python 3.10/3.11.<4 (هش متادیتای Annotated داخل Union): aiogram 3.3x موقع import
# با «TypeError: unhashable type: 'FailFast'» می‌خوابه (تست‌شده روی Debian 12 = 3.11.2). اگه Python
# سیستم این باگ رو داره، Python 3.12 مستقل (python-build-standalone با uv) تو /opt/nightnote-python.
PY_HOME="/opt/nightnote-python"
py_compat() {
    "$1" - <<'PY' >/dev/null 2>&1
from typing import Annotated, Union
class F:
    __hash__ = None
Union[Annotated[int, F()], Annotated[str, F()]]
PY
}
if [ "$DRY_RUN" != "1" ] && ! py_compat "$PYTHON_BIN"; then
    warn "Python سیستم ($($PYTHON_BIN --version 2>&1)) باگ typing داره که aiogram رو از کار می‌ندازه — نصب Python 3.12 مستقل ..."
    : > /tmp/nightnote-uv.log
    for i in 1 2 3; do
        if ! /usr/local/bin/uv --version >>/tmp/nightnote-uv.log 2>&1; then
            # باینری رسمی uv از GitHub (بدون اسکریپت نصب)
            UV_ARCH="$(uname -m)"; case "$UV_ARCH" in amd64) UV_ARCH=x86_64 ;; arm64) UV_ARCH=aarch64 ;; esac
            UV_TMP="$(mktemp -d)"
            if curl -fsSL --retry 3 -o "$UV_TMP/uv.tgz" "https://github.com/astral-sh/uv/releases/latest/download/uv-${UV_ARCH}-unknown-linux-gnu.tar.gz" >>/tmp/nightnote-uv.log 2>&1 \
                && tar -xzf "$UV_TMP/uv.tgz" -C "$UV_TMP" >>/tmp/nightnote-uv.log 2>&1; then
                install -m 755 "$UV_TMP"/uv-*/uv /usr/local/bin/uv >>/tmp/nightnote-uv.log 2>&1 || true
            fi
            rm -rf "$UV_TMP"
        fi
        if [ -x /usr/local/bin/uv ] && UV_PYTHON_INSTALL_DIR="$PY_HOME" /usr/local/bin/uv python install 3.12 >>/tmp/nightnote-uv.log 2>&1; then break; fi
        warn "نصب Python 3.12 ناموفق بود (تلاش $i/3): $(tail -n 1 /tmp/nightnote-uv.log 2>/dev/null)"
        sleep 5
    done
    NEWPY="$(find "$PY_HOME" -maxdepth 3 -path '*/bin/python3.12' -type f 2>/dev/null | sort | tail -n 1)"
    { [ -n "$NEWPY" ] && py_compat "$NEWPY"; } || die "Python 3.12 نصب شد ولی اجرا نمی‌شه ($NEWPY)."
    chmod -R a+rX "$PY_HOME"
    PYTHON_BIN="$NEWPY"
fi
ok "پیش‌نیازها آماده‌ان (Python: $($PYTHON_BIN --version 2>&1 || echo '?'))."

# رانتایم جاوااسکریپت برای yt-dlp (حل چالش‌های یوتیوب/EJS + yt-dlp-ejs از requirements):
# Node.js رسمی (≥20، پیش‌فرض v22 از nodejs.org — همونی که روی Hostless تست شد)؛ apt خیلی قدیمیه
# (Ubuntu 22.04 = v12). اگه نشد Deno.
node_ok() { local v; v="$("$1" --version 2>/dev/null)" || return 1; v="${v#v}"; [ "${v%%.*}" -ge 20 ] 2>/dev/null; }
install_node() {
    local arch ver url dir tmp
    case "$(uname -m)" in x86_64|amd64) arch=x64 ;; aarch64|arm64) arch=arm64 ;; armv7l) arch=armv7l ;; *) return 1 ;; esac
    ver="$(curl -fsSL -m 20 https://nodejs.org/dist/index.json 2>/dev/null | grep -o "\"version\":\"v${NODE_MAJOR}\.[0-9.]*\"" | head -n 1 | cut -d'"' -f4)"
    [ -n "$ver" ] || ver="v22.12.0"
    url="https://nodejs.org/dist/${ver}/node-${ver}-linux-${arch}.tar.xz"
    dir="/usr/local/lib/nodejs/node-${ver}-linux-${arch}"
    if [ ! -x "$dir/bin/node" ]; then
        tmp="$(mktemp -d)"
        curl -fsSL --retry 3 -o "$tmp/node.tar.xz" "$url" || { rm -rf "$tmp"; return 1; }
        mkdir -p /usr/local/lib/nodejs
        tar -xJf "$tmp/node.tar.xz" -C /usr/local/lib/nodejs || { rm -rf "$tmp"; return 1; }
        rm -rf "$tmp"
    fi
    ln -sfn "$dir/bin/node" /usr/local/bin/node
    ln -sfn "$dir/bin/npm" /usr/local/bin/npm 2>/dev/null || true
    node_ok /usr/local/bin/node
}
JS_RUNTIME=""; JS_RUNTIME_SPEC=""
if [ "$DRY_RUN" = "1" ]; then info "[dry-run] نصب Node.js v${NODE_MAJOR} (nodejs.org) در /usr/local/lib/nodejs"; JS_RUNTIME="node"; JS_RUNTIME_SPEC="node:/usr/local/bin/node"
elif command -v node >/dev/null 2>&1 && node_ok "$(command -v node)"; then JS_RUNTIME="node"; JS_RUNTIME_SPEC="node:$(command -v node)"
else
    info "نصب Node.js v${NODE_MAJOR} (رانتایم JS برای yt-dlp) ..."
    if install_node; then JS_RUNTIME="node"; JS_RUNTIME_SPEC="node:/usr/local/bin/node"
    elif command -v deno >/dev/null 2>&1 || { curl -fsSL --retry 3 https://deno.land/install.sh | DENO_INSTALL=/usr/local sh -s -- -y --no-modify-path >/dev/null 2>&1; }; then
        if /usr/local/bin/deno --version >/dev/null 2>&1; then JS_RUNTIME="deno"; JS_RUNTIME_SPEC="deno:/usr/local/bin/deno"; fi
    fi
fi
case "$JS_RUNTIME" in
    node) ok "رانتایم JS: Node.js ($( [ "$DRY_RUN" = "1" ] && echo "v${NODE_MAJOR}" || node --version 2>/dev/null))" ;;
    deno) ok "رانتایم JS: Deno" ;;
    *) warn "رانتایم JS نصب نشد — بعضی ویدیوهای یوتیوب ممکنه فرمت کامل نداشته باشن." ;;
esac

if has_systemd; then
    run systemctl enable --now redis-server >/dev/null 2>&1 || run systemctl enable --now redis >/dev/null 2>&1 || true
fi
if [ "$DRY_RUN" != "1" ] && ! redis-cli ping >/dev/null 2>&1; then
    redis-server --daemonize yes >/dev/null 2>&1 || true
    sleep 1
fi
if [ "$DRY_RUN" = "1" ] || redis-cli ping >/dev/null 2>&1; then ok "Redis در حال اجراست."; else die "Redis بالا نیومد (systemctl status redis-server)."; fi

# ---------------------------------------------------------------- ۳) کد پروژه
step "۳) دریافت/آپدیت پروژه"
grep -Fqx "$INSTALL_DIR" <<<"$(git config --global --get-all safe.directory 2>/dev/null || true)" \
    || run git config --global --add safe.directory "$INSTALL_DIR"
fetch_zip() {
    local zip_url tmp
    zip_url="${REPO_URL%.git}/archive/refs/heads/${BRANCH}.zip"
    tmp="$(mktemp -d)"
    info "git در دسترس نبود — دانلود زیپ: $zip_url"
    curl -fsSL --retry 3 -o "$tmp/src.zip" "$zip_url" || return 1
    unzip -q "$tmp/src.zip" -d "$tmp/x" || return 1
    mkdir -p "$INSTALL_DIR"
    cp -a "$tmp"/x/*/. "$INSTALL_DIR"/
    rm -rf "$tmp"
}
if [ "$DRY_RUN" = "1" ]; then
    info "[dry-run] clone/pull $REPO_URL ($BRANCH) → $INSTALL_DIR"
elif [ -d "$INSTALL_DIR/.git" ]; then
    info "نصب قبلی پیدا شد — حالت آپدیت (git pull) ..."
    if git -C "$INSTALL_DIR" fetch -q origin "$BRANCH" && git -C "$INSTALL_DIR" checkout -q "$BRANCH" \
        && git -C "$INSTALL_DIR" merge -q --ff-only "origin/$BRANCH"; then
        ok "کد به آخرین نسخه‌ی $BRANCH آپدیت شد ($(git -C "$INSTALL_DIR" rev-parse --short HEAD))."
    else
        warn "git pull ناموفق بود (تغییر محلی/اینترنت؟) — با کد فعلی ادامه می‌دم."
    fi
elif [ -f "$INSTALL_DIR/bot/main.py" ]; then
    warn "$INSTALL_DIR بدون git هست — همون کد استفاده می‌شه."
else
    info "git clone $REPO_URL ..."
    if [ -d "$INSTALL_DIR" ] && [ -n "$(find "$INSTALL_DIR" -mindepth 1 -maxdepth 1 ! -name .env -print -quit 2>/dev/null)" ]; then
        die "$INSTALL_DIR خالی نیست و پروژه هم نیست — جابه‌جاش کن یا INSTALL_DIR دیگه‌ای بده."
    fi
    SAVED_ENV=""
    if [ -f "$INSTALL_DIR/.env" ]; then SAVED_ENV="$(mktemp)"; cp -a "$INSTALL_DIR/.env" "$SAVED_ENV"; rm -rf "$INSTALL_DIR"; fi
    if ! git clone -q --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"; then
        fetch_zip || die "دانلود پروژه ناموفق بود — اتصال به github.com رو چک کن."
    fi
    if [ -n "$SAVED_ENV" ]; then cp -a "$SAVED_ENV" "$INSTALL_DIR/.env"; rm -f "$SAVED_ENV"; fi
    ok "پروژه در $INSTALL_DIR آماده‌ست."
fi
[ "$DRY_RUN" = "1" ] || [ -f "$INSTALL_DIR/bot/main.py" ] || die "پروژه درست دانلود نشد ($INSTALL_DIR/bot/main.py نیست)."
if [ ! -f "$ENV_FILE" ]; then
    if [ -f "$INSTALL_DIR/.env.example" ]; then cp "$INSTALL_DIR/.env.example" "$ENV_FILE"
    else printf '# NightDownloaderBot — ساخته‌شده توسط deploy.sh\n' > "$ENV_FILE"; fi
fi
chmod 600 "$ENV_FILE"

# ---------------------------------------------------------------- ۴) تنظیمات
step "۴) تنظیمات (Enter = مقدار پیش‌فرض/قبلی)"
UPDATE_MODE=0
CUR_TOKEN="$(envget BOT_TOKEN)"
case "$CUR_TOKEN" in ""|123456:ABC-your-token-here) CUR_TOKEN="" ;; *) UPDATE_MODE=1 ;; esac
if [ "$UPDATE_MODE" = "1" ] && [ "$RECONFIGURE" != "1" ] && [ "$NONINTERACTIVE" != "1" ]; then
    info "نصب قبلی پیدا شد — آپدیت بدون سؤال (‎.env و دیتابیس حفظ می‌شن). برای تغییر تنظیمات: --reconfigure"
    NONINTERACTIVE=1
fi
# پرسش‌های «پیشرفته» فقط با --advanced؛ بقیه‌ی وقت‌ها پیش‌فرض/مقدار قبلی بی‌سؤال
aask()    { if [ "$ADVANCED" = "1" ]; then ask "$@"; else ANSWER="${2:-}"; fi; }
aask_yn() { if [ "$ADVANCED" = "1" ]; then ask_yn "$@"; else ANSWER="${2:-1}"; fi; }

# ----- BOT_TOKEN
BOT_TOKEN="${BOT_TOKEN:-$CUR_TOKEN}"
BOT_TG_USERNAME=""
ATTEMPTS=0
if [ -n "$BOT_TOKEN" ] && [ "$RECONFIGURE" = "1" ] && [ "$NONINTERACTIVE" != "1" ]; then
    ask "BOT_TOKEN (Enter = توکن فعلی)" "$BOT_TOKEN" secret
    BOT_TOKEN="$ANSWER"
fi
while :; do
    if [ -z "$BOT_TOKEN" ] || [ "$ATTEMPTS" -gt 0 ]; then
        [ "$NONINTERACTIVE" = "1" ] && [ -z "$BOT_TOKEN" ] && die "BOT_TOKEN خالیه — با env بده: BOT_TOKEN=\"123:ABC\""
        [ "$NONINTERACTIVE" = "1" ] && [ "$ATTEMPTS" -gt 0 ] && die "BOT_TOKEN معتبر نیست — توکن درست رو از @BotFather بگیر و دوباره اجرا کن (تنظیمات و سرویس‌ها دست نخوردن)."
        echo "   توکن رو از @BotFather بگیر (/newbot یا /token). موقع تایپ نمایش داده نمی‌شه."
        ask "BOT_TOKEN" "" secret
        BOT_TOKEN="$ANSWER"
    fi
    ATTEMPTS=$((ATTEMPTS + 1))
    if [[ ! "$BOT_TOKEN" =~ ^[0-9]{5,}:[A-Za-z0-9_-]{30,}$ ]]; then
        fail "فرمت توکن درست نیست (شبیه 123456789:AAH...)."
        BOT_TOKEN=""; continue
    fi
    RESULT="$(tg_get_me "$BOT_TOKEN")"
    case "$RESULT" in
        OK:*) BOT_TG_USERNAME="${RESULT#OK:}"; ok "توکن معتبره — بات: @${BOT_TG_USERNAME}"; break ;;
        INVALID)
            # بعد از logOut، سرور ابری برای همین بات 401 می‌ده؛ اگه نشانگر
            # logOut همین توکن هست (نصب قبلی)، توکن درسته و فقط سرور محلی پایینه
            MARK="$DATA_DIR/.cloud_logout_$(printf '%s' "$BOT_TOKEN" | sha256sum | cut -c1-16)"
            if [ -f "$MARK" ]; then
                warn "بات قبلاً به Local Bot API منتقل شده (ابر 401 می‌ده) — توکن قبلی نگه داشته شد."
                break
            fi
            fail "تلگرام این توکن رو رد کرد (401: اشتباه یا از @BotFather revoke/عوض شده)."
            [ "$NONINTERACTIVE" = "1" ] && die "BOT_TOKEN معتبر نیست — توکن درست رو بده و دوباره اجرا کن (تنظیمات و سرویس‌ها دست نخوردن)."
            BOT_TOKEN="" ;;
        *) warn "اتصال به api.telegram.org برقرار نشد — اعتبارسنجی آنلاین رد شد، با همین توکن ادامه می‌دم."; break ;;
    esac
done
BOT_ID="${BOT_TOKEN%%:*}"

# ----- ADMIN_IDS
ADMIN_IDS="${ADMIN_IDS:-$(envget ADMIN_IDS)}"
[ "$ADMIN_IDS" = "123456789" ] && ADMIN_IDS=""
ADMIN_ASK=0
if [ "$NONINTERACTIVE" != "1" ] && { [ -z "$ADMIN_IDS" ] || [ "$RECONFIGURE" = "1" ]; }; then ADMIN_ASK=1; fi
while :; do
    if [ -z "$ADMIN_IDS" ] && [ "$NONINTERACTIVE" = "1" ]; then
        ADMIN_IDS="$ADMIN_HINT"; warn "ADMIN_IDS داده نشد — پیش‌فرض: $ADMIN_HINT"
    fi
    if [ "$ADMIN_ASK" = "1" ] || [ -z "$ADMIN_IDS" ]; then
        echo ""
        echo "   آی‌دی عددی تلگرام ادمین (از @userinfobot؛ چندتا با کاما)."
        ask "ADMIN_IDS" "${ADMIN_IDS:-$ADMIN_HINT}"
        ADMIN_IDS="${ANSWER// /}"; ADMIN_ASK=0
    fi
    if [[ "$ADMIN_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]]; then break; fi
    fail "فقط عدد و کاما (مثل 123456789 یا 111,222)."
    [ "$NONINTERACTIVE" = "1" ] && exit 1
    ADMIN_IDS=""
done

# ----- Local Bot API Server
CUR_LOCAL="$(envget USE_LOCAL_BOT_API_SERVER)"
LOCAL_DEF="$(bool_to_num "${USE_LOCAL_BOT_API:-${CUR_LOCAL:-true}}")"
[ "$ADVANCED" = "1" ] && { echo ""; echo "   Local Bot API Server سقف آپلود بات رو از ۵۰ مگ به ۲ گیگ می‌رسونه (پیشنهادی)."; }
if [ "$BOT_API_METHOD" = "off" ]; then ANSWER=0; else aask_yn "Local Bot API Server راه‌اندازی بشه؟" "$LOCAL_DEF"; fi
USE_LOCAL="$ANSWER"

TELEGRAM_API_ID="${TELEGRAM_API_ID:-${TG_API_ID:-$(envget TELEGRAM_API_ID)}}"
TELEGRAM_API_HASH="${TELEGRAM_API_HASH:-${TG_API_HASH:-$(envget TELEGRAM_API_HASH)}}"
if [ "$USE_LOCAL" = "1" ]; then
    API_DEF_ID="$TELEGRAM_API_ID"; API_DEF_HASH="$TELEGRAM_API_HASH"
    if is_public_api_id "$API_DEF_ID"; then API_DEF_ID=""; API_DEF_HASH=""; fi
    if [ "$NONINTERACTIVE" != "1" ]; then
        echo ""
        echo "   api_id/api_hash تلگرام — اختیاری (برای Local Bot API = آپلود تا ۲ گیگ). اگه داری:"
        echo "     ۱) برو https://my.telegram.org و با شماره‌ی تلگرامت وارد شو"
        echo "     ۲) API development tools → یه اپ بساز (اسم/توضیح دلخواه)"
        echo "     ۳) App api_id (عدد) و App api_hash (۳۲ کاراکتر) رو این‌جا وارد کن"
        echo "   (Enter خالی = جفت عمومی کلاینت رسمی تلگرام (اول Android، اگه تلگرام رد کرد بعدی‌ها)؛"
        echo "    کار می‌کنه ولی ممکنه یه وقتایی تلگرام موقتاً محدودش کنه — جفت اختصاصی مطمئن‌تره)"
    fi
    while :; do
        ask "TELEGRAM_API_ID" "$API_DEF_ID"
        TELEGRAM_API_ID="$ANSWER"
        if [ -z "$TELEGRAM_API_ID" ]; then
            TELEGRAM_API_ID="$PUBLIC_API_ID"; TELEGRAM_API_HASH="$PUBLIC_API_HASH"
            warn "جفت شخصی نداری؛ از جفت عمومی Telegram Android (api_id $PUBLIC_API_ID) استفاده می‌شه و اگه تلگرام ردش کنه خودکار جفت عمومی بعدی امتحان می‌شه. هر وقت جفت خودت رو از my.telegram.org گرفتی همین دستور رو دوباره بزن."
            break
        fi
        if [[ ! "$TELEGRAM_API_ID" =~ ^[0-9]{3,12}$ ]]; then
            fail "api_id فقط عدده."; [ "$NONINTERACTIVE" = "1" ] && exit 1; API_DEF_ID=""; continue
        fi
        ask "TELEGRAM_API_HASH" "$API_DEF_HASH" secret
        TELEGRAM_API_HASH="${ANSWER,,}"
        if [[ "$TELEGRAM_API_HASH" =~ ^[0-9a-f]{32}$ ]]; then break; fi
        fail "api_hash باید ۳۲ کاراکتر هگز باشه."
        [ "$NONINTERACTIVE" = "1" ] && exit 1
        API_DEF_HASH=""
    done
    ok "api_id: $TELEGRAM_API_ID / api_hash: $(mask "$TELEGRAM_API_HASH")"
fi

# ----- کانال انبار (NightNote Vault) — اختیاری
# هر فایل غیر ۱۸+ که تحویل داده می‌شه با مشخصات کامل تو این کانال خصوصی کپی می‌شه (کش).
VAULT_CHAT_ID="${VAULT_CHAT_ID:-$(envget VAULT_CHAT_ID)}"
VAULT_CHAT_ID="${VAULT_CHAT_ID// /}"
if [ "$NONINTERACTIVE" != "1" ]; then
    echo ""
    echo "   کانال خصوصی انبار (Vault) — اختیاری. بات باید تو اون کانال ادمین باشه."
    echo "   آی‌دی عددی کانال شبیه -1001234567890 (Enter خالی = بدون انبار؛ «-» = پاک‌کردن مقدار فعلی)"
    while :; do
        ask "VAULT_CHAT_ID" "$VAULT_CHAT_ID"; ANSWER="${ANSWER// /}"
        [ "$ANSWER" = "-" ] && ANSWER=""
        if [ -z "$ANSWER" ] || [[ "$ANSWER" =~ ^-100[0-9]{6,}$ ]]; then VAULT_CHAT_ID="$ANSWER"; break; fi
        fail "آی‌دی کانال باید با -100 شروع بشه و فقط عدد باشه (مثل -1001234567890)."
        VAULT_CHAT_ID=""
    done
elif [ -n "$VAULT_CHAT_ID" ] && [[ ! "$VAULT_CHAT_ID" =~ ^-100[0-9]{6,}$ ]]; then
    warn "VAULT_CHAT_ID=$VAULT_CHAT_ID معتبر نیست (باید -100… باشه) — انبار خاموش موند."; VAULT_CHAT_ID=""
fi

# ----- کانال معرفی‌شده تو پیام‌ها — اختیاری
CHANNEL_USERNAME="${CHANNEL_USERNAME:-$(envget CHANNEL_USERNAME)}"
CHANNEL_USERNAME="${CHANNEL_USERNAME#@}"
if [ "$NONINTERACTIVE" != "1" ]; then
    CH_DEF="$CHANNEL_USERNAME"
    [ -z "$CH_DEF" ] && [ "$UPDATE_MODE" != "1" ] && CH_DEF="$CHANNEL_HINT"
    echo ""
    echo "   کانالی که بات تو پیام‌ها معرفی می‌کنه (بدون @). Enter = پیشنهاد، «-» = هیچ کانالی"
    ask "CHANNEL_USERNAME" "$CH_DEF"
    [ "$ANSWER" = "-" ] && ANSWER=""
    CHANNEL_USERNAME="${ANSWER#@}"; CHANNEL_USERNAME="${CHANNEL_USERNAME// /}"
fi
if [ -n "$CHANNEL_USERNAME" ] && [[ ! "$CHANNEL_USERNAME" =~ ^[A-Za-z][A-Za-z0-9_]{3,31}$ ]]; then
    warn "یوزرنیم کانال «$CHANNEL_USERNAME» معتبر نیست — خالی موند."; CHANNEL_USERNAME=""
fi

ALLOWED_GROUP_IDS="${ALLOWED_GROUP_IDS:-$(envget ALLOWED_GROUP_IDS)}"
aask "ALLOWED_GROUP_IDS (گروه‌های مجاز با کاما، خالی = همه)" "$ALLOWED_GROUP_IDS"; ALLOWED_GROUP_IDS="${ANSWER// /}"
if [ -n "$ALLOWED_GROUP_IDS" ] && [[ ! "$ALLOWED_GROUP_IDS" =~ ^-?[0-9]+(,-?[0-9]+)*$ ]]; then
    warn "فرمت ALLOWED_GROUP_IDS درست نبود — خالی موند (همه‌ی گروه‌ها)."; ALLOWED_GROUP_IDS=""
fi

COOKIES_DIR="$INSTALL_DIR/cookies"
import_cookie() {  # import_cookie NAME ENVKEY "توضیح"
    local name="$1" key="$2" label="$3" src cur dest
    cur="$(envget "$key")"
    src="${!key:-}"
    if [ -z "$src" ] && [ "$NONINTERACTIVE" != "1" ] && [ "$ADVANCED" = "1" ]; then
        ask "$label — مسیر فایل کوکی Netscape روی همین سرور (اختیاری، Enter = رد)" ""
        src="$ANSWER"
    fi
    if [ -z "$src" ]; then
        [ -n "$cur" ] && ok "$key قبلی حفظ شد."
        return 0
    fi
    dest="$COOKIES_DIR/$name.txt"
    if [ "$src" = "$dest" ] || [ "$src" = "cookies/$name.txt" ]; then upsert_env "$key" "$dest"; return 0; fi
    if [ ! -f "$src" ]; then warn "فایل $src پیدا نشد — $key تنظیم نشد."; return 0; fi
    if ! grep -q $'\t' <<<"$(head -c 4096 "$src")"; then warn "$src شبیه فایل کوکی Netscape نیست (ستون‌های tab-جدا) — باز هم کپی می‌شه."; fi
    run mkdir -p "$COOKIES_DIR"
    run install -m 600 "$src" "$dest"
    upsert_env "$key" "$dest"
    ok "$key ← $dest"
}

# ----- دیتابیس
CUR_DB_URL="$(envget DATABASE_URL)"
DB_DEF=0
case "${DB:-$CUR_DB_URL}" in postgres*) DB_DEF=1 ;; esac
aask_yn "PostgreSQL به‌جای SQLite؟ (برای کاربر زیاد؛ نصب و ساختش خودکاره)" "$DB_DEF"
USE_POSTGRES="$ANSWER"

# ----- لینک مستقیم
DL_DEF="$(bool_to_num "${DIRECT_LINK_ENABLED:-$(envget DIRECT_LINK_ENABLED)}")"
aask_yn "لینک دانلود مستقیم (وب‌سرور + QR) فعال باشه؟" "$DL_DEF"
DIRECT_LINK_ON="$ANSWER"
DIRECT_LINK_PORT="${DIRECT_LINK_PORT:-$(envget DIRECT_LINK_PORT)}"; DIRECT_LINK_PORT="${DIRECT_LINK_PORT:-8090}"
DIRECT_LINK_PUBLIC_URL="${DIRECT_LINK_PUBLIC_URL:-$(envget DIRECT_LINK_PUBLIC_URL)}"
if [ "$DIRECT_LINK_ON" = "1" ]; then
    aask "پورت وب‌سرور لینک مستقیم" "$DIRECT_LINK_PORT"; DIRECT_LINK_PORT="$ANSWER"
    [[ "$DIRECT_LINK_PORT" =~ ^[0-9]{2,5}$ ]] || { warn "پورت نامعتبر — 8090"; DIRECT_LINK_PORT=8090; }
    if [ -z "$DIRECT_LINK_PUBLIC_URL" ]; then
        PUBLIC_IP="$(curl -fsS -m 8 https://api.ipify.org 2>/dev/null || curl -fsS -m 8 https://ifconfig.me 2>/dev/null || true)"
        [ -n "$PUBLIC_IP" ] && DIRECT_LINK_PUBLIC_URL="http://$PUBLIC_IP:$DIRECT_LINK_PORT"
    fi
    aask "آدرس عمومی لینک‌ها (مثل https://dl.example.com)" "$DIRECT_LINK_PUBLIC_URL"
    DIRECT_LINK_PUBLIC_URL="${ANSWER%/}"
    [ -z "$DIRECT_LINK_PUBLIC_URL" ] && warn "آدرس عمومی خالیه — بعداً DIRECT_LINK_PUBLIC_URL رو تو .env بذار."
fi

# ----- خلاصه
echo ""
echo "=============================================="
echo " خلاصه"
echo "=============================================="
echo "  حالت:              $([ "$UPDATE_MODE" = "1" ] && echo "آپدیت نصب قبلی" || echo "نصب تازه")"
echo "  مسیر نصب:          $INSTALL_DIR  (شاخه: $BRANCH)"
echo "  بات:               ${BOT_TG_USERNAME:+@$BOT_TG_USERNAME }(id $BOT_ID)"
echo "  ادمین‌ها:          $ADMIN_IDS"
echo "  انبار (Vault):     ${VAULT_CHAT_ID:-خاموش}"
echo "  کانال معرفی:       $([ -n "$CHANNEL_USERNAME" ] && echo "@$CHANNEL_USERNAME" || echo "—")"
echo "  Local Bot API:     $([ "$USE_LOCAL" = "1" ] && echo "روشن — آپلود تا ۲ گیگ (api_id $TELEGRAM_API_ID)" || echo "خاموش — سقف ۵۰ مگ")"
echo "  دیتابیس:           $([ "$USE_POSTGRES" = "1" ] && echo PostgreSQL || echo SQLite)"
echo "  لینک مستقیم:       $([ "$DIRECT_LINK_ON" = "1" ] && echo "روشن — ${DIRECT_LINK_PUBLIC_URL:-?}" || echo خاموش)"
echo "=============================================="
if [ "$NONINTERACTIVE" != "1" ] && [ "$ADVANCED" = "1" ]; then
    ask_yn "شروع نصب؟" 1
    [ "$ANSWER" = "1" ] || { warn "لغو شد — چیزی تغییر نکرد."; exit 0; }
fi

# ---------------------------------------------------------------- ۵) کاربر سرویس و پوشه‌ها
step "۵) کاربر سرویس و پوشه‌ها"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    run useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
    ok "کاربر سیستمی $SERVICE_USER ساخته شد."
fi
# BOT_API_DIR همیشه ساخته می‌شه: ReadWritePaths در systemd روی مسیر ناموجود
# کل سرویس رو با «Failed to set up mount namespacing» از کار می‌ندازه
run mkdir -p "$DATA_DIR/direct_links" "$INSTALL_DIR/logs" "$COOKIES_DIR" "$BOT_API_DIR"
SVC_UID="$(id -u "$SERVICE_USER" 2>/dev/null || echo 999)"
SVC_GID="$(id -g "$SERVICE_USER" 2>/dev/null || echo 999)"

# کوکی‌ها (بعد از ساخت پوشه)
import_cookie instagram INSTAGRAM_COOKIE_FILE "کوکی اینستاگرام (برای پست‌های خصوصی/نرخ خطای کمتر)"
import_cookie youtube YOUTUBE_COOKIE_FILE "کوکی یوتیوب (فقط اگه سرور 403 می‌گیره)"

# ---------------------------------------------------------------- ۶) PostgreSQL (اختیاری)
DATABASE_URL="${DATABASE_URL:-}"
setup_postgres() {
    step "۶) PostgreSQL"
    apt_install postgresql postgresql-client || die "نصب PostgreSQL ناموفق بود."
    if [ "$DRY_RUN" = "1" ]; then DATABASE_URL="postgresql+asyncpg://downloader:***@127.0.0.1:5432/downloader_bot"; return 0; fi
    has_systemd && systemctl enable --now postgresql >/dev/null 2>&1 || true
    if command -v pg_lsclusters >/dev/null 2>&1; then
        local down_ver down_name
        read -r down_ver down_name < <(pg_lsclusters -h 2>/dev/null | awk '$4=="down"{print $1" "$2; exit}') || true
        if [ -n "${down_ver:-}" ]; then pg_ctlcluster "$down_ver" "$down_name" start || true; fi
    fi
    local port i pass existing=""
    port="$(pg_lsclusters -h 2>/dev/null | awk 'NR==1{print $3}')"; port="${port:-5432}"
    for i in $(seq 1 30); do runuser -u postgres -- pg_isready -q -p "$port" && break; sleep 1; done
    runuser -u postgres -- pg_isready -q -p "$port" || die "PostgreSQL بالا نیومد (pg_lsclusters)."
    if [[ "$CUR_DB_URL" =~ postgresql\+asyncpg://downloader:([A-Za-z0-9]+)@ ]]; then existing="${BASH_REMATCH[1]}"; fi
    if [ -n "$existing" ] && PGPASSWORD="$existing" psql -h 127.0.0.1 -p "$port" -U downloader -d downloader_bot -tAc "SELECT 1" >/dev/null 2>&1; then
        pass="$existing"; ok "دیتابیس و رمز قبلی سالمه."
    else
        pass="$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 32 || true)"
        if grep -q 1 <<<"$(runuser -u postgres -- psql -p "$port" -tAc "SELECT 1 FROM pg_roles WHERE rolname='downloader'")"; then
            runuser -u postgres -- psql -q -p "$port" -c "ALTER ROLE downloader WITH LOGIN PASSWORD '$pass';" >/dev/null
        else
            runuser -u postgres -- psql -q -p "$port" -c "CREATE ROLE downloader LOGIN PASSWORD '$pass';" >/dev/null
        fi
        grep -q 1 <<<"$(runuser -u postgres -- psql -p "$port" -tAc "SELECT 1 FROM pg_database WHERE datname='downloader_bot'")" \
            || runuser -u postgres -- createdb -p "$port" -O downloader downloader_bot
        PGPASSWORD="$pass" psql -h 127.0.0.1 -p "$port" -U downloader -d downloader_bot -tAc "SELECT 1" >/dev/null 2>&1 \
            || die "اتصال TCP به PostgreSQL با کاربر downloader برقرار نشد."
        ok "کاربر/دیتابیس PostgreSQL آماده شد."
    fi
    # 127.0.0.1 نه localhost (asyncpg اول ::1 رو امتحان می‌کنه)
    DATABASE_URL="postgresql+asyncpg://downloader:${pass}@127.0.0.1:${port}/downloader_bot"
}
if [ "$USE_POSTGRES" = "1" ]; then
    setup_postgres
else
    case "$CUR_DB_URL" in sqlite*) DATABASE_URL="${DATABASE_URL:-$CUR_DB_URL}" ;; esac
    DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:///$DATA_DIR/bot.db}"
    # نصب‌های قبلی bot.db رو داخل پوشه‌ی پروژه داشتن - همون حفظ می‌شه
fi

# ---------------------------------------------------------------- ۷) نوشتن .env
step "۷) نوشتن .env"
upsert_env BOT_TOKEN "$BOT_TOKEN"
[ -n "$BOT_TG_USERNAME" ] && [ "$BOT_TG_USERNAME" != "unverified" ] && upsert_env BOT_USERNAME "$BOT_TG_USERNAME"
upsert_env ADMIN_IDS "$ADMIN_IDS"
upsert_env CHANNEL_USERNAME "$CHANNEL_USERNAME"
upsert_env VAULT_CHAT_ID "$VAULT_CHAT_ID"
[ -n "$JS_RUNTIME_SPEC" ] && upsert_env YTDLP_JS_RUNTIMES "$JS_RUNTIME_SPEC"
upsert_env ALLOWED_GROUP_IDS "$ALLOWED_GROUP_IDS"
upsert_env DATABASE_URL "$DATABASE_URL"
# Redis: سرور معمولی همیشه Redis محلی (Celery broker/result روی db 0 و 2 — Upstash فقط db 0 داره:
# «Only 0th database is supported» → beat کرش → حلقه‌ی ری‌استارت). Redis ابری (Upstash، rediss://)
# فقط برای صف/انبار Vault، اونم با VAULT_REDIS_URL.
LOCAL_REDIS="redis://127.0.0.1:6379/0"
is_local_redis() { case "$1" in redis://127.0.0.1*|redis://localhost*|"") return 0 ;; *) return 1 ;; esac; }
VAULT_REDIS_URL="${VAULT_REDIS_URL:-$(envget VAULT_REDIS_URL)}"
for cand in "${REDIS_URL_ENV:-}" "$(envget REDIS_URL)"; do
    if ! is_local_redis "$cand" && [ -z "$VAULT_REDIS_URL" ]; then
        VAULT_REDIS_URL="$cand"
        warn "REDIS_URL ابری بود — به VAULT_REDIS_URL منتقل شد؛ Celery/بات از Redis محلی استفاده می‌کنن."
    fi
done
upsert_env REDIS_URL "$LOCAL_REDIS"
upsert_env VAULT_REDIS_URL "$VAULT_REDIS_URL"
for k in CELERY_BROKER_URL CELERY_RESULT_BACKEND; do
    if ! is_local_redis "$(envget "$k")"; then upsert_env "$k" ""; fi
done
upsert_env DATA_DIR "$DATA_DIR"
upsert_env DIRECT_LINK_DIR "$DATA_DIR/direct_links"
upsert_env USE_LOCAL_BOT_API_SERVER "$([ "$USE_LOCAL" = "1" ] && echo true || echo false)"
upsert_env LOCAL_BOT_API_URL "http://127.0.0.1:${BOT_API_PORT}"
upsert_env BOT_API_LOCAL_FILES_DIR "$BOT_API_DIR"
if [ "$USE_LOCAL" = "1" ]; then
    upsert_env TELEGRAM_API_ID "$TELEGRAM_API_ID"
    upsert_env TELEGRAM_API_HASH "$TELEGRAM_API_HASH"
    upsert_env MAX_FILE_SIZE_MB "$(envget MAX_FILE_SIZE_MB | grep -vxE "50|150|200" || echo 2000)"
else
    upsert_env MAX_FILE_SIZE_MB 50
fi
[ -n "${TELEGRAM_PROXY:-}" ] && upsert_env TELEGRAM_PROXY "$TELEGRAM_PROXY"
upsert_env COOKIES_FILE "$COOKIES_DIR/cookies.txt"   # آپلود cookies.txt از پنل ادمین (/admin ← 🍪)
# حالت normal: ترفندهای هاست رایگان صریحاً خاموش (حتی اگه .env قدیمی از هاست رایگان اومده باشه)
upsert_env DEPLOY_MODE normal
upsert_env LITE_MODE 0
upsert_env DB_SNAPSHOT 0
upsert_env SELFTEST_QUEUE 0
upsert_env CPU_GOV_ENABLED 0
upsert_env LOG_TO_STDOUT 0
# Local Bot API با systemd سرویس خودشه (نه زیرپروسه‌ی بات)؛ بدون systemd، run.py خودش اجراش می‌کنه
if has_systemd || [ "$DRY_RUN" = "1" ]; then upsert_env BOT_API_AUTOSTART 0; else upsert_env BOT_API_AUTOSTART 1; fi
upsert_env WARP_PROXY "$WARP"
upsert_env GEO_PROXY "$GEO_PROXY_ARG"
# ترفندهای هاست رایگان (اگه .env از Hostless/serv00 اومده): سقف دیسک/رم مصنوعی، نصب Node سر هر استارت، ...
# سرور معمولی محدودیت واقعی دیسک (MIN_FREE_DISK_MB/DISK_*_PERCENT) و رم خودش رو داره.
for k in BOT_TOKEN_URL NN_KEY WARP_PROFILE_B64 MIN_FREE_DISK_MB DISK_BUDGET_MB DISK_BUDGET_ROOT LOWMEM LOWMEM_LIMIT_MB \
         FFMPEG_SHIM FFMPEG_THREADS JS_RUNTIME_INSTALL RUN_ALL_EXEC_SINGLE LITE_MAX_PENDING_SENDS; do
    if [ -n "$(envget "$k")" ]; then upsert_env "$k" ""; fi   # رله‌ی توکن/پروفایل WARP هاست رایگان
done
upsert_env DIRECT_LINK_ENABLED "$([ "$DIRECT_LINK_ON" = "1" ] && echo true || echo false)"
if [ "$DIRECT_LINK_ON" = "1" ]; then
    upsert_env DIRECT_LINK_PORT "$DIRECT_LINK_PORT"
    [ -n "$DIRECT_LINK_PUBLIC_URL" ] && upsert_env DIRECT_LINK_PUBLIC_URL "$DIRECT_LINK_PUBLIC_URL"
fi
chmod 600 "$ENV_FILE"
ok ".env نوشته شد (فقط کلیدهای بالا؛ بقیه‌ی تنظیمات دست‌نخورده)."

if [ "$DRY_RUN" = "1" ]; then
    info "[dry-run] .env تولیدشده (مقادیر حساس ماسک شده):"
    grep -vE '^[[:space:]]*(#|$)' "$ENV_FILE" | sed -E 's/^(BOT_TOKEN|TELEGRAM_API_HASH|DATABASE_URL|ADMIN_PASSWORD|WEB_SECRET_KEY|FILELU_API_KEY)=.*/\1=****/' | sed 's/^/     /'
fi

# ---------------------------------------------------------------- ۸) Local Bot API Server
# پیش‌فرض (--bot-api binary): باینری رسمی telegram-bot-api (همون ایمیج aiogram، بدون
# Docker) در /opt/telegram-bot-api + سرویس systemd «telegram-bot-api». --bot-api source:
# build از سورس رسمی tdlib/telegram-bot-api. --bot-api docker: کانتینر (روش قدیمی).
LOCAL_READY=0
BOT_API_UNIT="telegram-bot-api"
BOT_API_HOME="/opt/telegram-bot-api"
wait_bot_api() {
    local _
    for _ in $(seq 1 30); do
        if curl -s -o /dev/null -m 3 "http://127.0.0.1:${BOT_API_PORT}/"; then return 0; fi
        sleep 2
    done
    return 1
}
build_bot_api_source() {  # build از سورس رسمی؛ خروجی: /usr/local/bin/telegram-bot-api
    local src=/usr/local/src/telegram-bot-api jobs mem_mb
    info "build telegram-bot-api از سورس (چند ده دقیقه؛ حداقل ~۲ گیگ رم) ..."
    apt_install make git zlib1g-dev libssl-dev gperf cmake g++ || return 1
    [ "$DRY_RUN" = "1" ] && return 0
    if [ -d "$src/.git" ]; then git -C "$src" pull -q --recurse-submodules || true; git -C "$src" submodule update -q --init --recursive || true
    else git clone -q --recursive --depth 1 https://github.com/tdlib/telegram-bot-api.git "$src" || return 1; fi
    mem_mb=$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo)
    jobs=$(( mem_mb / 2500 )); [ "$jobs" -lt 1 ] && jobs=1; [ "$jobs" -gt "$(nproc)" ] && jobs=$(nproc)
    [ "$mem_mb" -lt 1800 ] && warn "رم ${mem_mb}MB کمه؛ build ممکنه با کمبود حافظه بخوابه (swap اضافه کن یا --bot-api binary)."
    mkdir -p "$src/build" && (cd "$src/build" && cmake -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX:PATH=/usr/local .. >/dev/null \
        && cmake --build . --target install -j "$jobs" >/dev/null) || return 1
    [ -x /usr/local/bin/telegram-bot-api ]
}
if [ "$USE_LOCAL" = "1" ] && [ "$DRY_RUN" != "1" ] && ! has_systemd && [ "$BOT_API_METHOD" != "docker" ]; then
    step "۸) Local Bot API Server"
    info "systemd نیست — run.py موقع استارت خودش باینری telegram-bot-api رو دانلود/اجرا می‌کنه (اگه نشد: ابری، ۵۰ مگ)."
elif [ "$USE_LOCAL" = "1" ]; then
    step "۸) Local Bot API Server ($BOT_API_METHOD)"
    # فایل env فقط-روت تا api_hash تو «ps»/تاریخچه‌ی شل دیده نشه (systemd/Docker قبل از افت دسترسی می‌خونن)
    run install -d -m 700 /etc/downloader_bot
    if [ "$DRY_RUN" != "1" ]; then
        umask 077
        printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\n' "$TELEGRAM_API_ID" "$TELEGRAM_API_HASH" > /etc/downloader_bot/bot-api.env
        umask 022
    fi
    if [ "$BOT_API_METHOD" = "docker" ]; then
        if has_systemd && systemctl is-enabled --quiet "$BOT_API_UNIT" 2>/dev/null; then
            run systemctl disable --now "$BOT_API_UNIT" >/dev/null 2>&1 || true
        fi
        if ! command -v docker >/dev/null 2>&1; then
            info "نصب Docker (get.docker.com) ..."
            if [ "$DRY_RUN" = "1" ]; then run sh get-docker.sh
            else
                curl -fsSL https://get.docker.com -o /tmp/get-docker.sh && sh /tmp/get-docker.sh >/dev/null \
                    || apt_install docker.io || warn "نصب Docker ناموفق بود."
                rm -f /tmp/get-docker.sh
            fi
        fi
        has_systemd && run systemctl enable --now docker >/dev/null 2>&1 || true
        if [ "$DRY_RUN" = "1" ] || docker info >/dev/null 2>&1; then
            # فایل env فقط-روت تا api_hash تو «ps»/تاریخچه‌ی شل دیده نشه
            run install -d -m 700 /etc/downloader_bot
            if [ "$DRY_RUN" != "1" ]; then
                umask 077
                printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\n' "$TELEGRAM_API_ID" "$TELEGRAM_API_HASH" > /etc/downloader_bot/bot-api.env
                umask 022
            fi
            PROXY_ARG=()
            case "${TELEGRAM_PROXY:-}" in http://*|https://*) PROXY_ARG=(--proxy="$TELEGRAM_PROXY") ;; esac
            CFG_HASH="$(printf '%s|%s|%s|%s|%s|%s' "$TELEGRAM_API_ID" "$TELEGRAM_API_HASH" "$SVC_UID" "$BOT_API_PORT" "$BOT_API_IMAGE" "${PROXY_ARG[*]:-}" | sha256sum | cut -c1-16)"
            CUR_HASH="$(docker inspect -f '{{ index .Config.Labels "nightnote.cfg" }}' "$BOT_API_CONTAINER" 2>/dev/null || true)"
            if [ "$DRY_RUN" != "1" ] && [ "$CUR_HASH" = "$CFG_HASH" ]; then
                docker start "$BOT_API_CONTAINER" >/dev/null 2>&1 || true
                ok "کانتینر $BOT_API_CONTAINER با همین تنظیمات از قبل هست."
            else
                if [ -n "$CUR_HASH" ] || grep -qx "$BOT_API_CONTAINER" <<<"$(docker ps -a --format '{{.Names}}' 2>/dev/null || true)"; then
                    info "تنظیمات عوض شده/نسخه‌ی قدیمی — کانتینر از نو ساخته می‌شه (داده‌ها حفظ می‌شن) ..."
                    run docker rm -f "$BOT_API_CONTAINER" >/dev/null 2>&1 || true
                fi
                run docker pull -q "$BOT_API_IMAGE" >/dev/null || warn "docker pull ناموفق بود — اگه ایمیج محلی هست ادامه می‌ده."
                # سرور محلی با uid/gid همون کاربر سرویس اجرا می‌شه تا بات بتونه فایل‌های
                # دریافتی (get_file در حالت --local مسیر محلی برمی‌گردونه) رو بخونه و
                # پاک کنه؛ entrypoint ایمیج پیش‌فرض با کاربر 101 اجرا می‌کرد و فایل‌ها
                # برای بات غیرقابل‌حذف می‌موندن.
                run chown -R "$SVC_UID:$SVC_GID" "$BOT_API_DIR"
                run docker run -d --name "$BOT_API_CONTAINER" --restart unless-stopped \
                    --label "nightnote.cfg=$CFG_HASH" \
                    --user "$SVC_UID:$SVC_GID" \
                    --env-file /etc/downloader_bot/bot-api.env \
                    -p "127.0.0.1:${BOT_API_PORT}:8081" \
                    -v "$BOT_API_DIR:$BOT_API_DIR" \
                    --tmpfs /tmp/telegram-bot-api:rw,mode=1777 \
                    --entrypoint telegram-bot-api \
                    "$BOT_API_IMAGE" \
                    --http-port=8081 --dir="$BOT_API_DIR" --temp-dir=/tmp/telegram-bot-api --local "${PROXY_ARG[@]}" >/dev/null
            fi
            if [ "$DRY_RUN" = "1" ]; then LOCAL_READY=1
            else
                info "منتظر آماده شدن سرور محلی روی 127.0.0.1:${BOT_API_PORT} ..."
                for _ in $(seq 1 30); do
                    if curl -s -o /dev/null -m 3 "http://127.0.0.1:${BOT_API_PORT}/"; then LOCAL_READY=1; break; fi
                    sleep 2
                done
                if [ "$LOCAL_READY" = "1" ]; then ok "Local Bot API Server بالاست."
                else
                    fail "سرور محلی جواب نداد. لاگ: docker logs $BOT_API_CONTAINER --tail 30"
                    docker logs "$BOT_API_CONTAINER" --tail 10 2>&1 | sed 's/^/     /' || true
                fi
            fi
        else
            fail "Docker در دسترس نیست (مثلاً داخل کانتینر/OpenVZ)."
        fi
    else
        # کانتینر قدیمی (نصب‌های قبلی) پورت رو اشغال نکنه
        if [ "$DRY_RUN" != "1" ] && command -v docker >/dev/null 2>&1 \
            && [ -n "$(docker inspect -f '{{ index .Config.Labels "nightnote.cfg" }}' "$BOT_API_CONTAINER" 2>/dev/null)" ]; then
            info "کانتینر قدیمی $BOT_API_CONTAINER برداشته می‌شه (حالا سرویس systemd) — داده‌ها حفظ می‌شن."
            docker rm -f "$BOT_API_CONTAINER" >/dev/null 2>&1 || true
        fi
        BOT_API_CMD=""
        if [ "$BOT_API_METHOD" = "binary" ]; then
            if [ "$DRY_RUN" = "1" ]; then BOT_API_CMD="$BOT_API_HOME/bin-ARCH/usr/local/bin/telegram-bot-api"; info "[dry-run] دانلود باینری رسمی → $BOT_API_HOME"
            else
                info "نصب باینری رسمی telegram-bot-api ($BOT_API_IMAGE، بدون Docker) ..."
                mkdir -p "$BOT_API_HOME"
                BOT_API_CMD="$(cd "$INSTALL_DIR" && TELEGRAM_BOT_API_IMAGE="$BOT_API_IMAGE" "$PYTHON_BIN" -m utils.bot_api_server install-binary "$BOT_API_HOME" 2>/dev/null | tail -n 1)" || BOT_API_CMD=""
                if [ -n "$BOT_API_CMD" ] && eval "$BOT_API_CMD --version" >/dev/null 2>&1; then
                    ok "باینری: $(eval "$BOT_API_CMD --version" 2>&1 | head -n 1)"
                else
                    warn "باینری آماده نصب/اجرا نشد — build از سورس امتحان می‌شه."; BOT_API_CMD=""
                fi
            fi
        fi
        if [ -z "$BOT_API_CMD" ]; then
            if build_bot_api_source; then BOT_API_CMD="/usr/local/bin/telegram-bot-api"; ok "telegram-bot-api از سورس build و نصب شد."
            else fail "build از سورس ناموفق بود."; fi
        fi
        if [ -n "$BOT_API_CMD" ]; then
            run chown -R "$SVC_UID:$SVC_GID" "$BOT_API_DIR"
            PROXY_OPT=""
            case "${TELEGRAM_PROXY:-}" in http://*|https://*) PROXY_OPT=" --proxy=$TELEGRAM_PROXY" ;; esac
            BOT_API_UNIT_CONTENT="[Unit]
Description=Telegram Bot API server (local mode, uploads up to 2 GB) for NightDownloaderBot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
EnvironmentFile=/etc/downloader_bot/bot-api.env
ExecStart=$BOT_API_CMD --local --http-port=$BOT_API_PORT --http-ip-address=127.0.0.1 --dir=$BOT_API_DIR --temp-dir=/var/tmp/telegram-bot-api --verbosity=1$PROXY_OPT
ExecStartPre=+/bin/mkdir -p /var/tmp/telegram-bot-api
ExecStartPre=+/bin/chown $SERVICE_USER:$SERVICE_USER /var/tmp/telegram-bot-api
Restart=always
RestartSec=3
LimitNOFILE=65536
NoNewPrivileges=true
ProtectSystem=full
ProtectHome=true
ReadWritePaths=$BOT_API_DIR /var/tmp/telegram-bot-api

[Install]
WantedBy=multi-user.target
"
            if [ "$DRY_RUN" = "1" ]; then info "[dry-run] /etc/systemd/system/$BOT_API_UNIT.service:"; printf '%s\n' "$BOT_API_UNIT_CONTENT" | sed 's/^/     /'; LOCAL_READY=1
            elif has_systemd; then
                mkdir -p /var/tmp/telegram-bot-api
                printf '%s' "$BOT_API_UNIT_CONTENT" > "/etc/systemd/system/$BOT_API_UNIT.service"
                systemctl daemon-reload
                systemctl enable "$BOT_API_UNIT" >/dev/null 2>&1 || true
                systemctl restart "$BOT_API_UNIT" || true
                info "منتظر آماده شدن سرور محلی روی 127.0.0.1:${BOT_API_PORT} ..."
                if wait_bot_api; then LOCAL_READY=1; ok "Local Bot API Server بالاست (سرویس systemd: $BOT_API_UNIT)."
                else fail "سرور محلی جواب نداد:"; journalctl -u "$BOT_API_UNIT" -n 15 --no-pager 2>/dev/null | sed 's/^/     /' || true; fi
                # لاگین بات روی سرور محلی (قبل از هر logOut از ابر). با جفت عمومی، اگه رد شد بعدی.
                if [ "$LOCAL_READY" = "1" ] && [ -n "$BOT_TOKEN" ] && [ "$SKIP_TOKEN_CHECK" != "1" ]; then
                    LOGIN_OK=0
                    if is_public_api_id "$TELEGRAM_API_ID"; then ROT=("${PUBLIC_API_PAIRS[@]}"); else ROT=("$TELEGRAM_API_ID:$TELEGRAM_API_HASH:personal"); fi
                    for pair in "${ROT[@]}"; do
                        pid="${pair%%:*}"; rest="${pair#*:}"; phash="${rest%%:*}"; pname="${rest#*:}"
                        if [ "$pid" != "$TELEGRAM_API_ID" ]; then
                            info "امتحان جفت عمومی $pname (api_id $pid) ..."
                            TELEGRAM_API_ID="$pid"; TELEGRAM_API_HASH="$phash"
                            umask 077; printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\n' "$TELEGRAM_API_ID" "$TELEGRAM_API_HASH" > /etc/downloader_bot/bot-api.env; umask 022
                            systemctl stop "$BOT_API_UNIT" || true
                            rm -rf "${BOT_API_DIR:?}/${BOT_TOKEN%%:*}:"* 2>/dev/null || true
                            systemctl start "$BOT_API_UNIT" || true
                            wait_bot_api || continue
                        fi
                        code="$(curl -s -o /dev/null -w '%{http_code}' -m 60 "http://127.0.0.1:${BOT_API_PORT}/bot${BOT_TOKEN}/getMe" || true)"
                        if [ "$code" = "200" ]; then LOGIN_OK=1; ok "بات روی سرور محلی لاگین شد (api_id $TELEGRAM_API_ID)."
                            upsert_env TELEGRAM_API_ID "$TELEGRAM_API_ID"; upsert_env TELEGRAM_API_HASH "$TELEGRAM_API_HASH"; break; fi
                        warn "سرور محلی لاگین بات رو با api_id $pid رد کرد (HTTP $code)."
                        [ "$code" = "401" ] || break
                    done
                    if [ "$LOGIN_OK" != "1" ]; then
                        LOCAL_READY=0
                        fail "لاگین بات روی Local Bot API نشد — بات روی سرور ابری می‌مونه (logOut نمی‌شه). جفت شخصی از my.telegram.org بذار و دوباره اجرا کن."
                    fi
                fi
            else
                warn "systemd نیست — سرویس Local Bot API ساخته نشد."
            fi
        fi
    fi
    if [ "$LOCAL_READY" != "1" ]; then
        warn "Local Bot API کنار گذاشته شد — سقف آپلود ۵۰ مگ. بعد از رفع مشکل همین دستور رو دوباره بزن."
        USE_LOCAL=0
        upsert_env USE_LOCAL_BOT_API_SERVER false
        upsert_env MAX_FILE_SIZE_MB 50
    fi
else
    if [ "$DRY_RUN" != "1" ] && has_systemd && systemctl is-enabled --quiet "$BOT_API_UNIT" 2>/dev/null; then
        info "Local Bot API خاموش شد — سرویس $BOT_API_UNIT متوقف می‌شه."
        systemctl disable --now "$BOT_API_UNIT" >/dev/null 2>&1 || true
    fi
    if [ "$DRY_RUN" != "1" ] && grep -qx "$BOT_API_CONTAINER" <<<"$(docker ps -a --format '{{.Names}}' 2>/dev/null || true)"; then
        if [ -n "$(docker inspect -f '{{ index .Config.Labels "nightnote.cfg" }}' "$BOT_API_CONTAINER" 2>/dev/null)" ]; then
            info "Local Bot API خاموش شد — کانتینر ما متوقف می‌شه."
            docker stop "$BOT_API_CONTAINER" >/dev/null 2>&1 || true
        fi
    fi
fi

# ---------------------------------------------------------------- ۸ب) POT provider یوتیوب (اختیاری)
# فقط اگه Docker از قبل در دسترسه (برای این یکی Docker نصب نمی‌کنیم). اگه
# بالا نیاد، YTDLP_POT_PROVIDER_URL خالی می‌مونه و بات بدون توکن کار می‌کنه.
if [ "$POT_PROVIDER" = "1" ] && { [ "$DRY_RUN" = "1" ] || docker info >/dev/null 2>&1; }; then
    step "۸ب) POT provider یوتیوب (Docker)"
    if [ "$DRY_RUN" != "1" ] && grep -qx "$POT_CONTAINER" <<<"$(docker ps --format '{{.Names}}' 2>/dev/null || true)"; then
        ok "کانتینر $POT_CONTAINER از قبل در حال اجراست."
    else
        run docker rm -f "$POT_CONTAINER" >/dev/null 2>&1 || true
        run docker pull -q "$POT_IMAGE" >/dev/null || warn "docker pull ناموفق بود — اگه ایمیج محلی هست ادامه می‌ده."
        run docker run -d --name "$POT_CONTAINER" --restart unless-stopped \
            -p "127.0.0.1:${POT_PORT}:4416" "$POT_IMAGE" >/dev/null \
            || warn "اجرای POT provider ناموفق بود — یوتیوب بدون توکن ادامه می‌ده."
    fi
    if [ "$DRY_RUN" = "1" ] || grep -qx "$POT_CONTAINER" <<<"$(docker ps --format '{{.Names}}' 2>/dev/null || true)"; then
        upsert_env YTDLP_POT_PROVIDER_URL "http://127.0.0.1:${POT_PORT}"
        ok "POT provider روی 127.0.0.1:${POT_PORT}."
    else
        upsert_env YTDLP_POT_PROVIDER_URL ""
    fi
else
    [ "$POT_PROVIDER" = "1" ] && info "Docker در دسترس نیست — POT provider یوتیوب رد شد (اختیاریه)."
    upsert_env YTDLP_POT_PROVIDER_URL ""
fi

# ---------------------------------------------------------------- ۹) مالکیت + venv
step "۹) محیط پایتون (venv + requirements)"
run chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR" "$DATA_DIR"
VENV="$INSTALL_DIR/venv"
if [ "$DRY_RUN" != "1" ] && [ -e "$VENV/bin/python" ] && { ! "$VENV/bin/python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null || ! py_compat "$VENV/bin/python"; }; then
    warn "venv قدیمی (Python < 3.10 یا با باگ typing) — با $($PYTHON_BIN --version 2>&1) از نو ساخته می‌شه."; rm -rf "$VENV"
fi
if [ "$DRY_RUN" = "1" ] || [ ! -e "$VENV/bin/python" ]; then
    as_svc "$PYTHON_BIN" -m venv "$VENV"
fi
pip_ok=0
for i in 1 2 3; do
    if as_svc "$VENV/bin/pip" install -q --disable-pip-version-check --upgrade pip wheel \
        && as_svc "$VENV/bin/pip" install -q --disable-pip-version-check -r "$INSTALL_DIR/requirements.txt"; then
        pip_ok=1; break
    fi
    warn "pip install ناموفق بود (تلاش $i/3)."; sleep 5
done
[ "$pip_ok" = "1" ] || die "نصب وابستگی‌های پایتون ناموفق بود (اتصال به pypi.org رو چک کن)."
ok "وابستگی‌ها نصب شدن."
# رانتایم JS: اگه Node سیستمی نصب نشد، همون install_node خودِ بات (Node رسمی تو DATA_DIR/bin)
if [ -z "$JS_RUNTIME_SPEC" ] && [ "$DRY_RUN" != "1" ]; then
    NODE_P="$(as_svc bash -c "cd '$INSTALL_DIR' && DATA_DIR='$DATA_DIR' '$VENV/bin/python' -c 'from utils.js_runtime import install_node; print(install_node() or \"\")'" 2>/dev/null | tail -n 1)" || NODE_P=""
    if [ -n "$NODE_P" ]; then JS_RUNTIME_SPEC="node:$NODE_P"; upsert_env YTDLP_JS_RUNTIMES "$JS_RUNTIME_SPEC"; ok "رانتایم JS: $NODE_P"
    else warn "Node.js نصب نشد — یوتیوب با کلاینت‌های محدود کار می‌کنه."; fi
fi

# ---------------------------------------------------------------- ۱۰) migration
step "۱۰) دیتابیس (migration)"
if as_svc bash -c "cd '$INSTALL_DIR' && '$VENV/bin/python' -m db.migrate"; then ok "دیتابیس به‌روزه."
else die "migration ناموفق بود — خروجی بالا رو ببین."; fi

# ---------------------------------------------------------------- ۱۱) logOut از سرور ابری
if [ "$USE_LOCAL" = "1" ] && [ "$DRY_RUN" != "1" ] && ! has_systemd; then
    info "logOut از ابر رو خود بات موقع استارت انجام می‌ده (بدون systemd)."
elif [ "$USE_LOCAL" = "1" ]; then
    step "۱۱) انتقال بات به سرور محلی (logOut یک‌باره از ابر)"
    if as_svc bash -c "cd '$INSTALL_DIR' && '$VENV/bin/python' -m utils.local_bot_api ensure-logout"; then
        ok "بات روی Local Bot API Server فعاله."
    else
        warn "logOut/تأیید سرور محلی ناموفق بود — بات موقع استارت خودش دوباره امتحان می‌کنه."
    fi
else
    # برگشت به ابر: نشانگر پاک می‌شه تا دفعه‌ی بعدِ روشن‌کردن، logOut دوباره انجام بشه
    as_svc bash -c "cd '$INSTALL_DIR' && '$VENV/bin/python' -m utils.local_bot_api clear-marker" >/dev/null 2>&1 || true
fi

# ---------------------------------------------------------------- ۱۲) systemd
# هر جزء سرویس جدای خودش (ری‌استارت/لاگ مستقل):
#   downloader-bot (بات)، downloader-worker@1..N (ورکر دانلود Celery)، downloader-beat،
#   downloader-directlink (فقط با لینک مستقیم)، همه زیر downloader.target
# دستور مدیریت «nightnote» (status/logs/update/restart/config/uninstall)
RUN_MODE=systemd; has_systemd || RUN_MODE=supervise
if [ "$DRY_RUN" = "1" ]; then info "[dry-run] /usr/local/bin/nightnote + /etc/nightnote.conf (RUN_MODE=$RUN_MODE)"
else
    install -m 755 "$INSTALL_DIR/deploy/nightnote" /usr/local/bin/nightnote
    printf 'INSTALL_DIR=%q\nDATA_DIR=%q\nBOT_API_DIR=%q\nSERVICE_USER=%q\nBOT_API_UNIT=%q\nRUN_MODE=%q\n' \
        "$INSTALL_DIR" "$DATA_DIR" "$BOT_API_DIR" "$SERVICE_USER" "$BOT_API_UNIT" "$RUN_MODE" > /etc/nightnote.conf
    ok "دستور nightnote نصب شد (nightnote status | logs | update | restart | config | uninstall)."
fi

echo ""
warn "اگه همین بات (همین توکن) روی Hostless یا سرور دیگه‌ای روشنه، همین الان خاموشش کن —"
warn "تلگرام اجازه نمی‌ده دو جا همزمان با یه توکن پیام بگیرن (خطای Conflict)."

step "۱۲) سرویس‌ها (systemd)"
if ! has_systemd && [ "$DRY_RUN" != "1" ]; then
    # کانتینر/proot/WSL بدون systemd: ناظر خود nightnote (حلقه‌ی ری‌استارت run.py) + @reboot با cron
    warn "systemd در دسترس نیست — اجرا با ناظر nightnote (ری‌استارت خودکار بعد از کرش)."
    if [ -d /etc/cron.d ]; then
        printf '@reboot root /usr/local/bin/nightnote start >/dev/null 2>&1\n' > /etc/cron.d/nightnote
        command -v cron >/dev/null 2>&1 || command -v crond >/dev/null 2>&1 || warn "cron نصب نیست — بعد از ری‌بوت دستی: nightnote start"
    fi
    BOT_LOG="$INSTALL_DIR/logs/run_bot.log"
    LOG_BEFORE="$(wc -l < "$BOT_LOG" 2>/dev/null || echo 0)"
    /usr/local/bin/nightnote stop >/dev/null 2>&1 || true
    /usr/local/bin/nightnote start
    WANTS=""
else
if [ "$WORKERS" = "auto" ]; then
    NCPU="$(nproc 2>/dev/null || echo 1)"; MEM_MB="$(awk '/MemTotal/{printf "%d", $2/1024}' /proc/meminfo 2>/dev/null || echo 1024)"
    WORKERS=$(( NCPU / 2 )); [ $(( MEM_MB / 1500 )) -lt "$WORKERS" ] && WORKERS=$(( MEM_MB / 1500 ))
    [ "$WORKERS" -lt 1 ] && WORKERS=1; [ "$WORKERS" -gt 4 ] && WORKERS=4
fi
info "ورکرهای دانلود: $WORKERS"
AFTER_UNITS="network-online.target redis-server.service"
[ "$USE_LOCAL" = "1" ] && [ "$BOT_API_METHOD" != "docker" ] && AFTER_UNITS="$AFTER_UNITS $BOT_API_UNIT.service"
[ "$BOT_API_METHOD" = "docker" ] && AFTER_UNITS="$AFTER_UNITS docker.service"
unit_body() {  # unit_body "توضیح" "ExecStart" logname
    cat <<UNIT
[Unit]
Description=$1
After=$AFTER_UNITS
Wants=network-online.target redis-server.service
PartOf=downloader.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
Environment=HOME=$DATA_DIR
Environment=PYTHONUNBUFFERED=1
Environment=PATH=$VENV/bin:/usr/local/bin:/usr/bin:/bin
# همه‌ی .env تو محیط پروسه (کد خیلی جاها os.environ می‌خونه: VAULT_*، YTDLP_JS_RUNTIMES، CPU_GOV_ENABLED، ...)
EnvironmentFile=-$INSTALL_DIR/.env
ExecStart=$2
StandardOutput=append:$INSTALL_DIR/logs/run_$3.log
StandardError=inherit
Restart=always
RestartSec=5
# کد 78 = تلگرام توکن رو رد کرد (پیام فارسی تو لاگ) — ری‌استارت بی‌فایده‌ست
RestartPreventExitStatus=78
TimeoutStopSec=30
KillMode=control-group
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=$INSTALL_DIR $DATA_DIR $BOT_API_DIR

[Install]
WantedBy=downloader.target
UNIT
}
CELERY="$VENV/bin/python -m celery -A worker.celery_app"
declare -A UNITS
UNITS[downloader-bot]="$(unit_body "NightDownloaderBot - Telegram bot" "$VENV/bin/python -m bot.main" bot)"
UNITS[downloader-worker@]="$(unit_body "NightDownloaderBot - download worker %i" "$CELERY worker --loglevel=info -Q download,upload,default --pool=solo -n worker%i@%H" worker-%i)"
UNITS[downloader-beat]="$(unit_body "NightDownloaderBot - Celery beat (periodic jobs)" "$CELERY beat --loglevel=info --schedule=$DATA_DIR/celerybeat-schedule" beat)"
WANTS="downloader-bot.service downloader-beat.service"
for i in $(seq 1 "$WORKERS"); do WANTS="$WANTS downloader-worker@$i.service"; done
if [ "$DIRECT_LINK_ON" = "1" ]; then
    UNITS[downloader-directlink]="$(unit_body "NightDownloaderBot - direct-link file server" "$VENV/bin/python -m webserver.direct_link_server" directlink)"
    WANTS="$WANTS downloader-directlink.service"
fi
TARGET_CONTENT="[Unit]
Description=NightDownloaderBot (bot + download workers + beat)
Wants=$WANTS
After=network-online.target

[Install]
WantedBy=multi-user.target
"
LOGROTATE_CONTENT="$INSTALL_DIR/logs/*.log {
    daily
    rotate 7
    maxsize 50M
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
    su $SERVICE_USER $SERVICE_USER
}
"
# آپدیت هفتگی yt-dlp (سایت‌ها مدام عوض می‌شن) + ری‌استارت ورکرها
YTU_SERVICE="[Unit]
Description=NightDownloaderBot - weekly yt-dlp update

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'runuser -u $SERVICE_USER -- $VENV/bin/pip install -q --disable-pip-version-check -U yt-dlp && systemctl try-restart \"downloader-worker@*\" downloader-bot'
"
YTU_TIMER="[Unit]
Description=NightDownloaderBot - weekly yt-dlp update

[Timer]
OnCalendar=weekly
RandomizedDelaySec=6h
Persistent=true

[Install]
WantedBy=timers.target
"
if [ "$DRY_RUN" = "1" ]; then
    for u in "${!UNITS[@]}"; do info "[dry-run] /etc/systemd/system/$u.service"; done
    info "[dry-run] /etc/systemd/system/downloader.target (Wants: $WANTS)"
    info "[dry-run] /etc/logrotate.d/downloader-bot"; printf '%s' "$LOGROTATE_CONTENT" | sed 's/^/     /'
    printf '%s\n' "${UNITS[downloader-bot]}" | sed 's/^/     /'
else
    # نسخه‌ی قدیمی: یه واحد downloader-bot که run.py (همه‌چیز) رو اجرا می‌کرد + واحد جدای لینک مستقیم
    systemctl disable --now downloader-bot-directlink >/dev/null 2>&1 || true
    systemctl stop downloader-bot >/dev/null 2>&1 || true
    systemctl disable downloader-bot >/dev/null 2>&1 || true
    for u in "${!UNITS[@]}"; do printf '%s\n' "${UNITS[$u]}" > "/etc/systemd/system/$u.service"; done
    [ "$DIRECT_LINK_ON" = "1" ] || { systemctl disable --now downloader-directlink >/dev/null 2>&1 || true; rm -f /etc/systemd/system/downloader-directlink.service; }
    printf '%s' "$TARGET_CONTENT" > /etc/systemd/system/downloader.target
    printf '%s' "$YTU_SERVICE" > /etc/systemd/system/downloader-ytdlp-update.service
    printf '%s' "$YTU_TIMER" > /etc/systemd/system/downloader-ytdlp-update.timer
    if mkdir -p /etc/logrotate.d; then printf '%s' "$LOGROTATE_CONTENT" > /etc/logrotate.d/downloader-bot; fi
    chown "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/logs"
    systemctl daemon-reload
    # ورکرهای اضافه‌ی قبلی (اگه تعداد کم شده)
    for u in $(systemctl list-units --all --plain --no-legend 'downloader-worker@*' 2>/dev/null | awk '{print $1}'); do
        n="${u#downloader-worker@}"; n="${n%.service}"
        if [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -gt "$WORKERS" ]; then systemctl disable --now "$u" >/dev/null 2>&1 || true; fi
    done
    systemctl enable downloader.target downloader-ytdlp-update.timer >/dev/null 2>&1 || true
    # shellcheck disable=SC2086
    systemctl enable $WANTS >/dev/null 2>&1 || true
    systemctl start downloader-ytdlp-update.timer >/dev/null 2>&1 || true
    BOT_LOG="$INSTALL_DIR/logs/run_bot.log"
    LOG_BEFORE="$(wc -l < "$BOT_LOG" 2>/dev/null || echo 0)"
    # shellcheck disable=SC2086
    systemctl restart $WANTS
    systemctl start downloader.target || true
fi
ok "سرویس‌ها فعال و روی بوت خودکار (downloader.target)."
fi

if [ "$DIRECT_LINK_ON" = "1" ] && command -v ufw >/dev/null 2>&1 && grep -q "Status: active" <<<"$(ufw status 2>/dev/null || true)"; then
    run ufw allow "$DIRECT_LINK_PORT/tcp" >/dev/null && ok "پورت $DIRECT_LINK_PORT در ufw باز شد."
fi

# ---------------------------------------------------------------- ۱۳) چک سلامت
step "۱۳) چک سلامت"
HEALTH_OK=1
TOKEN_BAD=0
bot_alive() {
    if [ "$RUN_MODE" = "systemd" ]; then systemctl is-active --quiet downloader-bot
    else pgrep -f "python -m bot.main" >/dev/null 2>&1; fi
}
if [ "$DRY_RUN" != "1" ]; then
    # تنظیمات حیاتی حالت normal (باگ‌های واقعی VPS: Upstash به‌جای Redis محلی، گاورنر CPU روشن، بدون Node)
    if [ "$(envget REDIS_URL)" = "$LOCAL_REDIS" ] && redis-cli -u "$LOCAL_REDIS" ping >/dev/null 2>&1; then ok "Redis محلی ($LOCAL_REDIS) برای Celery."
    else HEALTH_OK=0; fail "REDIS_URL محلی نیست یا Redis جواب نمی‌ده: $(envget REDIS_URL | sed -E 's#//[^@]*@#//***@#')"; fi
    if [ "$(envget CPU_GOV_ENABLED)" = "0" ]; then ok "گاورنر CPU خاموش (CPU_GOV_ENABLED=0)."
    else HEALTH_OK=0; fail "CPU_GOV_ENABLED=0 نیست."; fi
    JS_BIN="$(envget YTDLP_JS_RUNTIMES)"; JS_BIN="${JS_BIN#*:}"
    if [ -n "$JS_BIN" ] && JS_V="$(as_svc "$JS_BIN" --version 2>/dev/null)"; then ok "رانتایم JS برای yt-dlp: $JS_BIN $JS_V"
    else HEALTH_OK=0; warn "رانتایم JS (Node) برای کاربر سرویس اجرا نمی‌شه — یوتیوب محدوده."; fi
    info "منتظر بالا اومدن بات (تا ۹۰ ثانیه) ..."
    POLLING=0
    for i in $(seq 1 45); do
        NEW_LOG="$(tail -n "+$((LOG_BEFORE + 1))" "$BOT_LOG" 2>/dev/null || true)"
        if grep -q "polling" <<<"$NEW_LOG"; then POLLING=1; break; fi
        if [ -f "$DATA_DIR/.token_invalid" ] || grep -q "توکن بات رو قبول نکرد" <<<"$NEW_LOG"; then TOKEN_BAD=1; break; fi
        [ "$i" -gt 3 ] && ! bot_alive && break
        sleep 2
    done
    if [ "$RUN_MODE" = "systemd" ]; then
        for u in $WANTS; do
            if systemctl is-active --quiet "$u"; then ok "$u در حال اجراست."
            elif [ "$u" = "downloader-bot.service" ] && [ "$TOKEN_BAD" = "1" ]; then :
            else HEALTH_OK=0; fail "$u اجرا نمی‌شه."; tail -n 15 "$INSTALL_DIR/logs/run_$(echo "${u%.service}" | sed -e 's/^downloader-//' -e 's/@/-/').log" 2>/dev/null | sed 's/^/     /' || true; fi
        done
    else
        if /usr/local/bin/nightnote status >/dev/null 2>&1 && [ -s "$DATA_DIR/nightnote-supervisor.pid" ]; then ok "ناظر nightnote در حال اجراست (بدون systemd)."
        else HEALTH_OK=0; fail "ناظر nightnote بالا نیست."; fi
    fi
    if [ "$TOKEN_BAD" = "1" ]; then
        HEALTH_OK=0
        fail "تلگرام توکن بات رو قبول نکرد (401) — بات خاموش موند (بدون حلقه‌ی ری‌استارت)."
        echo "     توکن درست رو از @BotFather بگیر و بزن:  sudo nightnote config"
    elif [ "$POLLING" = "1" ]; then ok "بات به تلگرام وصل شد (polling)."
    else HEALTH_OK=0; warn "هنوز نشانه‌ی polling تو لاگ بات نیست (شاید هنوز داره بالا میاد — nightnote status):"; tail -n "+$((LOG_BEFORE + 1))" "$BOT_LOG" 2>/dev/null | tail -n 15 | sed 's/^/     /' || true; fi
    if [ "$POLLING" = "1" ]; then
        sleep 5
        if grep -q "TelegramConflictError\|terminated by other getUpdates" <<<"$(tail -n "+$((LOG_BEFORE + 1))" "$BOT_LOG" 2>/dev/null || true)"; then
            HEALTH_OK=0
            warn "Conflict: یه نسخه‌ی دیگه از همین بات (مثلاً Hostless) هنوز روشنه — اونو خاموش کن، این یکی خودش ادامه می‌ده."
        fi
    fi
    if [ "$USE_LOCAL" = "1" ] && [ "$TOKEN_BAD" != "1" ] && [ "$RUN_MODE" = "systemd" ]; then
        if as_svc bash -c "cd '$INSTALL_DIR' && '$VENV/bin/python' -m utils.local_bot_api check-local" >/dev/null 2>&1; then ok "Local Bot API بات رو می‌شناسه."
        else HEALTH_OK=0; warn "getMe روی سرور محلی ناموفق بود."; fi
    fi
    if [ "$DIRECT_LINK_ON" = "1" ]; then
        if curl -fsS -m 5 "http://127.0.0.1:${DIRECT_LINK_PORT}/healthz" >/dev/null 2>&1; then ok "وب‌سرور لینک مستقیم جواب می‌ده."
        else HEALTH_OK=0; warn "وب‌سرور لینک مستقیم روی پورت $DIRECT_LINK_PORT جواب نداد."; fi
    fi
fi

# ---------------------------------------------------------------- خلاصه
echo ""
echo "=============================================="
if [ "$HEALTH_OK" = "1" ]; then echo " ✅ نصب کامل شد!"; else echo " ⚠️  نصب تموم شد ولی بعضی چک‌ها رد شدن (بالا رو ببین)"; fi
echo "=============================================="
[ -n "$BOT_TG_USERNAME" ] && [ "$BOT_TG_USERNAME" != "unverified" ] && echo "🤖 بات: https://t.me/$BOT_TG_USERNAME — بهش /start بده"
echo "📍 مسیر نصب:     $INSTALL_DIR"
echo "🔒 تنظیمات:      $ENV_FILE"
echo "📦 آپلود:        $([ "$USE_LOCAL" = "1" ] && echo "تا ۲ گیگ (Local Bot API)" || echo "تا ۵۰ مگ (سرور ابری)")"
[ "$DIRECT_LINK_ON" = "1" ] && [ -n "$DIRECT_LINK_PUBLIC_URL" ] && echo "🔗 لینک مستقیم:  $DIRECT_LINK_PUBLIC_URL"
echo ""
echo "دستورهای مفید:"
echo "  nightnote status          # وضعیت همه‌ی سرویس‌ها + آخرین خطا"
echo "  nightnote logs            # لاگ زنده‌ی بات (worker | beat | api | all)"
echo "  sudo nightnote restart    # ری‌استارت (بعد از تغییر .env)"
echo "  sudo nightnote update     # آپدیت به آخرین نسخه (یا همون دستور نصب رو دوباره بزن)"
echo "  sudo nightnote config     # عوض‌کردن توکن/ادمین/انبار/کانال"
echo "  sudo nightnote uninstall  # حذف (--purge = پاک‌کردن کامل)"
echo "  کوکی یوتیوب/اینستاگرام: تو تلگرام /admin ← 🍪 و فایل cookies.txt رو بفرست."
[ "$DRY_RUN" = "1" ] && echo "" && echo "(dry-run بود — .env نمونه: $ENV_FILE)"
if [ "$TOKEN_BAD" = "1" ]; then exit 3; fi
exit 0
}
