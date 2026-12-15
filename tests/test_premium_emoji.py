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
