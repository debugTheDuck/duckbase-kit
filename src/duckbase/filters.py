"""Разбор строк фильтров PostgREST (аргумент `or_()`, `filter()`) в Cond/Group. Базы здесь нет."""

from dataclasses import dataclass
from typing import Literal

from duckbase.errors import APIError

OPS = ("eq", "neq", "gt", "gte", "lt", "lte", "like", "ilike", "is", "in")


@dataclass(frozen=True)
class Cond:
    column: str
    op: str
    value: str | tuple[str, ...] | None
    negate: bool = False


@dataclass(frozen=True)
class Group:
    kind: Literal["and", "or"]
    items: tuple["Cond | Group", ...]
    negate: bool = False


def _bad(message: str, expr: str) -> APIError:
    return APIError({"code": "PGRST100", "message": message, "details": f"в выражении: {expr!r}", "hint": None})


def _read_quoted(s: str, i: int, expr: str) -> tuple[str, int]:
    """Читает строку в двойных кавычках с позиции `i` (там `"`); `\\"` и `\\\\` — экранирование."""
    out, i = [], i + 1
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            out.append(s[i + 1])
            i += 2
        elif ch == '"':
            return "".join(out), i + 1
        else:
            out.append(ch)
            i += 1
    raise _bad("Не закрыта двойная кавычка", expr)


def _read_in_list(s: str, i: int, expr: str) -> tuple[tuple[str, ...], int]:
    """Список `(a,b,"c,d")` с позиции `i` (там `(`); возвращает значения и позицию после `)`."""
    i += 1
    if s[i : i + 1] == ")":
        return (), i + 1
    items: list[str] = []
    while True:
        if s[i : i + 1] == '"':
            item, i = _read_quoted(s, i, expr)
        else:
            j = i
            while j < len(s) and s[j] not in ",)":
                j += 1
            item, i = s[i:j], j
            if item == "":
                raise _bad("Пустой элемент в списке in", expr)
        items.append(item)
        if i >= len(s):
            raise _bad("Не закрыта скобка списка in", expr)
        if s[i] == ")":
            return tuple(items), i + 1
        if s[i] != ",":
            raise _bad("Ожидалась запятая или «)» в списке in", expr)
        i += 1


def _read_plain(s: str, i: int, expr: str, mode: str) -> tuple[str, int]:
    """Обычное значение до запятой (в группе — и до её `)`); скобок без кавычек в нём не бывает."""
    if mode == "operand":
        return s[i:], len(s)
    j = i
    while j < len(s) and s[j] != ",":
        if s[j] == "(":
            raise _bad("Скобка в значении без кавычек: возьмите значение в двойные кавычки", expr)
        if s[j] == ")":
            if mode == "group":
                break
            raise _bad("Лишняя «)» в значении: значение со скобками берите в двойные кавычки", expr)
        j += 1
    return s[i:j], j


def _token(s: str, i: int) -> tuple[str, int]:
    j = i
    while j < len(s) and s[j] not in ".,":
        j += 1
    return s[i:j], j


def _cond(s: str, i: int, expr: str, mode: str) -> tuple[Cond, int]:
    """Разбирает `колонка.[not.]оператор.значение` с позиции `i`; mode: top | group | operand."""
    column, i = _token(s, i)
    if not column or s[i : i + 1] != ".":
        raise _bad("Ожидалось колонка.оператор.значение", expr)
    return _cond_rest(column, s, i + 1, expr, mode)


def _cond_rest(column: str, s: str, i: int, expr: str, mode: str) -> tuple[Cond, int]:
    if "->" in column:
        raise NotImplementedError(f"JSON-путь в колонке {column!r} (->) не поддерживается")
    negate = False
    op, i = _token(s, i)
    if op == "not" and s[i : i + 1] == ".":
        negate = True
        op, i = _token(s, i + 1)
    if not op or s[i : i + 1] != ".":
        raise _bad("Ожидалось колонка.оператор.значение", expr)
    i += 1
    if "(" in op:
        raise NotImplementedError(f"Оператор {op!r} с модификатором не поддерживается")
    if not (op.isalpha() and op.islower()):
        raise _bad("Ожидалось колонка.оператор.значение", expr)
    if op not in OPS:
        nxt, _ = _token(s, i)
        if nxt in OPS or nxt == "not":
            raise NotImplementedError(f"Фильтры по связанным таблицам ({column}.{op}…) не поддерживаются")
        raise NotImplementedError(f"Оператор {op!r} не поддерживается (есть: {', '.join(OPS)})")
    # кавычка открывает строку только в начале значения
    if s[i : i + 1] == '"' and op != "in":
        raw, i = _read_quoted(s, i, expr)
        quoted = True
    elif op == "in":
        if s[i : i + 1] != "(":
            raise _bad("Значение in должно быть списком в скобках: in.(1,2)", expr)
        items, i = _read_in_list(s, i, expr)
        return Cond(column, op, items, negate), i
    else:
        raw, i = _read_plain(s, i, expr, mode)
        quoted = False
    if op == "is":
        word = raw.lower()
        if quoted or word not in ("null", "true", "false"):
            raise NotImplementedError(f"is.{raw}: оператор is принимает только null, true или false")
        return Cond(column, op, None if word == "null" else word, negate), i
    if op in ("like", "ilike"):
        raw = raw.replace("*", "%")
    return Cond(column, op, raw, negate), i


def _element(s: str, i: int, expr: str, in_group: bool) -> tuple[Cond | Group, int]:
    negate = False
    if s.startswith("not.", i) and s.startswith(("and(", "or("), i + 4):
        negate, i = True, i + 4
    for kind in ("and", "or"):
        if s.startswith(kind + "(", i):
            items, i = _element_list(s, i + len(kind) + 1, expr, True)
            return Group(kind, items, negate), i
    return _cond(s, i, expr, "group" if in_group else "top")


def _element_list(s: str, i: int, expr: str, in_group: bool) -> tuple[tuple[Cond | Group, ...], int]:
    items: list[Cond | Group] = []
    while True:
        item, i = _element(s, i, expr, in_group)
        items.append(item)
        if i >= len(s):
            if in_group:
                raise _bad("Группа не закрыта скобкой", expr)
            return tuple(items), i
        if s[i] == ",":
            i += 1
        elif s[i] == ")" and in_group:
            return tuple(items), i + 1
        else:
            raise _bad("Ожидалась запятая", expr)


def parse_logic(expr: str) -> tuple[Cond | Group, ...]:
    """Тело `or_()`: элементы через запятую верхнего уровня."""
    if expr == "":
        raise _bad("Пустое выражение фильтра", expr)
    items, _ = _element_list(expr, 0, expr, False)
    return items


def parse_operand(column: str, raw: str) -> Cond:
    """Для `filter(column, ...)`: `raw` вида `not.is.null`, `ilike.%x%`, `in.(1,2)`.

    Запятых-разделителей здесь нет: значение — всё после оператора.
    """
    expr = f"{column}.{raw}"
    cond, end = _cond_rest(column, raw, 0, expr, "operand")
    if end != len(raw):
        raise _bad("Лишний текст после значения", expr)
    return cond
