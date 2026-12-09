from html import escape
from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import BaseFilter, Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, Message
from sqlalchemy import func, select

from bot.config import Settings
from bot.constants import BOOK_CATEGORIES
from bot.database.database import session_factory
from bot.database.models import (
    AdminAuditLog,
    Book,
    BookRequest,
    BookReservation,
    BookSuggestion,
    Borrowing,
    RenewalRequest,
    User,
)
from bot.keyboards.admin import (
    AdminCallback,
    BorrowingCallback,
    CategorySelectCallback,
    RenewalAdminCallback,
    ReadingCollectionAdminCallback,
    RequestAdminCallback,
    admin_book_actions,
    admin_book_list,
    admin_menu,
    borrowing_keyboard,
    category_select_keyboard,
    renewal_admin_keyboard,
    reading_collection_picker,
)
from bot.keyboards.user import (
    BookReservationAdminCallback,
    BookSuggestionAdminCallback,
    book_reservation_admin_keyboard,
    book_suggestion_admin_keyboard,
    cancel_keyboard,
    main_menu,
)
from bot.services.library import (
    ActiveLoansError,
    AlreadyProcessedError,
    LibraryError,
    NoCopiesError,
    NotFoundError,
    add_book,
    approve_request,
    archive_book,
    create_reading_collection,
    decide_book_reservation,
    decide_book_suggestion,
    decide_renewal_request,
    build_book_catalog_excel,
    build_excel_report,
    import_book_catalog_excel,
    import_book_photos_zip,
    library_statistics,
    reject_request,
    record_admin_action,
    return_borrowing,
    update_book_field,
)
from bot.services.notifications import notify_student, notify_waitlist_availability
from bot.services.backups import create_database_backup
from bot.states.forms import AddBookForm, EditBookForm, ReadingCollectionForm

router = Router()


class AdminOnly(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery, settings: Settings) -> bool:
        return event.from_user.id in settings.admin_ids


router.message.filter(AdminOnly())
router.callback_query.filter(AdminOnly())


async def log_admin_action(
    actor_id: int,
    action: str,
    object_type: str,
    object_id: int | None = None,
    details: str = "",
) -> None:
    async with session_factory() as session:
        await record_admin_action(
            session,
            actor_telegram_id=actor_id,
            action=action,
            object_type=object_type,
            object_id=object_id,
            details=details,
        )


async def render_collection_book_picker(target, state: FSMContext, page: int = 0) -> None:
    page_size = 20
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count(Book.id)).where(Book.is_active.is_(True))
        ) or 0
        pages = max(1, (count + page_size - 1) // page_size)
        page = min(max(page, 0), pages - 1)
        books = list((await session.scalars(
            select(Book)
            .where(Book.is_active.is_(True))
            .order_by(Book.title)
            .offset(page * page_size)
            .limit(page_size)
        )).all())
    data = await state.get_data()
    selected_ids = set(data.get("book_ids", []))
    text = (
        f"Оберіть книги для добірки «{escape(data['title'])}». "
        f"Вибрано: {len(selected_ids)} з 20."
    )
    markup = reading_collection_picker(books, selected_ids, page, pages)
    if isinstance(target, CallbackQuery):
        if target.message:
            await target.message.edit_text(text, reply_markup=markup)
    else:
        await target.answer(text, reply_markup=markup)


@router.message(F.text == "❌ Скасувати")
async def cancel_admin_form(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Дію скасовано.", reply_markup=admin_menu())


@router.message(F.text == "⬅️ Головне меню")
async def leave_admin(message: Message, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    await message.answer(
        "Головне меню бібліотеки:",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )


@router.message(F.text == "🔐 Адмін-панель")
@router.message(Command("admin"))
async def open_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("🔐 <b>Адмін-панель</b>", reply_markup=admin_menu())


@router.message(F.text == "➕ Додати книгу")
async def begin_add_book(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AddBookForm.photo)
    await message.answer(
        "Надішліть фото обкладинки або напишіть «Пропустити»:",
        reply_markup=cancel_keyboard(),
    )


@router.message(AddBookForm.photo, F.photo)
async def add_book_photo(message: Message, state: FSMContext) -> None:
    await state.update_data(photo_file_id=message.photo[-1].file_id)
    await state.set_state(AddBookForm.title)
    await message.answer("Введіть назву книги:")


@router.message(AddBookForm.photo, F.text.casefold() == "пропустити")
async def skip_book_photo(message: Message, state: FSMContext) -> None:
    await state.update_data(photo_file_id=None)
    await state.set_state(AddBookForm.title)
    await message.answer("Введіть назву книги:")


@router.message(AddBookForm.title, F.text)
async def add_book_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    if not 1 <= len(title) <= 200:
        await message.answer("Назва має містити від 1 до 200 символів.")
        return
    await state.update_data(title=title)
    await state.set_state(AddBookForm.author)
    await message.answer("Введіть автора:")


@router.message(AddBookForm.author, F.text)
async def add_book_author(message: Message, state: FSMContext) -> None:
    author = message.text.strip()
    if not 1 <= len(author) <= 160:
        await message.answer("Ім'я автора має містити від 1 до 160 символів.")
        return
    await state.update_data(author=author)
    await state.set_state(AddBookForm.category)
    await message.answer("Оберіть категорію книги:", reply_markup=category_select_keyboard())


@router.callback_query(AddBookForm.category, CategorySelectCallback.filter())
async def add_book_category(query: CallbackQuery, callback_data: CategorySelectCallback, state: FSMContext) -> None:
    if not 0 <= callback_data.category_id < len(BOOK_CATEGORIES):
        await query.answer("Невідома категорія.", show_alert=True)
        return
    category = BOOK_CATEGORIES[callback_data.category_id]
    await state.update_data(category=category)
    await state.set_state(AddBookForm.description)
    await query.answer(f"Категорія: {category}")
    if query.message:
        await query.message.answer("Введіть короткий опис книги:")


@router.message(AddBookForm.description, F.text)
async def add_book_description(message: Message, state: FSMContext) -> None:
    description = message.text.strip()
    if len(description) > 3500:
        await message.answer("Опис має бути не довшим за 3500 символів.")
        return
    await state.update_data(description=description)
    await state.set_state(AddBookForm.copies)
    await message.answer("Введіть загальну кількість примірників (від 1):")


@router.message(AddBookForm.copies, F.text)
async def add_book_copies(message: Message, state: FSMContext) -> None:
    if not message.text.isdecimal() or not 1 <= int(message.text) <= 10000:
        await message.answer("Введіть ціле число від 1 до 10000.")
        return
    data = await state.get_data()
    async with session_factory() as session:
        book_id = await add_book(
            session,
            title=data["title"],
            author=data["author"],
            description=data["description"],
            photo_file_id=data.get("photo_file_id"),
            copies=int(message.text),
            category=data.get("category", "Інше"),
        )
    await state.clear()
    await message.answer("✅ Книгу додано до каталогу.", reply_markup=admin_menu())
    await log_admin_action(
        message.from_user.id,
        "book_add",
        "book",
        book_id,
        f"{data['title']} · {data.get('category', 'Інше')}",
    )


@router.message(F.text == "🗂 Керувати книгами")
async def manage_books(message: Message) -> None:
    async with session_factory() as session:
        books = list((await session.scalars(select(Book).order_by(Book.title))).all())
    if not books:
        await message.answer("Каталог поки порожній.")
        return
    await message.answer("Оберіть книгу для редагування:", reply_markup=admin_book_list(books))


@router.message(F.text == "📚 Добірки читання")
async def begin_reading_collection(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(ReadingCollectionForm.title)
    await message.answer(
        "Введіть назву добірки, наприклад «Для 7 класу» або «На зимові канікули»:",
        reply_markup=cancel_keyboard(),
    )


@router.message(ReadingCollectionForm.title, F.text)
async def reading_collection_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    if not 1 <= len(title) <= 120:
        await message.answer("Назва має містити від 1 до 120 символів.")
        return
    await state.update_data(title=title)
    await state.set_state(ReadingCollectionForm.description)
    await message.answer("Введіть короткий опис добірки або «Пропустити»:")


@router.message(ReadingCollectionForm.description, F.text)
async def reading_collection_description(message: Message, state: FSMContext) -> None:
    description = "" if message.text.strip().casefold() == "пропустити" else message.text.strip()
    if len(description) > 1000:
        await message.answer("Опис має бути не довшим за 1000 символів.")
        return
    await state.update_data(description=description, book_ids=[])
    await state.set_state(ReadingCollectionForm.books)
    await render_collection_book_picker(message, state)


@router.callback_query(ReadingCollectionForm.books, ReadingCollectionAdminCallback.filter())
async def select_reading_collection_books(
    query: CallbackQuery,
    callback_data: ReadingCollectionAdminCallback,
    state: FSMContext,
) -> None:
    data = await state.get_data()
    selected_ids = set(data.get("book_ids", []))
    if callback_data.action == "toggle":
        if callback_data.value in selected_ids:
            selected_ids.remove(callback_data.value)
        elif len(selected_ids) >= 20:
            await query.answer("У добірці може бути не більше 20 книг.", show_alert=True)
            return
        else:
            selected_ids.add(callback_data.value)
        await state.update_data(book_ids=list(selected_ids))
        await query.answer()
        await render_collection_book_picker(query, state, callback_data.page)
        return
    if callback_data.action == "page":
        await query.answer()
        await render_collection_book_picker(query, state, callback_data.value)
        return
    if callback_data.action != "save":
        await query.answer("Невідома дія.", show_alert=True)
        return
    if not selected_ids:
        await query.answer("Оберіть хоча б одну книгу.", show_alert=True)
        return
    try:
        async with session_factory() as session:
            collection_id = await create_reading_collection(
                session,
                title=data["title"],
                description=data.get("description", ""),
                book_ids=list(selected_ids),
            )
    except (LibraryError, NotFoundError) as error:
        await query.answer(str(error), show_alert=True)
        return
    await state.clear()
    await log_admin_action(
        query.from_user.id,
        "reading_collection_add",
        "reading_collection",
        collection_id,
        data["title"],
    )
    await query.answer("Добірку створено.")
    if query.message:
        await query.message.edit_text(
            f"✅ Добірку «{escape(data['title'])}» збережено.",
            reply_markup=None,
        )
        await query.message.answer("Адмін-панель:", reply_markup=admin_menu())


@router.callback_query(AdminCallback.filter(F.action == "book"))
async def admin_book_details(query: CallbackQuery, callback_data: AdminCallback) -> None:
    async with session_factory() as session:
        book = await session.get(Book, callback_data.value)
        if book is None:
            await query.answer("Книгу не знайдено.", show_alert=True)
            return
        text = (
            f"{'📘' if book.is_active else '📦'} <b>{escape(book.title)}</b>\n"
            f"Автор: {escape(book.author)}\n"
            f"Категорія: {escape(book.category)}\n"
            f"Примірники: {book.available_copies} доступно з {book.total_copies}\n"
            f"Статус: {'у каталозі' if book.is_active else 'архів'}"
        )
    await query.answer()
    if query.message:
        await query.message.edit_text(text, reply_markup=admin_book_actions(callback_data.value))


@router.callback_query(AdminCallback.filter(F.action.startswith("edit_")))
async def begin_edit_book(
    query: CallbackQuery,
    callback_data: AdminCallback,
    state: FSMContext,
) -> None:
    field = callback_data.action.removeprefix("edit_")
    if field not in {"title", "author", "description", "photo", "copies", "category"}:
        await query.answer("Невідома дія.", show_alert=True)
        return
    await state.clear()
    await state.update_data(book_id=callback_data.value, edit_field=field)
    await state.set_state(EditBookForm.value)
    prompts = {
        "title": "Введіть нову назву (до 200 символів):",
        "author": "Введіть нового автора (до 160 символів):",
        "description": "Введіть новий опис (до 3500 символів):",
        "photo": "Надішліть нове фото обкладинки:",
        "copies": "Введіть нову загальну кількість примірників (0–10000):",
        "category": f"Введіть категорію зі списку: {', '.join(BOOK_CATEGORIES)}",
    }
    await query.answer()
    if query.message:
        await query.message.answer(prompts[field], reply_markup=cancel_keyboard())


@router.message(EditBookForm.value)
async def save_book_edit(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    field = data.get("edit_field")
    value = None
    if field == "photo":
        if not message.photo:
            await message.answer("Надішліть фото як зображення.")
            return
        field, value = "photo_file_id", message.photo[-1].file_id
    elif not message.text:
        await message.answer("Надішліть нове значення текстом.")
        return
    elif field in {"title", "author", "description", "category"}:
        value = message.text.strip()
        maximum = {"title": 200, "author": 160, "description": 3500, "category": 80}[field]
        if not value or len(value) > maximum:
            await message.answer(f"Текст має містити від 1 до {maximum} символів.")
            return
        if field == "category" and value not in BOOK_CATEGORIES:
            await message.answer(f"Оберіть категорію зі списку: {', '.join(BOOK_CATEGORIES)}")
            return
    elif field == "copies":
        if not message.text.isdecimal() or not 0 <= int(message.text) <= 10000:
            await message.answer("Введіть ціле число від 0 до 10000.")
            return
        value = int(message.text)
    try:
        async with session_factory() as session:
            await update_book_field(session, data["book_id"], field, value)
    except (ActiveLoansError, NotFoundError, LibraryError) as error:
        await state.clear()
        await message.answer(f"❌ {escape(str(error))}", reply_markup=admin_menu())
        return
    await state.clear()
    await message.answer("✅ Інформацію про книгу оновлено.", reply_markup=admin_menu())
    if field == "copies" and value > 0:
        await notify_waitlist_availability(message.bot, data["book_id"])
    await log_admin_action(
        message.from_user.id,
        "book_update",
        "book",
        data["book_id"],
        f"{field}={str(value)[:100]}",
    )


@router.callback_query(AdminCallback.filter(F.action == "archive"))
async def archive_book_callback(query: CallbackQuery, callback_data: AdminCallback) -> None:
    try:
        async with session_factory() as session:
            await archive_book(session, callback_data.value)
    except LibraryError as error:
        await query.answer(str(error), show_alert=True)
        return
    await query.answer("Книгу переміщено до архіву.")
    await log_admin_action(query.from_user.id, "book_archive", "book", callback_data.value)
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.message(F.text == "📨 Заявки")
async def show_requests(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(BookRequest, Book, User)
            .join(Book, Book.id == BookRequest.book_id)
            .join(User, User.id == BookRequest.user_id)
            .order_by(BookRequest.created_at.desc())
            .limit(30)
        )).all()
    if not rows:
        await message.answer("Заявок поки немає.")
        return
    for request, book, user in rows:
        username = f"@{user.username}" if user.username else "без username"
        text = (
            f"📚 <b>{escape(book.title)}</b> · {request.status}\n"
            f"Учень: {escape(user.full_name or 'не вказано')} ({escape(username)})\n"
            f"Вік: {user.age or '—'} · Клас: {escape(user.class_name or '—')}\n"
            f"Термін: {request.requested_days} днів · до {request.requested_return_date:%d.%m.%Y}\n"
            f"Telegram ID: {user.telegram_id}"
        )
        markup = None
        if request.status == "pending":
            from bot.keyboards.admin import pending_request_keyboard

            markup = pending_request_keyboard(request.id)
        await message.answer(text, reply_markup=markup)


@router.callback_query(RequestAdminCallback.filter())
async def process_request(query: CallbackQuery, callback_data: RequestAdminCallback, settings: Settings) -> None:
    try:
        async with session_factory() as session:
            if callback_data.action == "approve":
                result = await approve_request(session, callback_data.request_id)
            elif callback_data.action == "reject":
                result = await reject_request(session, callback_data.request_id)
            else:
                await query.answer("Невідома дія.", show_alert=True)
                return
    except NoCopiesError:
        await query.answer(
            "Неможливо схвалити заявку. Усі примірники цієї книги вже видані.",
            show_alert=True,
        )
        return
    except (AlreadyProcessedError, NotFoundError, LibraryError) as error:
        await query.answer(str(error), show_alert=True)
        if query.message:
            await query.message.edit_reply_markup(reply_markup=None)
        return

    if callback_data.action == "approve":
        student_text = (
            "✅ <b>Вашу заявку схвалено!</b>\n\n"
            f"📚 Книга: {escape(result['book_title'])}\n\n"
            "Підійдіть після уроків до спортзалу, щоб отримати книгу.\n\n"
            f"📅 Повернути книгу потрібно до: {result['due_date']:%d.%m.%Y}"
        )
        answer = "Заявку схвалено, видачу створено."
    else:
        student_text = f"❌ На жаль, вашу заявку на книгу «{escape(result['book_title'])}» відхилено."
        answer = "Заявку відхилено."
    await notify_student(query.bot, result["telegram_id"], student_text)
    await log_admin_action(
        query.from_user.id,
        f"request_{callback_data.action}",
        "book_request",
        callback_data.request_id,
        result["book_title"],
    )
    if callback_data.action == "reject":
        await notify_waitlist_availability(query.bot, result["book_id"])
    await query.answer(answer)
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.message(F.text == "📚 Видати / Повернення")
async def active_borrowings(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(Borrowing, Book, User)
            .join(Book, Book.id == Borrowing.book_id)
            .join(User, User.id == Borrowing.user_id)
            .where(Borrowing.status == "active")
            .order_by(Borrowing.due_date)
            .limit(50)
        )).all()
    if not rows:
        await message.answer("Зараз немає активних видач.")
        return
    for borrowing, book, user in rows:
        await message.answer(
            f"📚 <b>{escape(book.title)}</b>\n"
            f"Учень: {escape(user.full_name or 'не вказано')} · {escape(user.class_name or '—')}\n"
            f"Telegram ID: {user.telegram_id}\n"
            f"Отримано: {borrowing.issued_at:%d.%m.%Y}\n"
            f"Повернути до: {borrowing.due_date:%d.%m.%Y}",
            reply_markup=borrowing_keyboard(borrowing.id),
        )


@router.message(F.text == "🔁 Продовження")
async def show_renewals(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(RenewalRequest, Borrowing, Book, User)
            .join(Borrowing, Borrowing.id == RenewalRequest.borrowing_id)
            .join(Book, Book.id == Borrowing.book_id)
            .join(User, User.id == Borrowing.user_id)
            .where(RenewalRequest.status == "pending")
            .order_by(RenewalRequest.created_at)
            .limit(50)
        )).all()
    if not rows:
        await message.answer("Запитів на продовження немає.")
        return
    for request, borrowing, book, user in rows:
        await message.answer(
            "🔁 <b>Запит на продовження</b>\n"
            f"Книга: {escape(book.title)}\n"
            f"Учень: {escape(user.full_name or 'не вказано')} · клас {escape(user.class_name or '—')}\n"
            f"Поточний термін: {borrowing.due_date:%d.%m.%Y}\n"
            f"Просить додати: {request.requested_days} днів",
            reply_markup=renewal_admin_keyboard(request.id),
        )


@router.callback_query(RenewalAdminCallback.filter())
async def process_renewal(query: CallbackQuery, callback_data: RenewalAdminCallback) -> None:
    approved = callback_data.action == "approve"
    if not approved and callback_data.action != "reject":
        await query.answer("Невідома дія.", show_alert=True)
        return
    try:
        async with session_factory() as session:
            result = await decide_renewal_request(
                session,
                callback_data.request_id,
                approve=approved,
            )
    except (AlreadyProcessedError, NotFoundError, LibraryError) as error:
        await query.answer(str(error), show_alert=True)
        if query.message:
            await query.message.edit_reply_markup(reply_markup=None)
        return
    if approved:
        text = (
            f"✅ Запит на продовження книги «{escape(result['book_title'])}» схвалено. "
            f"Повернути її потрібно до {result['due_date']:%d.%m.%Y}."
        )
        answer = "Продовження схвалено."
    else:
        text = f"❌ Запит на продовження книги «{escape(result['book_title'])}» відхилено."
        answer = "Продовження відхилено."
    await notify_student(query.bot, result["telegram_id"], text)
    await log_admin_action(
        query.from_user.id,
        f"renewal_{callback_data.action}",
        "renewal_request",
        callback_data.request_id,
        result["book_title"],
    )
    await query.answer(answer)
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.message(F.text == "📮 Пропозиції книг")
async def show_book_suggestions(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.scalars(
            select(BookSuggestion)
            .where(BookSuggestion.status == "pending")
            .order_by(BookSuggestion.created_at)
            .limit(30)
        )).all()
    if not rows:
        await message.answer("Нових пропозицій книг немає.")
        return
    for suggestion in rows:
        await message.answer(
            f"📮 <b>{escape(suggestion.title)}</b>\n"
            f"Автор: {escape(suggestion.author or 'не вказано')}\n"
            f"Від: {escape(suggestion.submitter_name or 'користувач')}\n"
            f"Навіщо: {escape(suggestion.reason or 'не вказано')}",
            reply_markup=book_suggestion_admin_keyboard(suggestion.id),
        )


@router.callback_query(BookSuggestionAdminCallback.filter())
async def process_book_suggestion(
    query: CallbackQuery,
    callback_data: BookSuggestionAdminCallback,
) -> None:
    if callback_data.action not in {"approve", "reject"}:
        await query.answer("Невідома дія.", show_alert=True)
        return
    try:
        async with session_factory() as session:
            result = await decide_book_suggestion(
                session,
                callback_data.suggestion_id,
                approve=callback_data.action == "approve",
            )
    except (AlreadyProcessedError, NotFoundError, LibraryError) as error:
        await query.answer(str(error), show_alert=True)
        return
    status = "позначено для розгляду" if callback_data.action == "approve" else "відхилено"
    await notify_student(
        query.bot,
        result["telegram_id"],
        f"📮 Вашу пропозицію книги «{escape(result['title'])}» {status}.",
    )
    await log_admin_action(
        query.from_user.id,
        f"book_suggestion_{callback_data.action}",
        "book_suggestion",
        callback_data.suggestion_id,
        result["title"],
    )
    await query.answer("Рішення збережено.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.message(F.text == "🗓 Запити бронювання")
async def show_book_reservations(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(BookReservation, Book)
            .join(Book, Book.id == BookReservation.book_id)
            .where(BookReservation.status == "pending")
            .order_by(BookReservation.created_at)
            .limit(30)
        )).all()
    if not rows:
        await message.answer("Нових запитів на бронювання немає.")
        return
    for reservation, book in rows:
        await message.answer(
            f"🗓 <b>{escape(book.title)}</b>\n"
            f"Клас: {escape(reservation.class_name)} · примірників: {reservation.copies}\n"
            f"Період: {reservation.start_date:%d.%m.%Y}–{reservation.end_date:%d.%m.%Y}\n"
            f"Telegram ID учителя: {reservation.teacher_telegram_id}",
            reply_markup=book_reservation_admin_keyboard(reservation.id),
        )


@router.callback_query(BookReservationAdminCallback.filter())
async def process_book_reservation(
    query: CallbackQuery,
    callback_data: BookReservationAdminCallback,
    settings: Settings,
) -> None:
    if callback_data.action not in {"approve", "reject"}:
        await query.answer("Невідома дія.", show_alert=True)
        return
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    try:
        async with session_factory() as session:
            result = await decide_book_reservation(
                session,
                callback_data.reservation_id,
                approve=callback_data.action == "approve",
                today=today,
            )
    except (AlreadyProcessedError, NotFoundError, NoCopiesError, LibraryError) as error:
        await query.answer(str(error), show_alert=True)
        return
    status = "підтверджено" if callback_data.action == "approve" else "відхилено"
    await notify_student(
        query.bot,
        result["telegram_id"],
        f"🗓 Бронювання «{escape(result['book_title'])}» для класу "
        f"{escape(result['class_name'])} {status}. "
        f"Період: {result['start_date']:%d.%m.%Y}–{result['end_date']:%d.%m.%Y}.",
    )
    await log_admin_action(
        query.from_user.id,
        f"book_reservation_{callback_data.action}",
        "book_reservation",
        callback_data.reservation_id,
        result["book_title"],
    )
    await query.answer("Рішення збережено.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.message(F.text == "📊 Статистика")
async def show_statistics(message: Message, settings: Settings) -> None:
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with session_factory() as session:
        stats = await library_statistics(session, today=today)
    popular = stats["popular_books"]
    popular_text = "\n".join(
        f"{index}. {escape(title)} · {count} видач"
        for index, (title, count) in enumerate(popular, start=1)
    ) or "Поки немає даних про видачі."
    await message.answer(
        "📊 <b>Статистика бібліотеки</b>\n\n"
        f"Активних книг: {stats['active_books']}\n"
        f"Доступних примірників: {stats['available_copies']}\n"
        f"Учнів у системі: {stats['students']}\n"
        f"Активних видач: {stats['active_loans']}\n"
        f"Прострочених видач: {stats['overdue_loans']}\n"
        f"Заявок очікують рішення: {stats['pending_requests']}\n\n"
        f"<b>Найпопулярніші книги</b>\n{popular_text}"
    )


@router.message(F.text == "📥 Excel-звіт")
async def export_excel_report(message: Message, settings: Settings) -> None:
    report_today = datetime.now(ZoneInfo(settings.timezone)).date()
    async with session_factory() as session:
        report = await build_excel_report(session, today=report_today)
    filename = f"library_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    await message.answer_document(
        BufferedInputFile(report, filename=filename),
        caption="📊 Звіт бібліотеки: книги, видачі та заявки.",
    )
    await log_admin_action(message.from_user.id, "report_export", "report", details=filename)


@router.message(F.text == "📤 Excel-каталог")
async def export_book_catalog(message: Message) -> None:
    async with session_factory() as session:
        content = await build_book_catalog_excel(session)
    filename = f"book_catalog_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    await message.answer_document(
        BufferedInputFile(content, filename=filename),
        caption=(
            "📚 Каталог книг. Редагуйте рядки на аркуші «Книги», "
            "нові книги додавайте з порожнім ID, потім надішліть файл через «Імпорт книг»."
        ),
    )
    await log_admin_action(message.from_user.id, "book_catalog_export", "book_catalog", details=filename)


@router.message(F.text == "📥 Імпорт книг")
async def prompt_book_catalog_import(message: Message) -> None:
    await message.answer(
        "Надішліть Excel-файл .xlsx із аркушем «Книги». "
        "Книги з ID оновляться, рядки з порожнім ID додадуть нові книги."
    )


@router.message(F.text == "📸 Імпорт фото")
async def prompt_book_photos_import(message: Message) -> None:
    await message.answer(
        "Надішліть ZIP-архів із фото. Папка кожної книги має називатися її ID "
        "або точною назвою з каталогу; всередині покладіть одне фото. "
        "Якщо фото кілька, обкладинку назвіть cover.jpg. Підтримуються JPG, PNG і WEBP."
    )


@router.message(F.document)
async def import_book_catalog_document(message: Message) -> None:
    document = message.document
    if not document:
        return
    filename = (document.file_name or "").lower()
    if filename.endswith(".zip"):
        if document.file_size and document.file_size > 20 * 1024 * 1024:
            await message.answer("ZIP-архів завеликий. Максимальний розмір — 20 МБ.")
            return
        content = BytesIO()
        await message.bot.download(document, destination=content)
        try:
            async with session_factory() as session:
                result = await import_book_photos_zip(session, content.getvalue())
        except LibraryError as error:
            await message.answer(f"❌ {escape(str(error))}")
            return
        await message.answer(
            f"✅ Фото оновлено для книг: {result['updated']}. "
            f"Пропущено папок без відповідної книги: {result['skipped']}."
        )
        await log_admin_action(
            message.from_user.id,
            "book_photos_import",
            "book_catalog",
            details=f"updated={result['updated']}, skipped={result['skipped']}",
        )
        return
    if not filename.endswith(".xlsx"):
        await message.answer("Надішліть Excel-файл .xlsx або ZIP-архів із фото .zip.")
        return
    if document.file_size and document.file_size > 10 * 1024 * 1024:
        await message.answer("Файл завеликий. Максимальний розмір для імпорту — 10 МБ.")
        return

    content = BytesIO()
    await message.bot.download(document, destination=content)
    try:
        async with session_factory() as session:
            result = await import_book_catalog_excel(session, content.getvalue())
    except LibraryError as error:
        await message.answer(f"❌ {escape(str(error))}")
        return

    await message.answer(
        f"✅ Каталог оновлено. Додано книг: {result['added']}; оновлено: {result['updated']}."
    )
    await log_admin_action(
        message.from_user.id,
        "book_catalog_import",
        "book_catalog",
        details=f"added={result['added']}, updated={result['updated']}",
    )


@router.message(F.text == "💾 Резервна копія")
async def send_database_backup(message: Message, settings: Settings) -> None:
    try:
        path = await create_database_backup(settings.database_url)
    except (OSError, ValueError) as error:
        await message.answer(f"Не вдалося створити резервну копію: {escape(str(error))}")
        return
    await message.answer_document(
        FSInputFile(path),
        caption="💾 Резервна копія бази даних. Зберігайте файл у захищеному місці.",
    )
    await log_admin_action(message.from_user.id, "backup_download", "database_backup", details=path.name)


@router.message(F.text == "📜 Журнал дій")
async def show_audit_log(message: Message) -> None:
    async with session_factory() as session:
        rows = list((await session.scalars(
            select(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).limit(25)
        )).all())
    if not rows:
        await message.answer("Журнал дій поки порожній.")
        return
    await message.answer("📜 <b>Останні дії адміністраторів</b>")
    for row in rows:
        await message.answer(
            f"{row.created_at:%d.%m.%Y %H:%M} · ID {row.actor_telegram_id or 'видалено'}\n"
            f"{escape(row.action)} · {escape(row.object_type)} #{row.object_id or '—'}"
            f"{f' · {escape(row.details)}' if row.details else ''}"
        )


@router.callback_query(BorrowingCallback.filter(F.action == "return"))
async def return_book(query: CallbackQuery, callback_data: BorrowingCallback) -> None:
    try:
        async with session_factory() as session:
            result = await return_borrowing(session, callback_data.borrowing_id)
    except (AlreadyProcessedError, NotFoundError, LibraryError) as error:
        await query.answer(str(error), show_alert=True)
        if query.message:
            await query.message.edit_reply_markup(reply_markup=None)
        return
    await notify_student(
        query.bot,
        result["telegram_id"],
        f"✅ Книгу «{escape(result['book_title'])}» зареєстровано як повернену. Дякуємо!",
    )
    await notify_waitlist_availability(query.bot, result["book_id"])
    await log_admin_action(
        query.from_user.id,
        "loan_return",
        "borrowing",
        callback_data.borrowing_id,
        result["book_title"],
    )
    await query.answer("Повернення зареєстровано.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.message(AddBookForm.photo)
async def add_book_photo_invalid(message: Message) -> None:
    await message.answer("Надішліть фото або напишіть «Пропустити».")


@router.message(AddBookForm.title)
@router.message(AddBookForm.author)
@router.message(AddBookForm.description)
@router.message(AddBookForm.category)
@router.message(AddBookForm.copies)
async def add_book_invalid(message: Message) -> None:
    await message.answer("Будь ласка, введіть відповідь текстом.")


@router.callback_query(F.data.startswith(("admin:", "adminrequest:", "borrowing:", "adminrenewal:", "booksuggestion:", "bookreservation:")))
async def deny_admin_callback(query: CallbackQuery) -> None:
    await query.answer("Адміністративні дії доступні лише адміністратору.", show_alert=True)
