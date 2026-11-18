from datetime import date, datetime, timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.constants import MAX_BORROW_DAYS
from bot.database.models import (
    AdminAuditLog,
    Book,
    BookRequest,
    BookReservation,
    BookReview,
    BookSuggestion,
    BookWaitlist,
    Borrowing,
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
    pattern = f"%{query.strip()}%"
    filters = [
        Book.is_active.is_(True),
        (Book.title.ilike(pattern) | Book.author.ilike(pattern) | Book.category.ilike(pattern)),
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


async def decide_renewal_request(session: AsyncSession, request_id: int, *, approve: bool) -> dict:
    async with session.begin():
        request = await session.get(RenewalRequest, request_id)
        if request is None:
            raise NotFoundError("Заявку на продовження не знайдено.")
        if request.status != "pending":
            raise AlreadyProcessedError("Цю заявку на продовження вже оброблено.")
        borrowing = await session.get(Borrowing, request.borrowing_id)
        if borrowing is None or borrowing.status != "active":
            raise NotFoundError("Активну видачу не знайдено.")
        user = await session.get(User, borrowing.user_id)
        book = await session.get(Book, borrowing.book_id)
        if user is None or book is None:
            raise NotFoundError("Учня або книгу не знайдено.")
        request.status = "approved" if approve else "rejected"
        request.processed_at = utc_now()
        if approve:
            borrowing.due_date = date.fromordinal(
                borrowing.due_date.toordinal() + request.requested_days
            )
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
            active_loans = (await session.scalars(
                select(Borrowing).where(
                    Borrowing.book_id == book.id,
                    Borrowing.status == "active",
                    Borrowing.due_date >= reservation.start_date,
                    Borrowing.issued_at <= datetime.combine(reservation.end_date, datetime.max.time()),
                )
            )).all()
            overlapping = (await session.scalars(
                select(BookReservation).where(
                    BookReservation.book_id == book.id,
                    BookReservation.status == "approved",
                    BookReservation.start_date <= reservation.end_date,
                    BookReservation.end_date >= reservation.start_date,
                )
            )).all()
            if len(active_loans) + sum(item.copies for item in overlapping) + reservation.copies > book.total_copies:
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
            raise LibraryError("У вас уже є активна заявка або ця книга на руках.")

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


async def approve_request(session: AsyncSession, request_id: int) -> dict:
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

        reserved_copies = await session.scalar(
            select(func.coalesce(func.sum(BookReservation.copies), 0)).where(
                BookReservation.book_id == book.id,
                BookReservation.status == "approved",
                BookReservation.start_date <= request.requested_return_date,
                BookReservation.end_date >= date.today(),
            )
        ) or 0
        if book.available_copies <= reserved_copies:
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
            due_date=request.requested_return_date,
        ))
        result = {
            "telegram_id": user.telegram_id,
            "full_name": user.full_name or "Учень",
            "book_title": book.title,
            "due_date": request.requested_return_date,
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