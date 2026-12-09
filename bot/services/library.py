from datetime import date, datetime, timedelta
from pathlib import PurePosixPath
from re import fullmatch
from zipfile import BadZipFile, ZipFile

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.constants import BOOK_CATEGORIES, MAX_BORROW_DAYS
from bot.database.models import (
    AdminAuditLog,
    Book,
    BookPhoto,
    BookRequest,
    BookReservation,
    BookReview,
    BookSuggestion,
    BookWaitlist,
    Borrowing,
    BotSetting,
    ReadingCollection,
    ReadingCollectionBook,
    RenewalRequest,
    User,
    utc_now,
)


class LibraryError(Exception):
    """Очікувана помилка бізнес-правил бібліотеки."""


class NotFoundError(LibraryError):
    pass


class AlreadyProcessedError(LibraryError):
    pass


class NoCopiesError(LibraryError):
    pass


class ActiveLoansError(LibraryError):
    pass


async def get_or_create_user(session: AsyncSession, telegram_user) -> User:
    user = await session.scalar(select(User).where(User.telegram_id == telegram_user.id))
    if user is None:
        user = User(telegram_id=telegram_user.id, username=telegram_user.username)
        session.add(user)
        await session.commit()
        await session.refresh(user)
    elif user.username != telegram_user.username:
        user.username = telegram_user.username
        await session.commit()
    return user


async def list_books(
    session: AsyncSession,
    page: int = 0,
    page_size: int = 8,
    *,
    category: str | None = None,
    available_only: bool = False,
):
    filters = [Book.is_active.is_(True)]
    if category:
        filters.append(Book.category == category)
    if available_only:
        filters.append(Book.available_copies > 0)
    count = await session.scalar(select(func.count(Book.id)).where(*filters)) or 0
    pages = max(1, (count + page_size - 1) // page_size)
    page = min(max(page, 0), pages - 1)
    books = list((await session.scalars(
        select(Book)
        .where(*filters)
        .order_by(Book.title)
        .offset(page * page_size)
        .limit(page_size)
    )).all())
    return books, page, pages


async def search_books(
    session: AsyncSession,
    query: str,
    *,
    category: str | None = None,
    available_only: bool = False,
):
    escaped = query.strip().casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"

    def folded(column):
        return func.py_lower(column)

    filters = [
        Book.is_active.is_(True),
        (
            folded(Book.title).like(pattern, escape="\\")
            | folded(Book.author).like(pattern, escape="\\")
            | folded(Book.category).like(pattern, escape="\\")
        ),
    ]
    if category:
        filters.append(Book.category == category)
    if available_only:
        filters.append(Book.available_copies > 0)
    return list((await session.scalars(
        select(Book)
        .where(*filters)
        .order_by(Book.title)
        .limit(40)
    )).all())


async def student_overview(session: AsyncSession, telegram_id: int) -> dict | None:
    user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if user is None:
        return None
    borrowings = (await session.execute(
        select(Borrowing, Book)
        .join(Book, Book.id == Borrowing.book_id)
        .where(Borrowing.user_id == user.id, Borrowing.status == "active")
        .order_by(Borrowing.due_date)
    )).all()
    requests = (await session.execute(
        select(BookRequest, Book)
        .join(Book, Book.id == BookRequest.book_id)
        .where(BookRequest.user_id == user.id)
        .order_by(BookRequest.created_at.desc())
        .limit(5)
    )).all()
    queue_rows = (await session.execute(
        select(BookWaitlist, Book)
        .join(Book, Book.id == BookWaitlist.book_id)
        .where(BookWaitlist.status.in_(("waiting", "notified")))
        .order_by(BookWaitlist.book_id, BookWaitlist.created_at, BookWaitlist.id)
    )).all()
    positions = {}
    book_positions = {}
    for entry, book in queue_rows:
        position = book_positions.get(entry.book_id, 0) + 1
        book_positions[entry.book_id] = position
        if entry.user_id == user.id:
            positions[entry.id] = (entry, book, position)
    return {
        "borrowings": borrowings,
        "requests": requests,
        "waitlist": list(positions.values()),
    }


async def list_reading_collections(session: AsyncSession) -> list[ReadingCollection]:
    return list((await session.scalars(
        select(ReadingCollection)
        .where(ReadingCollection.is_active.is_(True))
        .order_by(ReadingCollection.title)
    )).all())


async def reading_collection_books(
    session: AsyncSession,
    collection_id: int,
    *,
    available_only: bool = False,
) -> list[Book]:
    filters = [
        ReadingCollectionBook.collection_id == collection_id,
        Book.is_active.is_(True),
    ]
    if available_only:
        filters.append(Book.available_copies > 0)
    return list((await session.scalars(
        select(Book)
        .join(ReadingCollectionBook, ReadingCollectionBook.book_id == Book.id)
        .join(ReadingCollection, ReadingCollection.id == ReadingCollectionBook.collection_id)
        .where(ReadingCollection.is_active.is_(True), *filters)
        .order_by(Book.title)
    )).all())


async def create_reading_collection(
    session: AsyncSession,
    *,
    title: str,
    description: str,
    book_ids: list[int],
) -> int:
    unique_book_ids = set(book_ids)
    if not unique_book_ids:
        raise LibraryError("Оберіть хоча б одну книгу для добірки.")
    if len(unique_book_ids) > 20:
        raise LibraryError("У добірці може бути не більше 20 книг.")
    async with session.begin():
        active_book_ids = set((await session.scalars(
            select(Book.id).where(Book.id.in_(unique_book_ids), Book.is_active.is_(True))
        )).all())
        if active_book_ids != unique_book_ids:
            raise NotFoundError("Одна або кілька книг більше недоступні в каталозі.")
        collection = ReadingCollection(title=title, description=description)
        session.add(collection)
        await session.flush()
        session.add_all(
            ReadingCollectionBook(collection_id=collection.id, book_id=book_id)
            for book_id in unique_book_ids
        )
        collection_id = collection.id
    return collection_id


async def join_waitlist(session: AsyncSession, *, telegram_user, book_id: int) -> int:
    async with session.begin():
        book = await session.get(Book, book_id)
        if book is None or not book.is_active:
            raise NotFoundError("Книгу не знайдено або її архівовано.")
        if book.available_copies > 0:
            raise LibraryError("Книга вже доступна. Відкрийте її в каталозі, щоб подати заявку.")
        user = await session.scalar(select(User).where(User.telegram_id == telegram_user.id))
        if user is None:
            user = User(telegram_id=telegram_user.id, username=telegram_user.username)
            session.add(user)
            await session.flush()
        entry = await session.scalar(
            select(BookWaitlist).where(
                BookWaitlist.book_id == book_id,
                BookWaitlist.user_id == user.id,
            )
        )
        if entry is not None and entry.status in {"waiting", "notified"}:
            raise LibraryError("Ви вже записані в чергу на цю книгу.")
        if entry is None:
            entry = BookWaitlist(book_id=book_id, user_id=user.id)
            session.add(entry)
        else:
            entry.status = "waiting"
            entry.created_at = utc_now()
            entry.notified_at = None
        await session.flush()
        position = await session.scalar(
            select(func.count(BookWaitlist.id)).where(
                BookWaitlist.book_id == book_id,
                BookWaitlist.status.in_(("waiting", "notified")),
                or_(
                    BookWaitlist.created_at < entry.created_at,
                    and_(
                        BookWaitlist.created_at == entry.created_at,
                        BookWaitlist.id <= entry.id,
                    ),
                ),
            )
        ) or 1
    return position


async def leave_waitlist(session: AsyncSession, *, telegram_id: int, book_id: int) -> bool:
    async with session.begin():
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            return False
        entry = await session.scalar(
            select(BookWaitlist).where(
                BookWaitlist.book_id == book_id,
                BookWaitlist.user_id == user.id,
                BookWaitlist.status.in_(("waiting", "notified")),
            )
        )
        if entry is None:
            return False
        entry.status = "left"
    return True


async def claim_waitlist_notifications(session: AsyncSession, book_id: int) -> list[dict]:
    async with session.begin():
        book = await session.get(Book, book_id)
        if book is None or not book.is_active or book.available_copies < 1:
            return []
        pending_requests = await session.scalar(
            select(func.count(BookRequest.id)).where(
                BookRequest.book_id == book_id,
                BookRequest.status == "pending",
            )
        ) or 0
        already_notified = await session.scalar(
            select(func.count(BookWaitlist.id)).where(
                BookWaitlist.book_id == book_id,
                BookWaitlist.status == "notified",
            )
        ) or 0
        slots = max(0, book.available_copies - pending_requests - already_notified)
        if not slots:
            return []
        rows = (await session.execute(
            select(BookWaitlist, User)
            .join(User, User.id == BookWaitlist.user_id)
            .where(BookWaitlist.book_id == book_id, BookWaitlist.status == "waiting")
            .order_by(BookWaitlist.created_at, BookWaitlist.id)
            .limit(slots)
        )).all()
        notifications = []
        for entry, user in rows:
            entry.status = "notified"
            entry.notified_at = utc_now()
            notifications.append({"telegram_id": user.telegram_id, "book_title": book.title})
    return notifications


async def release_expired_waitlist_notifications(session: AsyncSession) -> list[int]:
    cutoff = utc_now() - timedelta(hours=24)
    async with session.begin():
        book_ids = list((await session.scalars(
            select(BookWaitlist.book_id)
            .where(
                BookWaitlist.status == "notified",
                BookWaitlist.notified_at < cutoff,
            )
            .distinct()
        )).all())
        if book_ids:
            await session.execute(
                update(BookWaitlist)
                .where(
                    BookWaitlist.book_id.in_(book_ids),
                    BookWaitlist.status == "notified",
                    BookWaitlist.notified_at < cutoff,
                )
                .values(status="waiting", created_at=utc_now(), notified_at=None)
            )
    return book_ids


async def create_renewal_request(
    session: AsyncSession,
    *,
    telegram_id: int,
    borrowing_id: int,
    days: int,
) -> dict:
    if not 1 <= days <= 14:
        raise LibraryError("Продовжити можна на 1–14 днів.")
    async with session.begin():
        borrowing = await session.scalar(
            select(Borrowing)
            .join(User, User.id == Borrowing.user_id)
            .where(
                Borrowing.id == borrowing_id,
                Borrowing.user_id == User.id,
                User.telegram_id == telegram_id,
                Borrowing.status == "active",
            )
        )
        if borrowing is None:
            raise NotFoundError("Активну видачу не знайдено.")
        pending = await session.scalar(
            select(RenewalRequest.id).where(
                RenewalRequest.borrowing_id == borrowing_id,
                RenewalRequest.status == "pending",
            )
        )
        if pending:
            raise LibraryError("Для цієї книги вже очікується рішення щодо продовження.")
        book = await session.get(Book, borrowing.book_id)
        user = await session.get(User, borrowing.user_id)
        if book is None or user is None:
            raise NotFoundError("Учня або книгу не знайдено.")
        request = RenewalRequest(borrowing_id=borrowing_id, requested_days=days)
        session.add(request)
        await session.flush()
        result = {
            "request_id": request.id,
            "telegram_id": telegram_id,
            "full_name": user.full_name or "Учень",
            "book_title": book.title,
            "due_date": borrowing.due_date,
            "requested_days": days,
        }
    return result


async def decide_renewal_request(
    session: AsyncSession,
    request_id: int,
    *,
    approve: bool,
    today: date | None = None,
    max_renewals: int = 2,
) -> dict:
    async with session.begin():
        request = await session.get(RenewalRequest, request_id)
        if request is None:
            raise NotFoundError("Заявку на продовження не знайдено.")
        if request.status != "pending":
            raise AlreadyProcessedError("Цю заявку на продовження вже оброблено.")
        borrowing = await session.get(Borrowing, request.borrowing_id)
        if borrowing is None:
            raise NotFoundError("Видачу не знайдено.")
        if borrowing.status != "active":
            if approve:
                raise NotFoundError("Видачу вже повернули; продовження неможливе.")
            request.status = "rejected"
            request.processed_at = utc_now()
            user = await session.get(User, borrowing.user_id)
            book = await session.get(Book, borrowing.book_id)
            return {
                "telegram_id": user.telegram_id if user else 0,
                "full_name": user.full_name or "Учень" if user else "Учень",
                "book_title": book.title if book else "Книга",
                "due_date": borrowing.due_date,
                "requested_days": request.requested_days,
            }
        user = await session.get(User, borrowing.user_id)
        book = await session.get(Book, borrowing.book_id)
        if user is None or book is None:
            raise NotFoundError("Учня або книгу не знайдено.")
        request.status = "approved" if approve else "rejected"
        request.processed_at = utc_now()
        if approve:
            renewals = await session.scalar(
                select(func.count(RenewalRequest.id)).where(
                    RenewalRequest.borrowing_id == borrowing.id,
                    RenewalRequest.status == "approved",
                )
            ) or 0
            if renewals >= max_renewals:
                raise LibraryError(f"Цю книгу можна продовжити не більше ніж на {max_renewals} разів.")
            proposed_due = date.fromordinal(
                borrowing.due_date.toordinal() + request.requested_days
            )
            if today is None:
                today = date.today()
            conflict = await session.scalar(
                select(func.count(BookReservation.id)).where(
                    BookReservation.book_id == borrowing.book_id,
                    BookReservation.status == "approved",
                    BookReservation.start_date <= proposed_due,
                    BookReservation.end_date >= today,
                )
            ) or 0
            if conflict:
                raise LibraryError("Продовження неможливе: книга підтверджено зарезервована на цей період.")
            borrowing.due_date = proposed_due
            borrowing.reminder_3d_sent = False
            borrowing.reminder_due_sent = False
            borrowing.reminder_overdue_sent = False
        result = {
            "telegram_id": user.telegram_id,
            "full_name": user.full_name or "Учень",
            "book_title": book.title,
            "due_date": borrowing.due_date,
            "requested_days": request.requested_days,
        }
    return result


async def library_statistics(session: AsyncSession, *, today: date) -> dict:
    active_books = await session.scalar(
        select(func.count(Book.id)).where(Book.is_active.is_(True))
    ) or 0
    available_copies = await session.scalar(
        select(func.coalesce(func.sum(Book.available_copies), 0)).where(Book.is_active.is_(True))
    ) or 0
    students = await session.scalar(select(func.count(User.id))) or 0
    active_loans = await session.scalar(
        select(func.count(Borrowing.id)).where(Borrowing.status == "active")
    ) or 0
    overdue_loans = await session.scalar(
        select(func.count(Borrowing.id)).where(
            Borrowing.status == "active",
            Borrowing.due_date < today,
        )
    ) or 0
    pending_requests = await session.scalar(
        select(func.count(BookRequest.id)).where(BookRequest.status == "pending")
    ) or 0
    popular_books = (await session.execute(
        select(Book.title, func.count(Borrowing.id).label("loan_count"))
        .join(Borrowing, Borrowing.book_id == Book.id)
        .group_by(Book.id, Book.title)
        .order_by(func.count(Borrowing.id).desc(), Book.title)
        .limit(5)
    )).all()
    return {
        "active_books": active_books,
        "available_copies": available_copies,
        "students": students,
        "active_loans": active_loans,
        "overdue_loans": overdue_loans,
        "pending_requests": pending_requests,
        "popular_books": popular_books,
    }


async def teacher_class_overview(session: AsyncSession, class_name: str) -> dict:
    active_books = list((await session.scalars(
        select(Book).where(Book.is_active.is_(True)).order_by(Book.title)
    )).all())
    borrowed_rows = (await session.execute(
        select(Book.title, func.count(Borrowing.id))
        .join(Borrowing, Borrowing.book_id == Book.id)
        .join(User, User.id == Borrowing.user_id)
        .where(
            User.class_name == class_name,
            Borrowing.status == "active",
            Book.is_active.is_(True),
        )
        .group_by(Book.id, Book.title)
        .order_by(Book.title)
    )).all()
    return {
        "class_name": class_name,
        "catalog": active_books,
        "borrowed": borrowed_rows,
        "active_loans": sum(count for _, count in borrowed_rows),
    }


async def create_book_suggestion(
    session: AsyncSession,
    *,
    telegram_id: int,
    submitter_name: str,
    title: str,
    author: str,
    reason: str,
) -> int:
    suggestion = BookSuggestion(
        telegram_id=telegram_id,
        submitter_name=submitter_name[:120],
        title=title[:200],
        author=author[:160],
        reason=reason[:500],
    )
    session.add(suggestion)
    await session.commit()
    await session.refresh(suggestion)
    return suggestion.id


async def decide_book_suggestion(session: AsyncSession, suggestion_id: int, *, approve: bool) -> dict:
    async with session.begin():
        suggestion = await session.get(BookSuggestion, suggestion_id)
        if suggestion is None:
            raise NotFoundError("Пропозицію книги не знайдено.")
        if suggestion.status != "pending":
            raise AlreadyProcessedError("Цю пропозицію вже розглянуто.")
        suggestion.status = "approved" if approve else "rejected"
        result = {
            "telegram_id": suggestion.telegram_id,
            "title": suggestion.title,
            "status": suggestion.status,
        }
    return result


async def create_book_reservation(
    session: AsyncSession,
    *,
    teacher_telegram_id: int,
    book_id: int,
    class_name: str,
    copies: int,
    start_date: date,
    end_date: date,
    today: date,
) -> int:
    if start_date < today or end_date < start_date:
        raise LibraryError("Вкажіть коректний період, який починається сьогодні або пізніше.")
    if not 1 <= copies <= 100:
        raise LibraryError("Кількість примірників має бути від 1 до 100.")
    if not 1 <= len(class_name) <= 40:
        raise LibraryError("Назва класу має містити від 1 до 40 символів.")
    async with session.begin():
        book = await session.scalar(select(Book).where(Book.id == book_id, Book.is_active.is_(True)))
        if book is None:
            raise NotFoundError("Книгу не знайдено або її архівовано.")
        if copies > book.total_copies:
            raise LibraryError(f"Кількість примірників не може перевищувати {book.total_copies}.")
        reservation = BookReservation(
            book_id=book_id,
            teacher_telegram_id=teacher_telegram_id,
            class_name=class_name,
            copies=copies,
            start_date=start_date,
            end_date=end_date,
        )
        session.add(reservation)
        await session.flush()
        reservation_id = reservation.id
    return reservation_id


async def decide_book_reservation(
    session: AsyncSession,
    reservation_id: int,
    *,
    approve: bool,
    today: date,
) -> dict:
    async with session.begin():
        reservation = await session.get(BookReservation, reservation_id)
        if reservation is None:
            raise NotFoundError("Бронювання не знайдено.")
        if reservation.status != "pending":
            raise AlreadyProcessedError("Це бронювання вже розглянуто.")
        book = await session.get(Book, reservation.book_id)
        if book is None or not book.is_active:
            raise NotFoundError("Книгу не знайдено або її архівовано.")
        if approve:
            if reservation.start_date < today:
                raise LibraryError("Період бронювання вже розпочався. Створіть новий запит.")
            available = await check_book_availability_for_period(
                session,
                book.id,
                reservation.start_date,
                reservation.end_date,
                reservation.copies,
                today,
            )
            if not available:
                raise NoCopiesError("На ці дати недостатньо вільних примірників.")
            reservation.status = "approved"
        else:
            reservation.status = "rejected"
        result = {
            "telegram_id": reservation.teacher_telegram_id,
            "book_title": book.title,
            "class_name": reservation.class_name,
            "copies": reservation.copies,
            "start_date": reservation.start_date,
            "end_date": reservation.end_date,
            "status": reservation.status,
        }
    return result


async def create_request(
    session: AsyncSession,
    *,
    telegram_user,
    book_id: int,
    full_name: str,
    age: int,
    class_name: str,
    days: int,
    today: date,
    max_active_loans: int = 5,
    max_pending_requests: int = 3,
) -> int:
    if not 1 <= days <= MAX_BORROW_DAYS:
        raise LibraryError(f"Книгу можна взяти на 1–{MAX_BORROW_DAYS} днів.")
    async with session.begin():
        book = await session.scalar(select(Book).where(Book.id == book_id, Book.is_active.is_(True)))
        if book is None:
            raise NotFoundError("Книгу не знайдено або її вже архівовано.")
        if book.available_copies < 1:
            raise NoCopiesError("Наразі всі примірники видані.")

        user = await session.scalar(select(User).where(User.telegram_id == telegram_user.id))
        if user is None:
            user = User(telegram_id=telegram_user.id, username=telegram_user.username)
            session.add(user)
            await session.flush()
        duplicate = await session.scalar(
            select(BookRequest.id).where(
                BookRequest.user_id == user.id,
                BookRequest.book_id == book_id,
                BookRequest.status == "pending",
            )
        )
        active_loan = await session.scalar(
            select(Borrowing.id).where(
                Borrowing.user_id == user.id,
                Borrowing.book_id == book_id,
                Borrowing.status == "active",
            )
        )
        if duplicate or active_loan:
            raise LibraryError("У вас вже є активна заявка або ця книга на руках.")

        active_loans_count = await session.scalar(
            select(func.count(Borrowing.id)).where(
                Borrowing.user_id == user.id,
                Borrowing.status == "active",
            )
        ) or 0
        pending_requests_count = await session.scalar(
            select(func.count(BookRequest.id)).where(
                BookRequest.user_id == user.id,
                BookRequest.status == "pending",
            )
        ) or 0
        if active_loans_count >= max_active_loans:
            raise LibraryError(f"У вас уже {max_active_loans} книг на руках. Спочатку поверніть їх.")
        if pending_requests_count >= max_pending_requests:
            raise LibraryError(f"У вас уже {max_pending_requests} очікувані заявки. Дочекайтеся рішення.")

        user.username = telegram_user.username
        user.full_name = full_name
        user.age = age
        user.class_name = class_name
        request = BookRequest(
            user=user,
            book=book,
            requested_days=days,
            requested_return_date=date.fromordinal(today.toordinal() + days),
        )
        session.add(request)
        await session.flush()
        waitlist_entry = await session.scalar(
            select(BookWaitlist).where(
                BookWaitlist.book_id == book_id,
                BookWaitlist.user_id == user.id,
                BookWaitlist.status.in_(("waiting", "notified")),
            )
        )
        if waitlist_entry is not None:
            waitlist_entry.status = "fulfilled"
        request_id = request.id
    return request_id


async def approve_request(session: AsyncSession, request_id: int, today: date | None = None) -> dict:
    if today is None:
        today = date.today()
    async with session.begin():
        request = await session.scalar(select(BookRequest).where(BookRequest.id == request_id))
        if request is None:
            raise NotFoundError("Заявку не знайдено.")
        if request.status != "pending":
            raise AlreadyProcessedError("Цю заявку вже оброблено.")
        user = await session.get(User, request.user_id)
        book = await session.get(Book, request.book_id)
        if user is None or book is None:
            raise NotFoundError("Учня або книгу не знайдено.")
        if not book.is_active:
            raise NoCopiesError("Книгу архівовано; видача неможлива.")

        due_date = today + timedelta(days=request.requested_days)
        available = await check_book_availability_for_period(
            session,
            book.id,
            today,
            due_date,
            1,
            today,
        )
        if not available:
            raise NoCopiesError("Вільні примірники зарезервовано для шкільного заходу на цей період.")

        changed_request = await session.execute(
            update(BookRequest)
            .where(BookRequest.id == request_id, BookRequest.status == "pending")
            .values(status="approved", processed_at=utc_now())
        )
        if changed_request.rowcount != 1:
            raise AlreadyProcessedError("Цю заявку вже оброблено.")
        changed = await session.execute(
            update(Book)
            .where(Book.id == request.book_id, Book.available_copies > 0)
            .values(available_copies=Book.available_copies - 1)
        )
        if changed.rowcount != 1:
            raise NoCopiesError("Усі примірники цієї книги вже видані.")

        session.add(Borrowing(
            user_id=request.user_id,
            book_id=request.book_id,
            due_date=due_date,
        ))
        result = {
            "telegram_id": user.telegram_id,
            "full_name": user.full_name or "Учень",
            "book_title": book.title,
            "due_date": due_date,
        }
    return result


async def reject_request(session: AsyncSession, request_id: int) -> dict:
    async with session.begin():
        request = await session.scalar(select(BookRequest).where(BookRequest.id == request_id))
        if request is None:
            raise NotFoundError("Заявку не знайдено.")
        if request.status != "pending":
            raise AlreadyProcessedError("Цю заявку вже оброблено.")
        user = await session.get(User, request.user_id)
        book = await session.get(Book, request.book_id)
        if user is None or book is None:
            raise NotFoundError("Учня або книгу не знайдено.")
        changed = await session.execute(
            update(BookRequest)
            .where(BookRequest.id == request_id, BookRequest.status == "pending")
            .values(status="rejected", processed_at=utc_now())
        )
        if changed.rowcount != 1:
            raise AlreadyProcessedError("Цю заявку вже оброблено.")
        result = {"telegram_id": user.telegram_id, "book_title": book.title, "book_id": book.id}
    return result


async def return_borrowing(session: AsyncSession, borrowing_id: int) -> dict:
    async with session.begin():
        borrowing = await session.scalar(select(Borrowing).where(Borrowing.id == borrowing_id))
        if borrowing is None:
            raise NotFoundError("Видачу не знайдено.")
        if borrowing.status != "active":
            raise AlreadyProcessedError("Цю книгу вже повернули.")
        user = await session.get(User, borrowing.user_id)
        book = await session.get(Book, borrowing.book_id)
        if user is None or book is None:
            raise NotFoundError("Учня або книгу не знайдено.")

        changed_borrowing = await session.execute(
            update(Borrowing)
            .where(Borrowing.id == borrowing_id, Borrowing.status == "active")
            .values(status="returned", returned_at=utc_now())
        )
        if changed_borrowing.rowcount != 1:
            raise AlreadyProcessedError("Цю книгу вже повернули.")
        changed = await session.execute(
            update(Book)
            .where(Book.id == book.id, Book.available_copies < Book.total_copies)
            .values(available_copies=Book.available_copies + 1)
        )
        if changed.rowcount != 1:
            raise LibraryError("Облік примірників не узгоджений; повернення не записано.")
        await session.execute(
            update(RenewalRequest)
            .where(
                RenewalRequest.borrowing_id == borrowing_id,
                RenewalRequest.status == "pending",
            )
            .values(status="cancelled", processed_at=utc_now())
        )
        result = {
            "telegram_id": user.telegram_id,
            "full_name": user.full_name or "Учень",
            "book_title": book.title,
            "book_id": book.id,
        }
    return result


async def add_book(
    session: AsyncSession,
    *,
    title: str,
    author: str,
    description: str,
    photo_file_id: str | None,
    copies: int,
    category: str = "Інше",
) -> int:
    book = Book(
        title=title,
        author=author,
        description=description,
        category=category,
        photo_file_id=photo_file_id,
        total_copies=copies,
        available_copies=copies,
    )
    session.add(book)
    await session.commit()
    await session.refresh(book)
    return book.id


async def set_book_import_group(session: AsyncSession, group_id: int) -> None:
    setting = await session.get(BotSetting, "book_import_group_id")
    if setting is None:
        session.add(BotSetting(key="book_import_group_id", value=str(group_id)))
    else:
        setting.value = str(group_id)
    await session.commit()


async def get_book_import_group(session: AsyncSession) -> int | None:
    setting = await session.get(BotSetting, "book_import_group_id")
    if setting is None:
        return None
    try:
        return int(setting.value)
    except ValueError:
        return None


async def create_book_from_group(
    session: AsyncSession,
    *,
    title: str,
    photos: list[bytes],
) -> int:
    title = title.strip()
    if not title or len(title) > 200:
        raise LibraryError("Назва книги має бути від 1 до 200 символів.")
    if not 1 <= len(photos) <= 10 or any(not photo for photo in photos):
        raise LibraryError("Для книги потрібно надіслати від 1 до 10 фото.")
    if any(len(photo) > 10 * 1024 * 1024 for photo in photos):
        raise LibraryError("Розмір одного фото не може перевищувати 10 МБ.")

    book = Book(
        title=title,
        author="Невідомий автор",
        description="",
        category="Інше",
        photo_data=photos[0],
        photo_extension=".jpg",
        total_copies=1,
        available_copies=1,
    )
    session.add(book)
    await session.flush()
    session.add_all(
        BookPhoto(
            book_id=book.id,
            position=position,
            photo_data=photo,
            photo_extension=".jpg",
        )
        for position, photo in enumerate(photos)
    )
    await session.commit()
    await session.refresh(book)
    return book.id


async def update_book_field(session: AsyncSession, book_id: int, field: str, value) -> None:
    async with session.begin():
        book = await session.scalar(select(Book).where(Book.id == book_id))
        if book is None:
            raise NotFoundError("Книгу не знайдено.")
        if field == "copies":
            active_count = await session.scalar(
                select(func.count(Borrowing.id)).where(
                    Borrowing.book_id == book_id,
                    Borrowing.status == "active",
                )
            ) or 0
            if value < active_count:
                raise ActiveLoansError(
                    f"Не можна встановити {value}: зараз видано примірників {active_count}."
                )
            book.total_copies = value
            book.available_copies = value - active_count
        elif field in {"title", "author", "description", "photo_file_id", "category"}:
            setattr(book, field, value)
            if field == "photo_file_id":
                book.photo_data = None
                book.photo_extension = None
                await session.execute(delete(BookPhoto).where(BookPhoto.book_id == book_id))
        else:
            raise LibraryError("Невідоме поле книги.")


async def archive_book(session: AsyncSession, book_id: int) -> None:
    async with session.begin():
        book = await session.scalar(select(Book).where(Book.id == book_id))
        if book is None:
            raise NotFoundError("Книгу не знайдено.")
        pending = await session.scalar(select(BookRequest.id).where(
            BookRequest.book_id == book_id, BookRequest.status == "pending"
        ))
        book.is_active = False
        if pending is not None:
            await session.execute(
                update(BookRequest)
                .where(BookRequest.book_id == book_id, BookRequest.status == "pending")
                .values(status="rejected", processed_at=utc_now())
            )


async def save_book_review(
    session: AsyncSession,
    *,
    telegram_id: int,
    borrowing_id: int,
    rating: int,
    comment: str,
) -> None:
    if not 1 <= rating <= 5:
        raise LibraryError("Оцінка має бути від 1 до 5.")
    if len(comment) > 500:
        raise LibraryError("Відгук має бути не довшим за 500 символів.")
    async with session.begin():
        borrowing = await session.scalar(
            select(Borrowing)
            .join(User, User.id == Borrowing.user_id)
            .where(
                Borrowing.id == borrowing_id,
                User.telegram_id == telegram_id,
                Borrowing.status == "returned",
            )
        )
        if borrowing is None:
            raise NotFoundError("Оцінити можна лише повернену вами книгу.")
        review = await session.scalar(
            select(BookReview).where(BookReview.borrowing_id == borrowing_id)
        )
        if review is None:
            review = BookReview(
                book_id=borrowing.book_id,
                user_id=borrowing.user_id,
                borrowing_id=borrowing_id,
                rating=rating,
                comment=comment,
            )
            session.add(review)
        else:
            review.rating = rating
            review.comment = comment


async def book_review_summary(session: AsyncSession, book_id: int) -> tuple[float | None, int, list]:
    aggregate = (await session.execute(
        select(func.avg(BookReview.rating), func.count(BookReview.id))
        .where(BookReview.book_id == book_id)
    )).one()
    reviews = (await session.execute(
        select(BookReview, User)
        .join(User, User.id == BookReview.user_id)
        .where(BookReview.book_id == book_id)
        .order_by(BookReview.created_at.desc())
        .limit(5)
    )).all()
    return aggregate[0], aggregate[1], reviews


async def delete_student_profile(session: AsyncSession, telegram_id: int) -> None:
    async with session.begin():
        user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
        if user is None:
            raise NotFoundError("Профіль не знайдено.")
        active_loan = await session.scalar(
            select(Borrowing.id).where(
                Borrowing.user_id == user.id,
                Borrowing.status == "active",
            )
        )
        pending_request = await session.scalar(
            select(BookRequest.id).where(
                BookRequest.user_id == user.id,
                BookRequest.status == "pending",
            )
        )
        if active_loan or pending_request:
            raise LibraryError(
                "Спочатку поверніть усі книги та дочекайтеся рішення за активними заявками."
            )
        borrowing_ids = select(Borrowing.id).where(Borrowing.user_id == user.id)
        await session.execute(
            update(AdminAuditLog)
            .where(AdminAuditLog.actor_telegram_id == telegram_id)
            .values(actor_telegram_id=None)
        )
        await session.execute(
            delete(RenewalRequest).where(RenewalRequest.borrowing_id.in_(borrowing_ids))
        )
        await session.execute(delete(BookReview).where(BookReview.user_id == user.id))
        await session.execute(delete(BookWaitlist).where(BookWaitlist.user_id == user.id))
        await session.execute(delete(BookRequest).where(BookRequest.user_id == user.id))
        await session.execute(delete(Borrowing).where(Borrowing.user_id == user.id))
        await session.delete(user)


async def record_admin_action(
    session: AsyncSession,
    *,
    actor_telegram_id: int,
    action: str,
    object_type: str,
    object_id: int | None = None,
    details: str = "",
) -> None:
    session.add(AdminAuditLog(
        actor_telegram_id=actor_telegram_id,
        action=action,
        object_type=object_type,
        object_id=object_id,
        details=details[:500],
    ))
    await session.commit()


async def build_excel_report(session: AsyncSession, *, today: date | None = None) -> bytes:
    from io import BytesIO
    from datetime import date as current_date

    from openpyxl import Workbook

    today = today or current_date.today()
    workbook = Workbook()
    books_sheet = workbook.active
    books_sheet.title = "Книги"
    books_sheet.append(("ID", "Назва", "Автор", "Категорія", "Доступно", "Усього", "Активна"))
    for book in (await session.scalars(select(Book).order_by(Book.title))).all():
        books_sheet.append((book.id, book.title, book.author, book.category, book.available_copies, book.total_copies, "Так" if book.is_active else "Ні"))

    students_sheet = workbook.create_sheet("Учні")
    students_sheet.append(("ID", "Ім'я та прізвище", "Telegram username", "Вік", "Клас", "Зареєстровано"))
    for user in (await session.scalars(select(User).order_by(User.full_name))).all():
        students_sheet.append((
            user.telegram_id,
            user.full_name or "",
            f"@{user.username}" if user.username else "",
            user.age,
            user.class_name or "",
            user.created_at.strftime("%d.%m.%Y"),
        ))

    loans_sheet = workbook.create_sheet("Видачі")
    loans_sheet.append(("ID", "Учень", "Клас", "Книга", "Отримано", "Повернути до", "Статус"))
    loan_rows = (await session.execute(
        select(Borrowing, Book, User)
        .join(Book, Book.id == Borrowing.book_id)
        .join(User, User.id == Borrowing.user_id)
        .order_by(Borrowing.due_date)
    )).all()
    for borrowing, book, user in loan_rows:
        loans_sheet.append((
            borrowing.id,
            user.full_name or "",
            user.class_name or "",
            book.title,
            borrowing.issued_at.strftime("%d.%m.%Y"),
            borrowing.due_date.strftime("%d.%m.%Y"),
            "Активна" if borrowing.status == "active" else "Повернена",
        ))

    overdue_sheet = workbook.create_sheet("Прострочення")
    overdue_sheet.append(("ID видачі", "Учень", "Клас", "Telegram ID", "Книга", "Повернути до", "Днів прострочено"))
    for borrowing, book, user in loan_rows:
        if borrowing.status == "active" and borrowing.due_date < today:
            overdue_sheet.append((
                borrowing.id,
                user.full_name or "",
                user.class_name or "",
                user.telegram_id,
                book.title,
                borrowing.due_date.strftime("%d.%m.%Y"),
                (today - borrowing.due_date).days,
            ))

    requests_sheet = workbook.create_sheet("Заявки")
    requests_sheet.append(("ID", "Учень", "Клас", "Книга", "Днів", "Дата повернення", "Статус", "Створено"))
    request_rows = (await session.execute(
        select(BookRequest, Book, User)
        .join(Book, Book.id == BookRequest.book_id)
        .join(User, User.id == BookRequest.user_id)
        .order_by(BookRequest.created_at.desc())
    )).all()
    for request, book, user in request_rows:
        requests_sheet.append((
            request.id,
            user.full_name or "",
            user.class_name or "",
            book.title,
            request.requested_days,
            request.requested_return_date.strftime("%d.%m.%Y"),
            request.status,
            request.created_at.strftime("%d.%m.%Y %H:%M"),
        ))

    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith(("=", "+", "-", "@")):
                    cell.value = f"'{cell.value}"
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column in sheet.columns:
            width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 40)
            sheet.column_dimensions[column[0].column_letter].width = width

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


async def build_book_catalog_excel(session: AsyncSession) -> bytes:
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Книги"
    headers = ("ID", "Назва", "Автор", "Категорія", "Опис", "Усього примірників")
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="315B52")
    for book in (await session.scalars(select(Book).order_by(Book.title))).all():
        sheet.append((
            book.id,
            book.title,
            book.author,
            book.category,
            book.description,
            book.total_copies,
        ))
        for cell in sheet[sheet.max_row][1:5]:
            cell.data_type = "s"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in {"A": 10, "B": 36, "C": 26, "D": 28, "E": 60, "F": 24}.items():
        sheet.column_dimensions[column].width = width

    instructions = workbook.create_sheet("Як користуватися")
    for line in (
        "Редагуйте дані на аркуші «Книги» та завантажте файл у боті.",
        "Щоб додати книгу, заповніть новий рядок і залиште ID порожнім.",
        "Щоб змінити книгу, не змінюйте її ID.",
        f"Категорія має бути зі списку: {', '.join(BOOK_CATEGORIES)}.",
        "У полі «Усього примірників» вказуйте загальну кількість, не лише вільні книги.",
        "Видалення рядка не видаляє книгу з каталогу.",
        "Для фото завантажте окремий ZIP: папки називайте ID або точною назвою книги.",
    ):
        instructions.append((line,))
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


async def import_book_catalog_excel(session: AsyncSession, content: bytes) -> dict[str, int]:
    from io import BytesIO

    from openpyxl import load_workbook

    expected_headers = ("ID", "Назва", "Автор", "Категорія", "Опис", "Усього примірників")
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as error:
        raise LibraryError("Не вдалося прочитати файл. Надішліть Excel-файл .xlsx.") from error

    try:
        if "Книги" not in workbook.sheetnames:
            raise LibraryError("У файлі немає аркуша «Книги». Завантажте шаблон каталогу.")
        rows = workbook["Книги"].iter_rows(values_only=True)
        headers = next(rows, None)
        if headers is None or tuple(headers[:len(expected_headers)]) != expected_headers:
            raise LibraryError("Заголовки таблиці не відповідають шаблону каталогу.")

        parsed_rows = []
        seen_ids = set()
        for row_number, row in enumerate(rows, start=2):
            if row_number > 10001:
                raise LibraryError("У файлі може бути не більше 10000 книг за один імпорт.")
            values = list(row[:len(expected_headers)])
            if not any(value is not None and str(value).strip() for value in values):
                continue
            values += [None] * (len(expected_headers) - len(values))
            raw_id, raw_title, raw_author, raw_category, raw_description, raw_copies = values
            book_id = None
            if raw_id is not None and str(raw_id).strip():
                try:
                    book_id = int(raw_id)
                    if isinstance(raw_id, bool) or float(raw_id) != book_id:
                        raise ValueError
                except (TypeError, ValueError) as error:
                    raise LibraryError(f"Рядок {row_number}: ID має бути цілим числом.") from error
                if book_id <= 0 or book_id in seen_ids:
                    raise LibraryError(f"Рядок {row_number}: ID має бути додатним і не повторюватися.")
                seen_ids.add(book_id)

            title = str(raw_title or "").strip()
            author = str(raw_author or "").strip()
            category = str(raw_category or "").strip()
            description = str(raw_description or "").strip()
            if not title or len(title) > 200:
                raise LibraryError(f"Рядок {row_number}: назва обов'язкова і має бути до 200 символів.")
            if not author or len(author) > 160:
                raise LibraryError(f"Рядок {row_number}: автор обов'язковий і має бути до 160 символів.")
            if category not in BOOK_CATEGORIES:
                raise LibraryError(
                    f"Рядок {row_number}: оберіть категорію зі списку: {', '.join(BOOK_CATEGORIES)}."
                )
            if len(description) > 3500:
                raise LibraryError(f"Рядок {row_number}: опис має бути до 3500 символів.")
            try:
                copies = int(raw_copies)
                if isinstance(raw_copies, bool) or float(raw_copies) != copies:
                    raise ValueError
            except (TypeError, ValueError):
                raise LibraryError(f"Рядок {row_number}: кількість має бути цілим числом від 0 до 10000.")
            minimum = 1 if book_id is None else 0
            if not minimum <= copies <= 10000:
                raise LibraryError(f"Рядок {row_number}: кількість має бути від {minimum} до 10000.")
            parsed_rows.append({
                "row_number": row_number,
                "id": book_id,
                "title": title,
                "author": author,
                "category": category,
                "description": description,
                "copies": copies,
            })
    finally:
        workbook.close()

    if not parsed_rows:
        raise LibraryError("У файлі немає книг для імпорту.")

    new_count = 0
    updated_count = 0
    async with session.begin():
        ids = [row["id"] for row in parsed_rows if row["id"] is not None]
        books = list((await session.scalars(select(Book).where(Book.id.in_(ids)))).all()) if ids else []
        books_by_id = {book.id: book for book in books}
        for row in parsed_rows:
            if row["id"] is not None and row["id"] not in books_by_id:
                raise LibraryError(f"Рядок {row['row_number']}: книгу з ID {row['id']} не знайдено.")

        active_counts = {}
        if ids:
            active_counts = dict((await session.execute(
                select(Borrowing.book_id, func.count(Borrowing.id))
                .where(Borrowing.book_id.in_(ids), Borrowing.status == "active")
                .group_by(Borrowing.book_id)
            )).all())
        for row in parsed_rows:
            if row["id"] is None:
                session.add(Book(
                    title=row["title"],
                    author=row["author"],
                    category=row["category"],
                    description=row["description"],
                    total_copies=row["copies"],
                    available_copies=row["copies"],
                ))
                new_count += 1
                continue
            active_count = active_counts.get(row["id"], 0)
            if row["copies"] < active_count:
                raise LibraryError(
                    f"Рядок {row['row_number']}: не можна вказати {row['copies']} примірників, "
                    f"бо зараз видано {active_count}."
                )
            book = books_by_id[row["id"]]
            book.title = row["title"]
            book.author = row["author"]
            book.category = row["category"]
            book.description = row["description"]
            book.total_copies = row["copies"]
            book.available_copies = row["copies"] - active_count
            updated_count += 1

    return {"added": new_count, "updated": updated_count}


async def import_book_photos_zip(session: AsyncSession, content: bytes) -> dict[str, int]:
    from io import BytesIO

    max_image_size = 5 * 1024 * 1024
    max_archive_size = 100 * 1024 * 1024
    supported_extensions = {".jpg", ".jpeg", ".png", ".webp"}

    try:
        archive = ZipFile(BytesIO(content))
    except (BadZipFile, OSError) as error:
        raise LibraryError("Не вдалося прочитати ZIP-архів із фото.") from error

    try:
        image_files = [
            info for info in archive.infolist()
            if not info.is_dir()
            and PurePosixPath(info.filename.replace("\\", "/")).suffix.lower() in supported_extensions
        ]
        if not image_files:
            raise LibraryError("У ZIP-архіві не знайдено фото JPG, PNG або WEBP.")
        if len(image_files) > 1000:
            raise LibraryError("В одному ZIP-архіві може бути не більше 1000 фото.")
        if sum(info.file_size for info in image_files) > max_archive_size:
            raise LibraryError("Розпакований розмір фото в архіві перевищує 100 МБ.")

        files_by_folder: dict[str, list[tuple[str, str, bytes]]] = {}
        for info in image_files:
            if info.file_size > max_image_size:
                raise LibraryError(f"Фото «{PurePosixPath(info.filename).name}» більше за 5 МБ.")
            try:
                image = archive.read(info)
            except BadZipFile as error:
                raise LibraryError("ZIP-архів пошкоджений.") from error
            extension = PurePosixPath(info.filename.replace("\\", "/")).suffix.lower()
            if extension in {".jpg", ".jpeg"} and image.startswith(b"\xff\xd8\xff"):
                normalized_extension = ".jpg"
            elif extension == ".png" and image.startswith(b"\x89PNG\r\n\x1a\n"):
                normalized_extension = ".png"
            elif extension == ".webp" and image.startswith(b"RIFF") and image[8:12] == b"WEBP":
                normalized_extension = ".webp"
            else:
                raise LibraryError(f"Файл «{PurePosixPath(info.filename).name}» не схожий на фото {extension}.")

            path = PurePosixPath(info.filename.replace("\\", "/"))
            folder = path.parent.name if path.parent.name not in {"", "."} else path.stem
            files_by_folder.setdefault(folder, []).append((path.stem.casefold(), normalized_extension, image))
    finally:
        archive.close()

    async with session.begin():
        book_rows = list((await session.execute(select(Book.id, Book.title))).all())
        books_by_id = {book_id: title for book_id, title in book_rows}
        books_by_title: dict[str, list[int]] = {}
        for book_id, title in book_rows:
            books_by_title.setdefault(title.strip().casefold(), []).append(book_id)

        matched: dict[int, tuple[bytes, str]] = {}
        skipped = 0
        for folder, images in files_by_folder.items():
            folder_id_match = fullmatch(r"(\d+)(?:\s*[-–—_].*)?", folder.strip())
            if folder_id_match:
                book_id = int(folder_id_match.group(1))
                if book_id not in books_by_id:
                    skipped += 1
                    continue
            else:
                matching_ids = books_by_title.get(folder.strip().casefold(), [])
                if not matching_ids:
                    skipped += 1
                    continue
                if len(matching_ids) > 1:
                    raise LibraryError(f"Папка «{folder}» відповідає кільком книгам. Назвіть її за ID книги.")
                book_id = matching_ids[0]

            if book_id in matched:
                raise LibraryError(f"Для книги ID {book_id} знайдено кілька папок із фото.")
            cover_images = [item for item in images if item[0] in {"cover", "обкладинка", "front"}]
            if len(images) > 1 and len(cover_images) != 1:
                raise LibraryError(
                    f"У папці «{folder}» кілька фото: залиште одне або назвіть обкладинку cover.jpg."
                )
            _, extension, image = images[0] if len(images) == 1 else cover_images[0]
            matched[book_id] = (image, extension)

        if not matched:
            raise LibraryError("Не знайшов папок, що відповідають ID або точним назвам книг.")

        for book_id, (image, extension) in matched.items():
            book = await session.get(Book, book_id)
            book.photo_data = image
            book.photo_extension = extension
            book.photo_file_id = None
            await session.execute(delete(BookPhoto).where(BookPhoto.book_id == book_id))
            session.add(BookPhoto(
                book_id=book_id,
                position=0,
                photo_data=image,
                photo_extension=extension,
            ))

    return {"updated": len(matched), "skipped": skipped}


async def check_book_availability_for_period(
    session: AsyncSession,
    book_id: int,
    start_date: date,
    end_date: date,
    needed_copies: int,
    today: date,
) -> bool:
    book = await session.get(Book, book_id)
    if book is None or not book.is_active:
        return False

    occupancy: dict[date, int] = {}
    active_loans = (await session.scalars(
        select(Borrowing).where(Borrowing.book_id == book_id, Borrowing.status == "active")
    )).all()
    for loan in active_loans:
        loan_start = loan.issued_at.date() if hasattr(loan.issued_at, "date") else today
        loan_end = max(today, loan.due_date)
        if loan_end < start_date:
            continue
        current = max(start_date, loan_start)
        while current <= min(end_date, loan_end):
            occupancy[current] = occupancy.get(current, 0) + 1
            current = date.fromordinal(current.toordinal() + 1)

    reservations = (await session.scalars(
        select(BookReservation).where(
            BookReservation.book_id == book_id,
            BookReservation.status == "approved",
            BookReservation.start_date <= end_date,
            BookReservation.end_date >= start_date,
        )
    )).all()
    for reservation in reservations:
        current = max(start_date, reservation.start_date)
        while current <= min(end_date, reservation.end_date):
            occupancy[current] = occupancy.get(current, 0) + reservation.copies
            current = date.fromordinal(current.toordinal() + 1)

    current = start_date
    while current <= end_date:
        if occupancy.get(current, 0) + needed_copies > book.total_copies:
            return False
        current = date.fromordinal(current.toordinal() + 1)
    return True


async def cancel_student_request(session: AsyncSession, telegram_id: int, request_id: int) -> dict:
    async with session.begin():
        request = await session.scalar(
            select(BookRequest)
            .join(User, User.id == BookRequest.user_id)
            .where(
                BookRequest.id == request_id,
                User.telegram_id == telegram_id,
            )
        )
        if request is None:
            raise NotFoundError("Заявку не знайдено.")
        if request.status != "pending":
            raise AlreadyProcessedError("Цю заявку вже розглянуто.")
        changed = await session.execute(
            update(BookRequest)
            .where(BookRequest.id == request_id, BookRequest.status == "pending")
            .values(status="cancelled", processed_at=utc_now())
        )
        if changed.rowcount != 1:
            raise AlreadyProcessedError("Цю заявку вже розглянуто.")
        book = await session.get(Book, request.book_id)
        return {"book_title": book.title if book else "Книга"}