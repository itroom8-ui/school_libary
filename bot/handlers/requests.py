import re
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from bot.config import Settings
from bot.constants import MAX_BORROW_DAYS
from bot.database.database import session_factory
from bot.database.models import Book, User
from bot.keyboards.user import (
    RequestDecisionCallback,
    RequestStartCallback,
    catalog_category_keyboard,
    cancel_keyboard,
    main_menu,
    request_confirmation_keyboard,
)
from bot.services.library import LibraryError, NoCopiesError, NotFoundError, create_request
from bot.services.notifications import notify_admins
from bot.states.forms import RequestForm

router = Router()


@router.message(F.text == "❌ Скасувати")
async def cancel_any_form(message: Message, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    await message.answer(
        "Дію скасовано.",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )


@router.message(
    StateFilter(RequestForm.full_name, RequestForm.age, RequestForm.class_name, RequestForm.days),
    F.text == "🗂 Категорії",
)
async def open_categories_during_request(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Заявку скасовано. Оберіть категорію:",
        reply_markup=catalog_category_keyboard(),
    )


@router.callback_query(RequestStartCallback.filter())
async def begin_request(query: CallbackQuery, callback_data: RequestStartCallback, state: FSMContext) -> None:
    async with session_factory() as session:
        book = await session.get(Book, callback_data.book_id)
        if book is None or not book.is_active:
            await query.answer("Книгу не знайдено.", show_alert=True)
            return
        if book.available_copies < 1:
            await query.answer("Усі примірники вже видані.", show_alert=True)
            return
        user = await session.scalar(select(User).where(User.telegram_id == query.from_user.id))
        if user is None or not all((user.full_name, user.age, user.class_name)):
            await query.answer("Спочатку створіть профіль командою /start.", show_alert=True)
            return
        title = book.title
    await state.clear()
    await state.update_data(
        book_id=callback_data.book_id,
        book_title=title,
        full_name=user.full_name,
        age=user.age,
        class_name=user.class_name,
    )
    await state.set_state(RequestForm.days)
    await query.answer()
    await query.message.answer(
        f"Заявка на книгу «{escape(title)}». Ваш профіль: {escape(user.full_name)}, {user.age} років, клас {escape(user.class_name)}.\n"
        f"На скільки днів ви хочете отримати книгу? Максимальний термін — {MAX_BORROW_DAYS} днів.",
        reply_markup=cancel_keyboard(),
    )


@router.message(RequestForm.full_name, F.text)
async def request_name(message: Message, state: FSMContext) -> None:
    full_name = " ".join((message.text or "").split())
    if not 3 <= len(full_name) <= 120 or not re.fullmatch(r"[A-Za-zА-ЯІЇЄҐа-яіїєґ'’ -]+", full_name):
        await message.answer("Введіть ім'я та прізвище українськими або латинськими літерами.")
        return
    await state.update_data(full_name=full_name)
    await state.set_state(RequestForm.age)
    await message.answer("Введіть ваш вік:")


@router.message(RequestForm.age, F.text)
async def request_age(message: Message, state: FSMContext) -> None:
    if not message.text.isdecimal() or not 5 <= int(message.text) <= 120:
        await message.answer("Вік має бути числом від 5 до 120. Введіть ще раз:")
        return
    await state.update_data(age=int(message.text))
    await state.set_state(RequestForm.class_name)
    await message.answer("Введіть ваш клас, наприклад 7-А, 9-Б або 11:")


@router.message(RequestForm.class_name, F.text)
async def request_class(message: Message, state: FSMContext) -> None:
    class_name = "".join((message.text or "").upper().split())
    class_name = re.sub(r"^(\d{1,2})([А-ЯІЇЄҐ])$", r"\1-\2", class_name)
    if not re.fullmatch(r"(?:[1-9]|1[0-2])(?:-[А-ЯІЇЄҐ])?", class_name):
        await message.answer("Вкажіть клас у форматі 7-А, 9-Б або 11.")
        return
    await state.update_data(class_name=class_name)
    await state.set_state(RequestForm.days)
    await message.answer(f"На скільки днів ви хочете отримати книгу? Максимальний термін — {MAX_BORROW_DAYS} днів.")


@router.message(RequestForm.days, F.text)
async def request_days(message: Message, state: FSMContext, settings: Settings) -> None:
    if not message.text.isdecimal() or not 1 <= int(message.text) <= MAX_BORROW_DAYS:
        await message.answer(f"Введіть число від 1 до {MAX_BORROW_DAYS}.")
        return
    days = int(message.text)
    data = await state.get_data()
    due_date = datetime.now(ZoneInfo(settings.timezone)).date().fromordinal(
        datetime.now(ZoneInfo(settings.timezone)).date().toordinal() + days
    )
    await state.update_data(days=days)
    await state.set_state(RequestForm.confirmation)
    await message.answer(
        "📚 <b>Перевірте вашу заявку</b>\n\n"
        f"Книга: {escape(data['book_title'])}\n"
        f"Ім'я: {escape(data['full_name'])}\n"
        f"Вік: {data['age']}\n"
        f"Клас: {escape(data['class_name'])}\n"
        f"Термін: {days} днів\n"
        f"Дата повернення: {due_date:%d.%m.%Y}",
        reply_markup=request_confirmation_keyboard(),
    )


@router.callback_query(RequestForm.confirmation, RequestDecisionCallback.filter(F.action == "cancel"))
async def cancel_request(query: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    await query.answer("Заявку скасовано.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)
        await query.message.answer(
            "Реєстрацію скасовано.",
            reply_markup=main_menu(
                query.from_user.id in settings.admin_ids,
                query.from_user.id in settings.teacher_ids,
            ),
        )


@router.callback_query(RequestForm.confirmation, RequestDecisionCallback.filter(F.action == "confirm"))
async def confirm_request(
    query: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    data = await state.get_data()
    if not data.get("book_id") or not data.get("days"):
        await state.clear()
        await query.answer("Дані заявки застаріли. Почніть спочатку.", show_alert=True)
        if query.message:
            await query.message.answer(
                "Головне меню:",
                reply_markup=main_menu(
                    query.from_user.id in settings.admin_ids,
                    query.from_user.id in settings.teacher_ids,
                ),
            )
        return
    local_today = datetime.now(ZoneInfo(settings.timezone)).date()
    try:
        async with session_factory() as session:
            request_id = await create_request(
                session,
                telegram_user=query.from_user,
                book_id=data["book_id"],
                full_name=data["full_name"],
                age=data["age"],
                class_name=data["class_name"],
                days=data["days"],
                today=local_today,
            )
    except (NoCopiesError, NotFoundError, LibraryError) as error:
        await state.clear()
        await query.answer(str(error), show_alert=True)
        if query.message:
            await query.message.answer(
                "Головне меню:",
                reply_markup=main_menu(
                    query.from_user.id in settings.admin_ids,
                    query.from_user.id in settings.teacher_ids,
                ),
            )
        return

    await state.clear()
    await query.answer("Заявку надіслано адміністратору.")
    if query.message:
        await query.message.edit_reply_markup(reply_markup=None)
        await query.message.answer(
            "✅ Заявку надіслано. Ми повідомимо вас про рішення.",
            reply_markup=main_menu(
                query.from_user.id in settings.admin_ids,
                query.from_user.id in settings.teacher_ids,
            ),
        )
    due_date = local_today.fromordinal(local_today.toordinal() + data["days"])
    username = f"@{query.from_user.username}" if query.from_user.username else "не вказано"
    admin_text = (
        "🔔 <b>НОВА ЗАЯВКА НА КНИГУ</b>\n\n"
        f"📚 Книга: {escape(data['book_title'])}\n"
        f"👤 Учень: {escape(data['full_name'])}\n"
        f"🎂 Вік: {data['age']}\n"
        f"🏫 Клас: {escape(data['class_name'])}\n"
        f"📅 Термін: {data['days']} днів\n"
        f"📆 Повернути до: {due_date:%d.%m.%Y}\n"
        f"Telegram: {escape(username)} · ID {query.from_user.id}"
    )
    await notify_admins(query.bot, settings.admin_ids, admin_text, request_id)


@router.message(RequestForm.full_name)
@router.message(RequestForm.age)
@router.message(RequestForm.class_name)
@router.message(RequestForm.days)
async def request_non_text(message: Message) -> None:
    await message.answer("Будь ласка, надішліть відповідь текстом.")