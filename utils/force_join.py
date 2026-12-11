"""
منطق خالص عضویت اجباری چندکاناله (بدون تلگرام/دیتابیس) - تست‌پذیر.

ورودی ادمین برای افزودن کانال:
  @username                      → کانال عمومی
  https://t.me/username          → کانال عمومی
  -1001234567890                 → آیدی عددی (لینک خودکار با createChatInviteLink)
  -1001234567890 https://t.me/+AbC → کانال خصوصی با لینک دعوت دلخواه
لینک دعوت خصوصی (t.me/+...) فقط تو دکمه نشون داده می‌شه، هیچ‌وقت تو متن پیام.
"""
from __future__ import annotations

import re
from typing import Optional

FORCE_JOIN_ENABLED_KEY = "force_join_enabled"

_INVITE_RE = re.compile(r"^(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)[A-Za-z0-9_-]+/?$")
_PUBLIC_LINK_RE = re.compile(r"^(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{4,})/?$")
_USERNAME_RE = re.compile(r"^@[A-Za-z0-9_]{4,}$")
_NUMERIC_RE = re.compile(r"^-?\d{5,}$")

NOT_JOINED_STATUSES = ("left", "kicked")


def is_private_invite(link: Optional[str]) -> bool:
    return bool(link and _INVITE_RE.match(link.strip()))


def parse_channel_spec(text: str) -> Optional[dict]:
    """{"id": ..., "link": ... | None}، یا None اگه نامعتبر بود."""
    parts = (text or "").strip().split()
    if not parts or len(parts) > 2:
        return None
    first = parts[0]
    link = parts[1] if len(parts) == 2 else None
    if link and not (is_private_invite(link) or _PUBLIC_LINK_RE.match(link)):
        return None

    m = _PUBLIC_LINK_RE.match(first)
    if m and m.group(1).lower() not in ("joinchat",):
        return {"id": f"@{m.group(1)}", "link": link or f"https://t.me/{m.group(1)}"}
    if _USERNAME_RE.match(first):
        return {"id": first, "link": link or f"https://t.me/{first[1:]}"}
    if _NUMERIC_RE.match(first):
        return {"id": first, "link": link}
    return None


def is_not_joined(status: str) -> bool:
    return str(getattr(status, "value", status)) in NOT_JOINED_STATUSES


def join_button_label(channel: dict, index: int) -> str:
    """عنوان دکمه؛ برای کانال خصوصی بدون عنوان، لینک دعوت رو نشون نمی‌ده."""
    title = (channel.get("title") or "").strip()
    cid = str(channel.get("id") or "")
    if title and not is_private_invite(title):
        return f"📢 {title[:40]}"
    if cid.startswith("@"):
        return f"📢 {cid}"
    return f"📢 کانال {index}"
