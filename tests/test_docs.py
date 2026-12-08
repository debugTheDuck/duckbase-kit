"""Документы не расходятся с кодом: таблица ключей и команды, обещанные в docs/ и README.md."""

import ast
import contextlib
import io
import re
import shlex
from pathlib import Path

import pytest
from tests_helpers import walk_parsers

from duckbase import cli, config

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
DOC_FILES = sorted([*DOCS.glob("*.md"), ROOT / "README.md"])
NEW_DOCS = ("README.md", "CONNECT.md", "FROM-SUPABASE.md")

# `duckbase …` в начале строки; перед ним могут стоять присваивания переменных окружения
_COMMAND_LINE = re.compile(r"""^\s*(?:\w+=(?:'[^']*'|"[^"]*"|\S*)\s+)*duckbase\s""")
_ENV_ASSIGNMENT = re.compile(r"\w+=")
_PLACEHOLDER = re.compile(r"<([^<>\n]+)>")


def _fill(text: str) -> str:
    """`<project>` → демо-проект, любое другое `<…>` → `x`: заготовки в документах не настоящие значения."""
    return _PLACEHOLDER.sub(lambda m: "demo" if m.group(1) in ("project", "проект") else "x", text)


def fenced_commands(text: str) -> list[str]:
    """Строки `duckbase …` из блоков ```bash / ```sh; продолжения строк (`\\` в конце) склеены."""
    return [line for line in shell_lines(text) if _COMMAND_LINE.match(line)]


def shell_lines(text: str) -> list[str]:
    """Все логические строки блоков ```bash / ```sh (продолжения склеены)."""
    found: list[str] = []
    inside, lang, pending = False, "", ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("```"):
            inside = not inside
            lang = line[3:].strip() if inside else ""
            pending = ""
            continue
        if not inside or lang not in ("bash", "sh"):
            continue
        if pending:
            line, pending = f"{pending} {line}", ""
        if line.endswith("\\"):
            pending = line[:-1].rstrip()
            continue
        found.append(line)
    return found


def parse_documented(command: str) -> tuple[str, ...]:
    """Командная строка из документа проходит разбор аргументов целиком: подкоманда, обязательные флаги, имена флагов.

    Сокращения флагов выключены в самом парсере, поэтому `--ye` вместо `--yes` здесь тоже ошибка.
    Возвращает путь команды, например `("supabase", "pull")`.
    """
    argv = shlex.split(_fill(command), comments=True)
    while argv and _ENV_ASSIGNMENT.match(argv[0]):
        argv.pop(0)
    assert argv[0] == "duckbase", command
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            args = cli.build_parser().parse_args(argv[1:])
    except SystemExit as e:
        if e.code != 0:  # 0 — `--help`
            raise AssertionError(f"{command}\n{errors.getvalue().strip()}") from None
        return ()
    names = ("command", "bucket_command", "backup_command", "supabase_command")
    return tuple(getattr(args, n) for n in names if getattr(args, n, None))


def _python_blocks(text: str) -> list[str]:
    return re.findall(r"^```python\n(.*?)^```", text, flags=re.DOTALL | re.MULTILINE)


def test_server_doc_has_the_generated_key_table():
    assert config.markdown_table() in (DOCS / "SERVER.md").read_text(encoding="utf-8")


def test_server_doc_covers_the_dangerous_commands_and_the_checks():
    text = (DOCS / "SERVER.md").read_text(encoding="utf-8")
    for needle in ("supabase pull", "--mirror", "push-back", "rewrite-urls", "--yes", "--apply", "nginx -t",
                   "systemd-analyze verify", "duckbase doctor", "384"):  # fmt: skip
        assert needle in text, needle


def test_every_command_in_the_docs_exists():
    """`duckbase <команда> [<подкоманда>]` из docs/*.md и README.md есть в разборе аргументов."""
    known = {path for path, _ in walk_parsers(cli.build_parser())}
    for doc in DOC_FILES:
        for line in doc.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:[A-Z_]+='[^']*'\s+)*duckbase\s+([a-z][a-z-]*)(?:\s+([a-z][a-z-]*))?", line)
            if not m:
                continue
            first, second = m.group(1), m.group(2)
            assert (first,) in known, f"{doc.name}: duckbase {first}"
            has_subs = any(p[:1] == (first,) and len(p) > 1 for p in known)
            if has_subs and second and not second.startswith("-"):
                assert (first, second) in known, f"{doc.name}: duckbase {first} {second}"


@pytest.mark.parametrize("doc", DOC_FILES, ids=lambda p: p.name)
def test_every_fenced_command_in_the_docs_parses_with_its_flags(doc):
    for command in fenced_commands(doc.read_text(encoding="utf-8")):
        parse_documented(command)


def test_the_new_documents_really_contain_parsed_commands():
    """Страховка от пустой проверки: в новых документах найдены именно те команды, которые они обещают."""
    expected = {
        "README.md": {("kit",), ("init",)},
        "CONNECT.md": {
            ("init",),
            ("bucket", "create"),
            ("migrate",),
            ("doctor",),
            ("backup", "daily"),
            ("backup", "verify"),
        },  # fmt: skip
        "FROM-SUPABASE.md": {
            ("init",),
            ("supabase", "pull"),
            ("supabase", "files"),
            ("supabase", "parity"),
            ("supabase", "rewrite-urls"),
            ("supabase", "go-live"),
            ("supabase", "push-back"),
        },  # fmt: skip
    }
    for name, wanted in expected.items():
        path = ROOT / "README.md" if name == "README.md" else DOCS / name
        assert path.is_file(), name
        seen = {parse_documented(c) for c in fenced_commands(path.read_text(encoding="utf-8"))}
        assert wanted <= seen, (name, wanted - seen)


@pytest.mark.parametrize("doc", DOC_FILES, ids=lambda p: p.name)
def test_no_duckbase_command_in_a_shell_block_escapes_the_parser_check(doc):
    """Любая строка блока bash/sh, где `duckbase` — команда, найдена и разобрана; набор не пуст, если такие строки есть."""
    lines = shell_lines(doc.read_text(encoding="utf-8"))
    mentions = [x for x in lines if re.search(r"(?<![/\w@.-])duckbase\s+[a-z-]", x)]
    found = fenced_commands(doc.read_text(encoding="utf-8"))
    assert len(found) == len(mentions), set(mentions) ^ set(found)
    assert bool(found) == bool(mentions)
    assert {parse_documented(c) for c in found} or not mentions


def test_baseline_names_in_the_docs_are_file_stems():
    """Имя миграции — имя файла без `.sql` (`discover` берёт `path.stem`): `--baseline 0001_init.sql` не найдёт миграцию."""
    for doc in DOC_FILES:
        assert not re.search(r"--baseline\s+\S*\.sql", doc.read_text(encoding="utf-8")), doc.name


def test_the_documented_command_check_catches_wrong_flags_and_missing_arguments():
    parse_documented("duckbase supabase pull <project> --yes --schema-out /root/schema.sql")
    parse_documented("SUPABASE_X='a b' duckbase doctor <project> --user app  # комментарий")
    for wrong in (
        "duckbase supabase pull <project> --nope",
        "duckbase supabase pull <project> --ye",  # сокращение запрещено
        "duckbase supabase push-back <project> --old-base a --new-base b --dry-run",  # нет --tables
        "duckbase supabase rewrite-urls <project> --old-base a --new-base b",  # нет --dry-run/--apply
        "duckbase supabase pull",  # нет проекта
        "duckbase nothing",
    ):
        with pytest.raises(AssertionError):
            parse_documented(wrong)


def test_fenced_commands_joins_continuations_and_ignores_other_blocks():
    text = (
        "duckbase init не в блоке кода\n"
        "```bash\n"
        "duckbase backup restore ./parts \\\n"
        "  --identity key.txt\n"
        "pip install x\n"
        "```\n"
        "```text\nduckbase init <project>\n```\n"
        "  ```sh\n  A='1 2' duckbase kit /srv\n  ```\n"
    )
    assert fenced_commands(text) == ["duckbase backup restore ./parts --identity key.txt", "A='1 2' duckbase kit /srv"]


def test_python_examples_in_the_new_documents_are_valid_python():
    for name in NEW_DOCS:
        path = ROOT / "README.md" if name == "README.md" else DOCS / name
        for n, code in enumerate(_python_blocks(path.read_text(encoding="utf-8")), 1):
            compile(code, f"{name}#{n}", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def test_readme_usage_example_runs_as_written(dsn, monkeypatch, capsys):
    code = _python_blocks((ROOT / "README.md").read_text(encoding="utf-8"))[0]
    monkeypatch.setenv("DUCKBASE_DSN", dsn)
    exec(compile(code, "README.md", "exec"), {"__name__": "__main__"})
    out = capsys.readouterr().out.splitlines()
    assert out == ["[{'id': 1, 'name': 'Ann'}]", "23505"]
