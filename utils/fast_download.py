"""
دانلود سریعِ فایل‌های مستقیم (Streamtape، لینک‌های مستقیم ویدیو، هاست‌های فایل) با
چند اتصالِ هم‌زمانِ HTTP Range.

چرا؟ سرورهایی مثل tapecontent.net (Streamtape) سرعتِ هر اتصال رو محدود می‌کنن؛ یه
فایل ۵۰۰ مگی با یه اتصال خیلی طول می‌کشید. حالا:

۱. درخواست اول با «Range: bytes=0-» می‌ره (ریدایرکت‌ها دستی و هر hop با SSRF-check).
   اگه سرور 206 + Content-Range داد یعنی Range پشتیبانی می‌شه (Streamtape هدر
   Accept-Ranges نمی‌فرسته ولی Range رو قبول می‌کنه، پس به هدر اعتماد نمی‌کنیم).
۲. فایل‌های بزرگ‌تر از min_parallel_bytes به تکه‌های chunk_bytes تقسیم می‌شن و N
   اتصال هم‌زمان (پیش‌فرض ۸) تکه‌ها رو از یه صف برمی‌دارن، با os.pwrite سرِ جاش
   می‌نویسن و اگه وسطش قطع شد از همون بایت ادامه می‌دن (resume، تا ۶ بار برای هر تکه).
۳. اگه سرور Range رو قبول نکرد (200) یا وسط کار جواب عجیب داد، به یه استریمِ تکی
   برمی‌گرده (اون هم اگه Range داشت، قطعی رو resume می‌کنه).
۴. آخر کار حجم فایل دقیقاً با Content-Length/Content-Range مقایسه می‌شه؛ فایلِ ناقص
   هیچ‌وقت به‌عنوان موفق برنمی‌گرده (IncompleteDownload).
۵. اگه max_bytes داده بشه، سقف حجم *حین* دانلود اعمال می‌شه: حجم اعلام‌شده
   (Content-Length/Content-Range) قبل از نوشتن حتی یه بایت چک می‌شه و تو استریم
   تکی هم بایت‌ها شمرده می‌شن؛ به محض رد شدن از سقف FileTooLarge می‌ندازه و
   فایلِ ناقص پاک می‌شه (قبلاً فایل کامل دانلود می‌شد و تازه بعدش رد می‌شد).

همه‌ی اتصال‌ها روی همین ماشین و با همون کلاینت/هدرها هستن (توکنِ Streamtape به IP
گره خورده).
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx

from utils.filename import (
    decode_name,
    ensure_extension,
    safe_local_filename,
)

ProgressCb = Callable[[int, int, float], Awaitable[None]]   # (downloaded, total, bytes_per_sec)
SafetyCheck = Callable[[str], Awaitable[bool]]
RefreshCb = Callable[[], Awaitable[Optional[str]]]

_CR_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


class IncompleteDownload(RuntimeError):
    pass


def too_large_message(max_bytes: int, size_bytes: Optional[int] = None) -> str:
    """پیام فارسیِ واضح برای رد شدن از سقف حجم (مستقیم به کاربر نشون داده می‌شه)."""
    max_mb = max_bytes / (1024 * 1024)
    max_text = f"{max_mb:.0f}" if max_mb == int(max_mb) else f"{max_mb:.1f}"
    if size_bytes:
        return (
            f"📦 حجم فایل ({size_bytes / (1024 * 1024):.0f} مگابایت) از سقف مجاز "
            f"({max_text} مگابایت) بیشتر است و دانلود متوقف شد."
        )
    return f"📦 حجم فایل از سقف مجاز ({max_text} مگابایت) بیشتر شد و دانلود متوقف شد."


class FileTooLarge(RuntimeError):
    """فایل از سقف حجم مجاز بزرگ‌تره؛ دانلود حین استریم متوقف شده.

    user_message همون پیام فارسیِ آماده‌ی نمایش به کاربره (مثل
    StreamtapeError.user_message) تا callerها به‌جای پیام کلیِ «لینک
    منقضی شده» دلیل واقعی رو نشون بدن.
    """

    def __init__(
        self, max_bytes: int, size_bytes: Optional[int] = None,
        user_message: Optional[str] = None,
    ):
        self.max_bytes = max_bytes
        self.size_bytes = size_bytes
        self.user_message = user_message or too_large_message(max_bytes, size_bytes)
        super().__init__(self.user_message)


def snapshot_file_sizes(directory: Path) -> dict[Path, int]:
    """اندازه‌ی فایل‌های فعلی یه پوشه (برای نگهبان حجم yt-dlp)."""
    sizes: dict[Path, int] = {}
    try:
        for path in directory.rglob("*"):
            try:
                if path.is_file():
                    sizes[path] = path.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return sizes


def download_dir_exceeds(
    directory: Path, baseline: dict[Path, int], max_bytes: int
) -> bool:
    """آیا دانلود جاری تو این پوشه از سقف حجم رد شده؟

    --max-filesize یت-دی‌ال‌پی سقف رو برای هر استریم جدا اعمال می‌کنه؛
    ویدیو+صدای جدا (bv+ba) هر کدوم زیر سقف می‌تونن مجموعاً از سقف رد بشن
    و تازه بعد از ادغام رد بشن. این نگهبان مجموع فایل‌های .part در حال
    دانلود و هر فایل تکیِ در حال رشد (خروجی ادغام/تبدیل) رو چک می‌کنه.
    فایل‌های قبلیِ پوشه (تلاش قبلیِ همون job) با baseline حساب نمی‌شن و
    یه حاشیه‌ی کوچیک (۱٪) برای سربار کانتینر ادغام در نظر گرفته می‌شه تا
    فایل نهاییِ دقیقاً هم‌اندازه‌ی سقف اشتباهی کشته نشه.
    """
    threshold = max_bytes + max(256 * 1024, max_bytes // 100)
    part_growth = 0
    for path, size in snapshot_file_sizes(directory).items():
        base = baseline.get(path, 0)
        if size > threshold and size > base:
            return True
        if ".part" in path.name:
            part_growth += max(0, size - base)
    return part_growth > threshold


def ytdlp_max_filesize_args(max_size_mb: Optional[int]) -> list[str]:
    """آرگومان --max-filesize برای yt-dlp از سقف مگابایتی تنظیم‌شده.

    None یعنی سقفی تعیین نشده (بدون آرگومان). صفر هم سقفه (ادمین با
    /maxsize 0 عملاً همه‌چیز رو رد کرده؛ رفتار قبلیِ چک بعد از دانلود هم
    همین بود) پس آرگومانش ساخته می‌شه.
    """
    if max_size_mb is None:
        return []
    return ["--max-filesize", f"{int(max_size_mb)}M"]


class _RangeUnsupported(RuntimeError):
    pass


class _Expired(RuntimeError):
    pass


@dataclass
class DownloadResult:
    path: Path
    size: int
    expected: Optional[int]
    content_type: str
    final_url: str
    parallel: bool
    connections: int
    seconds: float
    filename_source: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def mb_per_s(self) -> float:
        return (self.size / 1e6) / self.seconds if self.seconds > 0 else 0.0


def parse_content_range(value: Optional[str]) -> Optional[tuple[int, int, Optional[int]]]:
    m = _CR_RE.search(value or "")
    if not m:
        return None
    total = None if m.group(3) == "*" else int(m.group(3))
    return int(m.group(1)), int(m.group(2)), total


def filename_from_headers(content_disposition: str) -> Optional[str]:
    """filename*=UTF-8''... (RFC 5987) رو به filename=... ترجیح می‌ده و دیکد می‌کنه."""
    cd = content_disposition or ""
    m = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", cd, re.IGNORECASE)
    if m:
        from urllib.parse import unquote

        charset = (m.group(1) or "utf-8").strip() or "utf-8"
        try:
            return unquote(m.group(2).strip().strip('"'), encoding=charset, errors="replace")
        except LookupError:
            return unquote(m.group(2).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd, re.IGNORECASE) or re.search(
        r"filename\s*=\s*([^;]+)", cd, re.IGNORECASE
    )
    if m:
        return decode_name(m.group(1).strip())
    return None


def pick_filename(
    content_disposition: str, final_url: str, content_type: str, name_hint: Optional[str] = None,
) -> tuple[str, str]:
    """
    اسم فایلِ محلی + منبعش. ترتیب: name_hint (عنوان صفحه، مثلاً Streamtape) →
    Content-Disposition → مسیر URL نهایی → downloaded_file. همیشه دیکد و امن می‌شه
    و پسوندِ درست (از اسم URL یا Content-Type) حفظ/اضافه می‌شه.
    """
    from_url = decode_name(final_url.split("?")[0].split("#")[0].rsplit("/", 1)[-1])
    from_cd = filename_from_headers(content_disposition) or ""
    candidates = [("title", name_hint or ""), ("content-disposition", from_cd), ("url", from_url)]
    # پسوندِ «واقعی» از هر منبعی که داشته باشه
    fallback_ext = ""
    for _, c in candidates[1:]:
        m = re.search(r"\.[A-Za-z0-9]{1,5}$", c or "")
        if m:
            fallback_ext = m.group(0)
            break
    for source, cand in candidates:
        cand = safe_local_filename(cand)
        if cand:
            name = ensure_extension(cand, content_type, fallback_ext)
            return safe_local_filename(name) or name, source
    return ensure_extension("downloaded_file", content_type, fallback_ext), "default"


def _ok_redirect(resp: httpx.Response) -> Optional[str]:
    if resp.is_redirect:
        loc = resp.headers.get("location")
        if not loc:
            raise RuntimeError("سرور ریدایرکت بدون مقصد برگردوند.")
        return str(resp.url.join(loc))
    return None


async def fetch_to_file(
    client: httpx.AsyncClient,
    url: str,
    dest_dir: Path,
    *,
    safety_check: Optional[SafetyCheck] = None,
    progress: Optional[ProgressCb] = None,
    name_hint: Optional[str] = None,
    connections: int = 8,
    chunk_bytes: int = 8 * 1024 * 1024,
    min_parallel_bytes: int = 8 * 1024 * 1024,
    max_hops: int = 10,
    refresh_url: Optional[RefreshCb] = None,
    progress_interval: float = 1.0,
    max_bytes: Optional[int] = None,
) -> DownloadResult:
    """
    url رو (با دنبال‌کردن دستیِ ریدایرکت‌ها) دانلود می‌کنه تو dest_dir. client باید
    follow_redirects=False باشه. در صورت ناقص‌بودن IncompleteDownload می‌ندازه.
    اگه max_bytes داده بشه و فایل ازش بزرگ‌تر باشه، FileTooLarge می‌ندازه:
    حجم اعلام‌شده قبل از شروع نوشتن و حجم واقعی حین استریم چک می‌شه و فایل
    ناقصی که خودمون ساختیم پاک می‌شه. فایل دقیقاً هم‌اندازه‌ی سقف مجازه
    (مثل چک بعد از دانلود که فقط «بزرگ‌تر از سقف» رو رد می‌کرد).
    """
    t0 = time.monotonic()
    current = url
    for _hop in range(max_hops):
        if safety_check and not await safety_check(current):
            raise RuntimeError("لینک به یه آدرس داخلی/خصوصی سرور اشاره می‌کنه و دانلودش رد شد.")
        req = client.build_request("GET", current, headers={"Range": "bytes=0-"})
        resp = await client.send(req, stream=True)
        nxt = _ok_redirect(resp)
        if nxt:
            await resp.aclose()
            current = nxt
            continue
        break
    else:
        raise RuntimeError("لینک بین بیش از ۱۰ ریدایرکت حرکت کرد (حلقه‌ی ریدایرکت).")

    try:
        if resp.status_code == 416:
            # فایل خالی یا سرور Range رو بد فهمید → بدون Range
            await resp.aclose()
            resp = await client.send(client.build_request("GET", current), stream=True)
        resp.raise_for_status()
        final_url = str(resp.url)
        content_type = resp.headers.get("content-type", "")
        filename, fsrc = pick_filename(
            resp.headers.get("content-disposition", ""), final_url, content_type, name_hint
        )
        file_path = dest_dir / filename

        cr = parse_content_range(resp.headers.get("content-range")) if resp.status_code == 206 else None
        cl = resp.headers.get("content-length")
        content_length = int(cl) if (cl and cl.isdigit()) else None
        if cr and cr[0] == 0 and cr[2]:
            total: Optional[int] = cr[2]
            range_ok = True
        else:
            range_ok = False
            total = content_length if resp.status_code == 200 else None
            if resp.status_code == 206 and not cr:
                total = None

        # سقف حجم قبل از نوشتن حتی یه بایت: هر حجم اعلام‌شده‌ای (Content-Range
        # یا Content-Length) که از سقف رد بشه همون‌جا رد می‌شه؛ فایل موازی با
        # ftruncate از قبل به اندازه‌ی total ساخته می‌شد و دیسک رو پر می‌کرد.
        # اگه سرور حجم رو اعلام نکرده/دروغ گفته، شمارش بایت حین استریم (_single)
        # و محدود بودن تکه‌های موازی به total جلوش رو می‌گیره.
        if max_bytes is not None:
            declared = max(total or 0, content_length or 0)
            if declared > max_bytes:
                raise FileTooLarge(max_bytes, declared)

        # فقط فایلی رو موقع abort پاک می‌کنیم که خودمون تو همین فراخوانی
        # ساختیم/بریدیم؛ رد شدنِ upfront نباید فایل قبلیِ هم‌نام (مثلاً آیتم
        # قبلی کاروسل) رو پاک کنه.
        started = False
        try:
            use_parallel = range_ok and connections > 1 and total and total >= min_parallel_bytes
            if use_parallel:
                await resp.aclose()
                try:
                    started = True
                    await _parallel(
                        client, final_url, file_path, total, connections, chunk_bytes,
                        progress, progress_interval, refresh_url, max_bytes,
                    )
                    return DownloadResult(
                        file_path, file_path.stat().st_size, total, content_type, final_url,
                        True, connections, time.monotonic() - t0, fsrc,
                    )
                except _RangeUnsupported:
                    # برگرد به استریم تکی
                    resp = await client.send(client.build_request("GET", final_url), stream=True)
                    resp.raise_for_status()
                    range_ok = False
                    # پاسخ جدید ممکنه حجم بزرگ‌تری اعلام کنه
                    cl2 = resp.headers.get("content-length")
                    if max_bytes is not None and cl2 and cl2.isdigit() and int(cl2) > max_bytes:
                        raise FileTooLarge(max_bytes, int(cl2))

            started = True
            size = await _single(
                client, resp, final_url, file_path, total, range_ok, progress,
                progress_interval, max_bytes,
            )
            return DownloadResult(
                file_path, size, total, content_type, final_url, False, 1,
                time.monotonic() - t0, fsrc,
            )
        except FileTooLarge:
            if started:
                file_path.unlink(missing_ok=True)
            raise
    finally:
        await resp.aclose()


class _Progress:
    def __init__(self, total: Optional[int], cb: Optional[ProgressCb], interval: float):
        self.total = total or 0
        self.cb = cb
        self.interval = interval
        self.done = 0
        self.t0 = time.monotonic()
        self._last = 0.0

    async def add(self, n: int, force: bool = False):
        self.done += n
        if not self.cb:
            return
        now = time.monotonic()
        if force or now - self._last >= self.interval:
            self._last = now
            el = max(now - self.t0, 1e-6)
            try:
                await self.cb(self.done, self.total, self.done / el)
            except Exception:
                pass


async def _single(
    client, resp, url, file_path: Path, total, range_ok, progress, interval,
    max_bytes: Optional[int] = None,
) -> int:
    prog = _Progress(total, progress, interval)
    written = 0
    attempts = 0
    with open(file_path, "wb") as f:
        while True:
            try:
                async for chunk in resp.aiter_bytes(256 * 1024):
                    # قبل از نوشتن چک کن: چانکی که از سقف رد می‌کنه اصلاً
                    # رو دیسک نمی‌ره (سرور ممکنه حجم رو اعلام نکرده باشه
                    # یا کمتر از واقعیت گفته باشه).
                    if max_bytes is not None and written + len(chunk) > max_bytes:
                        raise FileTooLarge(max_bytes, written + len(chunk))
                    f.write(chunk)
                    written += len(chunk)
                    await prog.add(len(chunk))
            except (httpx.TransportError, httpx.StreamError):
                if not (range_ok and total) or attempts >= 5:
                    raise
            if not total or written >= total:
                break
            # قطع شده: اگه Range داریم از همون‌جا ادامه بده
            if not range_ok or attempts >= 5:
                break
            attempts += 1
            await resp.aclose()
            await asyncio.sleep(min(2 ** attempts, 10))
            resp = await client.send(
                client.build_request("GET", url, headers={"Range": f"bytes={written}-"}), stream=True
            )
            cr = parse_content_range(resp.headers.get("content-range"))
            if resp.status_code != 206 or not cr or cr[0] != written:
                await resp.aclose()
                break
            if max_bytes is not None and cr[2] and cr[2] > max_bytes:
                await resp.aclose()
                raise FileTooLarge(max_bytes, cr[2])
        await resp.aclose()
    await prog.add(0, force=True)
    if total and written != total:
        raise IncompleteDownload(
            f"دانلود ناقص موند: {written} از {total} بایت (اتصال وسط کار قطع شد)."
        )
    return written


async def _parallel(
    client, url, file_path: Path, total: int, connections: int, chunk_bytes: int,
    progress, interval, refresh_url, max_bytes: Optional[int] = None,
):
    # caller حجم اعلام‌شده رو قبلاً چک کرده؛ این نگهبان دومه تا ftruncate
    # هیچ‌وقت فایلی بزرگ‌تر از سقف نسازه، حتی اگه مستقیم صدا زده بشیم.
    # تکه‌ها هم به بازه‌های total محدودن و اضافه‌ی سرور بریده می‌شه.
    if max_bytes is not None and total > max_bytes:
        raise FileTooLarge(max_bytes, total)
    chunks = [(a, min(a + chunk_bytes, total) - 1) for a in range(0, total, chunk_bytes)]
    queue: asyncio.Queue = asyncio.Queue()
    for c in chunks:
        queue.put_nowait(c)
    prog = _Progress(total, progress, interval)
    state = {"url": url}
    refresh_lock = asyncio.Lock()

    fd = os.open(str(file_path), os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.ftruncate(fd, total)

        async def refresh(old: str):
            async with refresh_lock:
                if state["url"] != old or not refresh_url:
                    return
                new = await refresh_url()
                if new:
                    state["url"] = new

        async def fetch_chunk(a: int, b: int):
            pos = a
            # تلاش‌ها فقط وقتی شمرده می‌شن که هیچ بایتی نیومده باشه؛ منبع کند/قطع‌ووصل هم تموم میشه
            fails, retries = 0, int(os.environ.get("FAST_DL_CHUNK_RETRIES", "7"))
            while fails < retries:
                cur = state["url"]
                before = pos
                try:
                    req = client.build_request("GET", cur, headers={"Range": f"bytes={pos}-{b}"})
                    r = await client.send(req, stream=True)
                    try:
                        if r.status_code in (401, 403, 404, 410) and refresh_url:
                            raise _Expired(str(r.status_code))
                        if r.status_code == 200 or r.is_redirect:
                            raise _RangeUnsupported(f"status {r.status_code}")
                        if r.status_code != 206:
                            raise httpx.HTTPStatusError(
                                f"status {r.status_code}", request=req, response=r
                            )
                        cr = parse_content_range(r.headers.get("content-range"))
                        if not cr or cr[0] != pos:
                            raise _RangeUnsupported(f"bad content-range {r.headers.get('content-range')}")
                        async for data in r.aiter_bytes(256 * 1024):
                            if pos + len(data) > b + 1:
                                data = data[: b + 1 - pos]
                            if data:
                                os.pwrite(fd, data, pos)
                                pos += len(data)
                                await prog.add(len(data))
                            if pos > b:
                                break
                    finally:
                        await r.aclose()
                    if pos > b:
                        return
                except _RangeUnsupported:
                    raise
                except _Expired:
                    await refresh(cur)
                except (httpx.TransportError, httpx.StreamError, httpx.HTTPStatusError):
                    pass
                fails = 0 if pos > before else fails + 1
                await asyncio.sleep(min(0.5 * 2 ** fails, 8))
            raise IncompleteDownload(f"تکه‌ی {a}-{b} بعد از چند تلاش کامل نشد ({pos - a} بایت).")

        async def worker():
            while True:
                try:
                    a, b = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await fetch_chunk(a, b)

        tasks = [asyncio.create_task(worker()) for _ in range(min(connections, len(chunks)))]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        await prog.add(0, force=True)
    finally:
        os.close(fd)

    size = file_path.stat().st_size
    if size != total or prog.done != total:
        raise IncompleteDownload(f"دانلود ناقص: {prog.done}/{total} بایت (روی دیسک {size}).")
