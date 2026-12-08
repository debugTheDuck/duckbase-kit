"""compile() без базы: формы SQL, кавычки, параметры, отказы."""

import pytest

from duckbase.errors import APIError
from duckbase.filters import Cond, Group
from duckbase.query import QueryBuilder, QueryState, compile
from duckbase.schema import Table

T = Table(
    "public",
    "users",
    {
        "id": "bigint",
        "name": "text",
        "type": "text",
        "paid_at": "timestamp with time zone",
        "is_active": "boolean",
        "u": "uuid",
    },
    ("id",),
)

AGG = "SELECT coalesce(json_agg(row_to_json(__dkb)), '[]')::text FROM "


def state(verb, *, cols="*", conds=(), order=(), limit=None, offset=None, payload=None, count=None, **kw):
    """Собирает QueryState для теста."""
    return QueryState(
        verb=verb,
        columns=cols,
        count=count,
        payload=payload,
        conds=list(conds),
        order=list(order),
        limit=limit,
        offset=offset,
        **kw,
    )


def test_select_eq_limit():
    sql, args = compile(state("select", cols="*", conds=[Cond("id", "eq", "42")], limit=1), T)
    assert sql == (
        "SELECT coalesce(json_agg(row_to_json(__dkb)), '[]')::text FROM "
        '(SELECT * FROM "public"."users" WHERE "id" = $1::text::bigint LIMIT 1) __dkb'
    )
    assert args == ["42"]


def test_reserved_and_alias_like_column_names_are_quoted():
    sql, _ = compile(state("select", cols="type, u", order=[("type", False, None)]), T)
    assert 'SELECT "type", "u" FROM' in sql and 'ORDER BY "type" ASC' in sql


def test_or_group_and_not_is_null():
    sql, args = compile(
        state(
            "select",
            conds=[
                Group("or", (Cond("name", "ilike", "%x%"), Cond("id", "eq", "7"))),
                Cond("paid_at", "is", None, negate=True),
            ],
        ),
        T,
    )
    assert 'WHERE ("name" ILIKE $1::text OR "id" = $2::text::bigint) AND NOT ("paid_at" IS NULL)' in sql
    assert args == ["%x%", "7"]


def test_in_uses_array_param():
    sql, args = compile(state("select", conds=[Cond("id", "in", ("1", "2"))]), T)
    assert '"id" = ANY($1::text[]::bigint[])' in sql and args == [["1", "2"]]


def test_range_is_offset_limit():
    assert compile(state("select", offset=1000, limit=1000), T)[0].endswith("LIMIT 1000 OFFSET 1000) __dkb")


def test_user_text_never_reaches_sql():
    evil = "x'); drop table users; --"
    sql, args = compile(state("select", conds=[Cond("name", "ilike", f"%{evil}%")]), T)
    assert "drop table" not in sql and args == [f"%{evil}%"]


@pytest.mark.parametrize("verb", ["update", "delete"])
def test_write_without_filter_is_refused(verb):
    with pytest.raises(APIError) as e:
        compile(state(verb, payload={"name": "x"}), T)
    assert e.value.code == "21000"


def test_unknown_column_in_filter_order_select_payload():
    for st in (
        state("select", conds=[Cond("nope", "eq", "1")]),
        state("select", order=[("nope", False, None)]),
        state("select", cols="nope"),
        state("insert", payload=[{"nope": 1}]),
    ):
        with pytest.raises(APIError) as e:
            compile(st, T)
        assert e.value.code == "42703"


def test_embedding_in_select_is_loud():
    with pytest.raises(NotImplementedError):
        compile(state("select", cols="id, courses(name)"), T)


@pytest.mark.parametrize("cols", ["id, name:full_name", "id::text", "u->x", "courses!inner(id)"])
def test_aliases_casts_json_paths_in_select_are_loud(cols):
    with pytest.raises(NotImplementedError):
        compile(state("select", cols=cols), T)


def test_operators_and_order_modifiers():
    sql, args = compile(
        state(
            "select",
            conds=[
                Cond("id", "neq", "1"),
                Cond("id", "gt", "2"),
                Cond("id", "gte", "3"),
                Cond("id", "lt", "4"),
                Cond("id", "lte", "5"),
                Cond("name", "like", "a%"),
                Cond("is_active", "is", "true"),
                Cond("is_active", "is", "false"),
            ],
            order=[("name", True, True), ("id", False, False)],
        ),
        T,
    )
    assert (
        'WHERE "id" <> $1::text::bigint AND "id" > $2::text::bigint AND "id" >= $3::text::bigint '
        'AND "id" < $4::text::bigint AND "id" <= $5::text::bigint AND "name" LIKE $6::text '
        'AND "is_active" IS TRUE AND "is_active" IS FALSE ORDER BY "name" DESC NULLS FIRST, "id" ASC NULLS LAST'
    ) in sql
    assert args == ["1", "2", "3", "4", "5", "a%"]


def test_negated_group_nested():
    sql, _ = compile(
        state(
            "select",
            conds=[
                Group("or", (Cond("id", "eq", "1"), Group("and", (Cond("id", "eq", "2"), Cond("u", "is", None)))), True)
            ],
        ),
        T,
    )
    assert 'WHERE NOT ("id" = $1::text::bigint OR ("id" = $2::text::bigint AND "u" IS NULL))' in sql


def test_count_exact_adds_second_column_with_same_filter():
    sql, args = compile(state("select", cols="id", conds=[Cond("id", "gt", "1")], limit=1, count="exact"), T)
    assert sql == (
        AGG.replace(" FROM ", ', (SELECT count(*) FROM "public"."users" WHERE "id" > $1::text::bigint) FROM ')
        + '(SELECT "id" FROM "public"."users" WHERE "id" > $1::text::bigint LIMIT 1) __dkb'
    )
    assert args == ["1"]


@pytest.mark.parametrize("count", ["planned", "estimated"])
def test_other_count_is_not_implemented(count):
    with pytest.raises(NotImplementedError):
        compile(state("select", count=count), T)


def test_insert_shape_and_json_arg():
    sql, args = compile(state("insert", payload=[{"name": "Иван", "type": "x"}]), T)
    assert sql == (
        'WITH __dkb AS (INSERT INTO "public"."users" ("name", "type") SELECT "name", "type" '
        'FROM json_populate_recordset(null::"public"."users", $1::json) RETURNING *) ' + AGG + "__dkb"
    )
    assert args == ['[{"name": "Иван", "type": "x"}]']


def test_insert_empty_dict_is_default_values():
    sql, args = compile(state("insert", payload=[{}]), T)
    assert sql == 'WITH __dkb AS (INSERT INTO "public"."users" DEFAULT VALUES RETURNING *) ' + AGG + "__dkb"
    assert args == []


def test_insert_empty_list_runs_no_query():
    assert compile(state("insert", payload=[]), T) == ("", [])


def test_bulk_insert_with_different_keys_is_pgrst102():
    with pytest.raises(APIError) as e:
        compile(state("insert", payload=[{"name": "a"}, {"name": "b", "type": "t"}]), T)
    assert e.value.code == "PGRST102"


def test_upsert_on_conflict_updates_other_keys():
    sql, _ = compile(state("upsert", payload=[{"id": 1, "name": "a", "type": "t"}]), T)
    assert sql.startswith('WITH __dkb AS (INSERT INTO "public"."users" ("id", "name", "type") SELECT ')
    assert 'ON CONFLICT ("id") DO UPDATE SET "name" = EXCLUDED."name", "type" = EXCLUDED."type" RETURNING *)' in sql
    sql, _ = compile(state("upsert", payload=[{"name": "a", "type": "t"}], on_conflict="name, type"), T)
    # только колонки ключа: строка возвращается (как PostgREST с merge-duplicates), а не теряется в DO NOTHING
    assert (
        'ON CONFLICT ("name", "type") DO UPDATE SET "name" = EXCLUDED."name", "type" = EXCLUDED."type" RETURNING *)'
        in sql
    )
    sql, _ = compile(state("upsert", payload=[{"id": 1, "name": "a"}], ignore_duplicates=True), T)
    assert 'ON CONFLICT ("id") DO NOTHING RETURNING *)' in sql


def test_upsert_without_target_on_table_without_pk_is_refused():
    t = Table("public", "log", {"a": "text"}, ())
    with pytest.raises(APIError) as e:
        compile(state("upsert", payload=[{"a": "x"}]), t)
    assert e.value.code == "42P10"


def test_update_shape_params_after_payload():
    sql, args = compile(state("update", payload={"name": "x", "type": "t"}, conds=[Cond("id", "eq", "5")]), T)
    assert sql == (
        'WITH __dkb AS (UPDATE "public"."users" SET ("name", "type") = (SELECT "name", "type" '
        'FROM json_populate_record(null::"public"."users", $1::json)) WHERE "id" = $2::text::bigint RETURNING *) '
        + AGG
        + "__dkb"
    )
    assert args == ['{"name": "x", "type": "t"}', "5"]


def test_update_empty_dict_runs_no_query():
    assert compile(state("update", payload={}, conds=[Cond("id", "eq", "5")]), T) == ("", [])


def test_delete_shape():
    sql, args = compile(state("delete", conds=[Cond("id", "eq", "5")]), T)
    assert sql == (
        'WITH __dkb AS (DELETE FROM "public"."users" WHERE "id" = $1::text::bigint RETURNING *) ' + AGG + "__dkb"
    )
    assert args == ["5"]


def test_no_verb_is_pgrst100():
    with pytest.raises(APIError) as e:
        compile(state(None), T)
    assert e.value.code == "PGRST100"


def test_double_quote_in_identifier_is_doubled():
    t = Table("my schema", 'we"ird', {'c"ol': "text"}, ())
    sql, _ = compile(state("select", cols='c"ol'), t)
    assert 'SELECT "c""ol" FROM "my schema"."we""ird"' in sql


def test_modifiers_and_filters_where_they_do_not_apply_are_loud():
    with pytest.raises(NotImplementedError):
        compile(state("update", payload={"name": "x"}, conds=[Cond("id", "eq", "1")], limit=1), T)
    with pytest.raises(NotImplementedError):
        compile(state("insert", payload=[{"name": "x"}], conds=[Cond("id", "eq", "1")]), T)


def test_json_path_column_in_filter_is_loud():
    with pytest.raises(NotImplementedError):
        compile(state("select", conds=[Cond("u->>x", "eq", "1")]), T)


def test_select_with_several_arguments_or_none():
    def cols(*args):
        return compile(QueryBuilder(None, "users").select(*args)._state, T)[0]

    assert 'SELECT "id", "name" FROM "public"."users"' in cols("id", "name")
    assert cols() == cols("*") and 'SELECT * FROM "public"."users"' in cols()
    assert cols("id, name") == cols("id", "name")


def test_filter_casts_to_type_without_typmod():
    t = Table(
        "public",
        "tm",
        {"code": "character varying(3)", "amt": "numeric(10,2)", "id": "bigint"},
        ("id",),
        {"code": "character varying", "amt": "numeric"},
    )
    sql, _ = compile(
        state("select", conds=[Cond("code", "eq", "x"), Cond("amt", "in", ("1",)), Cond("id", "eq", "1")]), t
    )
    assert '"code" = $1::text::character varying AND "amt" = ANY($2::text[]::numeric[])' in sql
    assert '"id" = $3::text::bigint' in sql  # нет в cast_types — берётся column_type
