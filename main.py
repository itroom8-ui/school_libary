import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from bot.config import Settings
from bot.database.database import init_database
from bot.handlers.admin import router as admin_router
from bot.handlers.book_import import router as book_import_router
from bot.handlers.books import router as books_router
from bot.handlers.requests import router as requests_router
from bot.handlers.student import router as student_router
from bot.handlers.teacher import router as teacher_router
from bot.handlers.user import router as user_router
from bot.services.reminders import send_due_reminders
from bot.services.notifications import process_waitlists
from bot.services.backups import scheduled_database_backup


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings()
    if not settings.admin_ids:
        raise ValueError("У .env потрібно вказати принаймні один ADMIN_IDS.")

    await init_database()
    bot = Bot(
        token=settings.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher()
    dispatcher.include_routers(
        book_import_router,
        admin_router,
        requests_router,
        books_router,
        student_router,
        teacher_router,
        user_router,
    )

    scheduler = AsyncIOScheduler(timezone=settings.timezone)
    scheduler.add_job(
        send_due_reminders,
        trigger="cron",
        hour=9,
        minute=0,
        args=[bot, settings.timezone, settings.admin_ids],
        id="book_due_reminders",
        replace_existing=True,
    )
    scheduler.add_job(
        process_waitlists,
        trigger="cron",
        hour=9,
        minute=5,
        args=[bot],
        id="book_waitlist_notifications",
        replace_existing=True,
    )
    scheduler.add_job(
        scheduled_database_backup,
        trigger="cron",
        hour=2,
        minute=0,
        args=[settings.database_url],
        id="database_backup",
        replace_existing=True,
    )
    scheduler.start()
    try:
        await dispatcher.start_polling(bot, settings=settings)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот зупинено.")