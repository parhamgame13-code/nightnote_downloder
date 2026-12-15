"""
فیلتر SSRF مشترک بین بات و ورکر — فقط stdlib، بدون هیچ وابستگی.

قبلاً این منطق فقط تو bot/main.py بود (`_is_url_safe_to_fetch`) و فقط اسکیم و
host رو چک می‌کرد. سه حفره داشت که همه این‌جا بسته شدن:

۱. فرم‌های عددیِ IP که `ipaddress.ip_address` پارس‌شون نمی‌کنه ولی httpx/مرورگرها
   resolve می‌کنن — مثل «2130706433» (اعشاری = 127.0.0.1)، «0x7f000001» (هگز)
   و «0177.0.0.1» (اکتال نقطه‌دار). قبلاً این‌ها به‌عنوان «دامنه» رد می‌شدن و
   درخواست به loopback می‌رفت.
۲. آدرس‌های IPv6 با آدرس IPv4 نگاشت‌شده (::ffff:127.0.0.1) که is_loopback
   خودِ IPv6 برای‌شون False می‌ده.
۳. چکِ فقط-رشته‌ایِ host بدون DNS: حالا به‌صورت پیش‌فرض host واقعاً resolve
   می‌شه (تو ترد جدا، چون getaddrinfo بلاکینگه) و اگه *هرکدوم* از IPهای
   نتیجه خصوصی/لوکال باشه، URL رد می‌شه — این هم DNS rebinding رو در لحظه‌ی
   ورودی می‌گیره. (TOCTOU بین این چک و fetch نهایی رو کامل نمی‌بنده، ولی
   حملات رایج رو پوشش می‌ده؛ برای دانلود فایل، هر hop ریدایرکت هم دوباره
   چک می‌شه.)
"""
import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlparse


class UnsafeUrlError(ValueError):
    """URL به آدرس داخلی/خصوصی اشاره می‌کنه یا از دامنه‌ی مجاز بیرونه (SSRF)."""


def normalize_host(host: str) -> str:
    """نرمال‌سازی host برای مقایسه‌ی دامنه: lowercase + حذف نقطه‌ی انتهایی.

    نقطه‌ی انتهایی (pornhub.com. / youtube.com.) از نظر DNS همون دامنه‌ست،
    ولی مقایسه‌ی رشته‌ای خام رو دور می‌زد - هم گیت بزرگسال هم تشخیص سایت.
    """
    return (host or "").strip().lower().rstrip(".")


def parse_host(url: str) -> str:
    """hostname نرمال‌شده‌ی URL (بدون scheme هم قبول می‌کنه)؛ نامعتبر = ''."""
    text = (url or "").strip()
    if not text:
        return ""
    try:
        parsed = urlparse(text if "://" in text else "https://" + text)
        return normalize_host(parsed.hostname or "")
    except ValueError:
        return ""


def host_matches_domain(host: str, domain: str) -> bool:
    """host دقیقاً خودِ domain باشه یا زیردامنه‌ی واقعی‌ش.

    برخلاف چک substring، fakeyoutube.com و youtube.com.evil.example
    هیچ‌کدوم youtube.com حساب نمی‌شن.
    """
    host = normalize_host(host)
    domain = normalize_host(domain)
    return bool(host and domain) and (host == domain or host.endswith("." + domain))


def url_host_matches(url: str, *domains: str) -> bool:
    host = parse_host(url)
    return any(host_matches_domain(host, d) for d in domains)


def _ip_is_dangerous(ip: "ipaddress._BaseAddress") -> bool:
    """آیا این IP خصوصی/لوکال/رزروشه؟ (آدرس IPv4 نگاشت‌شده در IPv6 هم باز می‌شه)"""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # is_global=False همه‌ی بازه‌های غیرعمومی رو می‌گیره که is_private
    # پوشش نمی‌ده - مهم‌ترینش 100.64.0.0/10 (CGNAT / شبکه‌ی داخلی بعضی
    # دیتاسنترها) و 192.0.0.0/24؛ چک‌های قبلی هم برای خوانایی نگه داشته شدن.
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def host_is_dangerous(host: str) -> bool:
    """چک رشته‌ایِ host بدون DNS — سریع و بدون I/O."""
    host = normalize_host(host)
    if not host:
        return True

    # hostnameهای شناخته‌شده‌ی خطرناک
    if host in ("localhost", "metadata.google.internal"):
        return True

    # هاست تک‌برچسبی (بدون نقطه) دامنه‌ی عمومی نیست؛ یا اسم اینترانته یا
    # رشته‌ی بی‌معنی - هر دو رد می‌شن (IPv6 کولن داره و از این چک رد می‌شه).
    if "." not in host and ":" not in host:
        return True

    try:
        return _ip_is_dangerous(ipaddress.ip_address(host))
    except ValueError:
        pass

    # فرم‌های عددی غیراستاندارد که ip_address پارس‌شون نمی‌کنه ولی شبکه
    # resolve‌شون می‌کنه: اعشاری خالص (2130706433)، هگز با 0x (0x7f000001)
    # و فرم نقطه‌دارِ همه-عددی مثل اکتال (0177.0.0.1) یا کوتاه (127.1).
    stripped = host.replace(".", "")
    if not stripped:
        return True
    if stripped.isdigit():
        return True
    if stripped.startswith("0x") and all(c in "0123456789abcdef" for c in stripped[2:]):
        return True
    return False


def _proxy_configured() -> bool:
    return any(
        os.environ.get(k)
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )


def _checked_host(url: str) -> str:
    """host نرمال‌شده اگه اسکیم http/https و چک رشته‌ای سالم باشه، وگرنه ''."""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    host = normalize_host(parsed.hostname or "")
    if host_is_dangerous(host):
        return ""
    return host


def _resolved_ips_are_public(infos) -> bool:
    if not infos:
        return False
    for info in infos:
        addr = (info[4] or ("",))[0]
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            return False
        if _ip_is_dangerous(ip):
            return False
    return True


async def url_is_safe_to_fetch(url: str, resolve_dns: bool = True) -> bool:
    """
    آیا fetch کردن این URL توسط بات/ورکر امنه؟

    - اسکیم فقط http/https
    - host نه مستقیماً IP خصوصی باشه، نه فرم عددی غیراستاندارد، نه localhost
    - اگه resolve_dns (پیش‌فرض): host واقعاً resolve می‌شه و اگه *یکی* از
      IPهای نتیجه خصوصی/لوکال بود، رد می‌شه (جلوی DNS rebinding در لحظه‌ی
      ورودی و hostnameهایی که به IP داخلی اشاره می‌کنن).

    resolve چک رشته‌ای رو شامل می‌شه (خیلی سریع‌تره)؛ خطای resolve هم یعنی
    رد شدن (دامنه‌ی ناموجود نباید به دانلود برسه).

    استثنا: وقتی پروکسی محیطی ست شده، اتصال از پروکسی می‌ره و DNS محلی یا
    اصلاً جواب نمی‌ده یا جوابش ربطی به مقصد واقعی نداره؛ اون‌وقت فقط چک
    رشته‌ای (IP خصوصیِ مستقیم/localhost) اعمال می‌شه تا دانلود سالم نشکنه.
    """
    host = _checked_host(url)
    if not host:
        return False
    if resolve_dns and not _proxy_configured():
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
        except Exception:
            return False
        return _resolved_ips_are_public(infos)
    return True


def url_is_safe_to_fetch_sync(url: str, resolve_dns: bool = True) -> bool:
    """نسخه‌ی sync همون چک بالا - برای مسیرهای blocking مثل curl_cffi
    (اسپاتیفای) که خودشون تو executor اجرا می‌شن."""
    host = _checked_host(url)
    if not host:
        return False
    if resolve_dns and not _proxy_configured():
        try:
            infos = socket.getaddrinfo(host, None)
        except Exception:
            return False
        return _resolved_ips_are_public(infos)
    return True


def safe_request_hooks(
    *,
    sensitive_headers: tuple = (),
    sensitive_domains: tuple = (),
    allowed_domains: tuple = (),
    resolve_dns: bool = True,
) -> dict:
    """event_hooks برای httpx.AsyncClient: قبل از *هر* درخواست - از جمله هر
    hop ریدایرکت، چون httpx برای هر hop دوباره hook رو صدا می‌زنه - مقصد رو
    با url_is_safe_to_fetch چک می‌کنه و اگه داخلی/خصوصی بود UnsafeUrlError
    می‌ندازه تا درخواست اصلاً ارسال نشه. قبلاً follow_redirects=True یعنی
    یه لینک عمومی می‌تونست به 127.0.0.1/متادیتای ابری ریدایرکت بشه (SSRF).

    - sensitive_headers فقط به sensitive_domains فرستاده می‌شن؛ روی ریدایرکت
      به هاست دیگه حذف می‌شن (مثلاً کوکی/X-CSRFToken اینستاگرام نباید به
      هاست غریبه برسه - httpx خودش فقط Authorization رو حذف می‌کنه).
    - allowed_domains اگه داده بشه، مقصد بیرون از اون دامنه‌ها کلاً رد می‌شه
      (برای لاگین اینستاگرام که بدنه‌ی POST پسورد داره و ریدایرکت 307/308
      بدنه رو به هاست جدید می‌بره).
    """
    sensitive = tuple(h.lower() for h in sensitive_headers)

    async def _hook(request) -> None:
        url = str(request.url)
        host = parse_host(url)
        if allowed_domains and not any(host_matches_domain(host, d) for d in allowed_domains):
            raise UnsafeUrlError(f"مقصد خارج از دامنه‌های مجاز است: {host}")
        if not await url_is_safe_to_fetch(url, resolve_dns=resolve_dns):
            raise UnsafeUrlError(f"مقصد داخلی/خصوصی است و درخواست رد شد: {host}")
        if sensitive and not any(host_matches_domain(host, d) for d in sensitive_domains):
            for name in sensitive:
                if name in request.headers:
                    del request.headers[name]

    return {"request": [_hook]}
