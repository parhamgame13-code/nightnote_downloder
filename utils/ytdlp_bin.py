"""
مسیر اجرای yt-dlp. رو هاست‌هایی مثل Wispbyte پکیج با pip نصب شده ولی فایل
اجرایی `yt-dlp` تو PATH نیست (stdbuf: No such file or directory)، پس اگه پیدا
نشد از `python -m yt_dlp` استفاده می‌کنیم.

پیش‌فرض: همه‌ی اجراها از لفافه‌ی utils/ytdlp_wrap.py رد می‌شن که فقط برای بات‌چکِ
یوتیوب («Sign in to confirm you're not a bot») با کلاینت‌های دیگه و بعد از پشت
YT_FALLBACK_PROXY دوباره امتحان می‌کنه؛ بقیه‌ی سایت‌ها دقیقاً مثل قبل. YTDLP_WRAP=0 = خاموش.
"""
import os
import shutil
import sys
from pathlib import Path

_BOOT = Path(__file__).resolve().parent / "ytdlp_boot.py"
_DIRECT: list[str] = (
    [sys.executable, str(_BOOT)] if _BOOT.exists()
    else (["yt-dlp"] if shutil.which("yt-dlp") else [sys.executable, "-m", "yt_dlp"])
)
_WRAP = str(Path(__file__).resolve().parent / "ytdlp_wrap.py")

if os.environ.get("YTDLP_WRAP", "1").strip().lower() in ("0", "false", "no", "off"):
    YTDLP_CMD: list[str] = list(_DIRECT)
else:
    YTDLP_CMD = [sys.executable, _WRAP]
