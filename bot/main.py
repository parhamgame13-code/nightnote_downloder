"""
🤖 ربات دانلودر گروپی
نقطه ورود اصلی
"""
import asyncio
import html
import json
import os
import re
from typing import Optional
from urllib.parse import urlparse
from loguru import logger

from aiogram import Bot, Dispatcher, F, types, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums.parse_mode import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.exceptions import TelegramRetryAfter, TelegramUnauthorizedError
# SkipHandler تو aiogram.exceptions نیست - مسیر درستش همینه. raise کردنش از
# داخل یه هندلر یعنی «این آپدیت رو من مصرف نکردم، برو هندلر بعدی» - بدونش
# هر هندلری که match بشه (حتی با return ساده) propagation رو متوقف می‌کنه.
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import BotCommand, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, ReactionTypeEmoji

from bot.config import settings, build_bot_session
from bot.premium_emoji_middleware import PremiumEmojiRequestMiddleware
from db.session import init_db, close_db
from db.crud import UserCRUD
from db.models import FileType, DownloadStatus
from utils.link_detector import LinkDetector, SiteType
from utils.url_safety import url_is_safe_to_fetch
from utils.metadata import MetadataExtractor, format_metadata_message
from utils.media_card import build_media_card
from utils.adult_sites import ADULT_ENABLED_KEY, ADULT_SITE_NAMES, adult_gate, is_adult_url
from utils.force_join import (
    FORCE_JOIN_ENABLED_KEY, is_not_joined, is_private_invite, join_button_label, parse_channel_spec,
)
from utils.limits import (
    DAILY_LIMIT_KEY, MAINTENANCE_KEY, RateLimiter, get_daily_limit, is_over_daily_limit, parse_limit,
)
from utils.button_style import ButtonStyleFallbackMiddleware
from utils.telegram_html import truncate_html
from utils.texts import EDITABLE_TEXTS, get_text
from utils.premium_emoji import (
    get_effective_emoji_count,
    get_registered_emojis,
    is_premium_active,
    register_emoji,
    set_premium_active,
    unregister_emoji,
)
from worker.tasks import download_file, download_uploaded_file
from worker.celery_app import celery_app

from utils.logger import setup_logger

setup_logger()

bot = Bot(
    token=settings.BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    session=build_bot_session(),
)
bot.session.middleware(PremiumEmojiRequestMiddleware())
# دکمه‌های رنگی (style): اگه Bot API ردشون کرد، خودکار بدون رنگ دوباره فرستاده می‌شه
bot.session.middleware(ButtonStyleFallbackMiddleware())
dp = Dispatcher()

# ---------------------------------------------------------------------------
# حالت‌های انتظار (pending): هر state به (کاربر، چت) بسته‌ست و بعد از
# _PENDING_TTL ثانیه منقضی می‌شه. قبلاً فقط به کاربر بسته بود و هیچ‌وقت
# منقضی نمی‌شد: مثلاً دکمه‌ی پشتیبانی تو پیوی زده می‌شد و لینکی که ساعت‌ها
# بعد تو یه گروه فرستاده می‌شد به‌عنوان پیام پشتیبانی می‌رفت برای ادمین‌ها.
# ---------------------------------------------------------------------------
_PENDING_TTL = 600.0  # ۱۰ دقیقه
_PENDING_MISSING = object()


class _PendingMap:
    """نگهدارنده‌ی state انتظار: user_id -> (chat_id, expiry, value).

    chat_id=None یعنی «هر چتی» (فقط برای سازگاری با تست‌ها که مستقیم
    ``_pending_cookies[uid] = path`` می‌نویسن؛ کد تولیدی همیشه chat_id
    واقعی می‌ده). پیام تو چت دیگه state رو مصرف نمی‌کنه و پاکش هم نمی‌کنه
    (کاربر می‌تونه برگرده به همون چت)، ولی بعد از TTL خودبه‌خود می‌میره.
    """

    def __init__(self, ttl: float = _PENDING_TTL):
        self._ttl = ttl
        self._data: dict = {}

    def set(self, user_id: int, chat_id, value=True):
        import time as _time

        now = _time.monotonic()
        # هرس منقضی‌ها موقع نوشتن - دیکشنری‌ها کوچیکن، هزینه‌ای نداره
        self._data = {k: v for k, v in self._data.items() if v[1] > now}
        self._data[user_id] = (chat_id, now + self._ttl, value)
        return value

    def _entry(self, user_id: int):
        import time as _time

        entry = self._data.get(user_id)
        if entry is None:
            return None
        if entry[1] <= _time.monotonic():
            self._data.pop(user_id, None)
            return None
        return entry

    def get(self, user_id: int, chat_id=None, default=None):
        entry = self._entry(user_id)
        if entry is None:
            return default
        if chat_id is not None and entry[0] is not None and entry[0] != chat_id:
            return default
        return entry[2]

    def has(self, user_id: int, chat_id=None) -> bool:
        return self.get(user_id, chat_id, _PENDING_MISSING) is not _PENDING_MISSING

    def pop(self, user_id: int, chat_id=None, default=None):
        value = self.get(user_id, chat_id, _PENDING_MISSING)
        if value is _PENDING_MISSING:
            return default
        self._data.pop(user_id, None)
        return value

    def discard(self, user_id: int) -> None:
        self._data.pop(user_id, None)

    def clear(self) -> None:
        self._data.clear()

    def __contains__(self, user_id: int) -> bool:
        return self._entry(user_id) is not None

    def __setitem__(self, user_id: int, value) -> None:
        self.set(user_id, None, value)

    def __getitem__(self, user_id: int):
        value = self.get(user_id, None, _PENDING_MISSING)
        if value is _PENDING_MISSING:
            raise KeyError(user_id)
        return value

    def __delitem__(self, user_id: int) -> None:
        del self._data[user_id]


# قفل سهمیه: چک سقف روزانه + ساخت ردیف job (رزرو) باید اتمیک باشه، وگرنه
# چند لینک همزمان همه از چک رد می‌شن قبل از این‌که هیچ‌کدوم job بسازه.
# فقط دور عملیات سریع دیتابیس گرفته می‌شه (نه استخراج metadata/ارسال).
_quota_lock = asyncio.Lock()

# throttle شروع دانلود/تلاش‌دوباره برای هر کاربر: ۵ تا در ۱۰ ثانیه
_download_throttle = RateLimiter(max_events=5, window_seconds=10.0)

# سقف تلاش‌دوباره‌ی دستی برای هر job: job ناموفق از شمارش روزانه حذف
# می‌شه (بازپرداخت سهمیه)، پس بدون این سقف حلقه‌ی retry بی‌نهایت بود.
_MAX_MANUAL_RETRIES = 3
_retry_attempts: dict[int, int] = {}


class _CallbackAnswerSafetyMiddleware(BaseMiddleware):
    """هر کالبکی باید جواب بگیره، وگرنه دکمه تو تلگرام می‌چرخه و کاربر
    فکر می‌کنه بات هنگ کرده. دکمه‌های قدیمی/خراب (مثلاً fj_remove:xyz یا
    confirm_large_dl:abc از پیام‌های قدیمی) تو پارس int(...) کرش می‌کردن
    و هیچ جوابی نمی‌گرفتن. این میدلور بیرونی‌ترینه تا کرش هر هندلر/میدلور
    داخلی رو بگیره و حداقل یه جواب به کاربر بده. دکمه‌ای که اصلاً هندلر
    نداره رو هندلر catch-all آخر فایل جواب می‌ده (میدلور بیرونی فقط وقتی
    یه هندلر match شده اجرا می‌شه)."""

    async def __call__(self, handler, event: CallbackQuery, data: dict):
        try:
            return await handler(event, data)
        except SkipHandler:
            raise
        except Exception:
            logger.exception(f"کرش هندلر کالبک {event.data!r}")
            try:
                await event.answer(
                    "⚠️ این دکمه دیگه معتبر نیست یا خطایی پیش اومد. دوباره تلاش کن.",
                    show_alert=True,
                )
            except Exception:
                pass  # قبلاً جواب گرفته یا کالبک منقضی شده


dp.callback_query.outer_middleware(_CallbackAnswerSafetyMiddleware())


_bot_username: str | None = None
_COMMAND_RE = re.compile(r"^/([a-zA-Z0-9_]+)(?:@([a-zA-Z0-9_]+))?")


class _CommandReactionMiddleware(BaseMiddleware):
    """
    رو دستوری که خطاب به همین باته - یعنی یا دستور خام بدون @یوزرنیم (تو پیوی
    یا وقتی فقط یه بات تو گروپه)، یا دستوری که دقیقاً @یوزرنیم خودِ این بات رو
    صدا زده (مثل /start@NightNote_DL_bot) - یه ری‌اکشن ❤️ می‌ذاره. قبلاً رو
    *هر* پیامی که با "/" شروع می‌شد ری‌اکشن می‌ذاشت، حتی دستوری که تو یه گروپ
    چندبات صریحاً یه بات دیگه رو صدا زده بود (مثلاً /start@SomeOtherBot) - که
    اشتباه بود. چون middlewareه نه یه هندلر جدا، جلوی اجرای هندلر اصلی رو
    نمی‌گیره.
    """

    async def __call__(self, handler, event: types.Message, data: dict):
        if event.text:
            match = _COMMAND_RE.match(event.text)
            if match:
                mentioned_username = match.group(2)
                targets_this_bot = (
                    mentioned_username is None
                    or (_bot_username is not None and mentioned_username.lower() == _bot_username.lower())
                )
                if targets_this_bot:
                    try:
                        await bot.set_message_reaction(
                            event.chat.id, event.message_id, reaction=[ReactionTypeEmoji(emoji="❤")]
                        )
                    except Exception as e:
                        logger.debug(f"گذاشتن ری‌اکشن رو دستور ممکن نشد (بی‌اهمیت): {e}")
        return await handler(event, data)


dp.message.outer_middleware(_CommandReactionMiddleware())


# کش وضعیت عضویت: (channel_id, user_id) -> (expiry_monotonic, status|None)
# None یعنی چک خطا داده (بات ادمین کانال نیست) و کانال کسی رو قفل نمی‌کنه.
# کانفیگ (روشن/خاموش + لیست کانال‌ها) هر بار تازه از دیتابیس خونده می‌شه،
# فقط فراخوانی get_chat_member تلگرام کش می‌شه - قبلاً برای *هر* پیام و
# *هر* کلیک دکمه یه درخواست تلگرام زده می‌شد. دکمه‌ی «عضو شدم» با
# force_refresh کش رو دور می‌زنه تا عضویت تازه بلافاصله دیده بشه.
_member_status_cache: dict = {}
_MEMBER_CACHE_TTL = 60.0


async def _find_unjoined_channels(user_id: int, *, force_refresh: bool = False) -> list:
    """کانال‌های اجباری که کاربر هنوز عضوشون نیست رو برمی‌گردونه (خالی = همه‌جا عضوه)"""
    if _is_admin(user_id):
        return []  # ادمین‌ها هیچ‌وقت قفل نمی‌شن
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    async with async_session_maker() as session:
        if not await BotConfigCRUD.get_bool(session, FORCE_JOIN_ENABLED_KEY, True):
            return []  # سوییچ سراسری عضویت اجباری خاموشه
        channels = await _get_force_join_channels(session)
    if not channels:
        return []

    import time as _time

    now = _time.monotonic()
    if len(_member_status_cache) > 10000:
        for key in [k for k, v in _member_status_cache.items() if v[0] <= now]:
            _member_status_cache.pop(key, None)

    not_joined = []
    for ch in channels:
        cache_key = (str(ch["id"]), user_id)
        cached = _member_status_cache.get(cache_key)
        if not force_refresh and cached and cached[0] > now:
            status = cached[1]
        else:
            try:
                member = await bot.get_chat_member(ch["id"], user_id)
                status = member.status
            except Exception as e:
                # بات ادمین کانال نیست / کانال حذف شده: کاربرها رو بی‌دلیل قفل نمی‌کنیم
                # (قبلاً به نفع سخت‌گیری «عضو نیست» می‌گرفت و کل بات برای همه قفل می‌شد)
                logger.warning(f"چک عضویت کانال {ch.get('id')} ناموفق بود (شاید بات ادمین کانال نیست) - رد شد: {e}")
                status = None
            _member_status_cache[cache_key] = (now + _MEMBER_CACHE_TTL, status)
        if status is not None and is_not_joined(status):
            not_joined.append(ch)
    return not_joined


def _join_keyboard(channels: list) -> InlineKeyboardMarkup:
    """دکمه‌ی هر کانال + «✅ عضو شدم». لینک دعوت خصوصی فقط تو دکمه‌ست، نه متن."""
    rows = []
    for i, ch in enumerate(channels, start=1):
        link = ch.get("link")
        if not link and str(ch.get("id", "")).startswith("@"):
            link = f"https://t.me/{str(ch['id']).lstrip('@')}"
        if not link:
            continue  # کانال خصوصی بدون لینک دعوت - دکمه‌ای نمی‌شه ساخت
        rows.append([InlineKeyboardButton(text=join_button_label(ch, i), url=link, style="primary")])
    rows.append([InlineKeyboardButton(text="✅ عضو شدم", callback_data="checkjoin", style="success")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _send_join_prompt(message: types.Message, channels: list):
    from db.session import async_session_maker
    async with async_session_maker() as session:
        text = await get_text(session, "text_force_join_prompt")
    await message.answer(
        text,
        reply_markup=_join_keyboard(channels),
    )


# کش کوتاه‌مدتِ حالت تعمیر تا برای هر آپدیت یه کوئری دیتابیس نخوره
_maintenance_cache: dict = {"value": False, "at": 0.0}
_MAINTENANCE_CACHE_TTL = 5.0


async def _is_maintenance() -> bool:
    import time as _time
    now = _time.monotonic()
    if now - _maintenance_cache["at"] < _MAINTENANCE_CACHE_TTL:
        return _maintenance_cache["value"]
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    try:
        async with async_session_maker() as session:
            value = await BotConfigCRUD.get_bool(session, MAINTENANCE_KEY, False)
    except Exception as e:
        logger.warning(f"خوندن حالت تعمیر ناموفق بود: {e}")
        value = False
    _maintenance_cache.update(value=value, at=now)
    return value


MAINTENANCE_TEXT = "🔧 <b>ربات در حال به‌روزرسانیه.</b>\nچند دقیقه دیگه دوباره امتحان کن 🙏"


class _MaintenanceMiddleware(BaseMiddleware):
    """حالت تعمیر: فقط ادمین‌ها رد می‌شن. تو پیوی یه پیام کوتاه، تو گروه سکوت
    (تا گروه‌ها اسپم نشن)؛ دکمه‌ها هم با alert جواب می‌گیرن."""

    async def __call__(self, handler, event, data: dict):
        user = getattr(event, "from_user", None)
        if user is None or _is_admin(user.id) or not await _is_maintenance():
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            try:
                await event.answer("🔧 ربات در حال به‌روزرسانیه، کمی بعد امتحان کن.", show_alert=True)
            except Exception:
                pass
            return
        if getattr(event, "chat", None) is not None and event.chat.type == "private":
            try:
                await event.answer(MAINTENANCE_TEXT)
            except Exception:
                pass
        return


dp.message.outer_middleware(_MaintenanceMiddleware())
dp.callback_query.outer_middleware(_MaintenanceMiddleware())


class _ForceJoinMiddleware(BaseMiddleware):
    """
    قبل از اجرای هر هندلری تو پیوی، چک می‌کنه کاربر عضو کانال‌های اجباریه یا نه.
    برخلاف میدلورِ ری‌اکشن (که همیشه ادامه می‌ده)، این یکی اگه کاربر عضو نباشه
    اصلاً handler() رو صدا نمی‌زنه - یعنی واقعاً جلوی اجرای دستور/لینک رو می‌گیره.
    """

    async def __call__(self, handler, event: types.Message, data: dict):
        if event.chat.type == "private" and not _is_admin(event.from_user.id):
            not_joined = await _find_unjoined_channels(event.from_user.id)
            if not_joined:
                await _send_join_prompt(event, not_joined)
                return
        return await handler(event, data)


class _ForceJoinCallbackMiddleware(BaseMiddleware):
    """همون چک عضویت، برای دکمه‌های شیشه‌ای (کیفیت/لغو/...) - جز خودِ دکمه‌ی چک عضویت"""

    async def __call__(self, handler, event: CallbackQuery, data: dict):
        if event.data == "checkjoin" or _is_admin(event.from_user.id):
            return await handler(event, data)
        if event.message and event.message.chat.type == "private":
            not_joined = await _find_unjoined_channels(event.from_user.id)
            if not_joined:
                await event.answer("اول باید عضو کانال‌های موردنیاز بشی. /start رو دوباره بزن.", show_alert=True)
                return
        return await handler(event, data)


dp.message.outer_middleware(_ForceJoinMiddleware())
dp.callback_query.outer_middleware(_ForceJoinCallbackMiddleware())


@dp.callback_query(F.data == "checkjoin")
async def checkjoin_callback(callback: CallbackQuery):
    # کاربر تازه عضو شده؛ کش عضویت رو دور بزن وگرنه تا ۶۰ ثانیه «عضو نیستی» می‌بینه
    not_joined = await _find_unjoined_channels(callback.from_user.id, force_refresh=True)
    if not_joined:
        await callback.answer("هنوز عضو همه‌ی کانال‌ها نشدی!", show_alert=True)
        return
    await callback.answer("✅ عضویت تایید شد!")
    try:
        await callback.message.delete()
    except Exception:
        pass
    from db.session import async_session_maker
    async with async_session_maker() as session:
        text = await get_text(session, "text_joined_confirm")
    await callback.message.answer(text)


@dp.message(Command("forcejoin"))
async def forcejoin_panel_handler(message: types.Message):
    """پنل مدیریت عضویت اجباری - فقط ادمین"""
    if not await _admin_private_only(message):
        return

    text, keyboard = await _forcejoin_panel_content()
    await message.answer(text, reply_markup=keyboard)


async def _forcejoin_panel_content() -> tuple[str, InlineKeyboardMarkup]:
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    async with async_session_maker() as session:
        channels = await _get_force_join_channels(session)
        enabled = await BotConfigCRUD.get_bool(session, FORCE_JOIN_ENABLED_KEY, True)

    if channels:
        lines = []
        for i, ch in enumerate(channels):
            title = html.escape(str(ch.get('title') or ch['id']))
            private = " 🔒" if is_private_invite(ch.get("link")) else ""
            lines.append(f"{i + 1}. {title}{private} (<code>{html.escape(str(ch['id']))}</code>)")
        listing = "کانال‌های فعلی:\n" + "\n".join(lines)
    else:
        listing = "هنوز هیچ کانالی تنظیم نشده."

    rows = [
        [InlineKeyboardButton(
            text=f"🔌 عضویت اجباری: {'روشن ✅' if enabled else 'خاموش ❌'}",
            callback_data="fj_toggle", style="success" if enabled else "danger",
        )],
        [InlineKeyboardButton(text="➕ افزودن کانال", callback_data="fj_add", style="success")],
    ]
    for i, ch in enumerate(channels):
        rows.append([InlineKeyboardButton(
            text=f"❌ حذف: {ch.get('title') or ch['id']}", callback_data=f"fj_remove:{i}", style="danger"
        )])

    text = (
        f"<b>📢 عضویت اجباری</b>\n\n{listing}\n\n"
        "⚠️ برای هر کانال، خودِ بات باید ادمین اون کانال باشه. کانالی که بات توش ادمین "
        "نیست کسی رو قفل نمی‌کنه (فقط تو لاگ هشدار می‌ده).\n"
        "🔒 کانال خصوصی: <code>-100… https://t.me/+…</code> بفرست - لینک دعوت فقط تو دکمه نشون داده می‌شه.\n"
        "ادمین‌ها هیچ‌وقت چک نمی‌شن."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "fj_toggle")
async def fj_toggle_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    async with async_session_maker() as session:
        enabled = await BotConfigCRUD.get_bool(session, FORCE_JOIN_ENABLED_KEY, True)
        await BotConfigCRUD.set(session, FORCE_JOIN_ENABLED_KEY, "false" if enabled else "true",
                                updated_by=callback.from_user.id)
    await callback.answer("عضویت اجباری " + ("خاموش شد" if enabled else "روشن شد"))
    text, keyboard = await _forcejoin_panel_content()
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        pass


@dp.callback_query(F.data == "fj_add")
async def fj_add_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    await callback.answer()
    _pending_forcejoin.set(callback.from_user.id, callback.message.chat.id)
    await callback.message.answer(
        "یه پیام از همون کانال رو <b>فوروارد کن</b> به اینجا (ساده‌ترین راه)، "
        "یا مستقیم @یوزرنیم کانال رو بفرست.\n\n"
        "⚠️ قبلش بات رو ادمین اون کانال کن، وگرنه نمی‌تونه عضویت کاربرا رو چک کنه.\n\n"
        "برای لغو: /cancel"
    )


@dp.callback_query(F.data.startswith("fj_remove:"))
async def fj_remove_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    idx = int(callback.data.split(":", 1)[1])
    from db.session import async_session_maker
    async with async_session_maker() as session:
        channels = await _get_force_join_channels(session)
        if 0 <= idx < len(channels):
            removed = channels.pop(idx)
            await _save_force_join_channels(session, channels)
            await callback.answer(f"حذف شد: {removed.get('title') or removed['id']}")
        else:
            await callback.answer("پیدا نشد.")
            return
    try:
        await callback.message.delete()
    except Exception:
        pass


@dp.message(Command("selfdestruct"))
async def selfdestruct_panel_handler(message: types.Message):
    """
    پنل مدیریت «خودتخریب فایل» - فقط ادمین.
    برای دامنه‌های حساس (مثلاً سایت‌های نامناسب/بزرگسالان) که ادمین صریحاً
    اضافه کرده، فایل بعد از ارسال، بعد از یه مدت مشخص خودکار از چت پاک می‌شه.
    رو یوتیوب/اینستا/تیک‌تاک/آهنگ و بقیه‌ی سایت‌های عادی هیچ تاثیری نداره،
    چون فقط دامنه‌هایی که اینجا صریحاً اضافه بشن رو شامل می‌شه.
    """
    if not await _admin_private_only(message):
        return

    from db.session import async_session_maker
    async with async_session_maker() as session:
        domains = await _get_self_destruct_domains(session)
        seconds = await _get_self_destruct_seconds(session)

    if domains:
        listing = "دامنه‌های فعلی:\n" + "\n".join(f"{i + 1}. <code>{html.escape(d)}</code>" for i, d in enumerate(domains))
    else:
        listing = "هنوز هیچ دامنه‌ای اضافه نشده (یعنی این قابلیت فعلاً برای هیچ سایتی فعال نیست)."

    rows = [
        [InlineKeyboardButton(text="➕ افزودن دامنه", callback_data="sd_add", style="success")],
        [InlineKeyboardButton(text=f"⏱ تغییر زمان (فعلی: {seconds} ثانیه)", callback_data="sd_time", style="primary")],
    ]
    for i, d in enumerate(domains):
        rows.append([InlineKeyboardButton(text=f"❌ حذف: {d}", callback_data=f"sd_remove:{i}", style="danger")])

    await message.answer(
        f"<b>🔥 خودتخریب فایل</b>\n\n"
        f"{listing}\n\n"
        f"⏱ زمان فعلی: <b>{seconds} ثانیه</b>\n\n"
        f"<i>فقط برای دامنه‌های بالا اعمال می‌شه؛ رو یوتیوب/اینستاگرام/تیک‌تاک/آهنگ و بقیه هیچ تاثیری نداره.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@dp.callback_query(F.data == "sd_add")
async def sd_add_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    await callback.answer()
    _pending_selfdestruct.set(callback.from_user.id, callback.message.chat.id, "await_domain")
    await callback.message.answer(
        "دامنه رو بدون http/www بفرست (مثلاً <code>example.com</code>).\n"
        "زیردامنه‌هاش هم خودکار شامل می‌شن.\n\n"
        "برای لغو: /cancel"
    )


@dp.callback_query(F.data == "sd_time")
async def sd_time_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    await callback.answer()
    _pending_selfdestruct.set(callback.from_user.id, callback.message.chat.id, "await_seconds")
    await callback.message.answer(
        "چند ثانیه بعد از ارسال، فایل پاک بشه؟ فقط عدد بفرست (مثلاً <code>90</code> برای ۱.۵ دقیقه).\n\n"
        "برای لغو: /cancel"
    )


@dp.callback_query(F.data.startswith("sd_remove:"))
async def sd_remove_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    idx = int(callback.data.split(":", 1)[1])
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    async with async_session_maker() as session:
        domains = await _get_self_destruct_domains(session)
        if 0 <= idx < len(domains):
            removed = domains.pop(idx)
            await BotConfigCRUD.set(session, "self_destruct_domains", json.dumps(domains))
            await callback.answer(f"حذف شد: {removed}")
        else:
            await callback.answer("پیدا نشد.")
            return
    try:
        await callback.message.delete()
    except Exception:
        pass



# admin_telegram_id -> در حال ویرایش کدوم متنه (فقط تو حافظه، نیازی به پایداری نداره)
_pending_text_edit = _PendingMap()

# کاربرهایی که روی دکمه‌ی «پشتیبانی» زدن و منتظریم پیامشون رو بفرستن
_pending_support = _PendingMap()

# کاربرهایی که /set_thumb زدن (یا دکمه‌ش رو) و منتظریم عکس thumbnail رو بفرستن
_pending_thumb = _PendingMap()

# کاربرهایی که منتظریم شهر/timezone خودشون رو تایپ کنن
_pending_timezone = _PendingMap()

# ادمین‌هایی که /broadcast زدن و منتظریم متن پیام همگانی رو بفرستن
# مقدار: {"html_text": ...} - بعد از دریافت متن، منتظر انتخاب target می‌مونیم
_pending_broadcast = _PendingMap()


def _broadcast_preview_text(html_text: str) -> str:
    """پیش‌نمایش broadcast با سقف ۴۰۹۶ کاراکتر تلگرام: متن ادمین خودش تا
    ۴۰۹۶ می‌تونه باشه و html_text (تگ/موجودیت) + هدر/فوتر پیش‌نمایش از
    سقف ردش می‌کرد؛ تلگرام پیش‌نمایش رو رد می‌کرد و ادمین بدون دکمه‌ی
    تأیید/لغو تو حالت confirm گیر می‌کرد. بدنه رو امن (بدون شکستن
    تگ/موجودیت) کوتاه می‌کنیم؛ متن کاملِ ذخیره‌شده برای ارسال دست‌نخورده‌ست."""
    header = "پیش‌نمایش پیام:\n\n"
    footer = "\n\n⬆️ این پیام دقیقاً همینطوری برای کاربرها فرستاده می‌شه. برای کیا بفرستم؟"
    note = "\n(پیش‌نمایش کوتاه شد؛ متن کامل ارسال می‌شه)"
    budget = 4096 - len(header) - len(footer)
    if len(html_text) > budget:
        budget -= len(note)
        return header + truncate_html(html_text, budget) + note + footer
    return header + html_text + footer

# (chat_id ادمین، message_id پیام فوروارد شده) -> telegram_id کاربر اصلی
# تا وقتی ادمین روی پیام پشتیبانی ریپلای می‌کنه، بدونیم باید جواب کدوم کاربر بره
_support_replies: dict[tuple[int, int], int] = {}

# ادمین در حال گرفتن (capture) ایموجی پرمیومه - فقط تو حافظه.
# state["stage"] == "await_emoji" یعنی منتظر پیامی هستیم که ایموجی(های)
# پرمیوم توشه؛ همون کاراکتر خودش کلید نگاشته می‌شه، نیاز به اسم دستی نیست.
_pending_emoji = _PendingMap()


def _extract_custom_emoji_ids(message) -> list[tuple[str, str]]:
    """همه‌ی ایموجی‌های پرمیوم داخل یه پیام رو برمی‌گردونه: [(کاراکتر, custom_emoji_id), ...]
    (می‌تونه چندتا با هم تو یه پیام باشه، هرکدوم جدا ثبت می‌شه)."""
    if not message.entities or not message.text:
        return []
    out = []
    for entity in message.entities:
        if entity.type == "custom_emoji" and getattr(entity, "custom_emoji_id", None):
            char = message.text[entity.offset: entity.offset + entity.length]
            out.append((char, entity.custom_emoji_id))
    return out


async def _get_force_join_channels(session) -> list:
    """لیست کانال‌های عضویت اجباری: [{"id": ..., "title": ..., "link": ...}, ...]"""
    from db.crud import BotConfigCRUD
    raw = await BotConfigCRUD.get(session, "force_join_channels")
    try:
        return json.loads(raw) if raw else []
    except Exception:
        return []


async def _save_force_join_channels(session, channels: list):
    from db.crud import BotConfigCRUD
    await BotConfigCRUD.set(session, "force_join_channels", json.dumps(channels))


# ادمین‌هایی که منتظریم برای عضویت اجباری یه کانال معرفی کنن (فوروارد یا @username)
_pending_forcejoin = _PendingMap()


def _parse_channel_input(text: str) -> Optional[str]:
    """از رو یه لینک t.me یا @username، شناسه‌ی قابل استفاده برای get_chat_member می‌سازه"""
    text = text.strip()
    m = re.match(r'(?:https?://)?t\.me/([a-zA-Z0-9_]+)/?$', text)
    if m:
        return f"@{m.group(1)}"
    if text.startswith("@") and re.match(r'^@[a-zA-Z0-9_]{4,}$', text):
        return text
    if re.match(r'^-?\d+$', text):
        return text
    return None


async def _get_self_destruct_domains(session) -> list:
    from db.crud import BotConfigCRUD
    raw = await BotConfigCRUD.get(session, "self_destruct_domains")
    try:
        return json.loads(raw) if raw else []
    except Exception:
        return []


async def _get_self_destruct_seconds(session) -> int:
    from db.crud import BotConfigCRUD
    raw = await BotConfigCRUD.get(session, "self_destruct_seconds")
    try:
        return int(raw) if raw else 90
    except Exception:
        return 90


# ادمین‌هایی که منتظریم یه دامنه/زمان برای خودتخریب فایل معرفی کنن.
# مقدار: "await_domain" یا "await_seconds"
_pending_selfdestruct = _PendingMap()


async def _main_menu_keyboard(session) -> InlineKeyboardMarkup:
    buttons = {
        "menu_help": InlineKeyboardButton(
            text="📖 راهنما", callback_data="menu_help", style="primary",
        ),
        "menu_mystats": InlineKeyboardButton(
            text="📊 آمار من", callback_data="menu_mystats", style="primary",
        ),
        "menu_support": InlineKeyboardButton(
            text="🆘 پشتیبانی", callback_data="menu_support", style="success",
        ),
        "menu_settings": InlineKeyboardButton(
            text="⚙️ تنظیمات", callback_data="menu_settings",
        ),
    }
    return InlineKeyboardMarkup(inline_keyboard=[
        [buttons["menu_help"], buttons["menu_mystats"]],
        [buttons["menu_support"], buttons["menu_settings"]],
    ])


QUALITY_LABELS = {
    "best": "🏆 بهترین کیفیت",
    "1080p": "1080p",
    "720p": "720p",
    "480p": "480p",
    "360p": "360p",
    "240p": "240p",
    "audio": "🎵 فقط صدا",
    "mp3v": "🎵 فقط آهنگ (MP3 192k)",
    "video_note": "⭕️ پیام ویدیویی (گرد)",
}


def _quality_keyboard(job_id: int) -> InlineKeyboardMarkup:
    from utils import size_estimate

    table = size_estimate.hints(job_id)
    if not table:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=QUALITY_LABELS["best"], callback_data=f"quality:{job_id}:best", style="primary")],
            [
                InlineKeyboardButton(text=QUALITY_LABELS["1080p"], callback_data=f"quality:{job_id}:1080p", style="primary"),
                InlineKeyboardButton(text=QUALITY_LABELS["720p"], callback_data=f"quality:{job_id}:720p", style="primary"),
            ],
            [
                InlineKeyboardButton(text=QUALITY_LABELS["480p"], callback_data=f"quality:{job_id}:480p", style="primary"),
                InlineKeyboardButton(text=QUALITY_LABELS["audio"], callback_data=f"quality:{job_id}:audio", style="success"),
            ],
            [InlineKeyboardButton(text=QUALITY_LABELS["video_note"], callback_data=f"quality:{job_id}:video_note", style="success")],
            [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
        ])
    # حجم تخمینی هر کیفیت (از --dump-json) کنار دکمه؛ بالاتر از سقف = ⛔ (زدنش توضیح می‌ده)
    cap = int(settings.MAX_FILE_SIZE_MB) * 1024 * 1024

    def _btn(code: str, style: str = "primary") -> InlineKeyboardButton:
        b = table.get(code)
        label = QUALITY_LABELS[code]
        if b is not None:
            label = f"{'⛔ ' if b > cap else ''}{label} (~{size_estimate.human_mb(b)})"
        return InlineKeyboardButton(text=label, callback_data=f"quality:{job_id}:{code}", style=style)

    rows = [[_btn("best")], [_btn("1080p"), _btn("720p")]]
    low = [c for c in ("480p", "360p", "240p")
           if table.get(c) is not None and (c == "240p" or table.get(c) != table.get({"480p": "360p", "360p": "240p"}[c]))]
    rows.append([_btn(c) for c in (low or ["480p"])])
    rows.append([_btn("audio", "success")])
    rows.append([InlineKeyboardButton(text=QUALITY_LABELS["video_note"], callback_data=f"quality:{job_id}:video_note", style="success")])
    rows.append([InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _too_big_keyboard(job_id: int, fitting: list[str], cap_bytes: Optional[int] = None) -> InlineKeyboardMarkup:
    from utils import size_estimate

    table = size_estimate.hints(job_id) or {}
    rows = []
    for code in fitting:
        b = table.get(code)
        rows.append([InlineKeyboardButton(
            text=f"{QUALITY_LABELS.get(code, code)} (~{size_estimate.human_mb(b)})",
            callback_data=f"quality:{job_id}:{code}", style="primary",
        )])
    a = table.get("audio")
    if a is not None and a <= (cap_bytes or int(settings.MAX_FILE_SIZE_MB) * 1024 * 1024):
        rows.append([InlineKeyboardButton(
            text=f"{QUALITY_LABELS['audio']} (~{size_estimate.human_mb(a)})",
            callback_data=f"quality:{job_id}:audio", style="success",
        )])
    rows.append([InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


_CAPTION_TITLE_MAX_CHARS = 80


def _cached_caption_header_and_body(cached) -> tuple[str, str]:
    """هدرِ بولد و بدنه‌ی caption رو برای فایلِ کش‌شده می‌سازه.

    سایت‌هایی مثل تیک‌تاک/پینترست عنوان کوتاه واقعی ندارن - فیلد title همون
    کپشن کامل پسته (می‌تونه صدها کاراکتر/پر از هشتگ باشه). قبلاً این متن کامل
    عیناً تو هدر بولد <b>...</b> می‌رفت. حالا هدر رو کوتاه می‌کنیم و مطمئن
    می‌شیم متن کامل جایی تو بدنه گم نشه (همون منطقی که worker/tasks.py برای
    ارسال معمولی/غیرکش‌شده داره)."""
    from utils.filename import title_from_url
    raw_title = (cached.title or title_from_url(getattr(cached, "url", "")) or "بدون عنوان").strip()
    if len(raw_title) > _CAPTION_TITLE_MAX_CHARS:
        short_title = raw_title[:_CAPTION_TITLE_MAX_CHARS].rstrip() + "…"
    else:
        short_title = raw_title
    safe_title = html.escape(short_title)

    description = (cached.description or "").strip()
    header_was_truncated = short_title != raw_title

    if description and description != raw_title:
        body = f"\n{html.escape(description)}\n"
    elif header_was_truncated:
        body = f"\n{html.escape(description or raw_title)}\n"
    else:
        body = ""
    return safe_title, body


async def _send_long_caption_remainder(sent_message, full_caption: str):
    """اگه caption واقعی از سقف ۱۰۲۴ کاراکتریِ تلگرام بلندتر بود و بالاتر برش
    خورد، ادامه‌ش رو گم نمی‌کنیم - جدا (ریپلای به همون فایل) می‌فرستیم. همون
    باگی که تو ارسال معمولی (worker/tasks.py) بود، اینجا (ارسال از کش) هم بود."""
    if not sent_message or not full_caption or len(full_caption) <= 1024:
        return
    remainder = full_caption[1010:].lstrip("… \n")
    if not remainder:
        return
    try:
        first = True
        for i in range(0, len(remainder), 4096):
            chunk = remainder[i:i + 4096]
            text = ("📝 <b>ادامه‌ی کپشن:</b>\n\n" + chunk) if first else chunk
            first = False
            await sent_message.reply(text, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"ارسال ادامه‌ی کپشنِ بلند (کش) ناموفق بود: {e}")


async def _send_cached_file(target, cached, requester=None):
    """ارسال فایل از کش - قابل استفاده هم برای پیام معمولی هم برای callback.message.
    requester: کاربری که درخواست داده (برای ثبت «دوباره فرستاده شد به …» تو انبار)."""
    sent = await _send_cached_file_inner(target, cached)
    try:
        from utils.adult_sites import is_adult_url as _adult
        if sent is not None and requester is not None and not _adult(cached.source_url or ""):
            from urllib.parse import urlparse as _up
            from worker.vault_jobs import info_from_tg_user, mirror_media_bg
            mirror_media_bg(target.bot, sent, info_from_tg_user(
                requester, reuse=True, url=cached.source_url,
                site=(_up(cached.source_url or "").hostname or "").removeprefix("www."),
                title=cached.title, performer=cached.artist, quality=cached.quality,
                duration=cached.duration,
            ))
    except Exception as e:
        logger.warning(f"ثبت استفاده‌ی دوباره تو انبار ناموفق: {type(e).__name__}")
    return sent


async def _send_cached_file_inner(target, cached):
    safe_title, body = _cached_caption_header_and_body(cached)
    if cached.file_type == FileType.AUDIO:
        full_caption = f"<b>🎵 {safe_title}</b>\n"
        full_caption += f"👤 {html.escape(cached.artist or 'هنرمند نامشخص')}\n"
        if cached.album:
            full_caption += f"💿 {html.escape(cached.album)}\n"
        if cached.duration:
            from datetime import timedelta
            full_caption += f"⏱ {timedelta(seconds=cached.duration)}\n"
        full_caption += body
        caption = full_caption
        if len(caption) > 1024:
            caption = caption[:1010].rstrip() + "…"
        sent = await target.answer_audio(cached.telegram_file_id, caption=caption, parse_mode="HTML")
        await _send_long_caption_remainder(sent, full_caption)
    elif cached.file_type == FileType.DOCUMENT:
        full_caption = f"<b>📦 {html.escape(cached.file_name or cached.title or 'فایل')}</b>\n"
        full_caption += body
        caption = full_caption
        if len(caption) > 1024:
            caption = caption[:1010].rstrip() + "…"
        sent = await target.answer_document(cached.telegram_file_id, caption=caption, parse_mode="HTML")
        await _send_long_caption_remainder(sent, full_caption)
    elif cached.file_type == FileType.PHOTO:
        full_caption = f"<b>🖼 {safe_title}</b>\n"
        full_caption += body
        caption = full_caption
        if len(caption) > 1024:
            caption = caption[:1010].rstrip() + "…"
        sent = await target.answer_photo(cached.telegram_file_id, caption=caption, parse_mode="HTML")
        await _send_long_caption_remainder(sent, full_caption)
    elif cached.file_type == FileType.VIDEO_NOTE:
        # پیام ویدیویی (گرد) توی تلگرام caption قبول نمی‌کنه
        sent = await target.answer_video_note(cached.telegram_file_id)
    else:
        full_caption = f"<b>🎬 {safe_title}</b>\n"
        if cached.artist:
            full_caption += f"👤 {html.escape(cached.artist)}\n"
        if cached.duration:
            from datetime import timedelta
            full_caption += f"⏱ {timedelta(seconds=cached.duration)}\n"
        full_caption += body
        caption = full_caption
        if len(caption) > 1024:
            caption = caption[:1010].rstrip() + "…"
        sent = await target.answer_video(cached.telegram_file_id, caption=caption, parse_mode="HTML")
        await _send_long_caption_remainder(sent, full_caption)
    return sent


@dp.error()
async def global_error_handler(event: types.ErrorEvent):
    """
    شبکه‌ی ایمنیِ آخر: اگه یه خطای پیش‌بینی‌نشده از هر هندلری بیرون بزنه
    (مثلاً وقتی چندین کاربر همزمان پیام می‌فرستن و یه جای غیرمنتظره خطا می‌ده)،
    این‌جا فقط لاگ می‌شه و کل بات و پردازش بقیه‌ی کاربرا متوقف نمی‌شه.
    """
    logger.error(f"خطای پیش‌بینی‌نشده تو یه هندلر: {event.exception}", exc_info=event.exception)
    return True


@dp.my_chat_member()
async def on_bot_membership_changed(event: types.ChatMemberUpdated):
    """وقتی بات به یه گروه/سوپرگروه اضافه می‌شه، خودشو معرفی می‌کنه و می‌گه
    برای کارکرد کامل (پاک کردن پیام وضعیت + ری‌اکشن) بهش دسترسی ادمین بدن."""
    if event.new_chat_member.user.id != bot.id:
        return

    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status
    just_joined = old_status in ("left", "kicked") and new_status in ("member", "administrator", "restricted")
    if not just_joined:
        return

    if event.chat.type not in ("group", "supergroup"):
        return

    from db.session import async_session_maker
    async with async_session_maker() as session:
        text = await get_text(session, "text_group_welcome")

    try:
        await bot.send_message(event.chat.id, text)
    except Exception as e:
        logger.warning(f"نتونستم پیام معرفی رو تو چت {event.chat.id} بفرستم: {e}")


@dp.message(CommandStart())
async def start_handler(message: types.Message):
    from db.session import async_session_maker
    async with async_session_maker() as session:
        # فقط برای اثر جانبی: رکورد کاربر ساخته/به‌روز می‌شه (اگه نباشه)
        await UserCRUD.get_or_create(
            session,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            full_name=message.from_user.first_name or "کاربر"
        )
        # اسم کاربر کنترل‌شده‌ی خودشه؛ یه «<» توش پیام /start رو با خطای
        # پارس موجودیت تلگرام می‌کشت
        text = await get_text(
            session, "text_start",
            name=html.escape(message.from_user.first_name or "دوست"),
        )
        keyboard = await _main_menu_keyboard(session)
    await message.answer(text, reply_markup=keyboard)


@dp.message(Command("help"))
async def help_handler(message: types.Message):
    from db.session import async_session_maker
    async with async_session_maker() as session:
        text = await get_text(session, "text_help")
    await message.answer(text)


@dp.callback_query(F.data == "menu_help")
async def menu_help_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    await callback.answer()
    async with async_session_maker() as session:
        text = await get_text(session, "text_help")
    await callback.message.answer(text)


@dp.callback_query(F.data == "menu_support")
async def menu_support_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    await callback.answer()
    _pending_support.set(callback.from_user.id, callback.message.chat.id)
    async with async_session_maker() as session:
        text = await get_text(session, "text_support")
    await callback.message.answer(text)


@dp.callback_query(F.data == "menu_mystats")
async def menu_mystats_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    async with async_session_maker() as session:
        user = await UserCRUD.get_or_create(
            session,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            full_name=callback.from_user.first_name or "کاربر"
        )
        summary = await DownloadJobCRUD.get_user_summary(session, user.id)
        daily_limit = await get_daily_limit(session)

    unlimited = bool(user.is_premium) or _is_admin(callback.from_user.id) or daily_limit <= 0
    limit_label = "نامحدود" + (" ⭐️ پرمیوم" if user.is_premium else "") if unlimited else str(daily_limit)
    await callback.answer()
    await callback.message.answer(
        f"<b>📊 آمار تو</b>\n\n"
        f"📥 کل دانلودها: {summary['total']}\n"
        f"✅ موفق: {summary['success']}\n"
        f"📅 امروز: {summary['today']} از {limit_label}"
    )


# ============================================================
# ⚙️ منوی تنظیمات شخصی کاربر (/settings)
# ============================================================

def _settings_keyboard(user) -> InlineKeyboardMarkup:
    spoiler_on = bool(getattr(user, "spoiler_effect", False))
    doc_on = bool(getattr(user, "upload_as_document", False))
    rename_on = bool(getattr(user, "show_rename_option", False))
    screenshots_on = getattr(user, "receive_screenshots", None)
    screenshots_on = True if screenshots_on is None else bool(screenshots_on)  # پیش‌فرض روشن
    tz = getattr(user, "timezone", None) or "تنظیم‌نشده"
    rows = [
        [InlineKeyboardButton(text=f"⏰ تنظیم منطقه‌ی زمانی ({tz})", callback_data="set_tz")],
        [InlineKeyboardButton(text="🖼 دیدن Thumbnail فعلی", callback_data="thumb_view")],
        [InlineKeyboardButton(text="🗑 حذف Thumbnail", callback_data="thumb_delete")],
        [InlineKeyboardButton(
            text=f"💥 افکت اسپویلر: {'روشن ✅' if spoiler_on else 'خاموش ❌'}",
            callback_data="toggle_spoiler",
        )],
        [InlineKeyboardButton(
            text=f"📎 ارسال به‌صورت فایل/سند: {'روشن ✅' if doc_on else 'خاموش ❌'}",
            callback_data="toggle_docmode",
        )],
        [InlineKeyboardButton(
            text=f"✏️ نمایش گزینه‌ی تغییر نام: {'روشن ✅' if rename_on else 'خاموش ❌'}",
            callback_data="toggle_rename",
        )],
        [InlineKeyboardButton(
            text=f"📸 دریافت اسکرین‌شات پیش‌نمایش: {'روشن ✅' if screenshots_on else 'خاموش ❌'}",
            callback_data="toggle_screenshots",
        )],
        [InlineKeyboardButton(text="« بازگشت", callback_data="menu_back")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _get_settings_user(telegram_id: int, username: str, full_name: str):
    from db.session import async_session_maker
    async with async_session_maker() as session:
        return await UserCRUD.get_or_create(
            session, telegram_id=telegram_id, username=username, full_name=full_name or "کاربر"
        )


@dp.message(Command("settings"))
async def settings_handler(message: types.Message):
    user = await _get_settings_user(
        message.from_user.id, message.from_user.username, message.from_user.first_name
    )
    await message.answer(
        "⚙️ <b>تنظیمات شخصی تو</b>\n\n"
        "می‌تونی برای فایل‌هایی که دانلود می‌کنی یه thumbnail دلخواه ست کنی "
        "(کافیه یه عکس بفرستی، لازم نیست هر بار دستور بزنی)، افکت اسپویلر رو "
        "روشن/خاموش کنی، یا انتخاب کنی همیشه به‌صورت فایل/سند برات بفرستم.",
        reply_markup=_settings_keyboard(user),
    )


@dp.callback_query(F.data == "menu_settings")
async def menu_settings_callback(callback: CallbackQuery):
    user = await _get_settings_user(
        callback.from_user.id, callback.from_user.username, callback.from_user.first_name
    )
    await callback.answer()
    await callback.message.answer(
        "⚙️ <b>تنظیمات شخصی تو</b>",
        reply_markup=_settings_keyboard(user),
    )


@dp.callback_query(F.data == "menu_back")
async def settings_back_callback(callback: CallbackQuery):
    await callback.answer()
    try:
        await callback.message.delete()
    except Exception:
        pass


_SETTINGS_TOGGLE_FIELDS = {
    "toggle_spoiler": "spoiler_effect",
    "toggle_docmode": "upload_as_document",
    "toggle_rename": "show_rename_option",
    "toggle_screenshots": "receive_screenshots",
}


@dp.callback_query(F.data.in_(set(_SETTINGS_TOGGLE_FIELDS.keys())))
async def settings_toggle_callback(callback: CallbackQuery):
    from db.session import async_session_maker

    field = _SETTINGS_TOGGLE_FIELDS[callback.data]
    async with async_session_maker() as session:
        user = await UserCRUD.get_or_create(
            session,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            full_name=callback.from_user.first_name or "کاربر",
        )
        current = getattr(user, field, False)
        # receive_screenshots پیش‌فرضش (None) یعنی روشنه؛ بقیه پیش‌فرضشون خاموشه
        current_bool = True if (field == "receive_screenshots" and current is None) else bool(current)
        new_value = not current_bool
        user = await UserCRUD.update_settings(session, callback.from_user.id, **{field: new_value})

    await callback.answer("✅ ذخیره شد")
    try:
        await callback.message.edit_reply_markup(reply_markup=_settings_keyboard(user))
    except Exception:
        pass


@dp.callback_query(F.data == "thumb_view")
async def thumb_view_callback(callback: CallbackQuery):
    from db.session import async_session_maker

    async with async_session_maker() as session:
        user = await UserCRUD.get_or_create(
            session,
            telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            full_name=callback.from_user.first_name or "کاربر",
        )
    await callback.answer()
    if user.custom_thumbnail_file_id:
        await callback.message.answer_photo(
            user.custom_thumbnail_file_id, caption="🖼 این thumbnail فعلی توئه."
        )
    else:
        await callback.message.answer(
            "هنوز thumbnail‌ای ست نکردی. فقط کافیه یه عکس برام بفرستی 📷"
        )


@dp.callback_query(F.data == "thumb_delete")
async def thumb_delete_callback(callback: CallbackQuery):
    from db.session import async_session_maker

    async with async_session_maker() as session:
        await UserCRUD.update_settings(
            session, callback.from_user.id, custom_thumbnail_file_id=None
        )
    await callback.answer("🗑 حذف شد")
    await callback.message.answer("Thumbnail حذف شد.")


@dp.callback_query(F.data == "set_tz")
async def set_tz_callback(callback: CallbackQuery):
    await callback.answer()
    _pending_timezone.set(callback.from_user.id, callback.message.chat.id)
    await callback.message.answer(
        "⏰ اسم شهرت رو به فارسی یا انگلیسی بفرست (مثلاً «تهران» یا «Tehran»)، "
        "یا یه لوکیشن تلگرامی برام شیر کن."
    )


@dp.message(Command("set_thumb"))
async def set_thumb_handler(message: types.Message):
    _pending_thumb.set(message.from_user.id, message.chat.id)
    await message.answer(
        "لطفاً عکسی که می‌خوای به‌عنوان thumbnail دلخواه ست بشه رو بفرست.\n\n"
        "لازم نیست هر بار این دستور رو بزنی، بعد از این هر عکسی که بفرستی همینو "
        "به‌عنوان thumbnail استفاده می‌کنم 😅"
    )


# نگاشت اسم فارسی/انگلیسی شهرهای پرکاربرد به IANA timezone - چون کاربرها معمولاً
# اسم شهر می‌فرستن نه خودِ رشته‌ی فنی «Asia/Tehran»
_CITY_TZ_MAP = {
    "تهران": "Asia/Tehran", "tehran": "Asia/Tehran", "iran": "Asia/Tehran",
    "دبی": "Asia/Dubai", "dubai": "Asia/Dubai",
    "استانبول": "Europe/Istanbul", "istanbul": "Europe/Istanbul", "turkey": "Europe/Istanbul",
    "لندن": "Europe/London", "london": "Europe/London",
    "برلین": "Europe/Berlin", "berlin": "Europe/Berlin", "germany": "Europe/Berlin",
    "نیویورک": "America/New_York", "new york": "America/New_York",
}


async def _handle_pending_settings_text(message: types.Message) -> bool:
    """اگه کاربر تو حالت انتظار (thumbnail/timezone) بود، متنش رو پردازش می‌کنه.
    True برمی‌گردونه اگه پیام رو مصرف کرده باشه (پس دیگه نباید به‌عنوان لینک دانلود پردازش بشه)."""
    uid = message.from_user.id

    if _pending_timezone.has(uid, message.chat.id) and message.text:
        _pending_timezone.discard(uid)
        from db.session import async_session_maker
        key = message.text.strip().lower()
        tz = _CITY_TZ_MAP.get(key) or _CITY_TZ_MAP.get(message.text.strip())
        if not tz:
            await message.answer(
                "این شهر رو نشناختم 🙁 فعلاً از این‌ها یکی رو امتحان کن: "
                "تهران، دبی، استانبول، لندن، برلین، نیویورک."
            )
            return True
        async with async_session_maker() as session:
            await UserCRUD.update_settings(session, uid, timezone=tz)
        await message.answer(f"✅ منطقه‌ی زمانی روی «{tz}» تنظیم شد.")
        return True

    return False


@dp.message(F.location)
async def handle_location_for_timezone(message: types.Message):
    uid = message.from_user.id
    if not _pending_timezone.has(uid, message.chat.id):
        # aiogram بعد از اولین هندلرِ match‌شده propagation رو متوقف می‌کنه
        # (return ساده کافیه تا آپدیت «مصرف‌شده» حساب بشه) - پس بی‌SkipHandler
        # همه‌ی لوکیشن‌ها همین‌جا گم می‌شدن.
        raise SkipHandler
    _pending_timezone.discard(uid)
    # بدون سرویس جغرافیایی خارجی، از روی longitude یه تخمین ساده UTC offset می‌زنیم
    # و به نزدیک‌ترین timezone شناخته‌شده گرد می‌کنیم - برای دقت کامل بعداً می‌شه
    # timezonefinder اضافه کرد.
    lon = message.location.longitude
    from db.session import async_session_maker
    tz = "Asia/Tehran" if 44 <= lon <= 64 else "Etc/UTC"
    async with async_session_maker() as session:
        await UserCRUD.update_settings(session, uid, timezone=tz)
    await message.answer(f"✅ منطقه‌ی زمانی روی «{tz}» تنظیم شد.")


@dp.message(F.photo)
async def handle_thumbnail_photo(message: types.Message):
    # نکته‌ی مهم: چون این بات از قبل عکس‌های ارسالی تو چت خصوصی رو برای فیچر
    # «دانلود مستقیم فایلِ ارسالی» مصرف می‌کنه (نگاه کن به handle_other/
    # _prompt_upload_direct_link)، عمداً *فقط* وقتی uid تو _pending_thumb هست
    # (یعنی /set_thumb زده یا دکمه‌ی مربوطه رو زده) عکس رو به‌عنوان thumbnail
    # می‌گیریم - نه هر عکسی که فرستاده می‌شه. اگه می‌خوای رفتار «هر عکسی خودکار
    # thumbnail بشه» (مثل اسکرین‌شاتی که فرستادی) رو هم بخوای، به‌جاش این چک
    # رو بردار.
    uid = message.from_user.id
    if not _pending_thumb.has(uid, message.chat.id):
        # ⚠️ بدون SkipHandler این هندلر *همه‌ی* عکس‌ها رو می‌بلعید و عکس هرگز
        # به handle_other (فیچر «فایل آپلودی ← لینک مستقیم») نمی‌رسید - aiogram
        # بعد از اولین هندلرِ match‌شده propagation رو متوقف می‌کنه، حتی اگه
        # هندلر فقط return کنه. raise کردن SkipHandler یعنی «مصرفش نکردم،
        # بده به هندلر بعدی».
        raise SkipHandler
    _pending_thumb.discard(uid)
    from db.session import async_session_maker
    file_id = message.photo[-1].file_id
    async with async_session_maker() as session:
        await UserCRUD.update_settings(session, uid, custom_thumbnail_file_id=file_id)
    await message.answer("✅ Thumbnail ذخیره شد و از این به بعد برای فایل‌هات استفاده می‌شه.")


def _is_admin(user_id: int) -> bool:
    """آیا این کاربر ادمین بات هست؟"""
    return user_id in settings.ADMIN_IDS


async def _admin_private_only(message: types.Message) -> bool:
    """دستورهای ادمین/حساس فقط تو چت خصوصی: /support یا /userinfo تو گروه
    اطلاعات کاربرها رو جلوی همه‌ی اعضای گروه می‌ذاشت. غیرادمین مثل قبل
    هیچ جوابی نمی‌گیره؛ ادمین تو گروه یه راهنمایی کوتاه می‌گیره."""
    if not _is_admin(message.from_user.id):
        return False
    if message.chat.type != "private":
        await message.answer("🛠 این دستور فقط تو چت خصوصیِ بات کار می‌کنه.")
        return False
    return True


async def _admin_callback_private_only(callback: CallbackQuery) -> bool:
    """همون محدودیت برای دکمه‌های پنل ادمین (پنل قدیمیِ تو گروه نباید کار کنه)."""
    if not _is_admin(callback.from_user.id):
        await callback.answer()
        return False
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer("🛠 پنل ادمین فقط تو چت خصوصی کار می‌کنه.", show_alert=True)
        return False
    return True


@dp.message(Command("stats"))
async def stats_handler(message: types.Message):
    """آمار بات - فقط برای ادمین"""
    if not await _admin_private_only(message):
        return

    from db.session import async_session_maker
    from db.crud import DownloadStatsCRUD, DownloadJobCRUD, BotConfigCRUD

    async with async_session_maker() as session:
        stats = await DownloadStatsCRUD.get_today_stats(session)
        enabled = await BotConfigCRUD.get_bool(session, "bot_enabled", True)
        max_size = await BotConfigCRUD.get_int(session, "max_file_size_mb", settings.MAX_FILE_SIZE_MB)
        # «پرکاربردترین» رو از خود jobهای امروز حساب می‌کنیم (mode واقعی) -
        # ستون most_used_site قبلاً با هر دانلود overwrite می‌شد و عملاً
        # «آخرین سایت» بود، نه پرکاربردترین.
        top_site = await DownloadJobCRUD.get_most_used_site_today(session)

    status_emoji = "🟢 روشن" if enabled else "🔴 خاموش"
    if stats:
        await message.answer(
            f"<b>📊 آمار امروز</b>\n\n"
            f"وضعیت بات: {status_emoji}\n"
            f"سقف حجم فایل: {max_size} MB\n\n"
            f"📥 کل دانلودها: {stats.total_downloads}\n"
            f"✅ موفق: {stats.successful_downloads}\n"
            f"❌ ناموفق: {stats.failed_downloads}\n"
            f"💾 حجم کل: {stats.total_size_mb:.1f} MB\n"
            f"🔥 پرکاربردترین سایت: {html.escape(top_site or '-')}"
        )
    else:
        await message.answer(
            f"<b>📊 آمار امروز</b>\n\n"
            f"وضعیت بات: {status_emoji}\n"
            f"سقف حجم فایل: {max_size} MB\n\n"
            f"هنوز امروز دانلودی ثبت نشده."
        )


@dp.callback_query(F.data.startswith("bcast_send:"))
async def broadcast_send_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return

    target = callback.data.split(":", 1)[1]
    pending_b = _pending_broadcast.pop(callback.from_user.id, callback.message.chat.id, None)

    if target == "cancel" or not pending_b or "html_text" not in pending_b:
        await callback.answer()
        await callback.message.edit_text("لغو شد.")
        return

    await callback.answer("شروع شد...")
    html_text = pending_b["html_text"]

    from db.session import async_session_maker
    async with async_session_maker() as session:
        if target == "active7":
            targets = await UserCRUD.get_active_telegram_ids_since(session, days=7)
        else:
            targets = await UserCRUD.get_all_telegram_ids(session)

    await callback.message.edit_text(f"📤 در حال ارسال به {len(targets)} کاربر...")

    sent, failed = 0, 0
    for i, telegram_id in enumerate(targets):
        try:
            await bot.send_message(telegram_id, html_text, parse_mode="HTML")
            sent += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await bot.send_message(telegram_id, html_text, parse_mode="HTML")
                sent += 1
            except Exception:
                failed += 1
        except Exception:
            # کاربر بات رو بلاک کرده، اکانتش پاک شده و غیره - طبیعیه، فقط می‌شمریم
            failed += 1

        # فاصله‌ی کوچیک بین پیام‌ها تا محدودیت نرخ تلگرام (~30 پیام/ثانیه به چت‌های
        # مختلف) رو رد نکنیم؛ هر ۵۰ تا هم پیشرفت رو آپدیت می‌کنیم که ادمین بدونه گیر نکرده
        await asyncio.sleep(0.05)
        if (i + 1) % 50 == 0:
            try:
                await callback.message.edit_text(f"📤 در حال ارسال... {i + 1}/{len(targets)}")
            except Exception:
                pass

    await callback.message.edit_text(
        f"✅ پیام همگانی تموم شد.\n\n📬 موفق: {sent}\n🚫 ناموفق (بلاک/حذف‌شده): {failed}"
    )


@dp.message(Command("cancel"))
async def cancel_pending_handler(message: types.Message):
    """لغو هر حالت انتظاریِ در جریان.

    قبلاً فقط چندتا از stateها رو پاک می‌کرد؛ بقیه (emoji/forcejoin/
    selfdestruct/text_edit/support/upload-name) با اینکه پیام راهنماشون
    می‌گفت «برای لغو: /cancel» واقعاً لغو نمی‌شدن — چون چک‌های داخلی
    «if text == "/cancel"» تو handle_message هرگز اجرا نمی‌شدن (هندلر
    Command("cancel") اول match می‌شه و جلوی بقیه رو می‌گیره). وخیم‌ترین
    حالت text_edit بود: /cancel کار نمی‌کرد و پیام بعدیِ ادمین جایگزین
    یکی از متن‌های ربات می‌شد."""
    uid = message.from_user.id
    had_pending = (
        uid in _pending_broadcast
        or uid in _pending_thumb
        or uid in _pending_timezone
        or uid in _pending_direct_link_name
        or uid in _pending_upload_direct_link_name
        or uid in _pending_emoji
        or uid in _pending_forcejoin
        or uid in _pending_selfdestruct
        or uid in _pending_text_edit
        or uid in _pending_support
        or uid in _pending_cookies
        or uid in _pending_ig_login
        or uid in _pending_limit
    )
    _pending_broadcast.pop(uid, None)
    _pending_thumb.discard(uid)
    _pending_timezone.discard(uid)
    _pending_direct_link_name.pop(uid, None)
    _pending_upload_direct_link_name.pop(uid, None)
    _pending_emoji.pop(uid, None)
    _pending_forcejoin.discard(uid)
    _pending_selfdestruct.pop(uid, None)
    _pending_text_edit.pop(uid, None)
    _pending_support.discard(uid)
    _pending_cookies.pop(uid, None)
    _pending_ig_login.pop(uid, None)
    _pending_limit.discard(uid)
    await message.answer("لغو شد." if had_pending else "چیزی برای لغو کردن نبود.")


@dp.message(Command("broadcast"))
async def broadcast_handler(message: types.Message):
    """پیام همگانی به کاربرها - فقط برای ادمین"""
    if not await _admin_private_only(message):
        return
    _pending_broadcast.set(message.from_user.id, message.chat.id, {"stage": "await_text"})
    await message.answer(
        "📢 متن پیام همگانی رو بفرست (می‌تونی از فرمت‌بندی تلگرام هم استفاده کنی - "
        "بولد، لینک و غیره).\n\nبرای انصراف: /cancel"
    )


@dp.message(Command("topsites"))
async def topsites_handler(message: types.Message):
    """پنل آماری پیشرفته‌تر - پرکاربردترین سایت‌ها (همه‌ی زمان‌ها) + دامنه‌هایی
    که detected_site براشون unknown شده (برای فهمیدن چی باید به LinkDetector
    اضافه بشه تا کمتر بگه unknown) - فقط برای ادمین"""
    if not await _admin_private_only(message):
        return

    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    async with async_session_maker() as session:
        sites = await DownloadJobCRUD.get_site_breakdown(session, limit=15)
        unknown_domains = await DownloadJobCRUD.get_top_unknown_domains(session, limit=10)

    text = "<b>📊 پرکاربردترین سایت‌ها (کل تاریخچه)</b>\n\n"
    if sites:
        for site_name, count in sites:
            text += f"• <code>{html.escape(site_name)}</code> — {count}\n"
    else:
        text += "هنوز دانلودی ثبت نشده.\n"

    text += "\n<b>❓ دامنه‌هایی که «unknown» تشخیص داده شدن</b>\n"
    text += "(اگه یه دامنه تکراری زیاد اومده، احتمالاً وقتشه پشتیبانیش به LinkDetector اضافه بشه)\n\n"
    if unknown_domains:
        for domain, count in unknown_domains:
            text += f"• <code>{html.escape(domain or '-')}</code> — {count} بار\n"
    else:
        text += "چیزی ثبت نشده 🎉 (یا این‌که آپدیت raw_domain هنوز اجرا نشده)\n"

    await message.answer(text)


@dp.message(Command("userinfo"))
async def userinfo_handler(message: types.Message):
    """اطلاعات و breakdown سایت‌های یه کاربر خاص - فقط برای ادمین.
    استفاده: یا ریپلای روی پیامِ فوروارد شده‌ی همون کاربر (مثل بخش پشتیبانی)،
    یا /userinfo <telegram_id>"""
    if not await _admin_private_only(message):
        return

    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    target_id = None
    args = message.text.split(maxsplit=1)
    if len(args) > 1 and args[1].strip().lstrip("-").isdigit():
        target_id = int(args[1].strip())
    elif message.reply_to_message and message.reply_to_message.forward_from:
        target_id = message.reply_to_message.forward_from.id

    if not target_id:
        await message.answer(
            "یه آیدی عددی بده: <code>/userinfo 123456789</code>\n"
            "یا روی پیامِ فوروارد شده‌ی یه کاربر (مثلاً از بخش پشتیبانی) ریپلای کن."
        )
        return

    async with async_session_maker() as session:
        user = await UserCRUD.get_by_id(session, target_id)
        if not user:
            await message.answer("این کاربر تو دیتابیس پیدا نشد (شاید هنوز هیچ دانلودی نزده).")
            return
        summary = await DownloadJobCRUD.get_user_summary(session, user.id)
        site_breakdown = await DownloadJobCRUD.get_user_site_breakdown(session, user.id, limit=15)

    text = (
        f"<b>👤 اطلاعات کاربر</b>\n\n"
        f"آیدی: <code>{target_id}</code>\n"
        f"یوزرنیم: @{user.username if user.username else '-'}\n"
        f"اسم: {html.escape(user.full_name or '-')}\n\n"
        f"🚫 بن: {'بله' if user.is_banned else 'خیر'} · ⭐️ پرمیوم: {'بله' if user.is_premium else 'خیر'}\n\n"
        f"📥 کل دانلودها: {summary['total']}\n"
        f"✅ موفق: {summary['success']}\n"
        f"📅 امروز: {summary['today']}\n\n"
        f"<b>🌐 سایت‌هایی که استفاده کرده:</b>\n"
    )
    if site_breakdown:
        for site_name, count in site_breakdown:
            text += f"• <code>{html.escape(site_name)}</code> — {count}\n"
    else:
        text += "هنوز چیزی دانلود نکرده.\n"

    await message.answer(text, reply_markup=_user_admin_keyboard(target_id, user))


def _resolve_target_user_id(message: types.Message) -> tuple[Optional[int], Optional[str]]:
    """استخراج کاربرِ هدف از آرگومان دستور یا ریپلای روی پیام فورواردشده -
    مشترک بین /userinfo و /ban /unban. (target_id, باقی‌مانده‌ی آرگومان‌ها)"""
    parts = message.text.split(maxsplit=2)
    if len(parts) >= 2 and parts[1].strip().lstrip("-").isdigit():
        return int(parts[1].strip()), (parts[2].strip() if len(parts) >= 3 else None)
    if message.reply_to_message and message.reply_to_message.forward_from:
        return message.reply_to_message.forward_from.id, (
            parts[1].strip() if len(parts) >= 2 else None
        )
    return None, None


@dp.message(Command("ban"))
async def ban_handler(message: types.Message):
    """بن کاربر - فقط ادمین. /ban <telegram_id> [دلیل] یا ریپلای روی فورواردشده"""
    if not await _admin_private_only(message):
        return

    target_id, reason = _resolve_target_user_id(message)
    if not target_id:
        await message.answer(
            "استفاده: <code>/ban 123456789 دلیل اختیاری</code>\n"
            "یا ریپلای روی پیامِ فوروارد شده‌ی کاربر."
        )
        return
    if target_id < 0:
        await message.answer(
            "این یه شناسه‌ی گروهه — بن مال کاربره. برای محدودکردن گروه‌ها از "
            "<code>ALLOWED_GROUP_IDS</code> تو .env استفاده کن."
        )
        return
    if target_id in settings.ADMIN_IDS or target_id == message.from_user.id:
        await message.answer("⛔️ ادمین‌ها (و خودت) قابل بن شدن نیستن.")
        return

    from db.session import async_session_maker
    async with async_session_maker() as session:
        user = await UserCRUD.get_by_id(session, target_id)
        if not user:
            await message.answer("این کاربر تو دیتابیس پیدا نشد (هنوز با بات تعامل نکرده).")
            return
        await UserCRUD.ban(session, target_id, reason)
    await message.answer(
        f"🚫 کاربر <code>{target_id}</code> بن شد."
        + (f"\nدلیل: {html.escape(reason)}" if reason else "")
    )


@dp.message(Command("unban"))
async def unban_handler(message: types.Message):
    """رفع بن - فقط ادمین"""
    if not await _admin_private_only(message):
        return

    target_id, _rest = _resolve_target_user_id(message)
    if not target_id:
        await message.answer(
            "استفاده: <code>/unban 123456789</code>\nیا ریپلای روی پیامِ فوروارد شده‌ی کاربر."
        )
        return

    from db.session import async_session_maker
    async with async_session_maker() as session:
        user = await UserCRUD.get_by_id(session, target_id)
        if not user:
            await message.answer("این کاربر تو دیتابیس پیدا نشد.")
            return
        await UserCRUD.unban(session, target_id)
    await message.answer(f"✅ بن کاربر <code>{target_id}</code> برداشته شد.")


# ============================================================
# 🛠 پنل ادمین یکپارچه (/admin) - پورت‌شده از media-downloader
# ============================================================

# ادمین‌هایی که منتظریم فایل cookies.txt بفرستن: telegram_id -> مسیر مقصد
_pending_cookies = _PendingMap()
# ادمین‌هایی که منتظریم یوزر/پسورد اینستاگرام بفرستن تا کوکی تازه ساخته بشه
_pending_ig_login = _PendingMap()
# ادمین‌هایی که منتظریم عدد سقف روزانه رو بفرستن
_pending_limit = _PendingMap()

_SUPPORT_PAGE_SIZE = 10


def _cookie_targets() -> list[tuple[str, str, str]]:
    """(کد، برچسب، مسیر) مقصدهای قابل‌انتخاب برای آپلود کوکی"""
    targets = [("generic", "🌐 عمومی (همه‌ی سایت‌ها)", settings.COOKIES_FILE)]
    if settings.INSTAGRAM_COOKIE_FILE:
        targets.append(("instagram", "📸 اینستاگرام (اکانت ۱)", settings.INSTAGRAM_COOKIE_FILE))
        from utils.ig_pool import secondary_path
        targets.append(("instagram2", "📸 اینستاگرام (اکانت ۲)", secondary_path(settings.INSTAGRAM_COOKIE_FILE)))
    if settings.YOUTUBE_COOKIE_FILE:
        targets.append(("youtube", "▶️ یوتیوب", settings.YOUTUBE_COOKIE_FILE))
    return [t for t in targets if t[2]]


async def _admin_panel_content() -> tuple[str, InlineKeyboardMarkup]:
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD, SupportMessageCRUD

    async with async_session_maker() as session:
        maintenance = await BotConfigCRUD.get_bool(session, MAINTENANCE_KEY, False)
        adult_on = await BotConfigCRUD.get_bool(session, ADULT_ENABLED_KEY, False)
        fj_on = await BotConfigCRUD.get_bool(session, FORCE_JOIN_ENABLED_KEY, True)
        daily_limit = await get_daily_limit(session)
        unseen = await SupportMessageCRUD.count_unseen(session)

    limit_label = "نامحدود" if daily_limit <= 0 else str(daily_limit)
    rows = [
        [InlineKeyboardButton(
            text=f"🔧 حالت تعمیر: {'روشن' if maintenance else 'خاموش'}",
            callback_data="adm:maint", style="danger" if maintenance else "success",
        )],
        [
            InlineKeyboardButton(
                text=f"📢 عضویت اجباری ({'روشن' if fj_on else 'خاموش'})",
                callback_data="adm:fj", style="primary",
            ),
            InlineKeyboardButton(text=f"🔢 سقف روزانه: {limit_label}", callback_data="adm:limit", style="primary"),
        ],
        [
            InlineKeyboardButton(text="🍪 آپلود کوکی", callback_data="adm:cookies", style="primary"),
            InlineKeyboardButton(text="🔐 تازه کردن کوکی اینستاگرام", callback_data="adm:iglogin", style="primary"),
            InlineKeyboardButton(
                text=f"📮 پشتیبانی ({unseen} جدید)", callback_data="adm:support",
                style="success" if unseen else "primary",
            ),
        ],
        [InlineKeyboardButton(
            text=f"🔞 بخش ۱۸+: {'روشن' if adult_on else 'خاموش'}",
            callback_data="adm:adult", style="danger" if adult_on else "success",
        )],
    ]
    text = (
        "<b>🛠 پنل ادمین</b>\n\n"
        f"🔧 حالت تعمیر: <b>{'روشن' if maintenance else 'خاموش'}</b>\n"
        f"🔢 سقف دانلود روزانه: <b>{limit_label}</b> (پرمیوم‌ها و ادمین‌ها بی‌سقف)\n"
        f"📮 پیام پشتیبانیِ دیده‌نشده: <b>{unseen}</b>\n\n"
        "<b>دستورهای کاربر:</b>\n"
        "<code>/ban ID</code> · <code>/unban ID</code> · <code>/premium ID</code> · "
        "<code>/unpremium ID</code> · <code>/userinfo ID</code>"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_admin_panel(target: types.Message, edit: bool = False):
    text, keyboard = await _admin_panel_content()
    if edit:
        try:
            await target.edit_text(text, reply_markup=keyboard)
            return
        except Exception:
            pass
    await target.answer(text, reply_markup=keyboard)


@dp.message(Command("admin"))
async def admin_panel_handler(message: types.Message):
    if not await _admin_private_only(message):
        return
    await _show_admin_panel(message)


async def _toggle_config_bool(key: str, default: bool, admin_id: int) -> bool:
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    async with async_session_maker() as session:
        current = await BotConfigCRUD.get_bool(session, key, default)
        new_value = not current
        await BotConfigCRUD.set(session, key, "true" if new_value else "false", updated_by=admin_id)
    return new_value


@dp.message(Command("maintenance"))
async def maintenance_handler(message: types.Message):
    if not await _admin_private_only(message):
        return
    on = await _toggle_config_bool(MAINTENANCE_KEY, False, message.from_user.id)
    _maintenance_cache["at"] = 0.0
    await message.answer(
        "🔧 حالت تعمیر <b>روشن</b> شد - فقط ادمین‌ها می‌تونن از بات استفاده کنن." if on
        else "✅ حالت تعمیر <b>خاموش</b> شد - بات برای همه بازه."
    )


@dp.message(Command("adult"))
async def adult_toggle_handler(message: types.Message):
    if not await _admin_private_only(message):
        return
    on = await _toggle_config_bool(ADULT_ENABLED_KEY, False, message.from_user.id)
    await message.answer("🔞 بخش ۱۸+ <b>روشن</b> شد (فقط پیوی، با تأیید سن)." if on else "🔞 بخش ۱۸+ <b>خاموش</b> شد.")


@dp.message(Command("setlimit"))
async def setlimit_handler(message: types.Message):
    if not await _admin_private_only(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    value = parse_limit(parts[1]) if len(parts) > 1 else None
    if value is None:
        await message.answer("فرمت درست: <code>/setlimit 30</code> (۰ = بی‌سقف)")
        return
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD
    async with async_session_maker() as session:
        await BotConfigCRUD.set(session, DAILY_LIMIT_KEY, str(value), updated_by=message.from_user.id)
    await message.answer(f"✅ سقف دانلود روزانه شد <b>{value if value else 'نامحدود'}</b>.")


async def _set_premium_cmd(message: types.Message, value: bool):
    if not await _admin_private_only(message):
        return
    target_id, _rest = _resolve_target_user_id(message)
    cmd = "premium" if value else "unpremium"
    if not target_id or target_id < 0:
        await message.answer(f"استفاده: <code>/{cmd} 123456789</code>\nیا ریپلای روی پیامِ فوروارد شده‌ی کاربر.")
        return
    from db.session import async_session_maker
    async with async_session_maker() as session:
        ok = await UserCRUD.set_premium(session, target_id, value)
    if not ok:
        await message.answer("این کاربر تو دیتابیس پیدا نشد (هنوز با بات تعامل نکرده).")
        return
    await message.answer(
        f"⭐️ کاربر <code>{target_id}</code> پرمیوم شد (بدون سقف روزانه)." if value
        else f"✅ پرمیوم کاربر <code>{target_id}</code> برداشته شد."
    )


@dp.message(Command("premium"))
async def premium_handler(message: types.Message):
    await _set_premium_cmd(message, True)


@dp.message(Command("unpremium"))
async def unpremium_handler(message: types.Message):
    await _set_premium_cmd(message, False)


def _user_admin_keyboard(target_id: int, user) -> InlineKeyboardMarkup:
    banned = bool(getattr(user, "is_banned", False))
    premium = bool(getattr(user, "is_premium", False))
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ رفع بن" if banned else "⛔️ بن",
            callback_data=f"adm_u:{'unban' if banned else 'ban'}:{target_id}",
            style="success" if banned else "danger",
        ),
        InlineKeyboardButton(
            text="➖ برداشتن پرمیوم" if premium else "⭐️ پرمیوم",
            callback_data=f"adm_u:{'unprem' if premium else 'prem'}:{target_id}",
            style="danger" if premium else "success",
        ),
    ]])


@dp.callback_query(F.data.startswith("adm_u:"))
async def admin_user_action_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    try:
        _, action, raw_id = callback.data.split(":", 2)
        target_id = int(raw_id)
    except ValueError:
        await callback.answer()
        return
    if action == "ban" and (target_id in settings.ADMIN_IDS or target_id == callback.from_user.id):
        await callback.answer("⛔️ ادمین‌ها قابل بن شدن نیستن.", show_alert=True)
        return
    from db.session import async_session_maker
    async with async_session_maker() as session:
        user = await UserCRUD.get_by_id(session, target_id)
        if not user:
            await callback.answer("کاربر پیدا نشد.", show_alert=True)
            return
        if action == "ban":
            await UserCRUD.ban(session, target_id, "از پنل ادمین")
        elif action == "unban":
            await UserCRUD.unban(session, target_id)
        elif action in ("prem", "unprem"):
            await UserCRUD.set_premium(session, target_id, action == "prem")
        else:
            await callback.answer()
            return
        user = await UserCRUD.get_by_id(session, target_id)
    labels = {"ban": "بن شد", "unban": "رفع بن شد", "prem": "پرمیوم شد", "unprem": "پرمیوم برداشته شد"}
    await callback.answer(f"✅ {labels[action]}")
    try:
        await callback.message.edit_reply_markup(reply_markup=_user_admin_keyboard(target_id, user))
    except Exception:
        pass


async def _support_inbox_content() -> tuple[str, InlineKeyboardMarkup, list[int]]:
    """متن/کیبورد صندوق پشتیبانی + آی‌دی پیام‌های نشون‌داده‌شده.

    ⚠️ این‌جا mark_seen نمی‌کنیم: قبلاً پیام‌ها قبل از ارسال به ادمین
    «دیده‌شده» می‌شدن و اگه ارسال (answer/edit) شکست می‌خورد، پیام از
    صندوق دیده‌نشده‌ها غیب می‌شد بدون این‌که کسی دیده باشدش. caller فقط
    بعد از تحویل موفق _mark_support_seen رو صدا می‌زنه."""
    from db.session import async_session_maker
    from db.crud import SupportMessageCRUD

    async with async_session_maker() as session:
        items = await SupportMessageCRUD.list_unseen(session, limit=_SUPPORT_PAGE_SIZE)
        remaining = max(0, await SupportMessageCRUD.count_unseen(session) - len(items))

    rows = []
    if not items:
        text = "📮 <b>پیام پشتیبانیِ دیده‌نشده‌ای نیست.</b>"
    else:
        parts = [f"📮 <b>پیام‌های پشتیبانی</b> ({len(items)} مورد)\n"]
        for m in items:
            who = html.escape(m.full_name or "کاربر")
            uname = f" @{html.escape(m.username)}" if m.username else ""
            when = m.created_at.strftime("%Y-%m-%d %H:%M") if m.created_at else "-"
            body = html.escape((m.text or "")[:500])
            parts.append(f"👤 {who}{uname} · <code>{m.user_telegram_id}</code> · {when} UTC\n{body}")
        text = "\n\n".join(parts)
        if len(text) > 3900:
            text = truncate_html(text, 3900)
        text += "\n\n<i>برای جواب: /userinfo ID یا ریپلای روی پیامِ فورواردشده‌ی همون کاربر.</i>"
    if remaining:
        rows.append([InlineKeyboardButton(
            text=f"➡️ {remaining} پیام دیگه", callback_data="adm:support", style="primary",
        )])
    rows.append([InlineKeyboardButton(text="⬅️ پنل ادمین", callback_data="adm:home", style="primary")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows), [m.id for m in items]


async def _mark_support_seen(ids: list[int]) -> None:
    if not ids:
        return
    from db.session import async_session_maker
    from db.crud import SupportMessageCRUD

    async with async_session_maker() as session:
        await SupportMessageCRUD.mark_seen(session, ids)


@dp.message(Command("support"))
async def support_inbox_handler(message: types.Message):
    if not await _admin_private_only(message):
        return
    text, keyboard, shown_ids = await _support_inbox_content()
    await message.answer(text, reply_markup=keyboard)
    # فقط بعد از تحویل موفق به ادمین دیده‌شده حساب می‌شن
    await _mark_support_seen(shown_ids)


@dp.callback_query(F.data.startswith("adm:"))
async def admin_panel_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    action = callback.data.split(":", 1)[1]
    uid = callback.from_user.id

    if action == "home":
        await callback.answer()
        await _show_admin_panel(callback.message, edit=True)
    elif action == "maint":
        on = await _toggle_config_bool(MAINTENANCE_KEY, False, uid)
        _maintenance_cache["at"] = 0.0
        await callback.answer("🔧 حالت تعمیر " + ("روشن شد" if on else "خاموش شد"))
        await _show_admin_panel(callback.message, edit=True)
    elif action == "adult":
        on = await _toggle_config_bool(ADULT_ENABLED_KEY, False, uid)
        await callback.answer("🔞 بخش ۱۸+ " + ("روشن شد" if on else "خاموش شد"))
        await _show_admin_panel(callback.message, edit=True)
    elif action == "fj":
        await callback.answer()
        text, keyboard = await _forcejoin_panel_content()
        await callback.message.answer(text, reply_markup=keyboard)
    elif action == "limit":
        await callback.answer()
        _pending_limit.set(uid, callback.message.chat.id)
        await callback.message.answer(
            "🔢 سقف دانلود روزانه‌ی هر کاربر رو بفرست (عدد؛ ۰ = بی‌سقف).\n"
            "کاربرهای پرمیوم و ادمین‌ها سقف ندارن.\n\nبرای لغو: /cancel"
        )
    elif action == "support":
        await callback.answer()
        text, keyboard, shown_ids = await _support_inbox_content()
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except Exception:
            await callback.message.answer(text, reply_markup=keyboard)
        # edit یا answer هرکدوم که موفق شد یعنی تحویل شده؛ اگه هر دو شکست
        # بخورن استثنا بالا می‌ره و پیام‌ها دیده‌نشده می‌مونن
        await _mark_support_seen(shown_ids)
    elif action == "cookies":
        await callback.answer()
        targets = _cookie_targets()
        rows = [
            [InlineKeyboardButton(
                text=f"{label} {'✅' if os.path.isfile(path) else '⛔️'}",
                callback_data=f"ck:{code}", style="primary",
            )]
            for code, label, path in targets
        ]
        await callback.message.answer(
            "🍪 <b>آپلود کوکی</b>\n\nفایل کوکی کدوم بخش رو عوض کنم؟\n"
            "(✅ یعنی الان فایل داره، ⛔️ یعنی خالیه)",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    elif action == "iglogin":
        await callback.answer()
        targets = [t for t in _cookie_targets() if t[0] in ("instagram", "instagram2")]
        if not targets:
            await callback.message.answer("⛔️ مسیر کوکی اینستاگرام تنظیم نشده.")
            return
        rows = [
            [InlineKeyboardButton(
                text=f"{label} {'✅' if os.path.isfile(path) else '⛔️'}",
                callback_data=f"igl:{code}", style="primary",
            )]
            for code, label, path in targets
        ]
        await callback.message.answer(
            "🔐 <b>تازه کردن کوکی اینستاگرام</b>\n\nکوکی کدوم اکانت رو با لاگین روی سرور تازه کنم؟",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
    else:
        await callback.answer()


@dp.callback_query(F.data.startswith("ck:"))
async def cookie_target_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    code = callback.data.split(":", 1)[1]
    target = next((t for t in _cookie_targets() if t[0] == code), None)
    if not target:
        await callback.answer("این مقصد تنظیم نشده.", show_alert=True)
        return
    await callback.answer()
    _pending_cookies.set(callback.from_user.id, callback.message.chat.id, target[2])
    await callback.message.answer(
        f"🍪 حالا فایل <code>cookies.txt</code> (فرمت Netscape) رو به‌صورت <b>فایل</b> بفرست - "
        f"برای {target[1]}.\n"
        "از افزونه‌ی «Get cookies.txt LOCALLY» تو مرورگرِ لاگین‌شده بگیرش.\n\nبرای لغو: /cancel"
    )


@dp.message(F.document)
async def cookie_upload_handler(message: types.Message):
    """فقط وقتی ادمین منتظرِ آپلود کوکیه؛ وگرنه آپدیت به هندلر بعدی (لینک مستقیم) می‌ره."""
    uid = message.from_user.id if message.from_user else None
    if uid is None or not _pending_cookies.has(uid, message.chat.id) or not _is_admin(uid):
        raise SkipHandler()
    from io import BytesIO
    from utils.cookies_file import MAX_COOKIE_FILE_BYTES, save_cookies_atomic, validate_netscape_cookies

    target_path = _pending_cookies.get(uid, message.chat.id)
    doc = message.document
    if doc.file_size and doc.file_size > MAX_COOKIE_FILE_BYTES:
        await message.answer("😕 فایل خیلی بزرگه - cookies.txt واقعی چند ده کیلوبایته. یه فایل دیگه بفرست یا /cancel.")
        return
    try:
        buf = BytesIO()
        await bot.download(doc, destination=buf)
        data = buf.getvalue()
    except Exception as e:
        logger.warning(f"دریافت فایل کوکی ناموفق بود: {e}")
        await message.answer("😕 نتونستم فایل رو از تلگرام بگیرم. دوباره بفرست یا /cancel.")
        return

    check = validate_netscape_cookies(data)
    if not check.ok:
        await message.answer(f"❌ این فایل کوکی معتبر نیست: {html.escape(check.error)}\nدوباره بفرست یا /cancel.")
        return
    try:
        save_cookies_atomic(data, target_path)
    except Exception as e:
        logger.error(f"ذخیره‌ی فایل کوکی ناموفق بود: {e}")
        _pending_cookies.pop(uid, None)
        await message.answer("😕 ذخیره‌ی فایل روی سرور ناموفق بود (دسترسی پوشه رو چک کن).")
        return
    _pending_cookies.pop(uid, None)
    domains = ", ".join(html.escape(d) for d in check.domains[:8])
    more = "…" if len(check.domains) > 8 else ""
    await message.answer(
        f"✅ کوکی ذخیره شد: {check.count} کوکی برای {domains}{more}\n"
        "از دانلود بعدی خودکار استفاده می‌شه (نیازی به ری‌استارت نیست)."
    )


@dp.callback_query(F.data.startswith("igl:"))
async def ig_login_target_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    code = callback.data.split(":", 1)[1]
    target = next((t for t in _cookie_targets() if t[0] == code), None)
    if not target:
        await callback.answer("این مقصد تنظیم نشده.", show_alert=True)
        return
    await callback.answer()
    _pending_ig_login.set(callback.from_user.id, callback.message.chat.id, target[2])
    await callback.message.answer(
        f"🔐 برای {target[1]}، یوزرنیم و پسورد اینستاگرام رو تو <b>یه پیام</b> بفرست:\n"
        "<code>username password</code>\n\n"
        "پیامت بلافاصله پاک می‌شه، پسورد هیچ‌جا ذخیره یا لاگ نمی‌شه و فقط همون لحظه "
        "برای لاگین روی سرور و ساخت کوکی تازه استفاده می‌شه.\n\nبرای لغو: /cancel"
    )


@dp.message(F.text)
async def ig_login_credentials_handler(message: types.Message):
    """فقط وقتی ادمین منتظرِ تازه کردن کوکی اینستاگرامه؛ وگرنه SkipHandler."""
    uid = message.from_user.id if message.from_user else None
    if uid is None or not _pending_ig_login.has(uid, message.chat.id) or not _is_admin(uid):
        raise SkipHandler()
    if message.chat.type != "private":
        raise SkipHandler()
    target_path = _pending_ig_login.pop(uid, message.chat.id)
    text = (message.text or "").strip()
    # پیام حاوی پسورد رو قبل از هر کاری پاک کن
    try:
        await message.delete()
    except Exception:
        pass
    parts = text.split(None, 1)
    if len(parts) != 2 or not parts[1].strip():
        await message.answer(
            "😕 فرمت درست نیست. دوباره از پنل ادمین شروع کن و این‌جوری بفرست:\n"
            "<code>username password</code>"
        )
        return
    username = parts[0].lstrip("@").strip()
    password = parts[1].strip()
    status = await message.answer(f"🔐 در حال لاگین اینستاگرام با <code>{html.escape(username)}</code> روی سرور…")
    from utils.ig_login import login_and_save
    try:
        ok, msg = await login_and_save(username, password, target_path)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}"
    finally:
        password = ""
    if ok:
        await status.edit_text(
            f"✅ کوکی تازه اینستاگرام برای <code>{html.escape(username)}</code> ثبت شد ({html.escape(msg)}).\n"
            "از دانلود بعدی خودکار استفاده می‌شه (نیازی به ری‌استارت نیست)."
        )
    else:
        await status.edit_text(
            f"❌ لاگین اینستاگرام برای <code>{html.escape(username)}</code> ناموفق بود: {html.escape(msg)}\n"
            "کوکی قبلی دست نخورده مونده. اگه چالش/تأیید دو مرحله‌ای اومده، اول تو مرورگر "
            "خودت وارد اکانت شو و تأییدش کن، بعد دوباره تلاش کن."
        )


# ============================================================
# 🔞 بخش ۱۸+ - تأیید یک‌باره‌ی سن
# ============================================================

def _adult_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ تأیید می‌کنم بالای ۱۸ سال دارم", callback_data="adult_ok", style="danger")],
        [InlineKeyboardButton(text="❌ انصراف", callback_data="adult_no", style="primary")],
    ])


ADULT_CONFIRM_TEXT = (
    "🔞 <b>این لینک از یه سایت بزرگسال (۱۸+) هست.</b>\n\n"
    "برای استفاده از این بخش باید یک بار تأیید کنی که بالای ۱۸ سال سن داری.\n"
    "این بخش فقط تو چت خصوصی با بات کار می‌کنه.\n\n"
    f"<i>سایت‌های پشتیبانی‌شده: {' · '.join(ADULT_SITE_NAMES)}</i>"
)


@dp.callback_query(F.data.in_({"adult_ok", "adult_no"}))
async def adult_confirm_callback(callback: CallbackQuery):
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    if callback.data == "adult_no":
        await callback.answer("لغو شد.")
        try:
            await callback.message.edit_text("لغو شد.")
        except Exception:
            pass
        return
    from db.session import async_session_maker
    async with async_session_maker() as session:
        await UserCRUD.get_or_create(
            session, telegram_id=callback.from_user.id,
            username=callback.from_user.username,
            full_name=callback.from_user.first_name or "کاربر",
        )
        await UserCRUD.set_adult_confirmed(session, callback.from_user.id, True)
    await callback.answer("✅ تأیید شد")
    try:
        await callback.message.edit_text("✅ تأیید شد. حالا لینک رو <b>دوباره بفرست</b> تا دانلودش کنم.")
    except Exception:
        pass


# ============================================================
# 🎬 کارت اطلاعات قبل از دانلود
# ============================================================

def _card_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎬 دانلود ویدیو", callback_data=f"card_v:{job_id}", style="success")],
        [InlineKeyboardButton(text="🎵 فقط آهنگ", callback_data=f"quality:{job_id}:mp3v", style="primary")],
        [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
    ])


@dp.callback_query(F.data.startswith("card_v:"))
async def card_video_callback(callback: CallbackQuery):
    """«🎬 دانلود ویدیو» روی کارت → همون منوی کیفیتِ قبلی (کش/گروه/لینک مستقیم دست‌نخورده)"""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    try:
        job_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer()
        return
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
        if job.status != DownloadStatus.PENDING:
            await callback.answer("این درخواست قبلاً پردازش شده.", show_alert=True)
            return
    if not await _assert_callback_can_download(callback, job):
        return
    await callback.answer()
    base = callback.message.html_text if callback.message and callback.message.text else ""
    try:
        await callback.message.edit_text(
            (base + "\n\n" if base else "") + "<b>🎚 کیفیت مورد نظرت رو انتخاب کن:</b>",
            reply_markup=_quality_keyboard(job_id),
        )
    except Exception as e:
        logger.warning(f"نمایش منوی کیفیت برای job {job_id} ناموفق بود: {e}")
        await callback.message.edit_reply_markup(reply_markup=_quality_keyboard(job_id))


@dp.message(Command("history"))
async def history_handler(message: types.Message):
    """تاریخچه‌ی دانلودهای خود کاربر (۱۰ مورد آخر) - فقط پیوی"""
    if message.chat.type != "private":
        await message.answer("📋 تاریخچه رو تو چت خصوصیِ بات ببین.")
        return

    from datetime import timezone as dt_timezone
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD
    from db.models import DownloadStatus

    async with async_session_maker() as session:
        user = await UserCRUD.get_or_create(
            session,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            full_name=message.from_user.first_name or "کاربر",
        )
        jobs = await DownloadJobCRUD.get_user_history(session, user.id, limit=10)
        tz_name = user.timezone

    if not jobs:
        await message.answer("هنوز دانلودی ثبت نکردی. یه لینک بفرست! 🎬")
        return

    status_icons = {
        DownloadStatus.DONE: "✅",
        DownloadStatus.FAILED: "❌",
        DownloadStatus.CANCELLED: "🚫",
    }
    lines = ["<b>📋 آخرین دانلودهای تو</b>\n"]
    for job in jobs:
        icon = status_icons.get(job.status, "⏳")
        title = html.escape((job.title or job.detected_site or "-")[:60])
        when = ""
        if job.created_at:
            dt = job.created_at
            if tz_name:
                try:
                    from zoneinfo import ZoneInfo
                    dt = dt.replace(tzinfo=dt_timezone.utc).astimezone(ZoneInfo(tz_name))
                except Exception:
                    pass  # اسم timezone نامعتبر یا tzdata نبود - همون UTC
            when = dt.strftime("%Y-%m-%d %H:%M")
        size = f" • {job.file_size_mb:.0f}MB" if job.file_size_mb else ""
        lines.append(f"{icon} <b>{title}</b>\n      <i>{when}{size}</i>")
    await message.answer("\n".join(lines))


@dp.message(Command("toggle"))
async def toggle_handler(message: types.Message):
    """روشن/خاموش کردن کل بات - فقط برای ادمین"""
    if not await _admin_private_only(message):
        return

    from db.session import async_session_maker
    from db.crud import BotConfigCRUD

    async with async_session_maker() as session:
        enabled = await BotConfigCRUD.get_bool(session, "bot_enabled", True)
        new_value = not enabled
        await BotConfigCRUD.set(session, "bot_enabled", "true" if new_value else "false")

    await message.answer(
        "🟢 بات روشن شد، همه می‌تونن ازش استفاده کنن." if new_value
        else "🔴 بات خاموش شد، فعلاً هیچ‌کس (جز ادمین) نمی‌تونه استفاده کنه."
    )


@dp.message(Command("maxsize"))
async def maxsize_handler(message: types.Message):
    """تغییر سقف حجم فایل مجاز (مگابایت) - فقط برای ادمین"""
    if not await _admin_private_only(message):
        return

    from db.session import async_session_maker
    from db.crud import BotConfigCRUD

    parts = message.text.strip().split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("فرمت درست: <code>/maxsize 500</code> (عدد به مگابایت)")
        return

    new_size = int(parts[1])
    async with async_session_maker() as session:
        await BotConfigCRUD.set(session, "max_file_size_mb", str(new_size))

    await message.answer(f"✅ سقف حجم فایل روی {new_size} مگابایت تنظیم شد.")


@dp.message(Command("texts"))
async def texts_handler(message: types.Message):
    """لیست متن‌های قابل ویرایش - فقط برای ادمین"""
    if not await _admin_private_only(message):
        return

    rows = [
        [InlineKeyboardButton(text=info["label"], callback_data=f"edittext:{key}", style="primary")]
        for key, info in EDITABLE_TEXTS.items()
    ]
    await message.answer(
        "<b>✏️ ویرایش متن‌های بات</b>\n\n"
        "روی هر کدوم بزن تا متنش رو عوض کنی.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@dp.callback_query(F.data.startswith("edittext:"))
async def edittext_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return

    key = callback.data.split(":", 1)[1]
    info = EDITABLE_TEXTS.get(key)
    if not info:
        await callback.answer("پیدا نشد.", show_alert=True)
        return

    from db.session import async_session_maker
    async with async_session_maker() as session:
        current = await get_text(session, key)

    _pending_text_edit.set(callback.from_user.id, callback.message.chat.id, key)
    await callback.answer()

    hint = f"\n\n💡 {info['hint']}" if info.get("hint") else ""
    await callback.message.answer(
        f"<b>{info['label']}</b>\n\n"
        f"متن فعلی:\n<code>{html.escape(current)}</code>{hint}\n\n"
        f"متن جدید رو همینجا بفرست.\n"
        f"برای لغو: /cancel\n"
        f"برای برگردوندن به پیش‌فرض: /reset"
    )


def _premium_emoji_panel_content(active: bool, registered: dict, total: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    status_line = "✅ روشن (فقط آیکن پریمیوم نشون داده می‌شه)" if active else "❌ خاموش (فقط ایموجی یونیکد معمولی)"
    lines = [
        "<b>🎨 ایموجی‌های پرمیوم</b>\n",
        f"وضعیت: {status_line}\n",
        "هر ایموجی که اینجا ثبت کنی، همه‌جای ربات (متن‌ها + دکمه‌ها) که همون "
        "کاراکتر توشه، خودکار پریمیوم می‌شه — نیازی به تغییر متن‌ها نیست.\n",
        "⚠️ فقط وقتی کار می‌کنه که خودِ اکانتی که ربات رو ساخته پریمیوم داشته باشه.\n",
        f"📦 نگاشت پیش‌فرض داخل کد (Vector Icons + Pencil Emoji + News Emoji + TG Mac Icons): {total} ایموجی. "
        "ثبت‌های دستی پایین روی پیش‌فرض‌ها override می‌شن.\n",
    ]
    rows = []
    if registered:
        for idx, (char, emoji_id) in enumerate(registered.items()):
            lines.append(f"{char}  →  ثبت‌شده (…{emoji_id[-6:]})")
            rows.append([InlineKeyboardButton(text=f"🗑 حذف {char}", callback_data=f"delemoji:{idx}", style="danger")])
    else:
        lines.append("هنوز هیچ ایموجی‌ای ثبت نشده.")
    toggle_label = "❌ خاموش کردن ایموجی پریمیوم" if active else "✅ روشن کردن ایموجی پریمیوم"
    rows.append([InlineKeyboardButton(text=toggle_label, callback_data="emoji_toggle", style="danger" if active else "success")])
    rows.append([InlineKeyboardButton(text="➕ افزودن ایموجی جدید", callback_data="emoji_add", style="success")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("emoji"))
async def emoji_panel_handler(message: types.Message):
    """پنل مدیریت ایموجی پرمیوم - فقط برای ادمین (نیاز به پرمیوم روی اکانت بات‌دار داره)"""
    if not await _admin_private_only(message):
        return
    active = await is_premium_active()
    registered = await get_registered_emojis()
    text, markup = _premium_emoji_panel_content(
        active, registered, await get_effective_emoji_count())
    await message.answer(text, reply_markup=markup)


async def _render_premium_emoji_panel(callback: CallbackQuery) -> None:
    active = await is_premium_active()
    registered = await get_registered_emojis()
    text, markup = _premium_emoji_panel_content(
        active, registered, await get_effective_emoji_count())
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except Exception:
        await callback.message.answer(text, reply_markup=markup)


@dp.callback_query(F.data == "emoji_toggle")
async def emoji_toggle_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    new_val = not await is_premium_active()
    await set_premium_active(new_val)
    await callback.answer(
        "💎 ایموجی پریمیوم روشن شد." if new_val else "ایموجی پریمیوم خاموش شد.",
        show_alert=True,
    )
    await _render_premium_emoji_panel(callback)


@dp.callback_query(F.data == "emoji_add")
async def emoji_add_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    await callback.answer()
    _pending_emoji.set(callback.from_user.id, callback.message.chat.id, {"stage": "await_emoji"})
    await callback.message.answer(
        "همون ایموجی پرمیوم موردنظرت رو مستقیم همین‌جا بفرست "
        "(باید خودِ ایموجی پرمیوم باشه، نه یه ایموجی معمولی؛ می‌تونی چندتا رو "
        "پشت‌سرهم هم بفرستی، هرکدوم رو جدا ثبت می‌کنم).\n\n"
        "برای لغو: /cancel"
    )


@dp.callback_query(F.data.startswith("delemoji:"))
async def emoji_delete_callback(callback: CallbackQuery):
    if not await _admin_callback_private_only(callback):
        return
    try:
        idx = int(callback.data.split(":", 1)[1])
    except ValueError:
        await callback.answer("نامعتبر", show_alert=True)
        return
    items = list((await get_registered_emojis()).items())
    if not (0 <= idx < len(items)):
        await callback.answer("قبلاً حذف شده.", show_alert=True)
        await _render_premium_emoji_panel(callback)
        return
    char = items[idx][0]
    await unregister_emoji(char)
    await callback.answer(f"{char} پاک شد.", show_alert=True)
    await _render_premium_emoji_panel(callback)



async def _reserve_job(*, telegram_id: int, username, full_name, upload: bool = False, **job_kwargs):
    """رزرو اتمیک سهمیه: چک سقف روزانه + ساخت ردیف job زیر یه قفل.

    قبلاً چک سهمیه و ساخت job از هم جدا بودن (job بعد از استخراج metadata
    ساخته می‌شد): چند لینک همزمان همه از چک رد می‌شدن و سقف دور زده می‌شد؛
    ارسال از کش هم اصلاً job نمی‌ساخت و سهمیه نمی‌خورد. حالا ردیف job
    همون اول ساخته می‌شه (PENDING = رزروشده و شمرده‌شده)، metadata بعداً
    روش نوشته می‌شه و مسیر کش هم با DONE بستنش سهمیه می‌خوره.
    برمی‌گردونه: (job, None) یا (None, متن سقف)."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    async with _quota_lock:
        async with async_session_maker() as session:
            user = await UserCRUD.get_or_create(
                session, telegram_id=telegram_id, username=username,
                full_name=full_name or "کاربر",
            )
            if not _is_admin(telegram_id):
                today_count = await DownloadJobCRUD.count_today_by_user(
                    session, user.id, only_uploads=upload
                )
                if upload:
                    # سقف آپلود مستقیم جدا از سقف دانلوده و پرمیوم معاف نیست
                    # (رفتار قبلی)؛ فقط ادمین معافه
                    limit = settings.MAX_DAILY_DIRECT_UPLOADS
                    over = today_count >= limit
                else:
                    limit = await get_daily_limit(session)
                    over = is_over_daily_limit(
                        today_count, limit, is_premium=bool(user.is_premium)
                    )
                if over:
                    return None, await get_text(session, "text_daily_limit", limit=limit)
            job = await DownloadJobCRUD.create(session, user_id=user.id, **job_kwargs)
            return job, None


async def _fail_reserved_job(job_id: int) -> bool:
    """رزرو سهمیه رو پس می‌ده: job هنوز شروع‌نشده (PENDING/DETECTING) رو
    FAILED می‌کنه تا از شمارش روزانه حذف بشه (لینک خراب/مدیای پیدا‌نشده
    نباید سهمیه‌ی کاربر رو بخوره). False یعنی job قبلاً شروع/تموم شده و
    دست نخورده مونده."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    async with async_session_maker() as session:
        return await DownloadJobCRUD.claim_for_processing(
            session, job_id,
            from_statuses=(DownloadStatus.PENDING, DownloadStatus.DETECTING),
            to_status=DownloadStatus.FAILED,
        )


@dp.message(F.text)
async def handle_message(message: types.Message):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD, BotConfigCRUD
    from db.models import FileType

    # بات برای همه بازه، مگه این‌که ادمین با /toggle خاموش کرده باشه
    async with async_session_maker() as toggle_session:
        bot_enabled = await BotConfigCRUD.get_bool(toggle_session, "bot_enabled", True)
        # نگهبان دیسک (تسک check_disk_space در ورکر) موقع بحران فضای دیسک
        # این کلید رو critical می‌کنه - دانلود جدید یعنی چند گیگ فایل موقت
        # بیشتر روی دیسکی که از قبل پر است.
        disk_state = await BotConfigCRUD.get(toggle_session, "disk_space_state") or "ok"
        # بن: فیلد is_banned از قبل تو مدل بود ولی هیچ‌چک و هیچ دستوری بهش
        # وصل نبود - الان واقعاً enforce می‌شه
        banned_row = await UserCRUD.get_by_id(toggle_session, message.from_user.id)

    if banned_row and banned_row.is_banned and not _is_admin(message.from_user.id):
        await message.reply("⛔️ دسترسی‌ات به این بات محدود شده. اگه فکر می‌کنی اشتباهیه، از پشتیبانی پیگیری کن.")
        return

    # فیلتر گروه‌های مجاز: ALLOWED_GROUP_IDS خالی = همه‌ی گروه‌ها (رفتار قدیمی)؛
    # پر = فقط همون‌ها. بدون این، این تنظیم فقط یه رشته‌ی تزئینی تو .env بود.
    # (فقط مسیر دانلودِ لینک - دستورهای ادمین تو گروه‌ها دست‌نخورده می‌مونن)
    if (
        message.chat.type in ("group", "supergroup")
        and settings.ALLOWED_GROUP_IDS
        and message.chat.id not in settings.ALLOWED_GROUP_IDS
    ):
        return

    if not bot_enabled and not _is_admin(message.from_user.id):
        return

    if disk_state == "critical" and not _is_admin(message.from_user.id):
        await message.reply(
            "💾 فضای ذخیره‌سازی سرور تقریباً پر شده و دانلودهای جدید موقتاً بسته‌ست.\n"
            "لطفاً چند ساعت دیگه دوباره امتحان کن."
        )
        return

    text = message.text.strip()

    # اگه کاربر منتظر تایپ کردن شهر/timezone بود (از منوی تنظیمات)
    if _pending_timezone.has(message.from_user.id, message.chat.id):
        if await _handle_pending_settings_text(message):
            return

    # اگه ادمین از پنل «🔢 سقف روزانه» رو زده و منتظریم عدد رو بفرسته
    if _is_admin(message.from_user.id) and _pending_limit.has(message.from_user.id, message.chat.id):
        value = parse_limit(text)
        if value is None:
            await message.answer("یه عدد بین ۰ تا ۱۰۰۰۰ بفرست (۰ = بی‌سقف)، یا /cancel.")
            return
        _pending_limit.discard(message.from_user.id)
        from db.crud import BotConfigCRUD as _BCC
        async with async_session_maker() as session:
            await _BCC.set(session, DAILY_LIMIT_KEY, str(value), updated_by=message.from_user.id)
        await message.answer(f"✅ سقف دانلود روزانه شد <b>{value if value else 'نامحدود'}</b>.")
        return

    # اگه ادمین /broadcast زده و منتظریم متن پیام همگانی رو بفرسته
    if _is_admin(message.from_user.id) and _pending_broadcast.has(message.from_user.id, message.chat.id):
        pending_b = _pending_broadcast.get(message.from_user.id, message.chat.id)
        if pending_b.get("stage") == "await_text":
            _pending_broadcast.set(message.from_user.id, message.chat.id, {
                "stage": "confirm",
                "html_text": message.html_text or message.text,
            })
            preview_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📤 به همه بفرست", callback_data="bcast_send:all", style="primary")],
                [InlineKeyboardButton(text="📤 فقط فعال‌های ۷ روز اخیر", callback_data="bcast_send:active7", style="primary")],
                [InlineKeyboardButton(text="❌ لغو", callback_data="bcast_send:cancel", style="danger")],
            ])
            await message.answer(
                _broadcast_preview_text(message.html_text or html.escape(message.text)),
                reply_markup=preview_keyboard
            )
            return

    # اگه ادمین داره به یه پیام پشتیبانیِ فوروارد شده ریپلای می‌کنه
    if _is_admin(message.from_user.id) and message.reply_to_message:
        reply_key = (message.chat.id, message.reply_to_message.message_id)
        target_user_id = _support_replies.get(reply_key)
        if target_user_id:
            try:
                await bot.send_message(
                    target_user_id,
                    f"💬 <b>پاسخ پشتیبانی:</b>\n\n{html.escape(message.text)}",
                )
                await message.reply("✅ پاسخ برای کاربر ارسال شد.")
            except Exception as e:
                logger.warning(f"ارسال پاسخ پشتیبانی به کاربر {target_user_id} ناموفق بود: {e}")
                await message.reply("⚠️ ارسال پاسخ ناموفق بود (شاید کاربر بات رو بلاک کرده).")
            return

    # اگه ادمین در حال گرفتن (capture) یه ایموجی پرمیومه (از /emoji)
    if _is_admin(message.from_user.id) and _pending_emoji.has(message.from_user.id, message.chat.id):
        state = _pending_emoji.get(message.from_user.id, message.chat.id)

        if text == "/cancel":
            _pending_emoji.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        if state["stage"] == "await_emoji":
            pairs = _extract_custom_emoji_ids(message)
            if not pairs:
                await message.answer(
                    "تو این پیام هیچ ایموجی پرمیومی پیدا نکردم. یه پیام بفرست که واقعاً "
                    "توش یه ایموجی پرمیوم باشه (از پنل ایموجی خودِ تلگرام انتخابش کن)، یا /cancel برای پایان."
                )
                return
            saved = []
            for char, emoji_id in pairs:
                await register_emoji(char, emoji_id)
                saved.append(char)
            _pending_emoji.set(message.from_user.id, message.chat.id, state)
            await message.answer(
                f"✅ ثبت شد: {' '.join(saved)}\n"
                "می‌تونی ایموجی بعدی رو هم بفرستی، یا /cancel برای پایان."
            )
            return

    # اگه ادمین در حال معرفی یه کانال جدید برای عضویت اجباریه
    if _is_admin(message.from_user.id) and _pending_forcejoin.has(message.from_user.id, message.chat.id):
        if text == "/cancel":
            _pending_forcejoin.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        channel_id = None
        channel_title = None
        channel_username = None
        custom_invite_link = None

        origin = message.forward_origin
        if origin and getattr(origin, "type", None) == "channel":
            channel_id = origin.chat.id
            channel_title = origin.chat.title
            channel_username = origin.chat.username
        else:
            spec = parse_channel_spec(text)
            parsed = spec["id"] if spec else _parse_channel_input(text)
            if parsed:
                channel_id = parsed
                if spec and is_private_invite(spec.get("link")):
                    custom_invite_link = spec["link"]

        if channel_id is None:
            await message.answer(
                "این رو نفهمیدم. یه پیام از کانال فوروارد کن یا @username کانال رو بفرست.\n"
                "برای لغو: /cancel"
            )
            return

        # چک کنیم بات خودش تو اون کانال ادمینه، وگرنه چک عضویت کاربرا اصلاً کار نمی‌کنه
        try:
            bot_member = await bot.get_chat_member(channel_id, bot.id)
            if bot_member.status not in ("administrator", "creator"):
                raise RuntimeError("بات تو این کانال ادمین نیست")
            chat_info = await bot.get_chat(channel_id)
            channel_title = channel_title or chat_info.title
            channel_username = channel_username or chat_info.username
            channel_id = chat_info.id
        except Exception as e:
            _pending_forcejoin.discard(message.from_user.id)
            await message.answer(
                f"⚠️ نتونستم این کانال رو تایید کنم: {html.escape(str(e))}\n"
                "مطمئن شو بات رو ادمین کانال کردی، بعد دوباره از /forcejoin امتحان کن."
            )
            return

        link = custom_invite_link or (f"https://t.me/{channel_username}" if channel_username else None)
        if not link:
            try:
                invite = await bot.create_chat_invite_link(channel_id)
                link = invite.invite_link
            except Exception as e:
                logger.warning(f"ساخت لینک دعوت برای کانال {channel_id} ناموفق بود: {e}")

        async with async_session_maker() as session:
            channels = await _get_force_join_channels(session)
            channels.append({"id": str(channel_id), "title": channel_title or str(channel_id), "link": link})
            await _save_force_join_channels(session, channels)

        _pending_forcejoin.discard(message.from_user.id)
        await message.answer(f"✅ کانال «{channel_title or channel_id}» اضافه شد به لیست عضویت اجباری.")
        return

    # اگه ادمین در حال تنظیم «خودتخریب فایل»ه (دامنه یا زمان)
    if _is_admin(message.from_user.id) and _pending_selfdestruct.has(message.from_user.id, message.chat.id):
        stage = _pending_selfdestruct.get(message.from_user.id, message.chat.id)

        if text == "/cancel":
            _pending_selfdestruct.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        if stage == "await_domain":
            domain = text.strip().lower()
            domain = re.sub(r'^https?://', '', domain).split('/')[0]
            if domain.startswith("www."):
                domain = domain[4:]
            if not re.match(r'^[a-z0-9][a-z0-9\-\.]*\.[a-z]{2,}$', domain):
                await message.answer("این یه دامنه‌ی معتبر به نظر نمی‌رسه. دوباره امتحان کن یا /cancel.")
                return

            from db.crud import BotConfigCRUD
            async with async_session_maker() as session:
                domains = await _get_self_destruct_domains(session)
                if domain not in domains:
                    domains.append(domain)
                    await BotConfigCRUD.set(session, "self_destruct_domains", json.dumps(domains))
            _pending_selfdestruct.discard(message.from_user.id)
            await message.answer(f"✅ دامنه‌ی <code>{html.escape(domain)}</code> اضافه شد به لیست خودتخریب.")
            return

        elif stage == "await_seconds":
            if not text.strip().isdigit():
                await message.answer("فقط عدد بفرست (مثلاً 90). یا /cancel برای لغو.")
                return
            seconds = int(text.strip())
            if not (5 <= seconds <= 3600):
                await message.answer("عدد باید بین ۵ تا ۳۶۰۰ ثانیه (یک ساعت) باشه.")
                return

            from db.crud import BotConfigCRUD
            async with async_session_maker() as session:
                await BotConfigCRUD.set(session, "self_destruct_seconds", str(seconds))
            _pending_selfdestruct.discard(message.from_user.id)
            await message.answer(f"✅ زمان خودتخریب رو {seconds} ثانیه گذاشتم.")
            return

    # اگه منتظریم کاربر یه اسم دلخواه (فارسی/انگلیسی) برای لینک مستقیمِ یه فایلِ
    # مستقیماً آپلودشده (نه لینک) بفرسته
    if _pending_upload_direct_link_name.has(message.from_user.id, message.chat.id):
        pending = _pending_upload_direct_link_name.get(message.from_user.id, message.chat.id)

        if text == "/cancel":
            _pending_upload_direct_link_name.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        from utils.filename import sanitize_unicode_filename
        clean_name = sanitize_unicode_filename(text)
        if not clean_name:
            await message.answer(
                "این اسم قابل‌استفاده نیست (خالیه یا فقط کاراکترهای غیرمجاز مثل / \\ : * ? \" < > | داره). "
                "یه اسم دیگه بفرست، یا /cancel برای لغو."
            )
            return

        _pending_upload_direct_link_name.discard(message.from_user.id)
        await _start_upload_direct_link_job(pending, direct_link_filename=clean_name)
        return

    # اگه منتظریم کاربر یه اسم دلخواه (فارسی/انگلیسی) برای لینک دانلود مستقیم بفرسته
    if _pending_direct_link_name.has(message.from_user.id, message.chat.id):
        pending = _pending_direct_link_name.get(message.from_user.id, message.chat.id)

        if text == "/cancel":
            _pending_direct_link_name.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        from utils.filename import sanitize_unicode_filename
        clean_name = sanitize_unicode_filename(text)
        if not clean_name:
            await message.answer(
                "این اسم قابل‌استفاده نیست (خالیه یا فقط کاراکترهای غیرمجاز مثل / \\ : * ? \" < > | داره). "
                "یه اسم دیگه بفرست، یا /cancel برای لغو."
            )
            return

        _pending_direct_link_name.discard(message.from_user.id)
        await _start_download_job(
            pending["status_chat_id"], pending["status_message_id"],
            pending["job_id"], pending["code"],
            want_direct_link=pending.get("want_direct_link", True), direct_link_filename=clean_name
        )
        return

    # اگه کاربر روی دکمه‌ی «پشتیبانی» زده و منتظریم پیامش رو بفرسته
    if _pending_support.has(message.from_user.id, message.chat.id):
        if text == "/cancel":
            _pending_support.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        _pending_support.discard(message.from_user.id)

        # اول تو دیتابیس ثبت می‌شه تا ادمین از پنل (📮 پشتیبانی) دیده‌نشده‌ها رو
        # ببینه - حتی اگه فوروارد زنده به ادمین (پایین) شکست بخوره
        stored = False
        try:
            from db.crud import SupportMessageCRUD
            async with async_session_maker() as session:
                await SupportMessageCRUD.add(
                    session, message.from_user.id, message.text,
                    username=message.from_user.username, full_name=message.from_user.full_name,
                )
            stored = True
        except Exception as e:
            logger.warning(f"ذخیره‌ی پیام پشتیبانی ناموفق بود: {e}")

        if not settings.ADMIN_IDS:
            await message.answer(
                "✅ پیامت ثبت شد، به‌زودی بررسی می‌شه." if stored
                else "⚠️ فعلاً پشتیبانی در دسترس نیست، بعداً دوباره امتحان کن."
            )
            return

        sender_name = message.from_user.full_name or "کاربر"
        sender_username = f"@{message.from_user.username}" if message.from_user.username else "بدون یوزرنیم"
        admin_text = (
            f"📩 <b>پیام پشتیبانی جدید</b>\n\n"
            f"👤 {html.escape(sender_name)} ({sender_username})\n"
            f"🆔 <code>{message.from_user.id}</code>\n\n"
            f"{html.escape(message.text)}\n\n"
            f"<i>برای پاسخ، روی همین پیام ریپلای بزن.</i>"
        )
        delivered = False
        for admin_id in settings.ADMIN_IDS:
            try:
                sent = await bot.send_message(admin_id, admin_text)
                _support_replies[(admin_id, sent.message_id)] = message.from_user.id
                delivered = True
                # جلوگیری از رشد بی‌نهایت حافظه: بعد از ۵۰۰ تا، قدیمی‌ترین‌ها
                # (اول دیکشنری = قدیمی‌ترین) حذف می‌شن - ریپلای روی اون‌قدر
                # قدیمی‌ها از قبل عملاً بی‌معنیه.
                if len(_support_replies) > 500:
                    for old_key in list(_support_replies.keys())[: len(_support_replies) - 500]:
                        _support_replies.pop(old_key, None)
            except Exception as e:
                logger.warning(f"ارسال پیام پشتیبانی به ادمین {admin_id} ناموفق بود: {e}")

        if delivered or stored:
            await message.answer("✅ پیامت برای پشتیبانی ارسال شد، به‌زودی جواب می‌گیری.")
        else:
            await message.answer("⚠️ ارسال پیام پشتیبانی ناموفق بود، بعداً دوباره امتحان کن.")
        return

    # اگه ادمین در حال ویرایش یکی از متن‌هاست، این پیام رو به‌عنوان لینک تلقی نکن
    if _pending_text_edit.has(message.from_user.id, message.chat.id) and _is_admin(message.from_user.id):
        key = _pending_text_edit.get(message.from_user.id, message.chat.id)
        from db.crud import BotConfigCRUD

        if text == "/cancel":
            _pending_text_edit.discard(message.from_user.id)
            await message.answer("لغو شد.")
            return

        if text == "/reset":
            async with async_session_maker() as session:
                await BotConfigCRUD.delete(session, key)
            _pending_text_edit.discard(message.from_user.id)
            await message.answer("✅ به متن پیش‌فرض برگشت.")
            return

        async with async_session_maker() as session:
            # message.html_text (نه message.text) رو ذخیره می‌کنیم تا هر فرمتی
            # که ادمین تو پیامش گذاشته (بولد/ایتالیک/ایموجی پرمیوم و...) دقیقاً
            # همون‌جوری که فرستاده حفظ بشه، بدون نیاز به تایپ دستی تگ HTML
            await BotConfigCRUD.set(session, key, message.html_text, updated_by=message.from_user.id)
        _pending_text_edit.discard(message.from_user.id)
        await message.answer("✅ متن جدید ذخیره شد.")
        return

    if not LinkDetector.is_valid_url(text):
        return

    # فقط خودِ لینک رو از متن بیرون بکش، چون کاربر ممکنه قبل/بعد لینک یه توضیح
    # هم نوشته باشه (مثلاً «ایول \n https://...») که نباید جزو URL بشه
    extracted_url = LinkDetector.extract_url(text)
    if not extracted_url:
        return
    text = extracted_url

    # گروه: فقط لینک قابل دانلود واقعی. اطلاعیه‌ها و لینک‌های بی‌ربط
    # (کانال بله، دعوت تلگرام، سایت دانشگاه، پروفایل اینستا و...) بدون
    # هیچ پیامی نادیده گرفته می‌شن. تو پیام چندلینکه اولین لینک دانلودی
    # واقعی برداشته می‌شه. پیوی بدون تغییر (download-all).
    if message.chat.type in ("group", "supergroup"):
        group_url = LinkDetector.find_group_download_url(message.text)
        if not group_url:
            return
        text = group_url

    # امنیت (SSRF): این URL قراره یا با HEAD/HTTP توسط خودِ بات (probe حجم)
    # یا با yt-dlp/aiohttp توسط worker دانلود بشه. بدون این چک، یه کاربر
    # می‌تونست لینکی مثل http://127.0.0.1:8081/... یا http://169.254.169.254/...
    # (متادیتای ابری) یا یه IP داخلی شبکه بده و بات/سرور رو مجبور کنه بهش
    # ریکوئست بزنه - یعنی بات به‌عنوان پروکسی برای اسکن/دسترسی به شبکه‌ی
    # داخلی سرور استفاده بشه.
    if not await _is_url_safe_to_fetch(text):
        await message.reply("⛔️ این لینک قابل پردازش نیست.")
        return

    # 🔞 بخش ۱۸+: فقط پیوی، فقط وقتی ادمین روشنش کرده، فقط بعد از تأیید سن
    is_adult = is_adult_url(text)
    if is_adult:
        async with async_session_maker() as adult_session:
            adult_enabled = await BotConfigCRUD.get_bool(adult_session, ADULT_ENABLED_KEY, False)
        decision = adult_gate(
            chat_type=message.chat.type,
            enabled=adult_enabled,
            confirmed=bool(banned_row and banned_row.adult_confirmed),
            is_admin=_is_admin(message.from_user.id),
        )
        if decision == "ignore":
            return  # تو گروه/کانال هیچ واکنشی - نه پیام، نه دانلود
        if decision == "disabled":
            await message.reply("🔞 این بخش فعلاً غیرفعاله.")
            return
        if decision == "confirm":
            await message.reply(ADULT_CONFIRM_TEXT, reply_markup=_adult_confirm_keyboard())
            return

    detector = LinkDetector()
    site = detector.detect_site(text)
    display_name = LinkDetector.get_display_name(text, site)

    # نوع فایل بر اساس سایت/نوع لینک
    # سایت‌های صوتی → AUDIO
    # گیت‌هاب، فایل مستقیم اپلیکیشن/آرشیو، فایل مستقیم صوتی/ویدیویی → DOCUMENT (دانلود مستقیم)
    # بقیه → VIDEO (از طریق yt-dlp)
    DIRECT_DOWNLOAD_SITES = (
        SiteType.GITHUB,
        SiteType.DIRECT_FILE,
        SiteType.DIRECT_AUDIO,
        SiteType.DIRECT_VIDEO,
        SiteType.APKPURE,
        SiteType.PIXELDRAIN,
        SiteType.GOFILE,
        SiteType.DROPBOX,
        SiteType.FILELU,
        SiteType.MEDIAFIRE,
        SiteType.GOOGLE_DRIVE,
        SiteType.MEGA,
        SiteType.STREAMTAPE,
    )
    from utils.link_detector import AUDIO_SITE_TYPES as AUDIO_SITES, RESOLVER_AUDIO_SITE_TYPES

    if site in AUDIO_SITES:
        file_type = FileType.AUDIO
    elif site in DIRECT_DOWNLOAD_SITES:
        file_type = FileType.DOCUMENT
    elif site == SiteType.PINTEREST:
        # پین‌ها کیفیت‌های مختلف (1080p/720p/...) ندارن، پس منوی کیفیت بی‌معنیه.
        # نوع واقعی (عکس یا ویدیو) رو پایین‌تر، بعد از گرفتن اطلاعات واقعیِ پین
        # (fetch_pinterest_pin) مشخص می‌کنیم؛ این فقط یه مقدار اولیه‌ست.
        file_type = FileType.PHOTO
    elif site == SiteType.TWITTER:
        # فقط یه مقدار اولیه؛ چون توییتر بدون yt-dlp و مستقیم از API خودش
        # جواب می‌گیریم (پایین‌تر)، همون‌جا دقیقاً می‌فهمیم عکسه یا ویدیو.
        file_type = FileType.VIDEO
    else:
        file_type = FileType.VIDEO

    # throttle: سیل لینک از یه کاربر (۵ شروع در ۱۰ ثانیه) - تو گروه سکوت
    # می‌کنیم تا خودِ پیام هشدار اسپم نشه
    if not _is_admin(message.from_user.id) and not _download_throttle.allow(message.from_user.id):
        if message.chat.type == "private":
            await message.reply("⏳ یکم آهسته‌تر! چند ثانیه صبر کن و دوباره بفرست.")
        return

    from db.session import async_session_maker
    async with async_session_maker() as session:
        processing_text = await get_text(session, "text_processing", display_name=display_name)
    status_msg = await message.reply(processing_text)

    # رزرو اتمیک سهمیه *قبل* از هر کار سنگین (yt-dlp/اسکرپرها/چک کش):
    # چک سقف + ساخت ردیف job زیر قفل، پس لینک‌های همزمان نمی‌تونن سقف رو
    # دور بزنن و ارسال از کش هم (با DONE شدن همین job) سهمیه می‌خوره.
    job, limit_text = await _reserve_job(
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.first_name or "کاربر",
        chat_id=message.chat.id,
        message_id=message.message_id,
        status_message_id=status_msg.message_id,
        url=text,
        detected_site=site.value,
        raw_domain=urlparse(text).netloc.lower(),
        file_type=file_type,
    )
    if job is None:
        await status_msg.edit_text(limit_text)
        return
    logger.info(f"کار دانلود ایجاد شد: {job.id}")

    try:
        # چک کش برای صوت، فایل مستقیم و توییتر معنی داره چون این‌ها مفهوم
        # "کیفیت" ندارن (توییتر هم چون منوی کیفیت نداره، همیشه "best"ه).
        # برای ویدیوی معمولی، چون ممکنه کاربر این‌بار کیفیت دیگه‌ای بخواد،
        # صبر می‌کنیم تا خودش کیفیت رو انتخاب کنه و بعد کش رو چک می‌کنیم.
        cached = None
        if not is_adult and (file_type != FileType.VIDEO or site in (SiteType.TWITTER, SiteType.PINTEREST)):
            from db.crud import FileCacheCRUD
            from utils.cache_key import get_cache_hash

            cache_hash = get_cache_hash(text, "best", file_type.value)
            async with async_session_maker() as cache_session:
                cached = await FileCacheCRUD.get_by_hash(cache_session, cache_hash)

        if cached and cached.telegram_file_id:
            await _send_cached_file(message, cached, requester=message.from_user)
            # ارسال از کش هم سهمیه می‌خوره: job رزروشده DONE می‌شه و تو
            # شمارش روزانه می‌مونه (قبلاً هیچ jobای ساخته نمی‌شد)
            async with async_session_maker() as done_session:
                await DownloadJobCRUD.update_status(
                    done_session, job.id, DownloadStatus.DONE,
                    selected_quality="best",
                    title=cached.title, file_name=cached.file_name,
                    telegram_file_id=cached.telegram_file_id,
                )
            try:
                await status_msg.delete()
            except Exception as e:
                logger.warning(f"حذف پیام وضعیت ناموفق بود: {e}")
            return

        # لینک‌های مستقیم (گیت‌هاب / apk / exe / zip / ...) نیازی به metadata از yt-dlp ندارن
        tweet_data = None
        pinterest_media = None
        instagram_post = None
        streamtape_title = None
        if site == SiteType.STREAMTAPE:
            # yt-dlp اکسترکتور Streamtape نداره (قبلاً «Unsupported URL» می‌داد).
            # این‌جا فقط چک می‌کنیم لینک یه ویدیوی واقعی و موجوده (نه صفحه‌ی اصلی یا
            # ویدیوی حذف‌شده) و عنوانش رو می‌گیریم؛ لینک دانلودِ IP-bound رو worker
            # درست قبل از دانلود دوباره می‌سازه.
            from utils.streamtape import StreamtapeError, resolve_streamtape
            try:
                streamtape_title = (await resolve_streamtape(text)).title
            except StreamtapeError as e:
                if e.kind in ("no_id", "removed"):
                    await _fail_reserved_job(job.id)
                    await status_msg.edit_text(e.user_message)
                    return
                logger.warning(f"پیش‌بررسی Streamtape ناموفق بود (ادامه می‌دیم، worker دوباره تلاش می‌کنه): {e}")
            metadata = None
        elif site in DIRECT_DOWNLOAD_SITES or site in RESOLVER_AUDIO_SITE_TYPES:
            # سایت‌های صوتیِ resolver‌دار (اسپاتیفای، اپل‌موزیک، کست‌باکس، رادیوجوان، ...)
            # رو yt-dlp نمی‌شناسه؛ متادیتای واقعی رو خودِ worker می‌گیره
            metadata = None
        elif site == SiteType.TWITTER:
            # مسیر جدا برای توییتر/ایکس: بدون yt-dlp، مستقیم از API خودِ توییتر
            from utils.twitter_downloader import fetch_tweet
            try:
                tweet_data = await fetch_tweet(text)
            except Exception as e:
                logger.warning(f"گرفتن اطلاعات توییتر ناموفق بود: {e}")
                tweet_data = None

            if not tweet_data or not tweet_data.medias:
                await _fail_reserved_job(job.id)
                await status_msg.edit_text(
                    "❌ نتونستم مدیایی از این لینک توییتر/ایکس پیدا کنم.\n"
                    "ممکنه توییت فقط متنی باشه، حذف شده باشه، یا اکانتش خصوصی باشه."
                )
                return

            file_type = FileType.VIDEO if any(m.type == "video" for m in tweet_data.medias) else FileType.PHOTO
            metadata = None
        elif site == SiteType.PINTEREST:
            # مسیر جدا برای پینترست: بدون yt-dlp (اکسترکتورش پین عکسی رو اصلاً
            # پشتیبانی نمی‌کنه و برای ویدیو هم گاهی ۴۰۴ تقلبی می‌ده)، مستقیم از
            # API داخلی خودِ pinterest.com می‌گیریم و بر همون اساس واقعاً
            # تشخیص می‌دیم پین عکسه یا ویدیو.
            from utils.pinterest_downloader import fetch_pinterest_pin
            try:
                pinterest_media = await fetch_pinterest_pin(text)
            except Exception as e:
                logger.warning(f"گرفتن اطلاعات پین پینترست ناموفق بود: {e}")
                pinterest_media = None

            if not pinterest_media:
                await _fail_reserved_job(job.id)
                await status_msg.edit_text(
                    "❌ نتونستم این پین پینترست رو پیدا کنم.\n"
                    "ممکنه پین حذف شده باشه یا لینک اشتباه باشه."
                )
                return

            file_type = FileType.VIDEO if pinterest_media.type == "video" else FileType.PHOTO
            metadata = None
        else:
            logger.info(f"استخراج metadata از: {site.value}")
            cookie_file = settings.INSTAGRAM_COOKIE_FILE if site in (SiteType.INSTAGRAM, SiteType.INSTAGRAM_REEL) else None
            metadata = await MetadataExtractor.extract_from_url(text, cookie_file=cookie_file)

            # برای اینستاگرام همیشه (چه yt-dlp موفق بشه چه نشه) از API داخلی
            # اینستاگرام هم نوع واقعی پست رو می‌گیریم. علتش اینه که yt-dlp برای
            # بعضی پست‌های عکسی/کاروسل هم یه JSON بدون خطا (returncode==0)
            # برمی‌گردونه که ظاهرش شبیه متادیتای معتبره، در حالی که پست واقعاً
            # عکسه؛ پس شرط قبلی «فقط اگه metadata خالی بود» هیچ‌وقت فعال نمی‌شد و
            # این‌جور پست‌ها اشتباهی VIDEO تشخیص داده می‌شدن (و منوی کیفیت
            # بی‌ربط نشون داده می‌شد). حالا مستقل از نتیجه‌ی yt-dlp همیشه چک
            # می‌کنیم تا نوع واقعی (عکس/کاروسل/ویدیو) درست مشخص بشه؛ متادیتای
            # yt-dlp هم برای عنوان/توضیحات همچنان استفاده می‌شه.
            if site in (SiteType.INSTAGRAM, SiteType.INSTAGRAM_REEL):
                from utils.instagram_downloader import fetch_instagram_post
                try:
                    instagram_post = await fetch_instagram_post(text, cookie_file=cookie_file)
                except Exception as e:
                    logger.warning(f"گرفتن اطلاعات پست اینستاگرام ناموفق بود: {e}")
                    instagram_post = None

                if metadata is not None:
                    # yt-dlp فقط برای پست‌های واقعاً ویدیویی (ریل/ویدیو) موفق
                    # می‌شه؛ برای عکس/کاروسل همیشه fail می‌کنه (طبق مستندات
                    # بالای instagram_downloader.py). پس اگه metadata موفق
                    # شده، این قطعاً یه ویدیوعه - همین رو ملاک اصلی می‌گیریم،
                    # نه instagram_post. چرا نه instagram_post؟ چون API
                    # داخلیِ اینستاگرام برای درخواست‌های anonymous (بدون
                    # کوکی - که الان اول امتحان می‌شه) بعضی‌وقتا برای ریل‌ها
                    # فقط thumbnail (image_versions2) برمی‌گردونه و
                    # video_versions (فیلد محافظت‌شده‌تر) رو حذف می‌کنه؛ یعنی
                    # instagram_post ممکنه یه ریل واقعی رو اشتباهی «عکس»
                    # تشخیص بده - همین باعث می‌شد بات فقط عکسِ preview ریل رو
                    # بفرسته (بدون منوی کیفیت)، نه خودِ ویدیو.
                    file_type = FileType.VIDEO
                elif instagram_post and instagram_post.items:
                    # yt-dlp fail کرده (پس تقریباً حتماً پست عکسی/کاروسله)؛
                    # اینجا از instagram_post برای تشخیص دقیق نوع و گرفتن
                    # آیتم‌های کاروسل استفاده می‌کنیم.
                    file_type = (
                        FileType.VIDEO if instagram_post.items[0].type == "video" else FileType.PHOTO
                    )
                # کاروسل (چند آیتم، حتی همه ویدیو): مسیر آلبوم/اسلایدشو که همه‌ی آیتم‌ها
                # رو می‌فرسته؛ مسیر yt-dlp فقط یه فایل تحویل می‌ده
                if instagram_post and len(instagram_post.items) > 1:
                    file_type = FileType.PHOTO
                # اگه هم yt-dlp هم instagram_post هیچی ندادن، همون پیش‌فرض
                # اولیه (VIDEO) می‌مونه - امن‌تره چون اکثر لینک‌های اینستاگرامی
                # که کاربرا می‌فرستن ویدیو/ریل هستن.

        async with async_session_maker() as session:
            twitter_title = None
            twitter_description = None
            if site == SiteType.TWITTER and tweet_data:
                twitter_title = f"@{tweet_data.author_username}" if tweet_data.author_username else tweet_data.author_name
                if tweet_data.text:
                    twitter_title += f" — {tweet_data.text[:60]}"
                    # کپشن کامل (بدون بریدن) که موقع ارسال فایل نهایی استفاده می‌شه
                    twitter_description = tweet_data.text

            # پینترست: pinterest_media.title همون کپشن/عنوان واقعیِ پینه (از
            # همون API داخلی pinterest.com) - قبلاً این‌جا اصلاً خونده نمی‌شد و
            # description همیشه None می‌موند برای پین‌ها.
            pinterest_description = pinterest_media.title if pinterest_media else None

            # اینستاگرام: وقتی yt-dlp نتونسته metadata بگیره (پست عکسی/کاروسل) و
            # از API داخلی اینستاگرام استفاده کردیم، caption همون‌جا (instagram_post)
            # می‌مونه ولی قبلاً هیچ‌وقت به description منتقل نمی‌شد.
            instagram_description = instagram_post.caption if instagram_post else None

            # job از قبل (رزرو سهمیه) ساخته شده؛ فقط metadata روش نوشته می‌شه
            await DownloadJobCRUD.update_fields(
                session,
                job.id,
                file_type=file_type,
                title=twitter_title or streamtape_title or (metadata.title if metadata else None),
                # description کپشن کامل رو نگه می‌داره (title فقط خلاصه‌ست)؛ قبلاً این
                # فیلد اصلاً ذخیره نمی‌شد و کپشن کامل پست هیچ‌وقت به فایل تحویلی نمی‌رسید
                description=(
                    twitter_description
                    or pinterest_description
                    or instagram_description
                    or (metadata.description if metadata else None)
                ),
                artist=metadata.artist if metadata else None,
                album=metadata.album if metadata else None,
                duration=metadata.duration if metadata else None,
                thumbnail_url=metadata.thumbnail_url if metadata else None,
            )

        msg_text = "✅ <b>اطلاعات:</b>\n\n"
        if site == SiteType.TWITTER and tweet_data:
            caption = tweet_data.text[:200] + ("…" if len(tweet_data.text) > 200 else "")
            msg_text += f"🐦 <b>{html.escape(tweet_data.author_name)}</b> (@{html.escape(tweet_data.author_username)})\n"
            if caption:
                msg_text += f"\n{html.escape(caption)}\n"
        elif metadata:
            msg_text += format_metadata_message(metadata)
        else:
            msg_text += f"<b>📌 لینک:</b> {html.escape(text[:80])}{'...' if len(text) > 80 else ''}\n"

        if metadata and metadata.raw_data:
            # حجم تخمینی هر کیفیت (فقط عدد، تو حافظه) برای چک قبل از شروع دانلود
            try:
                from utils import size_estimate as _se

                _se.remember(job.id, metadata.raw_data)
                from utils import yt_info_cache as _yic

                _yic.remember(job.id, text, metadata.raw_data)
            except Exception as _e:
                logger.warning(f"تخمین حجم برای job {job.id} ناموفق: {type(_e).__name__}")

        if file_type == FileType.VIDEO and site not in (SiteType.TWITTER, SiteType.PINTEREST):
            if metadata and metadata.raw_data:
                # کارت اطلاعات (پلتفرم/صاحب پست/تاریخ/کپشن/آمار/مدت) با دو دکمه:
                # «🎬 دانلود ویدیو» → همون منوی کیفیت، «🎵 فقط آهنگ» → MP3 از ویدیو
                card_text = build_media_card(metadata.raw_data, platform_hint=display_name)
                await status_msg.edit_text(card_text, reply_markup=_card_keyboard(job.id))
                return
            # برای ویدیو، کیفیت رو از خود کاربر می‌پرسیم و دانلود رو شروع نمی‌کنیم
            msg_text += "\n<b>🎚 کیفیت مورد نظرت رو انتخاب کن:</b>"
            await status_msg.edit_text(msg_text, reply_markup=_quality_keyboard(job.id))
            return

        # لینک‌های فایل مستقیم (جدا از پلتفرم‌ها - نه یوتیوب/اینستاگرام/...) که
        # احتمالاً یه فیلم/سریاله (گوفایل، دراپ‌باکس، مدیافایر، پیکسل‌درین،
        # فایل‌لو، گوگل‌درایو، مگا، یا لینک مستقیم .mp4/.mkv/...): اگه کاربر تو
        # /settings «نمایش گزینه‌ی تغییر نام» رو روشن کرده، قبل از دانلود
        # می‌پرسیم اسم دلخواه می‌خواد یا نه. (thumbnail دلخواه هم خودکار از
        # همون تنظیمات کاربر اعمال می‌شه - نیازی به پرسیدن جدا نیست.)
        RENAME_ELIGIBLE_SITES = (
            SiteType.DIRECT_VIDEO, SiteType.PIXELDRAIN, SiteType.GOFILE,
            SiteType.DROPBOX, SiteType.FILELU, SiteType.MEDIAFIRE,
            SiteType.GOOGLE_DRIVE, SiteType.MEGA, SiteType.STREAMTAPE,
        )
        if site in RENAME_ELIGIBLE_SITES:
            async with async_session_maker() as rename_check_session:
                rename_user = await UserCRUD.get_by_pk(rename_check_session, job.user_id)
            if rename_user and rename_user.show_rename_option:
                await _maybe_start_or_ask_rename(
                    status_msg.chat.id, status_msg.message_id, job.id, "best",
                    want_direct_link=False, from_user_id=message.from_user.id
                )
                return

        # لینک‌های فایل مستقیم می‌تونن چند گیگ باشن بدون این‌که از قبل بدونیم -
        # قبل از این‌که پهنای باند سرور رو بابتش خرج کنیم، با یه HEAD سبک حجمش
        # رو می‌پرسیم؛ اگه بزرگ بود، به‌جای دانلود خودکار از کاربر تاییدیه می‌گیریم.
        if site in DIRECT_DOWNLOAD_SITES and site != SiteType.STREAMTAPE:
            size_mb = await _probe_remote_size_mb(text)
            if size_mb and size_mb > settings.MAX_WARN_SIZE_MB:
                confirm_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="▶️ باشه، دانلودش کن", callback_data=f"confirm_large_dl:{job.id}", style="primary")],
                    [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job.id}", style="danger")],
                ])
                await status_msg.edit_text(
                    msg_text + f"\n\n⚠️ <b>این فایل حدود {size_mb:.0f} مگابایته</b> - ممکنه دانلودش طول بکشه. ادامه بدم؟",
                    reply_markup=confirm_keyboard
                )
                return

        await _kickoff_direct_download(status_msg.chat.id, status_msg.message_id, job.id, msg_text)

    except Exception as e:
        logger.error(f"خطا: {e}", exc_info=True)

        retry_keyboard = None
        # job رزروشده‌ی هنوز شروع‌نشده FAILED می‌شه (سهمیه پس داده می‌شه) و
        # فقط اون‌وقت دکمه‌ی تلاش‌دوباره معنی داره؛ اگه دانلود قبلاً dispatch
        # شده باشه (خطا بعد از شروع) job دست‌نخورده می‌مونه
        if await _fail_reserved_job(job.id):
            retry_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="🔁 تلاش دوباره", callback_data=f"retry_dl:{job.id}", style="primary")
            ]])

        await status_msg.edit_text(
            f"❌ خطا در پردازش!\n\n"
            # فقط اسم تایپ خطا (بدون متنش) - str(e) گاهی مسیرهای داخلی سرور/
            # توکن رو لو می‌ده؛ متن کامل در لاگ ثبت شده.
            f"کد خطا: <code>{html.escape(type(e).__name__)}</code>",
            reply_markup=retry_keyboard
        )


async def _is_url_safe_to_fetch(url: str) -> bool:
    """جلوگیری از SSRF - منطق واقعی تو utils/url_safety.py (مشترک با ورکر).

    علاوه بر IPهای لوکال/خصوصی، فرم‌های عددی IP (اعشاری مثل 2130706433،
    هگز مثل 0x7f000001، اکتال مثل 0177.0.0.1) و آدرس‌های IPv6 با IPv4
    نگاشت‌شده (::ffff:127.0.0.1) هم رد می‌شن؛ به‌علاوه به‌صورت پیش‌فرض host
    واقعاً resolve می‌شه و اگه هر IP نتیجه خصوصی بود، URL رد می‌شه (جلوی
    DNS rebinding و دامنه‌هایی که به IP داخلی اشاره می‌کنن)."""
    return await url_is_safe_to_fetch(url)


async def _probe_remote_size_mb(url: str) -> float | None:
    """با یه HEAD request سبک، حجم فایل رو (اگه سرور Content-Length بده) از
    قبل می‌پرسه - بدون این‌که واقعاً چیزی دانلود بشه. اگه سرور جواب نداد/
    هدر رو نداد/تایم‌اوت شد، None برمی‌گردونه (یعنی: نمی‌دونیم، پس هشدار نده،
    بلاک‌کردن دانلود به‌خاطر یه چک اختیاری اشتباهه).

    ریدایرکت‌ها دستی دنبال می‌شن (allow_redirects=False) و مقصد هر hop قبل
    از درخواست دوباره SSRF-check می‌شه - بدون این، یه لینک عمومی که 302 به
    169.254.169.254 می‌داد، probe رو مجبور به زدن به متادیتای ابری می‌کرد."""
    import aiohttp
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as http_session:
            current_url = url
            for _hop in range(5):
                if not await _is_url_safe_to_fetch(current_url):
                    return None
                async with http_session.head(current_url, allow_redirects=False) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        location = resp.headers.get("Location")
                        if not location:
                            return None
                        current_url = str(resp.url.join(location))
                        continue
                    size = resp.headers.get("Content-Length")
                    if size and size.isdigit():
                        return int(size) / (1024 * 1024)
                    return None
    except Exception as e:
        logger.debug(f"HEAD probe برای حجم فایل ناموفق بود ({url[:60]}...): {e}")
    return None


async def _kickoff_direct_download(chat_id: int, status_message_id: int, job_id: int, msg_text: str) -> bool:
    """تیکه‌ی مشترکِ «واقعاً بفرست به صف celery» - هم از مسیر عادیِ فایل مستقیم
    صدا زده می‌شه، هم از دکمه‌ی تاییدِ «حجمش بزرگه ولی می‌خوام ادامه بدم».

    False برمی‌گردونه اگه ادعای اتمیک جاب شکست بخوره (یعنی یه کلیک دیگه همزمان
    جاب رو گرفته یا لغو شده) تا caller به‌جای dispatch، به کاربر پیام بده."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    # گیت بن/خاموشی/۱۸+ در نقطه‌ی شروع (دکمه‌ی قدیمی/مسیر مستقیم)
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
    if not job:
        return False
    reason = await _job_download_block_reason(job)
    if reason:
        try:
            await bot.edit_message_text(reason, chat_id=chat_id, message_id=status_message_id)
        except Exception:
            pass
        return False

    # ادعای اتمیک قبل از هر ادیت پیامی - اگه شکست بخوره هیچ چیز تغییر نکنه
    async with async_session_maker() as session:
        claimed = await DownloadJobCRUD.claim_for_processing(
            session, job_id,
            from_statuses=(DownloadStatus.PENDING, DownloadStatus.DETECTING),
            to_status=DownloadStatus.DOWNLOADING,
        )
    if not claimed:
        return False

    try:
        async with async_session_maker() as _qsession:
            active_count = await DownloadJobCRUD.count_active(_qsession)
    except Exception:
        active_count = 0

    final_text = msg_text + "\n<i>🔄 در حال دانلود...</i>"
    if active_count > 1:
        final_text += f"\n🔢 <i>تو صف: {active_count} دانلود در جریانه...</i>"

    cancel_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")
    ]])
    try:
        await bot.edit_message_text(final_text, chat_id=chat_id, message_id=status_message_id, reply_markup=cancel_keyboard)
    except Exception as e:
        logger.warning(f"ویرایش پیام وضعیت برای job {job_id} ناموفق بود: {e}")

    result = download_file.delay(job_id, "best")
    async with async_session_maker() as task_session:
        await DownloadJobCRUD.set_celery_task_id(task_session, job_id, result.id)
    return True


@dp.callback_query(F.data.startswith("confirm_large_dl:"))
async def confirm_large_dl_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    job_id = int(callback.data.split(":", 1)[1])

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return

    ok = await _kickoff_direct_download(
        callback.message.chat.id, callback.message.message_id, job_id,
        callback.message.text or callback.message.html_text or ""
    )
    if ok:
        await callback.answer()
    else:
        # ادعای اتمیک شکست خورده (دابل‌کلیک یا لغو همزمان) - dispatch نشده
        await callback.answer("این درخواست قبلاً پردازش شده.", show_alert=True)


async def _download_block_reason(telegram_id: int, chat_type: str, job_url: str | None = None) -> str | None:
    """چک لحظه‌ی شروع دانلود: بن + خاموش‌بودن بات (+ گیت ۱۸+ برای job بزرگسال).

    قبلاً این چک‌ها فقط موقع فرستادن لینک انجام می‌شدن؛ کاربر بن‌شده (یا
    بعد از خاموش‌شدن بات/بخش ۱۸+) با دکمه‌های قدیمی کیفیت/تلاش‌دوباره
    همچنان می‌تونست دانلود شروع کنه. ادمین از بن/خاموشی معافه (مثل مسیر
    پیام)، ولی خاموش‌بودن بخش ۱۸+ برای ادمین هم اعمال می‌شه (adult_gate).
    None یعنی مجازه."""
    from db.session import async_session_maker
    from db.crud import BotConfigCRUD

    is_admin = _is_admin(telegram_id)
    adult = bool(job_url) and is_adult_url(job_url)
    async with async_session_maker() as session:
        user = await UserCRUD.get_by_id(session, telegram_id)
        bot_enabled = await BotConfigCRUD.get_bool(session, "bot_enabled", True)
        adult_enabled = (
            await BotConfigCRUD.get_bool(session, ADULT_ENABLED_KEY, False) if adult else False
        )
    if not is_admin and user and user.is_banned:
        return "⛔️ دسترسی‌ات به این بات محدود شده."
    if not is_admin and not bot_enabled:
        return "🔴 بات فعلاً خاموشه، بعداً دوباره امتحان کن."
    if adult:
        decision = adult_gate(
            chat_type=chat_type,
            enabled=adult_enabled,
            confirmed=bool(user and user.adult_confirmed),
            is_admin=is_admin,
        )
        if decision == "disabled":
            return "🔞 این بخش فعلاً غیرفعاله."
        if decision == "confirm":
            return "🔞 اول باید تأیید سن رو انجام بدی؛ لینک رو دوباره بفرست."
        if decision == "ignore":
            return "🔞 این بخش فقط تو چت خصوصی کار می‌کنه."
    return None


async def _assert_callback_can_download(callback: CallbackQuery, job=None) -> bool:
    """گیت بن/خاموشی/۱۸+ برای دکمه‌های شروع‌کننده‌ی دانلود (کیفیت/تلاش‌دوباره/…)"""
    chat_type = callback.message.chat.type if callback.message else "private"
    reason = await _download_block_reason(
        callback.from_user.id, chat_type, getattr(job, "url", None)
    )
    if reason:
        await callback.answer(reason, show_alert=True)
        return False
    return True


async def _job_download_block_reason(job) -> str | None:
    """همون گیت برای نقطه‌های شروع داخلی (_start_download_job و…) که
    callback ندارن؛ صاحب job از دیتابیس خونده می‌شه. چت خصوصی یعنی
    chat_id == telegram_id صاحب job."""
    from db.session import async_session_maker

    async with async_session_maker() as session:
        owner = await UserCRUD.get_by_pk(session, job.user_id)
    if not owner:
        return "این درخواست پیدا نشد."
    chat_type = "private" if job.chat_id == owner.telegram_id else "group"
    return await _download_block_reason(owner.telegram_id, chat_type, job.url)


async def _assert_job_owner(session, job, callback: CallbackQuery) -> bool:
    """چک می‌کنه این کالبک واقعاً از طرف صاحبِ همون جاب (یا ادمین) اومده.

    چرا لازمه: job_id فقط یه عدد صعودی معمولیه (۱، ۲، ۳...) که تو خودِ
    callback_data (که رو دکمه‌های تلگرام دیده می‌شه) قابل‌مشاهده و
    به‌راحتی قابل‌حدس‌زدنه. تلگرام خودش callback_data رو امضا/چک نمی‌کنه
    که واقعاً همون کاربری که دکمه رو می‌بینه فرستادتش - یعنی هر کاربری که
    اصلاً یه پیام با دکمه از این بات داشته باشه (حتی مال خودش)، از لحاظ
    فنی می‌تونه یه callback با data دلخواه (مثلاً cancel_dl:5 یا
    quality:5:best) بفرسته، صرف‌نظر از این‌که رو کدوم دکمه کلیک کرده. بدون
    این چک، یه کاربر می‌تونست دانلود/لینک‌مستقیم کاربر دیگه‌ای رو لغو،
    retry، رنیم یا حذف کنه، فقط با حدس زدن job_id."""
    if _is_admin(callback.from_user.id):
        return True
    owner = await UserCRUD.get_by_pk(session, job.user_id)
    if not owner or owner.telegram_id != callback.from_user.id:
        await callback.answer("⛔️ این دانلود مال تو نیست.", show_alert=True)
        return False
    return True


@dp.callback_query(F.data.startswith("cancel_dl:"))
async def cancel_download_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD
    from db.models import DownloadStatus

    job_id = int(callback.data.split(":", 1)[1])

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این دانلود پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return

        # اول خودِ جاب رو اتمیک لغو کن (اگه والد پلی‌لیست هنوز وسط
        # فن‌اوته، همین جلوی ساخته‌شدن ترک‌های بعدی رو می‌گیره؛ اگه
        # فن‌اوت تموم شده والد DONE ـه و آپدیت رد می‌شه)، بعد ترک‌های
        # موجود رو. ترتیب مهمه: CANCELLED باید قبل از revoke تو دیتابیس
        # باشه تا ورکرِ کشته‌شده نتونه FAILED/پیام شکست بنویسه
        # (update_status دیگه CANCELLED رو overwrite نمی‌کنه).
        cancelled_self = await DownloadJobCRUD.update_status(
            session, job_id, DownloadStatus.CANCELLED
        )
        cancelled_tracks = await DownloadJobCRUD.cancel_playlist(session, str(job_id))

        if not cancelled_self and not cancelled_tracks:
            # قبلاً تموم/ناموفق/لغو شده — پیام رو دست نزن
            await callback.answer("این دانلود دیگه قابل لغو نیست.", show_alert=True)
            return

        if cancelled_self and job.celery_task_id:
            try:
                celery_app.control.revoke(job.celery_task_id, terminate=True)
            except Exception as e:
                logger.warning(f"لغو تسک celery ناموفق بود: {e}")

        cancelled_text = await get_text(session, "text_cancelled")

    if cancelled_tracks:
        await callback.answer(f"{cancelled_tracks} تا ترک لغو شد.")
        try:
            await callback.message.edit_text(
                f"🚫 دانلود پلی‌لیست/آلبوم لغو شد ({cancelled_tracks} ترک باقی‌مونده)."
            )
        except Exception:
            pass
        return

    _pending_direct_link_name.pop(callback.from_user.id, None)
    _pending_upload_direct_link_name.pop(callback.from_user.id, None)
    await callback.answer("لغو شد.")
    await callback.message.edit_text(cancelled_text)


@dp.callback_query(F.data.startswith("retry_dl:"))
async def retry_download_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD
    from db.models import DownloadStatus

    job_id = int(callback.data.split(":", 1)[1])

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این دانلود پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return

    # throttle + سقف تلاش‌دوباره‌ی دستی برای هر job
    if not _is_admin(callback.from_user.id) and not _download_throttle.allow(callback.from_user.id):
        await callback.answer("⏳ یکم آهسته‌تر! چند ثانیه صبر کن.", show_alert=True)
        return
    if _retry_attempts.get(job_id, 0) >= _MAX_MANUAL_RETRIES:
        await callback.answer(
            "🔁 تلاش دوباره برای این دانلود به سقف رسید؛ لینک رو دوباره بفرست.",
            show_alert=True,
        )
        return

    # چک سهمیه + ادعای job زیر قفل سهمیه: retry هم سهمیه می‌خوره (قبلاً
    # هیچ سقفی نداشت). job ناموفق از شمارش روزانه حذف شده، پس شمارش فعلی
    # بدون این job ملاکه؛ اگه job از قبل شمرده می‌شه (PENDING امروز) یکی
    # از شمارش کم می‌کنیم تا دوباره حساب نشه. created_at هم موقع ادعا
    # «امروز» می‌شه تا retry job دیروزی هم سهمیه‌ی امروز رو بخوره.
    from datetime import datetime as _dt

    async with _quota_lock:
        async with async_session_maker() as session:
            job = await DownloadJobCRUD.get_by_id(session, job_id)
            if not job:
                await callback.answer("این دانلود پیدا نشد.", show_alert=True)
                return
            if not _is_admin(callback.from_user.id):
                owner = await UserCRUD.get_by_pk(session, job.user_id)
                upload_job = job.detected_site == "telegram_upload"
                today_count = await DownloadJobCRUD.count_today_by_user(
                    session, job.user_id, only_uploads=upload_job
                )
                today_start = _dt.combine(_dt.utcnow().date(), _dt.min.time())
                already_counted = (
                    job.created_at is not None
                    and job.created_at >= today_start
                    and job.status not in (DownloadStatus.FAILED, DownloadStatus.CANCELLED)
                )
                effective = today_count - (1 if already_counted else 0)
                if upload_job:
                    limit = settings.MAX_DAILY_DIRECT_UPLOADS
                    over = effective >= limit
                else:
                    limit = await get_daily_limit(session)
                    over = is_over_daily_limit(
                        effective, limit,
                        is_premium=bool(owner and owner.is_premium),
                    )
                if over:
                    limit_text = await get_text(session, "text_daily_limit", limit=limit)
                    # alert تلگرام HTML رندر نمی‌کنه؛ تگ‌های متن قابل‌ویرایش رو بردار
                    await callback.answer(re.sub(r"<[^>]+>", "", limit_text), show_alert=True)
                    return
            claimed = await _claim_retry(session, job_id, callback)
            if not claimed:
                await callback.answer("این دانلود قبلاً شروع شده.", show_alert=True)
                return
            selected_quality = job.selected_quality
    if len(_retry_attempts) > 5000:
        _retry_attempts.clear()
    _retry_attempts[job_id] = _retry_attempts.get(job_id, 0) + 1
    result = download_file.delay(job_id, selected_quality or "best")
    async with async_session_maker() as session:
        await DownloadJobCRUD.set_celery_task_id(session, job_id, result.id)

    await callback.answer("در حال تلاش مجدد...")
    cancel_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")
    ]])
    await callback.message.edit_text(
        "🔄 درحال پردازش دوباره...\n\n⏳ لطفا صبر کنید...",
        reply_markup=cancel_keyboard
    )


async def _claim_retry(session, job_id: int, callback: CallbackQuery) -> bool:
    """ادعای اتمیک job برای تلاش‌دوباره (FAILED/PENDING/DETECTING → DOWNLOADING).

    دابل‌کلیک روی «تلاش دوباره» قبلاً دوبار dispatch می‌کرد. ریست
    error_msg/finished_at/started_at و جایگزینی status_message_id در همون
    UPDATE اتمیکه؛ created_at هم «امروز» می‌شه تا retry سهمیه‌ی امروز رو
    بخوره (job دیروزی وگرنه از شمارش امروز بیرون می‌موند)."""
    from db.crud import DownloadJobCRUD
    from datetime import datetime as _dt

    return await DownloadJobCRUD.claim_for_processing(
        session, job_id,
        from_statuses=(
            DownloadStatus.PENDING, DownloadStatus.DETECTING, DownloadStatus.FAILED,
        ),
        to_status=DownloadStatus.DOWNLOADING,
        error_msg=None, finished_at=None, started_at=None,
        created_at=_dt.utcnow(),
        status_message_id=callback.message.message_id,
    )


async def _size_gate(job_id: int, code: str):
    """چک حجم کیفیت انتخابی قبل از دانلود. None یعنی جا می‌شه/نامعلومه (شروع کن)؛
    وگرنه (متن فارسی، کیبورد کیفیت‌های زیر سقف)."""
    from db.session import async_session_maker
    try:
        from utils import size_estimate as _se
        from db.crud import BotConfigCRUD

        from utils.disk_guard import budget_from_settings

        async with async_session_maker() as session:
            _cap_mb = await BotConfigCRUD.get_int(session, "max_file_size_mb", settings.MAX_FILE_SIZE_MB)
        _room = None
        if _se.hints(job_id) and int(getattr(settings, "DISK_BUDGET_MB", 0) or 0) > 0:
            _room = await asyncio.to_thread(lambda: budget_from_settings(settings).room_bytes())
        _ok, _est, _fit = _se.check(job_id, code, _cap_mb, _room)
        _eff_mb = _se.effective_cap_bytes(_cap_mb, _room) >> 20
    except Exception as _e:
        logger.warning(f"چک حجم قبل از دانلود job {job_id} ناموفق: {type(_e).__name__}")
        return None
    if _ok:
        return None
    _label = QUALITY_LABELS.get(code) or html.escape(str(code))
    if _eff_mb < _cap_mb:
        _limit_txt = f"جای خالی فعلی سرور (فایل تا حدود <b>{_eff_mb} مگ</b> جا می‌شه)"
    else:
        _limit_txt = f"سقف مجاز (<b>{_cap_mb} مگ</b>)"
    _txt = (
        f"📦 کیفیت <b>{_label}</b> حدود <b>{_se.human_mb(_est)}</b> می‌شه که از {_limit_txt} "
        f"بیشتره، برای همین دانلودش شروع نشد.\n\n"
    )
    _big_ok = bool(settings.DIRECT_LINK_ENABLED) and _eff_mb >= _cap_mb
    if _big_ok:
        _txt = (
            f"📦 کیفیت <b>{_label}</b> حدود <b>{_se.human_mb(_est)}</b> می‌شه و تلگرام بیشتر از "
            f"<b>{_cap_mb} مگ</b> قبول نمی‌کنه.\n\n🔗 می‌تونم دانلودش کنم و <b>لینک مستقیم</b> بدم (بدون سقف حجم)، "
            f"یا یه کیفیت کوچیک‌تر رو تو تلگرام بفرستم:"
        )
    else:
        _txt += (
            "🎚 این کیفیت‌ها زیر سقف‌ان، یکی رو انتخاب کن:" if _fit
            else "هیچ کیفیت ویدیویی‌ای از این لینک زیر سقف نیست."
        )
    logger.info(f"job {job_id}: کیفیت {code} (~{(_est or 0) >> 20}MB) > سقف مؤثر {_eff_mb}MB (تنظیم {_cap_mb}MB)، شروع نشد")
    _kb = _too_big_keyboard(job_id, _fit, _eff_mb * 1024 * 1024)
    if _big_ok:
        _kb.inline_keyboard.insert(0, [InlineKeyboardButton(
            text=f"🔗 لینک مستقیم {_label} (بدون سقف)", callback_data=f"bigdl:{job_id}:{code}", style="success",
        )])
    return _txt, _kb


@dp.callback_query(F.data.startswith("bigdl:"))
async def big_direct_link_callback(callback: CallbackQuery):
    """کیفیتی که از سقف تلگرام بزرگ‌تره: بدون گیت حجم دانلود کن و فقط لینک مستقیم بده."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    _, job_id_str, code = callback.data.split(":", 2)
    job_id = int(job_id_str)
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return
    async with async_session_maker() as session:
        new_file_type = FileType.AUDIO if code in ("audio", "mp3v") else FileType.VIDEO
        claimed = await DownloadJobCRUD.claim_for_processing(
            session, job_id,
            from_statuses=(DownloadStatus.PENDING,),
            to_status=DownloadStatus.DETECTING,
            file_type=new_file_type, selected_quality=code,
        )
    if not claimed:
        await callback.answer("این درخواست قبلاً پردازش شده.", show_alert=True)
        return
    await callback.answer("🔗 لینک مستقیم")
    await _start_download_job(callback.message.chat.id, callback.message.message_id, job_id, code, want_direct_link=True)


@dp.callback_query(F.data.startswith("quality:"))
async def quality_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD, FileCacheCRUD
    from utils.cache_key import get_cache_hash

    _, job_id_str, code = callback.data.split(":", 2)
    job_id = int(job_id_str)

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return

    # چک حجم قبل از شروع: اگه کیفیت انتخابی (تخمین از --dump-json) از سقف بزرگ‌تره، اصلاً
    # شروع نکن و کیفیت‌های مناسب رو نشون بده (همین تابع تو selftest هم صدا زده می‌شه)
    _gate = await _size_gate(job_id, code)
    if _gate is not None:
        await callback.answer()
        _txt, _kb = _gate
        try:
            await callback.message.edit_text(_txt, reply_markup=_kb)
        except Exception as _e:
            logger.warning(f"نمایش پیام حجم زیاد برای job {job_id} ناموفق: {type(_e).__name__}")
        return

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if code in ("audio", "mp3v"):
            new_file_type = FileType.AUDIO
        elif code == "video_note":
            new_file_type = FileType.VIDEO_NOTE
        else:
            new_file_type = FileType.VIDEO

        # ادعای اتمیک جاب (compare-and-set روی status): قبلاً چک «قبلاً پردازش
        # شده» + update_status(PENDING) مسابقه داشت - دو کلیکِ خیلی سریع هر دو
        # status=PENDING می‌دیدن و هر دو dispatch می‌کردن (دوبار دانلود).
        # الان UPDATE فقط وقتی status=PENDING باشه انجام می‌شه و rowcount صفر
        # یعنی یکی دیگه (کلیک/لغو) قبلاً جاب رو گرفته.
        claimed = await DownloadJobCRUD.claim_for_processing(
            session, job_id,
            from_statuses=(DownloadStatus.PENDING,),
            to_status=DownloadStatus.DETECTING,
            file_type=new_file_type, selected_quality=code,
        )
        if not claimed:
            await callback.answer("این درخواست قبلاً پردازش شده.", show_alert=True)
            return

        # چک کش مخصوص همین کیفیت (نه لزوماً "best") - بخش ۱۸+ هیچ‌وقت از کش نمی‌خونه
        cached = None
        if not is_adult_url(job.url):
            cache_hash = get_cache_hash(job.url, code, new_file_type.value)
            cached = await FileCacheCRUD.get_by_hash(session, cache_hash)

        if cached and cached.telegram_file_id:
            # اگه لینک مستقیم فعاله، باید بازم از کاربر بپرسیم که آیا لینک مستقیم
            # هم می‌خواد یا نه - چون فایل کش‌شده فقط file_id تلگرامه، روی دیسک
            # سرور نیست، پس اگه بی‌سوال مستقیم بفرستیمش، هیچ‌وقت گزینه‌ی لینک
            # مستقیم به این کاربر نشون داده نمی‌شه (باگی که قبلاً وجود داشت).
            if settings.DIRECT_LINK_ENABLED:
                await callback.answer()
                quality_label = QUALITY_LABELS.get(code) or html.escape(str(code))
                cached_link_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="✅ بله، لینک مستقیم هم بده", callback_data=f"dlinkc:{job_id}:{code}:1", style="success")],
                    [InlineKeyboardButton(text="فقط تو تلگرام بفرست", callback_data=f"dlinkc:{job_id}:{code}:0", style="primary")],
                    [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
                ])
                await callback.message.edit_text(
                    f"✅ کیفیت: {quality_label}\n\n"
                    f"🔗 این فایل قبلاً دانلود شده و از کش می‌فرستمش. "
                    f"علاوه بر آپلود در تلگرام، یه لینک دانلود مستقیم از سرور هم بهت بدم؟",
                    reply_markup=cached_link_keyboard
                )
                return

            # گیت لغو: اگه بین کلیک کیفیت و این‌جا لغو شده باشه DONE رد
            # می‌شه و فایل کش‌شده نباید ارسال شه
            if not await DownloadJobCRUD.update_status(
                session, job_id, DownloadStatus.DONE,
                file_type=new_file_type, selected_quality=code
            ):
                await callback.answer("این درخواست لغو شده بود.", show_alert=True)
                return
            await callback.answer()
            await _send_cached_file(callback.message, cached, requester=callback.from_user)
            try:
                await callback.message.delete()
            except Exception as e:
                logger.warning(f"حذف پیام وضعیت ناموفق بود: {e}")
            return

    await callback.answer()

    # اگه قابلیت لینک مستقیم روی سرور فعال باشه، قبل از شروع دانلود از کاربر
    # می‌پرسیم که آیا علاوه بر آپلود در تلگرام لینک دانلود مستقیم هم می‌خواد یا نه.
    # اگه غیرفعال باشه، مثل قبل مستقیم می‌ره سراغ دانلود.
    if settings.DIRECT_LINK_ENABLED:
        quality_label = QUALITY_LABELS.get(code) or html.escape(str(code))
        direct_link_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ بله، لینک مستقیم هم بده", callback_data=f"dlink:{job_id}:{code}:1", style="success")],
            [InlineKeyboardButton(text="فقط تو تلگرام بفرست", callback_data=f"dlink:{job_id}:{code}:0", style="primary")],
            [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
        ])
        await callback.message.edit_text(
            f"✅ کیفیت: {quality_label}\n\n"
            f"🔗 علاوه بر آپلود در تلگرام، یه لینک دانلود مستقیم از سرور هم بهت بدم؟",
            reply_markup=direct_link_keyboard
        )
        return

    await _start_download_job(callback.message.chat.id, callback.message.message_id, job_id, code, want_direct_link=False)


async def _maybe_start_or_ask_rename(
    chat_id: int, status_message_id: int, job_id: int, code: str,
    want_direct_link: bool, from_user_id: int
):
    """قبل از واقعاً استارت‌کردن دانلود، اگه کاربر تو /settings «نمایش گزینه‌ی
    تغییر نام» رو روشن کرده باشه، یه پرامپت تغییر نام نشون می‌ده؛ وگرنه
    مستقیم می‌ره سراغ _start_download_job (رفتار قبلی، بدون تغییر)."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        user = await UserCRUD.get_by_pk(session, job.user_id) if job else None
        show_rename = bool(user and user.show_rename_option)

    if not show_rename:
        await _start_download_job(chat_id, status_message_id, job_id, code, want_direct_link=want_direct_link)
        return

    want_int = 1 if want_direct_link else 0
    rename_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ تغییر نام فایل", callback_data=f"rn_ask:{job_id}:{code}:{want_int}", style="primary")],
        [InlineKeyboardButton(text="▶️ رد کن، اسم پیش‌فرض باشه", callback_data=f"rn_skip:{job_id}:{code}:{want_int}")],
        [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
    ])
    try:
        await bot.edit_message_text(
            "✏️ می‌خوای اسم فایل رو خودت انتخاب کنی؟",
            chat_id=chat_id, message_id=status_message_id,
            reply_markup=rename_keyboard,
        )
    except Exception as e:
        logger.warning(f"نمایش پرامپت تغییر نام برای job {job_id} ناموفق بود: {e}")
        await _start_download_job(chat_id, status_message_id, job_id, code, want_direct_link=want_direct_link)


@dp.callback_query(F.data.startswith("rn_ask:"))
async def rename_ask_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    _, job_id_str, code, want_str = callback.data.split(":", 3)
    job_id = int(job_id_str)
    want_direct_link = want_str == "1"

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return

    await callback.answer()
    if not _set_pending_rename(callback.from_user.id, {
        "job_id": job_id,
        "code": code,
        "status_chat_id": callback.message.chat.id,
        "status_message_id": callback.message.message_id,
        "want_direct_link": want_direct_link,
    }):
        await callback.answer("یه تغییرنام دیگه در جریانه؛ اول اونو کامل کن یا /cancel بزن.", show_alert=True)
        return
    skip_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ رد کن، اسم پیش‌فرض باشه", callback_data=f"rn_skip:{job_id}:{code}:{want_str}", style="primary")],
        [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
    ])
    await callback.message.edit_text(
        "✍️ اسم دلخواه فایل رو بفرست (فارسی یا انگلیسی؛ پسوند مثل .mp4 خودکار اضافه می‌شه).\n\n"
        "مثلاً: <code>فیلم من</code> یا <code>my_video</code>\n\n"
        "یا دکمه‌ی «رد کن» رو بزن تا با یه اسم پیش‌فرض بسازمش.",
        reply_markup=skip_keyboard
    )


@dp.callback_query(F.data.startswith("rn_skip:"))
async def rename_skip_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    _, job_id_str, code, want_str = callback.data.split(":", 3)
    job_id = int(job_id_str)
    want_direct_link = want_str == "1"

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return

    _pending_direct_link_name.pop(callback.from_user.id, callback.message.chat.id, None)
    await callback.answer()
    await _start_download_job(
        callback.message.chat.id, callback.message.message_id, job_id, code,
        want_direct_link=want_direct_link, direct_link_filename=None
    )


# کاربرهایی که منتظریم یه اسم دلخواه (فارسی/انگلیسی) برای لینک مستقیم بفرستن.
# مقدار: {"job_id": ..., "code": ..., "status_chat_id": ..., "status_message_id": ...}
_pending_direct_link_name = _PendingMap()

# مثل بالا، ولی مخصوص فایل‌هایی که کاربر خودش مستقیم به بات فرستاده (نه لینک).
# مقدار: {"job_id": ...}
_pending_upload_direct_link_name = _PendingMap()


def _set_pending_rename(user_id: int, pending: dict) -> bool:
    """ست کردن state انتظارِ «اسم دلخواه فایل» برای یه کاربر.

    اگه کاربر از قبل برای یه job دیگه تو حالت انتظارِ اسم باشه، dict قبلی
    overwrite می‌شد و اون job برای همیشه بدون dispatch یتیم می‌موند. False
    برمی‌گردونه تا caller بهش بگه اول اون درخواست رو کامل کنه یا /cancel بزنه."""
    existing = _pending_direct_link_name.get(user_id)
    if existing and existing.get("job_id") != pending.get("job_id"):
        return False
    _pending_direct_link_name.set(user_id, pending.get("status_chat_id"), pending)
    return True


@dp.callback_query(F.data.startswith("dlink:"))
async def direct_link_choice_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    _, job_id_str, code, want_str = callback.data.split(":", 3)
    job_id = int(job_id_str)
    want_direct_link = want_str == "1"

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
        if job.status not in (DownloadStatus.PENDING, DownloadStatus.DETECTING):
            await callback.answer("این درخواست قبلاً پردازش شده.", show_alert=True)
            return
    if not await _assert_callback_can_download(callback, job):
        return

    await callback.answer()

    if not want_direct_link:
        await _start_download_job(callback.message.chat.id, callback.message.message_id, job_id, code, want_direct_link=False)
        return

    # اگه لینک مستقیم خواسته، قبل از دانلود ازش یه اسم انگلیسی می‌خوایم تا
    # لینک نهایی تمیز باشه (نه پر از %DB%... به‌خاطر اسم فارسی)
    if not _set_pending_rename(callback.from_user.id, {
        "job_id": job_id,
        "code": code,
        "status_chat_id": callback.message.chat.id,
        "status_message_id": callback.message.message_id,
        "want_direct_link": True,
    }):
        await callback.answer("یه تغییرنام دیگه در جریانه؛ اول اونو کامل کن یا /cancel بزن.", show_alert=True)
        return
    skip_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ رد کن، اسم پیش‌فرض باشه", callback_data=f"dlink_skip:{job_id}:{code}", style="primary")],
        [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
    ])
    await callback.message.edit_text(
        "✍️ اسم دلخواه فایل رو بفرست (فارسی یا انگلیسی؛ پسوند مثل .mp4 خودکار اضافه می‌شه).\n\n"
        "مثلاً: <code>فیلم من</code> یا <code>my_video</code>\n\n"
        "یا دکمه‌ی «رد کن» رو بزن تا با یه اسم پیش‌فرض بسازمش.",
        reply_markup=skip_keyboard
    )


@dp.callback_query(F.data.startswith("dlinkc:"))
async def direct_link_cached_choice_callback(callback: CallbackQuery):
    """مثل direct_link_choice_callback ولی برای حالتی که فایل از کش تلگرام
    جواب می‌ده. اگه کاربر «نه» بزنه، همون فایل کش‌شده مستقیم فرستاده می‌شه
    (بدون دانلود دوباره). اگه «بله» بزنه، چون فایل کش‌شده روی دیسک سرور
    نیست (فقط file_id تلگرامه)، برای ساختن لینک مستقیم باید واقعاً از منبع
    اصلی (اینستاگرام/...) دوباره دانلود بشه - یعنی از همون مسیر دانلود
    معمولی (نه از کش) رد می‌شه."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD, FileCacheCRUD
    from utils.cache_key import get_cache_hash

    _, job_id_str, code, want_str = callback.data.split(":", 3)
    job_id = int(job_id_str)
    want_direct_link = want_str == "1"

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
        if job.status not in (DownloadStatus.PENDING, DownloadStatus.DETECTING):
            await callback.answer("این درخواست قبلاً پردازش شده.", show_alert=True)
            return
        if not await _assert_callback_can_download(callback, job):
            return

        if not want_direct_link:
            cache_hash = get_cache_hash(job.url, code, job.file_type.value if job.file_type else None)
            cached = await FileCacheCRUD.get_by_hash(session, cache_hash)
            if not cached or not cached.telegram_file_id:
                # کش بین این دو کلیک از بین رفته - برو مسیر دانلود عادی
                await callback.answer()
                await _start_download_job(callback.message.chat.id, callback.message.message_id, job_id, code, want_direct_link=False)
                return

            if not await DownloadJobCRUD.update_status(session, job_id, DownloadStatus.DONE):
                await callback.answer("این درخواست لغو شده بود.", show_alert=True)
                return
            await callback.answer()
            await _send_cached_file(callback.message, cached, requester=callback.from_user)
            try:
                await callback.message.delete()
            except Exception as e:
                logger.warning(f"حذف پیام وضعیت ناموفق بود: {e}")
            return

    await callback.answer()

    # برای گرفتن لینک مستقیم، اسم دلخواه رو می‌پرسیم - دقیقاً مثل مسیر عادی.
    # ادامه‌ش (dlink_skip یا پیام متنیِ اسم) خودش می‌ره سراغ _start_download_job
    # که یه دانلود واقعی (نه از کش) انجام می‌ده تا فایل واقعی روی دیسک باشه.
    if not _set_pending_rename(callback.from_user.id, {
        "job_id": job_id,
        "code": code,
        "status_chat_id": callback.message.chat.id,
        "status_message_id": callback.message.message_id,
        "want_direct_link": True,
    }):
        await callback.answer("یه تغییرنام دیگه در جریانه؛ اول اونو کامل کن یا /cancel بزن.", show_alert=True)
        return
    skip_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ رد کن، اسم پیش‌فرض باشه", callback_data=f"dlink_skip:{job_id}:{code}", style="primary")],
        [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")],
    ])
    await callback.message.edit_text(
        "✍️ اسم دلخواه فایل رو بفرست (فارسی یا انگلیسی؛ پسوند مثل .mp4 خودکار اضافه می‌شه).\n\n"
        "مثلاً: <code>فیلم من</code> یا <code>my_video</code>\n\n"
        "یا دکمه‌ی «رد کن» رو بزن تا با یه اسم پیش‌فرض بسازمش.",
        reply_markup=skip_keyboard
    )


@dp.callback_query(F.data.startswith("dlink_skip:"))
async def direct_link_skip_name_callback(callback: CallbackQuery):
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    _, job_id_str, code = callback.data.split(":", 2)
    job_id = int(job_id_str)
    # چک مالکیت - بدون این، هر کسی با حدس job_id می‌تونست دانلودِ (و لینک
    # مستقیمِ) درخواست کاربر دیگه‌ای رو شروع کنه
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
        if not job:
            await callback.answer("این درخواست پیدا نشد.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    if not await _assert_callback_can_download(callback, job):
        return
    _pending_direct_link_name.pop(callback.from_user.id, callback.message.chat.id, None)
    await callback.answer()
    await _start_download_job(callback.message.chat.id, callback.message.message_id, job_id, code, want_direct_link=True, direct_link_filename=None)


@dp.callback_query(F.data.startswith("updlink_skip:"))
async def upload_direct_link_skip_callback(callback: CallbackQuery):
    """کاربر روی «رد کن، اسم پیش‌فرض باشه» زد - مخصوص فایل‌های مستقیم آپلودشده."""
    _, job_id_str = callback.data.split(":", 1)
    job_id = int(job_id_str)
    if not await _assert_callback_can_download(callback):
        return
    pending = _pending_upload_direct_link_name.pop(callback.from_user.id, callback.message.chat.id, None)
    await callback.answer()

    if not pending or pending.get("job_id") != job_id:
        await callback.message.edit_text("⚠️ این درخواست منقضی شده. فایل رو دوباره بفرست.")
        return

    await _start_upload_direct_link_job(pending, direct_link_filename=None)


@dp.callback_query(F.data.startswith("dl_renew:"))
async def cb_renew_direct_link(callback: CallbackQuery):
    """تمدید انقضای یه لینک دانلود مستقیم فعال - هم expiry تو دیتابیس آپدیت
    می‌شه هم خودِ پیام (که زمان باقی‌مونده رو نشون می‌ده) ادیت می‌شه، نه فقط
    یه پیام popup که با بسته‌شدنش دیگه معلوم نیست چقدر زمان مونده."""
    from datetime import datetime, timedelta
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    token = callback.data.split(":", 1)[1]
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
        if not job or not job.direct_link_token:
            await callback.answer("این لینک دیگه معتبر نیست یا منقضی شده.", show_alert=True)
            return
        # چک مالکیت - بدون این، هر کسی که پیام لینک رو ببینه (مثلاً تو گروه)
        # یا callback جعل کنه می‌تونست لینک/فایل کاربر دیگه رو تمدید کنه
        if not await _assert_job_owner(session, job, callback):
            return
        if is_adult_url(job.url):
            # ۱۸+: لینک کوتاه‌عمر و یک‌بار مصرفه؛ تمدید نداره
            await callback.answer("لینک‌های ۱۸+ تمدید نمی‌شن.", show_alert=True)
            return
        new_expiry = datetime.utcnow() + timedelta(seconds=settings.DIRECT_LINK_EXPIRE_SECONDS)
        job = await DownloadJobCRUD.renew_direct_link(session, job.id, new_expiry)

    hours = settings.DIRECT_LINK_EXPIRE_SECONDS // 3600
    if callback.message and job and job.direct_link_url:
        try:
            await callback.message.edit_text(
                f"🔗 <b>لینک دانلود مستقیم:</b>\n<code>{html.escape(job.direct_link_url)}</code>\n\n"
                f"⏳ این لینک تا <b>{hours} ساعت</b> دیگه معتبره.",
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=callback.message.reply_markup,
            )
        except Exception as e:
            logger.warning(f"ادیت پیام لینک مستقیم بعد از تمدید (token={token}) ناموفق بود: {e}")
    await callback.answer(f"✅ لینک برای {hours} ساعت دیگه تمدید شد.")


@dp.callback_query(F.data.startswith("dl_stats:"))
async def cb_direct_link_stats(callback: CallbackQuery):
    """نمایش تعداد بازدید/دانلود یه لینک مستقیم."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    token = callback.data.split(":", 1)[1]
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
        if not job:
            await callback.answer("اطلاعاتی پیدا نشد (شاید لینک منقضی شده).", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    await callback.answer(f"📊 تعداد بار دانلود: {job.direct_link_hit_count or 0}", show_alert=True)


@dp.callback_query(F.data.startswith("dl_qr:"))
async def cb_direct_link_qr(callback: CallbackQuery):
    """ساخت و ارسال QR کد برای یه لینک دانلود مستقیم."""
    import io
    import qrcode
    from aiogram.types import BufferedInputFile
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    token = callback.data.split(":", 1)[1]
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
        if not job or not job.direct_link_url:
            await callback.answer("این لینک دیگه معتبر نیست.", show_alert=True)
            return
        if not await _assert_job_owner(session, job, callback):
            return
    await callback.answer()

    img = qrcode.make(job.direct_link_url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    await callback.message.answer_photo(
        BufferedInputFile(buf.read(), filename="qr.png"),
        caption="📷 برای دانلود مستقیم اسکن کن.",
    )


@dp.callback_query(F.data.startswith("dl_delete:"))
async def cb_delete_direct_link(callback: CallbackQuery):
    """حذف دستیِ فوریِ فایلِ لینک مستقیم از روی سرور (زودتر از انقضای خودکار).

    کاربر بعد از اینکه دانلودش تموم شد، زیر همون پیام لینک این دکمه رو
    می‌زنه: فایل واقعی از دیسک (DIRECT_LINK_DIR/token) پاک می‌شه، رکورد تو
    دیتابیس clear می‌شه، و پیام ادیت می‌شه که دیگه لینک/دکمه‌ها فعال نیستن."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD
    from utils.direct_links import delete_direct_link

    token = callback.data.split(":", 1)[1]
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_direct_link_token(session, token)
        if not job or not job.direct_link_token:
            await callback.answer("این لینک قبلاً حذف شده یا منقضی شده.", show_alert=True)
            return
        # چک مالکیت - حذف فایل از سرور تخریبیه؛ هر کسی که پیام رو می‌بینه
        # (گروه) یا callback جعل می‌کنه نباید بتونه فایل کاربر دیگه رو حذف کنه
        if not await _assert_job_owner(session, job, callback):
            return
        await DownloadJobCRUD.clear_direct_link(session, job.id)

    delete_direct_link(token)

    if callback.message:
        try:
            await callback.message.edit_text(
                "🗑 فایل از روی سرور حذف شد. لینک دیگه کار نمی‌کنه.",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.warning(f"ادیت پیام بعد از حذف دستی لینک مستقیم (token={token}) ناموفق بود: {e}")
    await callback.answer("✅ فایل حذف شد.")


async def _prompt_upload_direct_link(message: types.Message, media, file_type: FileType):
    """
    وقتی کاربر مستقیم یه فایل/ویدیو/... (نه لینک) به بات می‌فرسته و
    DIRECT_LINK_ENABLED فعاله: یه job می‌سازه و مثل مسیر لینک‌ها، اول یه اسم
    انگلیسی دلخواه برای لینک مستقیم می‌پرسه (یا رد کردن/پیش‌فرض).
    """
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD, BotConfigCRUD

    # اگه کاربر برای یه فایل قبلی هنوز تو حالت انتظارِ «اسم دلخواه» باشه،
    # ورود جدید overwrite می‌شد و job قبلی بدون dispatch یتیم می‌موند.
    if message.from_user.id in _pending_upload_direct_link_name:
        await message.reply(
            "یکی یکی 😅 اول اسم فایل قبلی رو بفرست، یا با /cancel لغوش کن، "
            "بعد فایل بعدی رو بفرست."
        )
        return

    async with async_session_maker() as session:
        bot_enabled = await BotConfigCRUD.get_bool(session, "bot_enabled", True)
        disk_state = await BotConfigCRUD.get(session, "disk_space_state") or "ok"
        banned_row = await UserCRUD.get_by_id(session, message.from_user.id)
    if banned_row and banned_row.is_banned and not _is_admin(message.from_user.id):
        await message.reply("⛔️ دسترسی‌ات به این بات محدود شده.")
        return
    if not bot_enabled and not _is_admin(message.from_user.id):
        return
    if disk_state == "critical" and not _is_admin(message.from_user.id):
        # نگهبان دیسک - آپلود مستقیم هم یه کپی کامل فایل روی دیسک می‌سازه
        await message.reply(
            "💾 فضای ذخیره‌سازی سرور تقریباً پر شده و ساخت لینک جدید موقتاً بسته‌ست.\n"
            "لطفاً چند ساعت دیگه دوباره امتحان کن."
        )
        return

    file_id = media.file_id
    file_unique_id = media.file_unique_id
    file_size = getattr(media, "file_size", None)

    default_ext = {
        FileType.VIDEO: ".mp4",
        FileType.AUDIO: ".mp3",
        FileType.VIDEO_NOTE: ".mp4",
        FileType.PHOTO: ".jpg",
        FileType.DOCUMENT: "",
    }.get(file_type, "")
    file_name = getattr(media, "file_name", None) or f"upload_{file_unique_id}{default_ext}"

    async with async_session_maker() as session:
        max_size = await BotConfigCRUD.get_int(session, "max_file_size_mb", settings.MAX_FILE_SIZE_MB)
    if file_size and (file_size / (1024 * 1024)) > max_size:
        await message.reply(
            f"📦 حجم این فایل بیشتر از سقف مجاز (<b>{max_size} مگابایت</b>) هست."
        )
        return

    # رزرو اتمیک سقف آپلود روزانه (چک + ساخت job زیر قفل سهمیه)
    job, limit_text = await _reserve_job(
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        full_name=message.from_user.first_name or "کاربر",
        upload=True,
        chat_id=message.chat.id,
        message_id=message.message_id,
        url=f"telegram-upload://{file_unique_id}",
        detected_site="telegram_upload",
        file_type=file_type,
        title=file_name,
        file_size_mb=(file_size / (1024 * 1024)) if file_size else None,
    )
    if job is None:
        await message.reply(limit_text)
        return

    status_msg = await message.reply(
        "✍️ اسم دلخواه فایل رو بفرست (فارسی یا انگلیسی؛ پسوند خودکار اضافه می‌شه).\n\n"
        "مثلاً: <code>فایل من</code> یا <code>my_file</code>\n\n"
        "یا دکمه‌ی «رد کن» رو بزن تا با یه اسم پیش‌فرض بسازمش.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⏭ رد کن، اسم پیش‌فرض باشه", callback_data=f"updlink_skip:{job.id}", style="primary")],
            [InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job.id}", style="danger")],
        ])
    )

    async with async_session_maker() as session:
        await DownloadJobCRUD.update_status(
            session, job.id, DownloadStatus.PENDING,
            status_message_id=status_msg.message_id,
        )

    _pending_upload_direct_link_name.set(message.from_user.id, message.chat.id, {
        "job_id": job.id,
        "file_id": file_id,
        "status_chat_id": message.chat.id,
        "status_message_id": status_msg.message_id,
    })


async def _start_upload_direct_link_job(pending: dict, direct_link_filename: str | None):
    """بعد از قطعی‌شدن اسم دلخواه (یا رد کردنش)، واقعاً دانلود فایل از تلگرام
    و ساخت لینک مستقیم رو به صف celery می‌فرسته."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    job_id = pending["job_id"]
    file_id = pending["file_id"]
    chat_id = pending["status_chat_id"]
    status_message_id = pending["status_message_id"]

    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
    if not job:
        return
    reason = await _job_download_block_reason(job)
    if reason:
        try:
            await bot.edit_message_text(reason, chat_id=chat_id, message_id=status_message_id)
        except Exception:
            pass
        return

    cancel_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")
    ]])
    try:
        await bot.edit_message_text(
            "<i>🔄 در حال دریافت فایل از تلگرام...</i>",
            chat_id=chat_id, message_id=status_message_id,
            reply_markup=cancel_keyboard
        )
    except Exception as e:
        logger.warning(f"ویرایش پیام وضعیت برای job {job_id} ناموفق بود: {e}")

    async with async_session_maker() as session:
        # ادعای اتمیک - همون استدلال _start_download_job (دابل‌کلیک/لغو همزمان)
        claimed = await DownloadJobCRUD.claim_for_processing(
            session, job_id,
            from_statuses=(DownloadStatus.PENDING, DownloadStatus.DETECTING),
            to_status=DownloadStatus.DOWNLOADING,
            want_direct_link=True,
            direct_link_filename=direct_link_filename,
        )
    if not claimed:
        return

    result = download_uploaded_file.delay(job_id, file_id)
    async with async_session_maker() as session:
        await DownloadJobCRUD.set_celery_task_id(session, job_id, result.id)


async def _start_download_job(
    chat_id: int, status_message_id: int, job_id: int, code: str,
    want_direct_link: bool, direct_link_filename: str | None = None
):
    """بعد از قطعی‌شدن کیفیت (و در صورت فعال بودن، انتخاب لینک مستقیم + اسم دلخواه)،
    وضعیت رو نهایی می‌کنه و دانلود رو واقعاً به صف celery می‌فرسته.
    مشترکِ بین مسیر «لینک مستقیم غیرفعاله»، «رد کردن اسم» و «اسم دلخواه فرستاده شد» -
    این آخری از یه پیام متنیِ معمولی میاد (نه callback)، برای همین chat_id/message_id
    رو جدا می‌گیریم تا هم از callback.message هم از پیام متنی صدا زده بشه."""
    from db.session import async_session_maker
    from db.crud import DownloadJobCRUD

    # گیت بن/خاموشی/۱۸+ در نقطه‌ی شروع: همه‌ی مسیرها (کیفیت/اسم دلخواه/
    # رد کردن اسم) از این‌جا رد می‌شن، پس دکمه‌ی قدیمی هم نمی‌تونه دورش بزنه
    async with async_session_maker() as session:
        job = await DownloadJobCRUD.get_by_id(session, job_id)
    if not job:
        return False
    reason = await _job_download_block_reason(job)
    if reason:
        try:
            await bot.edit_message_text(reason, chat_id=chat_id, message_id=status_message_id)
        except Exception:
            pass
        return False

    # ادعای اتمیک اول - اگه شکست بخوره (دابل‌کلیک/لغو همزمان)، پیام وضعیت هم
    # نباید ادیت بشه چون dispatch‌ای در کار نیست.
    async with async_session_maker() as session:
        claimed = await DownloadJobCRUD.claim_for_processing(
            session, job_id,
            from_statuses=(DownloadStatus.PENDING, DownloadStatus.DETECTING),
            to_status=DownloadStatus.DOWNLOADING,
            want_direct_link=want_direct_link,
            direct_link_filename=direct_link_filename,
        )
    if not claimed:
        return False

    # code از callback_data میاد (قابل جعل) - قبل از گذاشتن تو پیام HTML escape
    quality_label = QUALITY_LABELS.get(code) or html.escape(str(code))
    cancel_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ لغو", callback_data=f"cancel_dl:{job_id}", style="danger")
    ]])

    # اگه هم‌زمان چندتا دانلود دیگه (از هر کاربری) تو صف/در حال پردازشن،
    # به‌جای این‌که کاربر فکر کنه بات گیر کرده، جایگاهش تو صف رو نشونش می‌دیم.
    # (سقف واقعی هم‌زمانی رو worker/concurrency.py با MAX_CONCURRENT_DOWNLOADS
    # اجرا می‌کنه؛ این فقط یه نمایش شفاف از همون وضعیته.)
    queue_line = ""
    try:
        async with async_session_maker() as _qsession:
            active_count = await DownloadJobCRUD.count_active(_qsession)
        if active_count > 1:
            queue_line = f"\n🔢 <i>تو صف: {active_count} دانلود در جریانه...</i>"
    except Exception as e:
        logger.warning(f"شمارش صف برای job {job_id} ناموفق بود: {e}")

    try:
        await bot.edit_message_text(
            f"✅ کیفیت: {quality_label}\n\n<i>🔄 در حال دانلود...</i>{queue_line}",
            chat_id=chat_id, message_id=status_message_id,
            reply_markup=cancel_keyboard
        )
    except Exception as e:
        logger.warning(f"ویرایش پیام وضعیت برای job {job_id} ناموفق بود: {e}")

    result = download_file.delay(job_id, code)
    async with async_session_maker() as session:
        # فقط celery_task_id ست می‌شه (بدون دست‌زدن به status) تا وضعیتی که
        # ورکر ممکنه همزمان ست کرده برگردونده نشه.
        await DownloadJobCRUD.set_celery_task_id(session, job_id, result.id)
    return True


# ⚠️ باید بعد از همه‌ی هندلرهای کالبک ثبت بشه: دکمه‌ی قدیمی/ناشناخته‌ای که
# هیچ هندلری نداره (از پیام‌های قبل از آپدیت بات) وگرنه بی‌جواب می‌مونه و
# دکمه تو تلگرام می‌چرخه.
@dp.callback_query()
async def unknown_callback(callback: CallbackQuery):
    await callback.answer(
        "⚠️ این دکمه دیگه معتبر نیست. /start رو دوباره بزن.", show_alert=True)


@dp.message()
async def handle_other(message: types.Message):
    # تو گروه‌ها آدم‌ها مدام عکس/ویدیو/فایل بی‌ربط به بات رد و بدل می‌کنن؛
    # اگه به همه‌شون جواب بدیم مزاحم و اسپم می‌شه. این پیام فقط تو چت خصوصی
    # (جایی که واقعاً داریم با خودِ بات صحبت می‌کنیم) معنی داره.
    if message.chat.type != "private":
        return

    # اگه کاربر مستقیم یه فایل/ویدیو/صدا/... به بات بفرسته (نه لینک) و
    # قابلیت لینک مستقیم فعال باشه، همون فایل رو از تلگرام می‌گیریم و
    # به‌جاش یه لینک دانلود مستقیمِ چندساعته (DIRECT_LINK_EXPIRE_SECONDS)
    # بهش می‌دیم - قبلاً این حالت فقط رد می‌شد.
    media_map = [
        (message.video, FileType.VIDEO),
        (message.document, FileType.DOCUMENT),
        (message.audio, FileType.AUDIO),
        (message.voice, FileType.AUDIO),
        (message.video_note, FileType.VIDEO_NOTE),
        (message.animation, FileType.VIDEO),
        (message.photo[-1] if message.photo else None, FileType.PHOTO),
    ]
    media, file_type = next(((m, ft) for m, ft in media_map if m), (None, None))

    if media:
        if not settings.DIRECT_LINK_ENABLED:
            await message.reply(
                "ℹ️ لطفا <b>لینک</b> یا <b>URL</b> ارسال کنید، نه فایل!"
            )
            return
        await _prompt_upload_direct_link(message, media, file_type)


async def set_bot_commands():
    commands = [
        BotCommand(command="start", description="شروع"),
        BotCommand(command="help", description="راهنما"),
        BotCommand(command="settings", description="⚙️ تنظیمات شخصی"),
        BotCommand(command="history", description="📋 تاریخچه دانلودهای من"),
        BotCommand(command="set_thumb", description="🖼 تنظیم thumbnail دلخواه"),
    ]
    await bot.set_my_commands(commands)

    # دستورات مدیریتی فقط توی منوی خودِ ادمین‌ها دیده بشه، نه بقیه‌ی کاربرها
    if settings.ADMIN_IDS:
        from aiogram.types import BotCommandScopeChat
        admin_commands = commands + [
            BotCommand(command="stats", description="📊 آمار بات"),
            BotCommand(command="topsites", description="🌐 پرکاربردترین سایت‌ها + دامنه‌های ناشناس"),
            BotCommand(command="userinfo", description="👤 اطلاعات و سایت‌های یه کاربر خاص"),
            BotCommand(command="ban", description="🚫 بن کاربر"),
            BotCommand(command="unban", description="✅ رفع بن کاربر"),
            BotCommand(command="broadcast", description="📢 پیام همگانی به کاربرها"),
            BotCommand(command="cancel", description="✖️ لغو حالت انتظار در جریان"),
            BotCommand(command="admin", description="🛠 پنل ادمین"),
            BotCommand(command="maintenance", description="🔧 حالت تعمیر (روشن/خاموش)"),
            BotCommand(command="setlimit", description="🔢 سقف دانلود روزانه"),
            BotCommand(command="premium", description="⭐️ پرمیوم کردن کاربر"),
            BotCommand(command="unpremium", description="➖ برداشتن پرمیوم"),
            BotCommand(command="support", description="📮 پیام‌های پشتیبانی دیده‌نشده"),
            BotCommand(command="adult", description="🔞 بخش ۱۸+ (روشن/خاموش)"),
            BotCommand(command="toggle", description="🔌 روشن/خاموش کردن بات"),
            BotCommand(command="maxsize", description="⚙️ تنظیم سقف حجم فایل"),
            BotCommand(command="texts", description="✏️ ویرایش متن‌های بات"),
            BotCommand(command="emoji", description="🎨 مدیریت ایموجی‌های پرمیوم"),
            BotCommand(command="forcejoin", description="📢 مدیریت عضویت اجباری"),
            BotCommand(command="selfdestruct", description="💣 مدیریت خودتخریب فایل"),
        ]
        for admin_id in settings.ADMIN_IDS:
            try:
                await bot.set_my_commands(
                    admin_commands,
                    scope=BotCommandScopeChat(chat_id=admin_id)
                )
            except Exception as e:
                logger.warning(f"تنظیم منوی ادمین برای {admin_id} ناموفق بود: {e}")


async def _check_instagram_cookie_freshness():
    """
    قبلاً این تابع فقط سنِ فایل کوکی رو چک می‌کرد - فرض غلطی که با یه کوکی
    ۲روزه‌ی مرده رد شد. حالا واقعاً سشن رو با اینستاگرام تست می‌کنه
    (utils.instagram_downloader.check_cookie_health) تا سر بالا اومدن بات
    بفهمیم سالمه یا نه، نه فقط حدس بزنیم.
    """
    if not settings.INSTAGRAM_COOKIE_FILE:
        return
    from utils.instagram_downloader import check_cookie_health

    from utils.ig_pool import pool_files

    _pool = pool_files()
    if not _pool:
        warning = (
            "🍪 هیچ فایل کوکی اینستاگرام با sessionid پیدا نشد "
            "(instagram.txt یا cookies.txt)؛ دانلودهای نیازمند لاگین کار نمی‌کنن."
        )
        logger.warning(warning)
        for admin_id in settings.ADMIN_IDS:
            try:
                await bot.send_message(admin_id, warning)
            except Exception as e:
                logger.warning(f"ارسال هشدار کوکی اینستاگرام به ادمین {admin_id} ناموفق بود: {e}")
        return
    for _path in _pool:
        healthy, detail = await check_cookie_health(_path)
        if not healthy:
            warning = f"🍪 کوکی اینستاگرام ({os.path.basename(_path)}) سالم نیست: {detail}"
            logger.warning(warning)
            for admin_id in settings.ADMIN_IDS:
                try:
                    await bot.send_message(admin_id, warning)
                except Exception as e:
                    logger.warning(f"ارسال هشدار کوکی اینستاگرام به ادمین {admin_id} ناموفق بود: {e}")


# کد خروج «تنظیمات غلط» (EX_CONFIG): سرویس systemd با RestartPreventExitStatus=78
# دیگه ری‌استارتش نمی‌کنه و nightnote status دلیلش رو از نشانگر زیر نشون می‌ده.
INVALID_TOKEN_EXIT_CODE = 78


def _token_marker():
    from pathlib import Path as _P

    return _P(settings.DATA_DIR or ".") / ".token_invalid"


async def _exit_invalid_token():
    """تلگرام توکن رو رد کرد (401): پیام روشن فارسی + خروج بدون حلقه‌ی ری‌استارت."""
    via = "Local Bot API" if settings.USE_LOCAL_BOT_API_SERVER else "api.telegram.org"
    msg = (
        "❌ تلگرام توکن بات رو قبول نکرد (401 Unauthorized از "
        f"{via}). توکن اشتباهه یا از @BotFather عوض/revoke شده. "
        "BOT_TOKEN رو درست کن: «nightnote config» (یا دوباره همون دستور نصب با --reconfigure) "
        "بعد «nightnote restart»."
    )
    if settings.USE_LOCAL_BOT_API_SERVER:
        msg += (" اگه توکن مطمئناً درسته، ممکنه سرور محلی api_id/api_hash رو رد کرده باشه: "
                "جفت شخصی از my.telegram.org بذار.")
    logger.critical(msg)
    try:
        m = _token_marker()
        m.parent.mkdir(parents=True, exist_ok=True)
        m.write_text(msg + "\n", encoding="utf-8")
    except OSError:
        pass
    try:
        await bot.session.close()
    except Exception:
        pass
    raise SystemExit(INVALID_TOKEN_EXIT_CODE)


async def main():
    logger.info("🚀 بات شروع می‌شود...")

    # هاست بدون دیسک دائمی (Hostless رایگان): دیتابیس + کوکی‌ها از اسنپ‌شات Redis (DB_SNAPSHOT=1)
    try:
        from utils import db_snapshot as _dbsnap
        _r = _dbsnap.restore()
        if _r != "skip":
            logger.info(f"اسنپ‌شات دیتابیس: {_r}")
    except Exception as e:
        logger.warning(f"برگردوندن اسنپ‌شات دیتابیس: {type(e).__name__}")

    # حالت سبک: تسک‌های Celery داخل همین پروسه (بدون worker/beat/Redis)
    from worker import lite as _lite
    _lite.install()
    try:
        from utils import lowmem as _lowmem

        if _lowmem.start_watchdog():
            _lowmem.log_mem("startup")
    except Exception as e:
        logger.warning(f"lowmem watchdog: {type(e).__name__}")

    global _bot_username
    if settings.USE_LOCAL_BOT_API_SERVER:
        # قبل از اولین استفاده از Local Bot API Server، بات باید یک بار از
        # سرور ابری logOut بشه (idempotent - با نشانگر فقط یک بار انجام می‌شه)
        from pathlib import Path as _Path
        from utils.local_bot_api import ensure_cloud_logout

        try:
            result = await ensure_cloud_logout(
                settings.BOT_TOKEN, settings.LOCAL_BOT_API_URL, _Path(settings.DATA_DIR)
            )
            if result == "failed":
                logger.error(
                    "Local Bot API Server بات رو نمی‌شناسه و logOut از سرور ابری هم ناموفق بود - "
                    f"آیا سرور محلی روی {settings.LOCAL_BOT_API_URL} بالاست؟"
                )
            elif result != "already":
                logger.info(f"logOut از سرور ابری تلگرام انجام شد ({result})")
        except Exception as e:
            logger.warning(f"چک logOut از سرور ابری ناموفق بود: {type(e).__name__}")
    try:
        me = await bot.get_me()
    except TelegramUnauthorizedError:
        await _exit_invalid_token()
    _bot_username = me.username
    _token_marker().unlink(missing_ok=True)
    logger.info(f"یوزرنیم بات: @{_bot_username}")

    try:
        await init_db()
        logger.info("✅ دیتابیس آماده شد")
        if _lite.enabled():
            # دانلودهای نیمه‌کاره‌ی قبل از ری‌استارت: FAILED + خبر به کاربر (نه نوار پیشرفت گیرکرده)
            try:
                from worker.tasks import recover_interrupted_jobs

                await recover_interrupted_jobs()
            except Exception as e:
                logger.warning(f"بازیابی جاب‌های نیمه‌کاره ناموفق: {type(e).__name__}")
    except Exception as e:
        logger.error(f"خطا در آماده‌سازی دیتابیس: {e}")
        return

    await set_bot_commands()
    try:
        from utils.ig_login import ensure_instagram_cookies
        await ensure_instagram_cookies(settings.INSTAGRAM_COOKIE_FILE or settings.COOKIES_FILE)
    except Exception as e:
        logger.warning(f"لاگین خودکار اینستاگرام: {type(e).__name__}")
    await _check_instagram_cookie_freshness()

    # صف آهنگ‌های NightNote Vault (jobهای Dash AI از Redis؛ داخل همین پروسه، سازگار با LITE_MODE)
    try:
        from worker import vault_jobs
        _vault_task = vault_jobs.start(bot)  # noqa: F841 - رفرنس نگه داشته می‌شه تا task جمع نشه
    except Exception as e:
        logger.warning(f"صف NightNote Vault شروع نشد: {type(e).__name__}")

    # ۱۸+: ردیف‌های قدیمیِ clear رو یه‌بار رمز کن (قانون حریم خصوصی)
    try:
        from db.session import async_session_maker as _asm
        from db.crud import DownloadJobCRUD as _DJC
        async with _asm() as _s:
            _n = await _DJC.seal_legacy_adult_rows(_s)
        if _n:
            logger.info(f"۱۸+: {_n} ردیف قدیمی رمز شد")
    except Exception as e:
        logger.warning(f"رمز ردیف‌های قدیمی ۱۸+ ناموفق: {type(e).__name__}")

    # اسنپ‌شات دوره‌ای دیتابیس تو Redis (DB_SNAPSHOT=1) + صف تست از راه دور (SELFTEST_QUEUE=1)
    _bg_tasks = []
    try:
        from utils import db_snapshot as _dbsnap
        _bg_tasks.append(asyncio.create_task(_dbsnap.loop()))
    except Exception as e:
        logger.warning(f"اسنپ‌شات دیتابیس شروع نشد: {type(e).__name__}")
    try:
        from bot import selftest as _selftest
        _bg_tasks.append(asyncio.create_task(_selftest.run(bot, dp, _start_download_job, _size_gate)))
        _bg_tasks.append(asyncio.create_task(_selftest.busy_loop()))
    except Exception as e:
        logger.warning(f"صف selftest شروع نشد: {type(e).__name__}")

    logger.info("🔄 polling شروع شد...")
    try:
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            skip_updates=False
        )
    except KeyboardInterrupt:
        logger.info("⏹️ بات متوقف شد")
    finally:
        try:
            from utils import db_snapshot as _dbsnap
            await asyncio.to_thread(_dbsnap.snapshot_now)
        except Exception:
            pass
        await close_db()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
