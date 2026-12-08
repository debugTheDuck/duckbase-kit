"""Миграции: пронумерованные SQL-файлы, учёт в базе и контрольные суммы.

Каждый файл исполняется целиком в своей транзакции вместе со строкой учёта.
Применённый файл менять нельзя: изменение, пропажа или «задним числом» добавленный файл — ошибка до любых правок базы.
"""

import hashlib
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import asyncpg

_NAME_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
# Всегда с префиксом схемы: миграция из pg_dump может обнулить search_path.
_TABLE = "public.duckbase_migrations"
_LOCK_KEY = "duckbase_migrations"


class MigrationError(Exception):
    """Ошибка миграций; в тексте всегда есть имя файла (если ошибка про файл)."""


@dataclass(frozen=True)
class Migration:
    name: str  # имя файла без .sql
    sql: str
    checksum: str  # sha256 (hex) байтов файла


_DOLLAR_RE = re.compile(r"\$([^\W\d]\w*)?\$")


def _skip(sql: str, i: int) -> int:
    """Конец комментария, строки, кавычного имени или долларового тела, начинающегося в позиции i; -1 — не они."""
    n = len(sql)
    c = sql[i]
    nxt = sql[i + 1 : i + 2]
    if c == "-" and nxt == "-":
        end = sql.find("\n", i)
        return n if end < 0 else end
    if c == "/" and nxt == "*":
        depth, i = 1, i + 2
        while i < n and depth:
            if sql.startswith("/*", i):
                depth, i = depth + 1, i + 2
            elif sql.startswith("*/", i):
                depth, i = depth - 1, i + 2
            else:
                i += 1
        return i
    if c in "'\"":
        escapes = (
            c == "'" and i > 0 and sql[i - 1] in "eE" and (i < 2 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
        )
        i += 1
        while i < n:
            if escapes and sql[i] == "\\":
                i += 2
            elif sql[i] == c:
                if sql[i + 1 : i + 2] == c:
                    i += 2
                else:
                    return i + 1
            else:
                i += 1
        return n
    if c == "$" and not (i > 0 and (sql[i - 1].isalnum() or sql[i - 1] in "_$")) and (m := _DOLLAR_RE.match(sql, i)):
        end = sql.find(m.group(0), m.end())
        return n if end < 0 else end + len(m.group(0))
    return -1


def _strip_sql(sql: str) -> str:
    """Убрать комментарии, строки, кавычные имена и долларовые тела (на их месте — пробел)."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        end = _skip(sql, i)
        if end < 0:
            out.append(sql[i])
            i += 1
        else:
            out.append(" ")
            i = end
    return "".join(out)


def split_statements(sql: str) -> list[str]:
    """Исходный текст, разрезанный по `;` верхнего уровня (каждый кусок — с `;`; хвост без него — последним).

    Границы те же, что видит `_strip_sql`: `;` внутри строк, комментариев, кавычных имён и долларовых тел
    оператор не завершает. Склейка кусков даёт исходный текст байт в байт.
    """
    parts: list[str] = []
    start = i = 0
    n = len(sql)
    while i < n:
        end = _skip(sql, i)
        if end >= 0:
            i = end
        elif sql[i] == ";":
            parts.append(sql[start : i + 1])
            start = i = i + 1
        else:
            i += 1
    if start < n:
        parts.append(sql[start:])
    return parts


def find_transaction_control(sql: str) -> str | None:
    """Ключевое слово управления транзакцией на верхнем уровне файла (или None).

    Голый END не проверяется: он неоднозначен с телами BEGIN ATOMIC ... END (его ловит проверка во время работы);
    END AND/WORK/TRANSACTION закрыть такое тело не могут, их отклоняем сразу.
    """
    for statement in _strip_sql(sql).split(";"):
        words = statement.lower().split()
        if not words:
            continue
        first, second = words[0], words[1] if len(words) > 1 else ""
        if first in ("commit", "abort"):
            return first
        if first == "rollback" and second != "to":
            return first
        if first == "start" and second == "transaction":
            return "start transaction"
        if first == "begin" and second != "atomic":
            return first
        if first == "end" and second in ("and", "work", "transaction"):
            return first
        if first == "prepare" and second == "transaction":
            return "prepare transaction"
    return None


def discover(directory: Path) -> list[Migration]:
    """Найти миграции в папке, отсортированные по имени."""
    directory = Path(directory)
    if not directory.is_dir():
        raise MigrationError(f"Папка миграций не найдена: {directory}")
    found: list[Migration] = []
    numbers: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or path.suffix != ".sql" or not path.is_file():
            continue
        match = _NAME_RE.match(path.name)
        if not match:
            raise MigrationError(f"Недопустимое имя файла миграции: {path.name} (нужно NNNN_имя.sql, a-z 0-9 _)")
        number = match.group(1)
        if number in numbers:
            raise MigrationError(f"Два файла с номером {number}: {numbers[number]} и {path.name}")
        numbers[number] = path.name
        data = path.read_bytes()
        try:
            sql = data.decode("utf-8-sig")  # BOM из Windows-редактора до Postgres не доходит
        except UnicodeDecodeError as exc:
            raise MigrationError(f"Файл миграции {path.name} не в кодировке UTF-8: {exc}") from exc
        if not sql.strip():
            raise MigrationError(f"Пустой файл миграции: {path.name}")
        keyword = find_transaction_control(sql)
        if keyword:
            raise MigrationError(
                f"В миграции {path.name} есть {keyword.upper()}: файл уже идёт в своей транзакции, убери управление транзакцией"
            )
        found.append(Migration(path.stem, sql, hashlib.sha256(data).hexdigest()))
    return found


@asynccontextmanager
async def _locked(dsn: str) -> AsyncIterator[asyncpg.Connection]:
    """Соединение с advisory-блокировкой на время работы."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("select pg_advisory_lock(hashtext($1))", _LOCK_KEY)
        try:
            yield conn
        finally:
            if not conn.is_closed():
                await conn.execute("select pg_advisory_unlock(hashtext($1))", _LOCK_KEY)
    finally:
        await conn.close()


async def _create_table(conn: asyncpg.Connection) -> None:
    await conn.execute(
        f"create table if not exists {_TABLE} ("
        "name text primary key, checksum text not null, applied_at timestamptz not null default now())"
    )


async def _read_applied(conn: asyncpg.Connection) -> dict[str, str]:
    """Имя → контрольная сумма. Нет таблицы — ничего не применено (и таблица не создаётся)."""
    if await conn.fetchval("select to_regclass($1)", _TABLE) is None:
        return {}
    rows = await conn.fetch(f"select name, checksum from {_TABLE}")
    return {r["name"]: r["checksum"] for r in rows}


def _check_applied(found: list[Migration], applied: dict[str, str]) -> None:
    """Применённая миграция без файла или с другой суммой."""
    by_name = {m.name: m for m in found}
    for name in sorted(applied):
        if name not in by_name:
            raise MigrationError(f"Применённая миграция {name} пропала с диска")
    for name in sorted(applied):
        if by_name[name].checksum != applied[name]:
            raise MigrationError(
                f"Применённая миграция {name} изменена после применения: напиши новую, а не правь старую"
            )


def _validate(found: list[Migration], applied: dict[str, str]) -> list[Migration]:
    """Все проверки до изменений; возвращает ещё не применённые миграции."""
    _check_applied(found, applied)
    pending = [m for m in found if m.name not in applied]
    if applied:
        last = max(applied)
        for m in pending:
            if m.name < last:
                raise MigrationError(
                    f"Новая миграция {m.name} старше последней применённой ({last}): дай ей больший номер"
                )
    return pending


_CONN_ERRORS = (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError)
_DB_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError)


async def _rollback_quietly(conn: asyncpg.Connection) -> None:
    """Откатить то, что открыто; обрыв соединения не должен подменять исходную ошибку."""
    try:
        if not conn.is_closed() and conn.is_in_transaction():
            await conn.execute("rollback")
    except _CONN_ERRORS:
        pass


async def _apply(conn: asyncpg.Connection, m: Migration) -> None:
    """Одна миграция в своей транзакции вместе со строкой учёта.

    Целостность проверяется по идентификатору транзакции, а не по факту «транзакция открыта»:
    COMMIT AND CHAIN сразу открывает новую, и простая проверка этого не заметит.
    """
    tx = conn.transaction()
    await tx.start()
    xid: str | None = None
    try:
        xid = await conn.fetchval("select pg_current_xact_id()::text")
        await conn.execute(m.sql)
        if not conn.is_in_transaction() or await conn.fetchval("select pg_current_xact_id()::text") != xid:
            await _rollback_quietly(conn)
            raise MigrationError(
                f"Миграция {m.name} сама управляла транзакцией, база МОЖЕТ БЫТЬ ИЗМЕНЕНА ЧАСТИЧНО: "
                "проверь её вручную; строка учёта не записана"
            )
        # Роль из файла (pg_dump --role) не должна мешать записи учёта; сброс транзакционный.
        await conn.execute("reset role; reset session authorization")
        await conn.execute(f"insert into {_TABLE} (name, checksum) values ($1, $2)", m.name, m.checksum)
        await tx.commit()
    except MigrationError:
        raise
    except _DB_ERRORS as exc:
        await _rollback_quietly(conn)
        if conn.is_closed():
            raise MigrationError(
                f"Миграция {m.name} не применилась: {exc} (соединение потеряно, состояние не проверено)"
            ) from exc
        status = None
        if xid is not None:
            try:
                status = await conn.fetchval("select pg_xact_status($1::text::xid8)", xid)
            except _DB_ERRORS:
                status = None
        if status == "committed":
            raise MigrationError(
                f"Миграция {m.name} сама зафиксировала транзакцию, база МОЖЕТ БЫТЬ ИЗМЕНЕНА ЧАСТИЧНО: "
                f"проверь её вручную; строка учёта не записана (ошибка Postgres: {exc})"
            ) from exc
        raise MigrationError(f"Миграция {m.name} не применилась: {exc}") from exc
    except BaseException:
        await _rollback_quietly(conn)
        raise
    finally:
        # Чистое состояние сессии для следующего файла и для запросов учёта (RESET ALL роль не трогает).
        try:
            if not conn.is_closed():
                await conn.execute("reset all; reset role; reset session authorization")
        except _CONN_ERRORS:
            pass


async def migrate(dsn: str, directory: Path, *, dry_run: bool = False) -> list[str]:
    """Применить новые миграции по порядку; вернуть их имена (при dry_run — какие применились бы)."""
    found = discover(directory)
    async with _locked(dsn) as conn:
        applied = await _read_applied(conn)
        pending = _validate(found, applied)
        if dry_run:
            return [m.name for m in pending]
        await _create_table(conn)
        done: list[str] = []
        for m in pending:
            await _apply(conn, m)
            done.append(m.name)
        return done


async def baseline(dsn: str, directory: Path, upto: str) -> list[str]:
    """Записать миграции до upto включительно как применённые, не исполняя SQL."""
    found = discover(directory)
    names = [m.name for m in found]
    if upto not in names:
        raise MigrationError(f"Миграции {upto} нет в папке {directory}")
    async with _locked(dsn) as conn:
        applied = await _read_applied(conn)
        _check_applied(found, applied)
        todo = [m for m in found[: names.index(upto) + 1] if m.name not in applied]
        await _create_table(conn)
        async with conn.transaction():
            for m in todo:
                await conn.execute(f"insert into {_TABLE} (name, checksum) values ($1, $2)", m.name, m.checksum)
        return [m.name for m in todo]
