"""Бот шкільної бібліотеки."""

from __future__ import annotations

from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery


def _is_stale_callback_error(error: TelegramBadRequest) -> bool:
    message = str(error).lower()
    return (
        "query is too old" in message
        or "response timeout expired" in message
        or "query id is invalid" in message
    )


_original_callback_query_answer = CallbackQuery.answer


async def safe_callback_answer(
    query: CallbackQuery,
    *args: Any,
    **kwargs: Any,
) -> None:
    try:
        await _original_callback_query_answer(query, *args, **kwargs)
    except TelegramBadRequest as error:
        if _is_stale_callback_error(error):
            return
        raise


async def _safe_callback_query_answer(
    self: CallbackQuery,
    *args: Any,
    **kwargs: Any,
) -> None:
    try:
        await _original_callback_query_answer(self, *args, **kwargs)
    except TelegramBadRequest as error:
        if _is_stale_callback_error(error):
            return
        raise


CallbackQuery.answer = _safe_callback_query_answer

__all__ = ["safe_callback_answer"]