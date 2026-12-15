"""
ساخت Rich Message اسلایدی (tg-slideshow، Bot API 10.2) برای کاروسل‌های
چندآیتمی - مثل خود کاروسل اینستاگرام ورق می‌خوره، به‌جای آلبوم معمولی
(media group). فایل‌های دانلودشده با InputRichMessageMedia و لینک
tg://photo?id=... / tg://video?id=... آپلود می‌شن تا به URL موقت CDN
وابسته نباشیم.

اگه aiogram نصب‌شده Rich Message نداشته باشه (نسخه‌های قدیمی‌تر از
3.30) builder مقدار None برمی‌گردونه تا فراخواننده به آلبوم قدیمی
فال‌بک کنه.
"""
import html

from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo

try:
    from aiogram.types import InputRichMessage, InputRichMessageMedia
    RICH_MESSAGE_SUPPORTED = True
except ImportError:  # pragma: no cover - فقط روی aiogram قدیمی
    InputRichMessage = None
    InputRichMessageMedia = None
    RICH_MESSAGE_SUPPORTED = False


def build_slideshow_rich_message(safe_title, caption_body, downloaded,
                                 site_label="instagram"):
    """downloaded: لیست (type, path) با type در {"photo", "video"}.
    safe_title/caption_body از قبل HTML-escape شدن
    (_build_caption_header_and_body در worker/tasks.py)."""
    if not RICH_MESSAGE_SUPPORTED or not downloaded:
        return None
    media = []
    blocks = []
    for i, (m_type, m_path) in enumerate(downloaded):
        media_id = f"m{i}"
        if m_type == "video":
            media.append(InputRichMessageMedia(
                id=media_id,
                media=InputMediaVideo(media=FSInputFile(str(m_path))),
            ))
            blocks.append(f'<video src="tg://video?id={media_id}"></video>')
        else:
            media.append(InputRichMessageMedia(
                id=media_id,
                media=InputMediaPhoto(media=FSInputFile(str(m_path))),
            ))
            blocks.append(f'<img src="tg://photo?id={media_id}"/>')
    body = (caption_body or "").strip().replace("\n", "<br/>")
    if body:
        paragraph = f"<p>{body}<br/>🔗 {html.escape(site_label)}</p>"
    else:
        paragraph = f"<p>🔗 {html.escape(site_label)}</p>"
    unit = "عکس" if all(t != "video" for t, _ in downloaded) else "آیتم"
    rich_html = (
        f"<h2>🖼 {safe_title}</h2>"
        f"{paragraph}"
        f"<tg-slideshow>{''.join(blocks)}"
        f"<figcaption>اسلایدشو — {len(downloaded)} {unit}</figcaption>"
        f"</tg-slideshow>"
    )
    return InputRichMessage(html=rich_html, is_rtl=True, media=media)
