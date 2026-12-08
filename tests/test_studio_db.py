"""Свой слой данных студии: запросы к Postgres напрямую и значения в том виде, в каком их показывает интерфейс."""

import asyncio
import datetime as dt
import json
import time
import uuid
from decimal import Decimal

import asyncpg
import pytest

from duckbase import studio_db


def sql(dsn: str, text: str) -> None:
    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(text)
        finally:
            await conn.close()

    asyncio.run(go())


@pytest.fixture
def make_db(dsn):
    made = []

    def make(**kw):
        db = studio_db.StudioDB(kw.pop("dsn", dsn), **kw)
        made.append(db)
        return db

    yield make
    for db in made:
        db.close()


@pytest.fixture
def db(make_db):
    return make_db()


def js(raw: bytes):
    return json.loads(raw.decode())


# ---------- значения ----------


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (None, None),
        (True, True),
        (7, 7),
        (1.5, 1.5),
        (float("nan"), "NaN"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (Decimal("12.50"), "12.50"),
        ("текст", "текст"),
        (dt.datetime(2026, 11, 26, 5, 30, tzinfo=dt.UTC), "2026-11-26T05:30:00+00:00"),
        (dt.datetime(2026, 11, 26, 10, 30), "2026-11-26T10:30:00"),  # время без пояса — без буквы Z
        (dt.date(2026, 11, 26), "2026-11-26"),
        (dt.time(10, 30), "10:30:00"),
        (b"\x00\xffab", "\\x00ff6162"),
        (uuid.UUID(int=1), "00000000-0000-0000-0000-000000000001"),
        ([1, None, 3], "{1,NULL,3}"),
        (["a b", "", "NULL", 'к"в', "x\\y", "{}", "plain"], '{"a b","","NULL","к\\"в","x\\\\y","{}",plain}'),
        ([[1, 2], [3, 4]], "{{1,2},{3,4}}"),
        ([True, False], "{t,f}"),
        ([], "{}"),
    ],
)
def test_values_are_encoded_the_way_the_interface_shows_them(value, shown):
    assert studio_db.encode(value) == shown


def test_every_column_type_comes_back_readable(db, dsn):
    sql(
        dsn,
        "create table v (i int, b bigint, n numeric, r real, d double precision, ok boolean, t text, "
        "j json, jb jsonb, ts timestamp, tz timestamptz, day date, tm time, u uuid, raw bytea, arr int[], "
        "tags text[], span interval, ip inet, nothing text);"
        "insert into v values (1, 9007199254740993, 12.50, 1.5, 0.1, true, 'а\nб', '{\"a\": 1}', '{\"a\": 1}', "
        "'2026-11-26 10:30', '2026-11-26 10:30+05', '2026-11-26', '10:30', "
        "'00000000-0000-0000-0000-000000000001', '\\x00ff', '{1,2}', '{\"a b\",c}', '1 day 02:00', "
        "'10.0.0.1/24', null)",
    )
    res = js(db.query("select * from v"))
    assert res["columns"][:3] == ["i", "b", "n"]
    (row,) = res["rows"]
    assert row == [
        1,
        9007199254740993,
        "12.50",
        1.5,
        0.1,
        True,
        "а\nб",
        '{"a": 1}',  # json — текстом, как записан: большие числа внутри не теряют точность в браузере
        '{"a": 1}',
        "2026-11-26T10:30:00",
        "2026-11-26T05:30:00+00:00",
        "2026-11-26",
        "10:30:00",
        "00000000-0000-0000-0000-000000000001",
        "\\x00ff",
        "{1,2}",  # массив — записью Postgres: её же студия подставит обратно в условие правки
        '{"a b",c}',
        "1 day 02:00:00",
        "10.0.0.1/24",
        None,
    ]


def test_an_array_value_goes_back_into_postgres_as_is(db, dsn):
    sql(
        dsn,
        "create table a (id int primary key, tags text[]); insert into a values (1, array['a b', '', 'NULL', 'к\"в'])",
    )
    (shown,) = js(db.query("select tags from a"))["rows"][0]
    assert js(db.query(f"select count(*) from a where tags = '{shown}'"))["rows"] == [[1]]


# ---------- запросы ----------


def test_a_value_with_a_newline_and_a_comment_line_goes_through_unchanged(db, dsn):
    sql(dsn, "create table notes (id int primary key, body text)")
    value = "первая\n-- вторая как комментарий\n   третья с отступом"
    text = "insert into notes values (1, '" + value + "')\nreturning body"
    assert js(db.query(text))["rows"] == [[value]]
    assert js(db.query("select body from notes"))["rows"] == [[value]]


def test_dml_without_returning_reports_rows_affected(db, dsn):
    sql(dsn, "create table p (id int); insert into p select generate_series(1, 5)")
    assert js(db.query("update p set id = id + 1 where id > 2")) | {"stats": None} == {
        "columns": ["Rows Affected"],
        "rows": [[3]],
        "stats": None,
    }
    assert js(db.query("delete from p where id > 100"))["rows"] == [[0]]
    assert js(db.query("create table q (id int)"))["rows"] == [[0]]


def test_dml_with_returning_gives_the_rows(db, dsn):
    sql(dsn, "create table p (id int primary key, v text)")
    res = js(db.query("insert into p values (1, 'a'), (2, 'b') returning *"))
    assert res["columns"] == ["id", "v"] and res["rows"] == [[1, "a"], [2, "b"]]


def test_a_script_of_several_statements_runs_whole_or_not_at_all(db, dsn):
    res = js(db.query("create table s (id int primary key);\ninsert into s values (1);\ninsert into s values (2);"))
    assert res["columns"] == ["Rows Affected"]
    assert js(db.query("select count(*) from s"))["rows"] == [[2]]
    with pytest.raises(asyncpg.PostgresError):
        db.query("insert into s values (3); insert into s values (1);")
    assert js(db.query("select count(*) from s"))["rows"] == [[2]]  # первая вставка откатилась вместе со второй


def test_a_syntax_error_comes_back_as_a_database_error(db):
    with pytest.raises(asyncpg.PostgresSyntaxError):
        db.query("selec 1")


def test_a_query_that_runs_too_long_is_cancelled_and_the_connection_stays_usable(make_db):
    db = make_db(timeout=0.5)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        db.query("select pg_sleep(5)")
    assert time.monotonic() - started < 4
    assert js(db.query("select 1"))["rows"] == [[1]]


def test_an_oversized_answer_is_refused_and_a_write_with_returning_is_rolled_back(make_db, dsn, monkeypatch):
    monkeypatch.setattr(studio_db, "MAX_ANSWER", 2000)
    db = make_db()
    sql(dsn, "create table big (id int, v text)")
    with pytest.raises(studio_db.AnswerTooBig):
        db.query("select repeat('x', 100) from generate_series(1, 100)")
    with pytest.raises(studio_db.AnswerTooBig):
        db.query("insert into big select g, repeat('x', 100) from generate_series(1, 100) g returning *")
    assert js(db.query("select count(*) from big"))["rows"] == [[0]]


def test_the_session_is_utc_and_named(db):
    res = js(db.query("select current_setting('timezone'), current_setting('application_name')"))
    assert res["rows"] == [["UTC", "duckbase studio"]]


def test_session_settings_do_not_leak_into_the_next_query(db):
    db.query("set statement_timeout = 1")
    assert js(db.query("show statement_timeout"))["rows"] != [["1ms"]]


# ---------- служебные вызовы, которыми пользуется интерфейс ----------


def test_connection_names_database_role_and_version(db, dsn):
    info = db.connection()
    assert info["current_database"] == dsn.rsplit("/", 1)[1]
    assert info["current_user"] == "duck" and "PostgreSQL" in info["version"]


def test_objects_lists_tables_and_views_by_schema(db, dsn):
    sql(
        dsn,
        "create table b_t (id int); create table a_t (id int); create view v as select 1;"
        "create table part (id int) partition by range (id);"
        "create schema other; create table other.x (id int)",
    )
    objects = db.objects()
    assert [t["name"] for t in objects["public"]["table"]] == ["a_t", "b_t", "part"]
    assert [t["name"] for t in objects["public"]["view"]] == ["v"]
    assert [t["name"] for t in objects["other"]["table"]] == ["x"]
    assert "pg_catalog" not in objects and "information_schema" not in objects


def test_table_columns_come_in_order_with_defaults_and_comments(db, dsn):
    sql(
        dsn,
        "create table t (id bigint generated by default as identity primary key, gone int, "
        "name text not null default 'x', at timestamptz);"
        "alter table t drop column gone; comment on column t.at is 'когда'",
    )
    res = js(db.table_columns("t"))
    assert res["columns"][:3] == ["column_name", "data_type", "is_nullable"] and len(res["columns"]) == 7
    assert [(r[0], r[1], r[2]) for r in res["rows"]] == [
        ("id", "bigint", "NO"),
        ("name", "text", "NO"),
        ("at", "timestamp with time zone", "YES"),
    ]
    assert res["rows"][1][5] == "'x'::text" and res["rows"][2][6] == "когда"


def test_table_rows_page_sort_filter_and_count(db, dsn):
    sql(
        dsn,
        'create table "Имя ""т""" (id int primary key, v text); insert into "Имя ""т""" select g, g::text from generate_series(1, 7) g',
    )
    name = 'Имя "т"'
    res = js(db.table_rows(name, limit=3, offset=3, sort_column="id", sort_order="DESC"))
    assert res["columns"] == ["id", "v"] and res["rows"] == [[4, "4"], [3, "3"], [2, "2"]]
    assert res["pagination"]["rows_count"] == 7
    res = js(db.table_rows(name, limit=50, offset=0, where='"v"::text ILIKE \'%5%\' OR "id" = 1', sort_column="id"))
    assert res["rows"] == [[1, "1"], [5, "5"]] and res["pagination"]["rows_count"] == 2


def test_table_rows_refuse_a_strange_sort_order(db, dsn):
    sql(dsn, "create table t (id int)")
    with pytest.raises(ValueError):
        db.table_rows("t", limit=10, offset=0, sort_column="id", sort_order="ASC; drop table t")


def test_table_info_indexes_and_constraints(db, dsn):
    sql(dsn, "create table t (id int primary key, email text unique, n int check (n > 0)); create index t_n on t (n)")
    info = db.table_info("t")
    assert set(info) >= {"data_size", "index_size", "total_size", "rows_count"}
    assert isinstance(info["total_size"], str) and info["total_size"].split()[1] in ("bytes", "kB", "MB")
    idx = js(db.table_indexes("t"))
    assert sorted(r[0] for r in idx["rows"]) == ["t_email_key", "t_n", "t_pkey"]
    assert all(r[1].split()[1] in ("bytes", "kB") and r[2].startswith("CREATE") for r in idx["rows"])
    cons = js(db.table_constraints("t"))
    assert {r[0] for r in cons["rows"]} == {"t_pkey", "t_email_key", "t_n_check"}
    assert any(r[1] == "PRIMARY KEY (id)" for r in cons["rows"])


def test_an_unknown_table_is_a_database_error(db):
    with pytest.raises(asyncpg.PostgresError):
        db.table_info("нет_такой")


# ---------- только чтение ----------


def test_readonly_refuses_writes_in_every_form_and_reads_work(make_db, dsn):
    sql(dsn, "create table t (id int); insert into t values (1); create sequence s")
    db = make_db(readonly=True)
    assert js(db.query("select count(*) from t"))["rows"] == [[1]]
    for attempt in (
        "insert into t values (2)",
        "insert into t values (2) returning id",
        "with x as (insert into t values (2) returning id) select * from x",
        "create table u (id int)",
        "select nextval('s')",
    ):
        with pytest.raises(asyncpg.PostgresError):
            db.query(attempt)
    # обход через смену режима: отдельной командой и в одном тексте с записью
    db.query("set default_transaction_read_only = off")
    db.query("set session characteristics as transaction read write")
    with pytest.raises(asyncpg.exceptions.ReadOnlySQLTransactionError):
        db.query("insert into t values (2)")
    for script in (
        "set transaction_read_only = off; insert into t values (2);",
        "begin read write; insert into t values (2); commit;",
        "commit; insert into t values (2);",
    ):
        with pytest.raises((asyncpg.PostgresError, studio_db.Refused)):
            db.query(script)
    with pytest.raises(asyncpg.PostgresError):
        db.table_rows("t", limit=10, offset=0, where="nextval('s') > 0")
    assert js(db.query("select count(*) from t"))["rows"] == [[1]]


def test_a_database_that_does_not_answer_is_a_clear_error(make_db):
    db = make_db(dsn="postgresql://duck@127.0.0.1:9/nope", timeout=3)
    with pytest.raises(studio_db.Unreachable):
        db.connection()


def test_statements_that_refuse_a_transaction_block_still_run(db, dsn):
    sql(dsn, "create table t (id int)")
    assert js(db.query("vacuum t"))["columns"] == ["Rows Affected"]
    assert js(db.query("create index concurrently t_id on t (id)"))["rows"] == [[0]]
    with pytest.raises(studio_db.Refused, match="не сохранены"):
        db.query("begin")  # открытая транзакция не переходит в следующий запрос и не выдаётся за успех
    assert js(db.query("select 1"))["rows"] == [[1]]


# ---------- после проверки 02.12 ----------


def test_numeric_without_scale_comes_back_as_postgres_text_not_scientific(db, dsn):
    # цены курсов: 2 900 000 сум в numeric без масштаба — раньше приходило «2.90E+6»
    sql(dsn, "create table p (a numeric, b numeric(12,2)); insert into p values (2900000, 10000), (0.00000001, 1.5)")
    rows = js(db.query("select a, b from p order by a desc"))["rows"]
    assert rows == [["2900000", "10000.00"], ["0.00000001", "1.50"]]


def test_begin_without_commit_is_refused_and_nothing_is_saved(db, dsn):
    sql(dsn, "create table t (id int)")
    with pytest.raises(studio_db.Refused, match="не сохранены"):
        db.query("begin; insert into t values (100)")
    assert js(db.query("select count(*) from t"))["rows"] == [[0]]
    js(db.query("begin; insert into t values (100); commit"))
    assert js(db.query("select count(*) from t"))["rows"] == [[1]]


def test_set_role_does_not_outlive_the_request(make_db, dsn):
    sql(dsn, "create role studio_other_role; grant studio_other_role to current_user")
    try:
        db = make_db(max_size=1)
        me = js(db.query("select current_user"))["rows"][0][0]
        db.query("set role studio_other_role")
        assert js(db.query("select current_user"))["rows"] == [[me]]
    finally:
        sql(dsn, "drop role studio_other_role")


@pytest.mark.parametrize(
    "attempt",
    [
        "cluster t using t_pkey",
        "reindex table t",
        "analyze t",
        "lock table t in access exclusive mode",
        "notify chan",
        "listen chan",
        "/* комментарий */  Lock t",
        "select pg_notify('chan', 'x')",
        "select pg_advisory_lock(42)",
        "select pg_terminate_backend(pg_backend_pid())",
        "select pg_cancel_backend(1)",
        "select * from t where pg_terminate_backend(1)",
    ],
)
def test_readonly_refuses_statements_with_side_effects_postgres_allows(make_db, dsn, attempt):
    sql(dsn, "create table if not exists t (id int primary key)")
    db = make_db(readonly=True)
    with pytest.raises(studio_db.Refused, match="только чтения"):
        db.query(attempt)


def test_readonly_where_filter_cannot_call_side_effect_functions(make_db, dsn):
    sql(dsn, "create table t (id int)")
    db = make_db(readonly=True)
    with pytest.raises(studio_db.Refused, match="только чтения"):
        db.table_rows("t", limit=10, offset=0, where="pg_terminate_backend(1)")
    # обычные слова, похожие на запрещённые, — не повод отказать
    assert js(db.query("select 'lock' as analyze_note"))["rows"] == [["lock"]]
