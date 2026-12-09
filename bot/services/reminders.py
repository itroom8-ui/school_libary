import logging
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import select

from bot.database.database import session_factory
from bot.database.models import Borrowing, Book, User
from bot.keyboards.user import reminder_actions_keyboard

logger = logging.getLogger(__name__)


async def send_due_reminders(
    bot: Bot,
    timezone: str = "Europe/Kyiv",
    admin_ids: set[int] | None = None,
) -> None:
    today = datetime.now(ZoneInfo(timezone)).date()
    async with session_factory() as session:
        rows = (await session.execute(
            select(Borrowing, Book, User)
            .join(Book, Book.id == Borrowing.book_id)
            .join(User, User.id == Borrowing.user_id)
            .where(Borrowing.status == "active")
        )).all()
        overdue_rows = [
            (borrowing, book, user)
            for borrowing, book, user in rows
            if borrowing.due_date < today
        ]
        for borrowing, book, user in rows:
            if borrowing.due_date == today and not borrowing.reminder_due_sent:
                text = f"📚 Нагадування\nКнигу «{escape(book.title)}» потрібно повернути сьогодні, {borrowing.due_date:%d.%m.%Y}."
                flag = "reminder_due_sent"
            elif today < borrowing.due_date <= today.fromordinal(today.toordinal() + 3) and not borrowing.reminder_3d_sent:
                text = f"📚 Нагадування\nКнигу «{escape(book.title)}» потрібно повернути до {borrowing.due_date:%d.%m.%Y}."
                flag = "reminder_3d_sent"
            elif borrowing.due_date < today and not borrowing.reminder_overdue_sent:
                text = f"⚠️ Термін повернення книги «{escape(book.title)}» минув. Поверніть її якнайшвидше."
                flag = "reminder_overdue_sent"
            else:
                continue

            try:
                await bot.send_message(
                    user.telegram_id,
                    text,
                    reply_markup=reminder_actions_keyboard(borrowing.id),
                )
            except TelegramAPIError:
                logger.exception("Не вдалося надіслати нагадування учню %s", user.telegram_id)
                continue
            setattr(borrowing, flag, True)
        await session.commit()

    if admin_ids and overdue_rows:
        for admin_id in admin_ids:
            chunks = [overdue_rows[index:index + 10] for index in range(0, len(overdue_rows), 10)]
            for chunk_index, chunk in enumerate(chunks):
                heading = (
                    f"⚠️ <b>Прострочені книги: {len(overdue_rows)}</b>"
                    if chunk_index == 0 else "⚠️ <b>Продовження списку прострочень</b>"
                )
                lines = [heading]
                lines.extend(
                    f"\n• {escape(book.title[:100])} — {escape((user.full_name or 'Учень')[:60])} "
                    f"({escape((user.class_name or 'клас не вказано')[:20])}), термін був {borrowing.due_date:%d.%m.%Y}"
                    for borrowing, book, user in chunk
                )
                try:
                    await bot.send_message(admin_id, "\n".join(lines))
                except TelegramAPIError:
                    logger.exception("Не вдалося надіслати звіт про прострочення адміністратору %s", admin_id)