"""Обратный перенос: данные и файлы duckbase — обратно в боевой проект Supabase (путь отката).

Не импортирует `supabase`: клиент Supabase передаётся готовым.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from duckbase.client import Client
from duckbase.storage import Storage
from duckbase.supabase_common import (
    _REMOVE_BATCH,
    TransferError,
    _catalog,
    _check_bases,
    _field,
    _ident,
    _is_missing_table,
    _keyed,
    _local_files,
    _md5,
    _read_all,
    _remote_files,
    _require_pk,
    _same,
    _show_key,
)

__all__ = ["PushBackResult", "push_back"]

_UPSERT_BATCH = 500


_DELETE_BATCH = 500  # целочисленный ключ
_DELETE_BATCH_TEXT = 100  # текстовый или uuid-ключ: длина URL у шлюза API
_INTEGER_TYPES = ("smallint", "integer", "bigint")


@dataclass
class PushBackResult:
    """Итог `push_back`: план (при dry_run) или сделанное.

    `tables`: таблица → {"upsert": строк, "delete": строк}; `buckets`: бакет → {"upload": файлов, "delete": файлов};
    `sequences`: SQL для Supabase, после которого новые id не столкнутся с перенесёнными (`setval`).
    """

    tables: dict[str, dict[str, int]] = field(default_factory=dict)
    buckets: dict[str, dict[str, int]] = field(default_factory=dict)
    sequences: list[str] = field(default_factory=list)


def _replace(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return value.replace(old, new)
    if isinstance(value, list):
        return [_replace(v, old, new) for v in value]
    if isinstance(value, dict):
        return {k: _replace(v, old, new) for k, v in value.items()}
    return value


@dataclass
class _TablePlan:
    name: str
    pk: tuple[str, ...]
    upsert: list[dict]
    delete: list[dict]
    delete_batch: int = _DELETE_BATCH


@dataclass
class _BucketPlan:
    name: str
    upload: list[str]
    delete: list[str]


async def _plan_bucket(sb: Any, storage: Storage, name: str, allow_wipe: set[str]) -> _BucketPlan:
    local = await asyncio.to_thread(_local_files, storage, name)
    remote = await _remote_files(sb, name)
    upload = []
    for path, size in sorted(local.items()):
        meta = remote.get(path)
        if meta is not None and meta.size == size and meta.md5 is not None:
            file = await asyncio.to_thread(storage.from_(name).regular_file, path)
            if await asyncio.to_thread(_md5, file) == meta.md5:
                continue
        upload.append(path)  # нет, другой размер, другое содержимое или eTag не md5 — отправить
    delete = sorted(set(remote) - set(local))
    if remote and not local and name not in allow_wipe:
        raise TransferError(
            f"Бакет {name}: в duckbase он пуст, а в Supabase {len(remote)} файлов — push_back стёр бы их все. "
            "Если так и нужно, передайте имя в allow_wipe. В Supabase ничего не изменено."
        )
    return _BucketPlan(name, upload, delete)


_SEQUENCES_SQL = """
select c.relname as tbl, a.attnum, a.attname as col, format('%I.%I', sn.nspname, s.relname) as seq
  from pg_class c
  join pg_namespace n on n.oid = c.relnamespace
  join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
  join pg_depend d on d.refclassid = 'pg_class'::regclass and d.refobjid = c.oid and d.refobjsubid = a.attnum
                  and d.classid = 'pg_class'::regclass and d.deptype in ('a', 'i')
  join pg_class s on s.oid = d.objid and s.relkind = 'S'
  join pg_namespace sn on sn.oid = s.relnamespace
 where n.nspname = $1 and c.relname = any($2::text[])
union
select c.relname, a.attnum, a.attname, format('%I.%I', sn.nspname, s.relname)
  from pg_attrdef ad
  join pg_class c on c.oid = ad.adrelid
  join pg_namespace n on n.oid = c.relnamespace
  join pg_attribute a on a.attrelid = ad.adrelid and a.attnum = ad.adnum
  join pg_depend d on d.classid = 'pg_attrdef'::regclass and d.objid = ad.oid and d.refclassid = 'pg_class'::regclass
  join pg_class s on s.oid = d.refobjid and s.relkind = 'S'
  join pg_namespace sn on sn.oid = s.relnamespace
 where n.nspname = $1 and c.relname = any($2::text[])
"""


async def _sequence_statements(db: Client, tables: list[str]) -> list[str]:
    """`setval` для Supabase: последовательность каждой колонки-счётчика встаёт на max(колонки) в duckbase."""
    rows = await db.sql.fetch(_SEQUENCES_SQL, db._schema, tables)
    rows.sort(key=lambda r: (tables.index(r["tbl"]), r["attnum"]))
    top: dict[str, int | None] = {}
    for r in rows:
        value = await db.sql.fetchval(f"select max({_ident(r['col'])}) from {_ident(db._schema)}.{_ident(r['tbl'])}")
        prev = top.get(r["seq"])
        top[r["seq"]] = value if prev is None else (prev if value is None else max(prev, value))
    out = []
    for seq, value in top.items():
        literal = seq.replace("'", "''")
        if value is None:
            out.append(f"SELECT pg_catalog.setval('{literal}', 1, false);")
        else:
            out.append(f"SELECT pg_catalog.setval('{literal}', {int(value)}, true);")
    return out


async def push_back(
    db: Client,
    sb: Any,
    storage: Storage,
    tables: list[str],
    *,
    old_base: str,
    new_base: str,
    dry_run: bool = False,
    allow_wipe: Collection[str] = (),
    sb_dsn: str | None = None,
) -> PushBackResult:
    """Возвращает данные и файлы duckbase в боевой проект Supabase (путь отката).

    ИЗМЕНЯЕТ И УДАЛЯЕТ в Supabase: строки, которых нет в duckbase, и файлы, которых нет локально;
    записывает (upsert по первичному ключу) новые и изменённые строки, загружает новые и изменённые файлы.
    Работает в два этапа: сначала полный план без изменений (`dry_run=True` на этом останавливается и
    возвращает счётчики), затем применение. Защиты, проверяемые по плану до любых изменений:
    `tables` покрывает все таблицы каталога, кроме `duckbase_migrations`, без неизвестных и повторов;
    у каждой таблицы есть первичный ключ; таблица, в которой duckbase пуст, а в Supabase есть строки,
    и такой же бакет не очищаются, если их имена не названы в `allow_wipe` (неверный DSN на пустую базу не
    должен стереть проект); имена в `allow_wipe`, которых нет ни среди таблиц, ни среди бакетов, — отказ
    (опечатка не должна молча ничего не разрешить); бакет, которого нет в Supabase, — отказ; колонка
    GENERATED ALWAYS AS IDENTITY — отказ (PostgREST не запишет в неё значение); колонка, которая есть в строках
    duckbase, но нет в строках Supabase (таблица там не пуста), — отказ с полным списком по таблицам (схему
    меняли после переезда: сначала примените изменения к Supabase).
    Нужен клиент Supabase с ключом service_role: с ключом anon защита строк (RLS) прячет строки, и план
    вышел бы неверным.
    Порядок: upsert пачками по 500 в порядке `tables` (родители раньше детей) → удаления по ключу в обратном
    порядке (пачками по 500 для целочисленного ключа, по 100 для текстового) → файлы → последовательности.
    Строки уходят как их вернул duckbase, без генерируемых колонок (их считает база Supabase), и только
    `new_base` заменён на `old_base` (и внутри JSON и массивов). Генерируемые колонки и в сравнении не участвуют. Операция НЕ атомарна (у API Supabase нет общей транзакции):
    сбой посередине — `TransferError` с перечнем уже применённого и неприменённого, кодом и текстом ошибки
    (в нём — имя ограничения или таблицы); повтор упрётся в ту же ошибку, пока её причина не устранена.
    `sequences` в результате — `setval` для Supabase (новые id в duckbase шли из его последовательностей);
    с `sb_dsn` (прямое подключение к Postgres проекта) они выполняются после записей.
    """
    _check_bases(old_base, new_base)
    allow_wipe = set(allow_wipe)
    base, catalog = await _catalog(db)
    repeated = sorted({t for t in tables if tables.count(t) > 1})
    unknown = [t for t in dict.fromkeys(tables) if t not in base]
    missing = [t for t in base if t not in tables]
    if repeated or unknown or missing:
        parts = []
        if missing:
            parts.append(f"не названы таблицы: {', '.join(missing)}")
        if unknown:
            parts.append(f"неизвестные таблицы: {', '.join(unknown)}")
        if repeated:
            parts.append(f"повторяются: {', '.join(repeated)}")
        raise TransferError(
            "Список tables для push_back неверен — " + "; ".join(parts) + ". В Supabase ничего не изменено."
        )
    _require_pk(catalog, tables)
    always = [f"{t}.{c}" for t in tables for c in sorted(catalog.table(t).identity_always)]
    if always:
        raise TransferError(
            "Колонки GENERATED ALWAYS AS IDENTITY: PostgREST не может записать в них перенесённые значения — "
            f"смените их в Supabase на BY DEFAULT: {', '.join(always)}. В Supabase ничего не изменено."
        )
    local_buckets = [info.name for info in await asyncio.to_thread(storage.list_buckets)]
    unknown_wipe = sorted(allow_wipe - set(tables) - set(local_buckets))
    if unknown_wipe:
        raise TransferError(
            f"allow_wipe: нет таких таблиц и бакетов: {', '.join(unknown_wipe)}. В Supabase ничего не изменено."
        )

    # этап 1: план, ничего не меняется
    table_plans: list[_TablePlan] = []
    drift: list[str] = []
    for table in tables:
        meta = catalog.table(table)
        pk = meta.primary_key
        # генерируемые колонки считает сама база Supabase: в записи и в сравнении их нет
        db_rows = [
            {k: v for k, v in row.items() if k not in meta.generated}
            for row in _replace(await _read_all(db.table, table, list(pk)), new_base, old_base)
        ]
        try:
            sb_rows = await _read_all(sb.table, table, list(pk))
        except Exception as e:
            if _is_missing_table(e):
                raise TransferError(f"Таблицы {table} нет в Supabase. В Supabase ничего не изменено.") from None
            raise
        if sb_rows:
            # колонка, которой в Supabase нет (миграция после переезда): PostgREST отклонил бы запись посреди отката
            sb_columns = {c for r in sb_rows for c in r}
            extra = sorted({c for r in db_rows for c in r} - sb_columns)
            if extra:
                drift.append(f"{table}: {', '.join(extra)}")
        nulls = [r for r in sb_rows + db_rows if any(r.get(c) is None for c in pk)]
        if nulls:
            raise TransferError(
                f"{table}: в колонке первичного ключа NULL ({_show_key(nulls[0], pk)}) — так не бывает, "
                "строку не удалить и не записать по ключу. В Supabase ничего не изменено."
            )
        ignored: list[str] = []
        sb_map = _keyed(sb_rows, pk, table, "supabase", ignored)
        db_map = _keyed(db_rows, pk, table, "duckbase", ignored)
        if ignored:
            raise TransferError(f"{table}: {ignored[0]}. В Supabase ничего не изменено.")
        if sb_rows and not db_rows and table not in allow_wipe:
            raise TransferError(
                f"Таблица {table}: в duckbase она пуста, а в Supabase {len(sb_rows)} строк — push_back стёр бы их все. "
                "Если так и нужно, передайте имя в allow_wipe. В Supabase ничего не изменено."
            )
        upsert = [
            row
            for k, row in db_map.items()
            if k not in sb_map or not all(c in sb_map[k] and _same(sb_map[k][c], v) for c, v in row.items())
        ]
        delete = [row for k, row in sb_map.items() if k not in db_map]
        integer_key = all(meta.cast_type(c) in _INTEGER_TYPES for c in pk)
        batch = _DELETE_BATCH if integer_key else _DELETE_BATCH_TEXT
        table_plans.append(_TablePlan(table, pk, upsert, delete, batch))
    if drift:
        raise TransferError(
            "В duckbase есть колонки, которых нет в Supabase (схему меняли после переезда) — PostgREST отклонил бы "
            f"запись посреди отката: {'; '.join(drift)}. Добавьте колонки в Supabase или уберите их в duckbase. "
            "В Supabase ничего не изменено."
        )

    remote_buckets = {_field(b, "name") for b in await sb.storage.list_buckets()}
    bucket_plans: list[_BucketPlan] = []
    for name in local_buckets:
        if name not in remote_buckets:
            raise TransferError(f"Бакета {name} нет в Supabase — создайте его там. В Supabase ничего не изменено.")
        bucket_plans.append(await _plan_bucket(sb, storage, name, allow_wipe))

    result = PushBackResult(
        tables={p.name: {"upsert": len(p.upsert), "delete": len(p.delete)} for p in table_plans},
        buckets={p.name: {"upload": len(p.upload), "delete": len(p.delete)} for p in bucket_plans},
        sequences=await _sequence_statements(db, tables),
    )
    if dry_run:
        return result

    # этап 2: применение
    steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
    for p in table_plans:
        if p.upsert:
            steps.append((f"запись {p.name}", lambda p=p: _upsert(sb, p)))
    for p in reversed(table_plans):
        if p.delete:
            steps.append((f"удаление {p.name}", lambda p=p: _delete(sb, p)))
    for b in bucket_plans:
        if b.upload or b.delete:
            steps.append((f"файлы {b.name}", lambda b=b: _sync_bucket(sb, storage, b)))
    if sb_dsn is not None and result.sequences:
        steps.append(("последовательности", lambda: _run_sequences(sb_dsn, result.sequences)))
    for i, (label, run) in enumerate(steps):
        try:
            await run()
        except Exception as e:
            done = ", ".join(s for s, _ in steps[:i]) or "ничего"
            rest = ", ".join(s for s, _ in steps[i + 1 :]) or "ничего"
            reason = str(e) if not isinstance(e, OSError) else (e.strerror or type(e).__name__)
            code = getattr(e, "code", None)
            details = getattr(e, "details", None)
            cause = f"{type(e).__name__}{f' {code}' if code else ''}: {reason}{f' ({details})' if details else ''}"
            raise TransferError(
                f"Обратный перенос прерван на шаге «{label}»: {cause}. Операция не атомарна. "
                f"Уже применено: {done}. Прервано на: {label} (могло примениться частично). "
                f"Не применено: {rest}. Пока причина не устранена, при повторном запуске та же ошибка "
                f"повторится на том же шаге ({label})."
            ) from None
    return result


async def _upsert(sb: Any, plan: _TablePlan) -> None:
    for i in range(0, len(plan.upsert), _UPSERT_BATCH):
        await sb.table(plan.name).upsert(plan.upsert[i : i + _UPSERT_BATCH], on_conflict=",".join(plan.pk)).execute()


_BATCH_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")


def _batchable(value: Any) -> bool:
    """Белый список для in_(): int (не bool) или строка из [A-Za-z0-9_-]+ (uuid, числа строкой, слаги).

    Всё остальное — пробелы (PostgREST пропускает их перед первым значением списка), кавычки, обратная
    косая, пустая строка, не-ASCII, float, bool, Decimal, даты — удаляется по одной строке через eq:
    так ни версия postgrest-py, ни разбор списка в PostgREST не могут превратить ключ в чужой.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and _BATCH_KEY_RE.fullmatch(value) is not None


async def _delete(sb: Any, plan: _TablePlan) -> None:
    """Удаление по первичному ключу.

    Пачкой через in_() идут только ключи, все колонки которых проходят белый список `_batchable`; любой
    другой ключ удаляется отдельно — `eq` по каждой колонке ключа. Пачки: строки группируются по всем
    колонкам ключа, кроме последней, значения последней — по 500 для целочисленного ключа, по 100 для
    текстового и uuid (длина URL у шлюза API).
    """
    *head, last = plan.pk
    groups: dict[str, tuple[list[Any], list[Any]]] = {}
    for row in plan.delete:
        if not all(_batchable(row[c]) for c in plan.pk):
            q = sb.table(plan.name).delete()
            for col in plan.pk:
                q = q.eq(col, row[col])
            await q.execute()
            continue
        prefix = [row[c] for c in head]
        groups.setdefault(json.dumps(prefix, sort_keys=True), (prefix, []))[1].append(row[last])
    for prefix, values in groups.values():
        for i in range(0, len(values), plan.delete_batch):
            q = sb.table(plan.name).delete()
            for col, value in zip(head, prefix, strict=True):
                q = q.eq(col, value)
            await q.in_(last, values[i : i + plan.delete_batch]).execute()


async def _sync_bucket(sb: Any, storage: Storage, plan: _BucketPlan) -> None:
    remote = sb.storage.from_(plan.name)
    local = storage.from_(plan.name)
    for path in plan.upload:
        data = await local.download(path)
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        await remote.upload(path, data, {"upsert": "true", "content-type": mime})
    for i in range(0, len(plan.delete), _REMOVE_BATCH):
        await remote.remove(plan.delete[i : i + _REMOVE_BATCH])


async def _run_sequences(sb_dsn: str, statements: list[str]) -> None:
    conn = await asyncpg.connect(sb_dsn)
    try:
        async with conn.transaction():
            for sql in statements:
                await conn.execute(sql)
    finally:
        await conn.close()
