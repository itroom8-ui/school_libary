from functools import cached_property
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bot_token: SecretStr = Field(validation_alias="BOT_TOKEN")
    admin_ids_raw: str = Field(default="", validation_alias="ADMIN_IDS")
    teacher_ids_raw: str = Field(default="", validation_alias="TEACHER_IDS")
    database_url: str = Field(
        default="sqlite+aiosqlite:///./school_library.db",
        validation_alias="DATABASE_URL",
    )
    timezone: str = Field(default="Europe/Kyiv", validation_alias="TIMEZONE")
    pickup_instructions: str = Field(
        default="Підійдіть до бібліотеки для отримання книги.",
        validation_alias="PICKUP_INSTRUCTIONS",
    )
    max_active_loans_per_student: int = Field(default=5, validation_alias="MAX_ACTIVE_LOANS_PER_STUDENT")
    max_pending_requests_per_student: int = Field(default=3, validation_alias="MAX_PENDING_REQUESTS_PER_STUDENT")
    max_renewals_per_loan: int = Field(default=2, validation_alias="MAX_RENEWALS_PER_LOAN")
    waitlist_hold_hours: int = Field(default=24, validation_alias="WAITLIST_HOLD_HOURS")

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"Невірна timezone: {value}") from error
        return value

    @cached_property
    def admin_ids(self) -> set[int]:
        try:
            return {
                int(value.strip())
                for value in self.admin_ids_raw.split(",")
                if value.strip()
            }
        except ValueError as error:
            raise ValueError("ADMIN_IDS має містити Telegram ID через кому.") from error

    @cached_property
    def teacher_ids(self) -> set[int]:
        try:
            return {
                int(value.strip())
                for value in self.teacher_ids_raw.split(",")
                if value.strip()
            }
        except ValueError as error:
            raise ValueError("TEACHER_IDS має містити Telegram ID через кому.") from error