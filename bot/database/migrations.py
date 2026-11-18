from sqlalchemy import inspect, text


def migrate_legacy_schema(connection) -> None:
    columns = {column["name"] for column in inspect(connection).get_columns("books")}
    if "category" not in columns:
        connection.execute(text(
            "ALTER TABLE books ADD COLUMN category VARCHAR(80) NOT NULL DEFAULT 'Інше'"
        ))