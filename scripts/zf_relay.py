"""
zf_relay: تحویل فایل‌های لینک مستقیم (مثلاً قسمت‌های سریال زرفیلم) به تلگرام برای Dash AI.

Dash AI (کلودفلر) یه job می‌فرسته → اینجا با چند اتصال هم‌زمان دانلود می‌شه →
با Bot API لوکال (تا ۲ گیگ) توی کانال Vault آپلود می‌شه → نتیجه (message_id) به
done_url برمی‌گرده و Dash AI از Vault برای کاربر کپی می‌کنه.

فقط روی 127.0.0.1 گوش می‌ده (nginx با /zf/ جلوشه) و هر درخواست باید هدر
X-ZF-Secret درست داشته باشه. فایل بعد از آپلود فوراً پاک می‌شه.
env: ZF_SECRET, BOT_TOKEN, LOCAL_BOT_API_URL (پیش‌فرض http://127.0.0.1:8081),
ZF_DIR (پیش‌فرض /var/lib/zf_relay), ZF_PORT (8095), ZF_CONNS (32), ZF_MAX_MB (1990),
MCU_PARALLEL (2: چند کار پیش‌دانلود هم‌زمان)
کارها تو ZF_DIR/jobs ذخیره می‌شن: بعد از ری‌استارت، کار نیمه‌تموم از اول و تمیز دوباره اجرا می‌شه
و اگه آپلود تموم شده بود فقط نتیجه دوباره فرستاده می‌شه (فایل تکراری تو Vault نمی‌ره).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

import httpx
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from utils.fast_download import fetch_to_file  # noqa: E402
from utils.filename import title_from_url  # noqa: E402

log = logging.getLogger("zf_relay")
SECRET = os.environ.get("ZF_SECRET", "")
TOKEN = os.environ.get("BOT_TOKEN", "")
API = os.environ.get("LOCAL_BOT_API_URL", "http://127.0.0.1:8081").rstrip("/")
DIR = Path(os.environ.get("ZF_DIR", "/var/lib/zf_relay"))
PORT = int(os.environ.get("ZF_PORT", "8095"))
CONNS = int(os.environ.get("ZF_CONNS", "32"))
MAX_BYTES = int(os.environ.get("ZF_MAX_MB", "1990")) * 1024 * 1024
TG_LIMIT = 2000 * 1024 * 1024
# اکانت کاربری (پریمیوم) برای فایل‌های بالای ۲ گیگ - Bot API بیشتر از ۲۰۰۰ مگ آپلود نمی‌کنه
TG_API_ID = int(os.environ.get("TG_API_ID", "0") or 0)
TG_API_HASH = os.environ.get("TG_API_HASH", "")
_HASH_FILE = Path(os.environ.get("TG_SESSION", "/var/lib/zf_relay_user/uploader")).parent / "api_hash"
if not TG_API_HASH and _HASH_FILE.exists():
    TG_API_HASH = _HASH_FILE.read_text().strip()
TG_SESSION = os.environ.get("TG_SESSION", "/var/lib/zf_relay_user/uploader")
TG_LOGIN_KEY = os.environ.get("TG_LOGIN_KEY", "")
# رله‌ی ایران (رانفلر): لینک‌های زرفیلم از IP ایران خیلی سریع‌ترن (تست: 0.7 → 12.6 MB/s)
IR_RELAY = os.environ.get("ZF_IR_RELAY", "").rstrip("/")
IR_KEY = os.environ.get("ZF_IR_KEY", "")
PF_PARALLEL = max(1, int(os.environ.get("MCU_PARALLEL", "2") or 2))
DISK_RESERVE = 5 * 1024 ** 3  # پیش‌دانلود جدید فقط اگه جای خالی >= ۲× حجم + ۵ گیگ
JOBS_DIR = DIR / "jobs"
ALLOWED_HOSTS = tuple(h.strip() for h in os.environ.get("ZF_HOSTS", "indllserver.info,dleserveri.info,abrtech.top,tizcloud.top").split(",") if h.strip())

queue: asyncio.Queue = asyncio.Queue()
# صف جدای پیش‌دانلود (prefetch): کارهای کاربرها همیشه اول؛ پیش‌دانلود فقط از رله‌ی ایران
pqueue: asyncio.Queue = asyncio.Queue()
jobs: dict[str, dict] = {}
order: list[str] = []
speed = {"bps": 2.5e6}  # میانگین متحرک سرعت دانلود


def _ok(req: web.Request) -> bool:
    return bool(SECRET) and hmac.compare_digest(req.headers.get("X-ZF-Secret", ""), SECRET)


def _host_ok(url: str) -> bool:
    from urllib.parse import urlsplit
    h = (urlsplit(url).hostname or "").lower()
    return any(h == a or h.endswith("." + a) for a in ALLOWED_HOSTS)


def _via_ir(url: str) -> tuple[str, dict]:
    """اگه رله‌ی ایران تنظیم شده، آدرس رله + هدر کلید؛ وگرنه همون لینک."""
    from urllib.parse import quote
    if IR_RELAY and IR_KEY:
        return f"{IR_RELAY}/f?u={quote(url, safe='')}", {"X-Relay-Key": IR_KEY}
    return url, {}


def _name_from(url: str) -> str:
    from urllib.parse import unquote, urlsplit
    return unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "video.mp4"


async def _head_size(url: str) -> int:
    # هاست‌های فیلم۲مدیا فقط از ایران جواب میدن؛ حجم رو هم از رله بپرس
    src, extra = _via_ir(url)
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as c:
            r = await c.get(src, headers={"Range": "bytes=0-0", "User-Agent": "Mozilla/5.0", **extra})
            cr = r.headers.get("content-range", "")
            if "/" in cr:
                return int(cr.rsplit("/", 1)[1])
            return int(r.headers.get("content-length") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _eta(job_id: str) -> int:
    ahead = 0
    for j in order:
        jb = jobs.get(j)
        if not jb or jb["state"] in ("done", "failed"):
            continue
        left = jb["size"] - jb.get("got", 0) if jb["size"] else 600e6
        ahead += max(0, left) / speed["bps"] + 20
        if j == job_id:
            break
    return int(ahead)


async def _enqueue(b: dict) -> dict:
    url = str(b.get("url") or "")
    if not url.startswith("https://") or not _host_ok(url):
        return {"ok": False, "error": "host not allowed"}
    size = await _head_size(url)
    if size and size > MAX_BYTES:
        return {"ok": False, "error": "too_large", "size": size}
    jid = str(b.get("job") or uuid.uuid4().hex[:12])
    if jid in jobs:
        return {"ok": True, "job": jid, "dup": True}
    jobs[jid] = {"id": jid, "url": url, "size": size, "state": "queued", "t": time.time(), "b": b,
                 "pf": bool(b.get("prefetch"))}
    _persist(jid, {"b": b, "size": size, "t": jobs[jid]["t"]})
    order.append(jid)
    del order[:-200]
    await (pqueue if b.get("prefetch") else queue).put(jid)
    return {"ok": True, "job": jid, "size": size, "eta": _eta(jid),
            "pos": sum(1 for j in order if jobs.get(j, {}).get("state") in ("queued", "dl", "up"))}


def _persist(jid: str, rec: dict) -> None:
    try:
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = JOBS_DIR / (jid + ".tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False))
        tmp.replace(JOBS_DIR / (jid + ".json"))
    except Exception as e:  # noqa: BLE001
        log.warning("persist %s: %s", jid, e)


def _unpersist(jid: str) -> None:
    (JOBS_DIR / (jid + ".json")).unlink(missing_ok=True)


async def _restore() -> None:
    """بعد از ری‌استارت: پوشه‌های دانلود نیمه‌کاره پاک، کارهای ثبت‌شده دوباره تو صف."""
    DIR.mkdir(parents=True, exist_ok=True)
    for d in DIR.iterdir():
        if d.is_dir() and d.name != "jobs":
            shutil.rmtree(d, ignore_errors=True)
    if not JOBS_DIR.exists():
        return
    for f in sorted(JOBS_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime):
        try:
            rec = json.loads(f.read_text())
        except Exception:  # noqa: BLE001
            f.unlink(missing_ok=True)
            continue
        jid, b = f.stem, rec.get("b") or {}
        if rec.get("payload"):  # آپلود شده بود، فقط خبرش نرسیده بود
            log.info("restore %s: resend result", jid)
            asyncio.create_task(_finish_cb(jid, b, rec["payload"]))
            continue
        if time.time() - rec.get("t", 0) > 6 * 3600:
            f.unlink(missing_ok=True)
            continue
        log.info("restore %s: re-run (%s)", jid, "prefetch" if b.get("prefetch") else "user")
        jobs[jid] = {"id": jid, "url": str(b.get("url") or ""), "size": rec.get("size", 0), "state": "queued",
                     "t": rec.get("t", time.time()), "b": b, "pf": bool(b.get("prefetch"))}
        order.append(jid)
        await (pqueue if b.get("prefetch") else queue).put(jid)


async def _finish_cb(jid: str, b: dict, payload: dict) -> None:
    await _callback(b, payload)
    _unpersist(jid)


async def handle_job(req: web.Request) -> web.Response:
    if not _ok(req):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    return web.json_response(await _enqueue(await req.json()))


# ---------- حالت pull: سرور خودش از Dash AI کار می‌گیره (هیچ دامین/پورت عمومی لازم نیست) ----------
PULL_URL = os.environ.get("ZF_PULL_URL", "")  # مثلاً https://<worker>/zf/pull


async def _login_step(cmd: dict) -> dict:
    c = await _user_client(connect_only=True)
    if c is None:
        return {"state": "error", "msg": "api_id/api_hash تنظیم نشده"}
    from telethon.errors import SessionPasswordNeededError
    step, v = cmd.get("step"), str(cmd.get("v") or "").strip()
    try:
        if step == "phone":
            sent = await c.send_code_request(v)
            _uc.update(phone=v, hash=sent.phone_code_hash)
            return {"state": "code"}
        if step == "code":
            try:
                await c.sign_in(_uc["phone"], v.replace(" ", ""), phone_code_hash=_uc["hash"])
            except SessionPasswordNeededError:
                return {"state": "pass"}
        elif step == "pass":
            await c.sign_in(password=v)
        if await c.is_user_authorized():
            me = await c.get_me()
            await c.get_dialogs(limit=300)
            return {"state": "done", "name": me.first_name or "", "premium": bool(getattr(me, "premium", False))}
        return {"state": "phone"}
    except Exception as e:  # noqa: BLE001
        log.warning("login %s failed: %s", step, type(e).__name__)
        return {"state": {"phone": "phone", "pass": "pass"}.get(step, "code"), "error": type(e).__name__}


async def pull_loop() -> None:
    if not PULL_URL:
        return
    beat = PULL_URL.replace("/zf/pull", "/zf/beat")
    async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=15)) as c:
        while True:
            try:
                st = {"bps": int(speed["bps"]), "queue": queue.qsize(),
                      "active": [{"job": j, "got": jobs[j].get("got", 0), "size": jobs[j].get("size", 0),
                                  "state": jobs[j]["state"]}
                                 for j in order if jobs.get(j, {}).get("state") in ("queued", "dl", "up")]}
                r = await c.post(PULL_URL, json=st, headers={"X-ZF-Secret": SECRET})
                d = r.json() if r.status_code == 200 else {}
                for b in d.get("jobs") or []:
                    res = await _enqueue(b)
                    await c.post(beat, json={"ack": b.get("job"), **res}, headers={"X-ZF-Secret": SECRET})
                if d.get("login"):
                    res = await _login_step(d["login"])
                    await c.post(beat, json={"login": d["login"].get("id"), **res}, headers={"X-ZF-Secret": SECRET})
            except Exception as e:  # noqa: BLE001
                log.warning("pull: %s", type(e).__name__)
                await asyncio.sleep(5)
            await asyncio.sleep(2)



async def handle_status(req: web.Request) -> web.Response:
    if not _ok(req):
        return web.json_response({"ok": False}, status=403)
    jid = req.query.get("job", "")
    if jid:
        j = jobs.get(jid)
        return web.json_response({"ok": bool(j), **({k: j[k] for k in ("state", "size") if k in j} if j else {}),
                                  "got": j.get("got", 0) if j else 0, "eta": _eta(jid) if j else 0})
    return web.json_response({"ok": True, "queue": queue.qsize(), "pqueue": pqueue.qsize(), "bps": int(speed["bps"]),
                              "user_busy": _user_busy(),
                              "active": [j for j in order if jobs.get(j, {}).get("state") in ("dl", "up")],
                              "pf_parallel": PF_PARALLEL,
                              "pf_active": [{"job": j, "got": jobs[j].get("got", 0), "size": jobs[j].get("size", 0),
                                             "state": jobs[j]["state"], "bps": _bps(jobs[j]),
                                             "title": jobs[j]["b"].get("title", "")} for j in order
                                            if jobs.get(j, {}).get("pf") and jobs[j]["state"] in ("queued", "dl", "up")]})


async def _callback(b: dict, payload: dict) -> None:
    url = b.get("done_url")
    if not url:
        return
    for _ in range(4):
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                r = await c.post(url, json=payload, headers={"X-ZF-Secret": SECRET, "User-Agent": "zf-relay/1"})
                if r.status_code < 500:
                    return
        except Exception as e:  # noqa: BLE001
            log.warning("callback failed: %s", e)
        await asyncio.sleep(5)


async def _probe(path: Path) -> dict:
    """مدت/ابعاد ویدیو با ffprobe + یه تامبنیل؛ بدون اینا تلگرام 0:00 و صفحه‌ی سیاه نشون می‌ده."""
    info: dict = {}
    try:
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
            "-of", "json", str(path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 60)
        j = json.loads(out or b"{}")
        st = (j.get("streams") or [{}])[0]
        info = {"duration": int(float((j.get("format") or {}).get("duration") or 0)),
                "width": int(st.get("width") or 0), "height": int(st.get("height") or 0)}
        thumb = path.with_suffix(".thumb.jpg")
        at = max(1, int(info["duration"] * 0.15)) if info["duration"] else 30
        q = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-v", "error", "-ss", str(at), "-i", str(path), "-frames:v", "1",
            "-vf", "scale='min(320,iw)':-2", "-q:v", "4", str(thumb),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(q.wait(), 90)
        if thumb.exists() and thumb.stat().st_size > 0:
            info["thumb"] = thumb
    except Exception as e:  # noqa: BLE001
        log.warning("probe failed: %s", e)
    return info


async def _upload(path: Path, b: dict) -> dict:
    chat = b["chat_id"]
    caption = str(b.get("caption") or "")[:1024]
    name = b.get("file_name") or path.name
    is_mp4 = path.suffix.lower() in (".mp4", ".m4v", ".mov")
    method = "sendVideo" if is_mp4 else "sendDocument"
    field = "video" if is_mp4 else "document"
    data = {"chat_id": str(chat), "caption": caption, "parse_mode": "HTML"}
    meta = await _probe(path) if path.suffix.lower() in (".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm") else {}
    if is_mp4:
        data["supports_streaming"] = "true"
        for k in ("duration", "width", "height"):
            if meta.get(k):
                data[k] = str(meta[k])
    for attempt in range(6):
        async with httpx.AsyncClient(timeout=httpx.Timeout(1800, connect=30)) as c:
            with path.open("rb") as fh:
                files = {field: (name, fh)}
                th = meta.get("thumb")
                tfh = th.open("rb") if th else None
                if tfh:
                    files["thumbnail"] = ("thumb.jpg", tfh, "image/jpeg")
                try:
                    r = await c.post(f"{API}/bot{TOKEN}/{method}", data=data, files=files)
                finally:
                    if tfh:
                        tfh.close()
        j = r.json()
        if j.get("ok"):
            break
        # 429 تلگرام (مثلاً دو آپلود هم‌زمان): فایل هنوز رو دیسکه، صبر کن و همون رو دوباره بفرست
        wait = (j.get("parameters") or {}).get("retry_after")
        if wait is None:
            mm = re.search(r"retry after (\d+)", str(j.get("description") or ""), re.I)
            wait = int(mm.group(1)) if mm else None
        if wait is None or attempt == 5:
            raise RuntimeError(f"upload: {j.get('description')}")
        log.warning("upload 429, retry in %ss (try %d)", wait, attempt + 1)
        await asyncio.sleep(min(120, int(wait) + 2 + attempt * 3))
    m = j["result"]
    media = m.get("video") or m.get("document") or {}
    return {"message_id": m["message_id"], "file_id": media.get("file_id"), "file_unique_id": media.get("file_unique_id"),
            "duration": media.get("duration") or meta.get("duration") or 0, "size": media.get("file_size") or path.stat().st_size}


# ---------- اکانت کاربری (Telethon) برای فایل‌های بزرگ ----------
_uc = {"client": None, "phone": None, "hash": None}


async def _user_client(connect_only: bool = False):
    if not (TG_API_ID and TG_API_HASH):
        return None
    from telethon import TelegramClient
    c = _uc["client"]
    if c is None:
        Path(TG_SESSION).parent.mkdir(parents=True, exist_ok=True)
        c = TelegramClient(TG_SESSION, TG_API_ID, TG_API_HASH, device_model="NightNote uploader", system_version="Linux")
        _uc["client"] = c
    if not c.is_connected():
        await c.connect()
    if connect_only:
        return c
    return c if await c.is_user_authorized() else None


_LOGIN_HTML = """<!doctype html><html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ورود آپلودر</title><style>body{font-family:system-ui,Tahoma;background:#111;color:#eee;max-width:420px;margin:40px auto;padding:0 16px}
input,button{width:100%;padding:12px;margin:6px 0;border-radius:10px;border:1px solid #444;background:#1c1c1c;color:#fff;font-size:16px;box-sizing:border-box}
button{background:#2b7cff;border:0;font-weight:bold}.m{padding:10px;border-radius:10px;background:#1e2a1e;margin:10px 0}</style>
<h3>ورود اکانت تلگرام برای آپلود فایل‌های بالای ۲ گیگ</h3><div class="m">{msg}</div>
<form method="post"><input type="hidden" name="step" value="{step}">{fields}<button>ادامه</button></form></html>"""


def _login_page(step: str, msg: str) -> web.Response:
    fields = {
        "phone": '<input name="v" placeholder="شماره با کد کشور، مثل +98912..." inputmode="tel" autocomplete="tel">',
        "code": '<input name="v" placeholder="کدی که تلگرام فرستاد" inputmode="numeric" autocomplete="one-time-code">',
        "pass": '<input name="v" type="password" placeholder="رمز دومرحله‌ای تلگرام">',
        "done": "",
    }[step]
    return web.Response(text=_LOGIN_HTML.replace("{msg}", msg).replace("{step}", step).replace("{fields}", fields),
                        content_type="text/html")


async def handle_sethash(req: web.Request) -> web.Response:
    """api_hash رو یه بار از Dash AI (با رمز مشترک) می‌گیره و فقط-root ذخیره می‌کنه؛ هیچ‌جا لاگ نمی‌شه."""
    global TG_API_HASH
    if not _ok(req):
        return web.Response(status=403)
    v = (req.headers.get("X-TG-Hash") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", v):
        return web.json_response({"ok": False, "error": "bad"}, status=400)
    _HASH_FILE.parent.mkdir(parents=True, exist_ok=True)
    _HASH_FILE.write_text(v)
    os.chmod(_HASH_FILE, 0o600)
    TG_API_HASH = v
    return web.json_response({"ok": True})


async def handle_tglogin(req: web.Request) -> web.Response:
    if not TG_LOGIN_KEY or not hmac.compare_digest(req.query.get("k", ""), TG_LOGIN_KEY):
        return web.Response(status=404)
    c = await _user_client(connect_only=True)
    if c is None:
        return _login_page("done", "TG_API_ID / TG_API_HASH تنظیم نشده.")
    if req.method == "GET":
        if await c.is_user_authorized():
            me = await c.get_me()
            return _login_page("done", f"✅ وارد شده: {me.first_name or ''} (پریمیوم: {'بله' if getattr(me, 'premium', False) else 'نه'})")
        return _login_page("phone", "شماره‌ی تلگرامت رو بزن؛ کد ورود تو خود اپ تلگرام میاد.")
    f = await req.post()
    step, v = f.get("step", ""), str(f.get("v", "")).strip()
    from telethon.errors import SessionPasswordNeededError
    try:
        if step == "phone":
            sent = await c.send_code_request(v)
            _uc.update(phone=v, hash=sent.phone_code_hash)
            return _login_page("code", "کد رو از پیام «Telegram» تو اپ بردار و این‌جا بزن (به هیچ‌کس نفرستش).")
        if step == "code":
            try:
                await c.sign_in(_uc["phone"], v.replace(" ", ""), phone_code_hash=_uc["hash"])
            except SessionPasswordNeededError:
                return _login_page("pass", "اکانت رمز دومرحله‌ای داره؛ رمزش رو بزن.")
        if step == "pass":
            await c.sign_in(password=v)
        me = await c.get_me()
        await c.get_dialogs(limit=200)
        log.info("uploader account signed in (premium=%s)", getattr(me, "premium", False))
        return _login_page("done", f"✅ وارد شد: {me.first_name or ''} (پریمیوم: {'بله' if getattr(me, 'premium', False) else 'نه'}). می‌تونی این صفحه رو ببندی.")
    except Exception as e:  # noqa: BLE001
        log.warning("tglogin %s failed: %s", step, type(e).__name__)
        return _login_page("phone" if step == "phone" else ("pass" if step == "pass" else "code"), f"⚠️ نشد: {type(e).__name__}. دوباره بزن.")


async def _upload_user(path: Path, b: dict) -> dict:
    """آپلود با اکانت کاربری (تا ۴ گیگ با پریمیوم) به همون کانال Vault."""
    c = await _user_client()
    if c is None:
        raise RuntimeError("file over 2000 MB and no uploader account signed in")
    from telethon.tl.types import DocumentAttributeVideo, DocumentAttributeFilename
    chat = int(b["chat_id"])
    try:
        ent = await c.get_entity(chat)
    except Exception:  # noqa: BLE001
        await c.get_dialogs(limit=300)
        ent = await c.get_entity(chat)
    meta = await _probe(path) if path.suffix.lower() in (".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm") else {}
    is_mp4 = path.suffix.lower() in (".mp4", ".m4v", ".mov")
    name = b.get("file_name") or path.name
    attrs = [DocumentAttributeFilename(name)]
    if is_mp4:
        attrs.append(DocumentAttributeVideo(duration=meta.get("duration") or 0, w=meta.get("width") or 0,
                                            h=meta.get("height") or 0, supports_streaming=True))
    m = await c.send_file(ent, str(path), caption=str(b.get("caption") or "")[:1024], parse_mode="html",
                          attributes=attrs, thumb=str(meta["thumb"]) if meta.get("thumb") else None,
                          force_document=not is_mp4, part_size_kb=512)
    return {"message_id": m.id, "file_id": None, "file_unique_id": None,
            "duration": meta.get("duration") or 0, "size": path.stat().st_size, "via": "user"}


def _human(n: int) -> str:
    return f"{n / 1073741824:.2f} GB" if n >= 1073741824 else f"{max(1, round(n / 1048576))} MB"


def _bps(j: dict) -> int:
    if j.get("state") != "dl" or not j.get("t_dl"):
        return 0
    return int(j.get("got", 0) / max(1.0, time.monotonic() - j["t_dl"]))


def _disk_ok(size: int) -> bool:
    """جای خالی منهای حجم باقی‌مونده‌ی دانلودهای در جریان، باید >= ۲× حجم + ۵ گیگ باشه."""
    free = shutil.disk_usage(DIR).free
    for jb in jobs.values():
        if jb["state"] in ("dl", "up") and jb.get("size"):
            # باقی‌مونده‌ی دانلود + یه کپی موقع آپلود (Bot API لوکال)
            free -= (max(0, jb["size"] - jb.get("got", 0)) if jb["state"] == "dl" else 0) + jb["size"]
    return free >= 2 * (size or 3 * 1024 ** 3) + DISK_RESERVE


def _user_busy() -> bool:
    return any(not jb.get("pf") and jb["state"] in ("queued", "dl") for jb in jobs.values())


async def worker(q: asyncio.Queue | None = None, prefetch: bool = False) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    q = q or queue
    while True:
        jid = await q.get()
        j = jobs.get(jid)
        if not j:
            continue
        if prefetch:
            warned = False
            # کاربر منتظره یا جا کمه: پیش‌دانلود جدید شروع نمی‌شه
            while _user_busy() or not _disk_ok(j.get("size", 0)):
                if not warned and not _user_busy():
                    log.warning("job %s: low disk, prefetch waits", jid)
                    warned = True
                await asyncio.sleep(5)
        b = j["b"]
        tmp = DIR / jid
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        payload = {"job": jid, "ok": False}
        try:
            j["state"] = "dl"
            j["t_dl"] = time.monotonic()

            async def prog(got: int, total, *_a) -> None:  # fast_download progress callback
                j["got"] = got
                if total:
                    j["size"] = total

            t0 = time.monotonic()
            res = None
            name = b.get("file_name") or _name_from(j["url"])
            if prefetch:
                # پیش‌دانلود هیچ‌وقت سراغ مسیر مستقیمِ کند نمی‌ره
                if not (IR_RELAY and IR_KEY):
                    raise RuntimeError("relay: not configured")
                ru, rh = _via_ir(j["url"])
                attempts = [(ru, rh, CONNS), (ru, rh, max(2, CONNS // 4))]
            else:
                routes = [_via_ir(j["url"]), (j["url"], {})] if IR_RELAY and IR_KEY else [(j["url"], {})]
                attempts = [(u, h, CONNS) for u, h in routes] + [(j["url"], {}, max(2, CONNS // 4))]
            for i, (src, extra, conns) in enumerate(attempts):
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=45), follow_redirects=False,
                                                 headers={"User-Agent": "Mozilla/5.0", **extra}) as c:
                        res = await fetch_to_file(c, src, tmp, name_hint=name, connections=conns,
                                                  progress=prog, max_bytes=MAX_BYTES)
                    if extra:
                        log.info("job %s: fetched via Iran relay", jid)
                    break
                except Exception as e:  # noqa: BLE001
                    last = i == len(attempts) - 1
                    if prefetch and last:
                        raise RuntimeError(f"relay: {type(e).__name__}: {str(e)[:200]}") from e
                    if last or (not extra and "IncompleteDownload" not in type(e).__name__):
                        raise
                    log.warning("job %s: %s (%s, %d conns), trying next route", jid, type(e).__name__,
                                "relay" if extra else "direct", conns)
                    shutil.rmtree(tmp, ignore_errors=True)
                    tmp.mkdir(parents=True, exist_ok=True)
            dt = max(1.0, time.monotonic() - t0)
            speed["bps"] = 0.6 * speed["bps"] + 0.4 * (res.size / dt)
            j["state"] = "up"
            if "{size}" in str(b.get("caption") or ""):
                b = {**b, "caption": str(b["caption"]).replace("{size}", _human(res.size))}
            up = await (_upload_user(res.path, b) if res.size > TG_LIMIT else _upload(res.path, b))
            payload.update(ok=True, **up, title=b.get("title") or title_from_url(j["url"]), dl_seconds=int(dt))
            _persist(jid, {"b": b, "size": j.get("size", 0), "t": j["t"], "payload": payload})
            j["state"] = "done"
        except Exception as e:  # noqa: BLE001
            log.exception("job %s failed", jid)
            j["state"] = "failed"
            payload["error"] = str(e)[:300]
            if "{size}" in str(b.get("caption") or ""):
                b = {**b, "caption": str(b["caption"]).replace("{size}", str(b.get("size_hint") or "?"))}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        await _finish_cb(jid, b, payload)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx آدرس کامل (توکن بات / لینک امضاشده) رو لاگ می‌کنه؛ خاموشش کن
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    if not (SECRET and TOKEN):
        raise SystemExit("ZF_SECRET and BOT_TOKEN required")
    app = web.Application(client_max_size=1 << 20)
    app.router.add_post("/zf/job", handle_job)
    app.router.add_post("/zf/sethash", handle_sethash)
    app.router.add_get("/zf/tglogin", handle_tglogin)
    app.router.add_post("/zf/tglogin", handle_tglogin)
    app.router.add_get("/zf/status", handle_status)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PORT).start()
    workers = int(os.environ.get("ZF_WORKERS", "1"))
    await _restore()
    log.info("workers: user=%d prefetch=%d", workers, PF_PARALLEL)
    await asyncio.gather(pull_loop(), *(worker() for _ in range(workers)),
                         *(worker(pqueue, prefetch=True) for _ in range(PF_PARALLEL)))


if __name__ == "__main__":
    asyncio.run(main())
