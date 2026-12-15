"""ایموجی‌های پریمیوم — نگاشت خودکار «کاراکتر معمولی ← custom_emoji_id پریمیوم».

پورت‌شده از همون معماری‌ای که تو sanaei_bot ساختیم. تفاوتش با سیستم قبلیِ
همین پروژه (کاتالوگ + پلیس‌هولدر دستی {e:name} تو /texts، و آیکون دستی
برای هر دکمه‌ی منو): اینجا هیچ پلیس‌هولدری لازم نیست. فقط یه ایموجی
پریمیوم رو از پنل /emoji ثبت کن؛ از اون به بعد همون کاراکتر هرجای متن یا
دکمه‌ی ربات ظاهر بشه (چه هاردکد تو کد، چه از پنل /texts) خودکار پریمیوم
می‌شه — بدون نیاز به دست‌کاری تک‌تک متن‌ها یا دکمه‌ها.

دو نقطه‌ی اتصال واقعی این نگاشت را اعمال می‌کنند (bot/premium_emoji_middleware.py):
  • روی فیلد text/caption هر پیام خروجی → render_message_emoji
  • روی متن هر دکمه‌ی InlineKeyboardButton → render_button_emoji

سوییچ سراسری (is_premium_active) کنترل می‌کند که این تبدیل اصلاً انجام
شود یا نه — پیش‌فرض روشن. وقتی خاموشه، همه‌جا دقیقاً همون کاراکتر
یونیکدِ اصلی (fallback) نشون داده می‌شه.

نگاشت پیش‌فرض از utils/premium_emoji_defaults.json میاد و فقط از چهار
پکیه که پرهام انتخاب کرده، به همین ترتیب اولویت: Vector Icons
(t.me/addemoji/vector_icons_by_fStikBot)، Pencil Emoji
(t.me/addemoji/PencilEmoji)، News Emoji (t.me/addemoji/NewsEmoji) و
TG iOS & macOS Icons (t.me/addemoji/tgmacicons).
کاراکترهایی که توی هیچ‌کدوم نیستن به نزدیک‌ترین ایموجی همون پک‌ها
نگاشت شدن (مثلاً 🖼←🎥، 🔁←🔄). ثبت‌های پنل /emoji (دیتابیس) روی پیش‌فرض‌ها override می‌شن؛ قبلاً
فقط همون ثبت‌های دستی بودن و چون عملاً فقط یه ایموجی ثبت شده بود، ربات
تقریباً هیچ‌جا ایموجی پریمیوم نشون نمی‌داد.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional


_ACTIVE_KEY = "premium_emoji_active"
_MAP_KEY = "premium_emoji_map"  # JSON: {"emoji_char": "custom_emoji_id", ...}

# برای بازکردن تگ‌های <tg-emoji> که ممکنه قبلاً روی یه متن اعمال شده باشن،
# قبل از این‌که همون متن به‌عنوان برچسب دکمه استفاده بشه (دکمه‌ها اصلاً HTML
# رندر نمی‌کنن) — جلوی «قاطی‌شدن» کاراکتر خام و تگ رو می‌گیره.
_TG_EMOJI_TAG_RE = re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>')

# کش درون‌حافظه‌ای — چون این ماژول از میدلورِ session صدا زده می‌شه (هر پیام
# خروجی)، نمی‌تونیم هر بار یه رفت‌وبرگشت دیتابیس بزنیم. با هر تغییر
# (register/unregister/toggle) بلافاصله آپدیت می‌شه، پس نیازی به TTL نیست.
_cache: dict = {"loaded": False, "active": True, "map": {}, "db_map": {}}


def _load_defaults() -> dict:
    try:
        raw = (Path(__file__).with_name("premium_emoji_defaults.json")
               .read_text(encoding="utf-8"))
        m = json.loads(raw)
        return m if isinstance(m, dict) else {}
    except Exception:
        return {}


_DEFAULT_MAP = _load_defaults()


async def _ensure_loaded() -> None:
    if _cache["loaded"]:
        return
    from db.crud import BotConfigCRUD
    from db.session import async_session_maker
    async with async_session_maker() as session:
        active_raw = await BotConfigCRUD.get(session, _ACTIVE_KEY)
        map_raw = await BotConfigCRUD.get(session, _MAP_KEY)
    # پیش‌فرض روشن؛ فقط خاموش‌کردن صریح از پنل (مقدار "0") غیرفعالش می‌کنه
    _cache["active"] = active_raw != "0"
    try:
        m = json.loads(map_raw) if map_raw else {}
        _cache["db_map"] = m if isinstance(m, dict) else {}
    except Exception:
        _cache["db_map"] = {}
    _cache["map"] = {**_DEFAULT_MAP, **_cache["db_map"]}
    _cache["loaded"] = True


async def is_premium_active() -> bool:
    """آیا سوییچ سراسری ایموجی پریمیوم روشنه؟ (پیش‌فرض: روشن)."""
    await _ensure_loaded()
    return _cache["active"]


async def set_premium_active(active: bool) -> None:
    """روشن/خاموش‌کردن سراسری ایموجی پریمیوم — بدون نیاز به ریستارت ربات."""
    from db.crud import BotConfigCRUD
    from db.session import async_session_maker
    async with async_session_maker() as session:
        await BotConfigCRUD.set(session, _ACTIVE_KEY, "1" if active else "0")
    _cache["active"] = active
    _cache["loaded"] = True


async def get_registered_emojis() -> dict:
    """فقط ثبت‌های دستی پنل /emoji (دیتابیس) — برای نمایش/حذف در پنل.
    نگاشت پیش‌فرضِ داخل کد این‌جا نمیاد تا پنل با صدها ردیف منفجر نشه."""
    await _ensure_loaded()
    return dict(_cache["db_map"])


async def get_effective_emoji_count() -> int:
    """تعداد کل نگاشت فعال (پیش‌فرض‌ها + ثبت‌های دستی)."""
    await _ensure_loaded()
    return len(_cache["map"])


async def register_emoji(char: str, emoji_id: str) -> None:
    """ثبت/به‌روزرسانی یک ایموجی — از پنل /emoji صدا زده می‌شه."""
    await _ensure_loaded()
    _cache["db_map"][char] = emoji_id
    _cache["map"][char] = emoji_id
    from db.crud import BotConfigCRUD
    from db.session import async_session_maker
    async with async_session_maker() as session:
        await BotConfigCRUD.set(session, _MAP_KEY, json.dumps(_cache["db_map"], ensure_ascii=False))


async def unregister_emoji(char: str) -> None:
    await _ensure_loaded()
    _cache["db_map"].pop(char, None)
    # اگه پیش‌فرضی برای این کاراکتر هست، همون برمی‌گرده؛ وگرنه کامل حذف می‌شه
    if char in _DEFAULT_MAP:
        _cache["map"][char] = _DEFAULT_MAP[char]
    else:
        _cache["map"].pop(char, None)
    from db.crud import BotConfigCRUD
    from db.session import async_session_maker
    async with async_session_maker() as session:
        await BotConfigCRUD.set(session, _MAP_KEY, json.dumps(_cache["db_map"], ensure_ascii=False))


def _replace_all(text: str, fmt) -> str:
    """جایگزینی تک‌گذر با regex: بلندترین کاراکتر اول و خروجیِ جایگزینی
    دوباره اسکن نمی‌شه (وگرنه ⬇️ اول به تگ تبدیل و بعد ⬇ داخل خود تگ
    دوباره جایگزین می‌شد)."""
    keys = sorted((k for k in _cache["map"] if k), key=len, reverse=True)
    if not keys:
        return text
    pattern = re.compile("|".join(re.escape(k) for k in keys))
    return pattern.sub(lambda m: fmt(m.group(0), _cache["map"][m.group(0)]), text)


async def render_message_emoji(text: str) -> str:
    """جایگزینی خودکار هر ایموجیِ ثبت‌شده‌ی داخل متن با تگ <tg-emoji> پریمیومش.

    اگه سوییچ خاموش باشه یا چیزی ثبت نشده باشه، متن بدون تغییر برمی‌گرده.
    """
    if not text:
        return text
    await _ensure_loaded()
    if not _cache["active"] or not _cache["map"]:
        return text
    return _replace_all(
        text, lambda ch, eid: f'<tg-emoji emoji-id="{eid}">{ch}</tg-emoji>')


async def render_rich_emoji(text: str, *, markdown: bool = False) -> str:
    """مثل render_message_emoji ولی برای Rich Message: تو HTML همون تگ
    <tg-emoji>، تو Markdown سینتکس ![کاراکتر](tg://emoji?id=...)."""
    if not text:
        return text
    await _ensure_loaded()
    if not _cache["active"] or not _cache["map"]:
        return text
    if markdown:
        return _replace_all(text, lambda ch, eid: f"![{ch}](tg://emoji?id={eid})")
    return _replace_all(
        text, lambda ch, eid: f'<tg-emoji emoji-id="{eid}">{ch}</tg-emoji>')


async def render_button_emoji(text: str) -> tuple[str, Optional[str]]:
    """برای متن یه دکمه: اگه یکی از ایموجی‌های ثبت‌شده داخلش باشه و سوییچ روشن
    باشه، اون کاراکتر از متن حذف می‌شه و آی‌دی‌اش برگردونده می‌شه (تا با
    icon_custom_emoji_id روی خودِ دکمه ست بشه). وگرنه متن بدون تغییر و None.
    """
    if not text:
        return text, None
    text = _TG_EMOJI_TAG_RE.sub(r"\1", text)
    await _ensure_loaded()
    if not _cache["active"] or not _cache["map"]:
        return text, None
    for ch, emoji_id in sorted(_cache["map"].items(), key=lambda kv: -len(kv[0])):
        if ch and emoji_id and ch in text:
            cleaned = text.replace(ch, "", 1)
            cleaned = re.sub(r"^\s+", "", cleaned)
            return cleaned, emoji_id
    return text, None
