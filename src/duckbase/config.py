"""Файл проекта `/etc/duckbase/<проект>.env`: единый реестр ключей.

Файл общий для клиента (`from_env`), бэкапа (`load_config`), `duckbase init` и `duckbase doctor`; список ключей
живёт только здесь. Неизвестный ключ `DUCKBASE_*` — ошибка: опечатка не должна молча отключить настройку.
Значения в сообщения об ошибках не попадают (там могут быть токены и пароли).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from duckbase.errors import BackupError


@dataclass(frozen=True)
class Key:
    name: str
    required: bool
    secret: bool
    description: str


KEYS: tuple[Key, ...] = (
    Key(
        "DUCKBASE_PROJECT",
        True,
        False,
        "имя проекта: латиница нижнего регистра, цифры и `_`, с буквы, от 2 до 31 знака (как в `duckbase init`); "
        "входит в имя архива",
    ),
    Key("DUCKBASE_DSN", True, True, "строка подключения приложения (роль приложения, порт 5433)"),
    Key("DUCKBASE_STORAGE_DIR", True, False, "абсолютный путь к папке файлов (внутри — `public/` и `private/`)"),
    Key("DUCKBASE_BACKUP_DIR", True, False, "абсолютный путь к папке копий; не внутри папки файлов"),
    Key(
        "DUCKBASE_PG_EXEC",
        False,
        False,
        "префикс команды инструментов Postgres; на сервере `docker exec -i duckbase-postgres`",
    ),
    Key("DUCKBASE_PG_TOOLS_DSN", False, False, "суперпользователь для `pg_dump`/`pg_restore`, как его видит контейнер"),
    Key("DUCKBASE_AGE_RECIPIENT", False, False, "открытый ключ `age1…`; без него недельный бэкап не запускается"),
    Key("DUCKBASE_TG_TOKEN", False, True, "токен бота, который отправляет части бэкапа и тревоги"),
    Key("DUCKBASE_TG_CHAT", False, False, "чат Telegram для частей бэкапа"),
    Key("DUCKBASE_ALERT_CHATS", False, False, "чаты для тревог через запятую"),
    Key("DUCKBASE_SIGNING_KEY", False, True, "ключ подписи ссылок на закрытые файлы (случайный; `init` создаёт сам)"),
    Key("DUCKBASE_PUBLIC_URL", False, False, "публичный адрес сайта, из него строятся ссылки на открытые файлы"),
    Key("DUCKBASE_POOL_MAX", False, False, "максимум соединений пула приложения (по умолчанию 4)"),
    Key(
        "DUCKBASE_TZ",
        False,
        False,
        "часовой пояс суток копий (имя IANA, например `Europe/Berlin`; без ключа — `UTC`): дата папки копии и "
        "воскресная недельная копия; должен совпадать с поясом таймеров (`duckbase kit --timezone`)",
    ),
)

DEFAULT_TZ = "UTC"


def zone(name: str) -> tzinfo:
    """Часовой пояс по имени IANA (`Asia/Tashkent`, `UTC`). Неизвестное имя — `BackupError` с этим именем."""
    if name == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise BackupError(
            f"Неизвестный часовой пояс {name!r}: нужно имя IANA, например Europe/Berlin или Asia/Tashkent "
            "(список — `timedatectl list-timezones`; если базы поясов в системе нет — `pip install tzdata`)"
        ) from None


BY_NAME: dict[str, Key] = {k.name: k for k in KEYS}
_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
REQUIRED_KEYS: tuple[str, ...] = tuple(k.name for k in KEYS if k.required)


def read_env(path: Path, *, strict: bool = True) -> dict[str, str]:
    """Читает файл `KEY=value`. Неизвестный ключ DUCKBASE_* и строка без `=` — `BackupError`; обязательность не проверяет.

    Значение — всё после первого `=`; парные кавычки снимаются; комментарий — только отдельной строкой с `#`.
    `strict=False` пропускает неизвестные ключи и строки не вида `KEY=value` (только чтобы послать тревогу о самом
    файле). Текст кривой строки в ошибку не попадает — только её номер.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise BackupError(f"Не удалось прочитать конфиг {Path(path).name}: {e.strerror}") from None
    values: dict[str, str] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, val = line.partition("=")
        key, val = key.strip(), val.strip()
        # имя ключа — только буквы, цифры и `_`: у строки «KEY: значение» всё до первого `=` — кусок значения
        # (в DSN — с паролем), и в текст ошибки он попасть не должен
        if not sep or not _KEY_NAME.fullmatch(key):
            if not strict:
                continue
            raise BackupError(f"Конфиг, строка {n}: ожидается KEY=value")
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
            val = val[1:-1]
        if key.startswith("DUCKBASE_") and key not in BY_NAME:
            if not strict:
                continue
            raise BackupError(f"Конфиг: неизвестный ключ {key}")
        values[key] = val
    return values


def render_env(values: Mapping[str, str]) -> str:
    """Значения → текст файла, ключи в порядке реестра. Неизвестный ключ и перевод строки в значении — `ValueError`."""
    unknown = [k for k in values if k not in BY_NAME]
    if unknown:
        raise ValueError(f"Неизвестный ключ {unknown[0]}")
    lines = []
    for key in KEYS:
        if key.name not in values:
            continue
        if "\n" in values[key.name] or "\r" in values[key.name]:
            raise ValueError(f"{key.name}: в значении перевод строки")
        lines.append(f"{key.name}={values[key.name]}")
    return "\n".join(lines) + "\n"


def markdown_table() -> str:
    """Таблица ключей для docs/SERVER.md (тест сверяет документ с реестром)."""
    rows = ["| Ключ | Обязателен | Секрет | Что |", "|---|---|---|---|"]
    for k in KEYS:
        rows.append(
            f"| `{k.name}` | {'да' if k.required else 'нет'} | {'да' if k.secret else 'нет'} | {k.description} |"
        )
    return "\n".join(rows)
