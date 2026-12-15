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


class PremiumEmojiRequestMiddleware(BaseRequestMiddleware):
    """روی هر SendMessage/EditMessageText/... متن و روی هر دکمه‌ی اینلاین
    داخل reply_markup، از render_message_emoji/render_button_emoji رد می‌شه."""

    async def __call__(
        self,
        make_request: Callable[..., Any],
        bot: Any,
        method: Any,
    ) -> Any:
        if isinstance(method, _TEXT_METHODS):
            # EditMessageText ممکنه به‌جای text، rich_message داشته باشه
            rich = getattr(method, "rich_message", None)
            if rich is not None:
                await self._render_rich(rich)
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
                await self._render_rich(rich)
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

        return await make_request(bot, method)

    @staticmethod
    async def _render_rich(rich) -> None:
        if getattr(rich, "html", None):
            rich.html = await render_rich_emoji(rich.html)
        elif getattr(rich, "markdown", None):
            rich.markdown = await render_rich_emoji(rich.markdown, markdown=True)
