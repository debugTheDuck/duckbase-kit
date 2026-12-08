"""Каталог схемы: таблицы, типы колонок, первичные ключи. По нему сверяются имена и приводятся значения."""

from dataclasses import dataclass, field

import asyncpg

from duckbase.errors import APIError

# Одним запросом: колонки в порядке объявления, тип с модификатором (typ) и тип для приведения значений
# фильтров (cast_typ), позиция в первичном ключе (null — не входит).
# cast_typ — базовый тип без модификатора: домены разворачиваются до базового типа (и у элемента массива),
# иначе приведение к домену над varchar(3) / numeric(10,2) снова обрезает или округляет значение.
# format_type(…, null) у char и bit даёт «character» и «bit», а это char(1) и bit(1) — поэтому bpchar и "bit"
# в кавычках (так у bit нет длины по умолчанию).
_QUERY = """
with recursive dom(oid, base) as (
    select t.oid, t.typbasetype from pg_type t where t.typtype = 'd'
    union all
    select dom.oid, t.typbasetype from dom join pg_type t on t.oid = dom.base where t.typtype = 'd'
), dom_base as (
    select dom.oid, dom.base from dom join pg_type b on b.oid = dom.base where b.typtype <> 'd'
)
select c.relname as tbl, a.attname as col, format_type(a.atttypid, a.atttypmod) as typ,
       case r.base
            when 'bpchar'::regtype::oid then 'bpchar'
            when '_bpchar'::regtype::oid then 'bpchar[]'
            when 'bit'::regtype::oid then '"bit"'
            when '_bit'::regtype::oid then '"bit"[]'
            else format_type(r.base, null) end || case when e.is_array then '[]' else '' end as cast_typ,
       (select k.ord
          from pg_index i, unnest(i.indkey::int2[]) with ordinality as k(num, ord)
         where i.indrelid = c.oid and i.indisprimary and k.num = a.attnum) as pk_pos,
       a.attgenerated <> '' as is_generated, a.attidentity = 'a' as identity_always
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
  join pg_type at on at.oid = a.atttypid
  -- массив: дальше разворачиваем тип элемента и добавляем [] обратно
  cross join lateral (
      select at.typcategory = 'A' and at.typtype = 'b' and at.typelem <> 0 as is_array,
             case when at.typcategory = 'A' and at.typtype = 'b' and at.typelem <> 0
                  then at.typelem else at.oid end as oid
  ) e
  cross join lateral (
      select coalesce((select dom_base.base from dom_base where dom_base.oid = e.oid), e.oid) as base
  ) r
 where n.nspname = $1 and c.relkind in ('r', 'v', 'm', 'p')
 order by c.relname, a.attnum
"""


@dataclass(frozen=True)
class Table:
    schema: str
    name: str
    columns: dict[str, str]  # имя -> тип строкой из format_type
    primary_key: tuple[str, ...]
    # имя -> тип без модификатора (format_type(…, null)): к нему приводятся значения фильтров, иначе
    # 'abcdef'::varchar(3) обрезается до 'abc', а '2.555'::numeric(10,2) округляется, и фильтр ловит не те строки
    cast_types: dict[str, str] = field(default_factory=dict)
    # GENERATED … STORED: значение считает сама база, записывать его нельзя
    generated: frozenset[str] = frozenset()
    # GENERATED ALWAYS AS IDENTITY: явное значение отклоняется без OVERRIDING SYSTEM VALUE
    identity_always: frozenset[str] = frozenset()

    def column_type(self, name: str) -> str:
        try:
            return self.columns[name]
        except KeyError:
            raise APIError(
                {"code": "42703", "message": f'column "{name}" of relation "{self.name}" does not exist'}
            ) from None

    def cast_type(self, name: str) -> str:
        """Тип для приведения значения фильтра; колонки нет в cast_types — тип из columns."""
        full = self.column_type(name)
        return self.cast_types.get(name, full)


class Catalog:
    def __init__(self, tables: dict[str, Table]):
        self._tables = tables

    @classmethod
    async def load(cls, conn: asyncpg.Connection, schema: str = "public") -> "Catalog":
        rows = await conn.fetch(_QUERY, schema)
        columns: dict[str, dict[str, str]] = {}
        cast_types: dict[str, dict[str, str]] = {}
        pks: dict[str, list[tuple[int, str]]] = {}
        generated: dict[str, set[str]] = {}
        identity: dict[str, set[str]] = {}
        for r in rows:
            columns.setdefault(r["tbl"], {})[r["col"]] = r["typ"]
            cast_types.setdefault(r["tbl"], {})[r["col"]] = r["cast_typ"]
            if r["is_generated"]:
                generated.setdefault(r["tbl"], set()).add(r["col"])
            if r["identity_always"]:
                identity.setdefault(r["tbl"], set()).add(r["col"])
            if r["pk_pos"] is not None:
                pks.setdefault(r["tbl"], []).append((r["pk_pos"], r["col"]))
        tables = {
            name: Table(
                schema,
                name,
                cols,
                tuple(col for _, col in sorted(pks.get(name, []))),
                cast_types[name],
                frozenset(generated.get(name, ())),
                frozenset(identity.get(name, ())),
            )
            for name, cols in columns.items()
        }
        return cls(tables)

    def table(self, name: str) -> Table:
        try:
            return self._tables[name]
        except KeyError:
            raise APIError(
                {"code": "PGRST205", "message": f"Could not find the table '{name}' in the schema cache"}
            ) from None
