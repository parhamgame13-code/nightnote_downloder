"""Batch 5 audit fixes: vault lock leak, web cookie copy, web cancel kill,
renewed direct-link cleanup, log masking, web cache expiry, stale web jobs."""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest  # noqa: E402

from bot.config import settings  # noqa: E402
from tests.test_vault_multi import FakeRedis  # noqa: E402
from worker import vault_jobs as vj  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 7. Vault song lock stuck when track already in vault
# ---------------------------------------------------------------------------

def _vault_worker(r, name="a"):
    w = vj.VaultJobs(SimpleNamespace(), "rediss://x", name=name)
    w.r = r
    return w


def test_vault_acquire_existing_track_releases_lock():
    r = FakeRedis()
    w = _vault_worker(r)

    async def main():
        await r.hset(vj.K2M_KEY, "song|artist", "555")
        mine, mid = await w._acquire("song|artist", "j1")
        assert (mine, mid) == (False, 555)
        # قفل نباید نگه داشته بشه و heartbeat هم نباید تمدیدش کنه
        assert w.busy_key == "" and w._busy_holder == ""
        assert await r.get(vj.LOCK_PREFIX + "song|artist") is None
        w.busy_job = ""
        await w.beat()
        assert await r.get(vj.LOCK_PREFIX + "song|artist") is None
        # دانلود بعدی همون آهنگ معطل قفل نمی‌شه
        mine2, mid2 = await _vault_worker(r, "b")._acquire("song|artist", "j2")
        assert (mine2, mid2) == (False, 555)

    _run(main())


def test_vault_handle_not_mine_releases_lock(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path))
    r = FakeRedis({"vault:chat_id": "-1001"})
    w = _vault_worker(r)
    notes = []

    async def notify(p):
        notes.append(p)
        return True

    w.notify = notify
    # شبیه‌سازی race: قفل گرفته شده ولی آهنگ تو انبار پیدا شده
    async def fake_acquire(key, job_id):
        await r.set(vj.LOCK_PREFIX + key, f"a:{job_id}", ex=vj.LOCK_TTL)
        w.busy_key = key
        w._busy_holder = f"a:{job_id}"
        return False, 777

    w._acquire = fake_acquire
    job = {"job_id": "j9", "url": "https://x", "key": "s|a", "ts": time.time() * 1000}
    _run(w.process_raw(json.dumps(job)))
    assert notes and notes[-1]["existing"] is True and notes[-1]["message_id"] == 777
    assert w.busy_key == "" and w.busy_job == ""
    assert _run(r.get(vj.LOCK_PREFIX + "s|a")) is None


def test_vault_heartbeat_only_while_working_and_own_lock():
    r = FakeRedis()
    w = _vault_worker(r)

    async def main():
        await r.set(vj.LOCK_PREFIX + "k", "a:j1", ex=5)
        w.busy_key = "k"
        w._busy_holder = "a:j1"
        w.busy_job = ""  # وسط job نیست: تمدید نباید بشه
        await w.beat()
        assert r.ttl[vj.LOCK_PREFIX + "k"] - time.time() < 10
        w.busy_job = "j1"  # وسط کاره و قفل مال خودشه: تمدید می‌شه
        await w.beat()
        assert r.ttl[vj.LOCK_PREFIX + "k"] - time.time() > vj.LOCK_TTL - 5
        # قفل مال ورکر دیگه شده: نه تمدید، نه حذف موقع release
        await r.set(vj.LOCK_PREFIX + "k", "b:j2", ex=5)
        await w.beat()
        assert r.ttl[vj.LOCK_PREFIX + "k"] - time.time() < 10
        await w._release("k")
        assert await r.get(vj.LOCK_PREFIX + "k") == "b:j2"

    _run(main())


# ---------------------------------------------------------------------------
# 8. Webapp cookie temp copy
# ---------------------------------------------------------------------------

def test_web_youtube_retry_uses_cookie_copy(monkeypatch, tmp_path):
    from webapp import downloader as web_dl

    cookie = tmp_path / "youtube.txt"
    cookie.write_text("# Netscape\n")
    monkeypatch.setattr(settings, "YOUTUBE_COOKIE_FILE", str(cookie))
    seen = []

    async def fake_run(cmd, job_id, timeout, max_size_mb=None, watch_dir=None):
        seen.append(cmd)
        return 0, ""

    monkeypatch.setattr(web_dl, "_run_ytdlp", fake_run)
    _run(web_dl._youtube_403_retries(["yt-dlp", "https://youtube.com/watch?v=x"], 1, "403"))
    assert seen and "--cookies" in seen[0]
    used = seen[0][seen[0].index("--cookies") + 1]
    assert used != str(cookie)  # کپی موقت، نه فایل اصلی
    assert Path(used).read_text() == "# Netscape\n"


def test_web_instagram_retry_uses_cookie_copy(monkeypatch, tmp_path):
    from db.models import FileType
    from webapp import downloader as web_dl

    cookie = tmp_path / "instagram.txt"
    cookie.write_text("# Netscape\n")
    monkeypatch.setattr(settings, "INSTAGRAM_COOKIE_FILE", str(cookie))
    seen = []

    async def fake_run(cmd, job_id, timeout, max_size_mb=None, watch_dir=None):
        seen.append(list(cmd))
        if len(seen) == 1:
            return 1, "login_required"
        (watch_dir / "v.mp4").write_bytes(b"x" * 10)
        return 0, ""

    monkeypatch.setattr(web_dl, "_run_ytdlp", fake_run)
    job = web_dl.JobSnapshot(
        id=5, user_id=1, url="https://www.instagram.com/reel/x/",
        detected_site="instagram_reel", file_type=FileType.VIDEO,
    )
    work = tmp_path / "work"
    work.mkdir()
    out = _run(web_dl._download_ytdlp_generic(job, work, 5, "best", 100))
    assert out.name == "v.mp4"
    retry = seen[1]
    used = retry[retry.index("--cookies") + 1]
    assert used != str(cookie)


# ---------------------------------------------------------------------------
# 9. Web cancel kills process group
# ---------------------------------------------------------------------------

def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_web_cancel_kills_ytdlp_process_group(tmp_path):
    from webapp import downloader as web_dl

    pid_file = tmp_path / "pids.txt"
    script = (
        "import os, subprocess, sys, time;"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"open({str(pid_file)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}');"
        "time.sleep(60)"
    )

    async def main():
        task = asyncio.create_task(
            web_dl._run_ytdlp([sys.executable, "-c", script], 4242, 120, 100, tmp_path)
        )
        web_dl._tasks[4242] = task
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text().split():
                break
            await asyncio.sleep(0.05)
        pids = [int(x) for x in pid_file.read_text().split()]
        assert len(pids) == 2 and all(_pid_alive(p) for p in pids)
        assert await web_dl.cancel_download(4242) is True
        # هر دو پروسه (yt-dlp و بچه‌ش، مثل ffmpeg ادغام) واقعاً مردن
        for _ in range(50):
            if not any(_pid_alive(p) for p in pids):
                break
            await asyncio.sleep(0.05)
        assert not any(_pid_alive(p) for p in pids)
        assert 4242 not in web_dl._job_procs
        web_dl._tasks.pop(4242, None)

    _run(main())


def test_web_ffmpeg_cancel_kills_process(tmp_path):
    from webapp import downloader as web_dl

    async def main():
        task = asyncio.create_task(
            web_dl._run_ffmpeg(
                [sys.executable, "-c", "import time; time.sleep(60)"], 4343, timeout=120
            )
        )
        await asyncio.sleep(0.3)
        assert web_dl._job_procs.get(4343)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert 4343 not in web_dl._job_procs

    _run(main())


# ---------------------------------------------------------------------------
# 22 + cache: cleanup respects renewed expiry; cache expires
# ---------------------------------------------------------------------------

def _age(path: Path, seconds_ago: float):
    old = time.time() - seconds_ago
    os.utime(path, (old, old))


def test_web_cleanup_keeps_renewed_link_and_cleans_cache(monkeypatch, tmp_path):
    from webapp import storage

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path / "dl"))
    monkeypatch.setattr(settings, "DIRECT_LINK_EXPIRE_SECONDS", 3600)
    base = storage.base_dir()
    renewed = base / "renewedtoken123"
    renewed.mkdir()
    (renewed / "f.mp4").write_bytes(b"x")
    orphan = base / "orphantoken1234"
    orphan.mkdir()
    (orphan / "f.mp4").write_bytes(b"x")
    _age(renewed, 7200)
    _age(orphan, 7200)

    # کش: یه ورودی قدیمی، یه ورودی تازه
    src = tmp_path / "src.mp4"
    src.write_bytes(b"data")
    storage.put_cache("oldhash", src, {"title": "old"})
    storage.put_cache("newhash", src, {"title": "new"})
    old_entry = storage.cache_dir() / "oldhash"
    meta = json.loads((old_entry / "meta.json").read_text())
    meta["cached_at"] = time.time() - 7200
    (old_entry / "meta.json").write_text(json.dumps(meta))
    assert storage.get_cached("oldhash") is None  # منقضی = miss
    assert storage.get_cached("newhash") is not None

    removed = storage.cleanup_expired(
        protected_until={"renewedtoken123": time.time() + 3600}
    )
    assert renewed.exists()  # تمدیدشده پاک نشد
    assert not orphan.exists()
    assert not old_entry.exists()  # کش منقضی پاک شد
    assert (storage.cache_dir() / "newhash").exists()
    assert removed == 2


def test_worker_cleanup_keeps_renewed_link(monkeypatch, tmp_path):
    from worker import tasks

    dl_dir = tmp_path / "dl"
    renewed = dl_dir / "renewedtoken123"
    renewed.mkdir(parents=True)
    (renewed / "f.mp4").write_bytes(b"x")
    orphan = dl_dir / "orphantoken1234"
    orphan.mkdir()
    (orphan / "f.mp4").write_bytes(b"x")
    cache = dl_dir / ".webcache"
    cache.mkdir()
    (cache / "keep").write_bytes(b"x")
    for d in (renewed, orphan, cache):
        _age(d, 10 * 3600)

    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path / "no-temp"))
    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(dl_dir))
    monkeypatch.setattr(settings, "DIRECT_LINK_EXPIRE_SECONDS", 3600)
    monkeypatch.setattr(settings, "DIRECT_LINK_ENABLED", False)  # وب هم همین پوشه‌ست
    monkeypatch.setattr(settings, "USE_LOCAL_BOT_API_SERVER", False)

    results = iter([
        0,  # _fail_stale_jobs_async
        {"renewedtoken123": datetime.utcnow() + timedelta(hours=2)},
    ])

    def fake_run_async(coro):
        coro.close()
        return next(results)

    monkeypatch.setattr(tasks, "run_async", fake_run_async)
    tasks.cleanup_temp_files()
    assert renewed.exists()
    assert not orphan.exists()
    assert cache.exists()  # کش وب مال پاک‌ساز خود وبه


def test_worker_cleanup_skips_when_db_unavailable(monkeypatch, tmp_path):
    from worker import tasks

    dl_dir = tmp_path / "dl"
    orphan = dl_dir / "sometoken123456"
    orphan.mkdir(parents=True)
    (orphan / "f.mp4").write_bytes(b"x")
    _age(orphan, 10 * 3600)
    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path / "no-temp"))
    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(dl_dir))
    monkeypatch.setattr(settings, "DIRECT_LINK_EXPIRE_SECONDS", 3600)
    monkeypatch.setattr(settings, "USE_LOCAL_BOT_API_SERVER", False)

    calls = {"n": 0}

    def fake_run_async(coro):
        coro.close()
        calls["n"] += 1
        if calls["n"] == 1:
            return 0
        raise RuntimeError("db down")

    monkeypatch.setattr(tasks, "run_async", fake_run_async)
    tasks.cleanup_temp_files()
    assert orphan.exists()  # بدون انقضای دیتابیس چیزی پاک نمی‌شه


# ---------------------------------------------------------------------------
# Log masking
# ---------------------------------------------------------------------------

def test_redact_secrets_masks_dl_token_and_api_keys():
    from utils.logger import mask_token, redact_secrets

    out = redact_secrets("link https://x.example/dl/AbCdEfGhIjKlMnOp/f.mp4 done")
    assert "AbCdEfGhIjKlMnOp" not in out and "<DL_TOKEN>" in out
    out = redact_secrets("token=AbCdEfGhIjKlMnOp edit failed")
    assert "AbCdEfGhIjKlMnOp" not in out
    out = redact_secrets('{"api_key": "supersecretvalue123", "secret": "anothersecret"}')
    assert "supersecretvalue123" not in out and "anothersecret" not in out
    out = redact_secrets("GET https://api.example/v1?api_key=supersecretvalue123&x=1")
    assert "supersecretvalue123" not in out and "x=1" in out
    out = redact_secrets("Authorization: Bearer abcdefghijklmnopqrstuvwxyz")
    assert "abcdefghijklmnopqrstuvwxyz" not in out
    out = redact_secrets("key sk-proj-abcdefghijklmnopqrstuvwxyz0123456789")
    assert "sk-proj-" not in out
    assert redact_secrets("no secrets here 12345") == "no secrets here 12345"
    assert mask_token("AbCdEfGhIjKl") == "AbCd…***"
    assert "EfGh" not in mask_token("AbCdEfGhIjKl")


def test_direct_link_delete_rejects_traversal(monkeypatch, tmp_path):
    from utils.direct_links import delete_direct_link

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path / "dl"))
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    delete_direct_link("../outside")
    assert (outside / "keep.txt").exists()


def test_standalone_dl_server_expired_is_410(monkeypatch, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer

    from webserver import direct_link_server as srv

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path))
    token_dir = tmp_path / "tokentokentoken1"
    token_dir.mkdir()
    (token_dir / "f.txt").write_text("hello")

    async def main():
        async def expired(token):
            return True

        monkeypatch.setattr(srv, "_link_expired", expired)
        client = TestClient(TestServer(srv.create_app()))
        await client.start_server()
        try:
            resp = await client.get("/dl/tokentokentoken1/f.txt")
            assert resp.status == 410

            async def alive(token):
                return False

            monkeypatch.setattr(srv, "_link_expired", alive)
            resp = await client.get("/dl/tokentokentoken1/f.txt")
            assert resp.status == 200
            assert await resp.text() == "hello"
        finally:
            await client.close()

    _run(main())


# ---------------------------------------------------------------------------
# Stale web jobs on startup
# ---------------------------------------------------------------------------

def test_reset_stale_web_jobs_only_web_active(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from db.models import Base, DownloadJob, DownloadStatus, FileType, User
    from webapp import downloader as web_dl

    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    maker = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(web_dl, "async_session_maker", maker)

    async def main():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with maker() as session:
            session.add(User(id=1, telegram_id=-1, full_name="web"))
            jobs = [
                DownloadJob(user_id=1, chat_id=0, url="https://a", detected_site="youtube",
                            file_type=FileType.VIDEO, status=DownloadStatus.PENDING),
                DownloadJob(user_id=1, chat_id=0, url="https://b", detected_site="youtube",
                            file_type=FileType.VIDEO, status=DownloadStatus.DOWNLOADING),
                DownloadJob(user_id=1, chat_id=0, url="https://c", detected_site="youtube",
                            file_type=FileType.VIDEO, status=DownloadStatus.DONE),
                DownloadJob(user_id=1, chat_id=12345, url="https://d", detected_site="youtube",
                            file_type=FileType.VIDEO, status=DownloadStatus.DOWNLOADING),
            ]
            session.add_all(jobs)
            await session.commit()
            ids = [j.id for j in jobs]
        assert await web_dl.reset_stale_web_jobs() == 2
        async with maker() as session:
            statuses = {}
            for job_id in ids:
                job = await session.get(DownloadJob, job_id)
                statuses[job_id] = job.status
        assert statuses[ids[0]] == DownloadStatus.FAILED
        assert statuses[ids[1]] == DownloadStatus.FAILED
        assert statuses[ids[2]] == DownloadStatus.DONE
        assert statuses[ids[3]] == DownloadStatus.DOWNLOADING  # جاب بات دست نخورد
        await engine.dispose()

    _run(main())
