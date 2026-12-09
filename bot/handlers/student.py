from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select

from bot.config import Settings
from bot.database.database import session_factory
from bot.database.models import Book, BookRequest, BookWaitlist, Borrowing, User
from bot.keyboards.user import (
    ProfileCallback,
    RenewalCallback,
    ReturnIssueCallback,
    ReviewCallback,
    WaitlistCallback,
    cancel_keyboard,
    delete_profile_confirmation_keyboard,
    main_menu,
    review_rating_keyboard,
)
from bot.states.forms import ProfileForm, ReviewForm
from bot.services.library import (
    LibraryError,
    NotFoundError,
    create_renewal_request,
    delete_student_profile,
    leave_waitlist,
    save_book_review,
    student_overview,
)
from bot.services.notifications import (
    notify_renewal_admins,
    notify_return_issue,
    notify_waitlist_availability,
)

router = Router()


@router.message(F.text == "🧭 Мій огляд")
async def my_overview(message: Message) -> None:
    async with session_factory() as session:
        overview = await student_overview(session, message.from_user.id)
    if overview is None:
        await message.answer("Спочатку натисніть /start, щоб створити профіль.")
        return

    lines = ["🧭 <b>Мій огляд</b>"]
    if overview["borrowings"]:
        lines.append("\n<b>Книги на руках</b>")
        lines.extend(
            f"• {escape(book.title)} · повернути до {borrowing.due_date:%d.%m.%Y}"
            for borrowing, book in overview["borrowings"]
        )
    else:
        lines.append("\nКниг на руках немає.")

    if overview["requests"]:
        status_labels = {
            "pending": "очікує рішення",
            "approved": "схвалена",
            "rejected": "відхилена",
        }
        lines.append("\n<b>Останні заявки</b>")
        lines.extend(
            f"• {escape(book.title)} · {status_labels.get(request.status, request.status)}"
            for request, book in overview["requests"]
        )
    else:
        lines.append("\nЗаявок поки немає.")

    if overview["waitlist"]:
        lines.append("\n<b>Черга</b>")
        lines.extend(
            f"• {escape(book.title)} · позиція {position}"
            for _, book, position in overview["waitlist"]
        )
    else:
        lines.append("\nАктивних записів у черзі немає.")
    await message.answer("\n".join(lines))


@router.message(F.text == "📋 Мої заявки")
async def my_requests(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(BookRequest, Book)
            .join(Book, Book.id == BookRequest.book_id)
            .join(User, User.id == BookRequest.user_id)
            .where(User.telegram_id == message.from_user.id)
            .order_by(BookRequest.created_at.desc())
            .limit(15)
        )).all()
    if not rows:
        await message.answer("У вас ще немає заявок на книги.")
        return
    status_labels = {
        "pending": "очікує рішення",
        "approved": "схвалена",
        "rejected": "відхилена",
    }
    lines = ["📋 <b>Мої заявки</b>"]
    for request, book in rows:
        status = status_labels.get(request.status, request.status)
        lines.append(
            f"\n📚 <b>{escape(book.title)}</b>\n"
            f"Статус: {status}\n"
            f"Термін: {request.requested_days} днів · до {request.requested_return_date:%d.%m.%Y}"
        )
    await message.answer("\n".join(lines))


@router.message(F.text == "📚 Історія книг")
async def borrowing_history(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(Borrowing, Book)
            .join(Book, Book.id == Borrowing.book_id)
            .join(User, User.id == Borrowing.user_id)
            .where(User.telegram_id == message.from_user.id)
            .order_by(Borrowing.issued_at.desc())
            .limit(15)
        )).all()
    if not rows:
        await message.answer("Історія видач поки порожня.")
        return
    await message.answer("📚 <b>Історія книг</b>")
    for borrowing, book in rows:
        status = "на руках" if borrowing.status == "active" else "повернена"
        returned = (
            f" · повернено {borrowing.returned_at:%d.%m.%Y}"
            if borrowing.returned_at else ""
        )
        text = (
            f"📕 <b>{escape(book.title)}</b> · {status}\n"
            f"Отримано: {borrowing.issued_at:%d.%m.%Y} · повернути до: {borrowing.due_date:%d.%m.%Y}"
            f"{returned}"
        )
        await message.answer(
            text,
            reply_markup=review_rating_keyboard(borrowing.id)
            if borrowing.status == "returned" else None,
        )


@router.message(F.text == "⌛ Моя черга")
async def my_waitlist(message: Message) -> None:
    async with session_factory() as session:
        rows = (await session.execute(
            select(BookWaitlist, Book)
            .join(Book, Book.id == BookWaitlist.book_id)
            .join(User, User.id == BookWaitlist.user_id)
            .where(
                User.telegram_id == message.from_user.id,
                BookWaitlist.status.in_(("waiting", "notified")),
            )
            .order_by(BookWaitlist.created_at)
            .limit(20)
        )).all()
    if not rows:
        await message.answer("Ви поки не записані в чергу на книги.")
        return
    for entry, book in rows:
        state = "книга доступна, перевірте повідомлення" if entry.status == "notified" else "очікування"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="Вийти з черги",
                callback_data=WaitlistCallback(action="leave", book_id=book.id).pack(),
            )
        ]])
        await message.answer(
            f"⌛ <b>{escape(book.title)}</b> · {state}",
            reply_markup=keyboard,
        )


@router.callback_query(WaitlistCallback.filter(F.action == "leave"))
async def leave_book_waitlist(query: CallbackQuery, callback_data: WaitlistCallback) -> None:
    async with session_factory() as session:
        left = await leave_waitlist(
            session,
            telegram_id=query.from_user.id,
            book_id=callback_data.book_id,
        )
    await query.answer("Ви вийшли з черги." if left else "Активного запису в черзі немає.")
    if query.message and left:
        await query.message.edit_reply_markup(reply_markup=None)
        await notify_waitlist_availability(query.bot, callback_data.book_id)


@router.callback_query(RenewalCallback.filter(F.action == "request"))
async def request_renewal(
    query: CallbackQuery,
    callback_data: RenewalCallback,
    settings: Settings,
) -> None:
    try:
        async with session_factory() as session:
            result = await create_renewal_request(
                session,
                telegram_id=query.from_user.id,
                borrowing_id=callback_data.borrowing_id,
                days=callback_data.days,
            )
    except (NotFoundError, LibraryError) as error:
        await query.answer(str(error), show_alert=True)
        return
    admin_text = (
        "🔁 <b>ЗАПИТ НА ПРОДОВЖЕННЯ</b>\n\n"
        f"📚 Книга: {escape(result['book_title'])}\n"
        f"👤 Учень: {escape(result['full_name'])}\n"
        f"📅 Поточна дата повернення: {result['due_date']:%d.%m.%Y}\n"
        f"➕ Просить додати: {result['requested_days']} днів\n"
        f"Telegram ID: {result['telegram_id']}"
    )
    await notify_renewal_admins(
        query.bot,
        settings.admin_ids,
        admin_text,
        result["request_id"],
    )
    await query.answer("Запит надіслано адміністратору.")
    if query.message:
        await query.message.answer("✅ Запит на продовження надіслано адміністратору.")


@router.callback_query(ReturnIssueCallback.filter())
async def report_return_issue(
    query: CallbackQuery,
    callback_data: ReturnIssueCallback,
    settings: Settings,
) -> None:
    async with session_factory() as session:
        row = (await session.execute(
            select(Borrowing, Book, User)
            .join(Book, Book.id == Borrowing.book_id)
            .join(User, User.id == Borrowing.user_id)
            .where(
                Borrowing.id == callback_data.borrowing_id,
                Borrowing.status == "active",
                User.telegram_id == query.from_user.id,
            )
        )).one_or_none()
    if row is None:
        await query.answer("Активну видачу не знайдено.", show_alert=True)
        return
    borrowing, book, user = row
    text = (
        "⚠️ <b>Учень повідомив, що не встигає повернути книгу</b>\n"
        f"Книга: {escape(book.title)}\n"
        f"Учень: {escape(user.full_name or 'Учень')} · клас {escape(user.class_name or '—')}\n"
        f"Повернути до: {borrowing.due_date:%d.%m.%Y}\n"
        f"Telegram ID: {user.telegram_id}"
    )
    delivered = await notify_return_issue(query.bot, settings.admin_ids, text)
    if not delivered:
        await query.answer("Не вдалося повідомити адміністратора. Спробуйте пізніше.", show_alert=True)
        return
    await query.answer("Адміністратора повідомлено.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.callback_query(ProfileCallback.filter(F.action == "edit"))
async def edit_profile(query: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(ProfileForm.full_name)
    await query.answer()
    if query.message:
        await query.message.answer(
            "Введіть нове ім'я та прізвище:",
            reply_markup=cancel_keyboard(),
        )


@router.callback_query(ProfileCallback.filter(F.action == "delete"))
async def confirm_profile_deletion(query: CallbackQuery) -> None:
    await query.answer()
    if query.message:
        await query.message.answer(
            "Видалити профіль і пов'язані заявки, історію видач, чергу та відгуки? "
            "Цю дію не можна скасувати.",
            reply_markup=delete_profile_confirmation_keyboard(),
        )


@router.callback_query(ProfileCallback.filter(F.action == "cancel_delete"))
async def cancel_profile_deletion(query: CallbackQuery) -> None:
    await query.answer("Видалення скасовано.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)


@router.callback_query(ProfileCallback.filter(F.action == "confirm_delete"))
async def delete_profile(query: CallbackQuery) -> None:
    try:
        async with session_factory() as session:
            await delete_student_profile(session, query.from_user.id)
    except (LibraryError, NotFoundError) as error:
        await query.answer(str(error), show_alert=True)
        if query.message:
            await query.message.edit_reply_markup(reply_markup=None)
        return
    await query.answer("Ваш профіль і персональні дані видалено.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)
        await query.message.answer(
            "Профіль і пов'язані дані видалено. Щоб користуватися ботом знову, надішліть /start."
        )


@router.callback_query(ReviewCallback.filter())
async def begin_book_review(
    query: CallbackQuery,
    callback_data: ReviewCallback,
    state: FSMContext,
) -> None:
    if not 1 <= callback_data.rating <= 5:
        await query.answer("Оберіть оцінку від 1 до 5.", show_alert=True)
        return
    await state.clear()
    await state.update_data(borrowing_id=callback_data.borrowing_id, rating=callback_data.rating)
    await state.set_state(ReviewForm.comment)
    await query.answer(f"Оцінка: {callback_data.rating}/5")
    if query.message:
        await query.message.answer(
            "Напишіть короткий відгук (до 500 символів) або «Пропустити»:",
            reply_markup=cancel_keyboard(),
        )


@router.message(ReviewForm.comment, F.text)
async def save_review(message: Message, state: FSMContext, settings: Settings) -> None:
    data = await state.get_data()
    comment = "" if message.text.strip().casefold() == "пропустити" else message.text.strip()
    if len(comment) > 500:
        await message.answer("Відгук має бути не довшим за 500 символів.")
        return
    try:
        async with session_factory() as session:
            await save_book_review(
                session,
                telegram_id=message.from_user.id,
                borrowing_id=data["borrowing_id"],
                rating=data["rating"],
                comment=comment,
            )
    except (LibraryError, NotFoundError) as error:
        await state.clear()
        await message.answer(
            escape(str(error)),
            reply_markup=main_menu(
                message.from_user.id in settings.admin_ids,
                message.from_user.id in settings.teacher_ids,
            ),
        )
        return
    await state.clear()
    await message.answer(
        "✅ Дякуємо! Ваш відгук збережено.",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )


@router.message(ReviewForm.comment)
async def review_non_text(message: Message) -> None:
    await message.answer("Надішліть відгук текстом або напишіть «Пропустити».")