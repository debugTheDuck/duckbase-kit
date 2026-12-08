"""Общее для команд `duckbase`: чтение файла проекта, ошибки использования, клиент базы.

Значения из файла проекта никуда не печатаются. Тяжёлые зависимости (pyrage, httpx, fastapi, supabase)
здесь не подключаются.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from duckbase import config
from duckbase.backup import BackupConfig, load_config
from duckbase.client import Client, create_client
from duckbase.errors import BackupError
from duckbase.server import PROJECT_RE

DEFAULT_ETC = Path("/etc/duckbase")


class Parser(argparse.ArgumentParser):
    """argparse без сокращений флагов: `--app` не должно означать `--apply`, `--y` — `--yes`.

    Подпарсеры создаются тем же классом (`add_subparsers` берёт `type(self)`), поэтому запрет действует на всех уровнях."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


class UsageError(Exception):
    """Неверный вызов команды (код 2): не хватает флага, переменной окружения и т. п."""


@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    values: dict[str, str]
    cfg: BackupConfig

    @property
    def marker(self) -> Path:
        """Метка боевой базы `<папка конфига>/<проект>.live` (её создаёт go-live)."""
        return self.path.parent / f"{self.name}.live"

    @property
    def live_marker(self) -> Path:
        """Метка, которую проверяют опасные команды: рядом с конфигом или в `/etc/duckbase` — какая есть.

        `--config` на копию файла в другой папке не должен обходить метку боевой базы на её обычном месте.
        Нет ни одной — метка рядом с конфигом.
        """
        for path in (self.marker, DEFAULT_ETC / f"{self.name}.live"):
            if os.path.lexists(path):
                return path
        return self.marker


def project_name(text: str) -> str:
    """Тип аргумента argparse: имя проекта (из него строится путь `/etc/duckbase/<проект>.env`)."""
    if not PROJECT_RE.fullmatch(text):
        raise argparse.ArgumentTypeError("имя проекта: латиница нижнего регистра, цифры и _, от 2 до 31 знака")
    return text


def add_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=Path, help="файл проекта (по умолчанию /etc/duckbase/<проект>.env)")


def add_project_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project", type=project_name, help="имя проекта")
    add_config_arg(parser)


def config_path(project: str, override: Path | None) -> Path:
    return override if override is not None else DEFAULT_ETC / f"{project}.env"


def load_project(args: argparse.Namespace) -> Project:
    """Файл проекта целиком. Проект в файле не тот, что в команде, — ошибка: опасная команда не уйдёт не в тот проект."""
    path = config_path(args.project, args.config)
    values = config.read_env(path)
    cfg = load_config(path)
    if cfg.project != args.project:
        raise BackupError(f"В файле {path.name} проект {cfg.project}, а в команде {args.project}: проверьте --config")
    return Project(args.project, path, values, cfg)


def env_value(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise UsageError(f"Не задана переменная окружения {name}")
    return value


def say(text: str = "") -> None:
    print(text)


def warn(text: str) -> None:
    print(text, file=sys.stderr)


async def open_client(project: Project) -> Client:
    """Клиент базы из значений файла проекта (а не из окружения процесса)."""
    v = project.values
    return await create_client(
        project.cfg.dsn,
        storage_dir=v.get("DUCKBASE_STORAGE_DIR"),
        public_url=v.get("DUCKBASE_PUBLIC_URL") or None,
        signing_key=v.get("DUCKBASE_SIGNING_KEY") or None,
        max_size=int(v["DUCKBASE_POOL_MAX"]) if v.get("DUCKBASE_POOL_MAX") else 4,
    )


def describe_dsn(dsn: str) -> str:
    """`хост:порт/база` без имени пользователя и пароля."""
    parts = urlsplit(dsn)
    host = parts.hostname or "(сокет)"
    port = f":{parts.port}" if parts.port else ""
    return f"{host}{port}/{unquote(parts.path.lstrip('/'))}"
