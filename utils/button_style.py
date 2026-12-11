"""
دکمه‌های رنگی (فیلد style در Bot API: success/primary/danger) با فال‌بک خودکار.

بات همه‌جا دکمه‌ها رو با style می‌سازه. اگه سرور Bot API (مثلاً یه Local Bot
API Server قدیمی) این فیلد رو نشناسه و درخواست رو با 400 رد کنه، این میدلورِ
session همون درخواست رو یه بار دیگه بدون style می‌فرسته - یعنی پیام هیچ‌وقت
به‌خاطر رنگ دکمه گم نمی‌شه. بعد از اولین رد، برای بقیه‌ی عمر پروسه style رو
از اول حذف می‌کنه تا هر پیام دو بار فرستاده نشه.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

logger = logging.getLogger("button_style")

VALID_STYLES = ("success", "primary", "danger")


def markup_has_style(markup: Any) -> bool:
    if not isinstance(markup, InlineKeyboardMarkup):
        return False
    return any(getattr(b, "style", None) for row in markup.inline_keyboard for b in row)


def strip_styles(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """کپی کیبورد بدون style (ورودی دست نمی‌خوره)."""
    rows = [
        [b.model_copy(update={"style": None}) if getattr(b, "style", None) else b for b in row]
        for row in markup.inline_keyboard
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def is_style_rejection(exc: Exception) -> bool:
    msg = str(getattr(exc, "message", "") or exc).lower()
    return "style" in msg or "can't parse inline keyboard button" in msg or "button_type_invalid" in msg


class ButtonStyleFallbackMiddleware(BaseRequestMiddleware):
    def __init__(self) -> None:
        self.styles_supported = True

    async def __call__(self, make_request: Callable[..., Any], bot: Any, method: Any) -> Any:
        markup = getattr(method, "reply_markup", None)
        if not markup_has_style(markup):
            return await make_request(bot, method)
        if not self.styles_supported:
            method.reply_markup = strip_styles(markup)
            return await make_request(bot, method)
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as exc:
            if not is_style_rejection(exc):
                raise
            method.reply_markup = strip_styles(markup)
            result = await make_request(bot, method)
            # فقط وقتی واقعاً «بدون رنگ» موفق شد، رنگ رو برای همیشه خاموش کن -
            # وگرنه یه دکمه‌ی خراب دیگه (مثلاً URL نامعتبر) رنگ کل بات رو می‌برد
            logger.warning(f"Bot API فیلد style دکمه‌ها رو رد کرد؛ از این به بعد بدون رنگ: {exc}")
            self.styles_supported = False
            return result
