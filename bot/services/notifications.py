import logging
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from bot.database.database import session_factory
from bot.keyboards.admin import pending_request_keyboard, renewal_admin_keyboard
from bot.keyboards.user import reminder_actions_keyboard, waitlist_notification_keyboard
from bot.services.library import claim_waitlist_notifications, release_expired_waitlist_notifications

logger = logging.getLogger(__name__)


async def notify_admins(bot: Bot, admin_ids: set[int], text: str, request_id: int) -> None:
    for admin_id in admin_ids:
        try:
            await bot.send_message(
                admin_id,
                text,
                reply_markup=pending_request_keyboard(request_id),
            )
        except TelegramAPIError:
            logger.exception("Не вдалося надіслати заявку адміністратору %s", admin_id)


async def notify_student(bot: Bot, telegram_id: int, text: str) -> None:
    try:
        await bot.send_message(telegram_id, text)
    except TelegramAPIError:
        logger.exception("Не вдалося повідомити учня %s", telegram_id)


async def notify_renewal_admins(
    bot: Bot,
    admin_ids: set[int],
    text: str,
    request_id: int,
) -> None:
    for admin_id in admin_ids:
        try:
            await bot.send_message(
                admin_id,
                text,
                reply_markup=renewal_admin_keyboard(request_id),
            )
        except TelegramAPIError:
            logger.exception("Не вдалося надіслати заявку на продовження адміністратору %s", admin_id)


async def notify_waitlist_availability(bot: Bot, book_id: int) -> None:
    async with session_factory() as session:
        notifications = await claim_waitlist_notifications(session, book_id)
    for notification in notifications:
        try:
            await bot.send_message(
                notification["telegram_id"],
                f"🔔 Книга «{escape(notification['book_title'])}» знову доступна. "
                "Ви були серед перших у черзі. Примірник не резервується, тому подайте заявку якнайшвидше.",
                reply_markup=waitlist_notification_keyboard(book_id),
            )
        except TelegramAPIError:
            logger.exception("Не вдалося надіслати кнопку черги учню %s", notification["telegram_id"])


async def notify_return_issue(bot: Bot, admin_ids: set[int], text: str) -> int:
    delivered = 0
    for admin_id in admin_ids:
        try:
            await bot.send_message(admin_id, text)
            delivered += 1
        except TelegramAPIError:
            logger.exception("Не вдалося надіслати повідомлення про повернення адміністратору %s", admin_id)
    return delivered


async def process_waitlists(bot: Bot) -> None:
    async with session_factory() as session:
        book_ids = await release_expired_waitlist_notifications(session)
    for book_id in book_ids:
        await notify_waitlist_availability(bot, book_id)


def safe(value: str) -> str:
    return escape(value, quote=False)