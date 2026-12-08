import pytest

from duckbase.errors import APIError
from duckbase.filters import Cond, Group, parse_logic, parse_operand


def test_search_expression_with_two_ilike():
    assert parse_logic("name.ilike.%иван%,phone.ilike.%1234567") == (
        Cond("name", "ilike", "%иван%"),
        Cond("phone", "ilike", "%1234567"),
    )


def test_eq_number_and_like_with_percent_inside():
    assert parse_logic("student_id.eq.42,phone.ilike.%9%0%1") == (
        Cond("student_id", "eq", "42"),
        Cond("phone", "ilike", "%9%0%1"),
    )


def test_value_keeps_dots_and_spaces():
    assert parse_logic("name.ilike.%a.b c%") == (Cond("name", "ilike", "%a.b c%"),)


def test_quoted_value_with_comma_and_paren():
    assert parse_logic('name.eq."a,b(c)",x.eq.1') == (Cond("name", "eq", "a,b(c)"), Cond("x", "eq", "1"))


def test_in_list_not_and_nested_group():
    assert parse_logic('id.in.(1,2,"x,y"),not.and(a.gt.1,b.is.null),c.not.is.null') == (
        Cond("id", "in", ("1", "2", "x,y")),
        Group("and", (Cond("a", "gt", "1"), Cond("b", "is", None)), negate=True),
        Cond("c", "is", None, negate=True),
    )


def test_star_is_wildcard_in_like():
    assert parse_logic("name.like.a*") == (Cond("name", "like", "a%"),)


def test_parse_operand():
    assert parse_operand("paid_at", "not.is.null") == Cond("paid_at", "is", None, negate=True)


def test_parse_operand_in_and_ilike():
    assert parse_operand("id", "in.(1,2)") == Cond("id", "in", ("1", "2"))
    assert parse_operand("n", "ilike.%x%") == Cond("n", "ilike", "%x%")


def test_is_booleans_and_nested_groups():
    assert parse_logic("a.is.true,or(b.is.false,and(c.eq.1,d.eq.2))") == (
        Cond("a", "is", "true"),
        Group("or", (Cond("b", "is", "false"), Group("and", (Cond("c", "eq", "1"), Cond("d", "eq", "2"))))),
    )


def test_escapes_in_quotes_and_stray_quote_in_plain_value():
    assert parse_logic(r'a.eq."x\"y\\z"') == (Cond("a", "eq", 'x"y\\z'),)
    assert parse_logic('a.ilike.%"x%,b.eq.1') == (Cond("a", "ilike", '%"x%'), Cond("b", "eq", "1"))


def test_empty_in_list():
    assert parse_logic("id.in.()") == (Cond("id", "in", ()),)


@pytest.mark.parametrize("expr", ["name.fts.x", "data->>k.eq.1", "a.cs.{1}", "a.is.maybe"])
def test_unsupported_is_loud(expr):
    with pytest.raises(NotImplementedError) as e:
        parse_logic(expr)
    assert expr.split(".")[1] in str(e.value) or "->" in str(e.value)


@pytest.mark.parametrize(
    "expr", ["", "name", "name.eq", "and(a.eq.1", 'a.eq."x', "a.eq.1,", "a.eq.1)", "and()", "a.in.1"]
)
def test_malformed_is_api_error(expr):
    with pytest.raises(APIError) as e:
        parse_logic(expr)
    assert e.value.code == "PGRST100"


@pytest.mark.parametrize("expr", ["a.like(any).{x,y}", "a.plfts(english).x", "a.ilike(all).{x}", "a.fts(english).x"])
def test_operator_with_modifier_is_loud_not_api_error(expr):
    with pytest.raises(NotImplementedError) as e:
        parse_logic(expr)
    assert expr.split(".")[1] in str(e.value)


def test_dotted_column_message_names_related_tables():
    with pytest.raises(NotImplementedError) as e:
        parse_logic("rel.col.eq.1")
    assert "связан" in str(e.value)


def test_parse_operand_allows_parens_and_quotes_in_plain_value():
    assert parse_operand("n", "eq.a(b") == Cond("n", "eq", "a(b")
    assert parse_operand("n", "ilike.%(90%") == Cond("n", "ilike", "%(90%")
    assert parse_operand("n", "eq.a,b") == Cond("n", "eq", "a,b")


def test_unsupported_operator_not_hidden_by_paren_in_operand():
    with pytest.raises(NotImplementedError):
        parse_operand("n", "fts.x(")


def test_quote_inside_plain_value_is_literal():
    assert parse_logic('a.ilike.%1."5%') == (Cond("a", "ilike", '%1."5%'),)


def test_stray_quotes_do_not_swallow_next_element():
    assert parse_logic('a.ilike.%v."x,b.eq."z"') == (Cond("a", "ilike", '%v."x'), Cond("b", "eq", "z"))


@pytest.mark.parametrize("raw", ["in.(a),(b)", "in.(1,,2)", "in.(1,)", "in.(,1)", "in.(a)x"])
def test_malformed_in_list_is_api_error(raw):
    with pytest.raises(APIError) as e:
        parse_operand("n", raw)
    assert e.value.code == "PGRST100"


def test_unbalanced_paren_in_plain_logic_value_is_loud():
    with pytest.raises(APIError) as e:
        parse_logic("a.ilike.%(90%,b.eq.1")
    assert e.value.code == "PGRST100"


@pytest.mark.parametrize(
    "expr",
    ["a.ilike.%(90%,b.eq.1),c.eq.2", "or(a.ilike.%(90%,b.eq.1),c.eq.2)", "a.ilike.%(ООО)%,b.eq.1"],
)
def test_paren_in_unquoted_logic_value_is_refused(expr):
    with pytest.raises(APIError) as e:
        parse_logic(expr)
    assert e.value.code == "PGRST100"
    assert "кавычк" in e.value.message


def test_paren_in_quoted_logic_value_and_groups_still_work():
    assert parse_logic('a.ilike."%(ООО)%",b.eq.1') == (Cond("a", "ilike", "%(ООО)%"), Cond("b", "eq", "1"))
    assert parse_logic("and(a.gt.1,b.is.null),c.eq.2") == (
        Group("and", (Cond("a", "gt", "1"), Cond("b", "is", None))),
        Cond("c", "eq", "2"),
    )
