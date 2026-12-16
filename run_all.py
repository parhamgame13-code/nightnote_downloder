"""
اجرای همه‌چیز با یک دستور: وب + بات تلگرام + ورکر Celery + beat.

این اسکریپت نسخه‌ی «همه‌کاره»ی run.py هست و اون رو خراب نمی‌کنه:
- وب (webapp.server) روی $PORT (پیش‌فرض 8000) — برای Render/Railway/Fly.io
  و هر PaaSای که یه پورت HTTP انتظار داره.
- بات تلگرام (bot.main) با polling — فقط وقتی BOT_TOKEN ست باشه.
- ورکر Celery + beat — برای دانلودهای بات (وب رانرِ خودش رو داره و به
  Celery نیاز نداره، ولی بات بدون ورکر کار نمی‌کنه).
- اگه REDIS_URL به localhost اشاره کنه و redis-server نصب باشه ولی چیزی
  روش جواب نده، یه redis-server توکار (embedded) هم بالا میاد تا دپلویِ
  تک‌کانتینری (Render و مشابه) بدون Redis جدا هم کار کنه.

فلگ‌ها (env):
    RUN_WEB=1      وب (پیش‌فرض روشن)
    RUN_BOT=1      بات (پیش‌فرض روشن، ولی بدون BOT_TOKEN خودکار رد می‌شه)
    RUN_WORKER=1   ورکر Celery (پیش‌فرض روشن)
    RUN_BEAT=1     بیت Celery (پیش‌فرض روشن)
    RUN_REDIS=1    ردیس توکار (پیش‌فرض روشن، فقط وقتی لازم باشه بالا میاد)

مثال‌ها:
    python run_all.py                                   # همه‌چیز
    RUN_BOT=0 RUN_WORKER=0 RUN_BEAT=0 python run_all.py # فقط وب (سرویس web تو compose)
    PORT=8000 python run_all.py                         # وب روی پورت مشخص

توجه: وب‌سرور جدا‌ی لینک مستقیم (webserver/direct_link_server.py) فقط
وقتی بالا میاد که DIRECT_LINK_ENABLED فعال باشه و وب‌اپ خاموش باشه
(RUN_WEB=0)؛ وقتی وب‌اپ روشنه خودش مسیر /dl/ رو روی پورت وب سرو می‌کنه
و سرور جدا لازم نیست. روی هاستی مثل Smol که فقط بات ران می‌شه و پورت
۸۰۹۰ جداگانه منتشر شده، همین سرور جدا لینک‌ها رو سرو می‌کنه.

مثل run.py، خروجی هر پردازش تو logs/run_<name>.log می‌ره و اگه هر کدوم
(مخصوصاً وب) بمیره، بقیه هم بسته می‌شن تا orchestrator (Render/Docker)
ری‌استارت کنه. SIGINT/SIGTERM هم تمیز هندل می‌شه (برای کانتینرها مهمه).
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent


def _flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _direct_link_enabled() -> bool:
    """DIRECT_LINK_ENABLED از env؛ اگه نبود از .env (Settings)."""
    if "DIRECT_LINK_ENABLED" in os.environ:
        return _flag("DIRECT_LINK_ENABLED", False)
    try:
        from bot.config import settings

        return bool(settings.DIRECT_LINK_ENABLED)
    except Exception:
        return False


def _redis_target() -> tuple[str, int]:
    """هاست/پورت Redis از روی REDIS_URL (پیش‌فرض localhost:6379)."""
    raw = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    try:
        parsed = urlparse(raw)
        host = parsed.hostname or "localhost"
        port = parsed.port or 6379
    except Exception:
        host, port = "localhost", 6379
    return host, port


def _tcp_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _needs_embedded_redis() -> bool:
    """ردیس توکار فقط وقتی لازمه که REDIS_URL لوکال باشه و چیزی روش نباشه."""
    if _flag("LITE_MODE", False):
        return False
    if not _flag("RUN_REDIS", True):
        return False
    if not _flag("RUN_WORKER", True) and not _flag("RUN_BEAT", True):
        return False  # فقط وب لازم نیست به Redis وصل بشه
    if not shutil.which("redis-server"):
        return False
    host, port = _redis_target()
    if host not in ("localhost", "127.0.0.1", "::1"):
        return False
    return not _tcp_reachable(host, port)



def _writable_logs_dir():
    """پوشه‌ی لاگ قابل‌نوشتن؛ روی فایل‌سیستم read-only (Hostless) None یعنی stdout."""
    if _flag("LOG_TO_STDOUT", False):
        return None
    # فقط پوشه‌ی خود پروژه: روی هاستی که اون read-only ـه (Hostless) لاگ تو /tmp کسی نمی‌بینه،
    # پس مستقیم stdout تا تو پنل لاگ‌های هاست دیده بشه
    for d in (ROOT / "logs",):
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write_probe"
            probe.write_text("ok")
            probe.unlink()
            return d
        except OSError:
            continue
    print("[run_all] هیچ پوشه‌ی لاگ قابل‌نوشتنی نیست؛ لاگ‌ها به stdout می‌رن.", flush=True)
    return None

def _build_process_list() -> list[tuple[str, list[str]]]:
    processes: list[tuple[str, list[str]]] = []

    if _needs_embedded_redis():
        _host, port = _redis_target()
        print(f"[run_all] ردیس لوکال در دسترس نیست؛ redis-server توکار روی پورت {port} بالا میاد.")
        processes.append((
            "redis",
            ["redis-server", "--port", str(port), "--save", "", "--appendonly", "no",
             "--protected-mode", "no", "--daemonize", "no"],
        ))

    if _flag("VAULT_ONLY", False):
        # سرور پشتیبان: فقط صف NightNote Vault (بدون وب/polling/Celery)
        print("[run_all] VAULT_ONLY: فقط صف انبار بالا میاد.")
        return [("vault", [sys.executable, str(ROOT / "vault_worker.py")])]

    if _flag("RUN_WEB", True):
        processes.append(("web", [sys.executable, "-m", "webapp.server"]))
    elif _direct_link_enabled():
        # وب‌اپ خاموشه ولی لینک مستقیم فعاله: سرور جدا روی DIRECT_LINK_PORT
        # (پیش‌فرض ۸۰۹۰) مسیر /dl/ رو سرو می‌کنه.
        processes.append((
            "directlink",
            [sys.executable, "-m", "webserver.direct_link_server"],
        ))

    if _flag("RUN_BOT", True):
        bot_token = os.environ.get("BOT_TOKEN", "")
        # BOT_TOKEN ممکنه فقط تو .env باشه، نه env پروسه؛ از Settings هم بخون
        if not bot_token:
            try:
                from bot.config import settings

                bot_token = settings.BOT_TOKEN or ""
            except Exception:
                bot_token = ""
        if bot_token:
            processes.append(("bot", [sys.executable, "-m", "bot.main"]))
        else:
            print("[run_all] BOT_TOKEN ست نشده؛ بات تلگرام رد شد (فقط وب/ورکر بالا میاد).")

    celery_worker_cmd = [
        sys.executable, "-m", "celery", "-A", "worker.celery_app", "worker",
        "--loglevel=info", "-Q", "download,upload,default",
        # pool=solo: مثل run.py — prefork با asyncio.create_subprocess_exec
        # (اجرای yt-dlp) روی SIGCHLD رقابت می‌کنه و WorkerLostError می‌ده.
        "--pool=solo",
    ]
    lite = _flag("LITE_MODE", False)
    if lite:
        print("[run_all] LITE_MODE: ورکر/بیت Celery بالا نمیان؛ تسک‌ها داخل پروسه‌ی بات اجرا می‌شن.")
    if _flag("RUN_WORKER", True) and not lite:
        processes.append(("worker", celery_worker_cmd))
    if _flag("RUN_BEAT", True) and not lite:
        processes.append((
            "beat",
            [sys.executable, "-m", "celery", "-A", "worker.celery_app", "beat", "--loglevel=info"],
        ))
    return processes


def main() -> int:
    procs: list[tuple[str, subprocess.Popen, Path]] = []
    gov = None
    log_files = []
    stop_requested = {"flag": False}

    def _on_signal(signum, _frame):
        print(f"\n[run_all] سیگنال {signum} دریافت شد — در حال بستن همه‌ی پردازش‌ها...")
        stop_requested["flag"] = True

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        from utils.migrate_push import run as _migrate_run

        _migrate_run()
    except Exception:
        pass

    # Local Bot API Server (آپلود تا ۲ گیگ): اگه روی LOCAL_BOT_API_URL چیزی نیست،
    # خودکار دانلود/اجرا می‌شه؛ اگه نشد، env به ابری (۵۰ مگ) برمی‌گرده - هیچ‌وقت کرش نه
    try:
        from utils.bot_api_server import ensure_for_launcher

        print(f"[run_all] Local Bot API: {ensure_for_launcher(ROOT)}", flush=True)
    except Exception as e:
        print(f"[run_all] چک Local Bot API ناموفق: {type(e).__name__}", flush=True)

    # مسیر جایگزین یوتیوب (بات‌چک روی IP دیتاسنتر): SOCKS5 محلی روی Cloudflare WARP (WARP_PROXY=1)
    try:
        from utils.warp_proxy import ensure as _warp_ensure

        _warp = _warp_ensure(os.environ.get("DATA_DIR"))
        if _warp and not os.environ.get("YT_FALLBACK_PROXY"):
            os.environ["YT_FALLBACK_PROXY"] = _warp
        print(f"[run_all] WARP: {_warp or 'off'}", flush=True)
    except Exception as e:
        print(f"[run_all] WARP ناموفق: {type(e).__name__}", flush=True)

    # حالت کم‌حافظه (هاست رایگان ۵۱۲ مگ): ffmpeg لفافه‌دار (تک‌ترد + سقف حافظه) اول PATH
    try:
        from utils import lowmem as _lowmem

        _shim = _lowmem.install_ffmpeg_shim(Path(os.environ.get("DATA_DIR") or "/tmp") / "lowmem-bin")
        if _shim:
            os.environ["PATH"] = _shim + os.pathsep + os.environ.get("PATH", "")
        _lim = _lowmem.memory_limit_bytes()
        print(f"[run_all] lowmem={_lowmem.is_low_memory()} limit={(_lim >> 20) if _lim else '-'}MB "
              f"ffmpeg-shim={'on' if _shim else 'off'}", flush=True)
    except Exception as e:
        print(f"[run_all] lowmem ناموفق: {type(e).__name__}: {e}", flush=True)

    # رانتایم JS برای yt-dlp (چالش n/sig یوتیوب): deno/node/bun موجود، یا نصب Node
    # (JS_RUNTIME_INSTALL=1) + گرم کردن کش player تا اولین دانلود سبک باشه
    try:
        from utils import js_runtime as _jsr

        print(f"[run_all] JS runtime: {_jsr.ensure_for_launcher(os.environ.get('DATA_DIR'))}", flush=True)
    except Exception as e:
        print(f"[run_all] JS runtime ناموفق: {type(e).__name__}: {e}", flush=True)

    run_logs_dir = _writable_logs_dir()
    processes = _build_process_list()
    # تک پروسه (LITE_MODE روی هاست رایگان) و بدون فایل لاگ/گاورنر: به‌جای نگه‌داشتن یه پروسه‌ی
    # ناظر (~۴۰ مگ RAM) مستقیم exec می‌کنیم؛ Local Bot API/WARP مستقل می‌مونن و بار بعد reuse می‌شن
    if (
        len(processes) == 1 and run_logs_dir is None and _flag("RUN_ALL_EXEC_SINGLE", False)
        and not _flag("CPU_GOV_ENABLED", False)
    ):
        name, cmd = processes[0]
        print(f"[run_all] exec {name}: {' '.join(cmd)}", flush=True)
        os.chdir(ROOT)
        os.execv(cmd[0], cmd)
    if not processes:
        print("[run_all] هیچ پردازشی برای اجرا انتخاب نشده (همه‌ی RUN_* خاموشن).")
        return 0

    try:
        for name, cmd in processes:
            print(f"[run_all] در حال اجرای {name}: {' '.join(cmd)}")
            if run_logs_dir is None:
                # فایل‌سیستم read-only (مثلاً Hostless): خروجی مستقیم به stdout کانتینر
                log_path = None
                log_file = None
            else:
                log_path = run_logs_dir / f"run_{name}.log"
                log_file = open(log_path, "a", buffering=1)
                log_files.append(log_file)
                log_file.write(f"\n\n===== شروع اجرا: {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
            procs.append((
                name,
                subprocess.Popen(cmd, cwd=ROOT, stdout=log_file, stderr=subprocess.STDOUT if log_file else None),
                log_path,
            ))

        # گاورنر CPU: ورکر و ffmpeg/yt-dlp رو وقتی میانگین CPU بالا رفت مکث می‌ده
        # تا Wispbyte سرور رایگان رو به‌خاطر CPU خاموش نکنه. بات/وب مکث نمی‌کنن.
        gov = None
        try:
            from utils.cpu_governor import CpuGovernor
            gov = CpuGovernor(
                protect_pids=[p.pid for n, p, _ in procs if n != "worker"],
                heavy_root_pids=[p.pid for n, p, _ in procs if n == "worker"],
            )
            print(f"[run_all] گاورنر CPU: enabled={gov.enabled} target={gov.target} window={gov.window}s"
                  f"{' (' + gov.disabled_reason + ')' if getattr(gov, 'disabled_reason', '') else ''}", flush=True)
        except Exception as e:
            print(f"[run_all] گاورنر CPU لود نشد: {e}", flush=True)

        while not stop_requested["flag"]:
            if gov is not None:
                try:
                    gov.tick()
                except Exception as e:
                    print(f"[run_all] خطای گاورنر: {e}", flush=True)
                    gov.release_all()
                    gov = None
            for name, proc, log_path in procs:
                code = proc.poll()
                if code is not None:
                    print(f"[run_all] پردازش «{name}» با کد {code} متوقف شد. در حال بستن بقیه...")
                    print(f"[run_all] برای دیدن دلیل کرش: tail -n 50 {log_path}")
                    return code
            time.sleep(0.5)
        return 0
    finally:
        try:
            if gov is not None:
                gov.release_all()
        except Exception:
            pass
        for name, proc, _log_path in procs:
            if proc.poll() is None:
                proc.terminate()
        for name, proc, _log_path in procs:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                print(f"[run_all] «{name}» به موقع بسته نشد، به‌زور می‌بندیم (kill)")
                proc.kill()
        for f in log_files:
            f.close()


if __name__ == "__main__":
    sys.exit(main())
