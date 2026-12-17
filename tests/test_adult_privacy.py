"""
قانون حریم خصوصی ۱۸+ (utils/adult_privacy):
  - هیچ پیش‌دانلودی موقع فرستادن لینک؛ متادیتا بدون کش
  - با زدن دکمه: پوشه‌ی کار روی RAM اگه جا بشه، و حذف فوری بعد از ارسال/شکست
  - هیچ آینه‌ای به انبار، هیچ file_id/کشی
  - لینک مستقیم کوتاه‌عمر و یک‌بار مصرف
  - URL/عنوان تو دیتابیس رمزشده و تو لاگ ماسک‌شده
"""
import asyncio
import inspect
import os
import re
from pathlib import Path

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from bot.config import settings  # noqa: E402
from db.crud import DownloadJobCRUD, UserCRUD  # noqa: E402
from db.models import Base, DownloadStatus  # noqa: E402
from utils import adult_privacy as ap  # noqa: E402
from utils.adult_sites import ADULT_DOMAINS  # noqa: E402

PH = "https://www.pornhub.com/view_video.php?viewkey=ph0000000test"
TITLE = "Very Private Adult Title 123"
ROOT = Path(__file__).resolve().parent.parent


async def _db():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _user(session, tid=111):
    return await UserCRUD.get_or_create(session, telegram_id=tid, username="u", full_name="U")


async def _raw(engine, job_id):
    async with engine.connect() as c:
        return (await c.execute(text(
            "SELECT url, title, description, raw_domain, thumbnail_url, error_msg, "
            "file_name, telegram_file_id, direct_link_url FROM download_jobs WHERE id=:i"
        ), {"i": job_id})).mappings().first()


# ------------------------------------------------------------------ رمز
def test_seal_roundtrip_and_marker():
    s = ap.seal(TITLE)
    assert s.startswith(ap.SEAL_PREFIX) and TITLE not in s
    out = ap.unseal(s)
    assert out == TITLE and isinstance(out, ap.SealedStr)
    assert ap.unseal("plain") == "plain"
    assert ap.seal(s) == s  # دوباره رمز نمی‌شه


def test_seal_fits_column_length():
    s = ap.seal("x" * 5000, max_len=500)
    assert len(s) <= 500
    assert ap.unseal(s).startswith("xxx")


def test_unseal_with_wrong_key_gives_empty(monkeypatch):
    s = ap.seal(TITLE)
    monkeypatch.setenv("ADULT_SEAL_KEY", "another-key")
    ap.reset_key_cache()
    try:
        assert ap.unseal(s) == ""
    finally:
        monkeypatch.delenv("ADULT_SEAL_KEY")
        ap.reset_key_cache()


def test_adult_job_db_rows_never_clear():
    async def main():
        engine, mk = await _db()
        async with mk() as s:
            u = await _user(s)
            j = await DownloadJobCRUD.create(s, u.id, 1, PH, "pornhub", raw_domain="www.pornhub.com")
            await DownloadJobCRUD.update_fields(
                s, j.id, title=TITLE, description=TITLE + " desc",
                thumbnail_url="https://ei.phncdn.com/videos/x.jpg", file_name=TITLE + ".mp4",
            )
            await DownloadJobCRUD.update_status(s, j.id, DownloadStatus.FAILED, error_msg=f"boom {PH}")
            # مسیر ORM (setattr + commit) هم
            job = await DownloadJobCRUD.get_by_id(s, j.id)
            job.direct_link_url = "https://dl.example/dl/tok/" + TITLE
            await s.commit()
        row = await _raw(engine, j.id)
        for k in ("url", "title", "description", "raw_domain", "thumbnail_url", "error_msg",
                  "file_name", "direct_link_url"):
            assert row[k].startswith(ap.SEAL_PREFIX), k
            assert "pornhub" not in row[k].lower() and "Private" not in row[k]
        async with mk() as s:
            job = await DownloadJobCRUD.get_by_id(s, j.id)
            assert job.url == PH and job.title == TITLE
            assert job.error_msg == f"boom {PH}"
        await engine.dispose()

    asyncio.run(main())


def test_normal_job_rows_unchanged():
    async def main():
        engine, mk = await _db()
        async with mk() as s:
            u = await _user(s)
            j = await DownloadJobCRUD.create(s, u.id, 1, "https://youtu.be/abc", "youtube")
            await DownloadJobCRUD.update_fields(s, j.id, title="Song")
        row = await _raw(engine, j.id)
        assert row["url"] == "https://youtu.be/abc" and row["title"] == "Song"
        await engine.dispose()

    asyncio.run(main())


def test_every_supported_adult_domain_is_sealed():
    for d in ADULT_DOMAINS:
        assert ap.is_adult_value(f"https://{d}/video/1"), d
        assert ap.is_adult_value(f"www.{d}"), d
    assert not ap.is_adult_value("https://youtube.com/watch?v=1")


# ------------------------------------------------------------------ لاگ
def test_log_redaction_urls_and_titles():
    from utils.logger import redact_secrets

    ap.remember_sensitive(TITLE)
    msg = redact_secrets(f"downloading {PH} -> {TITLE} and https://youtu.be/ok")
    assert "pornhub" not in msg and TITLE not in msg
    assert "adult#" in msg and ap.REDACTED in msg
    assert "https://youtu.be/ok" in msg
    for d in ADULT_DOMAINS:
        assert d not in redact_secrets(f"x https://sub.{d}/v/123?a=b y"), d


def test_loguru_exception_text_redacted():
    from loguru import logger
    from utils.logger import _patch_record

    out = []
    logger.configure(patcher=_patch_record)
    hid = logger.add(lambda m: out.append(str(m)), format="{message}", backtrace=False, diagnose=False)
    try:
        try:
            raise ValueError(f"failed {PH}")
        except ValueError:
            logger.exception("err")
    finally:
        logger.remove(hid)
    blob = "".join(out)
    assert "pornhub.com" not in blob and "adult#" in blob


# ------------------------------------------------------------------ پوشه‌ی کار
def test_prepare_job_dir_uses_ram_when_it_fits(tmp_path, monkeypatch):
    ram = tmp_path / "shm"
    ram.mkdir()
    monkeypatch.setenv("ADULT_RAM_DIR", str(ram))
    monkeypatch.setattr(ap, "ram_dir_fits", lambda mb, base=None: True)
    d, in_ram = ap.prepare_job_dir(tmp_path / "tmp", 42, 150)
    assert in_ram and d.is_symlink()
    (d / "video.mp4").write_bytes(b"x" * 10)
    assert (ram / "nn-adult" / "42" / "video.mp4").exists()
    assert not any(f.is_file() for f in (tmp_path / "tmp").rglob("*") if not f.is_symlink()
                   and "42" not in str(f))
    ap.remove_job_dir_path(d)
    assert not d.exists() and not d.is_symlink()
    assert not (ram / "nn-adult" / "42").exists()


def test_prepare_job_dir_falls_back_to_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("ADULT_RAM_DIR", str(tmp_path / "shm"))
    monkeypatch.setattr(ap, "ram_dir_fits", lambda mb, base=None: False)
    d, in_ram = ap.prepare_job_dir(tmp_path / "tmp", 7, 150)
    assert not in_ram and d.is_dir() and not d.is_symlink()
    ap.remove_job_dir_path(d)
    assert not d.exists()


def test_ram_dir_fits_needs_room(tmp_path):
    assert ap.ram_dir_fits(1, tmp_path) is True
    assert ap.ram_dir_fits(10 ** 9, tmp_path) is False
    assert ap.ram_dir_fits(1, tmp_path / "missing") is False


def test_worker_remove_job_dir_handles_ram_symlink(tmp_path, monkeypatch):
    from worker import tasks

    monkeypatch.setattr(settings, "TEMP_DIR", str(tmp_path / "tmp"))
    monkeypatch.setenv("ADULT_RAM_DIR", str(tmp_path / "shm"))
    (tmp_path / "shm").mkdir()
    monkeypatch.setattr(ap, "ram_dir_fits", lambda mb, base=None: True)
    d, _ = ap.prepare_job_dir(settings.TEMP_DIR, 99, 10)
    (d / "a.mp4").write_bytes(b"1")
    tasks._remove_job_dir(99)
    assert not d.is_symlink() and not (tmp_path / "shm" / "nn-adult" / "99").exists()


def test_janitor_removes_ram_symlinks(tmp_path, monkeypatch):
    from utils.janitor import remove_entries

    monkeypatch.setenv("ADULT_RAM_DIR", str(tmp_path / "shm"))
    (tmp_path / "shm").mkdir()
    monkeypatch.setattr(ap, "ram_dir_fits", lambda mb, base=None: True)
    d, _ = ap.prepare_job_dir(tmp_path / "tmp", 5, 10)
    (d / "a.mp4").write_bytes(b"1")
    removed, _ = remove_entries([d])
    assert removed == 1 and not (tmp_path / "shm" / "nn-adult" / "5").exists()


# ------------------------------------------------------------------ بدون پیش‌دانلود / کش
def test_metadata_card_is_dump_json_only_without_cache(monkeypatch):
    from utils import metadata

    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd

        class R:
            returncode = 1
            stdout = ""
        return R()

    monkeypatch.setattr(metadata.subprocess, "run", fake_run)
    asyncio.run(metadata.MetadataExtractor.extract_from_url(PH))
    cmd = seen["cmd"]
    assert "--dump-json" in cmd and "--no-cache-dir" in cmd
    assert not any(a in cmd for a in ("-o", "--output", "--write-thumbnail", "--write-info-json"))


def test_worker_ytdlp_args_no_cache_for_adult_only():
    from worker.tasks import _extra_args

    assert "--no-cache-dir" in _extra_args(PH)
    assert "--no-cache-dir" not in _extra_args("https://www.dailymotion.com/video/x1")


def test_link_handler_never_starts_download_for_adult():
    """handle_message برای ویدیو فقط کارت/منوی کیفیت نشون می‌ده؛ تنها جایی که
    دانلود dispatch می‌شه بعد از دکمه‌ست (هیچ prefetch در کد نیست)."""
    src = (ROOT / "bot" / "main.py").read_text()
    assert "prefetch" not in src.lower()
    block = src[src.index("is_adult = is_adult_url(text)"):src.index("async def _is_url_safe_to_fetch")]
    vid = block[block.index("if file_type == FileType.VIDEO and site not in"):]
    vid = vid[:vid.index("RENAME_ELIGIBLE_SITES")]
    assert "download_file.delay" not in vid and "return" in vid
    assert "if not is_adult and" in block  # کش هوشمند برای ۱۸+ خونده نمی‌شه


def test_send_path_no_vault_mirror_no_file_id_no_cache_for_adult():
    src = (ROOT / "worker" / "tasks.py").read_text()
    send = src[src.index("def send_to_telegram"):src.index("def delete_message_task")]
    m = send.index("await mirror_media_now(bot, message")
    assert "if not is_adult_url(job.url)" in send[m - 500:m]
    assert "mirror_media_bg(" not in send and "mirror_audio_bg(" not in send
    fid = send.index("file_id = None\n", send.index("actual_file_type = FileType.PHOTO"))
    assert "is_adult_url(job.url)" in send[fid - 200:fid]
    assert "if not self_destruct_seconds and not is_adult_url(job.url):" in send
    # فایل در هر حال (موفق/شکست) پاک می‌شه
    assert "finally:\n                # فایل چه با موفقیت" in send
    assert "_remove_job_dir(job_id)" in send[send.rindex("finally:"):]


def test_download_uses_ram_dir_for_adult():
    src = (ROOT / "worker" / "tasks.py").read_text()
    dl = src[src.index("def download_file"):src.index("def download_uploaded_file")]
    assert "prepare_job_dir(settings.TEMP_DIR, job_id, max_size_mb)" in dl
    # شکست دانلود هم پوشه رو پاک می‌کنه
    tail = dl[dl.rindex('logger.error(f"خطا در دانلود: {e}"'):]
    assert "_remove_job_dir(job_id)" in tail


def test_vault_mirror_skipped_for_adult_audio(monkeypatch):
    """«🎵 فقط آهنگ» از یه ویدیوی ۱۸+ هم به انبار نمی‌ره (گیت سمت فراخواننده)."""
    from worker import vault_jobs

    class Msg:
        chat = type("C", (), {"id": 1})()
        audio = type("A", (), {"file_unique_id": "u1", "file_id": "f1", "duration": 200,
                               "title": "t", "performer": "p", "file_size": 1, "mime_type": "audio/mpeg"})()

    monkeypatch.setattr(vault_jobs, "mirror_enabled", lambda: True)
    assert asyncio.run(vault_jobs.mirror_media(object(), Msg(), {"url": PH})) is False
    assert asyncio.run(vault_jobs.mirror_media(object(), Msg(), {"adult": True})) is False


# ------------------------------------------------------------------ لینک مستقیم
def test_direct_link_ttl_short(monkeypatch):
    monkeypatch.delenv("ADULT_DIRECT_LINK_TTL_SECONDS", raising=False)
    assert ap.direct_link_ttl(86400) == 3600
    monkeypatch.setenv("ADULT_DIRECT_LINK_TTL_SECONDS", "300")
    assert ap.direct_link_ttl(86400) == 300
    assert ap.direct_link_ttl(120) == 120


def test_renew_blocked_for_adult_links():
    src = (ROOT / "bot" / "main.py").read_text()
    h = src[src.index("async def cb_renew_direct_link"):]
    h = h[:h.index("renew_direct_link(session")]
    assert "is_adult_url(job.url)" in h


def test_consume_one_shot_removes_file_before_streaming(tmp_path):
    d = tmp_path / "tok123tok123"
    d.mkdir()
    (d / "v.mp4").write_bytes(b"abc" * 1000)
    f, size = ap.consume_one_shot(d / "v.mp4")
    assert not d.exists() and size == 3000
    assert b"".join(ap.iter_and_close(f)) == b"abc" * 1000 and f.closed


async def _adult_job_with_link(mk, token, adult=True):
    async with mk() as s:
        u = await _user(s)
        j = await DownloadJobCRUD.create(
            s, u.id, 1, PH if adult else "https://youtu.be/x", "pornhub" if adult else "youtube"
        )
        from datetime import datetime, timedelta
        await DownloadJobCRUD.set_direct_link(
            s, j.id, token, f"https://dl.example/dl/{token}/v.mp4", datetime.utcnow() + timedelta(minutes=10)
        )
        return j.id


def test_standalone_server_adult_link_is_single_use(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    import db.session
    from webserver import direct_link_server as srv

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path))
    token = "adulttoken000001"
    (tmp_path / token).mkdir()
    (tmp_path / token / "v.mp4").write_bytes(b"secret-bytes")

    async def main():
        engine, mk = await _db()
        monkeypatch.setattr(db.session, "async_session_maker", mk)
        job_id = await _adult_job_with_link(mk, token)
        client = TestClient(TestServer(srv.create_app()))
        await client.start_server()
        try:
            r = await client.get(f"/dl/{token}/v.mp4")
            assert r.status == 200 and await r.read() == b"secret-bytes"
            assert not (tmp_path / token).exists()
            r2 = await client.get(f"/dl/{token}/v.mp4")
            assert r2.status == 404
        finally:
            await client.close()
        async with mk() as s:
            job = await DownloadJobCRUD.get_by_id(s, job_id)
            assert job.direct_link_token is None and job.direct_link_url is None
        await engine.dispose()

    asyncio.run(main())


def test_standalone_server_normal_link_stays(tmp_path, monkeypatch):
    from aiohttp.test_utils import TestClient, TestServer

    import db.session
    from webserver import direct_link_server as srv

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path))
    token = "normaltoken00001"
    (tmp_path / token).mkdir()
    (tmp_path / token / "v.mp4").write_bytes(b"ok")

    async def main():
        engine, mk = await _db()
        monkeypatch.setattr(db.session, "async_session_maker", mk)
        await _adult_job_with_link(mk, token, adult=False)
        client = TestClient(TestServer(srv.create_app()))
        await client.start_server()
        try:
            for _ in range(2):
                r = await client.get(f"/dl/{token}/v.mp4")
                assert r.status == 200
        finally:
            await client.close()
        assert (tmp_path / token / "v.mp4").exists()
        await engine.dispose()

    asyncio.run(main())


def test_webapp_adult_link_is_single_use(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from webapp.app import create_app
    from webapp.deps import get_db

    monkeypatch.setattr(settings, "DIRECT_LINK_DIR", str(tmp_path))
    token = "adulttoken000002"
    (tmp_path / token).mkdir()
    (tmp_path / token / "v.mp4").write_bytes(b"secret-web")
    engine, mk = asyncio.run(_db())
    asyncio.run(_adult_job_with_link(mk, token))

    async def _test_db():
        async with mk() as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = _test_db
    c = TestClient(app, raise_server_exceptions=False)
    r = c.get(f"/dl/{token}/v.mp4")
    assert r.status_code == 200 and r.content == b"secret-web"
    assert not (tmp_path / token).exists()
    assert c.get(f"/dl/{token}/v.mp4").status_code == 404
    asyncio.run(engine.dispose())


def test_adult_direct_link_message_has_no_renew_button():
    from worker import tasks

    sig = inspect.signature(tasks._send_direct_link_message)
    assert "ttl_seconds" in sig.parameters
    src = inspect.getsource(tasks._send_direct_link_message)
    assert re.search(r"short_lived = ttl_seconds is not None", src)


# ------------------------------------------------------------------ selftest
def test_selftest_purge_registry():
    from bot import selftest

    selftest._PURGE.add(77)
    try:
        assert selftest.should_purge(77) and not selftest.should_purge(78)
    finally:
        selftest._PURGE.discard(77)
    src = inspect.getsource(selftest._run_one)
    assert "لینک مخفی" in src and "_disk_probe" in src


@pytest.fixture(autouse=True)
def _clean_sensitive():
    yield
    ap.forget_all_sensitive()


def test_legacy_clear_adult_rows_get_sealed():
    async def main():
        engine, mk = await _db()
        async with mk() as s:
            u = await _user(s)
            j = await DownloadJobCRUD.create(s, u.id, 1, "https://youtu.be/q", "youtube")
        async with engine.begin() as c:  # ردیف قدیمیِ clear (قبل از این قانون)
            await c.execute(text(
                "UPDATE download_jobs SET url=:u, title=:t, telegram_file_id='FID' WHERE id=:i"
            ), {"u": PH, "t": TITLE, "i": j.id})
        async with mk() as s:
            assert await DownloadJobCRUD.seal_legacy_adult_rows(s) == 1
        row = await _raw(engine, j.id)
        assert row["url"].startswith(ap.SEAL_PREFIX) and row["title"].startswith(ap.SEAL_PREFIX)
        assert row["telegram_file_id"] is None
        async with mk() as s:
            assert await DownloadJobCRUD.seal_legacy_adult_rows(s) == 0
        await engine.dispose()

    asyncio.run(main())
