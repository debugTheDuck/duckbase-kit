"""Слой данных студии: запросы к Postgres напрямую через asyncpg, ответы — в том виде, который понимает интерфейс.

Сервер студии многопоточный и синхронный, а asyncpg асинхронный: у слоя свой поток с циклом событий и небольшим пулом
соединений, а каждый вызов отправляется в этот цикл и ждёт ответа. Соединения — от роли приложения из DSN проекта.

Форма ответов та же, что была у pgweb, — интерфейс её уже понимает: `{"columns": [...], "rows": [[...]]}`, у строк
таблицы ещё `pagination.rows_count`, у запроса без строк в ответе — одна строка «Rows Affected» с числом.
Значения: время с поясом и без — ISO (без пояса — без буквы Z), numeric — строкой (без потери знаков), json —
текстом, как он записан (числа внутри не теряют точность в браузере), массив — записью Postgres вида `{1,2}`
(интерфейс подставляет прежнее значение в условие правки, и Postgres должен его понять), bytea — `\\x…`.

Текст запроса доходит до базы как есть: без обрезки строк и без выброса комментариев.

Режим «только чтение»: у соединений `default_transaction_read_only = on`, а каждый вызов идёт в явной транзакции
`READ ONLY`. Запрос пишется одной командой подготовленного оператора, поэтому сменить режим внутри неё уже нельзя;
текст из нескольких команд (там режим можно было бы переключить первой же) в этом режиме не выполняется.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import re
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal

import asyncpg

__all__ = [
    "MAX_ANSWER",
    "QUERY_TIMEOUT",
    "AnswerTooBig",
    "Refused",
    "StudioDB",
    "Unreachable",
    "encode",
]

QUERY_TIMEOUT = 120
MAX_ANSWER = 64 * 1024 * 1024
_CHUNK = 500
_APP_NAME = "duckbase studio"
# Типы, для которых разбор asyncpg неточен или неудобен для показа: берём текст, который печатает сам Postgres.
# numeric — текстом Postgres: Decimal без масштаба печатается как «2.90E+6», а это цена курса
_TEXT_TYPES = ("numeric", "interval", "bit", "varbit", "point", "line", "lseg", "box", "path", "polygon", "circle")
_ORDER = {"ASC": "ASC", "DESC": "DESC"}


class AnswerTooBig(Exception):
    """Ответ базы больше MAX_ANSWER: запрос отменён (запись с RETURNING откатилась)."""


class Refused(Exception):
    """Студия сама не выполняет запрос; текст — для человека."""


# Только чтение: внутри READ ONLY транзакции Postgres всё же разрешает команды и функции с побочным действием —
# перестройку и блокировку таблиц, уведомления, рекомендательные блокировки, обрыв чужих сеансов той же роли.
# Это лучшая попытка по тексту, а не граница доступа: надёжной была бы отдельная роль только с SELECT.
_RO_STATEMENT = re.compile(
    r"(cluster|reindex|analy[sz]e|lock|notify|listen|unlisten|checkpoint|copy|refresh|call|load)\b", re.IGNORECASE
)
_RO_FUNCTION = re.compile(
    r"\b(pg_terminate_backend|pg_cancel_backend|pg_notify|pg_(try_)?advisory\w*|dblink\w*|pg_reload_conf"
    r"|pg_rotate_logfile|pg_signal_backend)\s*\(",
    re.IGNORECASE,
)
_LEADING_COMMENTS = re.compile(r"\A(\s+|--[^\n]*(\n|\Z)|/\*.*?\*/)*", re.DOTALL)


def _readonly_guard(text: str, *, statement: bool) -> None:
    """Отказ, если текст похож на команду или функцию с побочным действием, которую пропускает READ ONLY."""
    head = text[_LEADING_COMMENTS.match(text).end() :]
    if (statement and _RO_STATEMENT.match(head)) or _RO_FUNCTION.search(text):
        raise Refused(
            "В режиме только чтения студия не выполняет команды с побочным действием "
            "(блокировки, перестройка таблиц, уведомления, обрыв сеансов). Откройте студию без --readonly."
        )


class Unreachable(Exception):
    """Нет связи с базой; текст — для человека."""


# ---------- значения ----------

_ARRAY_PLAIN = re.compile(r'^[^\s{}",\\]+$')
_COMPOSITE_PLAIN = re.compile(r'^[^\s(),"\\]+$')
_RANGE_PLAIN = re.compile(r'^[^\s()\[\],"\\]+$')


def _quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quoted(text: str, plain: re.Pattern) -> str:
    return text if plain.match(text) else _quote(text)


def _element(value) -> str:
    """Значение внутри массива, записи или диапазона — текстом, как его пишет Postgres."""
    if isinstance(value, bool):
        return "t" if value else "f"
    shown = encode(value)
    return shown if isinstance(shown, str) else json.dumps(shown)


def _array(items: list) -> str:
    parts = []
    for item in items:
        if item is None:
            parts.append("NULL")
        elif isinstance(item, list):
            parts.append(_array(item))
        else:
            text = _element(item)
            parts.append(text if text.upper() != "NULL" and _ARRAY_PLAIN.match(text) else _quote(text))
    return "{" + ",".join(parts) + "}"


def _range(value: asyncpg.Range) -> str:
    if value.isempty:
        return "empty"
    lower = "" if value.lower is None else _quoted(_element(value.lower), _RANGE_PLAIN)
    upper = "" if value.upper is None else _quoted(_element(value.upper), _RANGE_PLAIN)
    return f"{'[' if value.lower_inc else '('}{lower},{upper}{']' if value.upper_inc else ')'}"


def _record(value: asyncpg.Record) -> str:
    return "(" + ",".join("" if v is None else _quoted(_element(v), _COMPOSITE_PLAIN) for v in value.values()) + ")"


def encode(value):
    """Значение из asyncpg → значение JSON для интерфейса (см. описание модуля)."""
    if value is None or isinstance(value, bool | str | int):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dt.datetime | dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return "\\x" + bytes(value).hex()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, list):
        return _array(value)
    if isinstance(value, asyncpg.Range):
        return _range(value)
    if isinstance(value, asyncpg.Record):
        return _record(value)
    as_string = getattr(value, "as_string", None)  # BitString, если разбор пришёл не текстом
    if callable(as_string):
        return as_string()
    return str(value)


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class _Rows:
    """Строки ответа, уже записанные в JSON; размер считается по ходу, чтобы не собрать в памяти лишнего."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.size = 0

    def add(self, record) -> None:
        part = _dumps([encode(v) for v in record]).encode()
        self.size += len(part) + 1
        if self.size > MAX_ANSWER:
            raise AnswerTooBig
        self.parts.append(part)

    def body(self, columns: list[str], **extra) -> bytes:
        head = b'{"columns":' + _dumps(columns).encode() + b',"rows":[' + b",".join(self.parts) + b"]"
        tail = b"".join(b"," + _dumps(k).encode() + b":" + _dumps(v).encode() for k, v in extra.items())
        return head + tail + b"}"


def _affected(status: str) -> int:
    last = (status or "").rsplit(" ", 1)[-1]
    return int(last) if last.isdigit() else 0


def _ident(name: str) -> str:
    if not name or "\x00" in name:
        raise ValueError("Пустое имя или нулевой байт в имени")
    return '"' + name.replace('"', '""') + '"'


def _table(name: str) -> str:
    return '"public".' + _ident(name)


_OBJECTS_SQL = """
select n.nspname as schema, c.oid::text as oid, c.relname as name,
       case c.relkind when 'r' then 'table' when 'p' then 'table' when 'v' then 'view'
                      when 'm' then 'materialized_view' when 'S' then 'sequence' end as type,
       obj_description(c.oid, 'pg_class') as comment
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where c.relkind in ('r', 'p', 'v', 'm', 'S') and n.nspname !~ '^pg_' and n.nspname <> 'information_schema'
  and has_schema_privilege(n.nspname, 'USAGE')
union all
select n.nspname, p.oid::text, p.proname, 'function', obj_description(p.oid, 'pg_proc')
from pg_proc p join pg_namespace n on n.oid = p.pronamespace
where n.nspname !~ '^pg_' and n.nspname <> 'information_schema' and has_schema_privilege(n.nspname, 'USAGE')
order by 1, 3
"""

_COLUMNS_SQL = """
select c.column_name, c.data_type, c.is_nullable, c.character_maximum_length, c.character_set_catalog,
       c.column_default, col_description(a.attrelid, a.attnum) as comment
from information_schema.columns c
join pg_attribute a on a.attrelid = to_regclass($1) and a.attname = c.column_name
where c.table_schema = 'public' and c.table_name = $2
order by c.ordinal_position
"""

_INFO_SQL = """
select pg_size_pretty(pg_table_size($1::regclass)) as data_size,
       pg_size_pretty(pg_indexes_size($1::regclass)) as index_size,
       pg_size_pretty(pg_total_relation_size($1::regclass)) as total_size,
       (select reltuples from pg_class where oid = $1::regclass) as rows_count
"""

_INDEXES_SQL = """
select i.relname as index_name, pg_size_pretty(pg_relation_size(i.oid)) as index_size,
       pg_get_indexdef(i.oid) as index_definition
from pg_index x join pg_class i on i.oid = x.indexrelid
where x.indrelid = $1::regclass
order by i.relname
"""

_CONSTRAINTS_SQL = """
select conname as name, pg_get_constraintdef(oid, true) as definition
from pg_constraint where conrelid = $1::regclass
order by contype desc, conname
"""

_CONNECTION_SQL = """
select session_user, current_user, current_database(), current_schemas(false), inet_client_addr(),
       inet_client_port(), inet_server_addr(), inet_server_port(), version()
"""


class StudioDB:
    """Доступ студии к базе проекта. Пул открывается при первом вызове; `close()` — при остановке студии."""

    def __init__(self, dsn: str, *, readonly: bool = False, timeout: float | None = None, max_size: int = 3):
        self.readonly = readonly
        self.timeout = QUERY_TIMEOUT if timeout is None else timeout
        self._dsn = dsn
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None
        self._lock: asyncio.Lock | None = None
        self._loop = asyncio.new_event_loop()
        # asyncpg сообщает в обработчик цикла, например, о сбросе соединения с открытой транзакцией (её оставил
        # запрос BEGIN): это штатно, а печать в терминал вынесла бы туда и текст запроса
        self._loop.set_exception_handler(lambda loop, context: None)
        self._thread = threading.Thread(target=self._loop.run_forever, name="duckbase-studio-db", daemon=True)
        self._thread.start()
        self._closed = False

    # ---------- цикл и пул ----------
    def run(self, work: Callable[[asyncpg.Connection], Awaitable]):
        """Выполняет `work(соединение)` в цикле слоя и возвращает результат. Дольше `timeout` — TimeoutError."""
        future = asyncio.run_coroutine_threadsafe(self._run(work), self._loop)
        try:
            return future.result(self.timeout + 15)
        except TimeoutError:
            future.cancel()
            raise

    async def _run(self, work):
        try:
            async with asyncio.timeout(self.timeout):
                pool = await self._get_pool()
                async with pool.acquire() as conn:
                    # SET ROLE переживает RESET ALL при возврате соединения в пул: следующий запрос шёл бы от чужой роли
                    await conn.execute("RESET ROLE")
                    if self.readonly:
                        async with conn.transaction(readonly=True):
                            return await work(conn)
                    return await work(conn)
        except TimeoutError:
            raise  # TimeoutError — тоже OSError, но это не обрыв связи
        except (OSError, asyncpg.exceptions.PostgresConnectionError) as e:
            raise Unreachable(f"нет связи с базой ({type(e).__name__})") from None

    async def _get_pool(self) -> asyncpg.Pool:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._pool is None:
                settings = {"application_name": _APP_NAME, "timezone": "UTC"}
                if self.readonly:
                    settings["default_transaction_read_only"] = "on"
                self._pool = await asyncpg.create_pool(
                    self._dsn,
                    min_size=0,
                    max_size=self._max_size,
                    server_settings=settings,
                    init=self._init_connection,
                    max_inactive_connection_lifetime=120,
                )
            return self._pool

    @staticmethod
    async def _init_connection(conn: asyncpg.Connection) -> None:
        for name in _TEXT_TYPES:
            await conn.set_type_codec(name, schema="pg_catalog", encoder=str, decoder=str, format="text")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        async def shutdown():
            if self._pool is not None:
                try:
                    await asyncio.wait_for(self._pool.close(), 5)
                except (TimeoutError, OSError, asyncpg.PostgresError, asyncpg.InterfaceError):
                    self._pool.terminate()

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self._loop).result(10)
        except Exception:  # noqa: BLE001, S110 — остановка студии не должна падать из-за пула
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        if not self._thread.is_alive():
            self._loop.close()

    # ---------- вызовы интерфейса ----------
    def ping(self) -> None:
        """Проверка связи при запуске студии."""
        self.run(lambda conn: conn.fetchval("select 1"))

    def connection(self) -> dict:
        async def work(conn):
            row = await conn.fetchrow(_CONNECTION_SQL)
            return {k: encode(v) for k, v in row.items()}

        return self.run(work)

    def objects(self) -> dict:
        async def work(conn):
            out: dict = {}
            for r in await conn.fetch(_OBJECTS_SQL):
                kinds = out.setdefault(
                    r["schema"], {"table": [], "view": [], "materialized_view": [], "function": [], "sequence": []}
                )
                kinds[r["type"]].append({"oid": r["oid"], "name": r["name"], "comment": r["comment"]})
            return out

        return self.run(work)

    def _rows_of(self, sql: str, *args) -> bytes:
        async def work(conn):
            stmt = await conn.prepare(sql)
            rows = _Rows()
            for r in await stmt.fetch(*args):
                rows.add(r)
            return rows.body([a.name for a in stmt.get_attributes()])

        return self.run(work)

    def table_columns(self, table: str) -> bytes:
        return self._rows_of(_COLUMNS_SQL, _table(table), table)

    def table_indexes(self, table: str) -> bytes:
        return self._rows_of(_INDEXES_SQL, _table(table))

    def table_constraints(self, table: str) -> bytes:
        return self._rows_of(_CONSTRAINTS_SQL, _table(table))

    def table_info(self, table: str) -> dict:
        async def work(conn):
            row = await conn.fetchrow(_INFO_SQL, _table(table))
            return {k: encode(v) for k, v in row.items()}

        return self.run(work)

    def table_rows(
        self,
        table: str,
        *,
        limit: int,
        offset: int,
        sort_column: str | None = None,
        sort_order: str | None = None,
        where: str | None = None,
    ) -> bytes:
        """Страница строк таблицы. `where` — условие SQL, которое строит интерфейс (поиск по колонкам)."""
        if self.readonly and where:
            _readonly_guard(where, statement=False)
        order = _ORDER.get((sort_order or "ASC").upper())
        if order is None:
            raise ValueError("Порядок сортировки — ASC или DESC")
        name = _table(table)
        cond = f" WHERE ({where})" if where else ""
        text = f"SELECT * FROM {name}{cond}"
        if sort_column:
            text += f" ORDER BY {_ident(sort_column)} {order}"
        text += f" LIMIT {int(limit)} OFFSET {int(offset)}"

        async def work(conn):
            count = None
            if not where:
                # на большой таблице точный подсчёт занял бы секунды: как и pgweb, берём оценку из каталога
                estimate = await conn.fetchval("select reltuples::bigint from pg_class where oid = $1::regclass", name)
                if estimate is not None and estimate >= 100_000:
                    count = estimate
            if count is None:
                count = await conn.fetchval(f"SELECT count(*) FROM {name}{cond}")
            stmt = await conn.prepare(text)
            rows = _Rows()
            for r in await stmt.fetch():
                rows.add(r)
            per = max(int(limit), 1)
            pagination = {
                "rows_count": count,
                "page": int(offset) // per + 1,
                "pages_count": max(1, math.ceil(count / per)),
                "per_page": per,
            }
            return rows.body([a.name for a in stmt.get_attributes()], pagination=pagination)

        return self.run(work)

    def query(self, sql: str) -> bytes:
        """Запрос из раздела «Запрос» и служебные запросы интерфейса — текст как есть."""

        if self.readonly:
            _readonly_guard(sql, statement=True)

        async def left_open(conn) -> None:
            # BEGIN без COMMIT: при возврате в пул транзакция откатится, а человек увидел бы «успех»
            if not self.readonly and conn.is_in_transaction():
                await conn.execute("ROLLBACK")
                raise Refused(
                    "Транзакция осталась открытой (BEGIN без COMMIT), изменения не сохранены. "
                    "Добавьте COMMIT в тот же запрос или уберите BEGIN."
                )

        async def work(conn):
            started = time.monotonic()
            try:
                stmt = await conn.prepare(sql)
            except asyncpg.PostgresSyntaxError as e:
                # Подготовленный оператор держит одну команду. Текст из нескольких выполняется простым протоколом:
                # Postgres сам ведёт его одной транзакцией (всё или ничего), если в тексте нет своих BEGIN/COMMIT.
                # Настоящая ошибка синтаксиса там повторится, ничего не выполнив: разбор идёт до выполнения.
                if self.readonly:
                    if "multiple commands" in (e.message or ""):
                        raise Refused(
                            "В режиме только чтения студия выполняет одну команду за раз: разбейте текст на запросы."
                        ) from None
                    raise
                status = await conn.execute(sql)
                await left_open(conn)
                return _counted(status, started)
            attributes = stmt.get_attributes()
            if not attributes:
                status = await conn.execute(sql)
                await left_open(conn)
                return _counted(status, started)
            rows = _Rows()
            # Строки читаются частями: слишком большой ответ обрывается, не собравшись в памяти. Курсору нужна
            # транзакция; запись с RETURNING при обрыве откатывается целиком.
            if conn.is_in_transaction():
                await _read(stmt, rows)
            else:
                async with conn.transaction():
                    await _read(stmt, rows)
            stats = {"rows_count": len(rows.parts), "query_duration_ms": _ms(started)}
            return rows.body([a.name for a in attributes], stats=stats)

        return self.run(work)


async def _read(stmt, rows: _Rows) -> None:
    cursor = await stmt.cursor()
    while True:
        chunk = await cursor.fetch(_CHUNK)
        if not chunk:
            return
        for record in chunk:
            rows.add(record)


def _ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _counted(status: str, started: float) -> bytes:
    """Ответ на запрос без строк — как у pgweb: одна строка «Rows Affected» с числом затронутых строк."""
    return _dumps(
        {"columns": ["Rows Affected"], "rows": [[_affected(status)]], "stats": {"query_duration_ms": _ms(started)}}
    ).encode()
