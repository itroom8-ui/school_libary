from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InputMediaPhoto, Message
from sqlalchemy import select

from bot.config import Settings
from bot.constants import BOOK_CATEGORIES
from bot.database.database import session_factory
from bot.database.models import Book, BookPhoto, BookWaitlist, ReadingCollection, User
from bot.keyboards.user import (
    BookCallback,
    CatalogCallback,
    ReadingCollectionCallback,
    WaitlistCallback,
    book_detail_keyboard,
    book_list_keyboard,
    catalog_category_keyboard,
    cancel_keyboard,
    filtered_book_list_keyboard,
    main_menu,
    reading_collection_books_keyboard,
    reading_collection_list_keyboard,
)
from bot.services.library import (
    LibraryError,
    NotFoundError,
    book_review_summary,
    join_waitlist,
    list_reading_collections,
    list_books,
    reading_collection_books,
    search_books,
)
from bot.states.forms import SearchForm

router = Router()


@router.message(F.text == "📚 Добірки")
async def show_reading_collections(message: Message) -> None:
    async with session_factory() as session:
        collections = await list_reading_collections(session)
    if not collections:
        await message.answer("Добірок читання поки немає.")
        return
    await message.answer(
        "📚 <b>Добірки читання</b>",
        reply_markup=reading_collection_list_keyboard(collections),
    )


@router.callback_query(ReadingCollectionCallback.filter())
async def reading_collection_callback(
    query: CallbackQuery,
    callback_data: ReadingCollectionCallback,
) -> None:
    if callback_data.action == "list":
        async with session_factory() as session:
            collections = await list_reading_collections(session)
        await query.answer()
        if query.message:
            if collections:
                await query.message.edit_text(
                    "📚 <b>Добірки читання</b>",
                    reply_markup=reading_collection_list_keyboard(collections),
                )
            else:
                await query.message.edit_text("Добірок читання поки немає.")
        return
    if callback_data.action not in {"open", "toggle"}:
        await query.answer("Невідома дія.", show_alert=True)
        return

    async with session_factory() as session:
        collection = await session.get(ReadingCollection, callback_data.collection_id)
        if collection is None or not collection.is_active:
            await query.answer("Добірку не знайдено.", show_alert=True)
            return
        title = collection.title
        description = collection.description
        books = await reading_collection_books(
            session,
            collection.id,
            available_only=callback_data.available_only,
        )

    book_lines = [
        f"• {escape(book.title)} · доступно {book.available_copies} з {book.total_copies}"
        for book in books
    ]
    text = f"📚 <b>{escape(title)}</b>"
    if description:
        text += f"\n{escape(description)}"
    if book_lines:
        text += "\n\n" + "\n".join(book_lines)
    else:
        text += "\n\nКниг за цим фільтром не знайдено."
    await query.answer()
    if query.message:
        await query.message.edit_text(
            text,
            reply_markup=reading_collection_books_keyboard(
                callback_data.collection_id,
                books,
                callback_data.available_only,
            ),
        )


async def show_book_list(target, page: int = 0) -> None:
    async with session_factory() as session:
        books, page, pages = await list_books(session, page)
    if not books:
        await target.answer("У каталозі поки немає книг.")
        return
    text = f"📖 <b>Книги бібліотеки</b> · сторінка {page + 1}/{pages}"
    keyboard = book_list_keyboard(books, page, pages)
    if isinstance(target, CallbackQuery):
        if target.message:
            await target.message.edit_text(text, reply_markup=keyboard)
    else:
        await target.answer(text, reply_markup=keyboard)


async def send_book(target, book_id: int, telegram_id: int) -> None:
    async with session_factory() as session:
        book = await session.get(Book, book_id)
        if book is None or not book.is_active:
            await target.answer("Цю книгу не знайдено в каталозі.")
            return
        title = escape(book.title)
        author = escape(book.author)
        description = escape(book.description) if book.description else "Опис відсутній."
        available = book.available_copies
        total = book.total_copies
        photo_file_id = book.photo_file_id
        photo_data = book.photo_data
        photo_extension = book.photo_extension or ".jpg"
        photos = list((await session.scalars(
            select(BookPhoto).where(BookPhoto.book_id == book_id).order_by(BookPhoto.position)
        )).all())
        waitlist_entry = await session.scalar(
            select(BookWaitlist.id)
            .join(User, User.id == BookWaitlist.user_id)
            .where(
                User.telegram_id == telegram_id,
                BookWaitlist.book_id == book_id,
                BookWaitlist.status.in_(("waiting", "notified")),
            )
        )
        average_rating, review_count, reviews = await book_review_summary(session, book_id)

    text = (
        f"📕 <b>{title}</b>\n\n"
        f"Автор: {author}\n\n"
        f"Категорія: {escape(book.category)}\n\n"
        f"Опис: {description}\n\n"
        f"Доступно: {available} з {total}"
    )
    if review_count:
        text += f"\n\n⭐ Оцінка: {average_rating:.1f}/5 · відгуків: {review_count}"
        for review, reviewer in reviews[:3]:
            reviewer_name = escape(reviewer.full_name or "Учень")
            text += f"\n\n{review.rating}⭐ · {reviewer_name}"
            if review.comment:
                text += f": {escape(review.comment)}"
    keyboard = book_detail_keyboard(book_id, available > 0, waitlist_entry is not None)
    if photos:
        if len(photos) == 1:
            await target.answer_photo(
                BufferedInputFile(photos[0].photo_data, filename=f"book-{book_id}-1{photos[0].photo_extension}")
            )
        else:
            await target.answer_media_group(
                media=[
                    InputMediaPhoto(
                        media=BufferedInputFile(photo.photo_data, filename=f"book-{book_id}-{index}{photo.photo_extension}"),
                    )
                    for index, photo in enumerate(photos, start=1)
                ]
            )
    elif photo_data:
        await target.answer_photo(
            BufferedInputFile(photo_data, filename=f"book-{book_id}{photo_extension}")
        )
    elif photo_file_id:
        await target.answer_photo(photo_file_id)
    if available == 0:
        text += "\n\n❌ Наразі всі примірники видані."
    await target.answer(text, reply_markup=keyboard)


@router.message(F.text == "📖 Книги")
async def books_menu(message: Message) -> None:
    await show_book_list(message)


@router.message(F.text == "🗂 Категорії")
async def categories_menu(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Оберіть категорію:", reply_markup=catalog_category_keyboard())


async def show_filtered_books(
    target,
    *,
    category_id: int,
    available_only: bool,
    page: int,
) -> None:
    if not 0 <= category_id <= len(BOOK_CATEGORIES):
        await target.answer("Невідома категорія.", show_alert=True)
        return
    category = BOOK_CATEGORIES[category_id - 1] if category_id else None
    async with session_factory() as session:
        books, page, pages = await list_books(
            session,
            page,
            category=category,
            available_only=available_only,
        )
    category_title = category or "Усі категорії"
    availability_title = " · лише доступні" if available_only else ""
    text = f"🗂 <b>{escape(category_title)}</b>{availability_title} · сторінка {page + 1}/{pages}"
    keyboard = filtered_book_list_keyboard(books, page, pages, category_id, available_only)
    if isinstance(target, CallbackQuery):
        if target.message:
            await target.message.edit_text(text if books else f"{text}\nКниг за цими фільтрами не знайдено.", reply_markup=keyboard)
    else:
        await target.answer(text if books else f"{text}\nКниг за цими фільтрами не знайдено.", reply_markup=keyboard)


@router.callback_query(CatalogCallback.filter())
async def catalog_callback(query: CallbackQuery, callback_data: CatalogCallback) -> None:
    if callback_data.action == "categories":
        await query.answer()
        if query.message:
            await query.message.edit_text("Оберіть категорію:", reply_markup=catalog_category_keyboard())
        return
    if callback_data.action not in {"select", "page", "toggle"}:
        await query.answer("Невідома дія.", show_alert=True)
        return
    await query.answer()
    await show_filtered_books(
        query,
        category_id=callback_data.category_id,
        available_only=callback_data.available_only,
        page=callback_data.page,
    )


@router.callback_query(BookCallback.filter())
async def book_callback(query: CallbackQuery, callback_data: BookCallback) -> None:
    await query.answer()
    if callback_data.action == "page":
        await show_book_list(query, callback_data.value)
    elif callback_data.action == "open":
        await send_book(query.message, callback_data.value, query.from_user.id)


@router.callback_query(WaitlistCallback.filter(F.action == "join"))
async def join_book_waitlist(query: CallbackQuery, callback_data: WaitlistCallback) -> None:
    try:
        async with session_factory() as session:
            position = await join_waitlist(
                session,
                telegram_user=query.from_user,
                book_id=callback_data.book_id,
            )
    except (LibraryError, NotFoundError) as error:
        await query.answer(str(error), show_alert=True)
        return
    await query.answer(f"Ви записані в чергу. Ваша позиція: {position}.", show_alert=True)
    if query.message:
        await query.message.edit_reply_markup(
            reply_markup=book_detail_keyboard(callback_data.book_id, False, True)
        )


@router.message(F.text == "🔎 Пошук книги")
async def start_search(message: Message, state: FSMContext) -> None:
    await state.set_state(SearchForm.query)
    await message.answer(
        "Введіть назву, автора або категорію книги:",
        reply_markup=cancel_keyboard(),
    )


@router.message(SearchForm.query, F.text)
async def search_result(message: Message, state: FSMContext, settings: Settings) -> None:
    query = message.text.strip()
    if not 2 <= len(query) <= 100:
        await message.answer("Запит має містити від 2 до 100 символів. Спробуйте ще раз.")
        return
    async with session_factory() as session:
        books = await search_books(session, query)
    await state.clear()
    if not books:
        await message.answer(
            "За цим запитом книг не знайдено.",
            reply_markup=main_menu(
                message.from_user.id in settings.admin_ids,
                message.from_user.id in settings.teacher_ids,
            ),
        )
        return
    await message.answer(
        f"🔎 Знайдено книг: {len(books)}",
        reply_markup=book_list_keyboard(books, 0, 1),
    )
    await message.answer(
        "Головне меню:",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )


@router.message(SearchForm.query)
async def search_non_text(message: Message) -> None:
    await message.answer("Надішліть пошуковий запит текстом або натисніть «❌ Скасувати».")