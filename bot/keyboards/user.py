from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup


class BookCallback(CallbackData, prefix="book"):
    action: str
    value: int


class RequestStartCallback(CallbackData, prefix="requeststart"):
    book_id: int


class RequestDecisionCallback(CallbackData, prefix="requestdecision"):
    action: str


class WaitlistCallback(CallbackData, prefix="waitlist"):
    action: str
    book_id: int


class RenewalCallback(CallbackData, prefix="renewal"):
    action: str
    borrowing_id: int
    days: int


class ReturnIssueCallback(CallbackData, prefix="returnissue"):
    borrowing_id: int


class ProfileCallback(CallbackData, prefix="profile"):
    action: str


class CatalogCallback(CallbackData, prefix="catalog"):
    action: str
    category_id: int
    available_only: bool
    page: int


class ReadingCollectionCallback(CallbackData, prefix="collection"):
    action: str
    collection_id: int
    available_only: bool


class ReviewCallback(CallbackData, prefix="review"):
    borrowing_id: int
    rating: int


class TeacherBookCallback(CallbackData, prefix="teacherbook"):
    book_id: int


class BookSuggestionAdminCallback(CallbackData, prefix="booksuggestion"):
    action: str
    suggestion_id: int


class BookReservationAdminCallback(CallbackData, prefix="bookreservation"):
    action: str
    reservation_id: int


def main_menu(is_admin: bool = False, is_teacher: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🧭 Мій огляд"), KeyboardButton(text="📚 Добірки")],
        [KeyboardButton(text="📖 Книги"), KeyboardButton(text="🗂 Категорії")],
        [KeyboardButton(text="🔎 Пошук книги")],
        [KeyboardButton(text="📚 Мої книги"), KeyboardButton(text="📋 Мої заявки")],
        [KeyboardButton(text="📚 Історія книг"), KeyboardButton(text="⌛ Моя черга")],
        [KeyboardButton(text="👤 Мій профіль"), KeyboardButton(text="ℹ️ Правила")],
    ]
    if is_admin:
        rows.append([KeyboardButton(text="🔐 Адмін-панель")])
    if is_teacher:
        rows.append([KeyboardButton(text="🏫 Огляд класу"), KeyboardButton(text="🗓 Бронювання книг")])
    rows.append([KeyboardButton(text="📮 Запропонувати книгу")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def book_list_keyboard(books, page: int, pages: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"📘 {book.title[:54]}",
            callback_data=BookCallback(action="open", value=book.id).pack(),
        )]
        for book in books
    ]
    if pages > 1:
        controls = []
        if page > 0:
            controls.append(InlineKeyboardButton(
                text="⬅️ Попередня",
                callback_data=BookCallback(action="page", value=page - 1).pack(),
            ))
        if page + 1 < pages:
            controls.append(InlineKeyboardButton(
                text="Наступна ➡️",
                callback_data=BookCallback(action="page", value=page + 1).pack(),
            ))
        rows.append(controls)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def catalog_category_keyboard() -> InlineKeyboardMarkup:
    from bot.constants import BOOK_CATEGORIES

    rows = [[InlineKeyboardButton(
        text="📚 Усі категорії",
        callback_data=CatalogCallback(
            action="select", category_id=0, available_only=False, page=0
        ).pack(),
    )]]
    rows.extend([
        [
        InlineKeyboardButton(
            text=category,
            callback_data=CatalogCallback(
                action="select", category_id=index + 1, available_only=False, page=0
            ).pack(),
        )
        ]
        for index, category in enumerate(BOOK_CATEGORIES)
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def filtered_book_list_keyboard(
    books,
    page: int,
    pages: int,
    category_id: int,
    available_only: bool,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        text=f"📘 {book.title[:54]}",
        callback_data=BookCallback(action="open", value=book.id).pack(),
    )] for book in books]
    controls = []
    if page > 0:
        controls.append(InlineKeyboardButton(
            text="⬅️",
            callback_data=CatalogCallback(
                action="page", category_id=category_id, available_only=available_only, page=page - 1
            ).pack(),
        ))
    if page + 1 < pages:
        controls.append(InlineKeyboardButton(
            text="➡️",
            callback_data=CatalogCallback(
                action="page", category_id=category_id, available_only=available_only, page=page + 1
            ).pack(),
        ))
    if controls:
        rows.append(controls)
    rows.append([InlineKeyboardButton(
        text="Показати всі книги" if available_only else "✅ Лише доступні",
        callback_data=CatalogCallback(
            action="toggle", category_id=category_id, available_only=not available_only, page=0
        ).pack(),
    )])
    rows.append([InlineKeyboardButton(
        text="🗂 Обрати категорію",
        callback_data=CatalogCallback(
            action="categories", category_id=category_id, available_only=available_only, page=0
        ).pack(),
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reading_collection_list_keyboard(collections) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"📚 {collection.title[:48]}",
            callback_data=ReadingCollectionCallback(
                action="open",
                collection_id=collection.id,
                available_only=False,
            ).pack(),
        )]
        for collection in collections
    ])


def reading_collection_books_keyboard(
    collection_id: int,
    books,
    available_only: bool,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        text=f"📘 {book.title[:38]} · {book.available_copies}/{book.total_copies}",
        callback_data=BookCallback(action="open", value=book.id).pack(),
    )] for book in books]
    rows.append([InlineKeyboardButton(
        text="Показати всі книги" if available_only else "✅ Лише доступні",
        callback_data=ReadingCollectionCallback(
            action="toggle",
            collection_id=collection_id,
            available_only=not available_only,
        ).pack(),
    )])
    rows.append([InlineKeyboardButton(
        text="⬅️ До добірок",
        callback_data=ReadingCollectionCallback(
            action="list",
            collection_id=0,
            available_only=False,
        ).pack(),
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def review_rating_keyboard(borrowing_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"{rating} ⭐",
            callback_data=ReviewCallback(borrowing_id=borrowing_id, rating=rating).pack(),
        )
        for rating in range(1, 6)
    ]])


def book_detail_keyboard(book_id: int, available: bool, is_waitlisted: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if available:
        rows.append([InlineKeyboardButton(
            text="📚 Зареєструватися на отримання",
            callback_data=RequestStartCallback(book_id=book_id).pack(),
        )])
    else:
        rows.append([InlineKeyboardButton(
            text="⌛ Покинути чергу" if is_waitlisted else "🔔 Повідомити про наявність",
            callback_data=WaitlistCallback(
                action="leave" if is_waitlisted else "join",
                book_id=book_id,
            ).pack(),
        )])
    rows.append([InlineKeyboardButton(
        text="⬅️ До списку книг",
        callback_data=BookCallback(action="page", value=0).pack(),
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def waitlist_notification_keyboard(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="📚 Перейти до заявки",
            callback_data=RequestStartCallback(book_id=book_id).pack(),
        )
    ]])


def renewal_keyboard(borrowing_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="+7 днів",
            callback_data=RenewalCallback(
                action="request", borrowing_id=borrowing_id, days=7
            ).pack(),
        ),
        InlineKeyboardButton(
            text="+14 днів",
            callback_data=RenewalCallback(
                action="request", borrowing_id=borrowing_id, days=14
            ).pack(),
        ),
    ]])


def reminder_actions_keyboard(borrowing_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"+{days} днів",
                callback_data=RenewalCallback(
                    action="request", borrowing_id=borrowing_id, days=days
                ).pack(),
            )
            for days in (7, 14)
        ],
        [InlineKeyboardButton(
            text="Не встигаю повернути",
            callback_data=ReturnIssueCallback(borrowing_id=borrowing_id).pack(),
        )],
    ])


def profile_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✏️ Редагувати профіль",
            callback_data=ProfileCallback(action="edit").pack(),
        )],
        [InlineKeyboardButton(
            text="🗑 Видалити мої дані",
            callback_data=ProfileCallback(action="delete").pack(),
        )],
    ])


def delete_profile_confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Так, видалити",
            callback_data=ProfileCallback(action="confirm_delete").pack(),
        ),
        InlineKeyboardButton(
            text="Скасувати",
            callback_data=ProfileCallback(action="cancel_delete").pack(),
        ),
    ]])


def request_confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="✅ Надіслати заявку",
            callback_data=RequestDecisionCallback(action="confirm").pack(),
        )],
        [InlineKeyboardButton(
            text="❌ Скасувати",
            callback_data=RequestDecisionCallback(action="cancel").pack(),
        )],
    ])


def cancel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Скасувати")]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def teacher_book_picker(books) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"📘 {book.title[:48]} · {book.available_copies}/{book.total_copies}",
            callback_data=TeacherBookCallback(book_id=book.id).pack(),
        )
    ] for book in books])


def book_suggestion_admin_keyboard(suggestion_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Розглянуто",
            callback_data=BookSuggestionAdminCallback(action="approve", suggestion_id=suggestion_id).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Відхилити",
            callback_data=BookSuggestionAdminCallback(action="reject", suggestion_id=suggestion_id).pack(),
        ),
    ]])


def book_reservation_admin_keyboard(reservation_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Підтвердити",
            callback_data=BookReservationAdminCallback(action="approve", reservation_id=reservation_id).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Відхилити",
            callback_data=BookReservationAdminCallback(action="reject", reservation_id=reservation_id).pack(),
        ),
    ]])