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
import unicodedata
from pathlib import Path
from typing import Optional


_ACTIVE_KEY = "premium_emoji_active"
_MAP_KEY = "premium_emoji_map"  # JSON: {"emoji_char": "custom_emoji_id", ...}

# برای بازکردن تگ‌های <tg-emoji> که ممکنه قبلاً روی یه متن اعمال شده باشن،
# قبل از این‌که همون متن به‌عنوان برچسب دکمه استفاده بشه (دکمه‌ها اصلاً HTML
# رندر نمی‌کنن) — جلوی «قاطی‌شدن» کاراکتر خام و تگ رو می‌گیره.
_TG_EMOJI_TAG_RE = re.compile(r"<tg-emoji\b[^>]*>(.*?)</tg-emoji>", re.DOTALL)

# داخل این تگ‌ها نباید <tg-emoji> تزریق بشه: تلگرام تگ تو‌در‌تو داخل لینک/
# کد/pre رو رد می‌کنه و کل پیام بی‌صدا گم می‌شه؛ داخل tg-emoji موجود هم
# یعنی متن قبلاً رندر شده (مثلاً html_text پیام ادمین تو broadcast یا متن
# قابل‌ویرایش ذخیره‌شده) و دوباره‌کاریش تگ تو‌در‌تو می‌سازه.
_PROTECTED_HTML_TAGS = {"a", "code", "pre", "tg-emoji"}
_HTML_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w-]*)((?:\s[^<>]*)?)(/?)>")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

# نواحی محافظت‌شده‌ی Rich Markdown: بلوک/اسپن کد و لینک/عکس (شامل خودِ
# سینتکس ایموجی پریمیوم ![✅](tg://emoji?id=...) که قبلاً رندر شده).
_MD_PROTECTED_RES = (
    re.compile(r"```.*?```", re.DOTALL),
    re.compile(r"~~~.*?~~~", re.DOTALL),
    re.compile(r"``.+?``", re.DOTALL),
    re.compile(r"`[^`\n]+`"),
    re.compile(r"!?\[[^\]]*\]\([^)]*\)"),
    re.compile(r"!?\[[^\]]*\]\[[^\]]*\]"),
)

_ZWJ = "\u200d"


def _is_grapheme_extender(ch: str) -> bool:
    """کاراکتری که به ایموجی قبلی می‌چسبه و نباید ازش جدا بشه: رنگ پوست
    (🏽)، variation selector، keycap، tagهای پرچم منطقه‌ای، پرچم کشور
    (regional indicator) و combining markها."""
    o = ord(ch)
    return (
        0x1F3FB <= o <= 0x1F3FF      # skin tone
        or o in (0xFE0E, 0xFE0F)     # variation selector
        or o == 0x20E3               # combining enclosing keycap
        or 0xE0020 <= o <= 0xE007F   # tag characters (subdivision flags)
        or 0x1F1E6 <= o <= 0x1F1FF   # regional indicator (flags)
        or unicodedata.combining(ch) != 0
    )


def _grapheme_end(text: str, start: int, end: int) -> int:
    """پایانِ کل توالی گرافمی که از start شروع می‌شه (با احتساب رنگ پوست/
    VS/ZWJ و اجزای بعد از ZWJ) — تا هیچ‌وقت نصفه جایگزین نشه."""
    i = end
    while i < len(text):
        ch = text[i]
        if _is_grapheme_extender(ch):
            i += 1
        elif ch == _ZWJ and i + 1 < len(text):
            i += 2  # خودِ ZWJ + کاراکتر پایه‌ی بعدی؛ extenderهاش تو دور بعد
        else:
            break
    return i


def _protected_spans(text: str, *, markdown: bool = False) -> list[tuple[int, int]]:
    """بازه‌هایی از متن که نباید توشون ایموجی پریمیوم تزریق بشه: داخل
    <a>/<code>/<pre>/<tg-emoji>، داخل خودِ تگ‌ها (attributeها)، و تو
    Markdown داخل کد و لینک/عکس."""
    spans: list[tuple[int, int]] = [m.span() for m in _HTML_COMMENT_RE.finditer(text)]
    stack: list[tuple[str, int]] = []  # (نام تگ محافظت‌شده, شروع بازه)
    for m in _HTML_TAG_RE.finditer(text):
        spans.append(m.span())  # خودِ تگ (مثلاً href="...✅") دست‌نخورده
        closing, name, _attrs, self_closing = (
            m.group(1), m.group(2).lower(), m.group(3), m.group(4))
        if name not in _PROTECTED_HTML_TAGS or self_closing:
            continue
        if not closing:
            stack.append((name, m.start()))
        else:
            # بستنِ نزدیک‌ترین تگ بازِ هم‌نام؛ تگ‌های بازِ داخلیِ بی‌بسته
            # هم همراهش بسته حساب می‌شن (HTML خراب نباید رندر رو بشکنه)
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == name:
                    spans.append((stack[idx][1], m.end()))
                    del stack[idx:]
                    break
    for _name, start in stack:  # تگ محافظت‌شده‌ی بی‌بسته: تا آخر متن امن
        spans.append((start, len(text)))
    if markdown:
        for rx in _MD_PROTECTED_RES:
            spans.extend(m.span() for m in rx.finditer(text))
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _in_spans(spans: list[tuple[int, int]], pos: int) -> bool:
    # بازه‌ها مرتب و ادغام‌شده‌ان؛ تعدادشون تو یه پیام کمه
    return any(start <= pos < end for start, end in spans)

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


def _replace_all(text: str, fmt, *, markdown: bool = False) -> str:
    """جایگزینی تک‌گذر با regex: بلندترین کاراکتر اول و خروجیِ جایگزینی
    دوباره اسکن نمی‌شه (وگرنه ⬇️ اول به تگ تبدیل و بعد ⬇ داخل خود تگ
    دوباره جایگزین می‌شد).

    دو محافظ مهم:
    • داخل <a>/<code>/<pre>/<tg-emoji> موجود (و کد/لینک Markdown) هیچ
      تزریقی نمی‌شه — تلگرام تگ تو‌در‌تو رو رد می‌کنه و پیام گم می‌شه.
    • توالی گرافمی (رنگ پوست/ZWJ/VS) نصفه جایگزین نمی‌شه: یا کل توالی
      تو نگاشت هست و یکجا جایگزین می‌شه، یا همون ایموجی ساده می‌مونه
      (مثلاً 👍🏽 نباید بشه <tg-emoji>👍</tg-emoji>🏽)."""
    keys = sorted((k for k in _cache["map"] if k), key=len, reverse=True)
    if not keys:
        return text
    pattern = re.compile("|".join(re.escape(k) for k in keys))
    protected = _protected_spans(text, markdown=markdown)
    out: list[str] = []
    pos = 0
    for m in pattern.finditer(text):
        start, end = m.span()
        if start < pos or _in_spans(protected, start):
            continue
        # جزء دومِ یه توالی ZWJ/پرچم: پایه‌اش قبلاً رد شده، اینم ساده بمونه
        # (ولی ایموجیِ بعد از رنگ‌پوست/VSِ ایموجی قبلی، خودش مستقله)
        if start > 0 and (
            text[start - 1] == _ZWJ
            or (0x1F1E6 <= ord(text[start - 1]) <= 0x1F1FF
                and 0x1F1E6 <= ord(text[start]) <= 0x1F1FF)
        ):
            continue
        whole_end = _grapheme_end(text, start, end)
        if whole_end > end:
            whole = text[start:whole_end]
            if whole not in _cache["map"]:
                continue  # کل گرافم ساده می‌مونه، نصفه‌اش پریمیوم نمی‌شه
            out.append(text[pos:start])
            out.append(fmt(whole, _cache["map"][whole]))
            pos = whole_end
        else:
            out.append(text[pos:start])
            out.append(fmt(m.group(0), _cache["map"][m.group(0)]))
            pos = end
    out.append(text[pos:])
    return "".join(out)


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
        return _replace_all(
            text, lambda ch, eid: f"![{ch}](tg://emoji?id={eid})", markdown=True)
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
        if not ch or not emoji_id:
            continue
        # فقط نمونه‌ای که خودش یه گرافم کامله: «👍🏽 تنظیمات» نباید 👍 رو
        # برداره و 🏽 رو تنها تو متن دکمه جا بذاره
        start = text.find(ch)
        while start != -1:
            end = start + len(ch)
            whole_end = _grapheme_end(text, start, end)
            joined_before = start > 0 and text[start - 1] == _ZWJ
            if not joined_before and whole_end == end:
                cleaned = re.sub(r"^\s+", "", text[:start] + text[end:])
                return cleaned, emoji_id
            if not joined_before and text[start:whole_end] in _cache["map"]:
                whole = text[start:whole_end]
                cleaned = re.sub(r"^\s+", "", text[:start] + text[whole_end:])
                return cleaned, _cache["map"][whole]
            start = text.find(ch, start + 1)
    return text, None
