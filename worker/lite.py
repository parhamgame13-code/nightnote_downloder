"""
حالت سبک (LITE_MODE) برای سرورهای کم‌رم (مثلاً ۵۱۲ مگ):
به‌جای Celery worker + beat + Redis، تسک‌ها داخل همون پروسه‌ی بات و روی
threadهای جدا اجرا می‌شن.

- task.delay / task.apply_async -> صف داخلی (ThreadPool)؛ countdown با Timer
- هر صف thread خودش رو داره: download جدا، upload (ارسال) جدا، default جدا
  (audit 21: قبلاً download+upload روی یه thread سریال بودن و ارسال‌ها
  پشت همه‌ی دانلودها می‌موندن؛ حالا هر ترک به محض دانلود شدن ارسالش شروع
  می‌شه و موازی با دانلود بعدی پیش می‌ره. ارسال تک‌thread و FIFO می‌مونه
  تا ترتیب ترک‌های پلی‌لیست به‌هم نریزه و آپلودها همزمان روی RAM/شبکه
  فشار نیارن؛ تعداد ارسال‌های در انتظار+در حال انجام با سمافور محدوده
  (پیش‌فرض ۳) تا اگه آپلود کند بود فایل‌ها بی‌نهایت روی دیسک جمع نشن -
  دانلود بعدی تا خالی شدن یه اسلات ارسال صبر می‌کنه (backpressure).
  لغو مثل قبل با وضعیت CANCELLED تو دیتابیسه و تسک ارسال قبل از فرستادن
  چکش می‌کنه، پس ارسال‌های صف‌شده‌ی لغوشده هم ارسال نمی‌شن.)
- هر thread لوپ asyncio و نمونه‌ی Bot خودش رو داره (aiohttp session بین لوپ‌ها شریک نمی‌شه)
- concurrency (سقف دانلود همزمان) بدون Redis، با قفل داخل حافظه
- beat_schedule با یه thread زمان‌بند ساده اجرا می‌شه
- revoke کاری نمی‌کنه؛ لغو با وضعیت CANCELLED تو دیتابیس انجام می‌شه

فعال‌سازی: LITE_MODE=1 (run_all.py هم worker/beat/redis رو بالا نمیاره).
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from loguru import logger

_installed = False
_executors: dict[str, ThreadPoolExecutor] = {}


def enabled() -> bool:
    return os.environ.get("LITE_MODE", "").strip().lower() in ("1", "true", "yes", "on")


# ---------- Bot مخصوص هر thread ----------
class _ThreadLocalBot:
    """پراکسی worker.tasks.bot: هر thread نمونه‌ی Bot مخصوص خودش رو می‌سازه."""

    def __init__(self):
        object.__setattr__(self, "_local", threading.local())

    def _get(self):
        local = object.__getattribute__(self, "_local")
        b = getattr(local, "bot", None)
        if b is None:
            from aiogram import Bot
            from bot.config import settings, build_bot_session
            from bot.premium_emoji_middleware import PremiumEmojiRequestMiddleware
            from utils.button_style import ButtonStyleFallbackMiddleware

            b = Bot(token=settings.BOT_TOKEN, session=build_bot_session())
            b.session.middleware(PremiumEmojiRequestMiddleware())
            b.session.middleware(ButtonStyleFallbackMiddleware())
            local.bot = b
        return b

    def __getattr__(self, name):
        return getattr(self._get(), name)

    def __bool__(self):
        return True


# ---------- concurrency بدون Redis ----------
def _patch_concurrency():
    from worker import concurrency

    lock = threading.Lock()
    active: dict[str, float] = {}
    stale_after = getattr(concurrency, "_STALE_AFTER_SECONDS", 3 * 3600)

    def _evict():
        now = time.time()
        for k in [k for k, t in active.items() if now - t > stale_after]:
            active.pop(k, None)

    def try_acquire(job_id, limit):
        if limit <= 0:
            return True
        with lock:
            _evict()
            key = str(job_id)
            if key in active:
                return True
            if len(active) >= limit:
                return False
            active[key] = time.time()
            return True

    def release(job_id):
        with lock:
            active.pop(str(job_id), None)

    def active_count():
        with lock:
            _evict()
            return len(active)

    concurrency.try_acquire = try_acquire
    concurrency.release = release
    concurrency.active_count = active_count


# ---------- اجرای تسک‌ها ----------
def _max_pending_sends() -> int:
    try:
        return max(1, int(os.environ.get("LITE_MAX_PENDING_SENDS", "3")))
    except ValueError:
        return 3


# سقف ارسال‌های در انتظار+در حال انجام (backpressure روی دیسک)
_send_slots = threading.BoundedSemaphore(_max_pending_sends())


def _executor_for(queue: str) -> ThreadPoolExecutor:
    # download و upload executor جدا دارن تا ارسال پشت دانلودها نمونه؛
    # هر دو تک‌worker: دانلود به‌خاطر RAM سرور سبک، ارسال به‌خاطر حفظ
    # ترتیب FIFO ترک‌ها و فشار نیاوردن همزمان روی آپلود.
    name = queue if queue in ("download", "upload") else "default"
    ex = _executors.get(name)
    if ex is None:
        ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"lite-{name}")
        _executors[name] = ex
    return ex


def _run_task(task, args, kwargs, task_id):
    try:
        res = task.apply(args=args, kwargs=kwargs, task_id=task_id)
        if res.failed():
            logger.error(f"[lite] تسک {task.name} خطا داد: {res.result!r}")
    except Exception as e:  # pragma: no cover
        logger.exception(f"[lite] تسک {task.name} کرش کرد: {e}")


def _run_send_task(task, args, kwargs, task_id):
    try:
        _run_task(task, args, kwargs, task_id)
    finally:
        _send_slots.release()


def _submit(task, args=None, kwargs=None, countdown=None, eta=None, **_):
    args = tuple(args or ())
    kwargs = dict(kwargs or {})
    task_id = str(uuid.uuid4())
    queue = getattr(task, "queue", None) or "default"

    def go():
        if queue == "upload":
            # backpressure: اگه ارسال‌ها عقب افتادن، dispatchکننده
            # (معمولاً thread دانلود، بعد از تموم شدن دانلود) تا خالی
            # شدن اسلات صبر می‌کنه تا فایل‌ها روی دیسک جمع نشن. از خودِ
            # thread ارسال صدا زده بشه صبر نمی‌کنیم (deadlock تک‌worker).
            if not threading.current_thread().name.startswith("lite-upload"):
                _send_slots.acquire()
                _executor_for(queue).submit(_run_send_task, task, args, kwargs, task_id)
                return
        _executor_for(queue).submit(_run_task, task, args, kwargs, task_id)

    delay = 0.0
    if countdown:
        delay = float(countdown)
    elif eta is not None:
        try:
            from datetime import datetime, timezone
            now = datetime.now(eta.tzinfo or timezone.utc) if eta.tzinfo else datetime.now()
            delay = max(0.0, (eta - now).total_seconds())
        except Exception:
            delay = 0.0
    if delay > 0:
        t = threading.Timer(delay, go)
        t.daemon = True
        t.start()
    else:
        go()
    return SimpleNamespace(id=task_id)


def _patch_tasks():
    from worker.celery_app import celery_app
    import worker.tasks as tasks_mod

    tasks_mod.bot = _ThreadLocalBot()

    for name, task in list(celery_app.tasks.items()):
        if not name.startswith("worker.tasks."):
            continue

        def _delay(*a, __t=task, **kw):
            return _submit(__t, a, kw)

        def _apply_async(args=None, kwargs=None, __t=task, **opts):
            return _submit(__t, args, kwargs, **opts)

        task.delay = _delay
        task.apply_async = _apply_async

    try:
        celery_app.control.revoke = lambda *a, **k: None
    except Exception:
        pass


# ---------- زمان‌بند (جای Celery beat) ----------
def _start_scheduler():
    from worker.celery_app import celery_app

    entries = []
    for key, spec in (celery_app.conf.beat_schedule or {}).items():
        task = celery_app.tasks.get(spec["task"])
        if task is None:
            continue
        sched = spec["schedule"]
        entries.append({"key": key, "task": task, "sched": sched, "last": time.time()})

    def loop():
        from celery.schedules import crontab
        from datetime import datetime, timezone

        last_cron_minute: dict[str, str] = {}
        while True:
            now = time.time()
            for e in entries:
                s = e["sched"]
                try:
                    if isinstance(s, (int, float)):
                        if now - e["last"] >= float(s):
                            e["last"] = now
                            _submit(e["task"])
                    elif isinstance(s, crontab):
                        dt = datetime.now(timezone.utc)
                        stamp = dt.strftime("%Y%m%d%H%M")
                        if (
                            dt.minute in s.minute and dt.hour in s.hour
                            and last_cron_minute.get(e["key"]) != stamp
                        ):
                            last_cron_minute[e["key"]] = stamp
                            _submit(e["task"])
                    elif hasattr(s, "run_every"):
                        if now - e["last"] >= s.run_every.total_seconds():
                            e["last"] = now
                            _submit(e["task"])
                except Exception as ex:
                    logger.warning(f"[lite] زمان‌بند {e['key']}: {ex}")
            time.sleep(20)

    t = threading.Thread(target=loop, name="lite-beat", daemon=True)
    t.start()


def install():
    """یک بار، قبل از polling، تو پروسه‌ی بات صدا زده می‌شه."""
    global _installed
    if _installed or not enabled():
        return
    _patch_concurrency()
    _patch_tasks()
    _start_scheduler()
    _installed = True
    logger.info("🪶 LITE_MODE فعاله: تسک‌ها داخل پروسه‌ی بات اجرا می‌شن (بدون Celery/Redis)")
