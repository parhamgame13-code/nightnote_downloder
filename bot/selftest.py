"""
تست end-to-end از راه دور بدون این‌که کسی تو تلگرام پیام بده (برای چک بعد از انتقال سرور).

یه job JSON تو لیست Redis «nn:selftest» (همون Redis ابریِ صف Vault) گذاشته می‌شه:
    {"url": "https://...", "chat_id": 8263223680, "quality": "best"}
بات یه پیام «🧪 تست خودکار» به همون چت می‌فرسته، بعد یه Update مصنوعی از طرف همون
کاربر با متن لینک (ریپلای به همون پیام) به dispatcher می‌ده، یعنی دقیقاً همون مسیرِ
پیام واقعی (handle_message) اجرا می‌شه. اگه لینک ویدیو بود و منوی کیفیت اومد، به‌جای
کلیک، همون _start_download_job با کیفیت «quality» صدا زده می‌شه.

امنیت: فقط chat_idهایی که تو ADMIN_IDS هستن قبول می‌شن؛ Redis خودش رمز داره.
نتیجه‌ی هر تست (job id و وضعیت نهایی) تو «nn:selftest:result:<id>» نوشته می‌شه (۱ روز).
فعال‌سازی: SELFTEST_QUEUE=1
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone

from loguru import logger

QUEUE = "nn:selftest"


def _enabled() -> bool:
    return os.environ.get("SELFTEST_QUEUE", "").strip().lower() in ("1", "true", "yes", "on")


def _url() -> str | None:
    for k in ("VAULT_REDIS_URL", "REDIS_URL"):
        v = (os.environ.get(k) or "").strip()
        if v and "localhost" not in v and "127.0.0.1" not in v:
            return v
    return None


async def _final_status(job_id: int, timeout: float = 900) -> str:
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    deadline = time.time() + timeout
    status = "?"
    while time.time() < deadline:
        async with async_session_maker() as s:
            job = await DownloadJobCRUD.get_by_id(s, job_id)
        status = getattr(getattr(job, "status", None), "value", str(getattr(job, "status", "?")))
        if status.lower() in ("done", "failed", "cancelled"):
            return status
        await asyncio.sleep(5)
    return f"timeout({status})"


async def _run_one(bot, dp, payload: dict, start_job) -> dict:
    from aiogram import types
    from bot.config import settings
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD
    from db.models import DownloadJob, DownloadStatus
    from sqlalchemy import select

    url = str(payload.get("url") or "").strip()
    chat_id = int(payload.get("chat_id") or 0)
    quality = str(payload.get("quality") or "best")
    if not url or chat_id not in set(settings.ADMIN_IDS):
        return {"ok": False, "error": "bad payload or chat not admin"}

    head = await bot.send_message(chat_id, f"🧪 تست خودکار سرور جدید:\n{url}", disable_web_page_preview=True)
    me = await bot.get_me()
    from datetime import timedelta
    started_at = datetime.utcnow() - timedelta(seconds=2)
    msg = types.Message(
        message_id=head.message_id,
        date=datetime.now(timezone.utc),
        chat=types.Chat(id=chat_id, type="private"),
        from_user=types.User(id=chat_id, is_bot=False, first_name="Parham"),
        text=url,
    )
    upd = types.Update(update_id=int(time.time()) % 2_000_000_000, message=msg)
    await dp.feed_update(bot, upd)

    async with async_session_maker() as s:
        res = await s.execute(
            select(DownloadJob)
            .where(DownloadJob.chat_id == chat_id, DownloadJob.created_at >= started_at)
            .order_by(DownloadJob.id.desc())
            .limit(1)
        )
        job = res.scalars().first()
    if job is None:
        return {"ok": False, "error": "no job created (cache hit or rejected)", "bot_me": me.username}
    if job.status == DownloadStatus.PENDING:
        await start_job(chat_id, job.status_message_id, job.id, quality, False)
    final = await _final_status(job.id)
    async with async_session_maker() as s:
        job = await DownloadJobCRUD.get_by_id(s, job.id)
    return {
        "ok": final.lower() == "done",
        "job_id": job.id,
        "status": final,
        "site": job.detected_site,
        "error": (getattr(job, "error_msg", None) or "")[:500],
    }


async def run(bot, dp, start_job) -> None:
    if not _enabled():
        return
    url = _url()
    if not url:
        logger.info("[selftest] Redis ابری ست نشده؛ غیرفعال")
        return
    import redis.asyncio as aioredis

    kw = {"decode_responses": True, "socket_timeout": 90, "socket_connect_timeout": 15}
    if url.startswith("rediss://"):
        kw["ssl_cert_reqs"] = None
    r = aioredis.from_url(url, **kw)
    logger.info("[selftest] صف nn:selftest فعاله")
    while True:
        try:
            item = await r.brpop(QUEUE, timeout=55)
            if not item:
                continue
            try:
                payload = json.loads(item[1])
            except Exception:
                continue
            tid = str(payload.get("id") or int(time.time()))
            try:
                result = await _run_one(bot, dp, payload, start_job)
            except Exception as e:
                logger.exception("[selftest] خطا")
                result = {"ok": False, "error": f"{type(e).__name__}: {e}"[:500]}
            result["id"] = tid
            await r.set(f"{QUEUE}:result:{tid}", json.dumps(result, ensure_ascii=False), ex=86400)
            logger.info(f"[selftest] {tid}: {result.get('status')} {result.get('error', '')[:120]}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[selftest] حلقه: {type(e).__name__}: {e}")
            await asyncio.sleep(10)
