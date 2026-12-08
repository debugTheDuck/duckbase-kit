"""Общее для переноса из Supabase и обратно: каталог, полное постраничное чтение, сравнение строк, списки файлов.

Не импортирует `supabase`: клиент Supabase передаётся готовым.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from duckbase.client import Client
from duckbase.errors import StorageError
from duckbase.schema import Catalog
from duckbase.storage import Storage

_ROWS = 1000  # строк в одном запросе чтения (потолок PostgREST по умолчанию)


_FILES = 100  # записей в одной странице list() хранилища Supabase (их значение по умолчанию)


_REMOVE_BATCH = 100


_SHOWN = 20  # сколько проблем показывать в сообщении


_MIGRATIONS = "duckbase_migrations"


_MISSING_TABLE = ("PGRST205", "42P01")


class TransferError(Exception):
    """Перенос остановлен. Текст говорит, что уже изменено, а что нет; DSN и пароли в нём не встречаются."""


def _problems(items: list[str]) -> str:
    shown = "\n".join(items[:_SHOWN])
    if len(items) > _SHOWN:
        shown += f"\n…и ещё {len(items) - _SHOWN}"
    return shown


def _field(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, dict) else getattr(item, name, None)


@dataclass(frozen=True)
class _Remote:
    size: int
    etag: str | None

    @property
    def md5(self) -> str | None:
        """eTag, если это обычный md5 (32 hex); у многочастной загрузки eTag другой — тогда None."""
        if self.etag and _MD5_RE.fullmatch(self.etag.lower()):
            return self.etag.lower()
        return None


async def _remote_files(sb: Any, bucket: str) -> dict[str, _Remote]:
    """Все файлы бакета Supabase: list() не сквозной и постраничный — обходим папки (id = None) и страницы."""
    api = sb.storage.from_(bucket)
    found: dict[str, _Remote] = {}
    folders = [""]
    while folders:
        prefix = folders.pop()
        offset = 0
        while True:
            page = await api.list(prefix, {"limit": _FILES, "offset": offset})
            if not page:
                break
            for entry in page:
                name = _field(entry, "name")
                key = f"{prefix}/{name}" if prefix else str(name)
                if _field(entry, "id") is None:
                    folders.append(key)
                    continue
                meta = _field(entry, "metadata") or {}
                size = meta.get("size")
                if not isinstance(size, int) or isinstance(size, bool):
                    raise TransferError(f"Бакет {bucket}: у файла {key!r} Supabase не сообщил размер")
                etag = meta.get("eTag")
                found[key] = _Remote(size, etag.strip('"') if isinstance(etag, str) else None)
            offset += len(page)  # по числу пришедших: сервер мог урезать страницу
    return found


def _local_files(storage: Storage, bucket: str) -> dict[str, int]:
    """Путь → размер обычных файлов бакета (ссылки и временные `.*.tmp` не в счёт). Нет бакета — пусто."""
    try:
        base = storage.bucket_dir(bucket)
    except StorageError as e:
        if e.status == 404:
            return {}
        raise
    found: dict[str, int] = {}
    for dirpath, _dirs, names in os.walk(base, followlinks=False):
        for name in names:
            if name.startswith(".") and name.endswith(".tmp"):
                continue
            p = Path(dirpath) / name
            st = p.lstat()
            if stat.S_ISREG(st.st_mode):
                found[p.relative_to(base).as_posix()] = st.st_size
    return found


def _md5(path: Path) -> str:
    h = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


async def _catalog(db: Client) -> tuple[list[str], Catalog]:
    """(обычные таблицы схемы клиента по имени, без duckbase_migrations и секций; свежий каталог)."""
    await db._reload_catalog()
    rows = await db.sql.fetch(
        "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = $1 and c.relkind in ('r', 'p') and not c.relispartition and c.relname <> $2 "
        "order by c.relname",
        db._schema,
        _MIGRATIONS,
    )
    return [r["relname"] for r in rows], db._catalog


def _require_pk(catalog: Catalog, tables: Iterable[str]) -> None:
    missing = [t for t in tables if not catalog.table(t).primary_key]
    if missing:
        raise TransferError(
            f"У таблиц нет первичного ключа, сверять и переносить по ключу нечего: {', '.join(missing)}"
        )


def _is_missing_table(e: Exception) -> bool:
    return getattr(e, "code", None) in _MISSING_TABLE


async def _read_all(make: Callable[[str], Any], table: str, order: list[str]) -> list[dict]:
    """Все строки таблицы постранично по 1000 с сортировкой по `order`. Конец — пустая страница
    (а не короткая: если сервер урезал страницу, следующая начнётся с первой непрочитанной строки)."""
    rows: list[dict] = []
    while True:
        q = make(table).select("*")
        for col in order:
            q = q.order(col)
        page = (await q.range(len(rows), len(rows) + _ROWS - 1).execute()).data
        if not page:
            return rows
        rows.extend(page)


def _key(row: dict, pk: tuple[str, ...], table: str, side: str) -> str:
    try:
        return json.dumps([row[c] for c in pk], ensure_ascii=False, sort_keys=True)
    except KeyError as e:
        raise TransferError(f"{table}: в строке из {side} нет колонки первичного ключа {e.args[0]}") from None


def _show_key(row: dict, pk: tuple[str, ...]) -> str:
    return ", ".join(f"{c}={row[c]!r}" for c in pk)


def _same(a: Any, b: Any) -> bool:
    """Равенство разобранного JSON с типами: 1 ≠ "1", 1 ≠ 1.0, True ≠ 1."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:79] + "…"


def _keyed(rows: list[dict], pk: tuple[str, ...], table: str, side: str, diffs: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for row in rows:
        k = _key(row, pk, table, side)
        if k in out:
            diffs.append(f"{table} · {_show_key(row, pk)}: ключ повторяется в {side}")
        out[k] = row
    return out


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_ARRAY_MARKUP = ',{}"\\'
_MD5_RE = re.compile(r"[0-9a-f]{32}")


def _check_bases(old_base: str, new_base: str) -> None:
    for name, value in (("old_base", old_base), ("new_base", new_base)):
        if not value:
            raise TransferError(f"{name} пуст")
        # в текстовом виде массива эти знаки — разметка: замена могла бы поменять число элементов
        if any(c in value for c in _ARRAY_MARKUP) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise TransferError(
                f'{name}: знаки , {{ }} " \\, пробелы и управляющие символы не допускаются (ломают массивы)'
            )
    if old_base in new_base:
        raise TransferError(
            "new_base содержит old_base: после замены старый адрес остался бы в базе, замена не сойдётся"
        )
