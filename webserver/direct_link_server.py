"""
یه سرور aiohttp سبک و مستقل که فایل‌های زیر DIRECT_LINK_DIR رو با لینک
دانلود مستقیم (بدون نیاز به تلگرام) سرو می‌کنه.

پروسه‌ی جدا از خودِ بات/ورکره - چون هیچ ربطی به Telegram API نداره و نباید
با ترافیک دانلود کاربرها روی همون پورت/پروسه‌ی بات تداخل کنه.

اجرا:
    python -m webserver.direct_link_server

یا با systemd (فایل نمونه: downloader-bot-directlink.service) که خودکار
بالا میاد و اگه کرش کرد ری‌استارت می‌شه.

پشتِ سر یه ریورس‌پراکسی (nginx/caddy) با TLS بذارینش تا هم https داشته
باشین هم بشه چند تا دامنه/سرویس رو پشت یه IP سرو کرد؛ این سرور خودش فقط
HTTP ساده حرف می‌زنه.
"""
import mimetypes
import re
from pathlib import Path

from aiohttp import web
from loguru import logger

from bot.config import settings
from utils.filename import content_disposition
from utils.logger import mask_token

routes = web.RouteTableDef()


async def _link_expired(token: str) -> bool:
    """True اگه انقضای دیتابیس این توکن گذشته (مثل سرو وب که 410 می‌ده).

    قبلاً این سرور فقط وجود فایل رو چک می‌کرد؛ لینک منقضی‌شده‌ای که
    پاک‌سازیش عقب افتاده بود از این مسیر همچنان سرو می‌شد. خطای دیتابیس
    یا نبودن رکورد یعنی «منقضی نیست» (وجود فایل ملاکه) تا قطعی دیتابیس
    دانلودهای معتبر رو نشکنه."""
    from datetime import datetime

    try:
        from db.crud import DownloadJobCRUD
        from db.session import async_session_maker

        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
        return bool(job and job.direct_link_expires_at and job.direct_link_expires_at < datetime.utcnow())
    except Exception as e:
        logger.warning(f"چک انقضای لینک {mask_token(token)} ناموفق بود: {e}")
        return False

# aiohttp به‌صورت پیش‌فرض mp4/mkv رو نمی‌شناسه و بدون content-type درست
# می‌فرسته که پخش/دانلود مستقیم تو بعضی مرورگرها یا دانلود منیجرها رو خراب می‌کنه
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/mp4", ".m4a")


async def _is_adult_token(token: str) -> bool:
    try:
        from db.session import async_session_maker
        from db.crud import DownloadJobCRUD
        from utils.adult_sites import is_adult_url

        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
        return bool(job and is_adult_url(job.url))
    except Exception:
        return False


_PREVIEW_UA = ("telegrambot", "twitterbot", "facebookexternalhit", "whatsapp", "slackbot", "discordbot", "preview", "bot/")


# پوشش بایت‌های فرستاده‌شده برای هر لینک ۱۸+ (پشتیبانی از Range: پلیر/دانلودمنیجر اندروید
# فایل رو تیکه‌تیکه می‌گیرن؛ فایل فقط وقتی پاک می‌شه که همه‌ی بایت‌ها حداقل یه بار رفته باشن)
_COVER: dict = {}
_ACTIVE: dict = {}


def _merge(iv):
    iv = sorted(iv)
    out = []
    for a, b in iv:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _parse_range(h: str, size: int):
    m = re.match(r"\s*bytes=(\d*)-(\d*)\s*$", h or "")
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    if m.group(1) == "":
        n = int(m.group(2))
        if n == 0:
            return "bad"
        return max(0, size - n), size - 1
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) else size - 1
    b = min(b, size - 1)
    if a >= size or a > b:
        return "bad"
    return a, b


async def _consume(token: str, file_path: Path):
    from utils.adult_privacy import consume_one_shot
    try:
        g, _ = consume_one_shot(file_path)
        g.close()
    except Exception:
        pass
    try:
        from db.session import async_session_maker
        from db.crud import DownloadJobCRUD

        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
            if job:
                await DownloadJobCRUD.clear_direct_link(session, job.id)
    except Exception as e:
        logger.warning(f"پاک‌کردن رکورد لینک یک‌بار مصرف {mask_token(token)} ناموفق بود: {e}")
    _COVER.pop(token, None)
    _ACTIVE.pop(token, None)


async def _serve_one_shot(request: web.Request, token: str, file_path: Path, filename: str):
    """۱۸+: فایل فقط بعد از اینکه همه‌ی بایت‌هاش (حتی تیکه‌تیکه با Range) فرستاده شد و
    هیچ کانکشن دیگه‌ای باز نبود از دیسک پاک می‌شه. HEAD و پیش‌نمایش لینک مصرفش نمی‌کنن؛
    اگه کامل دانلود نشه، پاک‌سازی زمان‌دار (TTL) پاکش می‌کنه."""
    ua = (request.headers.get("User-Agent") or "").lower()
    size = file_path.stat().st_size
    base = {
        "Content-Disposition": content_disposition("attachment", filename),
        "Content-Type": mimetypes.guess_type(filename)[0] or "application/octet-stream",
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    rng = _parse_range(request.headers.get("Range", ""), size)
    if rng == "bad":
        return web.Response(status=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
    if rng:
        a, b = rng
        status = 206
        headers = dict(base, **{"Content-Range": f"bytes {a}-{b}/{size}", "Content-Length": str(b - a + 1)})
    else:
        a, b = 0, size - 1
        status = 200
        headers = dict(base, **{"Content-Length": str(size)})
    if request.method == "HEAD" or any(x in ua for x in _PREVIEW_UA):
        return web.Response(status=status, headers=headers)
    _ACTIVE[token] = _ACTIVE.get(token, 0) + 1
    sent = 0
    f = open(file_path, "rb")
    resp = web.StreamResponse(status=status, headers=headers)
    try:
        await resp.prepare(request)
        f.seek(a)
        left = b - a + 1
        while left > 0:
            chunk = f.read(min(1024 * 1024, left))
            if not chunk:
                break
            await resp.write(chunk)
            sent += len(chunk)
            left -= len(chunk)
        await resp.write_eof()
    except (ConnectionResetError, ConnectionError, OSError):
        pass
    finally:
        f.close()
        _ACTIVE[token] = max(0, _ACTIVE.get(token, 1) - 1)
        if sent:
            _COVER[token] = _merge(_COVER.get(token, []) + [[a, a + sent]])
        cov = _COVER.get(token, [])
        full = bool(cov) and cov[0][0] == 0 and cov[0][1] >= size
        if full and _ACTIVE.get(token, 0) == 0:
            await _consume(token, file_path)
        elif not full:
            done = sum(y - x for x, y in cov)
            logger.info(f"لینک ۱۸+ {mask_token(token)}: تا الان {done}/{size} بایت رفته؛ فایل تا انقضا می‌مونه")
    return resp


@routes.get("/dl/{token}/{filename}")
async def handle_download(request: web.Request) -> web.StreamResponse:
    token = request.match_info["token"]
    filename = request.match_info["filename"]

    # جلوگیری از path traversal (../../etc/passwd و مشابه) - چه تو token چه تو filename
    # توکن با «.» شروع نمی‌شه (پوشه‌های داخلی مثل کش وب‌اپ «.webcache» نباید سرو بشن)
    if (
        not token or token.startswith(".") or "/" in token or "\\" in token or ".." in token
        or not filename or "/" in filename or "\\" in filename or ".." in filename
    ):
        raise web.HTTPBadRequest(text="درخواست نامعتبر")

    base_dir = Path(settings.DIRECT_LINK_DIR).resolve()
    file_path = (base_dir / token / filename).resolve()

    try:
        file_path.relative_to(base_dir)
    except ValueError:
        raise web.HTTPForbidden(text="دسترسی غیرمجاز")

    if not file_path.is_file():
        raise web.HTTPNotFound(text="این لینک منقضی شده یا وجود نداره.")

    if await _link_expired(token):
        raise web.HTTPGone(text="این لینک منقضی شده است.")

    # ۱۸+: لینک یک‌بار مصرف - با اولین درخواست فایل از دیسک پاک می‌شه
    if await _is_adult_token(token):
        return await _serve_one_shot(request, token, file_path, filename)

    # ثبت بازدید - فقط برای درخواست‌های «شروع دانلود» (بدون Range یا Range از بایت
    # ۰)، نه برای هر تیکه‌ی جداگونه‌ی یه دانلود چندتکه (IDM و مدیرهای دانلود مشابه
    # هرکدوم چند کانکشن با Range مختلف باز می‌کنن که قبلاً هرکدوم جدا شمرده می‌شد
    # و عدد آمار رو چند برابر واقعی نشون می‌داد؛ پلیرها و پیش‌نمایش لینک هم اغلب
    # با یه Range جزئی یا HEAD می‌زنن که نباید «بازدید» حساب بشه)
    range_header = request.headers.get("Range", "")
    is_fresh_request = not range_header or range_header.strip().startswith("bytes=0-")
    if is_fresh_request:
        try:
            from db.session import async_session_maker
            from db.crud import DownloadJobCRUD

            async with async_session_maker() as session:
                await DownloadJobCRUD.increment_direct_link_hit(session, token)
        except Exception as e:
            logger.warning(f"افزایش شمارنده‌ی بازدید لینک {mask_token(token)} ناموفق بود: {e}")

    # FileResponse خودش Range request (دانلود قطعه‌قطعه/رزومه) رو هندل می‌کنه
    resp = web.FileResponse(file_path)
    resp.headers["Content-Disposition"] = content_disposition("attachment", filename)
    return resp


@routes.get("/healthz")
async def healthz(request: web.Request) -> web.Response:
    return web.Response(text="ok")


def create_app() -> web.Application:
    Path(settings.DIRECT_LINK_DIR).mkdir(parents=True, exist_ok=True)
    app = web.Application(client_max_size=0)  # آپلود نداریم، فقط دانلود؛ سقف سایز درخواست مهم نیست
    app.add_routes(routes)
    return app


def main():
    logger.info(
        f"سرور لینک مستقیم روی پورت {settings.DIRECT_LINK_PORT} بالا میاد "
        f"(پوشه: {settings.DIRECT_LINK_DIR})"
    )
    web.run_app(create_app(), port=settings.DIRECT_LINK_PORT)


if __name__ == "__main__":
    main()
