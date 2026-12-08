"""Миграции: порядок, учёт, контрольные суммы, отказы до изменений в базе."""

import asyncio
import hashlib
import sys
from pathlib import Path

import asyncpg
import pytest

from duckbase.migrate import (
    Migration,
    MigrationError,
    baseline,
    discover,
    find_transaction_control,
    migrate,
    split_statements,
)


def write(directory: Path, name: str, sql: str) -> None:
    (directory / name).write_text(sql, encoding="utf-8")


async def tables(dsn: str) -> set[str]:
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch("select tablename from pg_tables where schemaname = 'public'")
    finally:
        await conn.close()
    return {r["tablename"] for r in rows}


async def recorded(dsn: str) -> list[str]:
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch("select name from public.duckbase_migrations order by name")
    finally:
        await conn.close()
    return [r["name"] for r in rows]


async def test_applies_in_order_and_is_idempotent(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "alter table a add column b text;")
    assert await migrate(dsn, tmp_path) == ["0001_init", "0002_b"]
    assert await migrate(dsn, tmp_path) == []
    assert await recorded(dsn) == ["0001_init", "0002_b"]


async def test_failed_migration_rolls_back_fully(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "create table b (id int); select 1/0;")
    write(tmp_path, "0003_c.sql", "create table c (id int);")
    with pytest.raises(MigrationError) as info:
        await migrate(dsn, tmp_path)
    assert "0002_b" in str(info.value)
    assert "division by zero" in str(info.value)
    assert isinstance(info.value.__cause__, asyncpg.PostgresError)
    found = await tables(dsn)
    assert "a" in found
    assert "b" not in found
    assert "c" not in found
    assert await recorded(dsn) == ["0001_init"]


async def test_edited_applied_file_is_refused(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    await migrate(dsn, tmp_path)
    write(tmp_path, "0001_init.sql", "create table a (id int, x int);")
    write(tmp_path, "0002_b.sql", "create table b (id int);")
    with pytest.raises(MigrationError, match="0001_init"):
        await migrate(dsn, tmp_path)
    assert "b" not in await tables(dsn)


async def test_missing_applied_file_is_refused(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "create table b (id int);")
    await migrate(dsn, tmp_path)
    (tmp_path / "0001_init.sql").unlink()
    write(tmp_path, "0003_c.sql", "create table c (id int);")
    with pytest.raises(MigrationError, match="0001_init"):
        await migrate(dsn, tmp_path)
    assert "c" not in await tables(dsn)


async def test_backdated_file_is_refused(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0003_c.sql", "create table c (id int);")
    await migrate(dsn, tmp_path)
    write(tmp_path, "0002_b.sql", "create table b (id int);")
    with pytest.raises(MigrationError, match="0002_b"):
        await migrate(dsn, tmp_path)
    assert "b" not in await tables(dsn)
    assert await recorded(dsn) == ["0001_init", "0003_c"]


async def test_first_problem_wins_in_fixed_order(dsn, tmp_path):
    # Есть и изменённый применённый файл, и файл «задним числом»: первым называется изменённый.
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0003_c.sql", "create table c (id int);")
    await migrate(dsn, tmp_path)
    write(tmp_path, "0001_init.sql", "create table a (id int, x int);")
    write(tmp_path, "0002_b.sql", "create table b (id int);")
    with pytest.raises(MigrationError, match="0001_init"):
        await migrate(dsn, tmp_path)


async def test_dry_run_changes_nothing(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "alter table a add column b text;")
    assert await migrate(dsn, tmp_path, dry_run=True) == ["0001_init", "0002_b"]
    assert "a" not in await tables(dsn)
    assert "duckbase_migrations" not in await tables(dsn)
    # после настоящего применения dry_run видит только оставшееся
    await migrate(dsn, tmp_path)
    write(tmp_path, "0003_c.sql", "create table c (id int);")
    assert await migrate(dsn, tmp_path, dry_run=True) == ["0003_c"]
    assert "c" not in await tables(dsn)
    assert await recorded(dsn) == ["0001_init", "0002_b"]


async def test_dry_run_validates(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    await migrate(dsn, tmp_path)
    write(tmp_path, "0001_init.sql", "create table a (id int, x int);")
    with pytest.raises(MigrationError, match="0001_init"):
        await migrate(dsn, tmp_path, dry_run=True)


async def test_baseline_marks_without_running(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "create table b (id int);")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("create table a (id int)")
    finally:
        await conn.close()
    assert await baseline(dsn, tmp_path, "0001_init") == ["0001_init"]
    assert await migrate(dsn, tmp_path) == ["0002_b"]
    assert await baseline(dsn, tmp_path, "0002_b") == []


async def test_baseline_unknown_name_is_refused(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    with pytest.raises(MigrationError, match="0009_nope"):
        await baseline(dsn, tmp_path, "0009_nope")
    assert "duckbase_migrations" not in await tables(dsn)


async def test_baseline_validates_recorded_checksums(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "create table b (id int);")
    await migrate(dsn, tmp_path)
    write(tmp_path, "0001_init.sql", "create table a (id int, x int);")
    with pytest.raises(MigrationError, match="0001_init"):
        await baseline(dsn, tmp_path, "0002_b")


async def test_search_path_reset_in_migration_does_not_break_bookkeeping(dsn, tmp_path):
    write(
        tmp_path,
        "0001_init.sql",
        "select pg_catalog.set_config('search_path', '', false);\ncreate table public.a (id int);",
    )
    write(tmp_path, "0002_b.sql", "create table public.b (id int);")
    assert await migrate(dsn, tmp_path) == ["0001_init", "0002_b"]
    assert await recorded(dsn) == ["0001_init", "0002_b"]
    assert await migrate(dsn, tmp_path) == []


async def test_session_state_does_not_leak_between_migrations(dsn, tmp_path):
    write(tmp_path, "0001_a.sql", "set statement_timeout = '500ms';\ncreate table a (id int);")
    write(tmp_path, "0002_b.sql", "select pg_sleep(0.6); create table b (id int);")
    assert await migrate(dsn, tmp_path) == ["0001_a", "0002_b"]


async def test_create_index_concurrently_is_reported(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_idx.sql", "create index concurrently a_id on a (id);")
    with pytest.raises(MigrationError, match="0002_idx"):
        await migrate(dsn, tmp_path)
    assert await recorded(dsn) == ["0001_init"]


async def test_concurrent_migrate_applies_each_once(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_b.sql", "select pg_sleep(0.3); create table b (id int);")
    first, second = await asyncio.gather(migrate(dsn, tmp_path), migrate(dsn, tmp_path))
    assert sorted([first, second], key=len) == [[], ["0001_init", "0002_b"]]
    assert await recorded(dsn) == ["0001_init", "0002_b"]


async def test_empty_file_is_refused(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "  \n\n")
    with pytest.raises(MigrationError, match="0001_init"):
        await migrate(dsn, tmp_path)


def test_discover_sorts_and_checksums(tmp_path):
    write(tmp_path, "0002_b.sql", "select 2;")
    write(tmp_path, "0001_a.sql", "select 1;")
    write(tmp_path, "README.md", "заметки")
    write(tmp_path, ".hidden.sql", "select 3;")
    found = discover(tmp_path)
    assert [m.name for m in found] == ["0001_a", "0002_b"]
    assert found[0] == Migration(name="0001_a", sql="select 1;", checksum=hashlib.sha256(b"select 1;").hexdigest())


def test_discover_rejects_duplicates_and_bad_names(tmp_path):
    write(tmp_path, "0001_a.sql", "select 1;")
    write(tmp_path, "0001_b.sql", "select 2;")
    with pytest.raises(MigrationError) as info:
        discover(tmp_path)
    assert "0001_a" in str(info.value)
    assert "0001_b" in str(info.value)
    (tmp_path / "0001_b.sql").unlink()
    write(tmp_path, "init.sql", "select 3;")
    with pytest.raises(MigrationError, match="init.sql"):
        discover(tmp_path)


def test_discover_rejects_missing_directory(tmp_path):
    with pytest.raises(MigrationError):
        discover(tmp_path / "нет")


# --- управление транзакцией внутри файла ---


@pytest.mark.parametrize(
    ("sql", "keyword"),
    [
        ("commit;", "commit"),
        ("  \n COMMIT ;", "commit"),
        ("-- заметка\n/* блок */ Rollback;", "rollback"),
        ("create table t (id int); ABORT;", "abort"),
        ("start   transaction;", "start transaction"),
        ("Start Transaction isolation level serializable;", "start transaction"),
        ("begin;", "begin"),
        ("BEGIN WORK;", "begin"),
        ("select 1; /* a /* вложенный */ b */ begin", "begin"),
        ("rollback and chain;", "rollback"),
        ("create table t (id int); END AND CHAIN;", "end"),
        ("end work;", "end"),
        ("End Transaction;", "end"),
        ("prepare   transaction 'x';", "prepare transaction"),
        ("create table a$$b$ (id int); commit; create table c$b$ (id int);", "commit"),
    ],
)
def test_find_transaction_control_positive(sql, keyword):
    assert find_transaction_control(sql) == keyword


@pytest.mark.parametrize(
    "sql",
    [
        "create function f() returns void language plpgsql as $$ begin perform 1; commit; end; $$;",
        "create function f() returns void language plpgsql as $body$ begin commit; end; $body$;",
        "select 'commit; rollback;', E'it\\'s; commit;', 'it''s; begin;';",
        "-- commit;\nselect 1;",
        "/* rollback; /* begin; */ abort; */ select 1;",
        'create table "commit;" (id int);',
        "create table begin_log (id int);",
        "create function f() returns int language sql begin atomic select 1; end;",
        "savepoint s; rollback to savepoint s; release s;",
        "rollback to s;",
        "select case when true then 1 else 2 end;",
        "select 1 as commit;",
    ],
)
def test_find_transaction_control_negative(sql):
    assert find_transaction_control(sql) is None


@pytest.mark.parametrize(
    "body",
    [
        "create table x (id int); commit; create table y (id int); select 1/0;",
        "create table x (id int); rollback; create table y (id int);",
    ],
)
async def test_transaction_control_is_refused_before_any_change(dsn, tmp_path, body):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_tx.sql", body)
    with pytest.raises(MigrationError) as info:
        await migrate(dsn, tmp_path)
    assert "0002_tx" in str(info.value)
    assert "a" not in await tables(dsn)
    assert "duckbase_migrations" not in await tables(dsn)


async def test_transaction_ended_by_end_is_caught_at_runtime(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_tx.sql", "create table x (id int); end; create table y (id int);")
    with pytest.raises(MigrationError, match="0002_tx") as info:
        await migrate(dsn, tmp_path)
    assert "частично" in str(info.value).lower()
    assert await recorded(dsn) == ["0001_init"]


# --- мелкие правки ---


async def test_role_does_not_leak_between_migrations(dsn, tmp_path):
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("create role duckbase_test_role superuser")
        try:
            write(tmp_path, "0001_a.sql", "create table a (id int);\nset role duckbase_test_role;")
            write(tmp_path, "0002_b.sql", "create table b (id int);")
            assert await migrate(dsn, tmp_path) == ["0001_a", "0002_b"]
            owner = await conn.fetchval("select tableowner from pg_tables where tablename = 'b'")
            assert owner == await conn.fetchval("select current_user")
            assert await recorded(dsn) == ["0001_a", "0002_b"]
        finally:
            await conn.execute("drop role duckbase_test_role")
    finally:
        await conn.close()


async def test_bom_is_stripped_but_checksum_is_over_raw_bytes(dsn, tmp_path):
    raw = b"\xef\xbb\xbfcreate table a (id int);"
    (tmp_path / "0001_init.sql").write_bytes(raw)
    found = discover(tmp_path)
    assert found[0].sql == "create table a (id int);"
    assert found[0].checksum == hashlib.sha256(raw).hexdigest()
    assert await migrate(dsn, tmp_path) == ["0001_init"]


def test_invalid_utf8_is_refused(tmp_path):
    (tmp_path / "0001_init.sql").write_bytes(b"create table a (id int); -- \xff\xfe")
    with pytest.raises(MigrationError, match="0001_init"):
        discover(tmp_path)


async def test_dead_connection_does_not_mask_the_error(dsn, tmp_path):
    write(tmp_path, "0001_init.sql", "create table a (id int);")
    write(tmp_path, "0002_kill.sql", "select pg_terminate_backend(pg_backend_pid());")
    with pytest.raises(MigrationError, match="0002_kill"):
        await migrate(dsn, tmp_path)


async def test_end_and_chain_then_failure_is_reported_as_partial(dsn, tmp_path, monkeypatch):
    # Лексер такую форму уже отклоняет; отключаем его, чтобы проверить страховку во время работы.
    monkeypatch.setattr(sys.modules["duckbase.migrate"], "find_transaction_control", lambda sql: None)
    write(tmp_path, "0001_a.sql", "create table x (id int); end and chain; create table y (id int); select 1/0;")
    with pytest.raises(MigrationError, match="0001_a") as info:
        await migrate(dsn, tmp_path)
    assert "частично" in str(info.value).lower()
    assert "division by zero" in str(info.value)
    assert await recorded(dsn) == []
    found = await tables(dsn)
    assert "x" in found
    assert "y" not in found


async def test_end_and_chain_then_success_is_not_recorded(dsn, tmp_path, monkeypatch):
    # Лексер такую форму уже отклоняет; отключаем его, чтобы проверить страховку во время работы.
    monkeypatch.setattr(sys.modules["duckbase.migrate"], "find_transaction_control", lambda sql: None)
    write(tmp_path, "0001_a.sql", "create table x (id int); end and chain; create table y (id int);")
    with pytest.raises(MigrationError, match="0001_a") as info:
        await migrate(dsn, tmp_path)
    assert "частично" in str(info.value).lower()
    assert await recorded(dsn) == []
    found = await tables(dsn)
    assert "x" in found
    assert "y" not in found


async def test_plain_failure_is_reported_as_ordinary(dsn, tmp_path):
    write(tmp_path, "0001_a.sql", "create table x (id int); select 1/0;")
    with pytest.raises(MigrationError, match="0001_a") as info:
        await migrate(dsn, tmp_path)
    assert "не применилась" in str(info.value)
    assert "частично" not in str(info.value).lower()
    assert await recorded(dsn) == []
    assert "x" not in await tables(dsn)


async def test_set_role_in_file_does_not_block_bookkeeping(dsn, tmp_path):
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("create role duckbase_test_role2")
        try:
            await conn.execute("grant create on schema public to duckbase_test_role2")
            write(tmp_path, "0001_a.sql", "set role duckbase_test_role2; create table b (id int);")
            assert await migrate(dsn, tmp_path) == ["0001_a"]
            assert await recorded(dsn) == ["0001_a"]
        finally:
            await conn.execute("drop owned by duckbase_test_role2")
            await conn.execute("drop role duckbase_test_role2")
    finally:
        await conn.close()


async def test_end_and_chain_is_refused_up_front(dsn, tmp_path):
    write(tmp_path, "0001_a.sql", "create table x (id int); end and chain; create table y (id int);")
    with pytest.raises(MigrationError, match="0001_a"):
        await migrate(dsn, tmp_path)
    assert "x" not in await tables(dsn)


# ---------- split_statements: границы операторов в исходном тексте ----------


def test_split_statements_keeps_original_text_and_respects_quotes_and_bodies():
    sql = (
        "-- шапка; с точкой с запятой\n"
        "CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $body$ begin grant; return 1; end $body$;\n"
        "INSERT INTO t VALUES ('a;b', \"col;x\", E'it\\'s;');\n"
        "/* блок; комментарий */ SELECT 1;\n"
        "  хвост без точки с запятой"
    )
    parts = split_statements(sql)
    assert "".join(parts) == sql
    assert len(parts) == 4
    assert parts[0].endswith("end $body$;")
    assert parts[1].strip() == "INSERT INTO t VALUES ('a;b', \"col;x\", E'it\\'s;');"
    assert parts[2].strip() == "/* блок; комментарий */ SELECT 1;"
    assert parts[3].strip() == "хвост без точки с запятой"


def test_split_statements_empty_and_trailing():
    assert split_statements("") == []
    assert split_statements("select 1;") == ["select 1;"]
    assert split_statements("select 1;\n") == ["select 1;", "\n"]
