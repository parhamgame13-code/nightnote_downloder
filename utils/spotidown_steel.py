"""
دانلود آهنگ اسپاتیفای از spotidown.co با مرورگر ابری Steel (بدون حل کپچای پولی).

spotidown قبل از جست‌وجو Cloudflare Turnstile داره؛ تو مرورگر واقعیِ Steel
معمولاً خودکار (بدون کلیک) رد می‌شه. اگه رد نشد یا هر چیزی خراب شد، None
برمی‌گردونیم تا زنجیره‌ی فال‌بک ادامه پیدا کنه.

جریان: ساخت سشن Steel → اتصال CDP (aiohttp websocket) → باز کردن صفحه →
وارد کردن لینک → Search → کلیک اولین دکمه‌ی Download → گرفتن URL دانلود از
رویدادهای Network/Browser.downloadWillBegin → دانلود مستقیم با httpx؛ اگه
blob بود از Files API خود Steel.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from pathlib import Path
from typing import Optional

import aiohttp
import httpx

logger = logging.getLogger(__name__)

API = "https://api.steel.dev/v1"
SITE = "https://spotidown.co/"


class _CDP:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse):
        self.ws = ws
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self.events: list[dict] = []
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if "id" in data and data["id"] in self._pending:
                self._pending.pop(data["id"]).set_result(data)
            elif "method" in data:
                self.events.append(data)

    async def send(self, method: str, params: Optional[dict] = None, session: Optional[str] = None, timeout=30):
        i = next(self._ids)
        msg = {"id": i, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = asyncio.get_running_loop().create_future()
        self._pending[i] = fut
        await self.ws.send_str(json.dumps(msg))
        res = await asyncio.wait_for(fut, timeout)
        if "error" in res:
            raise RuntimeError(f"CDP {method}: {res['error']}")
        return res.get("result", {})

    async def eval(self, expr: str, session: str):
        r = await self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True}, session)
        return (r.get("result") or {}).get("value")

    def close(self):
        self._reader.cancel()


def _download_urls(events: list[dict]) -> list[str]:
    urls = []
    for e in events:
        m, p = e.get("method"), e.get("params", {})
        if m in ("Browser.downloadWillBegin", "Page.downloadWillBegin"):
            urls.append(p.get("url", ""))
        elif m == "Network.responseReceived":
            r = p.get("response", {})
            mime = (r.get("mimeType") or "").lower()
            if mime.startswith("audio/") or "zip" in mime or r.get("url", "").split("?")[0].endswith(".mp3"):
                urls.append(r.get("url", ""))
    return [u for u in urls if u]


async def download(
    spotify_url: str, out_dir: Path, api_key: str, timeout: int = 150,
    max_bytes: Optional[int] = None,
) -> Optional[Path]:
    headers = {"steel-api-key": api_key, "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.post(f"{API}/sessions", headers=headers,
                            json={"timeout": timeout * 1000, "blockAds": True})
        if r.status_code >= 300:
            logger.warning(f"spotidown/steel: ساخت سشن ناموفق {r.status_code}: {r.text[:200]}")
            return None
        sid = r.json()["id"]
        try:
            return await asyncio.wait_for(
                _run(http, headers, api_key, sid, spotify_url, out_dir, max_bytes), timeout
            )
        except Exception as e:
            logger.warning(f"spotidown/steel: ناموفق: {e}")
            return None
        finally:
            try:
                await http.post(f"{API}/sessions/{sid}/release", headers=headers)
            except Exception:
                pass


async def _run(http, headers, api_key, sid, spotify_url, out_dir: Path, max_bytes=None) -> Optional[Path]:
    ws_url = f"wss://connect.steel.dev?apiKey={api_key}&sessionId={sid}"
    async with aiohttp.ClientSession() as s, s.ws_connect(ws_url, max_msg_size=0) as ws:
        cdp = _CDP(ws)
        try:
            try:
                await cdp.send("Browser.setDownloadBehavior",
                               {"behavior": "allow", "downloadPath": "/files", "eventsEnabled": True})
            except Exception:
                pass
            targets = (await cdp.send("Target.getTargets")).get("targetInfos", [])
            page = next((t["targetId"] for t in targets if t.get("type") == "page"), None)
            if not page:
                page = (await cdp.send("Target.createTarget", {"url": "about:blank"}))["targetId"]
            ps = (await cdp.send("Target.attachToTarget", {"targetId": page, "flatten": True}))["sessionId"]
            await cdp.send("Network.enable", session=ps)
            await cdp.send("Page.enable", session=ps)
            await cdp.send("Page.navigate", {"url": SITE}, session=ps)

            for _ in range(30):
                await asyncio.sleep(1)
                if await cdp.eval("!!document.querySelector('input.link')", ps):
                    break
            else:
                logger.warning("spotidown/steel: صفحه لود نشد")
                return None

            await cdp.eval(
                "(()=>{const i=document.querySelector('input.link');"
                f"i.focus();i.value={json.dumps(spotify_url)};"
                "i.dispatchEvent(new Event('input',{bubbles:true}));return 1})()", ps)
            await asyncio.sleep(6)  # فرصت برای Turnstile نامرئی
            await cdp.eval("document.querySelector('button.search-btn').click()", ps)

            clicked = False
            for _ in range(60):
                await asyncio.sleep(1)
                urls = _download_urls(cdp.events)
                http_urls = [u for u in urls if u.startswith("http")]
                if http_urls:
                    path = await _fetch(http, http_urls[-1], out_dir, max_bytes)
                    if path:
                        return path
                if urls and not http_urls:
                    path = await _from_steel_files(http, headers, sid, out_dir, max_bytes)
                    if path:
                        return path
                if not clicked:
                    clicked = bool(await cdp.eval(
                        "(()=>{const b=[...document.querySelectorAll('a,button')].find(e=>"
                        "/^\\s*download\\s*$/i.test(e.textContent||'')&&!/zip/i.test(e.textContent||''));"
                        "if(b){b.click();return 1}return 0})()", ps))
            body = await cdp.eval("document.body.innerText.slice(0,300)", ps)
            logger.warning(f"spotidown/steel: لینک دانلود پیدا نشد. صفحه: {body!r}")
            return await _from_steel_files(http, headers, sid, out_dir, max_bytes)
        finally:
            cdp.close()


async def _stream_to_path(response, path: Path, max_bytes: Optional[int]) -> Optional[Path]:
    """استریم پاسخ رو با سقف حجم رو دیسک می‌نویسه؛ رد شدن از سقف = None + پاک‌سازی.

    این مسیر فال‌بکه و caller با None سراغ فال‌بک بعدی (پیش‌نمایش) می‌ره،
    برای همین به‌جای FileTooLarge همون قرارداد None قدیمی حفظ می‌شه؛
    مهم اینه که دانلود حین استریم متوقف و فایل ناقص پاک بشه.
    """
    cl = response.headers.get("content-length")
    if max_bytes is not None and cl and cl.isdigit() and int(cl) > max_bytes:
        logger.warning("spotidown/steel: فایل از سقف حجم بزرگ‌تره، دانلود شروع نشد")
        return None
    written = 0
    with open(path, "wb") as f:
        async for chunk in response.aiter_bytes():
            if max_bytes is not None and written + len(chunk) > max_bytes:
                f.close()
                path.unlink(missing_ok=True)
                logger.warning("spotidown/steel: فایل حین دانلود از سقف حجم رد شد، متوقف شد")
                return None
            f.write(chunk)
            written += len(chunk)
    if written <= 50_000:
        path.unlink(missing_ok=True)
        return None
    return path


async def _fetch(
    http: httpx.AsyncClient, url: str, out_dir: Path, max_bytes: Optional[int] = None
) -> Optional[Path]:
    try:
        path = out_dir / "spotidown.mp3"
        async with http.stream("GET", url, follow_redirects=True, timeout=120,
                               headers={"User-Agent": "Mozilla/5.0", "Referer": SITE}) as r:
            if r.status_code >= 300:
                return None
            return await _stream_to_path(r, path, max_bytes)
    except Exception as e:
        logger.warning(f"spotidown/steel: دانلود فایل ناموفق: {e}")
        return None


async def _from_steel_files(
    http, headers, sid, out_dir: Path, max_bytes: Optional[int] = None
) -> Optional[Path]:
    try:
        r = await http.get(f"{API}/sessions/{sid}/files", headers=headers)
        if r.status_code >= 300:
            return None
        data = r.json()
        files = data.get("data", data if isinstance(data, list) else [])
        mp3 = [f for f in files if str(f.get("path") or f.get("name") or "").lower().endswith(".mp3")]
        if not mp3:
            return None
        name = mp3[0].get("path") or mp3[0].get("name")
        # استریم با سقف حجم، نه r.content که کل فایل رو اول تو حافظه می‌آورد
        async with http.stream(
            "GET", f"{API}/sessions/{sid}/files/{name.lstrip('/')}",
            headers=headers, timeout=120,
        ) as resp:
            if resp.status_code >= 300:
                return None
            return await _stream_to_path(resp, out_dir / "spotidown.mp3", max_bytes)
    except Exception as e:
        logger.warning(f"spotidown/steel: Files API ناموفق: {e}")
        return None
