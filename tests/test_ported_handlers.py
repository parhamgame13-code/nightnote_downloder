"""
تست CRUD قابلیت‌های جدید (پرمیوم/تأیید ۱۸+/پیام پشتیبانی) و هندلرهای بات با
آبجکت‌های فیک (بدون تلگرام واقعی): حالت تعمیر، عضویت اجباری lenient،
آپلود کوکی، فال‌بک دکمه‌های رنگی و گیت ۱۸+ در گروه.
"""
import asyncio
import os
import tempfile
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from db.crud import BotConfigCRUD, SupportMessageCRUD, UserCRUD
from db.models import Base
from utils.button_style import ButtonStyleFallbackMiddleware, markup_has_style, strip_styles


async def _fresh_maker():
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- CRUD
def test_premium_and_adult_flags():
    async def main():
        engine, maker = await _fresh_maker()
        async with maker() as s:
            assert await UserCRUD.set_premium(s, 5, True) is False  # کاربر نیست
            await UserCRUD.get_or_create(s, telegram_id=5, full_name="t")
            user = await UserCRUD.get_by_id(s, 5)
            assert not user.is_premium and not user.adult_confirmed
            assert await UserCRUD.set_premium(s, 5, True)
            assert await UserCRUD.set_adult_confirmed(s, 5)
            user = await UserCRUD.get_by_id(s, 5)
            assert user.is_premium and user.adult_confirmed
            await UserCRUD.set_premium(s, 5, False)
            assert not (await UserCRUD.get_by_id(s, 5)).is_premium
        await engine.dispose()
    _run(main())


def test_support_messages_unseen_flow():
    async def main():
        engine, maker = await _fresh_maker()
        async with maker() as s:
            for i in range(3):
                await SupportMessageCRUD.add(s, 100 + i, f"msg {i}", username="u", full_name="F")
            assert await SupportMessageCRUD.count_unseen(s) == 3
            first = await SupportMessageCRUD.list_unseen(s, limit=2)
            assert [m.text for m in first] == ["msg 0", "msg 1"]
            assert await SupportMessageCRUD.mark_seen(s, [m.id for m in first]) == 2
            assert await SupportMessageCRUD.count_unseen(s) == 1
            assert await SupportMessageCRUD.mark_seen(s, []) == 0
            long = await SupportMessageCRUD.add(s, 1, "x" * 9000)
            assert len(long.text) == 4000
        await engine.dispose()
    _run(main())


# ---------------------------------------------------------------- button style fallback
def _styled_markup():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="a", callback_data="a", style="success"),
        InlineKeyboardButton(text="b", callback_data="b"),
    ]])


def test_strip_styles_copy():
    m = _styled_markup()
    clean = strip_styles(m)
    assert markup_has_style(m) and not markup_has_style(clean)
    assert [b.text for b in clean.inline_keyboard[0]] == ["a", "b"]


def test_style_fallback_retries_without_style():
    mw = ButtonStyleFallbackMiddleware()
    calls = []

    async def make_request(bot, method):
        calls.append(markup_has_style(method.reply_markup))
        if markup_has_style(method.reply_markup):
            raise TelegramBadRequest(method=method, message="Bad Request: can't parse inline keyboard button: style")
        return "ok"

    method = SendMessage(chat_id=1, text="hi", reply_markup=_styled_markup())
    assert _run(mw(make_request, None, method)) == "ok"
    assert calls == [True, False]
    # بعد از اولین رد، دیگه اصلاً با style نمی‌فرسته (بدون درخواست دوبل)
    calls.clear()
    method2 = SendMessage(chat_id=1, text="hi", reply_markup=_styled_markup())
    assert _run(mw(make_request, None, method2)) == "ok"
    assert calls == [False]


def test_style_fallback_does_not_swallow_other_errors():
    mw = ButtonStyleFallbackMiddleware()

    async def make_request(bot, method):
        raise TelegramBadRequest(method=method, message="Bad Request: chat not found")

    with pytest.raises(TelegramBadRequest):
        _run(mw(make_request, None, SendMessage(chat_id=1, text="x", reply_markup=_styled_markup())))
    assert mw.styles_supported is True


# ---------------------------------------------------------------- bot handlers with fakes
@pytest.fixture
def main_mod(monkeypatch):
    import bot.main as main
    import db.session as db_session

    engine, maker = _run(_fresh_maker())
    monkeypatch.setattr(db_session, "async_session_maker", maker)
    monkeypatch.setattr(main.settings, "ADMIN_IDS", [1])
    main._maintenance_cache.update(value=False, at=0.0)
    yield main, maker
    main._maintenance_cache.update(value=False, at=0.0)
    main._pending_cookies.clear()
    _run(engine.dispose())


class FakeMessage:
    def __init__(self, user_id, chat_type="private", text="hi", document=None):
        self.from_user = SimpleNamespace(id=user_id, username="u", first_name="F", full_name="F")
        self.chat = SimpleNamespace(id=user_id, type=chat_type)
        self.text = text
        self.document = document
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)

    async def reply(self, text, **kwargs):
        self.answers.append(text)


def test_maintenance_blocks_users_but_not_admins(main_mod):
    main, maker = main_mod

    async def scenario():
        async with maker() as s:
            await BotConfigCRUD.set(s, main.MAINTENANCE_KEY, "true")
        mw = main._MaintenanceMiddleware()
        handled = []

        async def handler(event, data):
            handled.append(event.from_user.id)

        user_msg, admin_msg, group_msg = FakeMessage(50), FakeMessage(1), FakeMessage(51, chat_type="group")
        await mw(handler, user_msg, {})
        await mw(handler, admin_msg, {})
        await mw(handler, group_msg, {})
        return handled, user_msg, group_msg

    handled, user_msg, group_msg = _run(scenario())
    assert handled == [1]
    assert user_msg.answers and "به‌روزرسانی" in user_msg.answers[0]
    assert group_msg.answers == []  # گروه‌ها اسپم نمی‌شن


def test_force_join_ignores_channels_bot_cannot_check(main_mod, monkeypatch):
    main, maker = main_mod

    class FakeBot:
        async def get_chat_member(self, chat_id, user_id):
            if chat_id == "@broken":
                raise RuntimeError("bot is not a member of the channel chat")
            return SimpleNamespace(status="left" if chat_id == "@needed" else "member")

    monkeypatch.setattr(main, "bot", FakeBot())

    async def scenario():
        async with maker() as s:
            await main._save_force_join_channels(s, [
                {"id": "@broken", "title": "B", "link": None},
                {"id": "@needed", "title": "N", "link": "https://t.me/needed"},
                {"id": "@joined", "title": "J", "link": "https://t.me/joined"},
            ])
        missing = await main._find_unjoined_channels(77)
        admin_missing = await main._find_unjoined_channels(1)
        async with maker() as s:
            await BotConfigCRUD.set(s, main.FORCE_JOIN_ENABLED_KEY, "false")
        off_missing = await main._find_unjoined_channels(77)
        return missing, admin_missing, off_missing

    missing, admin_missing, off_missing = _run(scenario())
    assert [c["id"] for c in missing] == ["@needed"]
    assert admin_missing == [] and off_missing == []


def test_join_keyboard_hides_private_link_text():
    import bot.main as main

    kb = main._join_keyboard([
        {"id": "-1001", "title": "", "link": "https://t.me/+Secret"},
        {"id": "-1002", "title": "NoLink", "link": None},
    ])
    rows = kb.inline_keyboard
    assert rows[0][0].url == "https://t.me/+Secret" and "Secret" not in rows[0][0].text
    assert len(rows) == 2 and rows[-1][0].callback_data == "checkjoin"


def test_cookie_upload_validates_and_saves(main_mod, monkeypatch, tmp_path):
    main, _maker = main_mod
    target = tmp_path / "cookies.txt"
    payload = {"data": b"garbage"}

    class FakeBot:
        async def download(self, doc, destination):
            destination.write(payload["data"])

    monkeypatch.setattr(main, "bot", FakeBot())
    main._pending_cookies[1] = str(target)
    doc = SimpleNamespace(file_size=100, file_id="f")

    bad = FakeMessage(1, document=doc)
    _run(main.cookie_upload_handler(bad))
    assert "معتبر نیست" in bad.answers[0] and not target.exists() and 1 in main._pending_cookies

    payload["data"] = b".example.com\tTRUE\t/\tFALSE\t0\tsid\tv\n"
    good = FakeMessage(1, document=doc)
    _run(main.cookie_upload_handler(good))
    assert "ذخیره شد" in good.answers[0] and target.exists() and 1 not in main._pending_cookies


def test_cookie_upload_skips_when_not_pending(main_mod):
    main, _ = main_mod
    with pytest.raises(main.SkipHandler):
        _run(main.cookie_upload_handler(FakeMessage(1, document=SimpleNamespace(file_size=1))))
    main._pending_cookies[2] = "/tmp/x"  # کاربر عادی حتی با state هم رد می‌شه
    with pytest.raises(main.SkipHandler):
        _run(main.cookie_upload_handler(FakeMessage(2, document=SimpleNamespace(file_size=1))))


def test_card_keyboard_leads_into_quality_and_mp3():
    import bot.main as main

    kb = main._card_keyboard(42).inline_keyboard
    data = [row[0].callback_data for row in kb]
    assert data == ["card_v:42", "quality:42:mp3v", "cancel_dl:42"]
    assert "mp3v" in main.QUALITY_LABELS


# ---------------------------------------------------------------- worker yt-dlp args
def test_worker_extra_args(monkeypatch, tmp_path):
    import worker.tasks as tasks

    cookie = tmp_path / "cookies.txt"
    cookie.write_text(".x.com\tTRUE\t/\tFALSE\t0\ta\tb\n")
    monkeypatch.setattr(tasks.settings, "COOKIES_FILE", str(cookie))
    monkeypatch.setattr(tasks.settings, "YTDLP_POT_PROVIDER_URL", "http://pot:4416")
    monkeypatch.setattr(tasks.settings, "YTDLP_FRAGMENTS", 1)  # -N جدا تست می‌شه

    generic = tasks._extra_args("https://www.example.com/watch/1")
    assert ["--add-header", "Referer:https://www.example.com/"] == generic[:2]
    # --cookies باید کپی موقت باشه نه فایل اصلی: yt-dlp آخر کار jar رو
    # بازنویسی می‌کنه و سشن ردشده sessionid رو از فایل اصلی پاک می‌کرد
    # (utils/cookies_file.ytdlp_cookie_args)
    assert generic[-2] == "--cookies"
    used = generic[-1]
    assert used != str(cookie)
    assert os.path.basename(used).startswith("nn-cookies-") and used.endswith(".txt")
    assert os.path.dirname(used) == tempfile.gettempdir()
    with open(used, encoding="utf-8") as fh:
        assert fh.read() == ".x.com\tTRUE\t/\tFALSE\t0\ta\tb\n"
    assert oct(os.stat(used).st_mode)[-3:] == "600"
    assert cookie.read_text() == ".x.com\tTRUE\t/\tFALSE\t0\ta\tb\n"

    yt = tasks._extra_args("https://www.youtube.com/watch?v=1")
    assert "youtubepot-bgutilhttp:base_url=http://pot:4416" in yt
    assert "--cookies" not in yt and "--add-header" not in yt  # یوتیوب کوکی رو فقط تو retry می‌گیره

    ig = tasks._extra_args("https://www.instagram.com/reel/abc/")
    assert ig == []  # اینستاگرام منطق «اول بی‌کوکی» خودش رو داره

    assert tasks._impersonate_args("https://www.youtube.com/watch?v=1") == []
    assert tasks.MP3_FROM_VIDEO_QUALITY == "mp3v"


def test_worker_geo_proxy_concurrent_fragments(monkeypatch):
    import worker.tasks as tasks

    monkeypatch.setattr(tasks.settings, "COOKIES_FILE", None)
    monkeypatch.setattr(tasks.settings, "GEO_PROXY", "socks5h://127.0.0.1:1")
    monkeypatch.setattr(tasks.settings, "GEO_PROXY_FRAGMENTS", 8)
    ph = tasks._extra_args("https://www.pornhub.com/view_video.php?viewkey=x")
    assert ph[-4:] == ["--proxy", "socks5h://127.0.0.1:1", "--concurrent-fragments", "8"]
    monkeypatch.setattr(tasks.settings, "YTDLP_FRAGMENTS", 1)
    other = tasks._extra_args("https://www.example.com/v/1")
    assert "--concurrent-fragments" not in other and "--proxy" not in other
    monkeypatch.setattr(tasks.settings, "GEO_PROXY_FRAGMENTS", 1)
    assert "--concurrent-fragments" not in tasks._extra_args("https://www.pornhub.com/view_video.php?viewkey=x")


def test_worker_general_concurrent_fragments(monkeypatch):
    import worker.tasks as tasks

    monkeypatch.setattr(tasks.settings, "COOKIES_FILE", None)
    monkeypatch.setattr(tasks.settings, "GEO_PROXY", "socks5h://127.0.0.1:1")
    monkeypatch.setattr(tasks.settings, "GEO_PROXY_FRAGMENTS", 8)
    monkeypatch.setattr(tasks.settings, "YTDLP_FRAGMENTS", 4)
    other = tasks._extra_args("https://www.dailymotion.com/video/x1")
    assert other[-2:] == ["--concurrent-fragments", "4"] and "--proxy" not in other
    assert other.count("--concurrent-fragments") == 1
    # سایت‌های پروکسی‌شده همچنان مقدار خودشون (8) رو می‌گیرن، نه دوتا -N
    ph = tasks._extra_args("https://www.pornhub.com/view_video.php?viewkey=x")
    assert ph[-4:] == ["--proxy", "socks5h://127.0.0.1:1", "--concurrent-fragments", "8"]
    assert ph.count("--concurrent-fragments") == 1
    monkeypatch.setattr(tasks.settings, "YTDLP_FRAGMENTS", 0)
    assert "--concurrent-fragments" not in tasks._extra_args("https://www.dailymotion.com/video/x1")


def test_style_fallback_keeps_colors_when_retry_also_fails():
    mw = ButtonStyleFallbackMiddleware()

    async def make_request(bot, method):
        raise TelegramBadRequest(method=method, message="Bad Request: can't parse inline keyboard button: url")

    with pytest.raises(TelegramBadRequest):
        _run(mw(make_request, None, SendMessage(chat_id=1, text="x", reply_markup=_styled_markup())))
    assert mw.styles_supported is True
