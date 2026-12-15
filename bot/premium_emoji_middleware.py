"""میدلورِ session (نه dispatcher) — روی هر درخواست خروجی به Bot API اجرا
می‌شه، نه روی آپدیت‌های ورودی. با این کار جایگزینی ایموجی پریمیوم روی
*همه‌ی* پیام‌ها و دکمه‌های ربات اعمال می‌شه — چه از get_text() بیان، چه
هاردکد تو کد نوشته شده باشن — بدون نیاز به دست‌کاری تک‌تک نقاط کد.

فقط متدهایی که واقعاً متن/کپشن یا کیبورد اینلاین دارن رو دست‌کاری می‌کنه،
و فقط وقتی مطمئنیم پیام با HTML رندر می‌شه (پیش‌فرض کل ربات هم HTML‌ـه).
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from aiogram.client.default import Default
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    EditMessageCaption,
    EditMessageReplyMarkup,
    EditMessageText,
    SendAnimation,
    SendAudio,
    SendDocument,
    SendMediaGroup,
    SendMessage,
    SendMessageDraft,
    SendPhoto,
    SendRichMessage,
    SendRichMessageDraft,
    SendVideo,
    SendVoice,
)
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup

from utils.premium_emoji import (
    render_button_emoji,
    render_message_emoji,
    render_rich_emoji,
)

logger = logging.getLogger("premium_emoji")

_TEXT_METHODS = (SendMessage, EditMessageText, SendMessageDraft)
_CAPTION_METHODS = (
    SendPhoto, SendVideo, SendDocument, SendAnimation, SendAudio,
    SendVoice, EditMessageCaption,
)
_RICH_METHODS = (SendRichMessage, SendRichMessageDraft)
_MARKUP_METHODS = (
    _TEXT_METHODS + _CAPTION_METHODS + _RICH_METHODS + (EditMessageReplyMarkup,)
)


def _safe_parse_mode(pm: Any, bot: Any = None) -> bool:
    # فقط وقتی پیام واقعاً با HTML رندر می‌شه تگ tg-emoji بذار؛ وگرنه تگ
    # خام تو متن دیده می‌شه (باگ 2026-12-15: بات ورکر پیش‌فرض HTML نداره
    # و پیام «تو صف دانلود» با تگ خام رفت تو گروه).
    #   "HTML" صریح → امن
    #   سنتینل Default → پیش‌فرض خودِ بات تصمیم می‌گیره
    #   None صریح → متن ساده، ناامن
    if pm == "HTML":
        return True
    if isinstance(pm, Default):
        default_pm = getattr(getattr(bot, "default", None), "parse_mode", None)
        return default_pm == "HTML"
    return False


def _is_premium_rejection(exc: Exception) -> bool:
    """رد شدن درخواست به‌خاطر خودِ ایموجی پریمیوم/پارس موجودیت‌ها — یعنی
    نسخه‌ی ساده (ایموجی یونیکد) شانس ارسال داره و باید فال‌بک کنیم."""
    msg = str(getattr(exc, "message", "") or exc).lower()
    return any(marker in msg for marker in (
        "can't parse entities",
        "cannot parse entities",
        "custom emoji",
        "custom_emoji",
        "tg-emoji",
        "inline keyboard button",
    ))


def _snapshot(method: Any) -> dict:
    """نسخه‌ی ساده‌ی (قبل از پریمیوم) همه‌ی فیلدهایی که میدلور دست می‌زنه،
    برای فال‌بک: اگه رندر یا ارسال پریمیوم شکست خورد، پیام با ایموجی
    معمولی بره و گم نشه."""
    snap: dict = {}
    for field in ("text", "caption"):
        if hasattr(method, field):
            snap[field] = getattr(method, field)
    markup = getattr(method, "reply_markup", None)
    if markup is not None:
        try:
            snap["reply_markup"] = markup.model_copy(deep=True)
        except Exception:
            snap["reply_markup"] = markup
    rich = getattr(method, "rich_message", None)
    if rich is not None:
        snap["rich"] = (getattr(rich, "html", None), getattr(rich, "markdown", None))
    media = getattr(method, "media", None)
    if isinstance(media, list):
        snap["media_captions"] = [getattr(item, "caption", None) for item in media]
    return snap


def _restore(method: Any, snap: dict) -> None:
    for field in ("text", "caption", "reply_markup"):
        if field in snap:
            try:
                setattr(method, field, snap[field])
            except Exception:
                pass
    rich = getattr(method, "rich_message", None)
    if rich is not None and "rich" in snap:
        # InputRichMessage فریزده‌ست؛ mutate کردن html/markdown خطای
        # frozen_instance می‌ده — نسخه‌ی جدید با model_copy بساز.
        html, markdown = snap["rich"]
        try:
            method.rich_message = rich.model_copy(
                update={"html": html, "markdown": markdown}
            )
        except Exception:
            pass
    media = getattr(method, "media", None)
    if isinstance(media, list) and "media_captions" in snap:
        for item, caption in zip(media, snap["media_captions"]):
            try:
                item.caption = caption
            except Exception:
                pass


def _changed(method: Any, snap: dict) -> bool:
    """آیا رندر واقعاً چیزی رو عوض کرد؟ (وگرنه فال‌بک بی‌معنیه)"""
    current = _snapshot(method)
    for field in ("text", "caption", "rich", "media_captions"):
        if current.get(field) != snap.get(field):
            return True
    cur_markup, old_markup = current.get("reply_markup"), snap.get("reply_markup")
    if (cur_markup is None) != (old_markup is None):
        return True
    if cur_markup is not None:
        try:
            return cur_markup.model_dump() != old_markup.model_dump()
        except Exception:
            return cur_markup is not old_markup
    return False


class PremiumEmojiRequestMiddleware(BaseRequestMiddleware):
    """روی هر SendMessage/EditMessageText/... متن و روی هر دکمه‌ی اینلاین
    داخل reply_markup، از render_message_emoji/render_button_emoji رد می‌شه."""

    async def __call__(
        self,
        make_request: Callable[..., Any],
        bot: Any,
        method: Any,
    ) -> Any:
        snap = _snapshot(method)
        try:
            await self._apply(bot, method)
        except Exception as e:
            # رندر پریمیوم (مثلاً لود نگاشت از دیتابیس) شکست خورد: پیام
            # نباید گم بشه — با ایموجی ساده بفرست
            logger.warning(f"رندر ایموجی پریمیوم شکست خورد، ارسال ساده: {e}")
            _restore(method, snap)
            return await make_request(bot, method)
        if not _changed(method, snap):
            return await make_request(bot, method)
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as e:
            if not _is_premium_rejection(e):
                raise
            # تلگرام نسخه‌ی پریمیوم رو رد کرد (موجودیت/ایموجی نامعتبر):
            # همون پیام رو یک بار با ایموجی معمولی دوباره بفرست
            logger.warning(f"تلگرام ایموجی پریمیوم رو رد کرد، فال‌بک ساده: {e}")
            _restore(method, snap)
            return await make_request(bot, method)

    async def _apply(self, bot: Any, method: Any) -> None:
        if isinstance(method, _TEXT_METHODS):
            # EditMessageText ممکنه به‌جای text، rich_message داشته باشه
            rich = getattr(method, "rich_message", None)
            if rich is not None:
                method.rich_message = await self._render_rich(rich)
            else:
                pm = getattr(method, "parse_mode", None)
                text = getattr(method, "text", None)
                if _safe_parse_mode(pm, bot) and text:
                    method.text = await render_message_emoji(text)
        elif isinstance(method, _CAPTION_METHODS):
            pm = getattr(method, "parse_mode", None)
            caption = getattr(method, "caption", None)
            if _safe_parse_mode(pm, bot) and caption:
                method.caption = await render_message_emoji(caption)
        elif isinstance(method, _RICH_METHODS):
            rich = getattr(method, "rich_message", None)
            if rich is not None:
                method.rich_message = await self._render_rich(rich)
        elif isinstance(method, SendMediaGroup):
            for item in method.media or []:
                caption = getattr(item, "caption", None)
                if caption and _safe_parse_mode(getattr(item, "parse_mode", None), bot):
                    item.caption = await render_message_emoji(caption)

        if isinstance(method, _MARKUP_METHODS):
            markup = getattr(method, "reply_markup", None)
            rows = None
            if isinstance(markup, InlineKeyboardMarkup):
                rows = markup.inline_keyboard
            elif isinstance(markup, ReplyKeyboardMarkup):
                rows = markup.keyboard
            if rows:
                for row in rows:
                    for i, btn in enumerate(row):
                        if not getattr(btn, "text", None):
                            continue
                        if getattr(btn, "icon_custom_emoji_id", None):
                            continue  # آیکن دستی داره؛ دستش نزن
                        clean_text, emoji_id = await render_button_emoji(btn.text)
                        if emoji_id:
                            # دکمه‌ها ممکنه frozen باشن؛ به‌جای mutate کردن،
                            # یه نسخه‌ی جدید با model_copy می‌سازیم که همیشه
                            # امنه، صرف‌نظر از تنظیمات pydantic مدل.
                            row[i] = btn.model_copy(
                                update={"text": clean_text, "icon_custom_emoji_id": emoji_id}
                            )

    @staticmethod
    async def _render_rich(rich):
        # InputRichMessage مدل فریزده‌ی pydantic ـه؛ به‌جای mutate کردن،
        # نسخه‌ی رندرشده رو با model_copy برمی‌گردونیم تا caller جاش بذاره.
        # (باگ 2026-12-15: mutate مستقیم frozen_instance می‌داد و رندر
        # پریمیوم پیام‌های ریچ همیشه به ارسال ساده فال‌بک می‌کرد.)
        if getattr(rich, "html", None):
            return rich.model_copy(
                update={"html": await render_rich_emoji(rich.html)}
            )
        if getattr(rich, "markdown", None):
            return rich.model_copy(
                update={
                    "markdown": await render_rich_emoji(
                        rich.markdown, markdown=True
                    )
                }
            )
        return rich
