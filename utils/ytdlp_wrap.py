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


def base_cmd() -> list[str]:
    return ["yt-dlp"] if shutil.which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]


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
    if not has_client:
        out.append(["--extractor-args", _CLIENTS])
    if proxy and not has_proxy:
        out.append(["--proxy", proxy])
        if not has_client:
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
        cmd = base_cmd() + extra + args
        p = subprocess.Popen(cmd, stdout=None, stderr=subprocess.PIPE, preexec_fn=_pdeathsig)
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
            sys.stderr.write(f"[ytdlp-wrap] youtube bot-check; retry {i + 2}/{len(tries)}\n")
            sys.stderr.flush()
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
