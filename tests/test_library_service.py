import unittest
from io import BytesIO
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from zipfile import ZipFile

from unittest.mock import patch

from aiogram.exceptions import TelegramBadRequest
from openpyxl import load_workbook
from sqlalchemy import event, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from bot import safe_callback_answer

from bot.constants import BOOK_CATEGORIES
from bot.database.migrations import migrate_legacy_schema
from bot.database.models import (
    AdminAuditLog,
    Base,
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
    RenewalRequest,
    User,
    utc_now,
)
from bot.keyboards.user import cancel_keyboard, catalog_category_keyboard
from bot.services.backups import create_database_backup
from bot.services.library import (
    AlreadyProcessedError,
    LibraryError,
    NoCopiesError,
    approve_request,
    book_review_summary,
    build_excel_report,
    build_book_catalog_excel,
    claim_waitlist_notifications,
    create_renewal_request,
    create_reading_collection,
    create_book_reservation,
    create_book_suggestion,
    create_book_from_group,
    create_request,
    decide_renewal_request,
    decide_book_reservation,
    decide_book_suggestion,
    join_waitlist,
    list_books,
    library_statistics,
    import_book_catalog_excel,
    import_book_photos_zip,
    get_book_import_group,
    set_book_import_group,
    search_books,
    delete_student_profile,
    release_expired_waitlist_notifications,
    return_borrowing,
    reading_collection_books,
    save_book_review,
    student_overview,
    teacher_class_overview,
)


class LibraryServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_import_saves_title_and_all_photos(self) -> None:
        async with self.sessions() as session:
            await set_book_import_group(session, -1001234567890)
            book_id = await create_book_from_group(
                session,
                title="  Альбомна книга  ",
                photos=[b"cover", b"inside"],
            )
            group_id = await get_book_import_group(session)

        async with self.sessions() as session:
            book = await session.get(Book, book_id)
            photos = list((await session.scalars(
                select(BookPhoto).where(BookPhoto.book_id == book_id).order_by(BookPhoto.position)
            )).all())
            self.assertEqual(book.title, "Альбомна книга")
            self.assertEqual(book.author, "Невідомий автор")
            self.assertEqual(book.total_copies, 1)
            self.assertEqual(book.photo_data, b"cover")
            self.assertEqual([photo.photo_data for photo in photos], [b"cover", b"inside"])
            self.assertEqual(group_id, -1001234567890)

    async def test_callback_answer_ignores_stale_query_errors(self) -> None:
        async def stale_answer(*args, **kwargs):
            raise TelegramBadRequest(
                method="answerCallbackQuery",
                message="query is too old and response timeout expired or query ID is invalid",
            )

        with patch("bot._original_callback_query_answer", stale_answer):
            await safe_callback_answer(SimpleNamespace())

    def test_cancel_keyboard_stays_visible_during_forms(self) -> None:
        self.assertFalse(cancel_keyboard().one_time_keyboard)

    def test_category_keyboard_has_valid_button_rows(self) -> None:
        keyboard = catalog_category_keyboard()
        self.assertEqual(len(keyboard.inline_keyboard), 1 + len(BOOK_CATEGORIES))
        self.assertTrue(all(len(row) == 1 for row in keyboard.inline_keyboard))

    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self.engine.sync_engine, "connect")
        def register_py_lower(connection, _) -> None:
            connection.create_function("py_lower", 1, lambda value: value.casefold() if value is not None else None)

        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as session:
            user = User(telegram_id=101, full_name="Тест Учень", age=12, class_name="6-А")
            book = Book(
                title="Тестова книга",
                author="Автор",
                description="",
                total_copies=1,
                available_copies=1,
            )
            session.add_all([user, book])
            await session.flush()
            request = BookRequest(
                user_id=user.id,
                book_id=book.id,
                requested_days=7,
                requested_return_date=date(2026, 10, 14),
                status="pending",
            )
            session.add(request)
            await session.commit()
            self.request_id = request.id
            self.book_id = book.id
    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_approval_decrements_stock_and_cannot_repeat(self) -> None:
        async with self.sessions() as session:
            approved = await approve_request(session, self.request_id)
        self.assertEqual(approved["book_title"], "Тестова книга")

        with self.assertRaises(AlreadyProcessedError):
            async with self.sessions() as session:
                await approve_request(session, self.request_id)

        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            borrowings = list((await session.scalars(select(Borrowing))).all())
            self.assertEqual(book.available_copies, 0)
            self.assertEqual(len(borrowings), 1)

    async def test_approval_without_stock_keeps_request_pending(self) -> None:
        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            book.available_copies = 0
            await session.commit()

        with self.assertRaises(NoCopiesError):
            async with self.sessions() as session:
                await approve_request(session, self.request_id)

        async with self.sessions() as session:
            request = await session.get(BookRequest, self.request_id)
            self.assertEqual(request.status, "pending")

    async def test_return_increments_stock_and_cannot_repeat(self) -> None:
        async with self.sessions() as session:
            await approve_request(session, self.request_id)
        async with self.sessions() as session:
            borrowing = await session.scalar(select(Borrowing))
            borrowing_id = borrowing.id

        async with self.sessions() as session:
            result = await return_borrowing(session, borrowing_id)
        self.assertEqual(result["book_title"], "Тестова книга")

        with self.assertRaises(AlreadyProcessedError):
            async with self.sessions() as session:
                await return_borrowing(session, borrowing_id)

        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            self.assertEqual(book.available_copies, 1)

    async def test_waitlist_notifies_students_in_join_order(self) -> None:
        first_student = SimpleNamespace(id=101, username="first")
        second_student = SimpleNamespace(id=202, username="second")
        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            request = await session.get(BookRequest, self.request_id)
            request.status = "rejected"
            book.available_copies = 0
            await session.commit()
            first_position = await join_waitlist(
                session,
                telegram_user=first_student,
                book_id=self.book_id,
            )
            second_position = await join_waitlist(
                session,
                telegram_user=second_student,
                book_id=self.book_id,
            )
            self.assertEqual((first_position, second_position), (1, 2))
            overview = await student_overview(session, 202)
            self.assertEqual(overview["waitlist"][0][2], 2)
            book.available_copies = 1
            await session.commit()
            notifications = await claim_waitlist_notifications(session, self.book_id)
        self.assertEqual([item["telegram_id"] for item in notifications], [101])

        async with self.sessions() as session:
            first_entry = await session.scalar(
                select(BookWaitlist).where(BookWaitlist.user_id == 1)
            )
            first_entry.notified_at = utc_now() - timedelta(hours=25)
            await session.commit()
            expired_books = await release_expired_waitlist_notifications(session)
            next_notifications = await claim_waitlist_notifications(session, self.book_id)
        self.assertEqual(expired_books, [self.book_id])
        self.assertEqual([item["telegram_id"] for item in next_notifications], [202])

    async def test_renewal_approval_extends_due_date_and_prevents_duplicate(self) -> None:
        async with self.sessions() as session:
            borrowing = Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 10, 14),
            )
            session.add(borrowing)
            await session.commit()
            borrowing_id = borrowing.id

        async with self.sessions() as session:
            request = await create_renewal_request(
                session,
                telegram_id=101,
                borrowing_id=borrowing_id,
                days=7,
            )
        with self.assertRaises(LibraryError):
            async with self.sessions() as session:
                await create_renewal_request(
                    session,
                    telegram_id=101,
                    borrowing_id=borrowing_id,
                    days=14,
                )

        async with self.sessions() as session:
            result = await decide_renewal_request(session, request["request_id"], approve=True)
        self.assertEqual(result["due_date"], date(2026, 10, 21))
        async with self.sessions() as session:
            borrowing = await session.get(Borrowing, borrowing_id)
            self.assertEqual(borrowing.due_date, date(2026, 10, 21))

    async def test_renewal_rejection_keeps_due_date_unchanged(self) -> None:
        original_due_date = date(2026, 10, 14)
        async with self.sessions() as session:
            borrowing = Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=original_due_date,
            )
            session.add(borrowing)
            await session.commit()
            borrowing_id = borrowing.id

        async with self.sessions() as session:
            request = await create_renewal_request(
                session,
                telegram_id=101,
                borrowing_id=borrowing_id,
                days=7,
            )
        async with self.sessions() as session:
            await decide_renewal_request(session, request["request_id"], approve=False)
            borrowing = await session.get(Borrowing, borrowing_id)
            renewal = await session.get(RenewalRequest, request["request_id"])
        self.assertEqual(borrowing.due_date, original_due_date)
        self.assertEqual(renewal.status, "rejected")

    async def test_statistics_counts_overdue_loans_and_popular_books(self) -> None:
        async with self.sessions() as session:
            borrowing = Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 10, 13),
            )
            session.add(borrowing)
            await session.commit()

        async with self.sessions() as session:
            stats = await library_statistics(session, today=date(2026, 10, 14))
        self.assertEqual(stats["active_loans"], 1)
        self.assertEqual(stats["overdue_loans"], 1)
        self.assertEqual(stats["popular_books"][0], ("Тестова книга", 1))

    async def test_teacher_class_overview_contains_only_book_aggregates(self) -> None:
        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            book.available_copies = 0
            session.add(Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 11, 1),
            ))
            await session.commit()
            overview = await teacher_class_overview(session, "6-А")
        self.assertEqual(overview["active_loans"], 1)
        self.assertEqual(overview["borrowed"], [("Тестова книга", 1)])
        self.assertNotIn("students", overview)

    async def test_book_suggestion_decision_is_recorded_once(self) -> None:
        async with self.sessions() as session:
            suggestion_id = await create_book_suggestion(
                session,
                telegram_id=101,
                submitter_name="Тест Учень",
                title="Нова книга",
                author="Автор",
                reason="Для читання",
            )
        async with self.sessions() as session:
            result = await decide_book_suggestion(session, suggestion_id, approve=True)
        self.assertEqual(result["status"], "approved")
        with self.assertRaises(AlreadyProcessedError):
            async with self.sessions() as session:
                await decide_book_suggestion(session, suggestion_id, approve=False)
        async with self.sessions() as session:
            suggestion = await session.get(BookSuggestion, suggestion_id)
        self.assertEqual(suggestion.status, "approved")

    async def test_overlapping_approved_reservations_cannot_exceed_stock(self) -> None:
        async with self.sessions() as session:
            first_id = await create_book_reservation(
                session,
                teacher_telegram_id=900,
                book_id=self.book_id,
                class_name="6-А",
                copies=1,
                start_date=date(2026, 10, 25),
                end_date=date(2026, 10, 27),
                today=date(2026, 10, 21),
            )
        async with self.sessions() as session:
            await decide_book_reservation(
                session,
                first_id,
                approve=True,
                today=date(2026, 10, 21),
            )
        async with self.sessions() as session:
            second_id = await create_book_reservation(
                session,
                teacher_telegram_id=901,
                book_id=self.book_id,
                class_name="6-Б",
                copies=1,
                start_date=date(2026, 10, 26),
                end_date=date(2026, 10, 28),
                today=date(2026, 10, 21),
            )
        with self.assertRaises(NoCopiesError):
            async with self.sessions() as session:
                await decide_book_reservation(
                    session,
                    second_id,
                    approve=True,
                    today=date(2026, 10, 21),
                )
        async with self.sessions() as session:
            reservation = await session.get(BookReservation, second_id)
        self.assertEqual(reservation.status, "pending")

    async def test_student_loan_cannot_consume_reserved_copies(self) -> None:
        today = date.today()
        async with self.sessions() as session:
            request = await session.get(BookRequest, self.request_id)
            request.requested_return_date = today + timedelta(days=10)
            await session.commit()
            reservation_id = await create_book_reservation(
                session,
                teacher_telegram_id=900,
                book_id=self.book_id,
                class_name="6-А",
                copies=1,
                start_date=today + timedelta(days=2),
                end_date=today + timedelta(days=5),
                today=today,
            )
        async with self.sessions() as session:
            await decide_book_reservation(
                session,
                reservation_id,
                approve=True,
                today=today,
            )
        with self.assertRaises(NoCopiesError):
            async with self.sessions() as session:
                await approve_request(session, self.request_id)
        async with self.sessions() as session:
            request = await session.get(BookRequest, self.request_id)
            book = await session.get(Book, self.book_id)
        self.assertEqual(request.status, "pending")
        self.assertEqual(book.available_copies, 1)

    async def test_legacy_books_table_gets_default_category(self) -> None:
        legacy_engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with legacy_engine.begin() as connection:
            await connection.execute(text("CREATE TABLE books (id INTEGER PRIMARY KEY)"))
            await connection.run_sync(migrate_legacy_schema)
            column_names = await connection.run_sync(
                lambda sync_connection: {
                    column["name"] for column in inspect(sync_connection).get_columns("books")
                }
            )
        self.assertIn("category", column_names)
        self.assertIn("photo_data", column_names)
        self.assertIn("photo_extension", column_names)
        await legacy_engine.dispose()

    async def test_book_photos_can_be_imported_from_zip_by_id_or_title(self) -> None:
        png_data = b"\x89PNG\r\n\x1a\ncover-image"
        archive_data = BytesIO()
        with ZipFile(archive_data, "w") as archive:
            archive.writestr(f"{self.book_id}/cover.png", png_data)
            archive.writestr("Unmatched Book/photo.jpg", b"\xff\xd8\xffignored")

        async with self.sessions() as session:
            result = await import_book_photos_zip(session, archive_data.getvalue())
            book = await session.get(Book, self.book_id)
        self.assertEqual(result, {"updated": 1, "skipped": 1})
        self.assertEqual(book.photo_data, png_data)
        self.assertEqual(book.photo_extension, ".png")

    async def test_book_photo_zip_rejects_invalid_images_without_changes(self) -> None:
        archive_data = BytesIO()
        with ZipFile(archive_data, "w") as archive:
            archive.writestr(f"{self.book_id}/cover.png", b"not an image")

        async with self.sessions() as session:
            with self.assertRaisesRegex(LibraryError, "не схожий на фото"):
                await import_book_photos_zip(session, archive_data.getvalue())
            book = await session.get(Book, self.book_id)
        self.assertIsNone(book.photo_data)

    async def test_catalog_filters_category_and_availability(self) -> None:
        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            book.category = "Історія"
            await session.commit()
            books, _, _ = await list_books(session, category="Історія", available_only=True)
        self.assertEqual([book.id for book in books], [self.book_id])

    async def test_book_request_allows_twenty_days_and_rejects_longer_terms(self) -> None:
        telegram_user = SimpleNamespace(id=101, username="test")
        async with self.sessions() as session:
            request = await session.get(BookRequest, self.request_id)
            request.status = "rejected"
            await session.commit()
            request_id = await create_request(
                session,
                telegram_user=telegram_user,
                book_id=self.book_id,
                full_name="Тест Учень",
                age=12,
                class_name="6-А",
                days=20,
                today=date(2026, 10, 14),
            )
            request = await session.get(BookRequest, request_id)
            self.assertEqual(request.requested_days, 20)
            self.assertEqual(request.requested_return_date, date(2026, 11, 3))

        with self.assertRaises(LibraryError):
            async with self.sessions() as session:
                await create_request(
                    session,
                    telegram_user=telegram_user,
                    book_id=self.book_id,
                    full_name="Тест Учень",
                    age=12,
                    class_name="6-А",
                    days=21,
                    today=date(2026, 10, 14),
                )

    async def test_reading_collection_lists_books_and_filters_availability(self) -> None:
        async with self.sessions() as session:
            collection_id = await create_reading_collection(
                session,
                title="Для 6 класу",
                description="Добірка на семестр",
                book_ids=[self.book_id],
            )
            collection = await session.get(ReadingCollection, collection_id)
            books = await reading_collection_books(session, collection_id)
            self.assertEqual(collection.title, "Для 6 класу")
            self.assertEqual([book.id for book in books], [self.book_id])
            book = await session.get(Book, self.book_id)
            book.available_copies = 0
            await session.commit()
            available_books = await reading_collection_books(
                session,
                collection_id,
                available_only=True,
            )
        self.assertEqual(available_books, [])

    async def test_review_requires_returned_loan_and_is_in_summary(self) -> None:
        async with self.sessions() as session:
            borrowing = Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 10, 14),
                status="returned",
                returned_at=utc_now(),
            )
            session.add(borrowing)
            await session.commit()
            borrowing_id = borrowing.id

        async with self.sessions() as session:
            await save_book_review(
                session,
                telegram_id=101,
                borrowing_id=borrowing_id,
                rating=5,
                comment="Дуже цікава книга",
            )
            average, count, reviews = await book_review_summary(session, self.book_id)
        self.assertEqual((average, count), (5.0, 1))
        self.assertEqual(reviews[0][0].comment, "Дуже цікава книга")

    async def test_profile_deletion_requires_cleared_activity_then_removes_data(self) -> None:
        with self.assertRaises(LibraryError):
            async with self.sessions() as session:
                await delete_student_profile(session, 101)

        async with self.sessions() as session:
            request = await session.get(BookRequest, self.request_id)
            request.status = "rejected"
            session.add(AdminAuditLog(
                actor_telegram_id=101,
                action="test",
                object_type="test",
            ))
            await session.commit()
            await delete_student_profile(session, 101)

        async with self.sessions() as session:
            self.assertIsNone(await session.scalar(select(User).where(User.telegram_id == 101)))
            audit = await session.scalar(select(AdminAuditLog))
            self.assertIsNone(audit.actor_telegram_id)

    async def test_excel_report_contains_catalog_and_loans_sheets(self) -> None:
        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            book.title = "=2+2"
            session.add(Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 10, 1),
            ))
            await session.commit()
            report = await build_excel_report(session, today=date(2026, 10, 14))
        workbook = load_workbook(BytesIO(report), read_only=True)
        self.assertEqual(
            workbook.sheetnames,
            ["Книги", "Учні", "Видачі", "Прострочення", "Заявки"],
        )
        self.assertEqual(workbook["Книги"].max_row, 2)
        self.assertEqual(workbook["Книги"]["B2"].value, "'=2+2")
        self.assertEqual(workbook["Прострочення"].max_row, 2)
        workbook.close()

    async def test_book_catalog_import_updates_and_adds_books_safely(self) -> None:
        async with self.sessions() as session:
            session.add(Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 10, 1),
            ))
            await session.commit()
            content = await build_book_catalog_excel(session)

        workbook = load_workbook(BytesIO(content))
        sheet = workbook["Книги"]
        sheet["C2"] = "Оновлений автор"
        sheet["F2"] = 2
        sheet.append((None, "Нова книга", "Новий автор", "Інше", "Опис", 3))
        output = BytesIO()
        workbook.save(output)
        workbook.close()

        async with self.sessions() as session:
            result = await import_book_catalog_excel(session, output.getvalue())
            books = list((await session.scalars(select(Book).order_by(Book.id))).all())
        self.assertEqual(result, {"added": 1, "updated": 1})
        self.assertEqual(books[0].author, "Оновлений автор")
        self.assertEqual((books[0].total_copies, books[0].available_copies), (2, 1))
        self.assertEqual((books[1].total_copies, books[1].available_copies), (3, 3))

    async def test_book_catalog_import_cannot_reduce_stock_below_active_loans(self) -> None:
        async with self.sessions() as session:
            book = await session.get(Book, self.book_id)
            book.available_copies = 0
            session.add(Borrowing(
                user_id=1,
                book_id=self.book_id,
                due_date=date(2026, 10, 1),
            ))
            await session.commit()
            content = await build_book_catalog_excel(session)
        workbook = load_workbook(BytesIO(content))
        workbook["Книги"]["F2"] = 0
        output = BytesIO()
        workbook.save(output)
        workbook.close()

        async with self.sessions() as session:
            with self.assertRaisesRegex(LibraryError, "зараз видано 1"):
                await import_book_catalog_excel(session, output.getvalue())
            book = await session.get(Book, self.book_id)
        self.assertEqual((book.total_copies, book.available_copies), (1, 0))

    async def test_book_catalog_import_rejects_invalid_rows_without_changes(self) -> None:
        async with self.sessions() as session:
            content = await build_book_catalog_excel(session)
        workbook = load_workbook(BytesIO(content))
        workbook["Книги"]["D2"] = "Невідома категорія"
        output = BytesIO()
        workbook.save(output)
        workbook.close()

        async with self.sessions() as session:
            with self.assertRaisesRegex(LibraryError, "Рядок 2"):
                await import_book_catalog_excel(session, output.getvalue())
            book = await session.get(Book, self.book_id)
        self.assertEqual(book.category, "Інше")

    async def test_sqlite_backup_is_consistent(self) -> None:
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "library.sqlite3"
            engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
            async with engine.begin() as connection:
                await connection.execute(text("CREATE TABLE sample (value TEXT)"))
                await connection.execute(text("INSERT INTO sample VALUES ('ok')"))
            await engine.dispose()

            backup = await create_database_backup(
                f"sqlite+aiosqlite:///{database_path}",
                str(Path(directory) / "backups"),
            )
            self.assertTrue(backup.is_file())
            backup_engine = create_async_engine(f"sqlite+aiosqlite:///{backup}")
            async with backup_engine.connect() as connection:
                value = await connection.scalar(text("SELECT value FROM sample"))
            await backup_engine.dispose()
        self.assertEqual(value, "ok")

    async def test_cyrillic_search_is_casefolded_and_escapes_wildcards(self) -> None:
        async with self.sessions() as session:
            session.add(Book(title="Кобзар", author="Тарас Шевченко", total_copies=2, available_copies=2))
            await session.commit()
        async with self.sessions() as session:
            kobzar = await search_books(session, "кобзар")
            shevchenko = await search_books(session, "шевченко")
            wildcard = await search_books(session, "%")
        self.assertTrue(any(book.title == "Кобзар" for book in kobzar))
        self.assertTrue(any(book.title == "Кобзар" for book in shevchenko))
        self.assertEqual(wildcard, [])

    async def test_teacher_reservation_cannot_exceed_inventory(self) -> None:
        async with self.sessions() as session:
            with self.assertRaises(LibraryError):
                await create_book_reservation(
                    session,
                    teacher_telegram_id=999,
                    book_id=self.book_id,
                    class_name="7-А",
                    copies=100,
                    start_date=date.today(),
                    end_date=date.today() + timedelta(days=7),
                    today=date.today(),
                )