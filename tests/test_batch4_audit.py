"""تست‌های Batch 4 آدیت: ایموجی پریمیوم داخل لینک/کد/pre/tg-emoji موجود،
توالی‌های رنگ‌پوست/ZWJ، فال‌بک ارسال ساده، escape متن کاربر، جواب گرفتن
همه‌ی کالبک‌ها و پیش‌نمایش broadcast بلند."""
import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "123456:TEST-TOKEN-DO-NOT-USE")

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from bot import premium_emoji_middleware as pem
from db.models import Base
from utils import premium_emoji as pe
from utils.metadata import MediaMetadata, format_metadata_message
from utils.telegram_html import truncate_html


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _prime_emoji():
    old = dict(pe._cache)
    pe._cache.update({
        "loaded": True, "active": True,
        "map": dict(pe._DEFAULT_MAP), "db_map": {},
    })
    yield
    pe._cache.update(old)


# ---------------------------------------------------------- premium emoji HTML
@pytest.mark.parametrize("wrapped", [
    '<a href="https://example.com">✅ لینک</a>',
    "<code>✅</code>",
    "<pre>✅ کد</pre>",
    "<pre><code>✅</code></pre>",
    '<tg-emoji emoji-id="123456">✅</tg-emoji>',
    '<a href="https://example.com/✅">متن</a>',
])
def test_premium_emoji_not_injected_inside_protected_html(wrapped):
    out = _run(pe.render_message_emoji(wrapped + " ✅"))
    # داخل ناحیه‌ی محافظت‌شده دست‌نخورده، بیرونش پریمیوم
    assert out.startswith(wrapped + " ")
    assert out.count("<tg-emoji") == wrapped.count("<tg-emoji") + 1
    assert out.endswith(">✅</tg-emoji>")


def test_premium_emoji_still_rendered_in_bold():
    out = _run(pe.render_message_emoji("<b>✅ انجام شد</b>"))
    assert "<b><tg-emoji" in out and ">✅</tg-emoji> انجام شد</b>" in out


def test_skin_tone_and_zwj_sequences_not_split():
    out = _run(pe.render_message_emoji("👍🏽 خوبه 👩🏽‍💻 کد ✅"))
    assert "👍🏽" in out and "👩🏽‍💻" in out
    assert out.count("<tg-emoji") == 1  # فقط ✅ پریمیوم شده
    assert out.endswith(">✅</tg-emoji>")


def test_emoji_after_skin_tone_still_renders():
    out = _run(pe.render_message_emoji("👍🏽✅"))
    assert out.startswith("👍🏽<tg-emoji")


def test_button_skin_tone_not_split():
    text, emoji_id = _run(pe.render_button_emoji("👍🏽 تنظیمات"))
    assert (text, emoji_id) == ("👍🏽 تنظیمات", None)
    text, emoji_id = _run(pe.render_button_emoji("⚙️ تنظیمات"))
    assert text == "تنظیمات" and emoji_id


def test_rich_markdown_code_and_links_untouched():
    src = "`✅` [✅ لینک](https://example.com) ![✅](tg://emoji?id=1) ✅\n```\n✅\n```"
    out = _run(pe.render_rich_emoji(src, markdown=True))
    assert "`✅`" in out
    assert "[✅ لینک](https://example.com)" in out
    assert "![✅](tg://emoji?id=1)" in out
    assert "```\n✅\n```" in out
    assert out.count("tg://emoji?id=") == 2  # یکی موجود + فقط ✅ آزاد


# ---------------------------------------------------------- middleware fallback
def _method():
    return SendMessage(
        chat_id=1, text="✅ انجام شد", parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⚙️ تنظیمات", callback_data="x"),
        ]]),
    )


def test_middleware_falls_back_to_plain_on_entity_rejection():
    mw = pem.PremiumEmojiRequestMiddleware()
    seen = []

    async def make_request(bot, method):
        seen.append((method.text, method.reply_markup.inline_keyboard[0][0].text,
                     method.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id))
        if len(seen) == 1:
            raise TelegramBadRequest(
                method=method,
                message="Bad Request: can't parse entities: Unsupported start tag",
            )
        return "ok"

    assert _run(mw(make_request, None, _method())) == "ok"
    assert "<tg-emoji" in seen[0][0] and seen[0][2]  # تلاش اول پریمیوم
    assert seen[1] == ("✅ انجام شد", "⚙️ تنظیمات", None)  # فال‌بک ساده


def test_middleware_falls_back_when_rendering_fails(monkeypatch):
    async def boom(text):
        raise RuntimeError("db down")

    monkeypatch.setattr(pem, "render_message_emoji", boom)
    mw = pem.PremiumEmojiRequestMiddleware()
    seen = []

    async def make_request(bot, method):
        seen.append(method.text)
        return "ok"

    assert _run(mw(make_request, None, _method())) == "ok"
    assert seen == ["✅ انجام شد"]


def test_middleware_no_retry_on_unrelated_rejection():
    mw = pem.PremiumEmojiRequestMiddleware()
    calls = 0

    async def make_request(bot, method):
        nonlocal calls
        calls += 1
        raise TelegramBadRequest(method=method, message="Bad Request: chat not found")

    with pytest.raises(TelegramBadRequest):
        _run(mw(make_request, None, _method()))
    assert calls == 1


# ---------------------------------------------------------- escaping
def test_metadata_message_escapes_user_controlled_fields():
    out = format_metadata_message(MediaMetadata(
        title="a<b>&c", artist="x<script>", album="1<2", genre="a&b"))
    assert "a&lt;b&gt;&amp;c" in out
    assert "<script>" not in out and "1&lt;2" in out and "a&amp;b" in out


@pytest.fixture
def main_mod(monkeypatch):
    import bot.main as main
    import db.session as db_session

    async def fresh():
        engine = create_async_engine(
            "sqlite+aiosqlite://", poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return engine, async_sessionmaker(engine, expire_on_commit=False)

    engine, maker = _run(fresh())
    monkeypatch.setattr(db_session, "async_session_maker", maker)
    monkeypatch.setattr(main.settings, "ADMIN_IDS", [1])
    yield main
    _run(engine.dispose())


def test_start_handler_escapes_first_name(main_mod):
    answers = []

    async def answer(text, **kwargs):
        answers.append(text)

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=42, username="u", first_name="a<b>&"),
        answer=answer,
    )
    _run(main_mod.start_handler(message))
    assert "a&lt;b&gt;&amp;" in answers[0]
    assert "a<b>" not in answers[0]


# ---------------------------------------------------------- callbacks always answer
class _FakeCallback:
    def __init__(self, data):
        self.data = data
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


def test_callback_safety_middleware_answers_on_parse_crash(main_mod):
    mw = main_mod._CallbackAnswerSafetyMiddleware()
    callback = _FakeCallback("fj_remove:xyz")  # int(...) تو هندلر کرش می‌کنه

    async def handler(event, data):
        int(event.data.split(":", 1)[1])

    _run(mw(handler, callback, {}))
    assert len(callback.answers) == 1


def test_callback_safety_middleware_reraises_skip_handler(main_mod):
    mw = main_mod._CallbackAnswerSafetyMiddleware()
    callback = _FakeCallback("x")

    async def handler(event, data):
        raise main_mod.SkipHandler

    with pytest.raises(main_mod.SkipHandler):
        _run(mw(handler, callback, {}))
    assert callback.answers == []


def test_unknown_callback_answers(main_mod):
    callback = _FakeCallback("old_button_from_last_year:5")
    _run(main_mod.unknown_callback(callback))
    assert len(callback.answers) == 1


# ---------------------------------------------------------- broadcast preview
def test_truncate_html_keeps_tags_and_entities_whole():
    out = truncate_html("<b>" + "x" * 5000 + "</b>", 4096)
    assert len(out) == 4096 and out.endswith("…</b>")
    out = truncate_html("a &amp; b " * 1000, 100)
    assert len(out) <= 100 and "&am…" not in out and out.endswith("…")
    assert truncate_html("short", 4096) == "short"


def test_broadcast_preview_fits_telegram_limit(main_mod):
    html_text = '<b>سلام</b> <a href="https://example.com">✅ لینک</a> ' + "متن &amp; " * 800
    preview = main_mod._broadcast_preview_text(html_text)
    assert len(preview) <= 4096
    assert "پیش‌نمایش کوتاه شد" in preview
    assert preview.count("<b>") == preview.count("</b>")
    assert preview.count("<a ") == preview.count("</a>")
    # متن کوتاه دست‌نخورده
    short = main_mod._broadcast_preview_text("<b>سلام ✅</b>")
    assert "<b>سلام ✅</b>" in short and "کوتاه شد" not in short
