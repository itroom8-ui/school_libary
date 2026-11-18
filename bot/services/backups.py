import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy.engine import make_url

logger = logging.getLogger(__name__)


def _create_backup(database_url: str, backup_directory: str, retention_days: int) -> Path:
    url = make_url(database_url)
    if not url.drivername.startswith("sqlite") or not url.database or url.database == ":memory:":
        raise ValueError("Резервне копіювання наразі підтримує файлову SQLite-базу.")

    source_path = Path(url.database).expanduser().resolve()
    if not source_path.is_file():
        raise FileNotFoundError("Файл бази даних ще не створено.")
    target_dir = Path(backup_directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
    target_path = target_dir / f"school_library_{timestamp}.sqlite3"

    with sqlite3.connect(source_path, timeout=30) as source, sqlite3.connect(target_path) as target:
        source.backup(target)

    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    for old_backup in target_dir.glob("school_library_*.sqlite3"):
        modified = datetime.fromtimestamp(old_backup.stat().st_mtime, UTC)
        if modified < cutoff:
            old_backup.unlink(missing_ok=True)
    return target_path


async def create_database_backup(
    database_url: str,
    backup_directory: str = "backups",
    retention_days: int = 14,
) -> Path:
    return await asyncio.to_thread(
        _create_backup,
        database_url,
        backup_directory,
        retention_days,
    )


async def scheduled_database_backup(database_url: str) -> None:
    try:
        path = await create_database_backup(database_url)
    except (OSError, ValueError, sqlite3.Error):
        logger.exception("Не вдалося створити автоматичну резервну копію")
        return
    logger.info("Створено резервну копію бази: %s", path)