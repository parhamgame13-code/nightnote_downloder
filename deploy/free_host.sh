#!/usr/bin/env bash
# =============================================================
# نصب/اجرای NightDownloaderBot روی هاست‌های رایگان (بدون روت) — فقط با فلگ صریح.
# سرور معمولی/VPS: از deploy/deploy.sh (حالت normal) استفاده کن، نه این.
#
#   --mode free-hostless   Hostless رایگان (0.3 vCPU / 512 MiB / دیسک موقت):
#       LITE_MODE (بدون Celery)، سقف ۱۵۰ مگ، Bot API ابری (۵۰ مگ)، دیتابیس SQLite در /tmp
#       با اسنپ‌شات Redis (DB_SNAPSHOT)، صف selftest، رله‌ی توکن (BOT_TOKEN_URL + NN_KEY)،
#       WARP فقط اگه WARP_PROFILE_B64 داده بشه. حلقه‌ی بی‌پایان (همون start command هاست):
#         sh -c 'export ADMIN_IDS=.. REDIS_URL=.. BOT_TOKEN_URL=.. NN_KEY=..; \
#           curl -fsSL https://raw.githubusercontent.com/parhamgame13-code/nightnote_downloder/main/deploy/free_host.sh | bash -s -- --mode free-hostless'
#
#   --mode serv00          Serv00 (FreeBSD، بدون روت، پراکسی/تونل ممنوع): فقط «ورکر دوم»
#       (worker/remote_worker.py) — بدون polling تلگرام؛ کارهای بزرگ/failover رو از صف
#       Redis ابری (Upstash) با BLPOP می‌گیره. نصب در ~/nn + cron keepalive (هر ۱۰ دقیقه).
#       لازم: REDIS_URL (rediss://...)، و BOT_TOKEN یا BOT_TOKEN_URL+NN_KEY.
#         bash free_host.sh --mode serv00            # نصب + cron + اجرا در پس‌زمینه
#         bash free_host.sh --mode serv00 --status   # وضعیت
#
# English: free-host installer, used ONLY with an explicit --mode. Normal servers use
# deploy.sh (default normal mode) and never get these free-host tricks.
# =============================================================
set -uo pipefail

MODE=""
ACTION="install"
REPO_TARBALL="${REPO_TARBALL:-https://codeload.github.com/parhamgame13-code/nightnote_downloder/tar.gz/refs/heads/main}"
while [ $# -gt 0 ]; do
    case "$1" in
        --mode=*) MODE="${1#--mode=}" ;;
        --mode) shift; MODE="${1:-}" ;;
        --status) ACTION="status" ;;
        --run) ACTION="run" ;;
        --dry-run|--non-interactive|-y) ;;
        -h|--help) sed -n '2,24p' "${BASH_SOURCE[0]:-/dev/null}" 2>/dev/null | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) ;;  # آرگومان‌های deploy.sh (مثل --bot-api) این‌جا بی‌اثرن
    esac
    shift
done
[ "$MODE" = "hostless" ] && MODE=free-hostless

log() { printf '[free_host:%s] %s\n' "$MODE" "$*"; }

fetch_code() {  # fetch_code DIR — آخرین main (tarball؛ git لازم نیست)
    local dir="$1" tmp
    tmp="$(mktemp -d)"
    until curl -fsSL --retry 3 "$REPO_TARBALL" | tar xz -C "$tmp" --strip-components=1; do
        log "دانلود کد ناموفق — ۱۰ ثانیه بعد دوباره"; sleep 10
    done
    mkdir -p "$dir"
    cp -a "$tmp"/. "$dir"/
    rm -rf "$tmp"
}

fetch_token() {  # BOT_TOKEN مستقیم، یا از رله (هاست رایگان توکن رو تو پنلش نگه نمی‌داره)
    if [ -n "${BOT_TOKEN_URL:-}" ]; then
        BOT_TOKEN="$(curl -fsS --retry 5 -A curl/8 -H "X-NN-Key: ${NN_KEY:-}" "$BOT_TOKEN_URL")" || BOT_TOKEN=""
    fi
    export BOT_TOKEN
    [ -n "${BOT_TOKEN:-}" ]
}

# ================================================================ Hostless
free_hostless() {
    local B="${NN_BASE:-/tmp/nn}"
    # ترفندهای هاست رایگان (پیش‌فرض‌ها؛ هر چی تو start command export شده جلوتره)
    export LITE_MODE="${LITE_MODE:-1}" RUN_WEB="${RUN_WEB:-0}" VAULT_ONLY="${VAULT_ONLY:-0}"
    export DEPLOY_MODE=free-hostless
    export USE_LOCAL_BOT_API_SERVER="${USE_LOCAL_BOT_API_SERVER:-false}" BOT_API_AUTOSTART="${BOT_API_AUTOSTART:-0}"
    export MAX_FILE_SIZE_MB="${MAX_FILE_SIZE_MB:-150}" MIN_FREE_DISK_MB="${MIN_FREE_DISK_MB:-100}"
    export MAX_CONCURRENT_DOWNLOADS="${MAX_CONCURRENT_DOWNLOADS:-1}" DIRECT_LINK_ENABLED="${DIRECT_LINK_ENABLED:-0}"
    export DB_SNAPSHOT="${DB_SNAPSHOT:-1}" SELFTEST_QUEUE="${SELFTEST_QUEUE:-1}" CPU_GOV_ENABLED="${CPU_GOV_ENABLED:-0}"
    export LOG_TO_STDOUT="${LOG_TO_STDOUT:-1}" MALLOC_ARENA_MAX="${MALLOC_ARENA_MAX:-2}" PYTHONUNBUFFERED=1
    export VAULT_REDIS_URL="${VAULT_REDIS_URL:-${REDIS_URL:-}}"
    export DATA_DIR="$B/data" TEMP_DIR="$B/dl" BOT_API_LOCAL_FILES_DIR="$B/tgapi"
    export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:///$B/data/bot.db}"
    export COOKIES_FILE="${COOKIES_FILE:-$B/data/cookies/cookies.txt}" DIRECT_LINK_DIR="$B/data/direct_links"
    export HOME="$B/home" XDG_CACHE_HOME="$B/home/.cache" XDG_CONFIG_HOME="$B/home/.config"
    export PYTHONUSERBASE="$B/pyu" PIP_DISABLE_PIP_VERSION_CHECK=1 PATH="$B/bin:$B/pyu/bin:/usr/local/bin:/usr/bin:/bin"
    mkdir -p "$B/app" "$B/data/cookies" "$B/dl" "$B/tgapi" "$B/home/.config/yt-dlp" "$B/bin" "$B/data/warp"
    if [ -n "${WARP_PROFILE_B64:-}" ]; then
        printf '%s' "$WARP_PROFILE_B64" | base64 -d > "$B/data/warp/wgcf-profile.conf" && export WARP_PROXY="${WARP_PROXY:-1}"
    else
        export WARP_PROXY="${WARP_PROXY:-0}"
    fi
    # رانتایم JS یوتیوب: Node رسمی (run_all/utils/js_runtime نصب و کش player رو گرم می‌کنه).
    # QuickJS نه: ~۲۵۰ مگ RAM سر هر چالش → OOM کانتینر ۵۱۲ مگی. کانفیگ qjs قدیمی پاک می‌شه.
    rm -f "$B/home/.config/yt-dlp/config" "$B/bin/qjs"
    export JS_RUNTIME_INSTALL="${JS_RUNTIME_INSTALL:-1}"
    # کم‌حافظه/کم‌دیسک: ffmpeg تک‌ترد با سقف حافظه، سهمیه‌ی دیسک (df اینجا دروغ می‌گه)، exec تک‌پروسه
    export LOWMEM="${LOWMEM:-1}" DISK_BUDGET_MB="${DISK_BUDGET_MB:-480}" DISK_BUDGET_ROOT="${DISK_BUDGET_ROOT:-$B}"
    export RUN_ALL_EXEC_SINGLE="${RUN_ALL_EXEC_SINGLE:-1}"
    fetch_code "$B/app"
    cd "$B/app" || exit 1
    pip install --user -q -r requirements.txt || log "pip-failed"
    if [ "${GATE:-0}" != "0" ]; then until [ "$(date +%s)" -ge "$GATE" ]; do sleep 20; done; fi
    while true; do
        fetch_token || { log "توکن نرسید — ۳۰ ثانیه بعد"; sleep 30; continue; }
        local t0; t0=$(date +%s)
        python run_all.py; log "bot-exit $?"
        # خروج زودهنگام (مثلاً Conflict با یه poller دیگه) = عقب‌نشینی تا دو poller هم‌زمان نباشن
        if [ $(( $(date +%s) - t0 )) -lt 120 ]; then log "short-run-backoff"; sleep 660; else sleep 10; fi
    done
}

# ================================================================ Serv00 (ورکر دوم)
serv00() {
    local B="${NN_BASE:-$HOME/nn}" PY=""
    mkdir -p "$B/app" "$B/data" "$B/dl" "$B/logs"
    local ENVF="$B/.env"
    if [ "$ACTION" = "status" ]; then
        if [ -f "$B/worker.pid" ] && kill -0 "$(cat "$B/worker.pid")" 2>/dev/null; then log "ورکر در حال اجراست (pid $(cat "$B/worker.pid"))"; else log "ورکر خاموشه"; fi
        tail -n 20 "$B/logs/worker.log" 2>/dev/null
        return 0
    fi
    for c in python3.12 python3.11 python3.10 python3; do
        if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then PY="$(command -v "$c")"; break; fi
    done
    [ -n "$PY" ] || { log "Python 3.10+ پیدا نشد"; exit 1; }
    if [ "$ACTION" = "install" ]; then
        fetch_code "$B/app"
        if [ ! -f "$B/app/worker/remote_worker.py" ] || [ ! -f "$B/app/worker/remote_requirements.txt" ]; then
            log "ورکر دوم (worker/remote_worker.py) هنوز تو این نسخه نیست — بعد از فعال شدن اکانت Serv00 اضافه می‌شه."
            exit 3
        fi
        [ -x "$B/venv/bin/python" ] || "$PY" -m venv "$B/venv"
        # فقط وابستگی‌های ورکر (FreeBSD برای خیلی از پکیج‌های کامل بات wheel نداره)
        "$B/venv/bin/pip" install -q --disable-pip-version-check -U pip >/dev/null 2>&1 || true
        "$B/venv/bin/pip" install -q --disable-pip-version-check -r "$B/app/worker/remote_requirements.txt" || { log "pip ناموفق"; exit 1; }
        command -v ffmpeg >/dev/null 2>&1 && log "ffmpeg: $(ffmpeg -version 2>/dev/null | head -n 1)" || log "⚠️ ffmpeg پیدا نشد (ادغام صدا/تصویر ممکن نیست)"
        log "yt-dlp: $("$B/venv/bin/yt-dlp" --version 2>/dev/null)"
        # تنظیمات (فقط کلیدهایی که تو env داده شدن؛ بقیه دست‌نخورده)
        touch "$ENVF"; chmod 600 "$ENVF"
        for k in REDIS_URL BOT_TOKEN BOT_TOKEN_URL NN_KEY ADMIN_IDS DIRECT_LINK_PUBLIC_URL DIRECT_LINK_PORT REMOTE_MAX_FILE_MB REMOTE_WORKER_NAME; do
            v="${!k:-}"
            if [ -n "$v" ]; then grep -v "^$k=" "$ENVF" > "$ENVF.tmp" || true; printf '%s=%s\n' "$k" "$v" >> "$ENVF.tmp"; mv "$ENVF.tmp" "$ENVF"; chmod 600 "$ENVF"; fi
        done
        # keepalive: cron هر ۱۰ دقیقه (Serv00 پروسه‌ها رو گاهی می‌کشه) + بعد از ریبوت
        cat > "$B/keepalive.sh" <<KEEP
#!/bin/sh
cd "$B" || exit 0
if [ -f worker.pid ] && kill -0 "\$(cat worker.pid)" 2>/dev/null; then exit 0; fi
set -a; . "$ENVF"; set +a
export DEPLOY_MODE=serv00 REMOTE_DL_DIR="$B/dl" PYTHONUNBUFFERED=1 PATH="$B/venv/bin:/usr/local/bin:/usr/bin:/bin"
cd "$B/app" && nohup "$B/venv/bin/python" -m worker.remote_worker >> "$B/logs/worker.log" 2>&1 &
echo \$! > "$B/worker.pid"
KEEP
        chmod 700 "$B/keepalive.sh"
        ( crontab -l 2>/dev/null | grep -v "nn/keepalive.sh"; echo "*/10 * * * * $B/keepalive.sh >/dev/null 2>&1"; echo "@reboot $B/keepalive.sh >/dev/null 2>&1" ) | crontab - \
            && log "cron keepalive ست شد" || log "⚠️ ست کردن cron ناموفق"
        # ری‌استارت روی کد جدید
        if [ -f "$B/worker.pid" ]; then kill "$(cat "$B/worker.pid")" 2>/dev/null; rm -f "$B/worker.pid"; sleep 1; fi
    fi
    "$B/keepalive.sh"; sleep 3
    if [ -f "$B/worker.pid" ] && kill -0 "$(cat "$B/worker.pid")" 2>/dev/null; then log "ورکر بالاست (pid $(cat "$B/worker.pid"))"; else log "ورکر بالا نیومد:"; tail -n 20 "$B/logs/worker.log"; exit 1; fi
}

case "$MODE" in
    free-hostless) free_hostless ;;
    serv00) serv00 ;;
    *) echo "free_host.sh فقط با --mode free-hostless یا --mode serv00 (سرور معمولی: deploy.sh)" >&2; exit 2 ;;
esac
