"""
نگه‌داشتن دیتابیس SQLite و کوکی‌ها روی هاستی که دیسک دائمی نداره (مثل پلن رایگان
Hostless: /root بعد از هر ری‌استارت پاک می‌شه).

- restore(): موقع بوت، اگه فایل دیتابیس نیست (یا خالیه) و تو Redis اسنپ‌شات هست،
  دیتابیس + فایل‌های کوکی رو برمی‌گردونه.
- loop(): هر DB_SNAPSHOT_INTERVAL ثانیه (پیش‌فرض ۱۸۰۰) یه کپی سازگار (sqlite backup API)
  + کوکی‌ها رو tar.gz می‌کنه و فقط اگه عوض شده باشه تو Redis می‌نویسه (کم‌مصرف برای
  سهمیه‌ی ماهانه‌ی Upstash).
- snapshot_now(): همون یه بار (موقع خاموش شدن بات).

فعال‌سازی: DB_SNAPSHOT=1 و یه Redis ابری (DB_SNAPSHOT_REDIS_URL ← VAULT_REDIS_URL ← REDIS_URL).
کلید: DB_SNAPSHOT_KEY (پیش‌فرض nn:dbsnap:v1). سقف حجم فشرده: ۸ مگ (سقف درخواست Upstash ۱۰ مگه).
هیچ‌وقت exception بیرون نمی‌ده؛ خطا فقط یه خط لاگه.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Optional

from loguru import logger

MAX_BYTES = 8 * 1024 * 1024
_last_hash: Optional[str] = None


def _flag() -> bool:
    return os.environ.get("DB_SNAPSHOT", "").strip().lower() in ("1", "true", "yes", "on")


def _redis_url() -> Optional[str]:
    for k in ("DB_SNAPSHOT_REDIS_URL", "VAULT_REDIS_URL", "REDIS_URL"):
        v = (os.environ.get(k) or "").strip()
        if v and "localhost" not in v and "127.0.0.1" not in v:
            return v
    return None


def _key() -> str:
    return os.environ.get("DB_SNAPSHOT_KEY", "nn:dbsnap:v1")


def _db_path() -> Optional[Path]:
    from bot.config import settings

    url = settings.DATABASE_URL or ""
    if "sqlite" not in url or ":///" not in url:
        return None
    p = url.split(":///", 1)[1]
    return Path(p).resolve()


def _cookie_files() -> list[Path]:
    from bot.config import settings

    out: list[Path] = []
    cands = [settings.COOKIES_FILE, settings.INSTAGRAM_COOKIE_FILE, settings.YOUTUBE_COOKIE_FILE]
    cands += [c.strip() for c in (settings.INSTAGRAM_COOKIE_FILES or "").split(",")]
    for c in cands:
        if c:
            p = Path(c)
            if p.is_file() and p.stat().st_size < 2 * 1024 * 1024:
                out.append(p.resolve())
    return out


def _client():
    import redis

    url = _redis_url()
    if not url:
        return None
    kw = {"socket_timeout": 30, "socket_connect_timeout": 15}
    if url.startswith("rediss://"):
        kw["ssl_cert_reqs"] = None
    return redis.Redis.from_url(url, **kw)


def _bundle() -> Optional[bytes]:
    db = _db_path()
    if db is None or not db.is_file():
        return None
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / "bot.db"
        src = sqlite3.connect(str(db), timeout=30)
        dst = sqlite3.connect(str(copy))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            t.add(str(copy), arcname="db/bot.db")
            manifest = {}
            for i, c in enumerate(_cookie_files()):
                t.add(str(c), arcname=f"cookies/{i}")
                manifest[str(i)] = c.as_posix()
            mb = json.dumps(manifest).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(mb)
            t.addfile(info, io.BytesIO(mb))
    return buf.getvalue()


def snapshot_now(force: bool = False) -> str:
    """'saved' | 'unchanged' | 'skip' | 'error'"""
    global _last_hash
    if not _flag():
        return "skip"
    try:
        r = _client()
        if r is None:
            return "skip"
        data = _bundle()
        if not data:
            return "skip"
        if len(data) > MAX_BYTES:
            logger.warning(f"[dbsnap] اسنپ‌شات {len(data)//1024}KB از سقف بزرگ‌تره؛ ذخیره نشد")
            return "error"
        # mtime داخل tar ثابت نیست؛ هش روی محتوای واقعی (db + کوکی‌ها)
        h = hashlib.sha256()
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for m in sorted(t.getmembers(), key=lambda m: m.name):
                if m.name == "manifest.json":
                    continue
                h.update(m.name.encode())
                f = t.extractfile(m)
                if f:
                    h.update(f.read())
        digest = h.hexdigest()
        if not force and digest == _last_hash:
            return "unchanged"
        r.set(_key(), data)
        r.set(_key() + ":meta", f"{int(time.time())} {len(data)} {digest[:12]}")
        _last_hash = digest
        logger.info(f"[dbsnap] ذخیره شد ({len(data)//1024}KB)")
        return "saved"
    except Exception as e:
        logger.warning(f"[dbsnap] ذخیره ناموفق: {type(e).__name__}: {e}")
        return "error"


def restore() -> str:
    """'restored' | 'exists' | 'empty' | 'skip' | 'error'"""
    global _last_hash
    if not _flag():
        return "skip"
    try:
        db = _db_path()
        if db is None:
            return "skip"
        db.parent.mkdir(parents=True, exist_ok=True)
        if db.is_file() and db.stat().st_size > 0:
            return "exists"
        r = _client()
        if r is None:
            return "skip"
        data = r.get(_key())
        if not data:
            return "empty"
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            try:
                manifest = json.loads(t.extractfile("manifest.json").read())
            except Exception:
                manifest = {}
            for m in t.getmembers():
                if not m.isfile() or ".." in m.name or m.name.startswith("/"):
                    continue
                f = t.extractfile(m)
                if f is None:
                    continue
                if m.name == "db/bot.db":
                    target = db
                elif m.name.startswith("cookies/"):
                    dest = manifest.get(m.name.split("/", 1)[1])
                    if not dest or not dest.startswith("/"):
                        continue
                    target = Path(dest)
                else:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                for side in (target.with_name(target.name + "-wal"), target.with_name(target.name + "-shm")):
                    if target == db and side.exists():
                        side.unlink()
                target.write_bytes(f.read())
        logger.info(f"[dbsnap] دیتابیس و کوکی‌ها از Redis برگشتن ({len(data)//1024}KB)")
        return "restored"
    except Exception as e:
        logger.warning(f"[dbsnap] برگردوندن ناموفق: {type(e).__name__}: {e}")
        return "error"


async def loop() -> None:
    if not _flag():
        return
    try:
        interval = max(300, int(os.environ.get("DB_SNAPSHOT_INTERVAL", "1800") or 1800))
    except ValueError:
        interval = 1800
    await asyncio.sleep(120)
    while True:
        await asyncio.to_thread(snapshot_now)
        await asyncio.sleep(interval)
