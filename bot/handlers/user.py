from html import escape
import re

from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from sqlalchemy import select

from bot.config import Settings
from bot.constants import MAX_BORROW_DAYS
from bot.database.database import session_factory
from bot.database.models import Borrowing, Book, RenewalRequest, User
from bot.keyboards.user import cancel_keyboard, main_menu, profile_keyboard, renewal_keyboard
from bot.services.library import get_or_create_user
from bot.states.forms import ProfileForm

router = Router()


@router.message(CommandStart())
async def start(message: Message, settings: Settings, state: FSMContext) -> None:
    await state.clear()
    is_staff = message.from_user.id in settings.admin_ids or message.from_user.id in settings.teacher_ids
    async with session_factory() as session:
        user = await get_or_create_user(session, message.from_user)
        profile_complete = all((user.full_name, user.age, user.class_name))
    if not profile_complete and not is_staff:
        await state.set_state(ProfileForm.full_name)
        await message.answer(
            "Створімо ваш профіль учня. Введіть ім'я та прізвище:",
            reply_markup=cancel_keyboard(),
        )
        return

    await message.answer(
        "📚 <b>Бібліотека</b>\nОберіть, що бажаєте зробити:",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )


@router.message(ProfileForm.full_name)
async def profile_name(message: Message, state: FSMContext) -> None:
    full_name = " ".join((message.text or "").split())
    if not 3 <= len(full_name) <= 120 or not re.fullmatch(r"[A-Za-zА-ЯІЇЄҐа-яіїєґ'’ -]+", full_name):
        await message.answer("Введіть ім'я та прізвище українськими або латинськими літерами.")
        return
    await state.update_data(full_name=full_name)
    await state.set_state(ProfileForm.age)
    await message.answer("Введіть ваш вік:")


@router.message(ProfileForm.age)
async def profile_age(message: Message, state: FSMContext) -> None:
    age_text = (message.text or "").strip()
    if not age_text.isdecimal() or not 5 <= int(age_text) <= 120:
        await message.answer("Вік має бути числом від 5 до 120. Введіть ще раз:")
        return
    await state.update_data(age=int(age_text))
    await state.set_state(ProfileForm.class_name)
    await message.answer("Введіть ваш клас, наприклад 7-А, 9-Б або 11:")


@router.message(ProfileForm.class_name)
async def profile_class(message: Message, state: FSMContext, settings: Settings) -> None:
    raw_class = "".join((message.text or "").upper().split())
    raw_class = re.sub(r"^(\d{1,2})([А-ЯІЇЄҐ])$", r"\1-\2", raw_class)
    if not re.fullmatch(r"(?:[1-9]|1[0-2])(?:-[А-ЯІЇЄҐ])?", raw_class):
        await message.answer("Вкажіть клас у форматі 7-А, 9-Б або 11.")
        return
    data = await state.get_data()
    async with session_factory() as session:
        user = await get_or_create_user(session, message.from_user)
        user.full_name = data["full_name"]
        user.age = data["age"]
        user.class_name = raw_class
        await session.commit()
    await state.clear()
    await message.answer(
        "✅ Профіль оновлено. Дані збережено для наступних заявок.",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )


@router.message(lambda message: message.text == "👤 Мій профіль")
async def my_profile(message: Message) -> None:
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.telegram_id == message.from_user.id))
    if user is None or not all((user.full_name, user.age, user.class_name)):
        await message.answer("Профіль ще не заповнено. Натисніть /start, щоб створити його.")
        return
    username = f"@{user.username}" if user.username else "не вказано"
    await message.answer(
        "👤 <b>Мій профіль</b>\n"
        f"Ім'я та прізвище: {escape(user.full_name)}\n"
        f"Telegram: {escape(username)}\n"
        f"Вік: {user.age}\n"
        f"Клас: {escape(user.class_name)}",
        reply_markup=profile_keyboard(),
    )


@router.message(lambda message: message.text == "📚 Мої книги")
async def my_books(message: Message) -> None:
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.telegram_id == message.from_user.id))
        if user is None:
            await message.answer("Спочатку натисніть /start.")
            return
        rows = (await session.execute(
            select(Borrowing, Book)
            .join(Book, Book.id == Borrowing.book_id)
            .where(Borrowing.user_id == user.id, Borrowing.status == "active")
            .order_by(Borrowing.due_date)
        )).all()
        pending_renewal_ids = set()
        if rows:
            pending_renewal_ids = set((await session.scalars(
                select(RenewalRequest.borrowing_id).where(
                    RenewalRequest.borrowing_id.in_([borrowing.id for borrowing, _ in rows]),
                    RenewalRequest.status == "pending",
                )
            )).all())
    if not rows:
        await message.answer("У вас поки немає книг на руках.")
        return
    await message.answer("📚 <b>Ваші активні книги</b>")
    for borrowing, book in rows:
        text = (
            f"📕 <b>{escape(book.title)}</b>\n"
            f"Отримано: {borrowing.issued_at:%d.%m.%Y}\n"
            f"Повернути до: {borrowing.due_date:%d.%m.%Y}\n"
            "Статус: видано"
        )
        if borrowing.id in pending_renewal_ids:
            text += "\n⏳ Запит на продовження очікує рішення."
            await message.answer(text)
        else:
            await message.answer(text, reply_markup=renewal_keyboard(borrowing.id))


@router.message(lambda message: message.text == "ℹ️ Правила")
async def rules(message: Message) -> None:
    await message.answer(
        "ℹ️ <b>Правила бібліотеки</b>\n"
        "• Заявку потрібно дочекатися схвалення бібліотекарем.\n"
        f"• Книгу можна отримати максимум на {MAX_BORROW_DAYS} днів.\n"
        "• Поверніть книгу вчасно та в належному стані.\n"
        "• Якщо потрібне продовження, зверніться до бібліотекаря."
    )


@router.message(lambda message: message.text == "⬅️ Головне меню")
async def back_to_main(message: Message, settings: Settings, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "📚 Бібліотека. Оберіть розділ:",
        reply_markup=main_menu(
            message.from_user.id in settings.admin_ids,
            message.from_user.id in settings.teacher_ids,
        ),
    )