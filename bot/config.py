from functools import cached_property

from pydantic import Field, SecretStr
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