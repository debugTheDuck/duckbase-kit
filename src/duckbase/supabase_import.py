"""Перенос из Supabase в duckbase и обратно.

Порядок переезда: `pull` (схема и данные) → `copy_storage` (файлы) → `parity` (сверка значение в значение;
только ДО замены ссылок — после неё каждая ссылка на файл считалась бы расхождением) → `rewrite_urls`
(ссылки на файлы) → метка боевой базы (`go-live`) → переключение приложения. Путь отката — `push_back` (модуль `supabase_push`):
данные и файлы duckbase возвращаются в боевой проект Supabase. Общие помощники — `supabase_common`.

Опасные места и что их защищает (подробно — в docstring каждой функции):
- `pull` удаляет схему `public` цели — только если нет метки боевой базы, цель не Supabase и не сам источник,
  а схема источника прошла проверку на неподдерживаемое;
- `copy_storage(mirror=True)` удаляет локальные файлы — только после скачивания и сверки размеров и md5,
  и не опустошает бакет, который Supabase показал пустым;
- `push_back` удаляет строки и файлы в Supabase — только по полному плану, без «стереть всё» без разрешения.

Модуль не импортирует `supabase`: клиент Supabase (асинхронный, как у supabase-py) передаётся готовым.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Collection
from contextlib import suppress
from pathlib import Path
from typing import Any

import asyncpg

from duckbase.backup import _count_tables, _count_via_psql
from duckbase.client import Client
from duckbase.errors import BackupError, StorageError
from duckbase.migrate import _strip_sql, find_transaction_control, split_statements
from duckbase.pgtools import pg_env, run_pg, tools_env
from duckbase.shipping import _ROLE_RE, _check_role_exists
from duckbase.storage import BUCKET_RE, Storage, _check_path
from duckbase.supabase_common import (
    _MIGRATIONS,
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
    _problems,
    _read_all,
    _Remote,
    _remote_files,
    _require_pk,
    _same,
    _short,
    _show_key,
)

__all__ = [
    "TransferError",
    "clean_schema_dump",
    "copy_storage",
    "find_unsupported",
    "parity",
    "pull",
    "rewrite_urls",
]

_SUPABASE_HOSTS = (".supabase.co", ".supabase.com")


_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


_TEXTUAL = ("text", "character varying", "json", "jsonb")


_UNSUPPORTED_RE = re.compile(
    r"\bauth\.|\bextensions\.|\bstorage\.|supabase_|pgsodium|\bvault\.|\bcreate\s+extension\b", re.IGNORECASE
)


def _peel(chunk: str) -> tuple[str, str]:
    """(шапка из пустых строк и комментариев без мета-команд psql, сам оператор)."""
    lines = chunk.splitlines(keepends=True)
    head: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s and not s.startswith("--") and not s.startswith("\\"):
            break
        if not s.startswith("\\"):  # \restrict / \unrestrict и прочие мета-команды не переносятся
            head.append(lines[i])
        i += 1
    return "".join(head), "".join(lines[i:])


def _verdict(body: str) -> str | None:
    """None — оператор остаётся как есть; "" — убрать целиком; иначе — заменить этим текстом."""
    words = _strip_sql(body).strip().rstrip(";").lower().split()
    if not words:
        return None
    first, second = words[0], words[1] if len(words) > 1 else ""
    joined = " ".join(words)
    if first == "set":
        if words == ["set", "local", "check_function_bodies", "=", "false"]:
            return None  # уже наш вид: повторная чистка ничего не меняет
        if words == ["set", "check_function_bodies", "=", "false"]:
            # тела функций pg_dump ставит раньше таблиц; LOCAL — только до конца транзакции миграции
            return "SET LOCAL check_function_bodies = false;"
        return ""
    if first == "select" and "set_config(" in joined:
        return ""
    if first in ("grant", "revoke"):
        return ""
    if words[:3] == ["alter", "default", "privileges"]:
        return ""
    if second == "policy" and first in ("create", "alter", "drop"):
        return ""
    if words[:3] == ["comment", "on", "policy"]:
        return ""
    if first == "alter" and second == "table" and joined.endswith("row level security"):
        return ""
    if first == "alter" and "owner" in words:
        i = len(words) - 1 - words[::-1].index("owner")
        if words[i + 1 : i + 2] == ["to"] and len(words) - i <= 3 and words[i - 1] not in ("column", "rename"):
            return ""
    if words[:3] == ["create", "schema", "public"] or words[:6] == [
        "create",
        "schema",
        "if",
        "not",
        "exists",
        "public",
    ]:
        return ""
    if words[:4] == ["comment", "on", "schema", "public"]:
        return ""
    return None


def clean_schema_dump(sql: str) -> str:
    """Вывод `pg_dump --schema-only` без того, что принадлежит Supabase, а не схеме приложения.

    Убираются целыми операторами (с шапкой-комментарием pg_dump): включение и FORCE защиты строк (RLS),
    политики и комментарии к ним, GRANT/REVOKE, ALTER DEFAULT PRIVILEGES, смены владельца,
    CREATE SCHEMA public и комментарий к ней, мета-команды `\\restrict`/`\\unrestrict`, SET-строки сессии и
    `set_config('search_path', '', false)` (иначе после миграции у соединения пустой search_path).
    `SET check_function_bodies = false` остаётся как `SET LOCAL …`: без него функция на языке sql, которую
    pg_dump ставит раньше таблиц, не создаётся. Границы операторов учитывают строки и долларовые тела функций.
    """
    out: list[str] = []
    for chunk in split_statements(sql):
        head, body = _peel(chunk)
        verdict = _verdict(body)
        if verdict is None:
            out.append(head + body)
        elif verdict:
            out.append(head + verdict)
    return "".join(out)


def find_unsupported(sql: str) -> list[str]:
    """Строки, где схема опирается на Supabase: `auth.`, `extensions.`, `storage.`, `supabase_`, `pgsodium`,
    `vault.`, `CREATE EXTENSION`. Каждая строка — один раз, по порядку. Пустой список — схема самодостаточна.
    """
    return [line.strip() for line in sql.splitlines() if _UNSUPPORTED_RE.search(line)]


def _env(dsn: str, what: str) -> dict[str, str]:
    try:
        return pg_env(dsn)
    except BackupError as e:
        raise TransferError(f"{what}: {e}") from None


def _place(env: dict[str, str]) -> tuple[str, int, str]:
    """(хост, порт, база) — по ним сравнивается «та же база»; сокет и localhost считаются одним хостом."""
    host = env.get("PGHOST", "").lower()
    if not host or host.startswith("/") or host in _LOCAL_HOSTS:
        host = "localhost"
    try:
        port = int(env.get("PGPORT") or 5432)
    except ValueError:
        port = -1
    return host, port, env.get("PGDATABASE") or env.get("PGUSER", "")


def _is_supabase(env: dict[str, str]) -> bool:
    host = env.get("PGHOST", "").lower().rstrip(".")
    return any(host.endswith(suffix) for suffix in _SUPABASE_HOSTS)


def _check_pull_targets(
    source_dsn: str, target_dsn: str, tools_target_dsn: str | None, live_marker: Path, owner_role: str | None
) -> None:
    """Все отказы pull, которым не нужна ни одна база."""
    if os.path.lexists(live_marker):
        project = Path(os.path.abspath(live_marker)).parent.name
        raise TransferError(f"база {project or ''} боевая: pull запрещён (есть метка {Path(live_marker).name})")
    source = _env(source_dsn, "source_dsn")
    targets = [("target_dsn", _env(target_dsn, "target_dsn"))]
    if tools_target_dsn is not None:
        _env(tools_target_dsn, "tools_target_dsn")
        # инструменты берут базу из target_dsn: сравниваем то, куда они подключатся на самом деле
        targets.append(("tools_target_dsn", tools_env(target_dsn, tools_target_dsn)))
    for name, env in targets:
        if _is_supabase(env):
            raise TransferError(f"{name} указывает на хост Supabase: цель pull очищается, Supabase ею быть не может")
        if _place(env) == _place(source):
            raise TransferError(f"{name} и source_dsn — одна и та же база: pull удалил бы источник")
    if owner_role is not None and not _ROLE_RE.fullmatch(owner_role):
        raise TransferError("owner_role: допустимы латиница, цифры, _ и $ (не с цифры), до 63 знаков")


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _make_workdir() -> Path:
    """Рабочая папка pull: 0o700 (в дампе персональные данные), файлы в ней — 0o600."""
    return Path(tempfile.mkdtemp(prefix="duckbase-pull-"))


_SNAPSHOT_SQL = "select pg_export_snapshot()"
_NO_SNAPSHOT = (
    "Снимок источника не экспортируется или не принимается pg_dump: через пулер в режиме transaction так нельзя — "
    "нужно подключение в режиме session (порт 5432 пулера) или прямое подключение к базе."
)
_MIN_PSQL = "17.6 (или 16.10, 15.14, 14.19, 13.22)"


async def _probe_psql(pg_exec: list[str], env: dict[str, str], work: Path) -> None:
    """psql понимает \\restrict? Старый psql упал бы на применении схемы — уже после очистки цели."""
    key = secrets.token_hex(8)
    probe = work / "probe.sql"
    try:
        await asyncio.to_thread(_write_private, probe, f"\\restrict {key}\n\\unrestrict {key}\n")
        await run_pg(pg_exec, ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1"], env=env, stdin=probe)
    except (BackupError, OSError) as e:
        raise TransferError(
            f"Проверка psql до очистки цели не прошла: нужен psql с \\restrict, версии не ниже {_MIN_PSQL}, "
            f"и подключение к цели. Цель не тронута.\n{_reason(e)}"
        ) from None


def _reason(e: BaseException) -> str:
    if isinstance(e, OSError):
        return f"{type(e).__name__}: {e.strerror or e}"
    if isinstance(e, UnicodeError):
        return f"{type(e).__name__}: текст не в UTF-8"
    return str(e)


async def _dump_source(source_dsn: str, source_env: dict[str, str], pg_exec: list[str], dump: Path) -> dict[str, int]:
    """Дамп источника и число строк — из одного снимка. Транзакция со снимком открыта, пока работает pg_dump."""
    try:
        conn = await asyncpg.connect(source_dsn)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
        raise TransferError(f"Не удалось подключиться к источнику ({type(e).__name__}). Цель не тронута.") from None
    try:
        try:
            await conn.execute("begin isolation level repeatable read read only")
            snapshot = await conn.fetchval(_SNAPSHOT_SQL)
            expected = await _count_tables(conn)
        except asyncpg.PostgresError as e:
            raise TransferError(f"{_NO_SNAPSHOT} ({e}). Цель не тронута.") from None
        except (asyncpg.InterfaceError, OSError) as e:
            raise TransferError(
                f"Соединение с источником потеряно во время снимка ({_reason(e)}). Цель не тронута."
            ) from None
        argv = ["pg_dump", "-Fc", f"--snapshot={snapshot}", "--schema=public", "--no-owner", "--no-privileges"]
        try:
            await run_pg(pg_exec, argv, env=source_env, stdout=dump)
        except BackupError as e:
            hint = f"\n{_NO_SNAPSHOT}" if "snapshot" in str(e).lower() else ""
            raise TransferError(f"Не удалось снять дамп источника: {e}{hint}\nЦель не тронута.") from None
    finally:
        with suppress(asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            await conn.close()  # закрытие завершает транзакцию снимка; потерянное соединение не мешает ошибке выше
    return expected


async def _psql_file(pg_exec: list[str], env: dict[str, str], path: Path, sql: str, owner_role: str | None) -> None:
    """SQL одним файлом через psql в одной транзакции. \\restrict запрещает мета-команды, пришедшие с дампом."""
    head = f"\\restrict {secrets.token_hex(16)}\nSET client_encoding = 'UTF8';\n"  # файл пишем в UTF-8
    if owner_role:
        head += f'SET ROLE "{owner_role}";\n'
    await asyncio.to_thread(_write_private, path, head + sql)
    await run_pg(pg_exec, ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction"], env=env, stdin=path)


async def pull(
    source_dsn: str,
    target_dsn: str,
    *,
    pg_exec: list[str],
    live_marker: Path,
    schema_out: Path | None = None,
    tools_target_dsn: str | None = None,
    owner_role: str | None = None,
) -> dict[str, int]:
    """Копирует схему `public` источника (Supabase) с данными в цель; возвращает число строк по таблицам цели.

    УНИЧТОЖАЕТ: всю схему `public` цели (`drop schema public cascade`) со всеми данными.
    Защиты, до любого обращения к базам: есть `live_marker` — отказ (боевую базу не перезаписать);
    цель (`target_dsn` или `tools_target_dsn`) — хост Supabase или та же база, что источник, — отказ;
    неверное имя `owner_role` — отказ. Затем, до удаления: роль `owner_role` должна существовать; схема
    источника (уже очищенная `clean_schema_dump`) не должна опираться на Supabase (`find_unsupported`) и
    содержать управление транзакцией. Удаление и создание схемы — одна транзакция.
    Если сбой случился после удаления, ошибка прямо говорит, что схема цели удалена и восстановлена не
    полностью: цель по определению не боевая, автоматического отката нет — повторите pull.

    Восстанавливаются таблицы, данные, позиции последовательностей, индексы, ограничения, триггеры, функции
    и представления; не переносятся защита строк (RLS), политики и права для других ролей. Объекты
    принадлежат `owner_role` (если задана) или роли, которой работают инструменты. После восстановления
    число строк каждой таблицы цели сверяется с числом строк в источнике, посчитанным в том же снимке, с
    которого снят дамп (`pg_export_snapshot` + `pg_dump --snapshot`): запись в источник во время копирования
    не мешает и не маскирует потерю. Снимку нужна сессия: через пулер в режиме transaction pull отказывает
    до очистки цели. До очистки же проверяется, что psql понимает `\\restrict` (17.6+ и патчи веток).
    `target_dsn` — для asyncpg (очистка схемы); `tools_target_dsn` — как цель видят pg_restore и psql
    (на сервере — изнутри контейнера), None — `target_dsn`. DSN не попадают ни в аргументы, ни в сообщения.
    """
    live_marker = Path(live_marker)
    _check_pull_targets(source_dsn, target_dsn, tools_target_dsn, live_marker, owner_role)
    source_env = pg_env(source_dsn)
    target_env = tools_env(target_dsn, tools_target_dsn)
    database = target_env.get("PGDATABASE")
    if not database:
        raise TransferError("В target_dsn не указана база")
    if owner_role is not None:
        try:
            await _check_role_exists(pg_exec, target_env, owner_role)
        except BackupError as e:
            raise TransferError(f"{e}. Цель не тронута.") from None

    work = _make_workdir()
    try:
        await _probe_psql(pg_exec, target_env, work)
        dump = work / "source.dump"
        expected = await _dump_source(source_dsn, source_env, pg_exec, dump)
        sections = {}
        try:
            for section in ("pre-data", "post-data"):
                out = work / f"{section}.sql"
                argv = ["pg_restore", f"--section={section}", "--no-owner", "--no-privileges", "-f", "-"]
                await run_pg(pg_exec, argv, env={}, stdin=dump, stdout=out)
                text = await asyncio.to_thread(out.read_text, encoding="utf-8")
                sections[section] = clean_schema_dump(text)
        except (BackupError, OSError, UnicodeError) as e:
            raise TransferError(f"Не удалось разобрать дамп источника: {_reason(e)}\nЦель не тронута.") from None
        pre, post = sections["pre-data"], sections["post-data"]
        schema = pre.rstrip() + "\n\n" + post.lstrip()
        unsupported = find_unsupported(schema)
        if unsupported:
            raise TransferError(
                "Схема источника опирается на Supabase — перенесите это в схему приложения вручную, цель не тронута:\n"
                + _problems(unsupported)
            )
        keyword = find_transaction_control(schema)
        if keyword:
            raise TransferError(f"В схеме источника есть {keyword.upper()} на верхнем уровне. Цель не тронута.")
        if schema_out is not None:
            try:
                await asyncio.to_thread(Path(schema_out).write_text, schema, encoding="utf-8")
            except OSError as e:
                raise TransferError(f"Не удалось записать schema_out: {_reason(e)}. Цель не тронута.") from None

        await _recreate_public(target_dsn, owner_role)
        try:
            await _psql_file(pg_exec, target_env, work / "pre.apply.sql", pre, owner_role)
            await run_pg(
                pg_exec,
                [
                    "pg_restore",
                    "--section=data",
                    "--no-owner",
                    "--no-privileges",
                    "--exit-on-error",
                    "--single-transaction",
                    *([f"--role={owner_role}"] if owner_role else []),
                    "-d",
                    database,
                ],
                env=target_env,
                stdin=dump,
            )
            await _psql_file(pg_exec, target_env, work / "post.apply.sql", post, owner_role)
            counts = await _count_via_psql(pg_exec, target_env)
        except (BackupError, OSError, UnicodeError) as e:
            raise TransferError(
                f"pull прерван: схема public цели удалена и восстановлена не полностью.\n{_reason(e)}"
            ) from None
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)
    if counts != expected:
        diff = [
            f"{t}: в снимке источника {expected.get(t, 'нет')}, в цели {counts.get(t, 'нет')}"
            for t in sorted(set(expected) | set(counts))
            if expected.get(t) != counts.get(t)
        ]
        raise TransferError(
            "Число строк в цели не совпало со снимком источника, с которого снят дамп — "
            "цель восстановлена не полностью:\n" + _problems(diff)
        )
    return counts


async def _recreate_public(target_dsn: str, owner_role: str | None) -> None:
    """`drop schema public cascade; create schema public` одной транзакцией: при ошибке цель не меняется."""
    create = "create schema public" + (f' authorization "{owner_role}"' if owner_role else "")
    try:
        conn = await asyncpg.connect(target_dsn)
        try:
            async with conn.transaction():
                await conn.execute("drop schema if exists public cascade")
                await conn.execute(create)
        finally:
            await conn.close()
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
        raise TransferError(f"Не удалось пересоздать схему public цели (изменения откатились): {e}") from None


def _check_key(bucket: str, key: str) -> None:
    try:
        _check_path(key)
    except StorageError as e:
        raise TransferError(
            f"Бакет {bucket}: ключ {key!r} duckbase не примет ({e.message}); ничего не изменено"
        ) from None


def _local_md5(storage: Storage, bucket: str, key: str) -> str:
    return _md5(storage.from_(bucket).regular_file(key))


async def _same_file(storage: Storage, bucket: str, key: str, meta: _Remote, local: dict[str, int]) -> bool:
    """Локальный файл совпадает с файлом Supabase: размер, и md5, когда eTag — обычный md5.

    eTag не md5 (многочастная загрузка) — содержимое не сравнить, файл считается другим.
    """
    if local.get(key) != meta.size or meta.md5 is None:
        return False
    return await asyncio.to_thread(_local_md5, storage, bucket, key) == meta.md5


async def copy_storage(
    sb: Any, storage: Storage, *, mirror: bool = False, allow_empty: Collection[str] = ()
) -> dict[str, int]:
    """Копирует файлы всех бакетов Supabase в `storage`; возвращает число файлов по бакетам.

    Нужен клиент Supabase с ключом service_role: с ключом anon список бакетов приходит пустым.
    Бакет создаётся с той же публичностью (папка `public/` или `private/`). Файл скачивается, если его нет
    локально, размер другой, md5 не совпал с eTag или eTag не md5 (многочастная загрузка — тогда при каждом
    запуске). После — сверка: каждый файл Supabase есть локально с тем же размером и, где eTag — md5, с тем же md5.
    УНИЧТОЖАЕТ (только при `mirror=True`): локальные файлы, которых нет в Supabase (для финальной копии).
    Защиты: пустой список бакетов — отказ (ключ anon), если в `allow_empty` нет `"*"`; имена в
    `allow_empty`, которых нет среди бакетов Supabase, — отказ (опечатка не должна молча ничего не разрешить);
    все ключи проверяются до любых изменений (ключ, который duckbase не примет, — отказ);
    бакет, который Supabase показал пустым при непустом локальном, не очищается (ответ API с ошибкой
    не должен стереть бакет), если его имя не названо в `allow_empty`; удаления — только после всех
    скачиваний и сверки. Без `mirror` лишние локальные файлы не трогаются и ошибкой не считаются.
    Supabase только читается.
    """
    allow_empty = set(allow_empty)
    local_kinds = {b.name: b.public for b in await asyncio.to_thread(storage.list_buckets)}
    listed = list(await sb.storage.list_buckets())
    if not listed and "*" not in allow_empty:
        raise TransferError(
            "Supabase вернул пустой список бакетов: так бывает с ключом anon — нужен ключ service_role. "
            'Если бакетов действительно нет, передайте allow_empty=["*"].'
        )
    names = {_field(item, "name") for item in listed}
    unknown = sorted(allow_empty - names - {"*"})
    if unknown:
        raise TransferError(f"allow_empty: таких бакетов в Supabase нет: {', '.join(unknown)}; ничего не изменено")
    plan: list[tuple[str, bool, dict[str, _Remote]]] = []
    for item in listed:
        name, public = _field(item, "name"), bool(_field(item, "public"))
        if not isinstance(name, str) or not re.fullmatch(BUCKET_RE, name):
            raise TransferError(f"Бакет {name!r}: имя duckbase не примет; ничего не изменено")
        if name in local_kinds and local_kinds[name] != public:
            raise TransferError(f"Бакет {name}: локально он другой публичности; ничего не изменено")
        remote = await _remote_files(sb, name)
        for key in remote:
            _check_key(name, key)
        if mirror and not remote and name not in allow_empty and await asyncio.to_thread(_local_files, storage, name):
            raise TransferError(
                f"Бакет {name}: Supabase показал его пустым, а локально есть файлы — mirror их не удалит. "
                "Если бакет действительно пуст, передайте его имя в allow_empty."
            )
        plan.append((name, public, remote))

    for name, public, remote in plan:
        try:
            await asyncio.to_thread(storage.create_bucket, name, public=public)
            local = await asyncio.to_thread(_local_files, storage, name)
            bucket = storage.from_(name)
            for key, meta in remote.items():
                if not await _same_file(storage, name, key, meta, local):
                    data = await sb.storage.from_(name).download(key)
                    await bucket.upload(key, data, {"upsert": "true"})
        except StorageError as e:
            raise TransferError(f"Бакет {name}: {e.message}") from None

    problems: list[str] = []
    for name, _public, remote in plan:
        local = await asyncio.to_thread(_local_files, storage, name)
        for key, meta in remote.items():
            if local.get(key) != meta.size:
                problems.append(f"{name}/{key}: в Supabase {meta.size} байт, локально {local.get(key, 'нет файла')}")
            elif meta.md5 is not None and await asyncio.to_thread(_local_md5, storage, name, key) != meta.md5:
                problems.append(f"{name}/{key}: md5 не совпал с eTag Supabase")
    if problems:
        raise TransferError("Файлы не совпали с Supabase (ничего не удалено):\n" + _problems(problems))

    if mirror:
        for name, _public, remote in plan:
            local = await asyncio.to_thread(_local_files, storage, name)
            extra = sorted(set(local) - set(remote))
            try:
                for i in range(0, len(extra), _REMOVE_BATCH):
                    await storage.from_(name).remove(extra[i : i + _REMOVE_BATCH])
            except StorageError as e:
                raise TransferError(f"Бакет {name}: не удалось удалить лишний файл ({e.message})") from None
            left = await asyncio.to_thread(_local_files, storage, name)
            if set(left) != set(remote):
                raise TransferError(f"Бакет {name}: после зеркалирования файлы не совпали с Supabase")
    return {name: len(remote) for name, _public, remote in plan}


async def parity(sb: Any, db: Client, tables: dict[str, str] | None = None) -> list[str]:
    """Сверяет таблицы Supabase и duckbase значение в значение; список расхождений, пустой — совпало.

    Ничего не меняет. `tables`: имя → колонка сортировки (используется для порядка страниц, ключ строки —
    всегда первичный ключ из каталога); None — все таблицы каталога. Обе стороны читаются целиком
    постранично по 1000 и сравниваются по первичному ключу, а не по позиции (сервера могут по-разному
    сортировать текст). Таблица без первичного ключа — `TransferError`; `duckbase_migrations` не сверяется.
    Сообщения: `таблица · ключ · колонка: supabase=<repr> duckbase=<repr>`, `таблица · ключ: только в …`,
    `таблица: таблица только в …`, `таблица · колонка X: только в …`.
    Ограничение: без `tables` список берётся из каталога duckbase, поэтому таблица, которая есть только в
    Supabase, не видна (API Supabase не перечисляет таблицы) — назовите её в `tables`, чтобы она попала в отчёт.
    Нужен клиент Supabase с ключом service_role: с ключом anon защита строк (RLS) прячет строки, и сверка
    показала бы ложные «только в duckbase».
    """
    base, catalog = await _catalog(db)
    names = list(base) if tables is None else [t for t in tables if t != _MIGRATIONS]
    _require_pk(catalog, [t for t in names if t in base])
    diffs: list[str] = []
    for table in names:
        if table not in base:
            try:
                await sb.table(table).select("*").range(0, 0).execute()
            except Exception as e:
                if _is_missing_table(e):
                    raise TransferError(f"Таблицы {table} нет ни в duckbase, ни в Supabase") from None
                raise
            diffs.append(f"{table}: таблица только в supabase")
            continue
        meta = catalog.table(table)
        pk = meta.primary_key
        order = list(pk)
        if tables is not None:
            sort_by = tables[table]
            if sort_by not in meta.columns:
                raise TransferError(f"{table}: колонки сортировки {sort_by} нет в duckbase")
            # ключ — дополнительная сортировка: по неуникальной колонке страницы вышли бы неустойчивыми
            order = [sort_by, *[c for c in pk if c != sort_by]]
        try:
            sb_rows = await _read_all(sb.table, table, order)
        except Exception as e:
            if _is_missing_table(e):
                diffs.append(f"{table}: таблица только в duckbase")
                continue
            raise
        db_rows = await _read_all(db.table, table, order)
        diffs += _compare_table(table, pk, list(meta.columns), sb_rows, db_rows)
    return diffs


def _compare_table(
    table: str, pk: tuple[str, ...], db_cols: list[str], sb_rows: list[dict], db_rows: list[dict]
) -> list[str]:
    diffs: list[str] = []
    sb_map = _keyed(sb_rows, pk, table, "supabase", diffs)
    db_map = _keyed(db_rows, pk, table, "duckbase", diffs)
    columns = list(db_cols)
    if sb_rows:
        sb_cols: dict[str, None] = {}
        for row in sb_rows:
            sb_cols.update(dict.fromkeys(row))
        diffs += [f"{table} · колонка {c}: только в supabase" for c in sb_cols if c not in db_cols]
        diffs += [f"{table} · колонка {c}: только в duckbase" for c in db_cols if c not in sb_cols]
        columns = [c for c in db_cols if c in sb_cols]
    for k, row in db_map.items():
        other = sb_map.get(k)
        if other is None:
            diffs.append(f"{table} · {_show_key(row, pk)}: только в duckbase")
            continue
        for col in columns:
            a, b = other.get(col), row.get(col)
            if not _same(a, b):
                diffs.append(f"{table} · {_show_key(row, pk)} · {col}: supabase={_short(a)} duckbase={_short(b)}")
    diffs += [f"{table} · {_show_key(row, pk)}: только в supabase" for k, row in sb_map.items() if k not in db_map]
    return diffs


def _like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _columns(db: Client) -> list[tuple[str, str, list[tuple[str, str | None]]]]:
    """(таблица, имя со схемой в кавычках, [(колонка, тип для замены или None)]) всех таблиц, кроме учёта миграций.

    Тип для замены есть у колонок text, varchar, json, jsonb и их массивов; у генерируемых колонок его нет
    (их значение база пересчитывает сама, а UPDATE такой колонки — ошибка).
    """
    base, catalog = await _catalog(db)
    out = []
    for table in base:
        meta = catalog.table(table)
        cols: list[tuple[str, str | None]] = []
        for col in meta.columns:
            typ = meta.cast_type(col)
            rewritable = typ.removesuffix("[]") in _TEXTUAL and col not in meta.generated
            cols.append((col, typ if rewritable else None))
        out.append((table, f"{_ident(meta.schema)}.{_ident(table)}", cols))
    return out


async def rewrite_urls(db: Client, old_base: str, new_base: str, *, dry_run: bool = False) -> dict[str, int]:
    """Заменяет `old_base` на `new_base` во всех колонках text, varchar, json, jsonb и их массивах.

    Возвращает `"таблица.колонка"` → число изменённых строк (только ненулевые). ИЗМЕНЯЕТ данные во всех
    таблицах, кроме `duckbase_migrations`. Защиты: пустые адреса; адреса с кавычками, `,`, `{`, `}`, `\\`,
    пробелами и управляющими символами (в массивах это разметка); `new_base`, в котором есть `old_base`
    (замена не сошлась бы), — отказ до изменений. Всё — замены и итоговая проверка — одна транзакция:
    ошибка или остаток откатывают всё. Итоговая проверка смотрит ВСЕ колонки (приведённые к тексту), а не
    только заменяемые: `old_base` в колонке другого типа (`citext`, `char(n)`, `xml` …), в генерируемой
    колонке, которая не пересчиталась сама, или в JSON-экранированном виде (`https:\\/\\/…`) — ошибка с
    именами колонок. Генерируемые колонки не обновляются (их пересчитывает база). Значение, которое после
    замены не помещается в колонку (varchar(n)), — ошибка, а не обрезка. `dry_run` только считает и
    проверяет колонки, которые замена не трогает, ничего не записывая.
    """
    _check_bases(old_base, new_base)
    tables = await _columns(db)
    pattern = "%" + _like(old_base) + "%"
    escaped_pattern = "%" + _like(old_base.replace("/", "\\/")) + "%"
    result: dict[str, int] = {}
    async with db.sql.transaction() as tx:
        for table, qualified, cols in tables:
            for col, typ in cols:
                if typ is None:
                    continue
                c = _ident(col)
                where = f"{c}::text LIKE $1"
                try:
                    if dry_run:
                        n = await tx.fetchval(f"select count(*) from {qualified} where {where}", pattern)
                    else:
                        status = await tx.execute(
                            f"update {qualified} set {c} = replace({c}::text, $2, $3)::{typ} where {where}",
                            pattern,
                            old_base,
                            new_base,
                        )
                        n = int(status.split()[-1])
                except asyncpg.PostgresError as e:
                    raise TransferError(f"{table}.{col}: замена не удалась, ничего не изменено ({e})") from None
                if n:
                    result[f"{table}.{col}"] = n
        left, untouched, json_escaped = [], [], []
        for table, qualified, cols in tables:
            if not cols:
                continue
            checks = ", ".join(
                f'count(*) filter (where {_ident(col)}::text LIKE ${n}) as "c{2 * i + n - 1}"'
                for i, (col, _) in enumerate(cols)
                for n in (1, 2)
            )
            row = await tx.fetchrow(f"select {checks} from {qualified}", pattern, escaped_pattern)
            for i, (col, typ) in enumerate(cols):
                plain, esc = row[f"c{2 * i}"], row[f"c{2 * i + 1}"]
                name = f"{table}.{col}"
                if esc and "/" in old_base:  # без «/» экранированный вид совпадает с обычным
                    json_escaped.append(name)
                if not plain:
                    continue
                if typ is not None:
                    if not dry_run:
                        left.append(name)
                elif not (dry_run and col in _generated(db, table)):
                    untouched.append(name)
        if json_escaped:
            raise TransferError(
                "Старый адрес записан в JSON-экранированном виде (https:\\/\\/…) — замените вручную, "
                "ничего не изменено: " + ", ".join(json_escaped)
            )
        if untouched:
            raise TransferError(
                "Старый адрес есть в колонках, которые замена не трогает (другой тип или генерируемая колонка, "
                "не пересчитавшаяся сама) — исправьте вручную, ничего не изменено: " + ", ".join(untouched)
            )
        if left:
            raise TransferError("После замены старый адрес остался, ничего не изменено: " + ", ".join(left))
    return result


def _generated(db: Client, table: str) -> frozenset[str]:
    return db._catalog.table(table).generated
