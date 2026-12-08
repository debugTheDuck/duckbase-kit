"""Запуск инструментов Postgres (pg_dump, pg_restore, createdb, dropdb, psql): DSN → окружение, один `run_pg`.

Параметры подключения идут только через окружение, не аргументами. Только стандартная библиотека.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from duckbase.errors import BackupError

_STDERR_LINES = 10

_DSN_QUERY = {"sslmode": "PGSSLMODE", "host": "PGHOST"}


def pg_env(dsn: str) -> dict[str, str]:
    """DSN → переменные libpq. Неизвестный параметр запроса — ошибка, а не тихая потеря настройки."""
    parts = urlsplit(dsn)
    if parts.scheme not in ("postgresql", "postgres"):
        raise BackupError("DSN должен начинаться с postgresql://")
    try:
        port = parts.port
    except ValueError:
        raise BackupError("DSN: неверный порт") from None
    env: dict[str, str] = {}
    if parts.hostname:
        env["PGHOST"] = parts.hostname
    if port:
        env["PGPORT"] = str(port)
    if parts.username:
        env["PGUSER"] = unquote(parts.username)
    if parts.password is not None:
        env["PGPASSWORD"] = unquote(parts.password)
    if parts.path.strip("/"):
        env["PGDATABASE"] = unquote(parts.path.lstrip("/"))
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if name not in _DSN_QUERY:
            raise BackupError(f"DSN: параметр {name} не поддерживается")
        if name == "host" and "PGHOST" in env:
            raise BackupError("DSN: хост указан дважды")
        env[_DSN_QUERY[name]] = value
    return env


def build_argv(pg_exec: list[str], argv: list[str], names: list[str]) -> list[str]:
    """Команда целиком. Для `docker exec` после `exec` вставляются `-e ИМЯ` (без значений: их docker берёт сам)."""
    if pg_exec[:2] == ["docker", "exec"]:
        flags = [x for name in names for x in ("-e", name)]
        return [*pg_exec[:2], *flags, *pg_exec[2:], *argv]
    return [*pg_exec, *argv]


async def run_pg(
    pg_exec: list[str],
    argv: list[str],
    *,
    env: dict[str, str],
    stdin: Path | None = None,
    stdout: Path | None = None,
) -> None:
    """Единственное место запуска инструментов Postgres. Параметры подключения — только через `env`."""
    cmd = build_argv(pg_exec, argv, list(env))
    tool = argv[0]
    in_fd = out_fd = None
    try:
        if stdin is not None:
            in_fd = os.open(stdin, os.O_RDONLY)
        if stdout is not None:
            out_fd = os.open(stdout, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.fchmod(out_fd, 0o600)  # дамп — персональные данные, права не зависят от umask
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=in_fd if in_fd is not None else asyncio.subprocess.DEVNULL,
                stdout=out_fd if out_fd is not None else asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **env},
            )
        except OSError as e:
            raise BackupError(f"Не удалось запустить {cmd[0]} ({tool}): {e.strerror}") from None
        try:
            _, err = await proc.communicate()
        except BaseException:
            proc.kill()
            await proc.wait()
            raise
    finally:
        for fd in (in_fd, out_fd):
            if fd is not None:
                os.close(fd)
    if proc.returncode != 0:
        tail = "\n".join(err.decode("utf-8", "replace").strip().splitlines()[-_STDERR_LINES:])
        password = env.get("PGPASSWORD")
        if password:
            tail = tail.replace(password, "***")
        raise BackupError(f"{tool} завершился с кодом {proc.returncode}:\n{tail}")


def tools_env(dsn: str, tools_dsn: str | None, database: str | None = None) -> dict[str, str]:
    """Окружение инструментов: tools_dsn (если есть) с базой из dsn или с заданной."""
    env = pg_env(tools_dsn or dsn)
    db = database or pg_env(dsn).get("PGDATABASE")
    if db:
        env["PGDATABASE"] = db
    else:
        env.pop("PGDATABASE", None)
    return env
