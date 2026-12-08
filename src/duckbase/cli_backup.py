"""Команды `duckbase backup …`: daily, weekly, verify, keygen, decrypt, restore."""

from __future__ import annotations

import argparse
import asyncio
import os
import pwd
import shlex
from contextlib import suppress
from pathlib import Path

from duckbase import backup, config, server, shipping
from duckbase.backup import load_config
from duckbase.cli_common import (
    Project,
    UsageError,
    add_config_arg,
    add_project_args,
    config_path,
    env_value,
    load_project,
    project_name,
    say,
    warn,
)
from duckbase.errors import BackupError


def register(sub) -> None:
    p = sub.add_parser("backup", help="копии базы и файлов")
    cmds = p.add_subparsers(dest="backup_command", required=True, metavar="КОМАНДА")
    for name, func, text in (
        ("daily", run_daily, "ежедневная копия (при сбое — тревога в Telegram)"),
        ("weekly", run_weekly, "недельная копия: проверка, шифрование, отправка (тревожит сама)"),
        ("verify", run_verify, "восстановить свежую ежедневную копию во временную базу и сверить строки"),
    ):
        c = cmds.add_parser(name, help=text)
        add_project_args(c)
        c.set_defaults(func=func)

    c = cmds.add_parser("keygen", help="создать пару ключей age; закрытый — в файл, открытый — на экран")
    c.add_argument("--out", type=Path, default=Path("duckbase-backup.key"), help="файл закрытого ключа")
    c.set_defaults(func=run_keygen)

    c = cmds.add_parser("decrypt", help="расшифровать склеенный архив (или одну часть) закрытым ключом")
    c.add_argument("src", type=Path)
    c.add_argument("dst", type=Path, help="новый файл (существующий не перезаписывается)")
    c.add_argument("--identity", type=Path, required=True, help="файл закрытого ключа")
    c.set_defaults(func=run_decrypt)

    c = cmds.add_parser("restore", help="собрать части, расшифровать, сверить; по желанию развернуть в пустые цели")
    c.add_argument("parts_dir", type=Path, help="папка со всеми частями одного архива")
    c.add_argument("--identity", type=Path, required=True, help="файл закрытого ключа")
    c.add_argument("--target-dsn-env", metavar="ПЕРЕМЕННАЯ", help="переменная окружения с DSN пустой базы-цели")
    c.add_argument("--target-storage", type=Path, help="пустая папка для файлов")
    c.add_argument(
        "--user",
        metavar="ПОЛЬЗОВАТЕЛЬ",
        help="пользователь Unix приложения: от root восстановленные файлы отдаются ему (нужен --target-storage)",
    )
    c.add_argument("--owner-role", help="роль, которой будут принадлежать объекты (pg_restore --role)")
    c.add_argument("--pg-exec", help='префикс команды инструментов, например "docker exec -i duckbase-postgres"')
    c.add_argument("--project", type=project_name, help="взять префикс команды из файла этого проекта")
    add_config_arg(c)
    c.set_defaults(func=run_restore)


# ---------- ежедневные команды ----------


async def _alert_unreadable(path: Path, name: str, step: str, error: BackupError) -> None:
    """Файл проекта не читается: одна тревога по токену и чатам, прочитанным без строгости. Сама не бросает.

    Нет файла, нет токена или чатов — тихо (тревогу некуда послать). Текст ошибки значений файла не содержит.
    """
    try:
        values = config.read_env(path, strict=False)
    except BackupError:
        return
    token = values.get("DUCKBASE_TG_TOKEN") or None
    chats = [c.strip() for c in values.get("DUCKBASE_ALERT_CHATS", "").split(",") if c.strip()]
    if not token or not chats:
        return
    cfg = backup.BackupConfig(
        project=name,
        dsn=values.get("DUCKBASE_DSN", ""),
        storage_dir=Path("."),
        backup_dir=Path("."),
        pg_exec=[],
        tools_dsn=values.get("DUCKBASE_PG_TOOLS_DSN") or None,
        telegram_token=token,
        alert_chat_ids=chats,
    )
    with suppress(Exception):
        await shipping.alert(cfg, step, BackupError(f"конфиг проекта {name} не читается: {error}"))


def _load_or_alert(args: argparse.Namespace, step: str) -> Project:
    """`load_project` для команд по таймеру: опечатка в файле не должна молча остановить копии."""
    try:
        return load_project(args)
    except BackupError as e:
        asyncio.run(_alert_unreadable(config_path(args.project, args.config), args.project, step, e))
        raise


async def _alerting(project: Project, step: str, coro):
    """Сбой → одна тревога от CLI → исключение дальше (код 1 ставит main)."""
    try:
        return await coro
    except Exception as e:
        await shipping.alert(project.cfg, step, e)
        raise


def run_daily(args: argparse.Namespace) -> int:
    project = _load_or_alert(args, "ежедневная копия")
    path = asyncio.run(_alerting(project, "ежедневная копия", backup.daily(project.cfg)))
    say(f"Ежедневная копия готова: {path}")
    return 0


def run_weekly(args: argparse.Namespace) -> int:
    project = _load_or_alert(args, "недельная копия")
    # weekly сам шлёт тревогу на каждом шаге: второй раз CLI её не отправляет
    asyncio.run(shipping.weekly(project.cfg))
    say("Недельная копия отправлена.")
    return 0


def _latest_daily(backup_dir: Path) -> Path:
    done = [d for d in sorted((backup_dir / "daily").glob("????-??-??")) if (d / "manifest.json").is_file()]
    if not done:
        raise BackupError(f"В {backup_dir / 'daily'} нет готовых ежедневных копий")
    return done[-1]


def run_verify(args: argparse.Namespace) -> int:
    project = _load_or_alert(args, "проверка восстановлением")
    snapshot = _latest_daily(project.cfg.backup_dir)
    counts = asyncio.run(_alerting(project, "проверка восстановлением", backup.verify(project.cfg, snapshot)))
    say(f"Копия {snapshot.name} восстановлена во временную базу, строки сошлись с манифестом:")
    for table, n in sorted(counts.items()):
        say(f"  {table}: {n}")
    return 0


# ---------- ключи и восстановление ----------


def run_keygen(args: argparse.Namespace) -> int:
    public = shipping.keygen(args.out)
    say(f"Закрытый ключ записан в {args.out} (права 0600). Сделайте две копии в разных местах.")
    say(f"Открытый ключ (в DUCKBASE_AGE_RECIPIENT): {public}")
    return 0


def run_decrypt(args: argparse.Namespace) -> int:
    shipping.decrypt(args.src, args.dst, args.identity)
    say(f"Расшифровано в {args.dst}")
    return 0


def run_restore(args: argparse.Namespace) -> int:
    if args.pg_exec and (args.project or args.config):
        raise UsageError("--pg-exec нельзя сочетать с --project/--config: префикс команды один")
    if args.owner_role and not args.target_dsn_env:
        raise UsageError("--owner-role имеет смысл только с --target-dsn-env (база-цель)")
    owner = None
    if args.user is not None:
        if args.target_storage is None:
            raise UsageError("--user нужен только вместе с --target-storage")
        try:
            owner = pwd.getpwnam(args.user)
        except KeyError:
            raise UsageError(f"Нет пользователя Unix {args.user}") from None
    pg_exec: list[str] = []
    if args.pg_exec:
        try:
            pg_exec = shlex.split(args.pg_exec)
        except ValueError:
            raise UsageError("--pg-exec: незакрытая кавычка") from None
    elif args.project or args.config:
        pg_exec = load_config(config_path(args.project, args.config)).pg_exec
    target_dsn = env_value(args.target_dsn_env) if args.target_dsn_env else None
    restored = asyncio.run(
        shipping.restore(
            args.parts_dir,
            args.identity,
            target_dsn=target_dsn,
            target_storage=args.target_storage,
            pg_exec=pg_exec,
            owner_role=args.owner_role,
        )
    )
    say(f"Копия расшифрована и сверена с манифестом: {restored}")
    say("ВНИМАНИЕ: там персональные данные в открытом виде. Закончив, удалите эту папку вручную.")
    if args.target_storage is not None and os.geteuid() == 0:
        target = args.target_storage
        if owner is not None:
            server.adopt_tree(target, owner.pw_uid, owner.pw_gid, include_root=True)
            say(f"Файлы в {target} отданы пользователю {owner.pw_name}.")
        else:
            warn(
                f"Файлы в {target} принадлежат root: приложение не сможет в них писать. "
                f"Выполните: chown -R <пользователь>:<группа> {shlex.quote(str(target))} (или повторите с --user)"
            )
    return 0
