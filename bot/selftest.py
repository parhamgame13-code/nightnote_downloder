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

# jobهایی که بعد از ارسال، پیام فایلشون فوراً از چت پاک می‌شه (payload «purge»،
# و همیشه برای ۱۸+) - worker/tasks.send_to_telegram چکش می‌کنه
_PURGE: set[int] = set()


def should_purge(job_id: int) -> bool:
    return int(job_id) in _PURGE


def _disk_probe(job_id: int) -> dict:
    """ردپای فایل‌های job روی دیسک/RAM: پوشه‌ی job، کل فایل‌های TEMP_DIR،
    /dev/shm/nn-adult و پوشه‌ی لینک مستقیم."""
    from pathlib import Path
    from bot.config import settings

    def count(p) -> int:
        try:
            p = Path(p)
            return sum(1 for f in p.rglob("*") if f.is_file()) if p.exists() else 0
        except Exception:
            return -1

    jd = Path(settings.TEMP_DIR) / str(job_id)
    shm = Path(os.environ.get("ADULT_RAM_DIR") or "/dev/shm") / "nn-adult"
    return {
        "job_dir": jd.exists() or jd.is_symlink(),
        "job_files": count(jd),
        "temp_files": count(settings.TEMP_DIR),
        "ram_files": count(shm),
        "direct_link_files": count(getattr(settings, "DIRECT_LINK_DIR", "") or "/nonexistent"),
    }


async def _db_privacy_probe(job_id: int) -> dict:
    """مقدار خامِ ستون‌ها تو دیتابیس (بدون رمزگشایی): رمزشده‌ان یا نه."""
    from sqlalchemy import text
    from db.session import async_session_maker
    from utils.adult_privacy import is_sealed

    async with async_session_maker() as s:
        row = (await s.execute(text(
            "SELECT url, title, raw_domain, thumbnail_url, telegram_file_id, error_msg "
            "FROM download_jobs WHERE id = :i"), {"i": job_id})).first()
    if not row:
        return {}
    url, title, dom, thumb, fid, err = row
    return {
        "url_sealed": is_sealed(url),
        "title_sealed": title is None or is_sealed(title),
        "domain_sealed": dom is None or is_sealed(dom),
        "thumb_sealed": thumb is None or is_sealed(thumb),
        "error_sealed": err is None or is_sealed(err),
        "file_id_stored": bool(fid),
    }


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


async def _run_one(bot, dp, payload: dict, start_job, size_gate=None) -> dict:
    from aiogram import types
    from bot.config import settings
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD
    from db.models import DownloadJob, DownloadStatus
    from sqlalchemy import select

    if payload.get("vault_purge"):
        # پاک‌کردن پست‌های اشتباه انبار با شماره (فقط عدد؛ بدون لینک/عنوان) + کلیدهای کش‌شون
        from worker.vault_jobs import purge_bad_posts
        ids = [int(x) for x in payload["vault_purge"] if str(x).isdigit()][:20]
        n = await purge_bad_posts(bot, ids=ids) if ids else 0
        return {"ok": True, "status": "vault_purge", "requested": ids, "deleted": n}

    url = str(payload.get("url") or "").strip()
    chat_id = int(payload.get("chat_id") or 0)
    quality = str(payload.get("quality") or "best")
    if not url or chat_id not in set(settings.ADMIN_IDS):
        return {"ok": False, "error": "bad payload or chat not admin"}

    from utils.adult_sites import is_adult_url
    adult = is_adult_url(url)
    purge = adult or bool(payload.get("purge"))
    head_text = "🧪 تست خودکار (۱۸+؛ لینک مخفی، فایل بعد از ارسال پاک می‌شه)" if adult else f"🧪 تست خودکار سرور جدید:\n{url}"
    head = await bot.send_message(
        chat_id, head_text, disable_web_page_preview=True, disable_notification=adult,
    )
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
        if purge:
            await _safe_delete(bot, chat_id, head.message_id)
        return {"ok": False, "error": "no job created (cache hit or rejected)", "bot_me": me.username}
    if purge:
        _PURGE.add(job.id)
    probe = {}
    if adult:
        probe["before_press"] = _disk_probe(job.id)
        probe["db_before_press"] = await _db_privacy_probe(job.id)
    if job.status == DownloadStatus.PENDING and size_gate is not None:
        # همون چکِ حجمِ دکمه‌ی کیفیت (quality_callback): کیفیت بزرگ‌تر از سقف اصلاً شروع نمی‌شه
        gate = await size_gate(job.id, quality)
        if gate is not None:
            txt, kb = gate
            shown = False
            try:
                await bot.edit_message_text(txt, chat_id=chat_id, message_id=job.status_message_id,
                                            reply_markup=kb, parse_mode="HTML")
                shown = True
            except Exception as e:
                logger.warning(f"[selftest] نمایش پیام حجم زیاد: {type(e).__name__}")
            fitting = [b.callback_data.rsplit(":", 1)[-1] for row in kb.inline_keyboard for b in row
                       if (b.callback_data or "").startswith("quality:")]
            if purge:
                await _safe_delete(bot, chat_id, head.message_id)
                _PURGE.discard(job.id)
            return {"ok": True, "job_id": job.id, "status": "refused_too_big", "shown": shown,
                    "fitting": fitting, "site": job.detected_site,
                    "text": "" if adult else txt[:300]}
    if job.status == DownloadStatus.PENDING:
        await start_job(chat_id, job.status_message_id, job.id, quality, False)
    final = await _final_status(job.id)
    async with async_session_maker() as s:
        job = await DownloadJobCRUD.get_by_id(s, job.id)
    if adult:
        await asyncio.sleep(2)
        probe["after_send"] = _disk_probe(job.id)
        probe["db_after"] = await _db_privacy_probe(job.id)
    if purge:
        await _safe_delete(bot, chat_id, head.message_id)
        _PURGE.discard(job.id)
    if adult:
        from utils.adult_privacy import redact_text
        return {
            "ok": final.lower() == "done",
            "job_id": job.id,
            "status": final,
            "site": job.detected_site,
            "error": redact_text(getattr(job, "error_msg", None) or "")[:500],
            "privacy": probe,
        }
    out = {
        "ok": final.lower() == "done",
        "job_id": job.id,
        "status": final,
        "site": job.detected_site,
        "error": (getattr(job, "error_msg", None) or "")[:500],
    }
    if final.lower() == "done" and payload.get("vault"):
        out["vault"] = await _vault_last_post(time.time() - 600)
    return out


async def _vault_last_post(since: float, wait: int = 30) -> dict:
    """آخرین پستِ NightNote Vault (غیر ۱۸+) که بعد از since ثبت شده: message_id + کپشنِ واقعی."""
    try:
        from worker.vault_jobs import LAST_POST_KEY, _mirror_r
    except Exception as e:
        return {"error": type(e).__name__}
    t0 = time.time()
    while time.time() - t0 < wait:
        try:
            r = await _mirror_r()
            raw = await r.get(LAST_POST_KEY) if r is not None else None
            if raw:
                d = json.loads(raw)
                if float(d.get("ts") or 0) >= since:
                    return d
        except Exception as e:
            return {"error": type(e).__name__}
        await asyncio.sleep(3)
    return {"error": "no vault post"}


async def _safe_delete(bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass


async def run(bot, dp, start_job, size_gate=None) -> None:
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
                result = await _run_one(bot, dp, payload, start_job, size_gate)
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


BUSY_KEY = "nn:busy"


async def busy_loop(interval: float = 10.0) -> None:
    """تعداد دانلودهای در حال اجرا رو هر ۱۰ ثانیه تو Redis ابری (nn:busy، TTL ۳۰ ثانیه)
    می‌ذاره تا اسکریپت دیپلوی قبل از ری‌استارت صبر کنه تا کار کاربرها تموم شه (drain).
    هیچ لینک/عنوانی ذخیره نمی‌شه، فقط یه عدد."""
    url = _url()
    if not url or os.environ.get("BUSY_PUBLISH", "1").strip().lower() in ("0", "false", "no", "off"):
        return
    import redis.asyncio as aioredis
    from sqlalchemy import func, select

    from db.models import DownloadJob, DownloadStatus
    from db.session import async_session_maker

    kw = {"decode_responses": True, "socket_timeout": 20, "socket_connect_timeout": 15}
    if url.startswith("rediss://"):
        kw["ssl_cert_reqs"] = None
    r = aioredis.from_url(url, **kw)
    last = None
    while True:
        try:
            async with async_session_maker() as s:
                n = (await s.execute(
                    select(func.count()).select_from(DownloadJob).where(DownloadJob.status.in_(
                        (DownloadStatus.DETECTING, DownloadStatus.DOWNLOADING, DownloadStatus.UPLOADING)
                    ))
                )).scalar() or 0
            # فقط وقتی کاری هست یا تازه تموم شده بنویس (فرمان‌های Upstash رایگان محدوده)
            if n or last:
                await r.set(BUSY_KEY, str(n), ex=int(interval * 3))
            last = n
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"[busy] {type(e).__name__}")
        await asyncio.sleep(interval)
