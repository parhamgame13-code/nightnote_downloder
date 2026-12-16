"""Batch 6 audit fixes: quota reservation/throttle/membership cache (11),
ban/bot-off on buttons (12), pending states chat-bound+expiry (13),
support seen-after-delivery (14), admin commands private-only (15),
adult gate recheck on quality/retry callbacks (adult 1)."""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")
os.environ.setdefault("ADMIN_IDS", "1")

import pytest  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from db.crud import (  # noqa: E402
    BotConfigCRUD, DownloadJobCRUD, FileCacheCRUD, SupportMessageCRUD, UserCRUD,
)
from db.models import Base, DownloadStatus, FileType  # noqa: E402
from utils.limits import RateLimiter  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


async def _fresh_maker():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def main_mod(monkeypatch):
    import bot.main as main
    import db.session as db_session

    engine, maker = _run(_fresh_maker())
    monkeypatch.setattr(db_session, "async_session_maker", maker)
    monkeypatch.setattr(main.settings, "ADMIN_IDS", [1])
    monkeypatch.setattr(main.settings, "DIRECT_LINK_ENABLED", False)
    main._maintenance_cache.update(value=False, at=0.0)
    main._member_status_cache.clear()
    main._download_throttle.reset()
    main._retry_attempts.clear()
    for pending in (
        main._pending_support, main._pending_cookies, main._pending_direct_link_name,
        main._pending_upload_direct_link_name, main._pending_broadcast,
    ):
        pending.clear()
    yield main, maker
    main._member_status_cache.clear()
    main._download_throttle.reset()
    main._retry_attempts.clear()
    _run(engine.dispose())


class FakeStatus:
    def __init__(self, chat):
        self.chat = chat
        self.message_id = 999
        self.edits = []
        self.deleted = False

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)

    async def delete(self):
        self.deleted = True


class FakeMessage:
    def __init__(self, user_id, chat_id=None, chat_type="private", text="hi"):
        self.from_user = SimpleNamespace(
            id=user_id, username="u", first_name="F", full_name="F"
        )
        self.chat = SimpleNamespace(
            id=user_id if chat_id is None else chat_id, type=chat_type
        )
        self.text = text
        self.html_text = text
        self.message_id = 10
        self.reply_to_message = None
        self.forward_origin = None
        self.answers = []
        self.status = FakeStatus(self.chat)

    async def answer(self, text, **kwargs):
        self.answers.append(text)
        return FakeStatus(self.chat)

    async def reply(self, text, **kwargs):
        self.answers.append(text)
        return self.status

    async def edit_text(self, text, **kwargs):
        self.answers.append(text)

    async def edit_reply_markup(self, **kwargs):
        pass

    async def delete(self):
        pass


class FakeCallback:
    def __init__(self, user_id, data, chat_id=None, chat_type="private"):
        self.from_user = SimpleNamespace(
            id=user_id, username="u", first_name="F", full_name="F"
        )
        self.data = data
        self.message = FakeMessage(user_id, chat_id=chat_id, chat_type=chat_type)
        self.message.message_id = 555
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append((text, kwargs.get("show_alert", False)))


async def _make_user(maker, telegram_id=50, **flags):
    async with maker() as s:
        user = await UserCRUD.get_or_create(s, telegram_id=telegram_id, full_name="F")
        for key, value in flags.items():
            setattr(user, key, value)
        await s.commit()
        return user


async def _make_job(maker, user_pk, url="https://youtube.com/watch?v=x",
                    status=DownloadStatus.PENDING, created_at=None, chat_id=50):
    async with maker() as s:
        job = await DownloadJobCRUD.create(
            s, user_id=user_pk, chat_id=chat_id, url=url,
            detected_site="youtube", file_type=FileType.VIDEO,
        )
        job.status = status
        if created_at is not None:
            job.created_at = created_at
        await s.commit()
        return job


async def _job_status(maker, job_id):
    async with maker() as s:
        job = await DownloadJobCRUD.get_by_id(s, job_id)
        return job.status if job else None


# ---------------------------------------------------------------------------
# 11. quota / throttle / membership cache
# ---------------------------------------------------------------------------

def test_rate_limiter_burst_window():
    limiter = RateLimiter(max_events=3, window_seconds=10.0)
    assert [limiter.allow(7, now=100.0 + i) for i in range(4)] == [True, True, True, False]
    assert limiter.allow(8, now=103.0) is True  # کاربر دیگه جدا حساب می‌شه
    assert limiter.allow(7, now=111.0) is True  # پنجره رد شده


def test_reserve_job_concurrent_quota(main_mod):
    main, maker = main_mod

    async def scenario():
        async with maker() as s:
            await BotConfigCRUD.set(s, main.DAILY_LIMIT_KEY, "2")
        results = await asyncio.gather(*[
            main._reserve_job(
                telegram_id=50, username="u", full_name="F",
                chat_id=50, url=f"https://youtube.com/watch?v={i}",
                detected_site="youtube", file_type=FileType.VIDEO,
            )
            for i in range(5)
        ])
        jobs = [job for job, _ in results if job is not None]
        refused = [text for job, text in results if job is None]
        async with maker() as s:
            user = await UserCRUD.get_by_id(s, 50)
            count = await DownloadJobCRUD.count_today_by_user(s, user.id, only_uploads=False)
        return jobs, refused, count

    jobs, refused, count = _run(scenario())
    assert len(jobs) == 2 and len(refused) == 3 and all(refused)
    assert count == 2


def test_cached_send_counts_quota(main_mod, monkeypatch):
    main, maker = main_mod
    url = "https://open.spotify.com/track/abc123"
    sent = []

    async def fake_send_cached(message, cached, requester=None):
        sent.append(cached.telegram_file_id)

    async def fake_safe(_url):
        return True

    monkeypatch.setattr(main, "_send_cached_file", fake_send_cached)
    monkeypatch.setattr(main, "_is_url_safe_to_fetch", fake_safe)

    async def scenario():
        from utils.cache_key import get_cache_hash

        async with maker() as s:
            await BotConfigCRUD.set(s, main.DAILY_LIMIT_KEY, "1")
            await FileCacheCRUD.create(
                s, url_hash=get_cache_hash(url, "best", "audio"), source_url=url,
                quality="best", telegram_file_id="file123",
                file_type=FileType.AUDIO, file_name="song.mp3", title="Song",
            )
        first = FakeMessage(50, text=url)
        await main.handle_message(first)
        second = FakeMessage(50, text=url)
        await main.handle_message(second)
        async with maker() as s:
            user = await UserCRUD.get_by_id(s, 50)
            count = await DownloadJobCRUD.count_today_by_user(s, user.id, only_uploads=False)
        return first, second, count

    first, second, count = _run(scenario())
    assert sent == ["file123"]  # دومی از کش هم ارسال نشد: سهمیه پره
    assert count == 1  # ارسال کش‌شده job DONE ساخته و شمرده شده
    assert second.status.edits and "سقف" in second.status.edits[-1]


def test_throttle_blocks_link_burst(main_mod, monkeypatch):
    main, maker = main_mod

    async def fake_safe(_url):
        return True

    monkeypatch.setattr(main, "_is_url_safe_to_fetch", fake_safe)
    for _ in range(5):
        assert main._download_throttle.allow(50)
    msg = FakeMessage(50, text="https://open.spotify.com/track/abc123")
    _run(main.handle_message(msg))
    assert msg.answers and "آهسته‌تر" in msg.answers[-1]

    async def count_jobs():
        async with maker() as s:
            user = await UserCRUD.get_by_id(s, 50)
            return 0 if not user else await DownloadJobCRUD.count_today_by_user(s, user.id)

    assert _run(count_jobs()) == 0


def test_membership_status_cached(main_mod, monkeypatch):
    main, maker = main_mod
    calls = []
    state = {"status": "left"}

    class FakeBot:
        async def get_chat_member(self, chat_id, user_id):
            calls.append((chat_id, user_id))
            return SimpleNamespace(status=state["status"])

    monkeypatch.setattr(main, "bot", FakeBot())

    async def scenario():
        async with maker() as s:
            await main._save_force_join_channels(
                s, [{"id": "@needed", "title": "N", "link": "https://t.me/needed"}]
            )
        first = await main._find_unjoined_channels(77)
        second = await main._find_unjoined_channels(77)
        assert len(calls) == 1  # دومی از کش خونده شد، نه تلگرام
        state["status"] = "member"
        still = await main._find_unjoined_channels(77)
        refreshed = await main._find_unjoined_channels(77, force_refresh=True)
        # خاموش‌کردن عضویت اجباری بلافاصله اثر می‌کنه (کانفیگ کش نمی‌شه)
        async with maker() as s:
            await BotConfigCRUD.set(s, main.FORCE_JOIN_ENABLED_KEY, "false")
        off = await main._find_unjoined_channels(77)
        return first, second, still, refreshed, off

    first, second, still, refreshed, off = _run(scenario())
    assert [c["id"] for c in first] == ["@needed"]
    assert [c["id"] for c in second] == ["@needed"]
    assert [c["id"] for c in still] == ["@needed"]  # داخل TTL
    assert refreshed == [] and off == []
    assert len(calls) == 2


def test_retry_quota_check_and_attempt_cap(main_mod, monkeypatch):
    main, maker = main_mod
    delays = []
    monkeypatch.setattr(
        main, "download_file",
        SimpleNamespace(delay=lambda job_id, quality: delays.append(job_id)
                        or SimpleNamespace(id="task1")),
    )

    async def scenario():
        user = await _make_user(maker, 50)
        async with maker() as s:
            await BotConfigCRUD.set(s, main.DAILY_LIMIT_KEY, "1")
        # یه job موفق امروز (سهمیه پر) + job ناموفق برای retry
        await _make_job(maker, user.id, status=DownloadStatus.DONE)
        failed = await _make_job(maker, user.id, status=DownloadStatus.FAILED)
        cb = FakeCallback(50, f"retry_dl:{failed.id}")
        await main.retry_download_callback(cb)
        assert delays == [] and cb.answers and "سقف" in cb.answers[-1][0]
        assert await _job_status(maker, failed.id) == DownloadStatus.FAILED
        return user, failed

    user, failed = _run(scenario())

    async def scenario2():
        # سهمیه رو باز کن؛ retry باید موفق بشه و سهمیه‌ی امروز رو بخوره
        async with maker() as s:
            await BotConfigCRUD.set(s, main.DAILY_LIMIT_KEY, "10")
            job = await DownloadJobCRUD.get_by_id(s, failed.id)
            job.created_at = datetime.utcnow() - timedelta(days=1)
            await s.commit()
        for attempt in range(3):
            main._download_throttle.reset()
            cb = FakeCallback(50, f"retry_dl:{failed.id}")
            await main.retry_download_callback(cb)
            assert len(delays) == attempt + 1
            async with maker() as s:
                job = await DownloadJobCRUD.get_by_id(s, failed.id)
                assert job.created_at.date() == datetime.utcnow().date()
                job.status = DownloadStatus.FAILED  # دوباره شکست خورد
                await s.commit()
        # چهارمین retry دستی: سقف تلاش
        main._download_throttle.reset()
        cb = FakeCallback(50, f"retry_dl:{failed.id}")
        await main.retry_download_callback(cb)
        assert len(delays) == 3
        assert cb.answers and "سقف" in cb.answers[-1][0]

    _run(scenario2())


# ---------------------------------------------------------------------------
# 12 + adult 1. ban / bot-off / adult gate on download callbacks
# ---------------------------------------------------------------------------

def test_quality_callback_rechecks_ban_bot_off_and_adult(main_mod, monkeypatch):
    main, maker = main_mod
    started = []

    async def fake_start(chat_id, status_message_id, job_id, code, want_direct_link=False, **kw):
        started.append(job_id)
        return True

    monkeypatch.setattr(main, "_start_download_job", fake_start)

    async def scenario():
        user = await _make_user(maker, 50, is_banned=True)
        job = await _make_job(maker, user.id)
        cb = FakeCallback(50, f"quality:{job.id}:best")
        await main.quality_callback(cb)
        assert started == [] and "محدود" in cb.answers[-1][0]
        assert await _job_status(maker, job.id) == DownloadStatus.PENDING

        async with maker() as s:
            row = await UserCRUD.get_by_id(s, 50)
            row.is_banned = False
            await s.commit()
            await BotConfigCRUD.set(s, "bot_enabled", "false")
        cb = FakeCallback(50, f"quality:{job.id}:best")
        await main.quality_callback(cb)
        assert started == [] and "خاموشه" in cb.answers[-1][0]
        assert await _job_status(maker, job.id) == DownloadStatus.PENDING

        # job بزرگسال: بخش خاموش -> دکمه‌ی قدیمی کار نمی‌کنه
        async with maker() as s:
            await BotConfigCRUD.set(s, "bot_enabled", "true")
        adult_job = await _make_job(maker, user.id, url="https://www.pornhub.com/view_video.php?viewkey=x")
        cb = FakeCallback(50, f"quality:{adult_job.id}:best")
        await main.quality_callback(cb)
        assert started == [] and "غیرفعاله" in cb.answers[-1][0]

        # بخش روشن ولی تأیید سن نداره -> باز هم نه
        async with maker() as s:
            await BotConfigCRUD.set(s, main.ADULT_ENABLED_KEY, "true")
        cb = FakeCallback(50, f"quality:{adult_job.id}:best")
        await main.quality_callback(cb)
        assert started == [] and "تأیید سن" in cb.answers[-1][0]
        assert await _job_status(maker, adult_job.id) == DownloadStatus.PENDING

        # تأیید سن + بخش روشن -> شروع می‌شه
        async with maker() as s:
            row = await UserCRUD.get_by_id(s, 50)
            row.adult_confirmed = True
            await s.commit()
        cb = FakeCallback(50, f"quality:{adult_job.id}:best")
        await main.quality_callback(cb)
        assert started == [adult_job.id]

    _run(scenario())


def test_retry_callback_rechecks_ban_and_adult(main_mod, monkeypatch):
    main, maker = main_mod
    delays = []
    monkeypatch.setattr(
        main, "download_file",
        SimpleNamespace(delay=lambda job_id, quality: delays.append(job_id)
                        or SimpleNamespace(id="task1")),
    )

    async def scenario():
        user = await _make_user(maker, 50, is_banned=True, adult_confirmed=True)
        job = await _make_job(
            maker, user.id, url="https://www.pornhub.com/view_video.php?viewkey=x",
            status=DownloadStatus.FAILED,
        )
        cb = FakeCallback(50, f"retry_dl:{job.id}")
        await main.retry_download_callback(cb)
        assert delays == [] and "محدود" in cb.answers[-1][0]

        async with maker() as s:
            row = await UserCRUD.get_by_id(s, 50)
            row.is_banned = False
            await s.commit()
        # بخش ۱۸+ خاموشه (پیش‌فرض): retry دکمه‌ی قدیمی هم رد می‌شه
        cb = FakeCallback(50, f"retry_dl:{job.id}")
        await main.retry_download_callback(cb)
        assert delays == [] and "غیرفعاله" in cb.answers[-1][0]
        assert await _job_status(maker, job.id) == DownloadStatus.FAILED

    _run(scenario())


# ---------------------------------------------------------------------------
# 13. pending states: chat-bound + expiry
# ---------------------------------------------------------------------------

def test_pending_map_chat_bound_and_expiry(main_mod):
    main, _maker = main_mod
    pending = main._PendingMap(ttl=600)
    pending.set(50, 50, "value")
    assert pending.get(50, 50) == "value"
    assert pending.has(50, 50)
    # چت دیگه: مصرف نمی‌شه و پاک هم نمی‌شه
    assert pending.get(50, -100) is None
    assert not pending.has(50, -100)
    assert pending.pop(50, -100, None) is None
    assert pending.get(50, 50) == "value"
    # انقضا
    pending._data[50] = (50, 0.0, "value")
    assert pending.get(50, 50) is None
    assert 50 not in pending
    # لغو
    pending.set(50, 50, "value")
    pending.discard(50)
    assert not pending.has(50, 50)


def test_pending_support_not_consumed_in_group(main_mod, monkeypatch):
    main, maker = main_mod
    admin_sent = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            admin_sent.append((chat_id, text))
            return SimpleNamespace(message_id=1)

    monkeypatch.setattr(main, "bot", FakeBot())

    async def scenario():
        main._pending_support.set(50, 50)  # دکمه‌ی پشتیبانی تو پیوی
        group_msg = FakeMessage(50, chat_id=-100, chat_type="group", text="سلام گروه")
        await main.handle_message(group_msg)
        async with maker() as s:
            unseen = await SupportMessageCRUD.count_unseen(s)
        assert unseen == 0 and admin_sent == []
        # همون کاربر تو پیوی: پیام پشتیبانی ثبت و برای ادمین فرستاده می‌شه
        private_msg = FakeMessage(50, text="کمک می‌خوام")
        await main.handle_message(private_msg)
        async with maker() as s:
            unseen = await SupportMessageCRUD.count_unseen(s)
        assert unseen == 1 and len(admin_sent) == 1
        assert not main._pending_support.has(50, 50)  # مصرف و پاک شد

    _run(scenario())


# ---------------------------------------------------------------------------
# 14. support seen only after delivery
# ---------------------------------------------------------------------------

def test_support_inbox_seen_only_after_delivery(main_mod):
    main, maker = main_mod

    async def scenario():
        async with maker() as s:
            await SupportMessageCRUD.add(s, 50, "مشکل دارم", username="u", full_name="F")

        failing = FakeMessage(1)

        async def boom(text, **kwargs):
            raise RuntimeError("telegram down")

        failing.answer = boom
        with pytest.raises(RuntimeError):
            await main.support_inbox_handler(failing)
        async with maker() as s:
            assert await SupportMessageCRUD.count_unseen(s) == 1  # گم نشد

        ok = FakeMessage(1)
        await main.support_inbox_handler(ok)
        assert ok.answers and "مشکل دارم" in ok.answers[-1]
        async with maker() as s:
            assert await SupportMessageCRUD.count_unseen(s) == 0

    _run(scenario())


# ---------------------------------------------------------------------------
# 15. admin commands/callbacks private-only
# ---------------------------------------------------------------------------

def test_admin_commands_private_only(main_mod):
    main, maker = main_mod

    async def scenario():
        await _make_user(maker, 50)
        async with maker() as s:
            await SupportMessageCRUD.add(s, 50, "پیام محرمانه", username="u", full_name="F")

        for handler, text in [
            (main.support_inbox_handler, "/support"),
            (main.userinfo_handler, "/userinfo 50"),
            (main.admin_panel_handler, "/admin"),
            (main.stats_handler, "/stats"),
        ]:
            msg = FakeMessage(1, chat_id=-100, chat_type="group", text=text)
            await handler(msg)
            assert msg.answers and "چت خصوصی" in msg.answers[-1], text
            assert "محرمانه" not in msg.answers[-1]

        async with maker() as s:
            assert await SupportMessageCRUD.count_unseen(s) == 1  # دست نخورده

        # دکمه‌ی پنل ادمین تو گروه هم کار نمی‌کنه
        cb = FakeCallback(1, "adm:support", chat_id=-100, chat_type="group")
        await main.admin_panel_callback(cb)
        assert cb.answers and "چت خصوصی" in cb.answers[-1][0]
        async with maker() as s:
            assert await SupportMessageCRUD.count_unseen(s) == 1

        # تو پیوی مثل قبل کار می‌کنه
        msg = FakeMessage(1, text="/support")
        await main.support_inbox_handler(msg)
        assert "پیام محرمانه" in msg.answers[-1]
        async with maker() as s:
            assert await SupportMessageCRUD.count_unseen(s) == 0

    _run(scenario())
