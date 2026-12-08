"""Клиент duckbase: пул соединений, каталог схемы, построитель запросов и сырой SQL."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncpg

from duckbase.errors import APIError
from duckbase.query import QueryBuilder, QueryState, compile
from duckbase.schema import Catalog
from duckbase.storage import Storage

# Коды, после которых каталог перечитывается один раз: таблицу или колонку могли добавить миграцией.
_RELOAD_CODES = ("PGRST205", "42703")
_SERVER_SETTINGS = {"timezone": "UTC", "application_name": "duckbase"}


class Sql:
    """Сырой SQL через asyncpg. Возвращает родные типы Python (datetime, Decimal), а не JSON, как построитель."""

    def __init__(self, target: asyncpg.Pool | asyncpg.Connection):
        self._target = target

    async def fetch(self, query: str, *args: Any) -> list[dict]:
        return [dict(r) for r in await self._target.fetch(query, *args)]

    async def fetchrow(self, query: str, *args: Any) -> dict | None:
        row = await self._target.fetchrow(query, *args)
        return None if row is None else dict(row)

    async def fetchval(self, query: str, *args: Any) -> Any:
        return await self._target.fetchval(query, *args)

    async def execute(self, query: str, *args: Any) -> str:
        return await self._target.execute(query, *args)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator["Sql"]:
        """Транзакция на одном соединении; исключение внутри откатывает её. Вложенная — точка сохранения."""
        if isinstance(self._target, asyncpg.Pool):
            async with self._target.acquire() as conn, conn.transaction():
                yield Sql(conn)
        else:
            async with self._target.transaction():
                yield Sql(self._target)


class Client:
    def __init__(
        self,
        pool: asyncpg.Pool,
        catalog: Catalog,
        *,
        schema: str = "public",
        storage_dir: str | Path | None = None,
        public_url: str | None = None,
        signing_key: str | None = None,
    ):
        self._pool = pool
        self._catalog = catalog
        self._schema = schema
        self._reload_lock = asyncio.Lock()
        self.storage_dir = Path(storage_dir) if storage_dir is not None else None
        self.public_url = public_url
        self.signing_key = signing_key
        self.sql = Sql(pool)
        self._storage: Storage | None = None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotImplementedError(f"{name} не поддерживается в duckbase 0.1")

    def table(self, name: str) -> QueryBuilder:
        return QueryBuilder(self, name)

    @property
    def storage(self) -> Storage:
        if self._storage is None:
            if self.storage_dir is None:
                raise RuntimeError("Клиент создан без storage_dir: хранилище файлов не настроено")
            self._storage = Storage(self.storage_dir, self.public_url, self.signing_key)
        return self._storage

    async def close(self) -> None:
        await self._pool.close()

    async def _reload_catalog(self) -> None:
        async with self._reload_lock, self._pool.acquire() as conn:
            self._catalog = await Catalog.load(conn, self._schema)

    async def _compile(self, name: str, state: QueryState) -> tuple[str, list]:
        """compile() по текущему каталогу; неизвестная таблица или колонка — одна перезагрузка и повтор."""
        try:
            return compile(state, self._catalog.table(name))
        except APIError as e:
            if e.code not in _RELOAD_CODES:
                raise
        await self._reload_catalog()
        return compile(state, self._catalog.table(name))


async def create_client(
    dsn: str,
    *,
    storage_dir: str | Path | None = None,
    public_url: str | None = None,
    signing_key: str | None = None,
    schema: str = "public",
    min_size: int = 1,
    max_size: int = 4,
) -> Client:
    pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size, server_settings=_SERVER_SETTINGS)
    try:
        async with pool.acquire() as conn:
            catalog = await Catalog.load(conn, schema)
    except BaseException:
        await pool.close()
        raise
    return Client(pool, catalog, schema=schema, storage_dir=storage_dir, public_url=public_url, signing_key=signing_key)


async def from_env(prefix: str = "DUCKBASE_") -> Client:
    """Клиент из переменных окружения: <prefix>DSN (обязательна), STORAGE_DIR, PUBLIC_URL, SIGNING_KEY, POOL_MAX.

    Пустое значение (`VAR=` в .env) считается незаданным.
    """

    def env(name: str) -> str | None:
        return os.environ.get(prefix + name) or None

    dsn = env("DSN")
    if dsn is None:
        raise RuntimeError(f"Не задана переменная {prefix}DSN")
    pool_max = env("POOL_MAX")
    return await create_client(
        dsn,
        storage_dir=env("STORAGE_DIR"),
        public_url=env("PUBLIC_URL"),
        signing_key=env("SIGNING_KEY"),
        max_size=int(pool_max) if pool_max else 4,
    )
