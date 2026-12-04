import asyncio
import logging
from collections import defaultdict
from html import escape
from io import BytesIO

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import select

from bot.config import Settings
from bot.database.database import session_factory
from bot.database.models import Book
from bot.services.library import (
    LibraryError,
    create_book_from_group,
    get_book_import_group,
    set_book_import_group,
)

router = Router()
logger = logging.getLogger(__name__)
_album_messages: dict[tuple[int, str], list[Message]] = defaultdict(list)
_album_tasks: dict[tuple[int, str], asyncio.Task] = {}


@router.message(Command("book_import_group"))
async def configure_book_import_group(message: Message, settings: Settings) -> None:
    if message.from_user is None or message.from_user.id not in settings.admin_ids:
        await message.answer("Цю команду може виконати лише адміністратор бота.")
        return
    if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
        await message.answer("Надішліть /book_import_group у групі для завантаження книг.")
        return

    bot_user = await message.bot.get_me()
    bot_member = await message.bot.get_chat_member(message.chat.id, bot_user.id)
    if bot_member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
        await message.answer("Спочатку зробіть бота адміністратором цієї групи.")
        return

    async with session_factory() as session:
        await set_book_import_group(session, message.chat.id)
    await message.answer(
        "✅ Групу налаштовано. Надсилайте фото з назвою в підписі. "
        "Для кількох фото надішліть їх одним альбомом і додайте назву до підпису."
    )


async def _finish_album(key: tuple[int, str], bot: Bot) -> None:
    try:
        await asyncio.sleep(1)
    except asyncio.CancelledError:
        return
    messages = sorted(_album_messages.pop(key, []), key=lambda message: message.message_id)
    _album_tasks.pop(key, None)
    if messages:
        await _import_messages(messages, bot)


async def _import_messages(messages: list[Message], bot: Bot) -> None:
    caption = next((message.caption.strip() for message in messages if message.caption and message.caption.strip()), "")
    response_message = messages[-1]
    if not caption:
        await response_message.answer("Додайте назву книги в підпис до фото або альбому.")
        return

    try:
        images = []
        for message in messages:
            if not message.photo:
                continue
            image = BytesIO()
            await bot.download(message.photo[-1].file_id, destination=image)
            images.append(image.getvalue())
        async with session_factory() as session:
            book_id = await create_book_from_group(session, title=caption, photos=images)
            book = await session.get(Book, book_id)
            title = escape(book.title if book else caption)
        await response_message.answer(
            f"✅ Додано до каталогу: <b>{title}</b> · фото: {len(images)} · примірників: 1"
        )
    except LibraryError as error:
        await response_message.answer(f"❌ {error}")
    except Exception:
        logger.exception("Не вдалося імпортувати книгу з групи %s", response_message.chat.id)
        await response_message.answer("❌ Не вдалося додати книгу. Перевірте фото й повторіть спробу.")


@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}), F.photo)
async def import_book_photo(message: Message, bot: Bot) -> None:
    async with session_factory() as session:
        group_id = await get_book_import_group(session)
    if message.chat.id != group_id:
        return

    if message.media_group_id:
        key = (message.chat.id, message.media_group_id)
        _album_messages[key].append(message)
        previous_task = _album_tasks.get(key)
        if previous_task:
            previous_task.cancel()
        _album_tasks[key] = asyncio.create_task(_finish_album(key, bot))
        return

    await _import_messages([message], bot)