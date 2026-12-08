"""Ошибки duckbase: форма как у supabase-py (postgrest APIError, storage)."""

import asyncpg


class APIError(Exception):
    """Ошибка запроса; `code` — код Postgres (23505 и т. д.) или PGRST*, как у postgrest."""

    def __init__(self, error: dict):
        self.code: str | None = error.get("code")
        self.message: str = error.get("message") or ""
        self.details: str | None = error.get("details")
        self.hint: str | None = error.get("hint")
        super().__init__(error)

    def __str__(self) -> str:
        return self.message


class StorageError(Exception):
    """Ошибка файлового хранилища: сообщение и HTTP-статус."""

    def __init__(self, message: str, status: int):
        self.message = message
        self.status = status
        super().__init__(message)


class BackupError(Exception):
    """Любой сбой бэкапа. Текст не содержит значений из конфигурации (пароли, токены)."""


def from_postgres(exc: asyncpg.PostgresError) -> APIError:
    """Превращает ошибку Postgres в APIError, сохраняя SQLSTATE."""
    return APIError(
        {
            "code": exc.sqlstate,
            "message": exc.message,
            "details": getattr(exc, "detail", None),
            "hint": getattr(exc, "hint", None),
        }
    )
