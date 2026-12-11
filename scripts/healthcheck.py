"""
healthcheck کانتینرهای docker-compose (بدون وابستگی اضافه - فقط stdlib).

  python scripts/healthcheck.py bot     → getMe روی Bot API (محلی یا ابری)
  python scripts/healthcheck.py process celery
                                        → پروسه‌ای با این کلمه تو cmdline زنده‌ست؟
  python scripts/healthcheck.py http http://127.0.0.1:8000/healthz

ورکر با pool=solo وسط یه دانلود طولانی به «celery inspect ping» جواب نمی‌ده؛
برای همین برای worker/beat فقط زنده‌بودن پروسه چک می‌شه نه ping.
خروجی ۰ = سالم، ۱ = ناسالم.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request


def check_http(url: str, timeout: float = 8.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def bot_api_getme_url(env: dict) -> str | None:
    token = env.get("BOT_TOKEN", "")
    if not token:
        return None
    use_local = env.get("USE_LOCAL_BOT_API_SERVER", "true").strip().lower() not in ("0", "false", "no", "off")
    base = env.get("LOCAL_BOT_API_URL", "http://localhost:8081") if use_local else "https://api.telegram.org"
    return f"{base.rstrip('/')}/bot{token}/getMe"


def check_bot(env: dict) -> bool:
    url = bot_api_getme_url(env)
    if not url:
        return False
    try:
        with urllib.request.urlopen(url, timeout=8) as resp:
            return bool(json.loads(resp.read().decode()).get("ok"))
    except Exception:
        return False


def process_alive(word: str, proc_dir: str = "/proc") -> bool:
    me = str(os.getpid())
    try:
        pids = [p for p in os.listdir(proc_dir) if p.isdigit() and p != me]
    except OSError:
        return False
    needle = word.encode()
    for pid in pids:
        try:
            with open(os.path.join(proc_dir, pid, "cmdline"), "rb") as fh:
                cmdline = fh.read()
        except OSError:
            continue
        if needle in cmdline and b"healthcheck.py" not in cmdline:
            return True
    return False


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        return 1
    mode = argv[1]
    if mode == "bot":
        return 0 if check_bot(dict(os.environ)) else 1
    if mode == "process" and len(argv) > 2:
        return 0 if process_alive(argv[2]) else 1
    if mode == "http" and len(argv) > 2:
        return 0 if check_http(argv[2]) else 1
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
