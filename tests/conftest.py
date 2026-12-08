"""Общие фикстуры: временный кластер PostgreSQL и свежая пустая база на каждый тест."""

import asyncio
import os
import shutil
import socket
import subprocess
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

# Локаль нужна initdb на macOS: без неё "invalid locale settings".
_LOCALE = "en_US.UTF-8"
_PG_USER = "duck"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _with_database(dsn: str, name: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(parts._replace(path=f"/{name}"))


@pytest.fixture(scope="session")
def pg_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """DSN суперпользователя временного кластера (или DUCKBASE_TEST_DSN, если задан)."""
    external = os.environ.get("DUCKBASE_TEST_DSN")
    if external:
        yield external
        return

    initdb, pg_ctl = shutil.which("initdb"), shutil.which("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.exit(
            "Не нашёл initdb и pg_ctl в PATH. Поставь PostgreSQL 16/17 (brew install postgresql@17 "
            "или apt install postgresql-17) и добавь его bin в PATH, либо задай DUCKBASE_TEST_DSN.",
            returncode=2,
        )

    root = tmp_path_factory.mktemp("pg")
    data = root / "data"
    env = {**os.environ, "LC_ALL": _LOCALE, "LANG": _LOCALE}
    subprocess.run(
        [initdb, "-D", str(data), "-U", _PG_USER, "--auth=trust", "-E", "UTF8", f"--locale={_LOCALE}"],
        check=True,
        capture_output=True,
        env=env,
    )
    port = _free_port()
    # Пустой unix_socket_directories обязателен: путь к сокету во временной папке macOS
    # длиннее 103 байт, и сервер не стартует. Подключаемся по TCP.
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories=''"
    subprocess.run(
        [pg_ctl, "-D", str(data), "-w", "-l", str(root / "pg.log"), "-o", options, "start"],
        check=True,
        capture_output=True,
        env=env,
    )
    try:
        yield f"postgresql://{_PG_USER}@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([pg_ctl, "-D", str(data), "-m", "fast", "-w", "stop"], check=False, capture_output=True, env=env)


async def _admin(dsn: str, sql: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


@pytest.fixture
def dsn(pg_server: str) -> Iterator[str]:
    """DSN свежей пустой базы; после теста база удаляется."""
    name = f"test_{uuid.uuid4().hex}"
    asyncio.run(_admin(pg_server, f'create database "{name}"'))
    try:
        yield _with_database(pg_server, name)
    finally:
        asyncio.run(_admin(pg_server, f'drop database if exists "{name}" with (force)'))
