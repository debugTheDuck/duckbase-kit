"""Команды `duckbase supabase …`: перенос из Supabase и обратно.

Источник — переменные окружения процесса: SUPABASE_DB_URL (прямое подключение к Postgres), SUPABASE_URL, SUPABASE_KEY.
Всё, что стирает или меняет данные, требует явного флага (`--yes`, `--apply`); без него команда ничего не делает.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit

from duckbase import server, supabase_import, supabase_push
from duckbase.cli_common import (
    Project,
    UsageError,
    add_project_args,
    describe_dsn,
    env_value,
    load_project,
    open_client,
    say,
    warn,
)
from duckbase.storage import Storage
from duckbase.supabase_common import TransferError


def register(sub) -> None:
    p = sub.add_parser("supabase", help="перенос из Supabase и обратно")
    cmds = p.add_subparsers(dest="supabase_command", required=True, metavar="КОМАНДА")

    c = cmds.add_parser("pull", help="скопировать схему и данные; УДАЛЯЕТ схему public цели (нужен --yes)")
    add_project_args(c)
    c.add_argument("--yes", action="store_true", help="подтвердить удаление схемы public в базе проекта")
    c.add_argument("--schema-out", type=_path, help="сохранить очищенную схему источника в файл")
    c.add_argument(
        "--owner-role", help="владелец объектов (по умолчанию — пользователь из DUCKBASE_DSN, если задан PG_TOOLS_DSN)"
    )
    c.set_defaults(func=run_pull)

    c = cmds.add_parser(
        "files",
        help="скопировать файлы всех бакетов; --mirror удаляет лишние локальные (нужен --yes); "
        "при метке боевой базы (.live) отказывает",
        description="Копирует файлы всех бакетов Supabase в папку проекта. Пока есть метка боевой базы "
        "(<проект>.live, её ставит go-live), команда отказывает: она перезаписала бы файлы, изменённые в duckbase.",
    )
    add_project_args(c)
    c.add_argument("--mirror", action="store_true", help="удалить локальные файлы, которых нет в Supabase")
    c.add_argument("--yes", action="store_true", help="подтвердить удаление при --mirror")
    c.add_argument(
        "--allow-empty",
        action="append",
        default=[],
        metavar="БАКЕТ",
        help="разрешить опустошить бакет (можно повторять)",
    )
    c.set_defaults(func=run_files)

    c = cmds.add_parser("parity", help="сверить таблицы Supabase и duckbase; код 1 при любом расхождении")
    add_project_args(c)
    c.add_argument("--tables", help='"таблица:колонка_порядка,…"; без флага — все таблицы каталога')
    c.set_defaults(func=run_parity)

    c = cmds.add_parser("rewrite-urls", help="заменить адрес файлов во всех текстовых колонках")
    _add_bases(c)
    _add_dry_or_apply(c)
    c.set_defaults(func=run_rewrite)

    c = cmds.add_parser("push-back", help="вернуть данные и файлы в Supabase (откат); меняет и удаляет там")
    _add_bases(c)
    c.add_argument("--tables", required=True, help='все таблицы по порядку, родители раньше детей: "users,orders,…"')
    c.add_argument(
        "--allow-wipe",
        action="append",
        default=[],
        metavar="ТАБЛИЦА",
        help="разрешить опустошить таблицу в Supabase (имена из --allow-wipe и --allow-empty идут в один список: "
        "таблица и бакет с одним именем разрешаются любым из флагов)",
    )
    c.add_argument(
        "--allow-empty",
        action="append",
        default=[],
        metavar="БАКЕТ",
        help="разрешить опустошить бакет в Supabase (общий список с --allow-wipe, см. там)",
    )
    c.add_argument(
        "--sb-dsn-env",
        metavar="ПЕРЕМЕННАЯ",
        help="переменная с DSN Postgres Supabase для setval (по умолчанию SUPABASE_DB_URL, если задана)",
    )
    _add_dry_or_apply(c)
    c.set_defaults(func=run_push_back)

    c = cmds.add_parser("go-live", help="создать метку боевой базы: после неё pull и files отказывают")
    add_project_args(c)
    c.set_defaults(func=run_go_live)


def _path(text: str):
    from pathlib import Path

    return Path(text)


def _add_bases(c: argparse.ArgumentParser) -> None:
    add_project_args(c)
    c.add_argument("--old-base", required=True, help="старый адрес файлов (Supabase)")
    c.add_argument("--new-base", required=True, help="новый адрес файлов (duckbase)")


def _add_dry_or_apply(c: argparse.ArgumentParser) -> None:
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="только показать, что будет сделано")
    g.add_argument("--apply", action="store_true", help="сделать")


async def _supabase_client():
    """Асинхронный клиент Supabase из SUPABASE_URL и SUPABASE_KEY (нужен ключ service_role)."""
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_KEY")
    missing = [n for n, v in (("SUPABASE_URL", url), ("SUPABASE_KEY", key)) if not v]
    if missing:
        raise UsageError("Не заданы переменные окружения: " + ", ".join(missing))
    try:
        from supabase import acreate_client
    except ImportError:
        raise TransferError('Нужен пакет supabase: pip install "duckbase[supabase]"') from None
    return await acreate_client(url, key)


# ---------- pull ----------


def _dsn_user(dsn: str) -> str | None:
    user = urlsplit(dsn).username
    return unquote(user) if user else None


def run_pull(args: argparse.Namespace) -> int:
    project = load_project(args)
    marker = project.live_marker
    if not args.yes:
        warn(
            f"pull УДАЛИТ схему public в базе проекта {project.name} со всеми данными, "
            "затем зальёт на её место копию из Supabase.\n"
            f"  база: {describe_dsn(project.cfg.dsn)}\n"
            f"  метка боевой базы: {marker} "
            f"({'есть — pull откажет' if os.path.lexists(marker) else 'нет — pull разрешён'})\n"
            "Ничего не сделано. Если база пустая или тестовая, повторите с --yes."
        )
        return 2
    source = env_value("SUPABASE_DB_URL")
    owner = args.owner_role
    if owner is None and project.cfg.tools_dsn:
        owner = _dsn_user(project.cfg.dsn)
    counts = asyncio.run(
        supabase_import.pull(
            source,
            project.cfg.dsn,
            pg_exec=project.cfg.pg_exec,
            live_marker=marker,
            schema_out=args.schema_out,
            tools_target_dsn=project.cfg.tools_dsn,
            owner_role=owner,
        )
    )
    say("Скопировано строк по таблицам:")
    for table, n in sorted(counts.items()):
        say(f"  {table}: {n}")
    return 0


# ---------- files ----------


def _storage(project: Project) -> Storage:
    v = project.values
    return Storage(project.cfg.storage_dir, v.get("DUCKBASE_PUBLIC_URL") or None, v.get("DUCKBASE_SIGNING_KEY") or None)


def run_files(args: argparse.Namespace) -> int:
    project = load_project(args)
    marker = project.live_marker
    if os.path.lexists(marker):
        # после go-live файлы живут в duckbase: команда перезаписала бы изменённые и (с --mirror) удалила бы новые
        raise TransferError(
            f"база {project.name} боевая (есть метка {marker}): files перезаписал бы файлы, "
            "изменённые в duckbase, а с --mirror удалил бы загруженные после переезда. "
            "Метку снимают вручную, только если базу сознательно заливают заново"
        )
    if args.mirror and not args.yes:
        warn(
            f"--mirror УДАЛИТ из {project.cfg.storage_dir} все файлы, которых нет в Supabase "
            "(после скачивания и сверки размеров и md5). Без --mirror лишние файлы не трогаются.\n"
            "Ничего не сделано. Для финальной копии повторите с --mirror --yes."
        )
        return 2

    async def go():
        sb = await _supabase_client()
        return await supabase_import.copy_storage(
            sb, _storage(project), mirror=args.mirror, allow_empty=set(args.allow_empty)
        )

    try:
        counts = asyncio.run(go())
    finally:
        # от root новые папки и файлы иначе принадлежат root, и приложение не сможет писать в них после переезда
        server.adopt_storage(project.cfg.storage_dir)
    say("Файлов по бакетам:")
    for bucket, n in sorted(counts.items()):
        say(f"  {bucket}: {n}")
    return 0


# ---------- parity ----------


def _parse_tables(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in filter(None, (x.strip() for x in text.split(","))):
        name, sep, col = item.partition(":")
        if not sep or not name or not col:
            raise UsageError(f'--tables: «{item}» — ожидается таблица:колонка, например "users:id"')
        out[name] = col
    if not out:
        raise UsageError("--tables пуст")
    return out


def run_parity(args: argparse.Namespace) -> int:
    tables = _parse_tables(args.tables) if args.tables else None
    project = load_project(args)

    async def go():
        sb = await _supabase_client()
        db = await open_client(project)
        try:
            return await supabase_import.parity(sb, db, tables)
        finally:
            await db.close()

    diffs = asyncio.run(go())
    if diffs:
        say(f"Расхождений: {len(diffs)}")
        for d in diffs:
            say(f"  {d}")
        return 1
    say("Совпало: все строки и значения одинаковы.")
    return 0


# ---------- rewrite-urls ----------


def run_rewrite(args: argparse.Namespace) -> int:
    project = load_project(args)

    async def go():
        db = await open_client(project)
        try:
            return await supabase_import.rewrite_urls(db, args.old_base, args.new_base, dry_run=args.dry_run)
        finally:
            await db.close()

    changed = asyncio.run(go())
    say(("Было бы изменено" if args.dry_run else "Изменено") + " строк:" if changed else "Менять нечего.")
    for column, n in sorted(changed.items()):
        say(f"  {column}: {n}")
    if args.dry_run:
        say("Ничего не записано. Для замены повторите с --apply.")
    return 0


# ---------- push-back ----------


def _sb_dsn(args: argparse.Namespace) -> str | None:
    """DSN Supabase для setval: только при --apply; имя переменной по умолчанию — SUPABASE_DB_URL, если она задана."""
    if args.sb_dsn_env:
        value = env_value(args.sb_dsn_env)
    else:
        value = os.environ.get("SUPABASE_DB_URL") or None
    return value if args.apply else None


def run_push_back(args: argparse.Namespace) -> int:
    project = load_project(args)
    tables = [t.strip() for t in args.tables.split(",") if t.strip()]
    sb_dsn = _sb_dsn(args)

    async def go():
        sb = await _supabase_client()
        db = await open_client(project)
        try:
            return await supabase_push.push_back(
                db,
                sb,
                _storage(project),
                tables,
                old_base=args.old_base,
                new_base=args.new_base,
                dry_run=args.dry_run,
                allow_wipe=set(args.allow_wipe) | set(args.allow_empty),
                sb_dsn=sb_dsn,
            )
        finally:
            await db.close()

    result = asyncio.run(go())
    say("План (ничего не записано):" if args.dry_run else "Сделано:")
    for table, c in result.tables.items():
        say(f"  таблица {table}: записать {c.get('upsert', 0)}, удалить {c.get('delete', 0)}")
    for bucket, c in result.buckets.items():
        say(f"  бакет {bucket}: загрузить {c.get('upload', 0)}, удалить {c.get('delete', 0)}")
    if result.sequences:
        if sb_dsn and not args.dry_run:
            say("Последовательности выставлены в Supabase (setval):")
        else:
            say("Выполните в Supabase вручную (SQL-редактор), setval:")
        for stmt in result.sequences:
            say(f"  {stmt}")
    if args.dry_run:
        say("Для записи повторите с --apply.")
    return 0


# ---------- go-live ----------


def run_go_live(args: argparse.Namespace) -> int:
    project = load_project(args)
    marker = project.marker
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        say(f"Метка уже есть: {marker} — не менял.")
        return 0
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(datetime.now(UTC).date().isoformat() + "\n")
    say(f"Метка боевой базы создана: {marker}. Теперь supabase pull и supabase files откажут.")
    say(
        "Снять метку можно только вручную, удалив файл, и это снова разрешит pull, стирающий схему public, "
        "и files, перезаписывающий файлы."
    )
    return 0
