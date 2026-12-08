"""Построитель запросов с интерфейсом supabase-py и его перевод в SQL для asyncpg.

`compile()` — чистая функция: состояние запроса и описание таблицы → SQL и аргументы. Имена сверяются
с каталогом и берутся в двойные кавычки, значения идут только параметрами.
"""

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import asyncpg

from duckbase.errors import APIError, from_postgres
from duckbase.filters import Cond, Group, parse_logic, parse_operand
from duckbase.schema import Table

if TYPE_CHECKING:
    from duckbase.client import Client

_AGG = "SELECT coalesce(json_agg(row_to_json(__dkb)), '[]')::text"
_CMP = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_IS = {None: "IS NULL", "true": "IS TRUE", "false": "IS FALSE"}
# Признаки синтаксиса select, которого в 0.1 нет: вложенные таблицы, псевдонимы, приведения, JSON-пути.
_SELECT_UNSUPPORTED = ("(", ")", ":", "->", "!")


@dataclass
class APIResponse:
    data: list[dict] | dict | None
    count: int | None = None


@dataclass
class QueryState:
    verb: str | None = None  # select | insert | upsert | update | delete
    columns: str = "*"
    count: str | None = None
    payload: dict | list[dict] | None = None
    on_conflict: str = ""
    ignore_duplicates: bool = False
    conds: list[Cond | Group] = field(default_factory=list)
    order: list[tuple[str, bool, bool | None]] = field(default_factory=list)  # (колонка, desc, nullsfirst)
    limit: int | None = None
    offset: int | None = None
    single: str | None = None  # None | "single" | "maybe"


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _qualified(table: Table) -> str:
    return f"{_ident(table.schema)}.{_ident(table.name)}"


def _column(table: Table, name: str) -> str:
    """Имя колонки, сверенное с каталогом, в кавычках."""
    if "->" in name:
        raise NotImplementedError(f"JSON-путь в колонке {name!r} (->) не поддерживается")
    table.column_type(name)
    return _ident(name)


class _Params:
    """Копит аргументы и выдаёт номера $n."""

    def __init__(self) -> None:
        self.args: list[Any] = []

    def add(self, value: Any) -> str:
        self.args.append(value)
        return f"${len(self.args)}"


def _cond_sql(item: Cond | Group, table: Table, params: _Params) -> str:
    if isinstance(item, Group):
        joiner = " AND " if item.kind == "and" else " OR "
        sql = "(" + joiner.join(_cond_sql(i, table, params) for i in item.items) + ")"
        return f"NOT {sql}" if item.negate else sql
    col = _column(table, item.column)
    typ = table.cast_type(item.column)
    if item.op in _CMP:
        sql = f"{col} {_CMP[item.op]} {params.add(item.value)}::text::{typ}"
    elif item.op == "like":
        sql = f"{col} LIKE {params.add(item.value)}::text"
    elif item.op == "ilike":
        sql = f"{col} ILIKE {params.add(item.value)}::text"
    elif item.op == "is":
        if item.value not in _IS:
            raise NotImplementedError(f"is.{item.value}: оператор is принимает только null, true или false")
        sql = f"{col} {_IS[item.value]}"
    elif item.op == "in":
        sql = f"{col} = ANY({params.add(list(item.value))}::text[]::{typ}[])"
    else:
        raise NotImplementedError(f"Оператор {item.op!r} не поддерживается")
    return f"NOT ({sql})" if item.negate else sql


def _where(state: QueryState, table: Table, params: _Params) -> str:
    if not state.conds:
        return ""
    return " WHERE " + " AND ".join(_cond_sql(c, table, params) for c in state.conds)


def _select_list(state: QueryState, table: Table) -> str:
    raw = state.columns
    if any(mark in raw for mark in _SELECT_UNSUPPORTED):
        raise NotImplementedError("select: вложенные таблицы, псевдонимы и JSON-пути")
    names = [part.strip() for part in raw.split(",")]
    if any(not n for n in names):
        raise APIError({"code": "PGRST100", "message": f"Пустое имя колонки в select({raw!r})"})
    return ", ".join("*" if n == "*" else _column(table, n) for n in names)


def _compile_select(state: QueryState, table: Table) -> tuple[str, list]:
    if state.count not in (None, "exact"):
        raise NotImplementedError(f"select(count={state.count!r}): поддерживается только count='exact'")
    params = _Params()
    cols = _select_list(state, table)
    where = _where(state, table, params)
    inner = f"SELECT {cols} FROM {_qualified(table)}{where}"
    if state.order:
        parts = []
        for name, desc, nullsfirst in state.order:
            part = f"{_column(table, name)} {'DESC' if desc else 'ASC'}"
            if nullsfirst is not None:
                part += " NULLS FIRST" if nullsfirst else " NULLS LAST"
            parts.append(part)
        inner += " ORDER BY " + ", ".join(parts)
    if state.limit is not None:
        inner += f" LIMIT {int(state.limit)}"
    if state.offset is not None:
        inner += f" OFFSET {int(state.offset)}"
    head = _AGG
    if state.count == "exact":
        head += f", (SELECT count(*) FROM {_qualified(table)}{where})"
    return f"{head} FROM ({inner}) __dkb", params.args


def _rows(payload: Any) -> list[dict]:
    rows = payload if isinstance(payload, list) else [payload]
    if not all(isinstance(r, dict) for r in rows):
        raise TypeError("insert/upsert: ожидался словарь или список словарей")
    return rows


def _compile_insert(state: QueryState, table: Table) -> tuple[str, list]:
    rows = _rows(state.payload)
    if not rows:
        return "", []
    keys = list(rows[0])
    if any(set(r) != set(keys) for r in rows[1:]):
        raise APIError({"code": "PGRST102", "message": "All object keys must match"})
    cols = ", ".join(_column(table, k) for k in keys)
    t = _qualified(table)
    params = _Params()
    if keys:
        body = (
            f"INSERT INTO {t} ({cols}) SELECT {cols} "
            f"FROM json_populate_recordset(null::{t}, {params.add(json.dumps(rows, ensure_ascii=False))}::json)"
        )
    elif len(rows) == 1:
        body = f"INSERT INTO {t} DEFAULT VALUES"
    else:
        raise NotImplementedError("insert: несколько пустых словарей за раз не поддерживается")
    if state.verb == "upsert":
        target = [c.strip() for c in state.on_conflict.split(",") if c.strip()] or list(table.primary_key)
        if not target:
            raise APIError(
                {
                    "code": "42P10",
                    "message": f'upsert: у таблицы "{table.name}" нет первичного ключа — укажите on_conflict',
                }
            )
        target_sql = ", ".join(_column(table, c) for c in target)
        # PostgREST с merge-duplicates обновляет все колонки запроса, в том числе ключевые: если в запросе только
        # ключ, строка всё равно возвращается (DO NOTHING вернул бы пустой ответ)
        rest = [k for k in keys if k not in target] or keys or target
        if state.ignore_duplicates:
            body += f" ON CONFLICT ({target_sql}) DO NOTHING"
        else:
            sets = ", ".join(f"{_ident(k)} = EXCLUDED.{_ident(k)}" for k in rest)
            body += f" ON CONFLICT ({target_sql}) DO UPDATE SET {sets}"
    return f"WITH __dkb AS ({body} RETURNING *) {_AGG} FROM __dkb", params.args


def _compile_update(state: QueryState, table: Table) -> tuple[str, list]:
    payload = state.payload
    if not isinstance(payload, dict):
        raise TypeError("update: ожидался словарь")
    if not payload:
        return "", []
    cols = ", ".join(_column(table, k) for k in payload)
    t = _qualified(table)
    params = _Params()
    source = f"json_populate_record(null::{t}, {params.add(json.dumps(payload, ensure_ascii=False))}::json)"
    where = _where(state, table, params)
    body = f"UPDATE {t} SET ({cols}) = (SELECT {cols} FROM {source}){where}"
    return f"WITH __dkb AS ({body} RETURNING *) {_AGG} FROM __dkb", params.args


def _compile_delete(state: QueryState, table: Table) -> tuple[str, list]:
    params = _Params()
    body = f"DELETE FROM {_qualified(table)}{_where(state, table, params)}"
    return f"WITH __dkb AS ({body} RETURNING *) {_AGG} FROM __dkb", params.args


_COMPILERS = {
    "select": _compile_select,
    "insert": _compile_insert,
    "upsert": _compile_insert,
    "update": _compile_update,
    "delete": _compile_delete,
}


def compile(state: QueryState, table: Table) -> tuple[str, list]:
    """SQL и аргументы для asyncpg. Пустой SQL — запрос не нужен (пустая вставка или update({})), ответ `[]`."""
    if state.verb is None:
        raise APIError(
            {"code": "PGRST100", "message": "Не выбрано действие: select, insert, update, upsert или delete"}
        )
    if state.verb != "select" and (state.order or state.limit is not None or state.offset is not None):
        raise NotImplementedError(f"order/limit/range с {state.verb}() не поддерживаются")
    if state.verb in ("insert", "upsert") and state.conds:
        raise NotImplementedError(f"фильтры с {state.verb}() не поддерживаются")
    if state.verb in ("update", "delete") and not state.conds:
        raise APIError(
            {
                "code": "21000",
                "message": f"{state.verb.upper()} requires a WHERE clause",
                "hint": "Добавьте фильтр (eq, in_ …): без него изменились бы все строки",
            }
        )
    return _COMPILERS[state.verb](state, table)


def _to_text(value: Any) -> str:
    """Значение фильтра в текст; в базе оно приводится к типу колонки."""
    if value is None:
        raise TypeError("None в фильтре: используй is_()")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float | Decimal | UUID):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, datetime | date):
        return value.isoformat()
    raise TypeError(f"Значение фильтра типа {type(value).__name__} не поддерживается")


class QueryBuilder:
    """Запрос к одной таблице; все методы, кроме execute, возвращают self."""

    def __init__(self, client: "Client", table: str):
        self._client = client
        self._table = table
        self._state = QueryState()
        self._negate_next = False

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        raise NotImplementedError(f"{name}() не поддерживается в duckbase 0.1")

    # глаголы

    def _verb(self, verb: str) -> None:
        if self._state.verb is not None:
            raise NotImplementedError(f"{verb}() после {self._state.verb}() не поддерживается")
        self._state.verb = verb

    def select(self, *columns: str, count: str | None = None) -> "QueryBuilder":
        """Как в postgrest-py: `select("id", "name")` и `select("id, name")` — одно и то же; без колонок — `*`."""
        self._verb("select")
        self._state.columns = ",".join(columns) if columns else "*"
        self._state.count = count
        return self

    def insert(self, json: dict | list[dict]) -> "QueryBuilder":
        self._verb("insert")
        self._state.payload = json
        return self

    def upsert(
        self, json: dict | list[dict], *, on_conflict: str = "", ignore_duplicates: bool = False
    ) -> "QueryBuilder":
        self._verb("upsert")
        self._state.payload = json
        self._state.on_conflict = on_conflict
        self._state.ignore_duplicates = ignore_duplicates
        return self

    def update(self, json: dict) -> "QueryBuilder":
        self._verb("update")
        self._state.payload = json
        return self

    def delete(self) -> "QueryBuilder":
        self._verb("delete")
        return self

    # фильтры

    def _add(self, item: Cond | Group) -> "QueryBuilder":
        if self._negate_next and isinstance(item, Cond):
            self._negate_next = False
            item = Cond(item.column, item.op, item.value, not item.negate)
        self._state.conds.append(item)
        return self

    @property
    def not_(self) -> "QueryBuilder":
        self._negate_next = True
        return self

    def eq(self, column: str, value: Any) -> "QueryBuilder":
        return self._add(Cond(column, "eq", _to_text(value)))

    def neq(self, column: str, value: Any) -> "QueryBuilder":
        return self._add(Cond(column, "neq", _to_text(value)))

    def gt(self, column: str, value: Any) -> "QueryBuilder":
        return self._add(Cond(column, "gt", _to_text(value)))

    def gte(self, column: str, value: Any) -> "QueryBuilder":
        return self._add(Cond(column, "gte", _to_text(value)))

    def lt(self, column: str, value: Any) -> "QueryBuilder":
        return self._add(Cond(column, "lt", _to_text(value)))

    def lte(self, column: str, value: Any) -> "QueryBuilder":
        return self._add(Cond(column, "lte", _to_text(value)))

    def like(self, column: str, pattern: str) -> "QueryBuilder":
        # PostgREST считает * синонимом %
        return self._add(Cond(column, "like", _to_text(pattern).replace("*", "%")))

    def ilike(self, column: str, pattern: str) -> "QueryBuilder":
        return self._add(Cond(column, "ilike", _to_text(pattern).replace("*", "%")))

    def is_(self, column: str, value: Any) -> "QueryBuilder":
        if value is None or value == "null":
            word = None
        elif value is True or value == "true":
            word = "true"
        elif value is False or value == "false":
            word = "false"
        else:
            raise NotImplementedError(f"is_({value!r}): принимает только None, True, False, 'null', 'true', 'false'")
        return self._add(Cond(column, "is", word))

    def in_(self, column: str, values: Any) -> "QueryBuilder":
        if isinstance(values, str | bytes | dict):
            raise TypeError("in_(): ожидался список значений")
        return self._add(Cond(column, "in", tuple(_to_text(v) for v in values)))

    def or_(self, expr: str) -> "QueryBuilder":
        # postgrest-py не отрицает or_(): отрицание переходит на следующий фильтр. Ни то, ни другое
        # не повторяем молча — громкий отказ. Внутри строки not.and(...) / not.or(...) работают.
        if self._negate_next:
            raise NotImplementedError(
                "not_.or_(...) не поддерживается: используйте or_('not.and(...)') или not. внутри"
            )
        return self._add(Group("or", parse_logic(expr)))

    def match(self, query: dict) -> "QueryBuilder":
        for column, value in query.items():
            self.eq(column, value)
        return self

    def filter(self, column: str, operator: str, criteria: str) -> "QueryBuilder":
        return self._add(parse_operand(column, f"{operator}.{criteria}"))

    # модификаторы

    def order(self, column: str, *, desc: bool = False, nullsfirst: bool | None = None) -> "QueryBuilder":
        self._state.order.append((column, desc, nullsfirst))
        return self

    def limit(self, size: int) -> "QueryBuilder":
        self._state.limit = size
        return self

    def range(self, start: int, end: int) -> "QueryBuilder":
        self._state.offset = start
        self._state.limit = end - start + 1
        return self

    def single(self) -> "QueryBuilder":
        self._state.single = "single"
        return self

    def maybe_single(self) -> "QueryBuilder":
        self._state.single = "maybe"
        return self

    # выполнение

    async def execute(self) -> APIResponse:
        state = self._state
        sql, args = await self._client._compile(self._table, state)
        if not sql:
            return _finish(state, [], None)
        pool = self._client._pool
        try:
            if state.single and state.verb != "select":
                # как PostgREST: если строк не одна, изменение откатывается
                async with pool.acquire() as conn, conn.transaction():
                    return _finish(state, *_decode(await conn.fetchrow(sql, *args)))
            return _finish(state, *_decode(await pool.fetchrow(sql, *args)))
        except asyncpg.PostgresError as e:
            raise from_postgres(e) from e


def _decode(row: asyncpg.Record) -> tuple[list[dict], int | None]:
    return json.loads(row[0]), (row[1] if len(row) > 1 else None)


def _finish(state: QueryState, rows: list[dict], count: int | None) -> APIResponse:
    if state.single is None:
        return APIResponse(rows, count)
    if len(rows) == 1:
        return APIResponse(rows[0], count)
    if not rows and state.single == "maybe":
        return APIResponse(None, count)
    raise APIError(
        {
            "code": "PGRST116",
            "message": "JSON object requested, multiple (or no) rows returned",
            "details": f"The result contains {len(rows)} rows",
        }
    )
