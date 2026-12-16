"""
لفافه‌ی yt-dlp برای بات‌چکِ یوتیوب روی IP دیتاسنتر.

یوتیوب روی IPهای دیتاسنتری (Hetzner/GCP/...) گاهی بی‌دلیل «Sign in to confirm
you're not a bot» می‌ده؛ کدوم ویدیو و کدوم کلاینت، شانسیه. این لفافه همون
آرگومان‌ها رو به yt-dlp می‌ده و فقط وقتی هدف یوتیوب بود (youtube.com/youtu.be/
ytsearch) و خطا دقیقاً بات‌چک بود، دوباره امتحان می‌کنه:
  ۱) همون دستور، مستقیم
  ۲) player_clientهای دیگه (tv, android_vr, mweb, web_safari)، مستقیم
  ۳) از پشت YT_FALLBACK_PROXY (مثلاً WARP کلادفلر روی 127.0.0.1:40000) با همون کلاینت‌ها
stdout مستقیم به caller می‌ره (پیشرفت دانلود / --dump-json دست‌نخورده)؛ stderr خط‌به‌خط
عبور داده می‌شه و فقط برای تشخیص خطا خونده می‌شه. کد خروج = آخرین تلاش.
اگه پروسه‌ی لفافه کشته بشه، yt-dlp بچه هم می‌میره (PR_SET_PDEATHSIG).

خاموش کردن: YTDLP_WRAP=0 (تو utils/ytdlp_bin.py).
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys

_BOT_MARKERS = ("sign in to confirm you", "confirm you're not a bot", "confirm you’re not a bot")
_YT_HINTS = ("youtube.com", "youtu.be", "ytsearch", "youtube-nocookie.com")
_CLIENTS = "youtube:player_client=tv,android_vr,mweb,web_safari"


_BOOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ytdlp_boot.py")


def base_cmd() -> list[str]:
    # ytdlp_boot = خود yt-dlp + کش player پیش‌پردازش‌شده‌ی EJS (RAM حل چالش JS: ~۲۲۰ → ~۵۶ مگ)
    if os.path.exists(_BOOT):
        return [sys.executable, _BOOT]
    return ["yt-dlp"] if shutil.which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]


def runtime_args(args: list[str]) -> list[str]:
    """--js-runtimes از YTDLP_JS_RUNTIMES (utils/js_runtime) اگه caller خودش نداده."""
    rt = (os.environ.get("YTDLP_JS_RUNTIMES") or "").strip()
    if not rt or any(a.startswith("--js-runtimes") for a in args):
        return []
    out = ["--js-runtimes", rt]
    try:
        import importlib.util

        if importlib.util.find_spec("yt_dlp_ejs") is None and not any(
            a.startswith("--remote-components") for a in args
        ):
            out += ["--remote-components", "ejs:github"]
    except Exception:
        pass
    return out


def child_env() -> dict:
    """NODE_OPTIONS با سقف heap بر اساس RAM آزاد کانتینر (حالت کم‌حافظه): اگه حل چالش JS
    جا نشه، خود Node با «heap out of memory» خطا می‌ده نه این‌که کل کانتینر OOM بشه."""
    env = dict(os.environ)
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from utils import lowmem

        heap = lowmem.node_heap_mb()
    except Exception:
        heap = None
    finally:
        try:
            sys.path.pop(0)
        except Exception:
            pass
    if heap:
        opts = env.get("NODE_OPTIONS", "")
        if "--max-old-space-size" not in opts:
            env["NODE_OPTIONS"] = (opts + f" --max-old-space-size={heap} --max-semi-space-size=1").strip()
    return env


def is_youtube_target(args: list[str]) -> bool:
    return any(any(h in a for h in _YT_HINTS) for a in args if not a.startswith("-"))


def is_bot_check(stderr_text: str) -> bool:
    low = (stderr_text or "").lower()
    if "confirm your age" in low:
        return False
    return any(m in low for m in _BOT_MARKERS)


def variants(args: list[str], proxy: str | None) -> list[list[str]]:
    """آرگومان‌های اضافه‌ی هر تلاش (اولی همیشه خالیه = دستور اصلی)."""
    out: list[list[str]] = [[]]
    if not is_youtube_target(args):
        return out
    has_client = any("player_client" in a for a in args)
    has_proxy = "--proxy" in args
    # اول از پشت WARP (IP دیگه = شانس بیشتر از عوض کردن کلاینت روی همون IP سوخته)
    if proxy and not has_proxy:
        out.append(["--proxy", proxy])
    if not has_client:
        out.append(["--extractor-args", _CLIENTS])
        if proxy and not has_proxy:
            out.append(["--proxy", proxy, "--extractor-args", _CLIENTS])
    return out


def _pdeathsig():
    try:
        import ctypes

        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG
    except Exception:
        pass


def run(args: list[str]) -> int:
    proxy = (os.environ.get("YT_FALLBACK_PROXY") or "").strip() or None
    tries = variants(args, proxy)
    rt_extra = runtime_args(args) if is_youtube_target(args) else []
    env = child_env() if rt_extra else None
    rc = 1
    child: dict = {}

    def _fwd(signum, _frame):
        p = child.get("p")
        if p and p.poll() is None:
            try:
                p.send_signal(signum)
            except Exception:
                pass

    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(s, _fwd)
        except Exception:
            pass

    for i, extra in enumerate(tries):
        # آرگومان‌های اضافه قبل از آرگومان‌های اصلی؛ yt-dlp ترتیب گزینه‌ها رو مهم نمی‌دونه
        # ولی برای --extractor-args تکراری آخری برنده‌ست، پس آرگومان اصلی caller ارجحه
        cmd = base_cmd() + rt_extra + extra + args
        p = subprocess.Popen(cmd, stdout=None, stderr=subprocess.PIPE, preexec_fn=_pdeathsig, env=env)
        child["p"] = p
        tail: list[str] = []
        assert p.stderr is not None
        for raw in p.stderr:
            try:
                sys.stderr.buffer.write(raw)
                sys.stderr.flush()
            except Exception:
                pass
            tail.append(raw.decode("utf-8", "replace"))
            if len(tail) > 60:
                del tail[:-60]
        rc = p.wait()
        if rc == 0 or i == len(tries) - 1 or not is_bot_check("".join(tail)):
            return rc
        try:
            nxt = " ".join(tries[i + 1])
            via = "WARP" if "--proxy" in nxt else "direct"
            sys.stderr.write(f"[ytdlp-wrap] youtube bot-check; retry {i + 2}/{len(tries)} via {via}"
                             f"{' + other clients' if 'player_client' in nxt else ''}\n")
            sys.stderr.flush()
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
