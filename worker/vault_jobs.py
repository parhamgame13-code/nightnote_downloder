"""
صف آهنگ‌های «NightNote Vault» (کانال خصوصی ذخیره که هم این بات و هم Dash AI توش ادمین‌ان).

Dash AI (@NightNoteai) وقتی آهنگی رو تو انبار و سایت‌های موزیک پیدا نکنه ولی یه مچ یوتیوب/اسپاتیفای
داشته باشه، یه job رو با Upstash REST تو لیست Redis «vault:jobs» می‌ذاره:
    {job_id, url, title, performer, chat_id, reply_to_message_id, key, ts}
این ماژول داخل همون پروسه‌ی بات (سازگار با LITE_MODE، فقط asyncio) با BRPOP اون لیست رو می‌خونه،
صدا رو با yt-dlp می‌گیره، با عنوان/خواننده/کاور تمیز تو کانال انبار می‌ذاره و نتیجه رو به
POST {VAULT_DONE_URL} (هدر X-Vault-Secret) خبر می‌ده تا Dash AI فایل رو برای کاربر copy کنه.

تنظیمات (همه اختیاری؛ Dash AI مقدارها رو خودش تو Redis می‌نویسه):
    VAULT_JOBS_ENABLED   پیش‌فرض 1
    VAULT_CHAT_ID        وگرنه کلید Redis «vault:chat_id»
    VAULT_SHARED_SECRET  وگرنه کلید Redis «vault:secret»
    VAULT_DONE_URL       وگرنه کلید Redis «vault:done_url» وگرنه آدرس پیش‌فرض
    VAULT_REDIS_URL      وگرنه REDIS_URL
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import time
import weakref
from pathlib import Path
from typing import Optional

from loguru import logger

JOBS_KEY = "vault:jobs"
HB_KEY = "vault:hb"
K2M_KEY = "vault:k2m"
DEFAULT_DONE_URL = "https://dashai-bot.livershit.kdns.fr/vault/done"
HBW_PREFIX = "vault:hbw:"     # heartbeat هر ورکر (JSON)
PROC_PREFIX = "vault:proc:"   # لیست «در حال کار» هر ورکر (BLMOVE)
LOCK_PREFIX = "vault:lock:"   # قفل هر آهنگ (key) تا دو ورکر یه آهنگ رو دوبار پست نکنن
BLOCK_SECONDS = 120           # بلاک BLMOVE؛ بلندتر = دستور کمتر تو Upstash
BRPOP_TIMEOUT = BLOCK_SECONDS  # سازگاری
HB_EVERY = 120
HB_TTL = 330                  # Dash AI بدون vault:hb بعد از ۳ دقیقه لینک می‌ده؛ TTL > ۲×HB_EVERY
REAP_EVERY = 600
MAX_TRIES = 2                 # job ای که ۲ بار ورکرش مُرد (مثلاً OOM) دیگه برنمی‌گرده
LOCK_TTL = 900
LOCK_POLL = 15
LOCK_WAIT_MAX = 8 * 60
MAX_AUDIO_MB = 49  # Bot API ابری: سقف آپلود ۵۰ مگ
LOCAL_MAX_AUDIO_MB = 1990  # Local Bot API Server: تا ۲ گیگ


def max_audio_mb() -> int:
    """سقف حجم آهنگ انبار: با Local Bot API Server تا ۲ گیگ، وگرنه ۴۹ مگ."""
    try:
        from bot.config import settings

        return LOCAL_MAX_AUDIO_MB if settings.USE_LOCAL_BOT_API_SERVER else MAX_AUDIO_MB
    except Exception:
        return MAX_AUDIO_MB
JOB_MAX_AGE = 15 * 60  # job قدیمی‌تر از این (مثلاً بعد از ری‌استارت طولانی) فقط «ناموفق» گزارش می‌شه


def enabled() -> bool:
    return os.environ.get("VAULT_JOBS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def is_spotify_track(url: str) -> bool:
    from utils.spotify_downloader import is_track_url
    return is_track_url(url)


def is_youtube(url: str) -> bool:
    return any(h in url for h in ("youtube.com", "youtu.be"))


def clean_name(s: str, limit: int = 120) -> str:
    """کاراکترهای ممنوع اسم فایل + فاصله‌های اضافه."""
    out = "".join(c for c in str(s or "") if c not in '\\/:*?"<>|\n\r\t').strip()
    return " ".join(out.split())[:limit]


def audio_filename(title: str, performer: str) -> str:
    t, p = clean_name(title), clean_name(performer)
    return (f"{p} - {t}" if p and t else (t or p or "audio")) + ".mp3"


def build_cmd(ytdlp: list[str], src: str, out_dir: Path, extra: Optional[list[str]] = None) -> list[str]:
    """دستور yt-dlp برای گرفتن MP3 + تامبنیل jpg و چاپ JSON مشخصات بعد از ذخیره."""
    return [
        *ytdlp, *(extra or []), src,
        "-x", "--audio-format", "mp3", "--audio-quality", "0",
        "--no-playlist", "--max-filesize", f"{max_audio_mb()}M",
        "--match-filter", "duration < 1200",
        "--write-thumbnail", "--convert-thumbnails", "jpg",
        "--no-progress", "--no-warnings",
        "-o", str(out_dir / "%(id)s.%(ext)s"),
        "--print", "after_move:%(.{filepath,duration,title,uploader,webpage_url})j",
    ]


def parse_print(stdout: str) -> Optional[dict]:
    """آخرین خط JSON خروجی --print."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def ytdlp_cache_dir() -> Path:
    from bot.config import settings
    d = Path(settings.TEMP_DIR) / "ytdlp-cache"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def writable_cookie_copy(cookie: Optional[str], out_dir: Path) -> Optional[str]:
    """یه کپی از فایل کوکی تو پوشه‌ی job (yt-dlp فایل کوکی رو بازنویسی می‌کنه؛ اصلش ممکنه
    read-only یا هم‌زمان دست ورکر دیگه باشه)."""
    if not cookie or not os.path.isfile(cookie):
        return None
    try:
        dst = Path(out_dir) / "cookies.txt"
        shutil.copyfile(cookie, dst)
        return str(dst)
    except OSError:
        return None


def search_src(title: str, performer: str, site: str = "ytsearch1") -> str:
    q = " ".join(x for x in (performer, title) if x).strip()
    return f"{site}:{q} audio"


async def _run(cmd: list[str], timeout: int) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -9, "", "timeout"
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


async def _make_thumb(src: Optional[Path], out_dir: Path) -> Optional[Path]:
    """کاور مربعی ۳۲۰ (سقف تلگرام برای thumbnail: jpg ≤200KB، ≤320px)."""
    if not src or not src.exists() or not shutil.which("ffmpeg"):
        return None
    dst = out_dir / "cover320.jpg"
    rc, _, _ = await _run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
        "-vf", "scale=320:320:force_original_aspect_ratio=increase,crop=320:320", "-q:v", "5", str(dst),
    ], 60)
    if rc == 0 and dst.exists() and 0 < dst.stat().st_size < 200_000:
        return dst
    return None


async def download_audio(job: dict, out_dir: Path) -> tuple[Optional[dict], str]:
    """MP3 رو با yt-dlp می‌گیره (یوتیوب ← player_clientهای دیگه ← ساندکلاود). (info, error)"""
    from bot.config import settings
    from utils.ytdlp_bin import YTDLP_CMD
    from utils.ytdlp_extra import extra_ytdlp_args, resolve_cookie_file
    from utils.cookies_file import ytdlp_cookie_args

    url = str(job.get("url") or "")
    title, performer = str(job.get("title") or ""), str(job.get("performer") or "")
    if is_spotify_track(url):
        try:
            from utils.spotify_downloader import fetch_spotify_track, build_search_query
            track = await fetch_spotify_track(url)
        except Exception as e:  # pragma: no cover - شبکه
            track = None
            logger.warning(f"[vault] اسپاتیفای: {type(e).__name__}")
        if track:
            title, performer = title or track.title, performer or track.artist
            src = f"ytsearch1:{build_search_query(track)} audio"
        else:
            src = search_src(title, performer)
    elif url.startswith(("ytsearch", "scsearch")) or is_youtube(url) or "soundcloud.com" in url:
        src = url
    else:
        return None, "unsupported url"

    yt_like = src.startswith("ytsearch") or is_youtube(src)
    base_extra = extra_ytdlp_args("https://www.youtube.com/" if yt_like else src, pot_base_url=settings.YTDLP_POT_PROVIDER_URL)
    cookie = resolve_cookie_file(settings.YOUTUBE_COOKIE_FILE, settings.COOKIES_FILE) if yt_like else None
    timeout = min(int(getattr(settings, "DOWNLOAD_TIMEOUT", 600) or 600), 600)

    # فایل‌سیستم read-only (Hostless): yt-dlp کوکی رو آخر کار تو همون فایل می‌نویسه و کش رو تو
    # ~/.cache؛ هر دو باید زیر TEMP_DIR (قابل‌نوشتن) باشن، وگرنه yt-dlp با Errno 30 کد ≠۰ برمی‌گردونه
    cookie = writable_cookie_copy(cookie, out_dir)
    base_extra = [*base_extra, "--cache-dir", str(ytdlp_cache_dir())]
    attempts: list[tuple[str, list[str]]] = [(src, list(base_extra))]
    if yt_like:
        for client in ("mweb", "android", "tv"):
            extra = [*base_extra, "--extractor-args", f"youtube:player_client={client}"]
            if cookie:
                extra += ytdlp_cookie_args(cookie)
            attempts.append((src, extra))
    attempts.append((search_src(title, performer, "scsearch1"), []))

    last_err = ""
    for i, (s, extra) in enumerate(attempts):
        if s.startswith("scsearch"):
            # نتیجه‌ی جست‌وجوی ساندکلاود آدرس api.soundcloud.com/...urn می‌ده که دانلود مستقیمش خطا می‌ده؛
            # اول آدرس صفحه‌ی ترک رو می‌گیریم
            rc0, out0, _ = await _run([*YTDLP_CMD, s, "--print", "webpage_url", "--no-warnings"], 90)
            page = (out0 or "").strip().splitlines()[-1:] if rc0 == 0 else []
            if page and page[0].startswith("https://soundcloud.com/"):
                s = page[0]
        rc, out, err = await _run(build_cmd(YTDLP_CMD, s, out_dir, extra), timeout)
        # rc ≠ 0 ولی فایل کامل ساخته شده (مثلاً خطای ذخیره‌ی کوکی موقع بستن yt-dlp) هم قبوله
        info = parse_print(out)
        if info and info.get("filepath") and Path(info["filepath"]).exists() and Path(info["filepath"]).stat().st_size > 0:
            info["source"] = s
            return info, ""
        last_err = (err or out or f"rc={rc}").strip().splitlines()[-1:] or [f"rc={rc}"]
        last_err = last_err[0][:200]
        logger.warning(f"[vault] تلاش {i + 1} برای job {job.get('job_id')} ناموفق: {last_err}")
    return None, last_err


class VaultJobs:
    """یه مصرف‌کننده‌ی صف. چند سرور (Wispbyte اصلی، Wispbyte پشتیبان، Hostless) هم‌زمان
    همین صف رو می‌خونن:
      • BLMOVE هر job رو اتمی به لیست «در حال کار»ِ همین ورکر (vault:proc:<name>) می‌بره؛
        اگه ورکر وسط کار بمیره (OOM/ری‌استارت/قطع اتصال)، ورکرِ زنده‌ی دیگه (reaper) بعد از
        خاموش‌شدن heartbeatش job رو برمی‌گردونه به صف (حداکثر MAX_TRIES بار، بعد «ناموفق»).
      • قفل vault:lock:<key> نمی‌ذاره دو ورکر یه آهنگ رو هم‌زمان دانلود و دوبار تو انبار پست کنن.
      • heartbeat هر ورکر جدا (vault:hbw:<name>) + کلید مشترک vault:hb که Dash AI می‌خونه.
    مصرف Upstash (پلن رایگان ۵۰۰ هزار دستور/ماه) عمداً کمه: بلاک ۱۲۰ ثانیه، heartbeat هر ۱۲۰ ثانیه،
    بدون PINGِ health-check."""

    def __init__(self, bot, redis_url: str, name: Optional[str] = None):
        self.bot = bot
        self.redis_url = redis_url
        self.r = None
        self.name = clean_worker_name(name or worker_name())
        self.proc_key = PROC_PREFIX + self.name
        self.mode = "vault-only" if _flag("VAULT_ONLY") else "main"
        self.busy_job = ""
        self.busy_key = ""
        self._busy_holder = ""  # مقدار دقیق قفل آهنگ («<worker>:<job>») وقتی مال ماست
        self.stats = {"done": 0, "fail": 0}
        self.started = int(time.time())
        self._cfg_cache: dict[str, tuple[float, str]] = {}
        self._use_blmove = True
        self._last_reap = 0.0

    async def _cfg(self, env_name: str, redis_key: str, default: str = "") -> str:
        v = _env(env_name)
        if v:
            return v
        hit = self._cfg_cache.get(redis_key)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        try:
            v = await self.r.get(redis_key) or ""
        except Exception:
            v = hit[1] if hit else ""
        if v:
            self._cfg_cache[redis_key] = (time.time(), v)
        return v or default

    # ───── heartbeat / lease ─────
    def hb_payload(self) -> str:
        return json.dumps({"ts": int(time.time()), "mode": self.mode, "busy": self.busy_job,
                           "done": self.stats["done"], "fail": self.stats["fail"], "up": self.started},
                          separators=(",", ":"))

    async def beat(self):
        """یه ضربان: کلید مشترک + کلید خودِ ورکر؛ و اگه وسط کاره، تمدید قفل آهنگ."""
        await self.r.set(HB_KEY, str(int(time.time())), ex=HB_TTL)
        await self.r.set(HBW_PREFIX + self.name, self.hb_payload(), ex=HB_TTL)
        # قفل آهنگ فقط وقتی تمدید می‌شه که واقعاً وسط همون job باشیم؛
        # busy_keyِ جامانده از یه مسیر برگشتی نباید قفل رو برای همیشه نگه داره.
        if self.busy_key and self.busy_job:
            if self._busy_holder:
                # قفل ما منقضی و مال ورکر دیگه شده؟ قفل اون رو تمدید نکن.
                try:
                    holder = await self.r.get(LOCK_PREFIX + self.busy_key) or ""
                except Exception:
                    holder = ""
                if holder != self._busy_holder:
                    return
            await self.r.expire(LOCK_PREFIX + self.busy_key, LOCK_TTL)

    async def _heartbeat(self):
        while True:
            try:
                await self.beat()
            except Exception as e:
                logger.warning(f"[vault] heartbeat: {type(e).__name__}")
            try:
                if time.time() - self._last_reap > REAP_EVERY:
                    self._last_reap = time.time()
                    await self.reap()
            except Exception as e:
                logger.warning(f"[vault] reaper: {type(e).__name__}: {str(e)[:120]}")
            await asyncio.sleep(HB_EVERY)

    async def _requeue(self, raw: str, why: str) -> None:
        """یه job رو (با tries+1) برمی‌گردونه سر صف؛ بعد از MAX_TRIES «ناموفق» گزارش می‌شه."""
        try:
            job = json.loads(raw)
        except ValueError:
            return
        job["tries"] = int(job.get("tries") or 0) + 1
        if job["tries"] > MAX_TRIES:
            logger.warning(f"[vault] job {job.get('job_id')} بعد از {MAX_TRIES} بار مردن ورکر کنار گذاشته شد ({why})")
            await self.notify({"job_id": str(job.get("job_id") or ""), "ok": False, "error": f"worker died x{job['tries']}"})
            return
        await self.r.rpush(JOBS_KEY, json.dumps(job, ensure_ascii=False))  # سمت راست = اولین job بعدی
        logger.info(f"[vault] job {job.get('job_id')} برگشت به صف ({why}, تلاش {job['tries']})")

    async def recover_own(self) -> int:
        """بعد از ری‌استارت: jobهای نیمه‌کاره‌ی زندگی قبلیِ همین ورکر برمی‌گردن به صف."""
        n = 0
        while True:
            raw = await self.r.rpop(self.proc_key)
            if not raw:
                return n
            await self._requeue(raw, "restart")
            n += 1

    async def reap(self) -> int:
        """jobهای ورکرهایی که heartbeatشون تموم شده (مُردن) برمی‌گردن به صف."""
        n = 0
        keys = await self.r.keys(PROC_PREFIX + "*") or []
        for pk in keys:
            if pk == self.proc_key:
                continue
            owner = pk[len(PROC_PREFIX):]
            if await self.r.exists(HBW_PREFIX + owner):
                continue
            while True:
                raw = await self.r.rpop(pk)  # اتمی: هر آیتم فقط به یه reaper می‌رسه
                if not raw:
                    break
                await self._requeue(raw, f"worker {owner} dead")
                n += 1
        return n

    # ───── صف ─────
    async def pop(self) -> Optional[str]:
        if self._use_blmove:
            try:
                return await self.r.blmove(JOBS_KEY, self.proc_key, BLOCK_SECONDS, "RIGHT", "LEFT")
            except Exception as e:
                if "unknown command" not in str(e).lower() and "not supported" not in str(e).lower():
                    raise
                logger.warning("[vault] BLMOVE پشتیبانی نمی‌شه؛ BRPOP (بدون بازیابیِ job ورکرِ مرده)")
                self._use_blmove = False
        item = await self.r.brpop(JOBS_KEY, timeout=BLOCK_SECONDS)
        if not item:
            return None
        raw = item[1]
        try:
            await self.r.lpush(self.proc_key, raw)
        except Exception:
            pass
        return raw

    async def _done_with(self, raw: str) -> None:
        for _ in range(3):
            try:
                await self.r.lrem(self.proc_key, 1, raw)
                return
            except Exception:
                await asyncio.sleep(2)

    async def run(self):
        import redis.asyncio as aioredis

        kw = dict(decode_responses=True, socket_timeout=BLOCK_SECONDS + 30, socket_connect_timeout=15,
                  socket_keepalive=True, retry_on_timeout=False)
        ka = _keepalive_opts()
        if ka:
            kw["socket_keepalive_options"] = ka
        self.r = aioredis.from_url(self.redis_url, **kw)
        try:
            await self.beat()
            n = await self.recover_own()
            if n:
                logger.info(f"[vault] {n} job نیمه‌کاره از قبل از ری‌استارت برگشت به صف")
        except Exception as e:
            logger.warning(f"[vault] شروع: {type(e).__name__}: {str(e)[:120]}")
        hb = asyncio.create_task(self._heartbeat())
        logger.info(f"📦 صف NightNote Vault فعال شد (ورکر {self.name}، {self.mode})")
        try:  # تشخیص: بات تو کانال انبار چه دسترسی‌ای داره
            vault = await self._cfg("VAULT_CHAT_ID", "vault:chat_id")
            me = await self.bot.get_me()
            ch = await self.bot.get_chat(int(vault))
            if vault:
                # آینه‌ی انبار برای پیدا کردن کانال دیگه به اتصال تازه‌ی Redis وابسته نیست
                _mirror_cfg["chat"] = (time.time(), str(vault))
            m = await self.bot.get_chat_member(int(vault), me.id)
            _public = bool(getattr(ch, "username", None) or getattr(ch, "active_usernames", None))
            logger.info(f"[vault] کانال انبار {vault} «{ch.title}» env={'yes' if _env('VAULT_CHAT_ID') else 'no'}: @{me.username} status={m.status} can_post={getattr(m, 'can_post_messages', None)} private={'no' if _public else 'yes'} type={ch.type}")
            if _public:
                logger.warning("[vault] ⚠️ کانال انبار عمومیه (یوزرنیم داره) - اطلاعات کاربرها تو کپشن‌ها عمومی می‌شه!")
        except Exception as e:
            logger.warning(f"[vault] تشخیص کانال انبار: {type(e).__name__}: {str(e)[:150]}")
        # پست‌های اشتباهِ ثبت‌شده (BAD_VAULT_POSTS): کلید کش حذف + خود پست پاک (یه بار)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(purge_bad_posts(self.bot), 40)
        backoff = 5
        try:
            while True:
                try:
                    raw = await self.pop()
                    backoff = 5
                    if not raw:
                        continue
                    try:
                        await self.process_raw(raw)
                    finally:
                        await self._done_with(raw)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if _is_transient_redis(e):
                        # اتصال بیکارِ Upstash گاهی بی‌صدا می‌میره («Timeout reading from …»): فوری وصل دوباره
                        logger.info(f"[vault] اتصال Redis تازه شد ({type(e).__name__})")
                        await asyncio.sleep(1)
                        continue
                    logger.warning(f"[vault] حلقه‌ی صف: {type(e).__name__}: {str(e)[:120]}")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 120)
        finally:
            hb.cancel()

    async def process_raw(self, raw: str) -> None:
        try:
            job = json.loads(raw)
        except ValueError:
            logger.warning("[vault] job خراب رد شد")
            return
        self.busy_job = str(job.get("job_id") or "")
        try:
            await self.handle(job)
        finally:
            # هیچ مسیری نباید قفل آهنگ رو نگه داره (heartbeat تمدیدش می‌کنه)
            if self.busy_key:
                await self._release(self.busy_key)
            self.busy_job = ""

    async def notify(self, payload: dict) -> bool:
        import httpx

        ok = bool(payload.get("ok"))
        self.stats["done" if ok else "fail"] += 1
        url = await self._cfg("VAULT_DONE_URL", "vault:done_url", DEFAULT_DONE_URL)
        secret = await self._cfg("VAULT_SHARED_SECRET", "vault:secret")
        if not secret:
            logger.error("[vault] VAULT_SHARED_SECRET / vault:secret نیست؛ نتیجه به Dash AI نمی‌رسه")
            return False
        for i in range(3):
            try:
                async with httpx.AsyncClient(timeout=30) as c:
                    res = await c.post(url, json={**payload, "worker": self.name}, headers={"X-Vault-Secret": secret})
                if res.status_code < 500:
                    if res.status_code != 200:
                        logger.warning(f"[vault] done → {res.status_code}")
                    return res.status_code == 200
            except Exception as e:
                logger.warning(f"[vault] done: {type(e).__name__}")
            await asyncio.sleep(3 * (i + 1))
        return False

    async def _existing(self, key: str) -> Optional[int]:
        if not key or key.startswith("|"):
            return None
        try:
            mid = await self.r.hget(K2M_KEY, key)
        except Exception:
            mid = None
        return int(mid) if mid else None

    async def _acquire(self, key: str, job_id: str) -> tuple[bool, Optional[int]]:
        """قفل آهنگ. (True, None) یعنی خودمون دانلود کنیم؛ (False, mid) یعنی ورکر دیگه
        همین آهنگ رو گذاشت و mid رو برمی‌گردونیم؛ (True, None) بعد از مهلت هم یعنی خودمون."""
        if not key or key.startswith("|"):
            return True, None
        lk = LOCK_PREFIX + key
        waited = 0.0
        while True:
            try:
                if await self.r.set(lk, f"{self.name}:{job_id}", nx=True, ex=LOCK_TTL):
                    self.busy_key = key
                    self._busy_holder = f"{self.name}:{job_id}"
                    mid = await self._existing(key)  # شاید همین الان یکی دیگه تمومش کرده باشه
                    if mid:
                        # آهنگ از قبل تو انباره: قفلی که همین الان گرفتیم رو
                        # همون‌جا آزاد کن، وگرنه busy_key می‌مونه و heartbeat
                        # قفل رو برای همیشه تمدید می‌کنه (دانلود بعدی ۸ دقیقه
                        # منتظر می‌مونه و ممکنه تکراری پست کنه).
                        await self._release(key)
                        return False, mid
                    return True, None
            except Exception:
                self.busy_key = ""
                self._busy_holder = ""
                return True, None  # Redis در دسترس نیست: بی‌قفل ادامه (Dash تکراری رو خودش حذف می‌کنه)
            mid = await self._existing(key)
            if mid:
                return False, mid
            try:  # قفل مالِ همین job از ورکرِ مُرده‌ست (job برگشته به صف): تصاحبش کن
                holder = await self.r.get(lk) or ""
            except Exception:
                holder = ""
            if holder.endswith(f":{job_id}"):
                await self.r.set(lk, f"{self.name}:{job_id}", ex=LOCK_TTL)
                self.busy_key = key
                self._busy_holder = f"{self.name}:{job_id}"
                mid = await self._existing(key)
                if mid:
                    await self._release(key)
                    return False, mid
                return True, None
            if waited >= LOCK_WAIT_MAX:
                return True, None
            await asyncio.sleep(LOCK_POLL)
            waited += LOCK_POLL

    async def _release(self, key: str):
        if self.busy_key and self.busy_key == key:
            holder = self._busy_holder
            self.busy_key = ""
            self._busy_holder = ""
            try:
                # فقط قفل خودمون رو پاک کن: اگه قفل ما منقضی شده و ورکر
                # دیگه‌ای گرفته‌تش، حذفش یعنی پست تکراری هم‌زمان.
                if holder:
                    current = await self.r.get(LOCK_PREFIX + key) or ""
                    if current != holder:
                        return
                await self.r.delete(LOCK_PREFIX + key)
            except Exception:
                pass

    async def handle(self, job: dict):
        from bot.config import settings

        job_id = str(job.get("job_id") or "")
        if not job_id:
            return
        base = {"job_id": job_id}
        if time.time() - float(job.get("ts", 0)) / 1000 > JOB_MAX_AGE:
            await self.notify({**base, "ok": False, "error": "stale job"})
            return
        vault = await self._cfg("VAULT_CHAT_ID", "vault:chat_id")
        if not vault:
            await self.notify({**base, "ok": False, "error": "no vault chat id"})
            return
        key = str(job.get("key") or "")
        # قبلاً تو انبار گذاشته شده؟ (Dash AI و همین ماژول key→message_id رو تو vault:k2m نگه می‌دارن)
        mid = await self._existing(key)
        if mid:
            await self.notify({**base, "ok": True, "existing": True, "message_id": mid})
            return
        mine, mid = await self._acquire(key, job_id)
        if not mine:
            try:
                logger.info(f"[vault] job {job_id}: همین آهنگ رو ورکر دیگه گذاشت → پیام {mid}")
                await self.notify({**base, "ok": True, "existing": True, "message_id": mid})
            finally:
                await self._release(key)
            return

        out_dir = Path(settings.TEMP_DIR) / "vault" / job_id
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            info, err = await download_audio(job, out_dir)
            if not info:
                await self.notify({**base, "ok": False, "error": err or "download failed"})
                return
            path = Path(info["filepath"])
            if path.stat().st_size > max_audio_mb() * 1024 * 1024:
                await self.notify({**base, "ok": False, "error": "too big"})
                return
            title = clean_name(job.get("title") or info.get("title") or path.stem, 200)
            performer = clean_name(job.get("performer") or info.get("uploader") or "", 200)
            thumbs = sorted(out_dir.glob("*.jpg"))
            thumb = await _make_thumb(thumbs[0] if thumbs else None, out_dir)
            duration = int(float(info.get("duration") or 0)) or None
            src_url = info.get("webpage_url") or (job.get("url") if str(job.get("url", "")).startswith("http") else "")
            fname = audio_filename(title, performer)
            try:
                msg = await self.bot.send_audio(
                    chat_id=int(vault),
                    audio=_input_file(self.bot, path, fname),
                    title=title or None, performer=performer or None, duration=duration,
                    thumbnail=_input_file(self.bot, thumb) if thumb else None,
                    caption=src_url or None,
                    request_timeout=300,
                )
            except Exception as e1:
                if "BadRequest" not in type(e1).__name__:
                    raise
                logger.warning(f"[vault] send_audio {job_id}: {str(e1)[:200]} → بدون کاور/کپشن دوباره")
                msg = await self.bot.send_audio(
                    chat_id=int(vault),
                    audio=_input_file(self.bot, path, fname),
                    title=(title or "")[:64] or None, performer=(performer or "")[:64] or None,
                    request_timeout=300,
                )
            a = getattr(msg, "audio", None)
            if key and not key.startswith("|"):
                try:
                    await self.r.hset(K2M_KEY, key, str(msg.message_id))
                except Exception:
                    pass
            await self.notify({
                **base, "ok": True, "message_id": msg.message_id,
                "file_unique_id": getattr(a, "file_unique_id", "") or "", "file_id": getattr(a, "file_id", "") or "",
                "file_name": getattr(a, "file_name", "") or "", "duration": getattr(a, "duration", None) or duration or 0,
                "title": title, "performer": performer, "url": src_url or "",
            })
            logger.info(f"[vault] job {job_id} → پیام {msg.message_id} تو انبار")
        except Exception as e:
            logger.warning(f"[vault] job {job_id}: {type(e).__name__}: {str(e)[:150]}")
            await self.notify({**base, "ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"})
        finally:
            await self._release(key)
            shutil.rmtree(out_dir, ignore_errors=True)


def _input_file(bot, path, filename: Optional[str] = None):
    """LiteFile برای LiteBot (VAULT_ONLY)، وگرنه FSInputFileِ aiogram."""
    fc = getattr(bot, "file_cls", None)
    if fc is not None:
        return fc(str(path), filename)
    from aiogram.types import FSInputFile
    return FSInputFile(str(path), filename=filename) if filename else FSInputFile(str(path))


def _is_transient_redis(e: Exception) -> bool:
    n = type(e).__name__
    return n in ("TimeoutError", "ConnectionError", "BusyLoadingError") or "Timeout reading" in str(e) \
        or "Connection closed" in str(e) or "Connection reset" in str(e)


def _keepalive_opts() -> dict:
    import socket as _s
    opts = {}
    for name, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 20), ("TCP_KEEPCNT", 3)):
        c = getattr(_s, name, None)
        if c is not None:
            opts[c] = val
    return opts


def _flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def worker_name() -> str:
    """اسم پایدار ورکر: VAULT_WORKER_NAME، وگرنه hostname (رو Wispbyte ثابته)."""
    import socket as _s
    return _env("VAULT_WORKER_NAME") or (_s.gethostname() or "worker")


def clean_worker_name(s: str) -> str:
    import re
    return (re.sub(r"[^A-Za-z0-9_.-]+", "-", str(s or "")).strip("-") or "worker")[:40]


def start(bot) -> Optional[asyncio.Task]:
    """از main() بات صدا زده می‌شه؛ task پس‌زمینه برمی‌گردونه (یا None اگه خاموش/بدون Redis باشه)."""
    if not enabled():
        logger.info("صف NightNote Vault خاموشه (VAULT_JOBS_ENABLED=0)")
        return None
    from bot.config import settings

    url = _env("VAULT_REDIS_URL") or settings.REDIS_URL
    if not url or "localhost" in url or "127.0.0.1" in url:
        logger.info("صف NightNote Vault: REDIS_URL ابری ست نشده؛ غیرفعال")
        return None
    return asyncio.create_task(VaultJobs(bot, url).run(), name="vault-jobs")


# ───────────── آینه‌ی آهنگ‌های دانلودشده توسط کاربرها به انبار ─────────────
MIRROR_SET = "vault:mirrored"  # file_unique_id ها و کلید «خواننده|عنوان» نرمال‌شده
MIRROR_MIN_SEC = 45
MIRROR_MAX_SEC = 15 * 60
_mirror_redis = weakref.WeakKeyDictionary()  # event loop → کلاینت Redis
_mirror_cfg: dict[str, tuple[float, str]] = {}


def mirror_enabled() -> bool:
    return os.environ.get("VAULT_MIRROR_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def norm_key(performer: str, title: str) -> str:
    import re
    def n(s: str) -> str:
        s = re.sub(r"\(.*?\)|\[.*?\]", " ", str(s or "").lower())
        s = re.sub(r"\b(official|audio|video|lyrics?|music|hd|hq|remaster(ed)?)\b", " ", s)
        return re.sub(r"[\W_]+", "", s)
    return f"k:{n(performer)}|{n(title)}"


def content_key(content_id) -> Optional[str]:
    """کلید تکراری انبار برای محتوای واقعی (yt:<id> / sha1:<hash>)؛ None اگه نبود."""
    c = str(content_id or "").strip()
    return f"c:{c[:120]}" if c else None


# پست‌هایی که فایلشون اشتباه بود (تطبیق غلط اسپاتیفای، تست زنده 2026-12-16): هیچ‌وقت
# «دوباره استفاده» نشن؛ با VAULT_PURGE_POSTS هم می‌شه اضافه کرد (اعداد با کاما)
BAD_VAULT_POSTS = ("595", "596", "604")


def purged_posts() -> set[str]:
    extra = {x.strip() for x in (os.environ.get("VAULT_PURGE_POSTS") or "").split(",") if x.strip().isdigit()}
    return set(BAD_VAULT_POSTS) | extra


async def purge_bad_posts(bot, ids=None) -> int:
    """یه بار بعد از بالا اومدن: پست‌های BAD_VAULT_POSTS رو از کانال انبار پاک می‌کنه و هر
    کلید vault:post که بهشون اشاره داره رو حذف. با vault:purged تکرار نمی‌شه. خطا بالا نمی‌ده."""
    done = 0
    try:
        r = await _mirror_r()
        if r is None:
            return 0
        vault = await _vault_chat(r)
        if ids:  # درخواست صریح ادمین (selftest vault_purge): همین‌ها، حتی اگه قبلاً ثبت شده باشن
            todo, already = {str(int(x)) for x in ids}, set()
        else:
            todo = purged_posts()
            try:
                already = set(await r.smembers("vault:purged") or [])
            except Exception:
                already = set()
        try:
            mapping = await r.hgetall(VPOST_KEY) or {}
            stale = [k for k, v in mapping.items() if str(v) in todo]
            if stale:
                await r.hdel(VPOST_KEY, *stale)
                legacy = [k[2:] for k in stale if k.startswith("k:")] + [k for k in stale if k.startswith("u:")]
                if legacy:
                    await r.srem(MIRROR_SET, *legacy)
                logger.info(f"[vault] {len(stale)} کلید کش پست‌های اشتباه حذف شد")
        except Exception as e:
            logger.warning(f"[vault] پاک‌کردن کلیدهای پست اشتباه: {type(e).__name__}")
        for mid in sorted(todo - already):
            ok = False
            if vault:
                try:
                    ok = bool(await bot.delete_message(int(vault), int(mid)))
                except Exception as e:
                    # پست قبلاً پاک شده یا ربات اجازه نداره: دیگه تلاش نکن، فقط ثبت کن
                    logger.warning(f"[vault] حذف پست {mid}: {type(e).__name__}: {str(e)[:100]}")
            with contextlib.suppress(Exception):
                await r.sadd("vault:purged", mid)
            logger.info(f"[vault] پست اشتباه {mid} {'حذف شد' if ok else 'حذف نشد (ثبت شد که دیگه استفاده نشه)'}")
            done += int(ok)
    except Exception as e:
        logger.warning(f"[vault] purge_bad_posts: {type(e).__name__}")
    return done


def is_song(audio, title: str, performer: str) -> bool:
    """فقط آهنگ: فایل صوتیِ تلگرام با مدت معقول و عنوان؛ ویس/پادکست طولانی/صدای کوتاه رد می‌شه."""
    if audio is None or not (title or getattr(audio, "title", None)):
        return False
    d = getattr(audio, "duration", None) or 0
    return d == 0 or MIRROR_MIN_SEC <= d <= MIRROR_MAX_SEC


async def _mirror_r():
    # کلاینت Redis به لوپ asyncio‌ای که توش ساخته شده وابسته‌ست؛ thread دانلود/ارسال
    # (LITE_MODE) لوپ جدا داره، پس هر لوپ کلاینت خودش رو می‌گیره (وگرنه RuntimeError)
    try:
        _lk = asyncio.get_running_loop()
    except RuntimeError:
        return None
    cli = _mirror_redis.get(_lk)
    if cli is None:
        import redis.asyncio as aioredis
        from bot.config import settings
        url = _env("VAULT_REDIS_URL") or settings.REDIS_URL
        if not url or "localhost" in url or "127.0.0.1" in url:
            return None
        from redis.asyncio.retry import Retry
        from redis.backoff import ExponentialBackoff
        from redis.exceptions import ConnectionError as _RCE, TimeoutError as _RTE
        # Upstash اتصال بیکار رو می‌بنده: بدون timeout/health-check اولین آینه بعد از
        # چند دقیقه بیکاری یا گیر می‌کرد یا ConnectionError می‌داد و پست انبار گم می‌شد
        # timeout کوتاه: اگه Redis در دسترس نبود، پست انبار با چند ثانیه تأخیر (بدون تشخیص تکراری)
        # بره، نه این‌که دقیقه‌ها معطل بمونه
        kw = dict(decode_responses=True, socket_timeout=10, socket_connect_timeout=6,
                  socket_keepalive=True, health_check_interval=25,
                  retry=Retry(ExponentialBackoff(cap=2, base=0.5), 1), retry_on_error=[_RCE, _RTE])
        ka = _keepalive_opts()
        if ka:
            kw["socket_keepalive_options"] = ka
        cli = aioredis.from_url(url, **kw)
        _mirror_redis[_lk] = cli
    return cli


def _reset_mirror_r() -> None:
    try:
        _mirror_redis.pop(asyncio.get_running_loop(), None)
    except RuntimeError:
        _mirror_redis.clear()


LAST_POST_KEY = "vault:last_post"  # selftest: آخرین پست انبار (TTL ۱ ساعت)
VPOST_KEY = "vault:post"  # hash: «u:<file_unique_id>» / «k:<خواننده|عنوان>» → message_id پست انبار
CAPTION_MAX = 1024


def _media_of(message):
    """(نوع, شیء مدیا) پیام تلگرام؛ (None, None) اگه مدیا نداشت."""
    for kind in ("audio", "video", "animation", "document", "video_note"):
        obj = getattr(message, kind, None)
        if obj:
            return kind, obj
    photos = getattr(message, "photo", None)
    if photos:
        return "photo", photos[-1]
    return None, None


def _fmt_duration(sec) -> str:
    try:
        sec = int(sec or 0)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s_ = divmod(rem, 60)
    return f"{h}:{m:02d}:{s_:02d}" if h else f"{m}:{s_:02d}"


def tehran_now(ts: Optional[float] = None) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), ZoneInfo("Asia/Tehran"))
    return dt.strftime("%Y-%m-%d %H:%M") + " (تهران)"


def user_line(info: dict) -> str:
    import html as _h
    try:
        uid = int(info.get("user_id") or 0)
    except (TypeError, ValueError):
        uid = 0
    parts = [f"<code>{uid}</code>"]
    if info.get("username"):
        parts.append("@" + _h.escape(str(info["username"]).lstrip("@"))[:40])
    name = " ".join(str(x) for x in (info.get("first_name"), info.get("last_name")) if x).strip()
    if name:
        parts.append(_h.escape(name)[:80])
    return " · ".join(parts)


def build_vault_caption(info: dict, max_len: int = CAPTION_MAX) -> str:
    """کپشن کامل پست انبار (HTML): کاربر درخواست‌دهنده (آیدی/یوزرنیم/نام)،
    لینک منبع، سایت، عنوان، کیفیت/فرمت، حجم، مدت، زمان (تهران). همیشه ≤ max_len
    (اول عنوان و بعد لینک کوتاه می‌شن؛ بقیه‌ی فیلدها هیچ‌وقت حذف نمی‌شن)."""
    import html as _h

    icon = {"audio": "🎵", "photo": "🖼", "document": "📦"}.get(info.get("kind") or "", "🎬")
    title = str(info.get("title") or "").strip() or "بدون عنوان"
    url = str(info.get("url") or "").strip()
    meta = []
    if info.get("site"):
        meta.append(f"🌐 {_h.escape(str(info['site']))[:40]}")
    q = " / ".join(str(x) for x in (info.get("quality"), info.get("fmt")) if x)
    if q:
        meta.append(f"🎚 {_h.escape(q)[:40]}")
    try:
        mb = float(info.get("size_mb") or 0)
    except (TypeError, ValueError):
        mb = 0
    if mb > 0:
        meta.append(f"📦 {mb:.1f} MB")
    d = _fmt_duration(info.get("duration"))
    if d:
        meta.append(f"⏱ {d}")
    tail = (
        f"👤 {user_line(info)}\n"
        + (" · ".join(meta) + "\n" if meta else "")
        + f"🕒 {_h.escape(info.get('when') or tehran_now())}"
    )
    if info.get("reuse"):
        tail += "\n♻️ از کش"

    def assemble(t: str, u: str) -> str:
        link = f"🔗 {_h.escape(u)}\n" if u else ""
        return f"{icon} <b>{_h.escape(t)}</b>\n{link}{tail}"

    cap = assemble(title, url)
    while len(cap) > max_len and len(title) > 21:
        title = title[: max(20, len(title) - (len(cap) - max_len) - 2)].rstrip() + "…"
        cap = assemble(title, url)
    while len(cap) > max_len and len(url) > 41:
        url = url[: max(40, len(url) - (len(cap) - max_len) - 2)] + "…"
        cap = assemble(title, url)
    return cap[:max_len]


def reuse_text(info: dict) -> str:
    import html as _h
    return f"♻️ دوباره (از کش) فرستاده شد به: {user_line(info)}\n🕒 {_h.escape(info.get('when') or tehran_now())}"


async def _vault_chat(r) -> str:
    vault = _env("VAULT_CHAT_ID")
    if not vault and r is not None:
        hit = _mirror_cfg.get("chat")
        if hit and time.time() - hit[0] < 300:
            vault = hit[1]
        else:
            try:
                vault = await r.get("vault:chat_id") or ""
                _mirror_cfg["chat"] = (time.time(), vault)
            except Exception as e:
                _reset_mirror_r()
                if not hit:
                    raise
                logger.warning(f"[vault] Redis برای کانال انبار در دسترس نبود ({type(e).__name__})؛ مقدار قبلی")
                vault = hit[1]  # مقدار قبلی (کانال انبار عوض نمی‌شه)
    return vault or ""


async def enrich_user(bot, info: dict) -> dict:
    """نام/نام‌خانوادگی/یوزرنیم فعلی کاربر رو از تلگرام (getChat) پر می‌کنه."""
    if info.get("_enriched"):
        return info
    try:
        ch = await bot.get_chat(int(info.get("user_id") or 0))
        info["username"] = getattr(ch, "username", None) or info.get("username")
        info["first_name"] = getattr(ch, "first_name", None) or info.get("first_name")
        info["last_name"] = getattr(ch, "last_name", None) or info.get("last_name")
    except Exception:
        pass
    info["_enriched"] = True
    return info


def info_from_tg_user(user, **extra) -> dict:
    """info از یه aiogram User (کسی که دکمه رو زده/لینک رو فرستاده)."""
    d = {
        "user_id": getattr(user, "id", 0),
        "username": getattr(user, "username", None),
        "first_name": getattr(user, "first_name", None),
        "last_name": getattr(user, "last_name", None),
        "_enriched": True,
    }
    d.update(extra)
    return d


async def mirror_media(bot, message, info: Optional[dict] = None) -> bool:
    """بعد از ارسال موفق به کاربر: یه کپی (با file_id، بدون آپلود دوباره) با کپشن
    کامل اطلاعات تو کانال انبار. اگه همین فایل (یا همین آهنگ) قبلاً تو انبار پست
    شده، به‌جای پست تکراری یه ریپلای «دوباره فرستاده شد به …» زیر همون پست.
    ۱۸+ هیچ‌وقت. هیچ‌وقت خطا بالا نمی‌ده."""
    info = dict(info or {})
    try:
        if not mirror_enabled() or message is None:
            return False
        from utils.adult_sites import is_adult_url
        if info.get("adult") or (info.get("url") and is_adult_url(str(info["url"]))):
            return False
        kind, media = _media_of(message)
        if not media:
            return False
        info["kind"] = kind
        title = info.get("title") or getattr(media, "title", "") or ""
        performer = info.get("performer") or getattr(media, "performer", "") or ""
        if kind == "audio" and not is_song(media, title, performer):
            return False
        if not info.get("duration"):
            info["duration"] = getattr(media, "duration", None)
        if not info.get("size_mb") and getattr(media, "file_size", None):
            info["size_mb"] = media.file_size / (1024 * 1024)
        if not info.get("fmt"):
            mime = getattr(media, "mime_type", None) or ("image/jpeg" if kind == "photo" else "")
            info["fmt"] = mime.split("/")[-1] if mime else kind
        if not info.get("title"):
            info["title"] = (f"{performer} - {title}" if performer and title else title) or getattr(media, "file_name", "") or ""
        info.setdefault("when", tehran_now())
        r = await _mirror_r()
        vault = await _vault_chat(r)
        if not vault or str(message.chat.id) == str(vault):
            return False
        # فقط «همون فایل» دوباره استفاده می‌شه: file_unique_id تلگرام یا شناسه‌ی محتوای
        # واقعی (yt:<id>/sha1 که مرحله‌ی دانلود داده). قبلاً کلید «خواننده|عنوان» هم بود؛
        # برای اسپاتیفای که تگ‌ها از متادیتای اسپاتیفاییه، یه فایلِ درست‌شده (تطبیق جدید)
        # زیر پست قدیمیِ اشتباه «دوباره استفاده» ثبت می‌شد (پست‌های 595/596)
        keys = [f"u:{media.file_unique_id}"]
        cid_key = content_key(info.get("content_id"))
        if cid_key:
            keys.append(cid_key)
        legacy = [f"u:{media.file_unique_id}"]
        await enrich_user(bot, info)
        cid = int(vault)
        posted = []
        if r is not None:
            try:
                posted = await r.hmget(VPOST_KEY, keys)
            except Exception as e:
                # Redis در دسترس نیست: پست انبار گم نشه (فقط تشخیص تکراری از دست می‌ره)
                logger.warning(f"[vault] Redis برای تشخیص تکراری در دسترس نبود: {type(e).__name__}")
                _reset_mirror_r()
                r = None
        if r is not None:
            post_id = next((p for p in posted if p and str(p) not in purged_posts()), None)
            if post_id:
                await bot.send_message(
                    cid, reuse_text(info), parse_mode="HTML",
                    reply_to_message_id=int(post_id), disable_notification=True,
                    allow_sending_without_reply=True,
                )
                logger.info(f"[vault] استفاده‌ی دوباره ثبت شد (پست {post_id})")
                return True
            _was_bad = any(p and str(p) in purged_posts() for p in posted)
            if kind == "audio" and not _was_bad and any(await r.smismember(MIRROR_SET, legacy)):
                # پستِ قدیمیِ قبل از این نسخه (message_id نداریم): مثل قبل تکراری نذار
                return False
        caption = build_vault_caption(info)
        kw = dict(caption=caption, parse_mode="HTML", disable_notification=True)
        if kind == "audio":
            sent = await bot.send_audio(cid, media.file_id, title=clean_name(title) or None,
                                        performer=clean_name(performer) or None,
                                        duration=getattr(media, "duration", None) or None, **kw)
        elif kind == "video":
            sent = await bot.send_video(cid, media.file_id, supports_streaming=True, **kw)
        elif kind == "animation":
            sent = await bot.send_animation(cid, media.file_id, **kw)
        elif kind == "photo":
            sent = await bot.send_photo(cid, media.file_id, **kw)
        elif kind == "video_note":
            # پیام ویدیویی گرد کپشن نمی‌گیره: اطلاعات به‌صورت ریپلای
            sent = await bot.send_video_note(cid, media.file_id, disable_notification=True)
            await bot.send_message(cid, caption, parse_mode="HTML", reply_to_message_id=sent.message_id,
                                   disable_notification=True)
        else:
            sent = await bot.send_document(cid, media.file_id, **kw)
        if r is not None and sent is not None:
            try:
                await r.hset(VPOST_KEY, mapping={k: str(sent.message_id) for k in keys})
                if kind == "audio":
                    await r.sadd(MIRROR_SET, *legacy)
            except Exception as e:
                logger.warning(f"[vault] ثبت پست {sent.message_id} تو Redis ناموفق: {type(e).__name__}")
                _reset_mirror_r()
        logger.info(f"[vault] {kind} به انبار رفت (پست {getattr(sent, 'message_id', '?')})")
        if r is not None and sent is not None:
            # برای selftest: آخرین پست انبار (فقط غیر ۱۸+؛ کپشنی که تلگرام برگردوند)، ۱ ساعت
            try:
                await r.set(LAST_POST_KEY, json.dumps({
                    "message_id": sent.message_id,
                    "caption": getattr(sent, "caption", None) or caption,
                    "ts": int(time.time()),
                }, ensure_ascii=False), ex=3600)
            except Exception:
                pass
        return True
    except Exception as e:
        if type(e).__name__ in ("ConnectionError", "TimeoutError"):
            _reset_mirror_r()
        logger.warning(f"[vault] آینه ناموفق: {type(e).__name__}: {str(e)[:150]}")
        return False


_BG_TASKS: set = set()


def mirror_media_bg(bot, message, info: Optional[dict] = None) -> None:
    """نسخه‌ی پس‌زمینه تا ارسال به کاربر معطل نشه (رفرنس تسک نگه داشته می‌شه تا GC نشه)."""
    try:
        t = asyncio.get_running_loop().create_task(mirror_media(bot, message, info))
        _BG_TASKS.add(t)
        t.add_done_callback(_BG_TASKS.discard)
    except Exception:
        pass


MIRROR_WAIT_SEC = 45


async def mirror_media_now(bot, message, info: Optional[dict] = None, timeout: float = MIRROR_WAIT_SEC) -> bool:
    """نسخه‌ی await‌شده برای thread دانلود/ارسال (LITE_MODE): لوپ اون thread با
    run_until_complete فقط تا آخر همون جاب می‌چرخه، پس تسک پس‌زمینه تا جاب بعدی
    معطل می‌موند (پست انبار دیر/با Redis کهنه). حداکثر timeout ثانیه؛ هیچ‌وقت خطا بالا نمی‌ده."""
    try:
        return await asyncio.wait_for(mirror_media(bot, message, info), timeout)
    except Exception as e:
        logger.warning(f"[vault] آینه تموم نشد: {type(e).__name__}")
        return False


async def mirror_audio(bot, message, title: str = "", performer: str = "", info: Optional[dict] = None) -> bool:
    """سازگاری: فقط آهنگ واقعی (is_song) → mirror_media."""
    if message is None or getattr(message, "audio", None) is None:
        return False
    info = dict(info or {})
    info.setdefault("title", title)
    info.setdefault("performer", performer)
    return await mirror_media(bot, message, info)


def mirror_audio_bg(bot, message, title: str = "", performer: str = "", info: Optional[dict] = None) -> None:
    try:
        asyncio.get_running_loop().create_task(mirror_audio(bot, message, title, performer, info))
    except Exception:
        pass
