from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup


class AdminCallback(CallbackData, prefix="admin"):
    action: str
    value: int


class RequestAdminCallback(CallbackData, prefix="adminrequest"):
    action: str
    request_id: int


class BorrowingCallback(CallbackData, prefix="borrowing"):
    action: str
    borrowing_id: int


class RenewalAdminCallback(CallbackData, prefix="adminrenewal"):
    action: str
    request_id: int


class ReadingCollectionAdminCallback(CallbackData, prefix="admincollection"):
    action: str
    value: int
    page: int


class CategorySelectCallback(CallbackData, prefix="bookcategory"):
    category_id: int


def admin_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="➕ Додати книгу"), KeyboardButton(text="🗂 Керувати книгами")],
        [KeyboardButton(text="📨 Заявки"), KeyboardButton(text="📚 Видати / Повернення")],
        [KeyboardButton(text="📚 Добірки читання")],
        [KeyboardButton(text="📮 Пропозиції книг"), KeyboardButton(text="🗓 Запити бронювання")],
        [KeyboardButton(text="🔁 Продовження"), KeyboardButton(text="📊 Статистика")],
        [KeyboardButton(text="📥 Excel-звіт"), KeyboardButton(text="💾 Резервна копія")],
        [KeyboardButton(text="📤 Excel-каталог"), KeyboardButton(text="📥 Імпорт книг")],
        [KeyboardButton(text="📸 Імпорт фото")],
        [KeyboardButton(text="📜 Журнал дій")],
        [KeyboardButton(text="⬅️ Головне меню")],
    ], resize_keyboard=True)


def admin_book_list(books) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=f"{'📘' if book.is_active else '📦'} {book.title[:48]}",
            callback_data=AdminCallback(action="book", value=book.id).pack(),
        )
    ] for book in books])


def admin_book_actions(book_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Назва", callback_data=AdminCallback(action="edit_title", value=book_id).pack()),
         InlineKeyboardButton(text="✏️ Автор", callback_data=AdminCallback(action="edit_author", value=book_id).pack())],
        [InlineKeyboardButton(text="✏️ Опис", callback_data=AdminCallback(action="edit_description", value=book_id).pack()),
         InlineKeyboardButton(text="🖼 Фото", callback_data=AdminCallback(action="edit_photo", value=book_id).pack())],
        [InlineKeyboardButton(text="🗂 Категорія", callback_data=AdminCallback(action="edit_category", value=book_id).pack())],
        [InlineKeyboardButton(text="🔢 Кількість", callback_data=AdminCallback(action="edit_copies", value=book_id).pack())],
        [InlineKeyboardButton(text="📦 Архівувати книгу", callback_data=AdminCallback(action="archive", value=book_id).pack())],
    ])


def pending_request_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Схвалити",
            callback_data=RequestAdminCallback(action="approve", request_id=request_id).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Відхилити",
            callback_data=RequestAdminCallback(action="reject", request_id=request_id).pack(),
        ),
    ]])


def borrowing_keyboard(borrowing_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Зареєструвати повернення",
            callback_data=BorrowingCallback(action="return", borrowing_id=borrowing_id).pack(),
        )
    ]])


def renewal_admin_keyboard(request_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Підтвердити продовження",
            callback_data=RenewalAdminCallback(action="approve", request_id=request_id).pack(),
        ),
        InlineKeyboardButton(
            text="❌ Відмовити в продовженні",
            callback_data=RenewalAdminCallback(action="reject", request_id=request_id).pack(),
        ),
    ]])


def reading_collection_picker(
    books,
    selected_ids: set[int],
    page: int,
    pages: int,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(
        text=f"{'✅' if book.id in selected_ids else '▫️'} {book.title[:48]}",
        callback_data=ReadingCollectionAdminCallback(
            action="toggle", value=book.id, page=page
        ).pack(),
    )] for book in books]
    controls = []
    if page > 0:
        controls.append(InlineKeyboardButton(
            text="⬅️",
            callback_data=ReadingCollectionAdminCallback(
                action="page", value=page - 1, page=page - 1
            ).pack(),
        ))
    if page + 1 < pages:
        controls.append(InlineKeyboardButton(
            text="➡️",
            callback_data=ReadingCollectionAdminCallback(
                action="page", value=page + 1, page=page + 1
            ).pack(),
        ))
    if controls:
        rows.append(controls)
    rows.append([InlineKeyboardButton(
        text=f"💾 Зберегти добірку ({len(selected_ids)} вибрано)",
        callback_data=ReadingCollectionAdminCallback(action="save", value=0, page=page).pack(),
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def category_select_keyboard() -> InlineKeyboardMarkup:
    from bot.constants import BOOK_CATEGORIES

    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=category,
            callback_data=CategorySelectCallback(category_id=index).pack(),
        )]
        for index, category in enumerate(BOOK_CATEGORIES)
    ])