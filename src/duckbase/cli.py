"""Команда `duckbase`.

Коды возврата: 0 — готово; 1 — сбой операции или проверка не прошла; 2 — неверный вызов.
Известные ошибки печатаются одной строкой по-русски без трассировки; неожиданные — с трассировкой, код 1.
Пароли, токены, ключи и DSN в аргументах не принимаются: только имена переменных окружения и пути файлов.
Тяжёлые зависимости (pyrage, httpx, fastapi, supabase) подключаются только внутри команд, которым они нужны.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import os
import sys
import traceback
from pathlib import Path
from urllib.parse import unquote, urlsplit

import asyncpg

from duckbase import cli_backup, cli_supabase, config, doctor, server, studio
from duckbase.cli_common import (
    DEFAULT_ETC,
    Parser,
    UsageError,
    add_project_args,
    config_path,
    env_value,
    load_project,
    project_name,
    say,
)
from duckbase.errors import APIError, BackupError, StorageError
from duckbase.migrate import MigrationError, baseline, migrate
from duckbase.storage import Storage
from duckbase.supabase_common import TransferError

__all__ = ["UsageError", "build_parser", "main"]

_KNOWN = (BackupError, TransferError, MigrationError, StorageError, APIError, server.InitError)


# ---------- команды ----------


def run_init(args: argparse.Namespace) -> int:
    admin_dsn = server.admin_dsn_from_file(args.etc_dir / "postgres.pass")
    env = asyncio.run(
        server.init_project(
            args.project,
            args.user,
            admin_dsn=admin_dsn,
            etc_dir=args.etc_dir,
            data_dir=args.data_dir,
            backup_dir=args.backup_dir,
            public_url=args.public_url,
            icu_locale=args.icu_locale,
            timezone=args.timezone,
        )
    )
    say(f"Проект {args.project} создан. Файл настроек: {env}")
    say("Дальше: duckbase bucket create, затем duckbase doctor (подробно — docs/SERVER.md).")
    return 0


def _inherit_owner(folder: Path) -> None:
    """От root новая папка бакета отдаётся владельцу `public/`/`private/`: приложение работает не от root."""
    if os.geteuid() == 0:
        st = folder.parent.stat()
        os.chown(folder, st.st_uid, st.st_gid)


def run_bucket_create(args: argparse.Namespace) -> int:
    project = load_project(args)
    root = project.cfg.storage_dir
    if not root.is_dir():
        raise BackupError(f"Папки файлов {root} нет: сначала duckbase init")
    storage = Storage(root)
    storage.create_bucket(args.name, public=args.public)
    _inherit_owner(storage.bucket_dir(args.name))
    say(f"Бакет {args.name}: {'открытый (public/)' if args.public else 'закрытый (private/)'}")
    return 0


def run_migrate(args: argparse.Namespace) -> int:
    if args.baseline and args.dry_run:
        raise UsageError("--baseline не поддерживает --dry-run")
    dsn = env_value(args.dsn_env)
    if args.baseline:
        names = asyncio.run(baseline(dsn, args.dir, args.baseline))
        say("Записаны как применённые (SQL не исполнялся): " + (", ".join(names) or "ничего нового"))
        return 0
    names = asyncio.run(migrate(dsn, args.dir, dry_run=args.dry_run))
    if not names:
        say("Нечего применять.")
    else:
        say(("Было бы применено" if args.dry_run else "Применено") + ":")
        for n in names:
            say(f"  {n}")
    return 0


def run_kit(args: argparse.Namespace) -> int:
    copied = server.copy_kit(args.dir, timezone=args.timezone)
    say(f"Набор скопирован в {args.dir}:")
    for p in copied:
        say(f"  {p.relative_to(args.dir)}")
    return 0


def _old_pgweb_exists() -> bool:
    """Остался ли контейнер pgweb от прежней версии студии. Нет docker или он не отвечает — значит, и контейнера нет."""
    try:
        if server.run_docker(["container", "inspect", server.OLD_PGWEB_CONTAINER], {}, quiet=True) == 0:
            return True
        server.run_docker(["info"], {}, quiet=True)
    except server.InitError:
        pass  # docker не установлен
    return False


def run_studio(args: argparse.Namespace) -> int:
    if args.stop:
        if args.project:
            raise UsageError("--stop не принимает проект")
        # У студии больше нет своего контейнера: она работает, пока открыта её команда. --stop оставлен для
        # обновления с прежних версий: убирает контейнер pgweb, если он остался.
        if _old_pgweb_exists():
            for step in (["stop", server.OLD_PGWEB_CONTAINER], ["rm", server.OLD_PGWEB_CONTAINER]):
                code = server.run_docker(step, {}, quiet=True)
                if code:
                    raise server.InitError(
                        f"контейнер {server.OLD_PGWEB_CONTAINER} от прежней версии не убран: docker {step[0]} — код {code}"
                    )
            say(f"Убран контейнер {server.OLD_PGWEB_CONTAINER} от прежней версии студии (данные не затронуты).")
        say("Студия работает, пока открыта её команда: остановить — Ctrl+C в её окне. Своих контейнеров у неё нет.")
        return 0
    if not args.project:
        raise UsageError("укажите проект или --stop")
    if args.pgweb_url:
        print(
            "duckbase: --pgweb-url больше не нужен: студия сама подключается к базе; флаг ничего не делает",
            file=sys.stderr,
        )
    project = load_project(args)
    database = unquote(urlsplit(project.cfg.dsn).path.lstrip("/"))
    pass_file = project.path.parent / "studio.pass"
    password = server.studio_password(pass_file)
    cfg = studio.StudioConfig(
        project=project.name,
        storage_dir=project.cfg.storage_dir,
        backup_dir=project.cfg.backup_dir,
        password=password,
        dsn=project.cfg.dsn,
        public_url=project.values.get("DUCKBASE_PUBLIC_URL") or None,
        signing_key=project.values.get("DUCKBASE_SIGNING_KEY") or None,
        doctor=lambda: _doctor_lines(project.path, project.name),
        database=database,
        readonly=args.readonly,
    )

    def ready(port: int) -> None:
        mode = ", только чтение" if args.readonly else ""
        say(f"Студия проекта {project.name} запущена только на 127.0.0.1 сервера{mode}. На своём компьютере:")
        say(f"  ssh -o ExitOnForwardFailure=yes -N -L {port}:127.0.0.1:{port} <пользователь>@<сервер>")
        say(f"  затем откройте http://127.0.0.1:{port} (порт слева в туннеле — тот же, иначе студия откажет)")
        say(
            f"  логин: {studio.USER}; пароль — в файле {pass_file} на сервере. Скопировать без перевода строки (macOS):"
        )
        say(f"  ssh <пользователь>@<сервер> \"tr -d '\\n' < {pass_file}\" | pbcopy")
        if args.readonly:
            say("Режим только чтения: любое изменение база отклонит, загрузка файлов выключена.")
        say("Команда работает, пока открыта студия. Остановить: Ctrl+C в этом окне.")
        sys.stdout.flush()  # дальше команда надолго занята сервером: строки должны дойти и через ssh без терминала

    try:
        studio.serve(cfg, args.port, ready)
    except studio.StudioError as e:
        raise server.InitError(f"Студия не запущена: {e}") from None
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            raise server.InitError(
                f"Порт {args.port} на 127.0.0.1 занят (возможно, другой студией). "
                f"Выберите другой, например: duckbase studio {project.name} --port {args.port + 1}"
            ) from None
        raise server.InitError(f"Студия не запустилась на порту {args.port}: {e.strerror or e}") from None
    except KeyboardInterrupt:
        # Ctrl+C до того, как студия начала слушать
        print("duckbase: запуск студии прерван", file=sys.stderr)
        return 1
    say("Студия остановлена.")
    return 0


def _doctor_lines(config_path: Path, project: str) -> list[dict]:
    """Строки `duckbase doctor` для страницы «Состояние»: уровень и текст каждой проверки."""
    levels = {doctor.OK: "ok", doctor.WARN: "warn", doctor.FAIL: "fail"}
    lines: list[dict] = []

    def collect(text: str) -> None:
        word, _, rest = text.partition(" ")
        if word in levels:
            lines.append({"level": levels[word], "text": rest.strip()})
        elif text.strip():
            # строка не по форме проверки: не теряем её молча, показываем как предупреждение
            lines.append({"level": "warn", "text": text.strip()})

    asyncio.run(doctor.run_doctor(config_path, project, say=collect))
    return lines


def run_doctor(args: argparse.Namespace) -> int:
    return asyncio.run(
        doctor.run_doctor(config_path(args.project, args.config), args.project, user=args.user, alert=args.alert)
    )


# ---------- разбор аргументов ----------


def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        port = -1
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("порт — число от 0 до 65535")
    return port


def build_parser() -> argparse.ArgumentParser:
    p = Parser(prog="duckbase", description="duckbase: база, файлы, миграции, копии, перенос из Supabase")
    sub = p.add_subparsers(dest="command", required=True, metavar="КОМАНДА")

    c = sub.add_parser("init", help="создать проект: роль и база Postgres, папки, файл настроек (от root)")
    c.add_argument("project", type=project_name)
    c.add_argument("--user", required=True, help="пользователь Unix, от которого работает приложение")
    c.add_argument("--public-url", help="публичный адрес сайта (DUCKBASE_PUBLIC_URL)")
    c.add_argument(
        "--icu-locale",
        help="порядок текста ICU, как у исходной базы (Supabase: en-US); без флага — по умолчанию кластера",
    )
    c.add_argument(
        "--timezone",
        default=config.DEFAULT_TZ,
        help="часовой пояс суток копий (DUCKBASE_TZ), имя IANA; тот же, что у таймеров (`kit --timezone`). По умолчанию UTC",
    )
    c.add_argument("--etc-dir", type=Path, default=DEFAULT_ETC, help="папка настроек (там же postgres.pass)")
    c.add_argument("--data-dir", type=Path, default=Path("/var/lib/duckbase"))
    c.add_argument("--backup-dir", type=Path, default=Path("/var/backups/duckbase"))
    c.set_defaults(func=run_init)

    c = sub.add_parser("bucket", help="бакеты файлов")
    bsub = c.add_subparsers(dest="bucket_command", required=True, metavar="КОМАНДА")
    c = bsub.add_parser("create", help="создать бакет: папку в public/ или private/")
    add_project_args(c)
    c.add_argument("name")
    g = c.add_mutually_exclusive_group(required=True)
    g.add_argument("--public", action="store_true", help="открытый бакет (ссылка доступна всем)")
    g.add_argument(
        "--private", dest="public", action="store_false", help="закрытый бакет (только по подписанной ссылке)"
    )
    c.set_defaults(func=run_bucket_create)

    c = sub.add_parser("migrate", help="применить SQL-миграции из папки")
    c.add_argument("--dir", type=Path, required=True, help="папка с NNNN_имя.sql")
    c.add_argument("--dsn-env", default="DUCKBASE_DSN", metavar="ПЕРЕМЕННАЯ", help="переменная окружения с DSN")
    c.add_argument("--dry-run", action="store_true", help="только показать, что применилось бы")
    c.add_argument(
        "--baseline", metavar="ИМЯ", help="записать миграции до этой включительно как применённые, не исполняя"
    )
    c.set_defaults(func=run_migrate)

    cli_backup.register(sub)
    cli_supabase.register(sub)

    c = sub.add_parser(
        "studio",
        help="студия: интерфейс к базе и файлам (только 127.0.0.1, пароль); команда работает, пока открыта студия",
    )
    c.add_argument("project", nargs="?", type=project_name)
    c.add_argument("--config", type=Path)
    c.add_argument(
        "--stop",
        action="store_true",
        help="ничего не останавливает (студия живёт, пока открыта её команда); убирает pgweb от прежних версий",
    )
    c.add_argument("--port", type=_port, default=studio.DEFAULT_PORT, help="порт студии на 127.0.0.1 (0–65535)")
    c.add_argument(
        "--readonly",
        action="store_true",
        help="только чтение: запись запрещает сам Postgres, загрузка файлов выключена",
    )
    # флаги прежних версий: принимаются и ничего не делают, чтобы старые строки запуска не ломались
    c.add_argument("--pgweb-url", help=argparse.SUPPRESS)
    c.add_argument("--compose-file", type=Path, help=argparse.SUPPRESS)
    c.set_defaults(func=run_studio)

    c = sub.add_parser("doctor", help="проверить проект; код 1, если хоть одна проверка провалена")
    add_project_args(c)
    c.add_argument("--user", help="пользователь Unix, которому должны принадлежать public/, private/ и всё в них")
    c.add_argument(
        "--alert", action="store_true", help="проваленные проверки — тревогой в DUCKBASE_ALERT_CHATS (для таймера)"
    )
    c.set_defaults(func=run_doctor)

    c = sub.add_parser("kit", help="скопировать серверный набор (compose, nginx, systemd) в папку")
    c.add_argument("dir", type=Path)
    c.add_argument(
        "--timezone",
        default=config.DEFAULT_TZ,
        help="часовой пояс таймеров, имя IANA (как DUCKBASE_TZ в файле проекта). По умолчанию UTC",
    )
    c.set_defaults(func=run_kit)
    return p


# ---------- вход ----------


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # argparse: --help → 0, ошибка использования → 2
        return e.code if isinstance(e.code, int) else 2
    try:
        return args.func(args)
    except UsageError as e:
        print(f"duckbase: {e}", file=sys.stderr)
        return 2
    except _KNOWN as e:
        print(f"duckbase: {e}", file=sys.stderr)
        return 1
    except asyncpg.PostgresError as e:
        print(f"duckbase: Postgres: {e.message}", file=sys.stderr)
        return 1
    except OSError as e:
        name = f" ({e.filename})" if getattr(e, "filename", None) else ""
        print(f"duckbase: {e.strerror or type(e).__name__}{name}", file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
