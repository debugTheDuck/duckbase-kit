"""Запросы, которые студия строит в браузере (core.mjs), выполняются на настоящем Postgres.

Часть проверок идёт через слой данных студии (`studio_db`) — тем же путём, что запрос из страницы.
"""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import asyncpg
import pytest

from duckbase import studio_db

BRIDGE = Path(__file__).parent / "js" / "build_sql.mjs"
NODE = shutil.which("node")
# На машине разработчика без Node тесты пропускаются; на CI отсутствие Node — провал, а не пропуск.
if NODE is None and os.environ.get("CI"):
    raise RuntimeError("На CI нет node: запросы студии остались бы непроверенными")
pytestmark = pytest.mark.skipif(NODE is None, reason="нет node")

NASTY = "первая строка\n-- вторая как комментарий\n   третья с отступом\\n и 'кавычкой' \"двойной\"\r\nконец  "


def build(*calls):
    """Вызывает функции core.mjs; возвращает их ответы. Ошибка функции — исключение с её текстом."""
    out = subprocess.run([NODE, str(BRIDGE)], input=json.dumps(calls), capture_output=True, text=True, check=True)
    answers = json.loads(out.stdout)
    for call, answer in zip(calls, answers, strict=True):
        if "error" in answer:
            raise ValueError(f"{call[0]}: {answer['error']}")
    return [a["ok"] for a in answers]


def build_one(*call):
    return build(list(call))[0]


def db(dsn: str, work):
    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            return await work(conn)
        finally:
            await conn.close()

    return asyncio.run(go())


def fetch(dsn: str, sql: str, *args):
    return db(dsn, lambda conn: conn.fetch(sql, *args))


def execute(dsn: str, sql: str):
    return db(dsn, lambda conn: conn.execute(sql))


def col(name, type_, **extra):
    return {"name": name, "type": type_, "nullable": True, **extra}


COLS = [
    col("id", "bigint"),
    col("body", "text"),
    col("price", "numeric"),
    col("ok", "boolean"),
    col("j", "json"),
    col("jb", "jsonb"),
    col("at", "timestamp with time zone"),
]


@pytest.fixture
def table(dsn):
    execute(
        dsn,
        "create table t (id bigint primary key, body text, price numeric, ok boolean, j json, jb jsonb, at timestamptz);"
        "create table keep (id int primary key);"
        "insert into keep values (1);",
    )
    db(
        dsn,
        lambda conn: conn.execute(
            "insert into t values (1, $1, 12.50, true, '{\"a\":1}', '{\"a\":1}', '2026-11-26 10:30+05'), "
            "(2, 'вторая', null, null, null, null, null), (3, 'третья', 1, false, '[]', '[]', null)",
            NASTY,
        ),
    )
    return dsn


def row(dsn, id_):
    (r,) = fetch(dsn, "select * from t where id = $1", id_)
    return r


def as_row(r):
    """Строка так, как её видит интерфейс: значения из ответа студии (json — текстом, время — ISO)."""
    return [r["id"], r["body"], None if r["price"] is None else str(r["price"]), r["ok"], r["j"], r["jb"], None]


# ---------- значения с переносами строк ----------


def test_a_multiline_value_is_written_whole_in_both_the_guard_and_the_new_value(table):
    new = "новое\n--значение\n  с отступом\\ и ' кавычкой\r\n"
    before = as_row(row(table, 1))
    sql = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": before, "list": [
        {"col": COLS[1], "was": NASTY, "now": new},
    ]})  # fmt: skip
    changed = fetch(table, sql)
    assert len(changed) == 1 and row(table, 1)["body"] == new


def test_a_value_shaped_like_an_injection_stays_a_value(table):
    attack = "x'\n--\n; drop table keep; --"
    before = as_row(row(table, 2))
    sql = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": before, "list": [
        {"col": COLS[1], "was": "вторая", "now": attack},
    ]})  # fmt: skip
    execute(table, (sql))  # простой протокол: несколько запросов в тексте выполнились бы
    assert row(table, 2)["body"] == attack
    assert fetch(table, "select count(*) as n from keep")[0]["n"] == 1
    # и то же значение как прежнее — в условии следующей правки
    sql = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": as_row(row(table, 2)), "list": [
        {"col": COLS[1], "was": attack, "now": "спокойное"},
    ]})  # fmt: skip
    execute(table, (sql))
    assert row(table, 2)["body"] == "спокойное"
    assert fetch(table, "select count(*) as n from keep")[0]["n"] == 1


def test_insert_keeps_every_character_of_a_multiline_value(table):
    sql = build_one("insertSQL", {"table": "t", "entries": [
        {"col": COLS[0], "value": "10"},
        {"col": COLS[1], "value": NASTY},
        {"col": COLS[5], "value": '{"текст":"строка\\nс переносом и \\\\ чертой"}'},
    ]})  # fmt: skip
    (new,) = fetch(table, (sql))
    assert new["body"] == NASTY
    assert json.loads(new["jb"]) == {"текст": "строка\nс переносом и \\ чертой"}


# ---------- условие «строку не меняли» ----------


def test_an_edit_of_a_row_changed_meanwhile_touches_nothing(table):
    before = as_row(row(table, 3))
    execute(table, "update t set body = 'изменили рядом' where id = 3")
    sql = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": before, "list": [
        {"col": COLS[1], "was": "третья", "now": "моя правка"},
    ]})  # fmt: skip
    assert fetch(table, (sql)) == []
    assert row(table, 3)["body"] == "изменили рядом"


def test_the_guard_works_for_every_kind_of_column(table):
    before = as_row(row(table, 1))
    sql = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": before, "list": [
        {"col": COLS[2], "was": "12.50", "now": "1 500,75"},
        {"col": COLS[3], "was": "true", "now": "false"},
        {"col": COLS[4], "was": '{"a":1}', "now": '{"a": 2}'},  # у типа json нет сравнения: условие идёт через jsonb
        {"col": COLS[5], "was": '{"a": 1}', "now": '{"b": [1, 2]}'},
        {"col": COLS[6], "was": "2026-11-26T10:30:00+05:00", "now": "2026-12-01 09:00+05"},
    ]})  # fmt: skip
    assert len(fetch(table, (sql))) == 1
    r = row(table, 1)
    assert str(r["price"]) == "1500.75" and r["ok"] is False
    assert json.loads(r["j"]) == {"a": 2} and json.loads(r["jb"]) == {"b": [1, 2]}
    assert r["at"].isoformat() == "2026-12-01T04:00:00+00:00"


def test_null_to_value_and_back(table):
    before = as_row(row(table, 2))
    to_value = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": before, "list": [
        {"col": COLS[2], "was": None, "now": "7"},
    ]})  # fmt: skip
    assert len(fetch(table, (to_value))) == 1 and row(table, 2)["price"] == 7
    assert fetch(table, (to_value)) == []  # второй раз условие «было пусто» уже не выполняется
    to_null = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": before, "list": [
        {"col": COLS[2], "was": "7", "now": None},
    ]})  # fmt: skip
    assert len(fetch(table, (to_null))) == 1 and row(table, 2)["price"] is None


# ---------- удаление ----------


def test_delete_one_and_many_rows_by_key(table):
    rows = [as_row(row(table, i)) for i in (1, 2, 3)]
    one = build_one("deleteSQL", {"table": "t", "cols": COLS, "pk": ["id"], "rows": rows[:1]})
    assert len(fetch(table, (one))) == 1
    assert fetch(table, (one)) == []  # записи уже нет: ноль строк, а не ошибка
    many = build_one("deleteSQL", {"table": "t", "cols": COLS, "pk": ["id"], "rows": rows})
    assert {r["id"] for r in fetch(table, (many))} == {2, 3}


def test_delete_by_a_composite_key_with_awkward_values(dsn):
    execute(dsn, "create table pairs (a text, b int, note text, primary key (a, b))")
    db(dsn, lambda c: c.execute("insert into pairs values ($1, 1, 'x'), ($1, 2, 'y'), ('b', 1, 'z')", "a'\n--x"))
    cols = [col("a", "text"), col("b", "integer"), col("note", "text")]
    sql = build_one(
        "deleteSQL", {"table": "pairs", "cols": cols, "pk": ["a", "b"], "rows": [["a'\n--x", 1, "x"], ["b", 1, "z"]]}
    )
    assert len(fetch(dsn, (sql))) == 2
    assert [r["note"] for r in fetch(dsn, "select note from pairs")] == ["y"]


# ---------- чтение ----------


def test_search_takes_percent_underscore_and_backslash_literally(dsn):
    execute(dsn, "create table s (id int primary key, v text)")
    db(dsn, lambda c: c.execute("insert into s values (1, $1), (2, '50 процентов'), (3, 'a_b'), (4, 'axb')", "50%\\x"))
    cols = [col("id", "integer"), col("v", "text")]
    for search, ids in (("50%", [1]), ("a_b", [3]), ("%\\", [1]), ("А_B", []), ("ПРОЦ", [2])):
        sql = build_one(
            "viewSQL", {"table": "s", "cols": cols, "search": search, "sort": "id", "dir": "ASC", "per": 50, "page": 1}
        )
        assert [r["id"] for r in fetch(dsn, (sql))] == ids, search


def test_the_view_query_pages_and_sorts(dsn):
    execute(dsn, "create table p (id int primary key); insert into p select generate_series(1, 7)")
    cols = [col("id", "integer")]
    sql = build_one(
        "viewSQL", {"table": "p", "cols": cols, "search": "", "sort": "id", "dir": "DESC", "per": 3, "page": 2}
    )
    assert [r["id"] for r in fetch(dsn, (sql))] == [4, 3, 2]
    # направление сортировки — только из двух слов: чужой текст в запрос не попадает
    sql = build_one(
        "viewSQL",
        {"table": "p", "cols": cols, "search": "", "sort": "id", "dir": "ASC; drop table p", "per": 3, "page": 1},
    )
    assert [r["id"] for r in fetch(dsn, (sql))] == [1, 2, 3]


# ---------- служебные запросы ----------


def test_the_primary_key_comes_from_the_catalog_in_key_order_without_included_columns(dsn):
    execute(
        dsn,
        "create table wide (a int, b int, c text, d text, primary key (b, a) include (c));"
        "create table nokey (a int unique not null);"
        'create table "Имя с ""кавычкой""" (id uuid primary key);',
    )
    for name, key in (("wide", ["b", "a"]), ("nokey", []), ('Имя с "кавычкой"', ["id"])):
        sql = build_one("pkSQL", name)
        assert "\n" not in sql
        assert [r["attname"] for r in fetch(dsn, sql)] == key, name


def test_flags_tell_identity_and_generated_columns(dsn):
    execute(
        dsn,
        "create table f (id bigint generated by default as identity primary key, n int, "
        "twice int generated always as (n * 2) stored)",
    )
    found = {r["column_name"]: (r["is_identity"], r["is_generated"]) for r in fetch(dsn, build_one("flagsSQL", "f"))}
    assert found == {"id": ("YES", "NEVER"), "n": ("NO", "NEVER"), "twice": ("NO", "ALWAYS")}


# ---------- устройство таблиц ----------


def test_create_table_then_add_and_alter_columns(dsn):
    create = build_one("createTableSQL", {"name": "visits", "withId": True, "withCreated": True, "columns": [
        {"name": "who", "type": "text", "required": True},
        {"name": "meta", "type": "jsonb", "required": False},
    ]})  # fmt: skip
    execute(dsn, (create))
    add = build(
        ["addColumnSQL", {"table": "visits", "name": "code", "type": "text", "nullable": False, "def": "007"}],
        ["addColumnSQL", {"table": "visits", "name": "n", "type": "integer", "nullable": True, "def": "007"}],
        ["addColumnSQL", {"table": "visits", "name": "seen", "type": "timestamptz", "nullable": True, "def": "now()"}],
        ["addColumnSQL", {"table": "visits", "name": "flag", "type": "boolean", "nullable": False, "def": "true"}],
    )
    for sql in add:
        execute(dsn, (sql))
    (r,) = fetch(dsn, "insert into visits (who) values ('a') returning *")
    # «007» в текстовой колонке остаётся текстом, в числовой — числом
    assert r["code"] == "007" and r["n"] == 7 and r["flag"] is True and r["seen"] is not None and r["id"] == 1
    who = {"name": "who", "type": "text", "nullable": False, "def": None}
    alter = build_one(
        "alterColumnSQL", {"table": "visits", "col": who, "name": "visitor", "nullable": True, "def": "гость"}
    )
    assert "BEGIN" not in alter and "COMMIT" not in alter
    execute(dsn, (alter))
    (r,) = fetch(dsn, "insert into visits default values returning *")
    assert r["visitor"] == "гость"


def test_a_failed_column_change_applies_none_of_its_statements(dsn):
    execute(dsn, "create table c (id int primary key, v text); insert into c values (1, null)")
    v = {"name": "v", "type": "text", "nullable": True, "def": None}
    sql = build_one("alterColumnSQL", {"table": "c", "col": v, "name": "value", "nullable": False, "def": "x"})
    assert sql.count(";") == 2
    with pytest.raises(asyncpg.PostgresError):
        execute(dsn, (sql))  # SET NOT NULL не проходит: в колонке есть пустое значение
    (r,) = fetch(
        dsn,
        "select column_name, column_default from information_schema.columns where table_name = 'c' and column_name <> 'id'",
    )
    assert r["column_name"] == "v" and r["column_default"] is None  # ни переименования, ни значения по умолчанию
    assert fetch(dsn, "select 1 as one")[0]["one"] == 1  # соединение не осталось в оборванной транзакции


def test_rename_table_and_drop_column(dsn):
    execute(dsn, "create table old_name (id int primary key, extra text)")
    execute(dsn, build_one("dropColumnSQL", {"table": "old_name", "name": "extra"}))
    execute(dsn, build_one("renameTableSQL", {"old": "old_name", "name": "new_name"}))
    assert [
        r["column_name"]
        for r in fetch(dsn, "select column_name from information_schema.columns where table_name = 'new_name'")
    ] == ["id"]


def test_builders_refuse_what_would_not_be_one_statement():
    for call in (
        ["addColumnSQL", {"table": "t", "name": "n", "type": "int); drop table t; --", "nullable": True, "def": ""}],
        ["addColumnSQL", {"table": "t", "name": "n; drop table t", "type": "text", "nullable": True, "def": ""}],
        ["renameTableSQL", {"old": "t", "name": 't"; drop table t; --'}],
        [
            "updateSQL",
            {"table": "t", "cols": COLS, "pk": [], "row": [1], "list": [{"col": COLS[1], "was": "a", "now": "b"}]},
        ],
        ["deleteSQL", {"table": "t", "cols": COLS, "pk": ["id"], "rows": [[None]]}],
        ["qi", "a\nb"],
    ):
        with pytest.raises(ValueError):
            build(call)


# ---------- через слой данных студии ----------


@pytest.fixture
def studio_query(dsn):
    db = studio_db.StudioDB(dsn)
    yield lambda text: json.loads(db.query(text))
    db.close()


def test_through_the_studio_a_multiline_value_is_written_whole_and_rows_are_counted(table, studio_query):
    new = "новое\n--значение\n  с отступом\\ и ' кавычкой"
    before = as_row(row(table, 1))
    spec = {
        "table": "t",
        "cols": COLS,
        "pk": ["id"],
        "row": before,
        "list": [{"col": COLS[1], "was": NASTY, "now": new}],
    }
    sql = build_one("updateSQL", spec)
    answer = studio_query(sql)
    assert build_one("affected", answer) == 1 and row(table, 1)["body"] == new
    # та же правка второй раз: прежнее значение уже другое — затронуто ноль строк, и студия это видит
    assert build_one("affected", studio_query(sql)) == 0
    rows = [as_row(row(table, i)) for i in (2, 3)]
    gone = studio_query(build_one("deleteSQL", {"table": "t", "cols": COLS, "pk": ["id"], "rows": rows}))
    assert build_one("affected", gone) == 2
    again = studio_query(build_one("deleteSQL", {"table": "t", "cols": COLS, "pk": ["id"], "rows": rows}))
    assert build_one("affected", again) == 0


def test_through_the_studio_a_value_typed_across_lines_with_a_comment_line_stays_whole(table, studio_query):
    # раньше pgweb обрезал строки и выбрасывал строки с «--» до выполнения; теперь текст доходит как есть
    value = "a\n--b\n   c  "
    assert studio_query("select '" + value + "' as v")["rows"] == [[value]]
    assert studio_query("select length('a\n   b') as n")["rows"] == [[6]]
    assert studio_query("select " + build_one("ql", value) + " as v")["rows"] == [[value]]


def test_the_rows_a_studio_edit_starts_from_go_back_into_its_guard(table, studio_query):
    # значения из ответа студии (время с поясом, numeric, json текстом) подходят в условие «строку не меняли»
    shown = studio_query("select * from t where id = 1")["rows"][0]
    cols = [c["name"] for c in COLS]
    assert shown[cols.index("at")] == "2026-11-26T05:30:00+00:00" and shown[cols.index("price")] == "12.50"
    sql = build_one("updateSQL", {"table": "t", "cols": COLS, "pk": ["id"], "row": shown, "list": [
        {"col": COLS[2], "was": shown[2], "now": "13"},
        {"col": COLS[4], "was": shown[4], "now": '{"a": 3}'},
        {"col": COLS[6], "was": shown[6], "now": "2026-12-01 09:00+05"},
    ]})  # fmt: skip
    assert build_one("affected", studio_query(sql)) == 1
