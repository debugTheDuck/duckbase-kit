"""Двойник асинхронного клиента supabase-py поверх словарей — для тестов переноса.

Повторяет то, на что опирается перенос: потолок в 1000 строк на запрос (как max_rows у PostgREST),
`range`, `order`, `eq`, `in_`, `upsert(on_conflict=…)`, `delete()`; хранилище с несквозным `list`
(папки — записи с `id = None`, по умолчанию 100 записей, `limit`/`offset`), `download`, `upload`, `remove`.
Каждый изменяющий вызов записывается в `mutations`: по нему тесты проверяют «ничего не изменилось».
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

MAX_ROWS = 1000


class FakeAPIError(Exception):
    """Как postgrest.exceptions.APIError: есть `code` и `message`."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass
class Response:
    data: Any


def _postgrest_in_list(text: str) -> list[str]:
    """Список значений in.(…) так, как его разбирает PostgREST: "…" — значение в кавычках (\\ экранирует),
    иначе — до запятой; пробелы сразу после открывающей скобки (перед первым значением) пропускаются."""
    text = text.lstrip()
    items: list[str] = []
    i = 0
    while i <= len(text):
        if i < len(text) and text[i] == '"':
            j, buf = i + 1, []
            while j < len(text) and text[j] != '"':
                if text[j] == "\\" and j + 1 < len(text):
                    j += 1
                buf.append(text[j])
                j += 1
            items.append("".join(buf))
            comma = text.find(",", j + 1)
            i = len(text) + 1 if comma < 0 else comma + 1
        else:
            comma = text.find(",", i)
            end = len(text) if comma < 0 else comma
            items.append(text[i:end])
            i = end + 1
    return items


class FakeQuery:
    def __init__(self, sb: FakeSupabase, table: str):
        self._sb = sb
        self._table = table
        self._verb: str | None = None
        self._columns: list[str] | None = None
        self._conds: list[tuple[str, str, Any]] = []
        self._order: list[tuple[str, bool]] = []
        self._range: tuple[int, int] | None = None
        self._payload: list[dict] = []
        self._on_conflict: list[str] = []

    def select(self, columns: str = "*") -> FakeQuery:
        self._verb = "select"
        self._columns = None if columns.strip() == "*" else [c.strip() for c in columns.split(",")]
        return self

    def upsert(self, rows: dict | list[dict], *, on_conflict: str = "") -> FakeQuery:
        self._verb = "upsert"
        self._payload = copy.deepcopy(rows if isinstance(rows, list) else [rows])
        self._on_conflict = [c.strip() for c in on_conflict.split(",") if c.strip()]
        return self

    def delete(self) -> FakeQuery:
        self._verb = "delete"
        return self

    def eq(self, column: str, value: Any) -> FakeQuery:
        self._conds.append(("eq", column, value))
        return self

    def in_(self, column: str, values: Any) -> FakeQuery:
        values = list(values)
        if self._sb.old_in_quoting and all(isinstance(v, str) for v in values):
            # как postgrest-py < 2.33: кавычки вокруг значений с ,:() без экранирования " и \ —
            # PostgREST читает получившуюся строку по-своему
            values = _postgrest_in_list(",".join(f'"{v}"' if any(c in v for c in ",:()") else v for v in values))
        self._conds.append(("in", column, values))
        return self

    def order(self, column: str, *, desc: bool = False) -> FakeQuery:
        self._order.append((column, desc))
        return self

    def range(self, start: int, end: int) -> FakeQuery:
        self._range = (start, end)
        return self

    def _match(self, row: dict) -> bool:
        for op, col, val in self._conds:
            if op == "eq" and row.get(col) != val:
                return False
            if op == "in" and row.get(col) not in val:
                return False
        return True

    async def execute(self) -> Response:
        sb = self._sb
        if self._table not in sb.tables:
            raise FakeAPIError("PGRST205", f"Could not find the table 'public.{self._table}' in the schema cache")
        rows = sb.tables[self._table]
        if self._verb == "select":
            found = [r for r in rows if self._match(r)]
            for col, desc in reversed(self._order):
                found.sort(key=lambda r, c=col: (r.get(c) is None, r.get(c)), reverse=desc)
            if self._range is not None:
                found = found[self._range[0] : self._range[1] + 1]
            found = found[:MAX_ROWS]
            if self._columns is not None:
                found = [{c: r[c] for c in self._columns} for r in found]
            sb.selects.append(self._table)
            return Response(copy.deepcopy(found))
        if self._verb == "upsert":
            if sb.fail_upsert_on == self._table:
                raise FakeAPIError(sb.fail_code, sb.fail_message or f"сбой при записи в {self._table}")
            # как Postgres за PostgREST: в генерируемую колонку и identity ALWAYS писать нельзя
            for col in sorted(sb.generated.get(self._table, ())):
                if any(col in row for row in self._payload):
                    raise FakeAPIError("428C9", f'cannot insert a non-DEFAULT value into column "{col}"')
            key = self._on_conflict
            for new in self._payload:
                for i, old in enumerate(rows):
                    if all(old.get(c) == new.get(c) for c in key):
                        rows[i] = {**old, **new}
                        break
                else:
                    rows.append(new)
            sb.mutations.append(("upsert", self._table, len(self._payload)))
            return Response(copy.deepcopy(self._payload))
        if self._verb == "delete":
            if not self._conds:
                raise FakeAPIError("21000", "DELETE requires a WHERE clause")
            gone = [r for r in rows if self._match(r)]
            sb.tables[self._table] = [r for r in rows if not self._match(r)]
            sb.mutations.append(("delete", self._table, len(gone)))
            sb.delete_filters.append((self._table, copy.deepcopy(self._conds)))
            return Response(copy.deepcopy(gone))
        raise AssertionError(f"двойник: не выбрано действие для {self._table}")


@dataclass
class FakeBucketData:
    public: bool
    files: dict[str, bytes] = field(default_factory=dict)
    # подмена размера в метаданных list (путь → размер), чтобы проверить сверку размеров
    fake_sizes: dict[str, int] = field(default_factory=dict)
    # подмена eTag (путь → значение), например составной eTag многочастной загрузки «…-2»
    fake_etags: dict[str, str] = field(default_factory=dict)


class FakeBucket:
    def __init__(self, sb: FakeSupabase, name: str):
        self._sb = sb
        self._name = name

    def _data(self) -> FakeBucketData:
        try:
            return self._sb.buckets[self._name]
        except KeyError:
            raise FakeAPIError("404", "Bucket not found") from None

    async def list(self, path: str = "", options: dict | None = None) -> list[dict]:
        opts = options or {}
        limit, offset = int(opts.get("limit", 100)), int(opts.get("offset", 0))
        data = self._data()
        prefix = f"{path.strip('/')}/" if path.strip("/") else ""
        folders: set[str] = set()
        entries: list[dict] = []
        for key, content in data.files.items():
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix) :]
            head, sep, _ = rest.partition("/")
            if sep:
                folders.add(head)
                continue
            size = data.fake_sizes.get(key, len(content))
            meta = {
                "size": size,
                "eTag": f'"{data.fake_etags.get(key, hashlib.md5(content).hexdigest())}"',
                "mimetype": "application/octet-stream",
            }
            entries.append({"name": rest, "id": f"id-{key}", "metadata": meta})
        entries += [{"name": f, "id": None, "metadata": None} for f in folders]
        entries.sort(key=lambda e: e["name"])
        self._sb.list_calls += 1
        return copy.deepcopy(entries[offset : offset + limit])

    async def download(self, path: str) -> bytes:
        self._sb.downloads.append((self._name, path))
        try:
            return self._data().files[path]
        except KeyError:
            raise FakeAPIError("404", "Object not found") from None

    async def upload(self, path: str, file: bytes, file_options: dict | None = None) -> dict:
        opts = file_options or {}
        data = self._data()
        if path in data.files and str(opts.get("upsert", "false")).lower() != "true":
            raise FakeAPIError("409", "The resource already exists")
        data.files[path] = bytes(file)
        data.fake_sizes.pop(path, None)
        data.fake_etags.pop(path, None)
        self._sb.mutations.append(("upload", self._name, path))
        return {"Key": f"{self._name}/{path}"}

    async def remove(self, paths: list[str]) -> list[dict]:
        data = self._data()
        gone = [p for p in paths if data.files.pop(p, None) is not None]
        self._sb.mutations.append(("remove", self._name, tuple(paths)))
        return [{"name": p} for p in gone]


class FakeStorageClient:
    def __init__(self, sb: FakeSupabase):
        self._sb = sb

    def from_(self, name: str) -> FakeBucket:
        return FakeBucket(self._sb, name)

    async def list_buckets(self) -> list[Any]:
        items = [{"name": n, "id": n, "public": b.public} for n, b in sorted(self._sb.buckets.items())]
        if self._sb.buckets_as_dicts:
            return items
        return [SimpleNamespace(**i) for i in items]


class FakeSupabase:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict]] = {}
        self.buckets: dict[str, FakeBucketData] = {}
        self.buckets_as_dicts = False
        self.fail_upsert_on: str | None = None
        # строгий режим: in_() ведёт себя как postgrest-py до 2.33 (кавычки без экранирования)
        self.old_in_quoting = False
        self.delete_filters: list[tuple[str, list[tuple[str, str, Any]]]] = []
        self.fail_code = "57014"
        self.fail_message: str | None = None
        # таблица → колонки, запись в которые отклоняется (GENERATED … STORED, GENERATED ALWAYS AS IDENTITY)
        self.generated: dict[str, set[str]] = {}
        self.mutations: list[tuple] = []
        self.downloads: list[tuple[str, str]] = []
        self.selects: list[str] = []
        self.list_calls = 0
        self.storage = FakeStorageClient(self)

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self, name)

    def add_bucket(self, name: str, *, public: bool, files: dict[str, bytes] | None = None) -> None:
        self.buckets[name] = FakeBucketData(public, dict(files or {}))
