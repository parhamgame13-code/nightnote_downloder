"""ابزارهای متن HTML تلگرام — فعلاً برش امن (truncate) بدون شکستن تگ/موجودیت.

برش خام با text[:n] وسط یه تگ (<tg-emoji emoji-id="...">) یا موجودیت
(&amp;) می‌بره و تلگرام کل پیام رو با «can't parse entities» رد می‌کنه؛
مثلاً پیش‌نمایش broadcast که از ۴۰۹۶ کاراکتر رد می‌شد و ادمین بدون دکمه‌ی
تأیید/لغو گیر می‌کرد.
"""
from __future__ import annotations

import re

_TOKEN_RE = re.compile(
    r"<!--.*?-->"                       # کامنت
    r"|</?[a-zA-Z][\w-]*(?:\s[^<>]*)?/?>"  # تگ باز/بسته
    r"|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);"  # موجودیت HTML
    r"|.|\n",                           # هر کاراکتر دیگه
    re.DOTALL,
)
_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w-]*)((?:\s[^<>]*)?)(/?)>")
_VOID_TAGS = {"br", "hr", "img", "input", "meta", "link"}


def truncate_html(text: str, limit: int, ellipsis: str = "…") -> str:
    """متن HTML رو حداکثر به limit کاراکتر می‌رسونه، بدون این‌که وسط تگ یا
    موجودیت ببره؛ تگ‌های بازِ باقی‌مونده رو می‌بنده و … می‌ذاره."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= len(ellipsis):
        return ellipsis[:limit]

    out: list[str] = []
    out_len = 0
    stack: list[str] = []  # تگ‌های باز، به ترتیب باز شدن

    def closers_len(names: list[str]) -> int:
        return sum(len(name) + 3 for name in names)  # </name>

    for m in _TOKEN_RE.finditer(text):
        token = m.group(0)
        tag = _TAG_RE.fullmatch(token)
        new_stack = stack
        if tag:
            closing, name, _attrs, self_closing = (
                tag.group(1), tag.group(2).lower(), tag.group(3), tag.group(4))
            if closing:
                if name not in stack:
                    continue  # تگ بسته‌ی بی‌جفت رو بنداز تا خروجی معتبر بمونه
                idx = len(stack) - 1 - stack[::-1].index(name)
                new_stack = stack[:idx]
            elif not self_closing and name not in _VOID_TAGS:
                new_stack = stack + [name]
        # جا برای خودِ توکن + … + بستن همه‌ی تگ‌های باز باید بمونه
        if out_len + len(token) + len(ellipsis) + closers_len(new_stack) > limit:
            break
        out.append(token)
        out_len += len(token)
        stack = new_stack

    body = "".join(out).rstrip()
    closers = [f"</{name}>" for name in reversed(stack)]
    if "tg-emoji" in stack:
        # … نباید داخل tg-emoji بیفته (فال‌بکش فقط خودِ ایموجیه): اول
        # تگ‌های تا tg-emoji رو ببند، بعد …، بعد بقیه‌ی تگ‌های بیرونی
        cut = len(stack) - stack.index("tg-emoji")
        return body + "".join(closers[:cut]) + ellipsis + "".join(closers[cut:])
    return body + ellipsis + "".join(closers)
