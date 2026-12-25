"""
لاگین خودکار اینستاگرام روی سرور و ساخت cookies.txt (فرمت Netscape).

اگه IG_USERNAME و IG_PASSWORD تو env باشن و فایل کوکی اینستاگرام وجود نداشته
باشه (یا IG_FORCE_LOGIN=1)، موقع استارت بات یه بار لاگین می‌کنه و کوکی‌ها رو
اتمیک ذخیره می‌کنه. پسورد هیچ‌وقت لاگ نمی‌شه.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Optional

import httpx
from loguru import logger

from utils.url_safety import safe_request_hooks

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_APP_ID = "936619743392459"


def _netscape(jar: httpx.Cookies) -> str:
    lines = ["# Netscape HTTP Cookie File", ""]
    far = int(time.time()) + 365 * 86400
    for c in jar.jar:
        if "instagram.com" not in (c.domain or ""):
            continue
        domain = c.domain if c.domain.startswith(".") else "." + c.domain
        expiry = int(c.expires) if c.expires else far
        secure = "TRUE" if c.secure else "FALSE"
        lines.append("\t".join([domain, "TRUE", c.path or "/", secure, str(expiry), c.name, c.value or ""]))
    return "\n".join(lines) + "\n"


def _login_proxies() -> list:
    """مسیرهای خروجی برای لاگین: اول مستقیم، بعد پراکسی‌های جایگزین و WARP محلی.

    IP دیتاسنتر سرور از اینستاگرام 429 می‌گیره و csrftoken نمی‌ده؛ خروجی WARP
    (wireproxy روی 127.0.0.1:40000) همون صفحه رو 200 می‌ده.
    """
    out: list = [None]
    for raw in (os.environ.get("IG_FALLBACK_PROXY", ""), os.environ.get("YT_FALLBACK_PROXY", ""),
                os.environ.get("GEO_PROXY", "")):
        for p in (raw or "").split(","):
            p = p.strip()
            if p and p not in out:
                out.append(p)
    warp = f"socks5://127.0.0.1:{os.environ.get('WARP_PROXY_PORT', '40000') or '40000'}"
    if warp not in out:
        out.append(warp)
    return out


async def _login_attempt(username: str, password: str, proxy) -> tuple:
    """یه تلاش لاگین از یه مسیر خروجی؛ (متن کوکی یا None، پیام)."""
    headers = {"User-Agent": _UA, "Accept-Language": "en-US,en;q=0.9", "X-IG-App-ID": _APP_ID}
    # allowed_domains: بدنه‌ی POST لاگین پسورد داره و ریدایرکت 307/308 اون رو
    # به هاست جدید می‌بره؛ مقصد بیرون از instagram.com کلاً رد می‌شه.
    hooks = safe_request_hooks(allowed_domains=("instagram.com",))
    async with httpx.AsyncClient(headers=headers, follow_redirects=True, event_hooks=hooks,
                                 timeout=30, proxy=proxy) as client:
        r = await client.get("https://www.instagram.com/accounts/login/")
        csrf = client.cookies.get("csrftoken")
        if not csrf:
            m = re.search(r'"csrf_token":"([^"]+)"', r.text)
            csrf = m.group(1) if m else None
        if not csrf:
            await client.get("https://www.instagram.com/api/v1/web/data/shared_data/")
            csrf = client.cookies.get("csrftoken")
        if not csrf:
            return None, "csrftoken نگرفتم (احتمالاً ریت‌لیمیت IP)"
        enc = f"#PWD_INSTAGRAM_BROWSER:0:{int(time.time())}:{password}"
        resp = await client.post(
            "https://www.instagram.com/api/v1/web/accounts/login/ajax/",
            data={"username": username, "enc_password": enc, "queryParams": "{}", "optIntoOneTap": "false"},
            headers={
                "X-CSRFToken": csrf,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://www.instagram.com/accounts/login/",
                "Origin": "https://www.instagram.com",
            },
        )
        try:
            data = resp.json()
        except Exception:
            return None, f"پاسخ غیر JSON (HTTP {resp.status_code})"
        if not data.get("authenticated") or not client.cookies.get("sessionid"):
            reason = data.get("message") or ("checkpoint" if data.get("checkpoint_url") else "") or str(
                {k: data.get(k) for k in ("user", "authenticated", "status", "error_type")}
            )
            return None, f"لاگین ناموفق: {reason}"
        return _netscape(client.cookies), "ok"


async def login_and_save(username: str, password: str, target: str) -> tuple[bool, str]:
    from utils.cookies_file import save_cookies_atomic, validate_netscape_cookies

    last_msg = "لاگین ناموفق"
    for proxy in _login_proxies():
        try:
            text, msg = await _login_attempt(username, password, proxy)
        except Exception as e:
            text, msg = None, f"{type(e).__name__}"
        if text:
            check = validate_netscape_cookies(text.encode())
            if not check.ok:
                return False, check.error
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            save_cookies_atomic(text.encode(), target)
            via = "مستقیم" if proxy is None else "از خروجی جایگزین"
            return True, f"{check.count} کوکی ذخیره شد ({via})"
        last_msg = msg
        # پسورد اشتباه/چک‌پوینت با عوض کردن خروجی درست نمی‌شه؛ فقط ریت‌لیمیت رو دور بزن
        if "csrftoken" not in msg and "429" not in msg and "غیر JSON" not in msg:
            break
    return False, last_msg


async def ensure_instagram_cookies(target: Optional[str]) -> None:
    username = os.environ.get("IG_USERNAME", "").strip()
    password = os.environ.get("IG_PASSWORD", "")
    if not (username and password and target):
        return
    force = os.environ.get("IG_FORCE_LOGIN", "").strip().lower() in ("1", "true", "yes")
    if os.path.isfile(target) and os.path.getsize(target) > 0 and not force:
        logger.info("🍪 کوکی اینستاگرام از قبل هست، لاگین لازم نیست")
        return
    try:
        ok, msg = await login_and_save(username, password, target)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}"
    (logger.info if ok else logger.warning)(f"🍪 لاگین خودکار اینستاگرام ({username}): {msg}")
