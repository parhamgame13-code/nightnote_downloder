"""تست‌های utils/premium_emoji.py - نگاشت پیش‌فرض و رندر متن/ریچ/دکمه."""
import asyncio

from utils import premium_emoji as pe


def _prime(active=True):
    pe._cache.update({
        "loaded": True, "active": active,
        "map": dict(pe._DEFAULT_MAP), "db_map": {},
    })


def test_defaults_loaded_and_cover_common_ui_emoji():
    assert len(pe._DEFAULT_MAP) > 400
    for ch in ["✅", "❌", "⚠️", "🔗", "🎵", "🔍", "⬇️", "⚙️", "📦", "🖼"]:
        assert ch in pe._DEFAULT_MAP, ch


def test_render_message_emoji():
    _prime()
    out = asyncio.run(pe.render_message_emoji("✅ انجام شد ❌ نشد"))
    assert '<tg-emoji emoji-id="' in out
    assert ">✅</tg-emoji>" in out
    assert ">❌</tg-emoji>" in out


def test_render_inactive_unchanged():
    _prime(active=False)
    assert asyncio.run(pe.render_message_emoji("✅ تست")) == "✅ تست"


def test_render_rich_markdown():
    _prime()
    out = asyncio.run(pe.render_rich_emoji("## ⬇️ دانلود", markdown=True))
    assert "](tg://emoji?id=" in out
    assert "⬇️" in out


def test_render_button_emoji():
    _prime()
    clean, emoji_id = asyncio.run(pe.render_button_emoji("⚙️ تنظیمات"))
    assert clean == "تنظیمات"
    assert emoji_id and emoji_id.isdigit()


def test_safe_parse_mode_effective():
    from aiogram.client.default import Default
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location(
        "premium_emoji_middleware",
        pathlib.Path(__file__).parent.parent / "bot" / "premium_emoji_middleware.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _safe_parse_mode = mod._safe_parse_mode

    class _Bot:
        def __init__(self, pm):
            self.default = type("D", (), {"parse_mode": pm})()

    assert _safe_parse_mode("HTML")
    assert not _safe_parse_mode(None)
    assert not _safe_parse_mode("MarkdownV2")
    assert _safe_parse_mode(Default("parse_mode"), _Bot("HTML"))
    assert not _safe_parse_mode(Default("parse_mode"), _Bot(None))
    assert not _safe_parse_mode(Default("parse_mode"), None)


def test_middleware_renders_frozen_rich_message():
    # InputRichMessage فریزده‌ست؛ میدلور باید با model_copy نسخه‌ی
    # رندرشده بسازه، نه mutate کنه (باگ frozen_instance در لاگ سرور).
    import os

    os.environ.setdefault("BOT_TOKEN", "123456:test")
    from aiogram.methods import EditMessageText
    from aiogram.types import InputRichMessage

    from bot.premium_emoji_middleware import PremiumEmojiRequestMiddleware

    _prime()
    method = EditMessageText(
        chat_id=1, message_id=2,
        rich_message=InputRichMessage(markdown="## ⏳ در حال دانلود", is_rtl=True),
    )
    mw = PremiumEmojiRequestMiddleware()
    asyncio.run(mw._apply(bot=None, method=method))
    assert "](tg://emoji?id=" in method.rich_message.markdown
    assert method.rich_message.is_rtl is True
