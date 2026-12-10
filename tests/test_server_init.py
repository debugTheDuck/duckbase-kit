"""`server.init_project`: роль, база, папки и файл проекта на новом проекте."""

import getpass
import os
import pwd
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import asyncpg
import pytest

from duckbase import server
from duckbase.backup import load_config
from duckbase.config import read_env

USER = getpass.getuser()
GROUP = pwd.getpwnam(USER).pw_gid


def port_of(dsn: str) -> int:
    return urlsplit(dsn).port


def local_dsn(app_dsn: str, pg_server: str) -> str:
    """DSN из файла проекта, с портом временного кластера вместо 5433."""
    return app_dsn.replace(":5433/", f":{port_of(pg_server)}/")


def password_of(dsn: str) -> str:
    return unquote(urlsplit(dsn).password)


@pytest.fixture
def project():
    return f"t{uuid.uuid4().hex[:10]}"


@pytest.fixture
async def cleanup(pg_server):
    names: list[str] = []
    yield names
    conn = await asyncpg.connect(pg_server)
    try:
        for n in names:
            await conn.execute(f'drop database if exists "{n}" with (force)')
            await conn.execute(f'drop role if exists "{n}"')
    finally:
        await conn.close()


def dirs(tmp_path: Path) -> dict:
    return {"etc_dir": tmp_path / "etc", "data_dir": tmp_path / "data", "backup_dir": tmp_path / "bk"}


async def test_init_project_creates_role_db_dirs_env_without_printing_secrets(
    pg_server, project, cleanup, tmp_path, capsys
):
    cleanup.append(project)
    env = await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    values = read_env(env)
    assert env == tmp_path / "etc" / f"{project}.env"
    assert env.stat().st_mode & 0o777 == 0o640
    assert env.stat().st_gid == GROUP
    storage = tmp_path / "data" / project / "storage"
    for kind in ("public", "private"):
        assert (storage / kind).is_dir() and (storage / kind).stat().st_mode & 0o777 == 0o755
    assert (tmp_path / "bk" / project).stat().st_mode & 0o777 == 0o700
    assert values["DUCKBASE_PROJECT"] == project
    assert values["DUCKBASE_STORAGE_DIR"] == str(storage)
    assert values["DUCKBASE_BACKUP_DIR"] == str(tmp_path / "bk" / project)
    assert values["DUCKBASE_PG_EXEC"] == "docker exec -i duckbase-postgres"
    assert values["DUCKBASE_PG_TOOLS_DSN"] == "postgresql://postgres@/postgres?host=/var/run/postgresql"
    assert (
        values["DUCKBASE_DSN"].startswith(f"postgresql://{project}:") and "@127.0.0.1:5433/" in values["DUCKBASE_DSN"]
    )
    conn = await asyncpg.connect(local_dsn(values["DUCKBASE_DSN"], pg_server))
    try:
        assert await conn.fetchval("show timezone") == "UTC"
        assert await conn.fetchval("select current_user") == project
        assert (
            await conn.fetchval("select pg_get_userbyid(datdba) from pg_database where datname = current_database()")
            == project
        )
    finally:
        await conn.close()
    out = capsys.readouterr()
    for secret in (values["DUCKBASE_SIGNING_KEY"], password_of(values["DUCKBASE_DSN"])):
        assert secret and secret not in out.out and secret not in out.err


async def test_file_written_by_init_loads_through_load_config_and_round_trips(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    env = await server.init_project(
        project, USER, admin_dsn=pg_server, public_url="https://app.example.com", **dirs(tmp_path)
    )
    values = read_env(env)
    cfg = load_config(env)
    assert cfg.project == project and cfg.dsn == values["DUCKBASE_DSN"]
    assert cfg.pg_exec == ["docker", "exec", "-i", "duckbase-postgres"]
    assert values["DUCKBASE_PUBLIC_URL"] == "https://app.example.com"
    assert len(values["DUCKBASE_SIGNING_KEY"]) >= 32


async def test_second_run_refuses_and_changes_nothing(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    env = await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    before = env.read_text()
    with pytest.raises(server.InitError, match="уже"):
        await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    assert env.read_text() == before


async def test_existing_role_refuses_before_anything_is_created(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    conn = await asyncpg.connect(pg_server)
    try:
        await conn.execute(f'create role "{project}"')
        with pytest.raises(server.InitError, match="роль"):
            await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
        assert not await conn.fetchval("select 1 from pg_database where datname = $1", project)
    finally:
        await conn.close()
    assert not (tmp_path / "etc").exists() and not (tmp_path / "data").exists() and not (tmp_path / "bk").exists()


async def test_existing_database_refuses_before_anything_is_created(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    conn = await asyncpg.connect(pg_server)
    try:
        await conn.execute(f'create database "{project}"')
        with pytest.raises(server.InitError, match="база"):
            await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
        assert not await conn.fetchval("select 1 from pg_roles where rolname = $1", project)
    finally:
        await conn.close()
    assert not (tmp_path / "data").exists()


async def test_existing_env_file_refuses_before_anything_is_created(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / f"{project}.env").write_text("DUCKBASE_PROJECT=mine\n")
    with pytest.raises(server.InitError, match="файл"):
        await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    assert (tmp_path / "etc" / f"{project}.env").read_text() == "DUCKBASE_PROJECT=mine\n"
    conn = await asyncpg.connect(pg_server)
    try:
        assert not await conn.fetchval("select 1 from pg_roles where rolname = $1", project)
    finally:
        await conn.close()


async def test_existing_data_directory_refuses(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    (tmp_path / "data" / project).mkdir(parents=True)
    with pytest.raises(server.InitError, match="папка"):
        await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))


@pytest.mark.parametrize("name", ["Demo", "1abc", "a", "a-b", "x" * 32, "a b", "../etc", "a;drop", ""])
async def test_bad_project_name_is_refused(pg_server, name, tmp_path):
    with pytest.raises(server.InitError, match="имя проекта"):
        await server.init_project(name, USER, admin_dsn=pg_server, **dirs(tmp_path))
    assert not (tmp_path / "etc").exists()


def test_valid_project_names():
    for ok in ("ab", "demo", "a1_b2", "x" + "y" * 30):
        server.check_project_name(ok)


async def test_unknown_unix_user_refuses_before_anything_is_created(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    with pytest.raises(server.InitError, match="пользовател"):
        await server.init_project(project, "no_such_user_xyz", admin_dsn=pg_server, **dirs(tmp_path))
    assert not (tmp_path / "data").exists()


async def test_public_url_must_be_http(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    with pytest.raises(server.InitError, match="public-url"):
        await server.init_project(project, USER, admin_dsn=pg_server, public_url="app.example.com", **dirs(tmp_path))


async def test_password_with_quotes_and_specials_is_composed_server_side_and_encoded_in_dsn(
    pg_server, project, cleanup, tmp_path, monkeypatch
):
    cleanup.append(project)
    nasty = "it's/a@b:c%d\\e\"f;g h"
    monkeypatch.setattr(server, "_new_secret", lambda: nasty)
    env = await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    dsn = read_env(env)["DUCKBASE_DSN"]
    assert password_of(dsn) == nasty
    assert nasty not in dsn and "@127.0.0.1:5433/" in dsn
    conn = await asyncpg.connect(pg_server)
    try:
        assert await conn.fetchval("select 1 from pg_roles where rolname = $1 and rolcanlogin", project)
    finally:
        await conn.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="от root ничего не пропускается")
async def test_without_root_skipped_ownership_changes_are_reported_one_line_each(
    pg_server, project, cleanup, tmp_path, capsys
):
    cleanup.append(project)
    await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    lines = [line for line in capsys.readouterr().out.splitlines() if "пропущено" in line.lower()]
    assert any("bk" in line for line in lines)  # папка копий: владелец root
    assert any(f"{project}.env" in line for line in lines)  # файл проекта: владелец root
    assert all("\n" not in line for line in lines)


async def test_half_way_failure_deletes_nothing_and_lists_what_exists(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    blocker = tmp_path / "etc"
    blocker.write_text("файл на месте папки")  # etc_dir нельзя создать → сбой на последнем шаге
    with pytest.raises(server.InitError) as e:
        await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    text = str(e.value)
    conn = await asyncpg.connect(pg_server)
    try:
        assert await conn.fetchval("select 1 from pg_roles where rolname = $1", project)
        assert await conn.fetchval("select 1 from pg_database where datname = $1", project)
    finally:
        await conn.close()
    assert (tmp_path / "data" / project / "storage" / "public").is_dir()
    assert (tmp_path / "bk" / project).is_dir()
    assert f'DROP DATABASE "{project}"' in text and f'DROP ROLE "{project}"' in text
    assert str(tmp_path / "data" / project) in text and str(tmp_path / "bk" / project) in text
    assert "docker exec" in text


async def test_half_way_failure_message_has_no_secret(pg_server, project, cleanup, tmp_path, monkeypatch):
    cleanup.append(project)
    monkeypatch.setattr(server, "_new_secret", lambda: "SECRETSECRETSECRET123")
    (tmp_path / "etc").write_text("файл")
    with pytest.raises(server.InitError) as e:
        await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    assert "SECRETSECRETSECRET123" not in str(e.value)
    assert e.value.__cause__ is None


async def test_icu_locale_creates_database_with_icu_collation(pg_server, project, cleanup, tmp_path):
    # Supabase: datlocprovider = i, datlocale = en-US — порядок текста как там, не побайтовый
    cleanup.append(project)
    env = await server.init_project(project, USER, admin_dsn=pg_server, icu_locale="en-US", **dirs(tmp_path))
    conn = await asyncpg.connect(local_dsn(read_env(env)["DUCKBASE_DSN"], pg_server))
    try:
        row = await conn.fetchrow(
            "select datlocprovider, datlocale from pg_database where datname = current_database()"
        )
        assert (row["datlocprovider"], row["datlocale"]) == (b"i", "en-US")
        ordered = await conn.fetchval("select array_agg(x order by x) from unnest(array['b', 'B', 'a', 'Zebra']) x")
        assert ordered == ["a", "b", "B", "Zebra"]  # побайтово было бы B, Zebra, a, b
        assert await conn.fetchval("show timezone") == "UTC"
    finally:
        await conn.close()


async def test_without_icu_locale_database_keeps_cluster_default(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    env = await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    conn = await asyncpg.connect(local_dsn(read_env(env)["DUCKBASE_DSN"], pg_server))
    try:
        assert await conn.fetchval("select datlocprovider from pg_database where datname = current_database()") == b"c"
    finally:
        await conn.close()


@pytest.mark.parametrize("bad", ["", "en US", "en-US'; drop", "../x", "e"])
async def test_malformed_icu_locale_is_refused_before_anything_is_created(pg_server, project, cleanup, tmp_path, bad):
    cleanup.append(project)
    with pytest.raises(server.InitError, match="icu-locale"):
        await server.init_project(project, USER, admin_dsn=pg_server, icu_locale=bad, **dirs(tmp_path))
    assert not (tmp_path / "data").exists()
    conn = await asyncpg.connect(pg_server)
    try:
        assert not await conn.fetchval("select 1 from pg_roles where rolname = $1", project)
    finally:
        await conn.close()


async def test_icu_locale_unknown_to_icu_is_an_error_not_a_warning(pg_server, project, cleanup, tmp_path):
    # Postgres по умолчанию только предупреждает о неизвестной локали ICU и создаёт базу с корневыми правилами
    cleanup.append(project)
    with pytest.raises(server.InitError):
        await server.init_project(project, USER, admin_dsn=pg_server, icu_locale="qq-ZZ", **dirs(tmp_path))
    conn = await asyncpg.connect(pg_server)
    try:
        assert not await conn.fetchval("select 1 from pg_database where datname = $1", project)
    finally:
        await conn.close()


async def test_init_project_writes_the_timezone(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    env = await server.init_project(project, USER, admin_dsn=pg_server, timezone="Asia/Tashkent", **dirs(tmp_path))
    assert read_env(env)["DUCKBASE_TZ"] == "Asia/Tashkent"
    assert load_config(env).timezone == "Asia/Tashkent"


async def test_init_project_writes_utc_by_default(pg_server, project, cleanup, tmp_path):
    cleanup.append(project)
    env = await server.init_project(project, USER, admin_dsn=pg_server, **dirs(tmp_path))
    assert read_env(env)["DUCKBASE_TZ"] == "UTC"


async def test_init_project_refuses_an_unknown_zone_before_any_change(pg_server, project, tmp_path):
    with pytest.raises(server.InitError, match="Mars/Base"):
        await server.init_project(project, USER, admin_dsn=pg_server, timezone="Mars/Base", **dirs(tmp_path))
    assert not (tmp_path / "etc").exists() and not (tmp_path / "data").exists()
