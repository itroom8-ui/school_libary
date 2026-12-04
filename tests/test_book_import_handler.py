import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.handlers.book_import import _import_messages


class BookImportHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_import_messages_saves_every_photo_and_uses_caption(self) -> None:
        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def get(self, model, book_id):
                return SimpleNamespace(title="A <B>")

        session = FakeSession()
        response_message = SimpleNamespace(answer=AsyncMock(), chat=SimpleNamespace(id=-1001))
        messages = [
            SimpleNamespace(
                caption="  A <B>  ",
                photo=[SimpleNamespace(file_id="photo-1")],
            ),
            SimpleNamespace(
                caption=None,
                photo=[SimpleNamespace(file_id="photo-2")],
                answer=response_message.answer,
                chat=response_message.chat,
            ),
        ]

        async def download(file_id, destination):
            destination.write(file_id.encode())

        bot = SimpleNamespace(download=download)
        with (
            patch("bot.handlers.book_import.session_factory", return_value=session),
            patch("bot.handlers.book_import.create_book_from_group", new=AsyncMock(return_value=7)) as create_book,
        ):
            await _import_messages(messages, bot)

        create_book.assert_awaited_once_with(
            session,
            title="A <B>",
            photos=[b"photo-1", b"photo-2"],
        )
        response_message.answer.assert_awaited_once()
        self.assertIn("A &lt;B&gt;", response_message.answer.await_args.args[0])