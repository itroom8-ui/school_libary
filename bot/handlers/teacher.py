import re
from datetime import date, datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from bot.config import Settings
from bot.database.database import session_factory
from bot.database.models import Book
from bot.keyboards.user import (
    TeacherBookCallback,
    book_reservation_admin_keyboard,
    book_suggestion_admin_keyboard,
    cancel_keyboard,
    main_menu,
    teacher_book_picker,
)
from bot.services.library import (
    LibraryError,
    create_book_reservation,
    create_book_suggestion,
    teacher_class_overview,
)
from bot.states.forms import (
    BookReservationForm,
    BookSuggestionForm,
    ClassOverviewForm,
)

router = Router()


def is_teacher(telegram_id: int, settings: Settings) -> bool:
    return telegram_id in settings.teacher_ids


@router.message(F.text == "📮 Запропонувати книгу")
async def begin_book_suggestion(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(BookSuggestionForm.title)
    await message.answer("Яку книгу варто додати до бібліотеки? Вкажіть назву:", reply_markup=cancel_keyboard())


@router.message(BookSuggestionForm.title, F.text)
async def suggestion_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    if not 1 <= len(title) <= 200:
        await message.answer("Назва має містити від 1 до 200 символів.")
        return
    await state.update_data(title=title)
    await state.set_state(BookSuggestionForm.author)
    await message.answer("Вкажіть автора або напишіть «Не знаю»:")


@router.message(BookSuggestionForm.author, F.text)
async def suggestion_author(message: Message, state: FSMContext) -> None:
    author = message.text.strip()
    if len(author) > 160:
        await message.answer("Ім'я автора має бути не довшим за 160 символів.")
        return
    await state.update_data(author="" if author.casefold() == "не знаю" else author)
    await state.set_state(BookSuggestionForm.reason)
    await message.answer("Чому ця книга буде корисною? Або напишіть «Пропустити»:")


@router.message(BookSuggestionForm.reason, F.text)
async def suggestion_reason(message: Message, state: FSMContext, settings: Settings) -> None:
    reason = "" if message.text.strip().casefold() == "пропустити" else message.text.strip()
    if len(reason) > 500:
        await message.answer("Пояснення має бути не довшим за 500 символів.")
        return
    data = await state.get_data()
    async with session_factory() as session:
        suggestion_id = await create_book_suggestion(
            session,
            telegram_id=message.from_user.id,
            submitter_name=message.from_user.full_name,
            title=data["title"],
            author=data.get("author", ""),
            reason=reason,
        )
    await state.clear()
    await message.answer(
        "✅ Пропозицію передано бібліотекарю.",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            is_teacher(message.from_user.id, settings),
        ),
    )
    for admin_id in settings.admin_ids:
        try:
            await message.bot.send_message(
                admin_id,
                f"📮 <b>Пропозиція книги</b>\n{escape(data['title'])}\n"
                f"Автор: {escape(data.get('author') or 'не вказано')}\n"
                f"Від: {escape(message.from_user.full_name)}\n"
                f"Навіщо: {escape(reason or 'не вказано')}",
                reply_markup=book_suggestion_admin_keyboard(suggestion_id),
            )
        except TelegramAPIError:
            continue


@router.message(F.text == "🏫 Огляд класу")
async def begin_class_overview(message: Message, settings: Settings, state: FSMContext) -> None:
    if not is_teacher(message.from_user.id, settings):
        await message.answer("Цей розділ доступний лише вчителям.")
        return
    await state.clear()
    await state.set_state(ClassOverviewForm.class_name)
    await message.answer("Введіть клас для огляду, наприклад 7-А:", reply_markup=cancel_keyboard())


@router.message(ClassOverviewForm.class_name, F.text)
async def receive_class_overview(message: Message, settings: Settings, state: FSMContext) -> None:
    if not is_teacher(message.from_user.id, settings):
        await state.clear()
        await message.answer("Цей розділ доступний лише вчителям.")
        return
    class_name = "".join((message.text or "").upper().split())
    class_name = re.sub(r"^(\d{1,2})([А-ЯІЇЄҐ])$", r"\1-\2", class_name)
    if not re.fullmatch(r"(?:[1-9]|1[0-2])(?:-[А-ЯІЇЄҐ])?", class_name):
        await message.answer("Вкажіть клас у форматі 7-А, 9-Б або 11.")
        return
    async with session_factory() as session:
        overview = await teacher_class_overview(session, class_name)
    borrowed = {title: count for title, count in overview["borrowed"]}
    lines = [f"🏫 <b>Огляд класу {escape(class_name)}</b>", "\n<b>Наявність у бібліотеці</b>"]
    lines.extend(
        f"• {escape(book.title)} · {book.available_copies}/{book.total_copies} доступно"
        for book in overview["catalog"]
    )
    if borrowed:
        lines.append("\n<b>Книги класу на руках</b>")
        lines.extend(f"• {escape(title)} · {count} прим." for title, count in borrowed.items())
    else:
        lines.append("\nУ класу немає активних видач.")
    lines.append(f"\nАктивних видач усього: {overview['active_loans']}")
    await state.clear()
    chunks = chunk_html_lines(lines)
    for index, chunk in enumerate(chunks):
        await message.answer(
            chunk,
            reply_markup=main_menu(
                message.from_user.id in settings.admin_ids,
                is_teacher(message.from_user.id, settings),
            ) if index == len(chunks) - 1 else None,
        )


@router.message(F.text == "🗓 Бронювання книг")
async def begin_book_reservation(message: Message, settings: Settings, state: FSMContext) -> None:
    if not is_teacher(message.from_user.id, settings):
        await message.answer("Цей розділ доступний лише вчителям.")
        return
    await state.clear()
    async with session_factory() as session:
        books = list((await session.scalars(
            select(Book).where(Book.is_active.is_(True)).order_by(Book.title)
        )).all())
    if not books:
        await message.answer("У каталозі поки немає книг для бронювання.")
        return
    await state.update_data(mode="reservation")
    await message.answer("Оберіть книгу для запиту на бронювання:", reply_markup=teacher_book_picker(books))


@router.callback_query(TeacherBookCallback.filter())
async def select_reservation_book(
    query: CallbackQuery,
    callback_data: TeacherBookCallback,
    settings: Settings,
    state: FSMContext,
) -> None:
    if not is_teacher(query.from_user.id, settings):
        await query.answer("Дія доступна лише вчителям.", show_alert=True)
        return
    async with session_factory() as session:
        book = await session.scalar(select(Book).where(Book.id == callback_data.book_id, Book.is_active.is_(True)))
    if book is None:
        await query.answer("Книгу не знайдено.", show_alert=True)
        return
    await state.clear()
    await state.update_data(book_id=book.id, book_title=book.title)
    await state.set_state(BookReservationForm.class_name)
    await query.answer()
    if query.message:
        await query.message.answer("Для якого класу бронюємо? Наприклад, 7-А:", reply_markup=cancel_keyboard())


@router.message(BookReservationForm.class_name, F.text)
async def reservation_class_name(message: Message, settings: Settings, state: FSMContext) -> None:
    if not is_teacher(message.from_user.id, settings):
        await state.clear()
        await message.answer("Цей розділ доступний лише вчителям.")
        return
    class_name = "".join((message.text or "").upper().split())
    class_name = re.sub(r"^(\d{1,2})([А-ЯІЇЄҐ])$", r"\1-\2", class_name)
    if not re.fullmatch(r"(?:[1-9]|1[0-2])(?:-[А-ЯІЇЄҐ])?", class_name):
        await message.answer("Вкажіть клас у форматі 7-А, 9-Б або 11.")
        return
    await state.update_data(class_name=class_name)
    await state.set_state(BookReservationForm.copies)
    await message.answer("Скільки примірників потрібно? (1–100)")


@router.message(BookReservationForm.copies, F.text)
async def reservation_copies(message: Message, settings: Settings, state: FSMContext) -> None:
    if not is_teacher(message.from_user.id, settings):
        await state.clear()
        await message.answer("Цей розділ доступний лише вчителям.")
        return
    if not message.text.isdecimal():
        await message.answer("Введіть ціле число від 1 до 100.")
        return
    copies = int(message.text)
    data = await state.get_data()
    async with session_factory() as session:
        book = await session.get(Book, data.get("book_id"))
    if book is None or not book.is_active:
        await state.clear()
        await message.answer("Книгу не знайдено або її архівовано.")
        return
    if not 1 <= copies <= book.total_copies:
        await message.answer(f"Для цієї книги доступно максимум {book.total_copies} примірників.")
        return
    await state.update_data(copies=copies)
    await state.set_state(BookReservationForm.start_date)
    await message.answer("Дата початку (ДД.ММ.РРРР):")


@router.message(BookReservationForm.start_date, F.text)
async def reservation_start_date(message: Message, state: FSMContext) -> None:
    try:
        start_date = datetime.strptime(message.text.strip(), "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Введіть дату у форматі ДД.ММ.РРРР.")
        return
    await state.update_data(start_date=start_date.isoformat())
    await state.set_state(BookReservationForm.end_date)
    await message.answer("Дата завершення (ДД.ММ.РРРР):")


@router.message(BookReservationForm.end_date, F.text)
async def reservation_end_date(message: Message, settings: Settings, state: FSMContext) -> None:
    try:
        end_date = datetime.strptime(message.text.strip(), "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Введіть дату у форматі ДД.ММ.РРРР.")
        return
    data = await state.get_data()
    start_date = date.fromisoformat(data["start_date"])
    today = datetime.now(ZoneInfo(settings.timezone)).date()
    try:
        async with session_factory() as session:
            reservation_id = await create_book_reservation(
                session,
                teacher_telegram_id=message.from_user.id,
                book_id=data["book_id"],
                class_name=data["class_name"],
                copies=data["copies"],
                start_date=start_date,
                end_date=end_date,
                today=today,
            )
    except LibraryError as error:
        await message.answer(f"❌ {escape(str(error))}\nСпробуйте ще раз або скасуйте дію.")
        return
    await state.clear()
    await message.answer(
        "✅ Запит на бронювання надіслано бібліотекарю. Примірники не закріплено до підтвердження.",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            is_teacher(message.from_user.id, settings),
        ),
    )
    for admin_id in settings.admin_ids:
        try:
            await message.bot.send_message(
                admin_id,
                f"🗓 <b>Запит на бронювання</b>\nКнига: {escape(data['book_title'])}\n"
                f"Клас: {escape(data['class_name'])} · примірників: {data['copies']}\n"
                f"Період: {start_date:%d.%m.%Y}–{end_date:%d.%m.%Y}\n"
                f"Telegram ID учителя: {message.from_user.id}",
                reply_markup=book_reservation_admin_keyboard(reservation_id),
            )
        except TelegramAPIError:
            continue


@router.message(BookSuggestionForm.title)
@router.message(BookSuggestionForm.author)
@router.message(BookSuggestionForm.reason)
@router.message(BookReservationForm.class_name)
@router.message(BookReservationForm.copies)
@router.message(BookReservationForm.start_date)
@router.message(BookReservationForm.end_date)
async def teacher_form_non_text(message: Message) -> None:
    await message.answer("Будь ласка, надішліть відповідь текстом.")
