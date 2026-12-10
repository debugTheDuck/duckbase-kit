"""Бэкап: ежедневная копия базы и файлов, проверка восстановлением, ротация.

Раскладка: `<backup_dir>/daily/YYYY-MM-DD/{db.dump, files/…, manifest.json}` и такая же `weekly/`.
Дамп и счётчики строк берутся из одного снимка (`pg_export_snapshot`), поэтому сверка в `verify` точная.
На уровне импорта — только стандартная библиотека и asyncpg: шифрование и Telegram подключаются лениво.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import asyncpg

from duckbase.config import DEFAULT_TZ, REQUIRED_KEYS, read_env, zone
from duckbase.errors import BackupError
from duckbase.pgtools import pg_env, run_pg, tools_env

__all__ = [
    "BackupConfig",
    "BackupError",
    "daily",
    "load_config",
    "pg_env",
    "rotate",
    "run_pg",
    "snapshot_files",
    "verify",
]

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# рабочие папки самого модуля: `.YYYY-MM-DD.partial` (строится) и `.YYYY-MM-DD.old` (заменяемая копия)
_WORK_RE = re.compile(r"\.(\d{4}-\d{2}-\d{2})\.(partial|old)")
_CHUNK = 1024 * 1024


@dataclass
class BackupConfig:
    project: str
    dsn: str
    storage_dir: Path
    backup_dir: Path
    # префикс команды: ["docker", "exec", "-i", "duckbase-postgres"] на сервере, [] в тестах
    pg_exec: list[str]
    # DSN суперпользователя, каким его видят pg_dump/pg_restore/createdb/dropdb изнутри контейнера;
    # None — инструменты ходят по dsn
    tools_dsn: str | None = None
    age_recipient: str | None = None
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    alert_chat_ids: list[str] = field(default_factory=list)
    keep_daily: int = 7
    keep_weekly: int = 4
    part_size: int = 45 * 1024 * 1024
    # пояс суток копий (DUCKBASE_TZ): дата папки копии и воскресная недельная копия
    timezone: str = DEFAULT_TZ


# ---------- конфигурация ----------


def load_config(path: Path) -> BackupConfig:
    """Читает файл проекта (реестр ключей — `duckbase.config`). Неизвестный ключ DUCKBASE_* или нехватка обязательного — ошибка.

    В сообщениях об ошибках значений нет: там могут быть токены.
    """
    values = read_env(path)
    for key in REQUIRED_KEYS:
        if not values.get(key):
            raise BackupError(f"Конфиг: не задан обязательный ключ {key}")
    try:
        pg_exec = shlex.split(values.get("DUCKBASE_PG_EXEC", ""))
    except ValueError:
        raise BackupError("Конфиг: DUCKBASE_PG_EXEC не разобрать (незакрытая кавычка)") from None
    chats = [c.strip() for c in values.get("DUCKBASE_ALERT_CHATS", "").split(",") if c.strip()]
    tz = values.get("DUCKBASE_TZ") or DEFAULT_TZ
    try:
        zone(tz)
    except BackupError as e:
        raise BackupError(f"Конфиг: DUCKBASE_TZ — {e}") from None
    return BackupConfig(
        project=values["DUCKBASE_PROJECT"],
        dsn=values["DUCKBASE_DSN"],
        storage_dir=Path(values["DUCKBASE_STORAGE_DIR"]),
        backup_dir=Path(values["DUCKBASE_BACKUP_DIR"]),
        pg_exec=pg_exec,
        tools_dsn=values.get("DUCKBASE_PG_TOOLS_DSN") or None,
        age_recipient=values.get("DUCKBASE_AGE_RECIPIENT") or None,
        telegram_token=values.get("DUCKBASE_TG_TOKEN") or None,
        telegram_chat_id=values.get("DUCKBASE_TG_CHAT") or None,
        alert_chat_ids=chats,
        timezone=tz,
    )


def _check_config(cfg: BackupConfig) -> None:
    """Опасные настройки отвергаются до того, как что-то создано или удалено."""
    if not cfg.backup_dir.is_absolute():
        raise BackupError("backup_dir должен быть абсолютным путём")
    if not cfg.storage_dir.is_dir():
        raise BackupError("storage_dir не существует или не папка")
    b, s = cfg.backup_dir.resolve(), cfg.storage_dir.resolve()
    if b == s:
        raise BackupError("backup_dir и storage_dir совпадают")
    if b.is_relative_to(s):
        raise BackupError("backup_dir внутри storage_dir: копия попала бы в собственный источник")
    if s.is_relative_to(b):
        raise BackupError("storage_dir внутри backup_dir: ротация могла бы удалить файлы хранилища")
    if cfg.keep_daily < 1 or cfg.keep_weekly < 1:
        raise BackupError("keep_daily и keep_weekly должны быть не меньше 1")


# ---------- время ----------


def _now() -> datetime:
    return datetime.now(UTC)


def _today(tz: str = DEFAULT_TZ) -> date:
    """Сегодняшняя дата в поясе проекта (`DUCKBASE_TZ`), а не по часам машины."""
    return _now().astimezone(zone(tz)).date()


# ---------- запуск инструментов Postgres (сама сантехника — в duckbase.pgtools) ----------


def _tools_env(cfg: BackupConfig, database: str | None = None) -> dict[str, str]:
    return tools_env(cfg.dsn, cfg.tools_dsn, database)


async def _run_dump(cfg: BackupConfig, snapshot_id: str, out: Path) -> None:
    await run_pg(cfg.pg_exec, ["pg_dump", "-Fc", f"--snapshot={snapshot_id}"], env=_tools_env(cfg), stdout=out)


# ---------- файловые помощники (блокирующие: вызывать через asyncio.to_thread) ----------


def _mkdir_private(path: Path, *, parents: bool = False) -> None:
    """Папка с правами 0o700 независимо от umask: создаётся или, если есть, подтягивается до 0o700."""
    if not path.is_dir():
        path.mkdir(mode=0o700, parents=parents)
    path.chmod(0o700)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _rmtree(path: Path) -> None:
    """Удаляет настоящую папку. Символическую ссылку не трогает и по ней не идёт."""
    if path.is_symlink() or not path.is_dir():
        return
    shutil.rmtree(path)


def _copies(parent: Path) -> list[Path]:
    """Готовые копии: настоящие папки с именем-датой, по возрастанию даты. Всё остальное — не копия."""
    if not parent.is_dir():
        return []
    found = [Path(e.path) for e in os.scandir(parent) if _DATE_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
    return sorted(found, key=lambda p: p.name)


def list_copies(parent: Path) -> list[Path]:
    """Готовые копии в папке `daily/` или `weekly/` — то же правило, по которому их ищет сам бэкап (для студии)."""
    return _copies(parent)


def _cleanup_work_dirs(parent: Path) -> None:
    """Остатки прошлого сбоя. `.old` без готовой копии под итоговым именем — это сама копия: вернуть."""
    if not parent.is_dir():
        return
    for e in list(os.scandir(parent)):
        m = _WORK_RE.fullmatch(e.name)
        if not m or not e.is_dir(follow_symlinks=False):
            continue
        final = parent / m.group(1)
        if m.group(2) == "old" and not os.path.lexists(final):
            os.rename(e.path, final)
        else:
            _rmtree(Path(e.path))


def _swap(partial: Path, final: Path) -> None:
    """Ставит `partial` под итоговое имя. В любой момент на месте старая или новая полная копия."""
    if not os.path.lexists(final):
        os.rename(partial, final)
        return
    if final.is_symlink() or not final.is_dir():
        raise BackupError(f"{final.name} в {final.parent.name}/ занято не папкой")
    old = final.with_name(f".{final.name}.old")
    os.rename(final, old)
    try:
        os.rename(partial, final)
    except BaseException:
        os.rename(old, final)
        raise
    _rmtree(old)


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:  # другая файловая система или нет жёстких ссылок
        shutil.copy2(src, dst)


def _link_tree(src: Path, dst: Path) -> None:
    """Дерево жёстких ссылок на `src` (для недельной копии)."""
    _mkdir_private(dst)
    for e in list(os.scandir(src)):
        if e.is_symlink():
            continue
        if e.is_dir(follow_symlinks=False):
            _link_tree(Path(e.path), dst / e.name)
        elif e.is_file(follow_symlinks=False):
            _link_or_copy(Path(e.path), dst / e.name)


def snapshot_files(src: Path, dst: Path, prev: Path | None) -> tuple[int, int]:
    """Копирует файлы хранилища в `dst`: (файлов, байт).

    Только обычные файлы; ссылки и временные `.*.tmp` пропускаются; пустые папки сохраняются.
    Файл с тем же размером и `st_mtime_ns`, что в `prev/files`, берётся жёсткой ссылкой оттуда
    (файл самого хранилища никогда не линкуется); иначе копия с сохранением времени.
    """
    _mkdir_private(dst, parents=True)
    return _snapshot_dir(Path(src), Path(dst), Path(prev) / "files" if prev else None)


def _snapshot_dir(src: Path, dst: Path, prev: Path | None) -> tuple[int, int]:
    files = size = 0
    for e in sorted(os.scandir(src), key=lambda x: x.name):
        if e.is_symlink():
            continue
        target = dst / e.name
        if e.is_dir(follow_symlinks=False):
            _mkdir_private(target)
            f, s = _snapshot_dir(Path(e.path), target, prev / e.name if prev else None)
            files, size = files + f, size + s
        elif e.is_file(follow_symlinks=False):
            if e.name.startswith(".") and e.name.endswith(".tmp"):
                continue
            try:
                st = e.stat(follow_symlinks=False)
                if not _link_unchanged(prev / e.name if prev else None, st, target):
                    shutil.copy2(e.path, target, follow_symlinks=False)
            except FileNotFoundError:  # файл удалили между чтением списка и копированием
                continue
            files += 1
            size += target.stat().st_size
    return files, size


def _link_unchanged(prev_file: Path | None, st: os.stat_result, target: Path) -> bool:
    if prev_file is None:
        return False
    try:
        pst = os.lstat(prev_file)
    except OSError:
        return False
    if not stat.S_ISREG(pst.st_mode) or pst.st_size != st.st_size or pst.st_mtime_ns != st.st_mtime_ns:
        return False
    try:
        os.link(prev_file, target)
    except OSError:
        return False
    return True


def _hash_tree(root: Path) -> dict[str, dict[str, int | str]]:
    """size и sha256 каждого файла уже готовой копии (а не источника)."""
    out: dict[str, dict[str, int | str]] = {}
    for dirpath, _dirs, names in os.walk(root, followlinks=False):
        for name in sorted(names):
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            out[p.relative_to(root).as_posix()] = {"size": p.stat().st_size, "sha256": _sha256_file(p)}
    return dict(sorted(out.items()))


def _make_weekly(daily_copy: Path, partial: Path, final: Path) -> None:
    _rmtree(partial)
    _link_tree(daily_copy, partial)
    _swap(partial, final)


def _check_kept(parent: Path, name: str, keep: int) -> None:
    names = [p.name for p in _copies(parent)]
    if name not in names[-keep:]:
        raise BackupError(
            f"Дата {name} старше {keep} последних копий в {parent.name}/: ротация не выполнена, копия оставлена"
        )


def _latest_copy(daily_dir: Path) -> Path | None:
    done = [p for p in _copies(daily_dir) if (p / "manifest.json").is_file()]
    return done[-1] if done else None


# ---------- ротация ----------


def rotate(backup_dir: Path, *, keep_daily: int, keep_weekly: int) -> list[Path]:
    """Оставляет последние N копий (по имени-дате) в `daily/` и `weekly/`. Возвращает удалённые папки.

    Трогает только папки с именем YYYY-MM-DD; чужие файлы, папки и ссылки не считаются и не удаляются.
    """
    if keep_daily < 1 or keep_weekly < 1:
        raise BackupError("keep_daily и keep_weekly должны быть не меньше 1")
    removed: list[Path] = []
    for sub, keep in (("daily", keep_daily), ("weekly", keep_weekly)):
        copies = _copies(Path(backup_dir) / sub)
        for old in copies[: max(0, len(copies) - keep)]:
            _rmtree(old)
            removed.append(old)
    return removed


# ---------- ежедневная копия ----------


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _count_tables(conn: asyncpg.Connection) -> dict[str, int]:
    """Строки каждой обычной таблицы схемы public (включая duckbase_migrations)."""
    rows = await conn.fetch(
        "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = 'public' and c.relkind = 'r' order by c.relname"
    )
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["relname"]] = await conn.fetchval(f"select count(*) from public.{_quote_ident(r['relname'])}")
    return counts


def _acquire_lock(backup_dir: Path, name: str = ".lock") -> int:
    import fcntl  # только POSIX; импорт здесь, чтобы `import duckbase` работал и на Windows

    fd = os.open(backup_dir / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise BackupError("Бэкап уже выполняется (занят .lock в backup_dir)") from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _prepare_dirs(cfg: BackupConfig) -> tuple[Path, Path]:
    """`backup_dir`, `daily/` и `weekly/` с правами 0o700; возвращает последние две."""
    _mkdir_private(cfg.backup_dir, parents=True)
    daily_dir, weekly_dir = cfg.backup_dir / "daily", cfg.backup_dir / "weekly"
    _mkdir_private(daily_dir)
    _mkdir_private(weekly_dir)
    return daily_dir, weekly_dir


async def daily(cfg: BackupConfig, *, today: date | None = None) -> Path:
    """Делает ежедневную копию (и недельную по воскресеньям), затем ротацию. Возвращает папку копии."""
    _check_config(cfg)
    if today is None:
        today = _today(cfg.timezone)
    daily_dir, weekly_dir = _prepare_dirs(cfg)
    lock_fd = _acquire_lock(cfg.backup_dir)  # до первого await: второй запуск отказывает сразу
    try:
        return await _daily_locked(cfg, today, daily_dir, weekly_dir)
    finally:
        os.close(lock_fd)


async def _daily_locked(cfg: BackupConfig, today: date, daily_dir: Path, weekly_dir: Path) -> Path:
    day = today.isoformat()
    partial = daily_dir / f".{day}.partial"
    weekly_partial = weekly_dir / f".{day}.partial"
    try:
        await asyncio.to_thread(_cleanup_work_dirs, daily_dir)
        await asyncio.to_thread(_cleanup_work_dirs, weekly_dir)
        prev = await asyncio.to_thread(_latest_copy, daily_dir)
        _mkdir_private(partial)

        # Транзакция, экспортировавшая снимок, живёт, пока pg_dump не закончит: дамп и счётчики — один срез.
        conn = await asyncpg.connect(cfg.dsn)
        dump_error: BackupError | None = None
        try:
            async with conn.transaction(isolation="repeatable_read"):
                snapshot_id = await conn.fetchval("select pg_export_snapshot()")
                counts = await _count_tables(conn)
                try:
                    await _run_dump(cfg, snapshot_id, partial / "db.dump")
                except BackupError as e:
                    dump_error = e
                    raise
        except Exception:
            # соединение умерло вместе с pg_dump: откат транзакции падает своей ошибкой — в тревогу идёт ошибка pg_dump
            if dump_error is not None:
                raise dump_error from None
            raise
        finally:
            if dump_error is None:
                await conn.close()
            else:
                with suppress(Exception):
                    await conn.close()

        await asyncio.to_thread(snapshot_files, cfg.storage_dir, partial / "files", prev)
        files = await asyncio.to_thread(_hash_tree, partial / "files")
        manifest = {
            "project": cfg.project,
            "created_at": _now().astimezone(UTC).isoformat(timespec="seconds"),
            "counts": counts,
            "files": files,
            "db_dump_sha256": await asyncio.to_thread(_sha256_file, partial / "db.dump"),
        }
        data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        await asyncio.to_thread(_write_private, partial / "manifest.json", data)

        final = daily_dir / day
        await asyncio.to_thread(_swap, partial, final)
        if today.weekday() == 6:
            await asyncio.to_thread(_make_weekly, final, weekly_partial, weekly_dir / day)
        # копия, созданная в этом запуске, обязана остаться среди сохраняемых, иначе ротация её удалила бы
        await asyncio.to_thread(_check_kept, daily_dir, day, cfg.keep_daily)
        if today.weekday() == 6:
            await asyncio.to_thread(_check_kept, weekly_dir, day, cfg.keep_weekly)
        # ротация — только после успеха всего остального
        await asyncio.to_thread(rotate, cfg.backup_dir, keep_daily=cfg.keep_daily, keep_weekly=cfg.keep_weekly)
    except BaseException:
        for leftover in (partial, weekly_partial):
            with suppress(OSError):
                _rmtree(leftover)
        raise
    return final


# ---------- проверка восстановлением ----------


_COUNT_SQL = (
    "select encode(convert_to(c.relname, 'UTF8'), 'hex') || ' ' || "
    "(xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', n.nspname, c.relname), "
    "false, true, '')))[1]::text "
    "from pg_class c join pg_namespace n on n.oid = c.relnamespace "
    "where n.nspname = 'public' and c.relkind = 'r' order by c.relname"
)


def _verify_marker(backup_dir: Path) -> str:
    """Метка проекта в имени временной базы: кластер может делить несколько проектов, а `.lock` — у каждого свой."""
    return hashlib.sha256(str(Path(backup_dir).resolve()).encode("utf-8")).hexdigest()[:6]


async def _psql_lines(pg_exec: list[str], env: dict[str, str], sql: str) -> list[str]:
    """Один запрос через psql по тому же пути, что и восстановление (роль, docker exec); строки вывода."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out"
        await run_pg(pg_exec, ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-c", sql], env=env, stdout=out)
        try:
            return out.read_text(encoding="utf-8").splitlines()
        except (OSError, ValueError):
            raise BackupError("psql: не удалось прочитать вывод") from None


async def _count_via_psql(pg_exec: list[str], env: dict[str, str]) -> dict[str, int]:
    """Строки таблиц public базы из `env` — инструментами, а не ролью приложения (имена закодированы в hex)."""
    counts: dict[str, int] = {}
    for line in await _psql_lines(pg_exec, env, _COUNT_SQL):
        hex_name, _, number = line.partition(" ")
        try:
            counts[bytes.fromhex(hex_name).decode("utf-8")] = int(number)
        except ValueError:
            raise BackupError("psql: вывод подсчёта строк не разобрать") from None
    return counts


async def _count_restored(cfg: BackupConfig, name: str) -> dict[str, int]:
    """Строки таблиц public временной базы — ролью, которая её восстановила."""
    return await _count_via_psql(cfg.pg_exec, _tools_env(cfg, name))


async def _drop_stale_verify_dbs(cfg: BackupConfig, maintenance: dict[str, str], marker: str) -> None:
    """Базы `duckbase_verify_<marker>_<8 hex>` от убитого прошлого запуска этого проекта (держим его .lock).

    Базы с чужой меткой — другого проекта на том же кластере — не трогаются.
    """
    sql = (
        "select encode(convert_to(datname, 'UTF8'), 'hex') from pg_database "
        f"where datname like 'duckbase\\_verify\\_{marker}\\_%'"
    )
    own = re.compile(rf"duckbase_verify_{marker}_[0-9a-f]{{8}}")
    for line in await _psql_lines(cfg.pg_exec, maintenance, sql):
        try:
            stale = bytes.fromhex(line).decode("utf-8")
        except ValueError:
            continue
        if own.fullmatch(stale):
            await run_pg(cfg.pg_exec, ["dropdb", "--if-exists", "--force", stale], env=maintenance)


async def verify(cfg: BackupConfig, snapshot: Path) -> dict[str, int]:
    """Восстанавливает дамп во временную базу и сверяет число строк с manifest.json (на равенство).

    Подсчёт идёт инструментами (psql той же ролью, что восстановила), а не ролью приложения.
    Держит `.lock` бэкапа, поэтому не пересекается с `daily`.
    """
    _check_config(cfg)
    _mkdir_private(cfg.backup_dir, parents=True)
    lock_fd = _acquire_lock(cfg.backup_dir)
    try:
        return await _verify_locked(cfg, Path(snapshot))
    finally:
        os.close(lock_fd)


async def _verify_locked(cfg: BackupConfig, snapshot: Path) -> dict[str, int]:
    try:
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        expected = {str(k): int(v) for k, v in manifest["counts"].items()}
        expected_sha = manifest["db_dump_sha256"]
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        raise BackupError("manifest.json не читается или повреждён") from None
    dump = snapshot / "db.dump"
    try:
        actual_sha = await asyncio.to_thread(_sha256_file, dump)
    except OSError as e:
        raise BackupError(f"db.dump не читается: {e.strerror}") from None
    if actual_sha != expected_sha:
        raise BackupError("sha256 db.dump не совпадает с manifest.json — дамп повреждён")

    marker = _verify_marker(cfg.backup_dir)
    name = f"duckbase_verify_{marker}_{secrets.token_hex(4)}"
    maintenance = _tools_env(cfg)
    drop = ["dropdb", "--if-exists", "--force", name]
    await _drop_stale_verify_dbs(cfg, maintenance, marker)
    try:
        await run_pg(cfg.pg_exec, ["createdb", name], env=maintenance)
        # имя базы — единственное, что идёт аргументом: pg_restore без -d печатает скрипт, а не восстанавливает
        await run_pg(
            cfg.pg_exec,
            ["pg_restore", "--no-owner", "--exit-on-error", "-d", name],
            env=_tools_env(cfg, name),
            stdin=dump,
        )
        restored = await _count_restored(cfg, name)
    except BaseException:
        with suppress(BackupError):
            await run_pg(cfg.pg_exec, drop, env=maintenance)
        raise
    await run_pg(cfg.pg_exec, drop, env=maintenance)

    diff = [
        f"{t}: в манифесте {expected.get(t, 'нет')}, в восстановленной базе {restored.get(t, 'нет')}"
        for t in sorted(set(expected) | set(restored))
        if expected.get(t) != restored.get(t)
    ]
    if diff:
        raise BackupError("Восстановленная база не совпадает с манифестом:\n" + "\n".join(diff))
    return restored
