"""Команда `duckbase`: разбор аргументов, коды возврата, опасные команды и их флаги."""

import asyncio
import errno
import os
import stat
import subprocess
import sys
from pathlib import Path

import asyncpg
import pytest
from fake_supabase import FakeSupabase
from tests_helpers import walk_parsers

from duckbase import backup, cli, cli_common, cli_supabase, config, doctor, server, shipping, studio, supabase_import
from duckbase.errors import BackupError

PASSWORD = "topsecretpw"


# ---------- помощники ----------


def run(*argv: str) -> int:
    return cli.main(list(argv))


def sql(dsn: str, *statements: str) -> None:
    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            for s in statements:
                await conn.execute(s)
        finally:
            await conn.close()

    asyncio.run(go())


def fetch(dsn: str, query: str):
    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetch(query)
        finally:
            await conn.close()

    return asyncio.run(go())


@pytest.fixture
def proj(tmp_path, dsn):
    """Файл проекта `demo` в tmp_path/etc; база — временная база теста."""
    etc = tmp_path / "etc"
    etc.mkdir()
    storage = tmp_path / "storage"
    (storage / "public").mkdir(parents=True)
    (storage / "private").mkdir()
    values = {
        "DUCKBASE_PROJECT": "demo",
        "DUCKBASE_DSN": dsn,
        "DUCKBASE_STORAGE_DIR": str(storage),
        "DUCKBASE_BACKUP_DIR": str(tmp_path / "bk"),
        "DUCKBASE_SIGNING_KEY": "k",
    }
    path = etc / "demo.env"
    path.write_text(config.render_env(values))
    path.chmod(0o640)
    return type("P", (), {"config": path, "storage": storage, "dsn": dsn, "etc": etc, "tmp": tmp_path})()


def cfg_args(proj) -> list[str]:
    return ["--config", str(proj.config)]


@pytest.fixture
def forbid(monkeypatch):
    """Подмена функции, которая не должна вызываться: вызов — провал теста."""

    def _forbid(module, name):
        def boom(*a, **k):
            raise AssertionError(f"{name} не должна вызываться")

        monkeypatch.setattr(module, name, boom)

    return _forbid


# ---------- разбор аргументов: код 2 ----------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["нет-такой-команды"],
        ["init", "demo"],  # нет --user
        ["init", "Demo", "--user", "x"],  # имя проекта
        ["bucket", "create", "demo", "docs"],  # ни --public, ни --private
        ["bucket", "create", "demo", "docs", "--public", "--private"],
        ["migrate"],  # нет --dir
        ["migrate", "--dir", "x", "--dry-run", "--baseline", "0001_a.sql"],
        ["backup"],
        ["backup", "daily"],
        ["backup", "decrypt", "a", "b"],  # нет --identity
        ["backup", "restore", "dir"],  # нет --identity
        ["backup", "restore", "dir", "--identity", "k", "--pg-exec", "docker exec x", "--project", "demo"],
        ["supabase", "rewrite-urls", "demo", "--old-base", "https://a", "--new-base", "https://b"],
        ["supabase", "rewrite-urls", "demo", "--old-base", "a", "--new-base", "b", "--dry-run", "--apply"],
        ["supabase", "push-back", "demo", "--tables", "a", "--old-base", "a", "--new-base", "b"],
        [
            "supabase",
            "push-back",
            "demo",
            "--tables",
            "a",
            "--old-base",
            "a",
            "--new-base",
            "b",
            "--dry-run",
            "--apply",
        ],
        ["supabase", "parity", "demo", "--tables", "users"],  # нужно таблица:колонка
        ["studio"],  # нет ни проекта, ни --stop
        ["doctor", "../etc/passwd"],
    ],
)
def test_usage_errors_exit_2(argv, capsys):
    assert run(*argv) == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["supabase", "pull", "demo", "--y"],  # сокращение --yes
        ["supabase", "files", "demo", "--mir", "--yes"],
        ["supabase", "rewrite-urls", "demo", "--old-base", "a", "--new-base", "b", "--app"],
        ["supabase", "push-back", "demo", "--tables", "t", "--old-base", "a", "--new-base", "b", "--dry"],
        ["migrate", "--dir", "x", "--dry"],
    ],
)
def test_abbreviated_flags_are_refused(argv, forbid, monkeypatch):
    forbid(supabase_import, "pull")
    forbid(supabase_import, "copy_storage")
    assert run(*argv) == 2


def test_push_back_help_says_allow_flags_share_one_list():
    parser = dict(walk_parsers(cli.build_parser()))[("supabase", "push-back")]
    text = parser.format_help().replace("\n", " ")
    assert "один список" in " ".join(text.split())


def test_every_parser_refuses_abbreviations():
    parsers = list(walk_parsers(cli.build_parser()))
    assert len(parsers) > 20
    assert all(p.allow_abbrev is False for _, p in parsers)


def test_help_exits_0(capsys):
    assert run("--help") == 0
    assert "supabase" in capsys.readouterr().out


def test_no_option_takes_a_secret_value():
    """Пароль, токен, ключ и DSN не передаются аргументом: только имена переменных и пути файлов."""
    banned = {"--password", "--pass", "--token", "--dsn", "--key", "--secret", "--target-dsn", "--sb-dsn", "--url"}
    seen = {o for _, p in walk_parsers(cli.build_parser()) for a in p._actions for o in a.option_strings}
    assert {"--identity", "--target-dsn-env", "--sb-dsn-env", "--dsn-env"} <= seen
    assert not banned & seen


def test_cli_import_does_not_pull_heavy_dependencies():
    code = (
        "import sys, duckbase.cli, duckbase.cli_backup, duckbase.cli_supabase;"
        "bad = {'pyrage', 'httpx', 'fastapi', 'supabase'} & set(sys.modules);"
        "sys.exit(1 if bad else 0)"
    )
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ---------- ошибки: одна строка, без трассировки ----------


def test_known_error_is_one_russian_line_without_traceback(proj, monkeypatch, capsys):
    async def boom(cfg, **k):
        raise BackupError("диск полон")

    monkeypatch.setattr(backup, "daily", boom)
    assert run("backup", "daily", "demo", *cfg_args(proj)) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert err == ["duckbase: диск полон"]


def test_unexpected_error_prints_traceback_and_returns_1(proj, monkeypatch, capsys):
    async def boom(cfg, **k):
        raise ZeroDivisionError("странно")

    monkeypatch.setattr(backup, "daily", boom)
    monkeypatch.setattr(shipping, "alert", lambda *a, **k: asyncio.sleep(0))
    assert run("backup", "daily", "demo", *cfg_args(proj)) == 1
    assert "Traceback" in capsys.readouterr().err


def test_missing_config_file_is_one_line_and_code_1(tmp_path, capsys):
    assert run("doctor", "demo", "--config", str(tmp_path / "нет.env")) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err


def test_project_name_must_match_the_file(proj, capsys):
    other = proj.etc / "other.env"
    other.write_text(proj.config.read_text())
    assert run("supabase", "go-live", "other", "--config", str(other)) == 1
    assert "demo" in capsys.readouterr().err
    assert not (proj.etc / "other.live").exists()


# ---------- bucket ----------


def test_bucket_create_private_and_public(proj, capsys):
    assert run("bucket", "create", "demo", "cheats", "--private", *cfg_args(proj)) == 0
    assert (proj.storage / "private" / "cheats").is_dir() and not (proj.storage / "public" / "cheats").exists()
    assert run("bucket", "create", "demo", "pics", "--public", *cfg_args(proj)) == 0
    assert (proj.storage / "public" / "pics").is_dir()
    assert run("bucket", "create", "demo", "cheats", "--public", *cfg_args(proj)) == 1  # другая публичность


def test_bucket_create_needs_existing_storage_dir(proj):
    (proj.storage / "public").rmdir()
    (proj.storage / "private").rmdir()
    proj.storage.rmdir()
    assert run("bucket", "create", "demo", "docs", "--private", *cfg_args(proj)) == 1
    assert not proj.storage.exists()


def test_bucket_create_as_root_hands_the_folder_to_the_storage_owner(proj, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda p, u, g: calls.append((Path(p), u, g)))
    assert run("bucket", "create", "demo", "docs", "--private", *cfg_args(proj)) == 0
    st = (proj.storage / "private").stat()
    assert calls == [(proj.storage / "private" / "docs", st.st_uid, st.st_gid)]


# ---------- владелец того, что root записал в хранилище ----------


def _as_root(monkeypatch) -> list[tuple[Path, int, int]]:
    """Процесс «от root»: `geteuid` — 0, `lchown` только записывается."""
    calls: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "lchown", lambda p, u, g: calls.append((Path(p), u, g)))
    return calls


def test_adopt_tree_hands_everything_below_the_folder_and_skips_symlinks(tmp_path, monkeypatch):
    top = tmp_path / "public"
    (top / "b" / "sub").mkdir(parents=True)
    (top / "b" / "sub" / "f.txt").write_text("x")
    (top / "b" / "link").symlink_to(top / "b" / "sub" / "f.txt")
    (top / "b" / "dirlink").symlink_to(top / "b" / "sub")
    calls = _as_root(monkeypatch)
    assert server.adopt_tree(top, 4242, 4343) == 3
    assert sorted(p for p, _, _ in calls) == [top / "b", top / "b" / "sub", top / "b" / "sub" / "f.txt"]
    assert {(u, g) for _, u, g in calls} == {(4242, 4343)}
    calls.clear()
    assert server.adopt_tree(top / "b", 1, 2, include_root=True) == 3
    assert sorted(p for p, _, _ in calls) == [top / "b", top / "b" / "sub", top / "b" / "sub" / "f.txt"]


def test_adopt_tree_is_a_noop_when_not_root(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    called = []
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "lchown", lambda *a: called.append(a))
    assert server.adopt_tree(tmp_path, 1, 1, include_root=True) == 0 and called == []


def test_adopt_storage_skips_a_folder_owned_by_root(tmp_path, monkeypatch):
    for kind in ("public", "private"):
        (tmp_path / kind / "b").mkdir(parents=True)
    calls = _as_root(monkeypatch)
    monkeypatch.setattr(server, "folder_owner", lambda p: (0, 0) if p.name == "public" else (77, 78))
    assert server.adopt_storage(tmp_path) == 1
    assert calls == [(tmp_path / "private" / "b", 77, 78)]


def test_files_as_root_hands_nested_keys_to_the_folder_owner(proj, fake_sb, monkeypatch):
    fake_sb.add_bucket("docs", public=False, files={"a/b/c.txt": b"hello"})
    calls = _as_root(monkeypatch)
    assert run("supabase", "files", "demo", *cfg_args(proj)) == 0
    private = proj.storage / "private"
    st = private.stat()
    assert {p for p, _, _ in calls} == {
        private / "docs",
        private / "docs" / "a",
        private / "docs" / "a" / "b",
        private / "docs" / "a" / "b" / "c.txt",
    }
    assert {(u, g) for _, u, g in calls} == {(st.st_uid, st.st_gid)}
    assert private not in {p for p, _, _ in calls}  # верхняя папка остаётся такой, какой её сделал init


def test_files_as_root_hands_over_even_after_a_failed_copy(proj, fake_sb, monkeypatch):
    async def half(sb, storage, **kw):
        (proj.storage / "public" / "pics").mkdir()
        (proj.storage / "public" / "pics" / "1.png").write_bytes(b"x")
        raise BackupError("сеть упала")

    monkeypatch.setattr(supabase_import, "copy_storage", half)
    calls = _as_root(monkeypatch)
    assert run("supabase", "files", "demo", *cfg_args(proj)) == 1
    assert {p for p, _, _ in calls} == {proj.storage / "public" / "pics", proj.storage / "public" / "pics" / "1.png"}


@pytest.fixture
def fake_restore(monkeypatch, tmp_path):
    """`shipping.restore`, который «восстанавливает» один вложенный файл в target_storage."""

    async def fake(parts, identity, *, target_storage=None, **kw):
        if target_storage is not None:
            (target_storage / "private" / "docs").mkdir(parents=True)
            (target_storage / "private" / "docs" / "a.pdf").write_bytes(b"%PDF")
        return parts / "restored"

    monkeypatch.setattr(shipping, "restore", fake)
    return tmp_path / "new-storage"


def test_restore_as_root_with_user_hands_the_whole_target_to_that_user(fake_restore, tmp_path, monkeypatch):
    import pwd

    me = pwd.getpwuid(os.getuid())
    calls = _as_root(monkeypatch)
    argv = ["backup", "restore", str(tmp_path), "--identity", "k", "--target-storage", str(fake_restore)]
    assert run(*argv, "--user", me.pw_name) == 0
    assert {p for p, _, _ in calls} == {
        fake_restore,
        fake_restore / "private",
        fake_restore / "private" / "docs",
        fake_restore / "private" / "docs" / "a.pdf",
    }
    assert {(u, g) for _, u, g in calls} == {(me.pw_uid, me.pw_gid)}


def test_restore_as_root_without_user_prints_one_chown_line(fake_restore, tmp_path, monkeypatch, capsys):
    calls = _as_root(monkeypatch)
    argv = ["backup", "restore", str(tmp_path), "--identity", "k", "--target-storage", str(fake_restore)]
    assert run(*argv) == 0
    assert calls == []
    lines = [line for line in capsys.readouterr().err.splitlines() if "chown -R" in line]
    assert len(lines) == 1 and str(fake_restore) in lines[0]


def test_restore_not_as_root_neither_chowns_nor_warns(fake_restore, tmp_path, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(os, "lchown", lambda *a: called.append(a))
    argv = ["backup", "restore", str(tmp_path), "--identity", "k", "--target-storage", str(fake_restore)]
    assert run(*argv) == 0
    assert called == [] and "chown" not in capsys.readouterr().err


@pytest.mark.parametrize("extra", [["--user", "no_such_user_xyz"], ["--user", "root"]], ids=["unknown", "no-storage"])
def test_restore_user_errors_are_usage_errors_before_anything(tmp_path, forbid, extra):
    forbid(shipping, "restore")
    argv = ["backup", "restore", str(tmp_path), "--identity", "k"]
    if extra[1] == "no_such_user_xyz":
        argv += ["--target-storage", str(tmp_path / "st")]
    assert run(*argv, *extra) == 2


# ---------- migrate ----------


@pytest.fixture
def migrations(tmp_path):
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "0001_init.sql").write_text("create table public.notes (id int primary key);\n")
    (d / "0002_more.sql").write_text("alter table public.notes add column body text;\n")
    return d


def test_migrate_dry_run_changes_nothing_then_apply(migrations, dsn, monkeypatch, capsys):
    monkeypatch.setenv("DUCKBASE_DSN", dsn)
    assert run("migrate", "--dir", str(migrations), "--dry-run") == 0
    out = capsys.readouterr().out
    assert "0001_init" in out and "0002_more" in out
    assert not fetch(dsn, "select 1 from pg_tables where tablename = 'notes'")
    assert run("migrate", "--dir", str(migrations)) == 0
    assert fetch(dsn, "select 1 from pg_tables where tablename = 'notes'")
    assert run("migrate", "--dir", str(migrations)) == 0
    assert "Нечего применять" in capsys.readouterr().out


def test_migrate_baseline_records_without_executing(migrations, dsn, monkeypatch):
    monkeypatch.setenv("DUCKBASE_DSN", dsn)
    assert run("migrate", "--dir", str(migrations), "--baseline", "0001_init") == 0
    assert not fetch(dsn, "select 1 from pg_tables where tablename = 'notes'")
    names = [r["name"] for r in fetch(dsn, "select name from public.duckbase_migrations")]
    assert names == ["0001_init"]


def test_migrate_dsn_from_the_named_variable_only(migrations, dsn, monkeypatch, capsys):
    monkeypatch.delenv("DUCKBASE_DSN", raising=False)
    assert run("migrate", "--dir", str(migrations)) == 2  # переменной нет
    monkeypatch.setenv("MY_DSN", dsn)
    assert run("migrate", "--dir", str(migrations), "--dsn-env", "MY_DSN") == 0


def test_migrate_error_is_code_1(tmp_path, dsn, monkeypatch, capsys):
    monkeypatch.setenv("DUCKBASE_DSN", dsn)
    assert run("migrate", "--dir", str(tmp_path / "нет-папки")) == 1
    assert "Traceback" not in capsys.readouterr().err


# ---------- backup ----------


@pytest.fixture
def alerts(monkeypatch):
    calls = []

    async def fake(cfg, step, error):
        calls.append((step, str(error)))

    monkeypatch.setattr(shipping, "alert", fake)
    return calls


def test_backup_daily_failure_sends_exactly_one_alert_and_returns_1(proj, monkeypatch, alerts):
    async def boom(cfg, **k):
        raise BackupError("pg_dump упал")

    monkeypatch.setattr(backup, "daily", boom)
    assert run("backup", "daily", "demo", *cfg_args(proj)) == 1
    assert alerts == [("ежедневная копия", "pg_dump упал")]


def test_backup_daily_success_prints_the_path(proj, monkeypatch, alerts, capsys):
    async def ok(cfg, **k):
        return Path("/x/daily/2026-01-01")

    monkeypatch.setattr(backup, "daily", ok)
    assert run("backup", "daily", "demo", *cfg_args(proj)) == 0
    assert "/x/daily/2026-01-01" in capsys.readouterr().out and alerts == []


def test_backup_weekly_failure_adds_no_second_alert(proj, monkeypatch, alerts):
    async def boom(cfg, **k):
        raise BackupError("отправка части 2/3")

    monkeypatch.setattr(shipping, "weekly", boom)
    assert run("backup", "weekly", "demo", *cfg_args(proj)) == 1
    assert alerts == []  # weekly тревожит сам, на каждом шаге


def test_backup_verify_failure_sends_exactly_one_alert(proj, monkeypatch, alerts):
    snap = proj.tmp / "bk" / "daily" / "2026-01-02"
    snap.mkdir(parents=True)
    (snap / "manifest.json").write_text("{}")
    (proj.tmp / "bk" / "daily" / "2026-01-01").mkdir()
    seen = []

    async def boom(cfg, snapshot):
        seen.append(snapshot)
        raise BackupError("строк меньше")

    monkeypatch.setattr(backup, "verify", boom)
    assert run("backup", "verify", "demo", *cfg_args(proj)) == 1
    assert seen == [snap]  # самая свежая копия с манифестом
    assert alerts == [("проверка восстановлением", "строк меньше")]


def test_backup_verify_without_copies_is_an_error_without_alert_storm(proj, alerts, capsys):
    assert run("backup", "verify", "demo", *cfg_args(proj)) == 1
    assert "копий" in capsys.readouterr().err


@pytest.mark.parametrize("command", ["daily", "weekly", "verify"])
def test_unreadable_project_file_sends_one_alert_without_values(proj, monkeypatch, forbid, command):
    token, chat = "123:TOKEN-from-file", "-100555"
    text = proj.config.read_text().replace(proj.dsn, f"postgresql://demo:{PASSWORD}@127.0.0.1:5433/demo")
    proj.config.write_text(
        text + f"DUCKBASE_TG_TOKEN={token}\nDUCKBASE_ALERT_CHATS={chat}\nDUCKBASE_TG_TOKKEN=опечатка-значение\n"
    )
    forbid(backup, "daily")
    forbid(shipping, "weekly")
    forbid(backup, "verify")
    sent = []

    async def fake(cfg, step, error):
        sent.append((cfg, step, str(error)))

    monkeypatch.setattr(shipping, "alert", fake)
    assert run("backup", command, "demo", *cfg_args(proj)) == 1
    ((cfg, step, message),) = sent
    assert cfg.telegram_token == token and cfg.alert_chat_ids == [chat]
    assert "конфиг проекта demo не читается" in message and "DUCKBASE_TG_TOKKEN" in message
    for value in (token, PASSWORD, "опечатка-значение", "5433", str(proj.storage)):
        assert value not in message and value not in step


def test_missing_project_file_sends_no_alert(tmp_path, alerts, capsys):
    assert run("backup", "daily", "demo", "--config", str(tmp_path / "нет.env")) == 1
    assert alerts == [] and "Traceback" not in capsys.readouterr().err


def test_unreadable_project_file_without_token_sends_no_alert(proj, alerts):
    proj.config.write_text(proj.config.read_text() + "DUCKBASE_TG_TOKKEN=x\n")
    assert run("backup", "daily", "demo", *cfg_args(proj)) == 1
    assert alerts == []


def test_backup_keygen_writes_private_key_and_prints_only_the_public_one(tmp_path, capsys):
    pytest.importorskip("pyrage")
    out = tmp_path / "k.key"
    assert run("backup", "keygen", "--out", str(out)) == 0
    text = capsys.readouterr().out
    secret = [line for line in out.read_text().splitlines() if line.startswith("AGE-SECRET-KEY")][0]
    assert "age1" in text and secret not in text and str(out) in text
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert run("backup", "keygen", "--out", str(out)) == 1  # существующий файл не перезаписывается


def test_backup_decrypt_passes_paths_to_the_library(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(shipping, "decrypt", lambda src, dst, ident: calls.append((src, dst, ident)))
    assert run("backup", "decrypt", "a.age", "a.tar", "--identity", "k.key") == 0
    assert calls == [(Path("a.age"), Path("a.tar"), Path("k.key"))]


def test_backup_restore_reads_the_target_dsn_from_the_named_variable(tmp_path, monkeypatch, capsys):
    got = {}

    async def fake(parts, identity, **kw):
        got.update(parts=parts, identity=identity, **kw)
        return parts / "restored"

    monkeypatch.setattr(shipping, "restore", fake)
    monkeypatch.setenv("RESTORE_DSN", "postgresql://u:pw@h/db")
    code = run(
        "backup", "restore", str(tmp_path), "--identity", "k.key", "--target-dsn-env", "RESTORE_DSN",
        "--target-storage", str(tmp_path / "s"), "--owner-role", "demo", "--pg-exec", "docker exec -i duckbase-postgres",
    )  # fmt: skip
    assert code == 0
    assert got["target_dsn"] == "postgresql://u:pw@h/db" and got["owner_role"] == "demo"
    assert got["pg_exec"] == ["docker", "exec", "-i", "duckbase-postgres"]
    assert got["target_storage"] == tmp_path / "s"
    out = capsys.readouterr().out
    assert str(tmp_path / "restored") in out and "открыт" in out and "pw@h" not in out


def test_backup_restore_without_targets_and_pg_exec_from_the_project(proj, tmp_path, monkeypatch):
    got = {}

    async def fake(parts, identity, **kw):
        got.update(kw)
        return parts / "restored"

    monkeypatch.setattr(shipping, "restore", fake)
    proj.config.write_text(proj.config.read_text() + "DUCKBASE_PG_EXEC=docker exec -i duckbase-postgres\n")
    assert run("backup", "restore", str(tmp_path), "--identity", "k", "--project", "demo", *cfg_args(proj)) == 0
    assert got["target_dsn"] is None and got["target_storage"] is None
    assert got["pg_exec"] == ["docker", "exec", "-i", "duckbase-postgres"]


def test_backup_restore_owner_role_without_target_database_is_usage_error(tmp_path, forbid, capsys):
    forbid(shipping, "restore")
    assert run("backup", "restore", str(tmp_path), "--identity", "k", "--owner-role", "demo") == 2
    assert "--target-dsn-env" in capsys.readouterr().err


def test_backup_restore_unset_variable_is_usage_error(tmp_path, monkeypatch, forbid):
    forbid(shipping, "restore")
    monkeypatch.delenv("NOPE_DSN", raising=False)
    assert run("backup", "restore", str(tmp_path), "--identity", "k", "--target-dsn-env", "NOPE_DSN") == 2


# ---------- supabase: опасные команды требуют явного намерения ----------


@pytest.fixture
def pull_calls(monkeypatch):
    calls = []

    async def fake(source, target, **kw):
        calls.append((source, target, kw))
        return {"users": 3}

    monkeypatch.setattr(supabase_import, "pull", fake)
    return calls


def test_pull_without_yes_explains_and_exits_2_without_connecting(proj, pull_calls, monkeypatch, capsys):
    proj.config.write_text(
        proj.config.read_text().replace(proj.dsn, f"postgresql://demo:{PASSWORD}@db.internal:5433/demo")
    )
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://src:srcpw@sb.example/postgres")
    assert run("supabase", "pull", "demo", *cfg_args(proj)) == 2
    err = capsys.readouterr().err
    assert "demo" in err and "db.internal" in err and "5433" in err and str(proj.etc / "demo.live") in err
    assert "--yes" in err and "public" in err
    assert PASSWORD not in err and "srcpw" not in err
    assert pull_calls == []


def test_pull_with_yes_passes_marker_tools_dsn_and_default_owner(proj, pull_calls, monkeypatch, capsys):
    text = proj.config.read_text().replace(proj.dsn, f"postgresql://demo:{PASSWORD}@127.0.0.1:5433/demo")
    proj.config.write_text(
        text + "DUCKBASE_PG_TOOLS_DSN=postgresql://postgres@/postgres?host=/var/run/postgresql\n"
        "DUCKBASE_PG_EXEC=docker exec -i duckbase-postgres\n"
    )
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://src@sb.example/postgres")
    assert run("supabase", "pull", "demo", "--yes", "--schema-out", str(proj.tmp / "s.sql"), *cfg_args(proj)) == 0
    ((source, target, kw),) = pull_calls
    assert source == "postgresql://src@sb.example/postgres" and PASSWORD in target
    assert kw["live_marker"] == proj.etc / "demo.live"
    assert kw["owner_role"] == "demo"  # имя из DUCKBASE_DSN, раз задан DUCKBASE_PG_TOOLS_DSN
    assert kw["tools_target_dsn"] == "postgresql://postgres@/postgres?host=/var/run/postgresql"
    assert kw["pg_exec"] == ["docker", "exec", "-i", "duckbase-postgres"]
    assert kw["schema_out"] == proj.tmp / "s.sql"
    assert "users" in capsys.readouterr().out


def test_pull_owner_role_flag_wins_and_no_default_without_tools_dsn(proj, pull_calls, monkeypatch):
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://src@sb.example/postgres")
    assert run("supabase", "pull", "demo", "--yes", *cfg_args(proj)) == 0
    assert pull_calls[-1][2]["owner_role"] is None
    assert run("supabase", "pull", "demo", "--yes", "--owner-role", "other", *cfg_args(proj)) == 0
    assert pull_calls[-1][2]["owner_role"] == "other"


def test_pull_needs_the_source_variable(proj, pull_calls, monkeypatch):
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    assert run("supabase", "pull", "demo", "--yes", *cfg_args(proj)) == 2
    assert pull_calls == []


def test_pull_refused_by_the_live_marker_is_code_1_and_marker_is_untouched(proj, monkeypatch, capsys):
    (proj.etc / "demo.live").write_text("2026-11-26\n")
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://src@sb.example/postgres")
    assert run("supabase", "pull", "demo", "--yes", *cfg_args(proj)) == 1
    assert (proj.etc / "demo.live").read_text() == "2026-11-26\n"
    assert "Traceback" not in capsys.readouterr().err


@pytest.fixture
def default_marker(tmp_path, monkeypatch) -> Path:
    """Метка в папке по умолчанию (вместо /etc/duckbase), когда --config смотрит в другую папку."""
    etc = tmp_path / "default-etc"
    etc.mkdir()
    monkeypatch.setattr(cli_common, "DEFAULT_ETC", etc)
    marker = etc / "demo.live"
    marker.write_text("2026-11-26\n")
    return marker


def test_pull_is_refused_by_the_marker_in_the_default_place_too(proj, default_marker, monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://src@sb.example/postgres")
    assert run("supabase", "pull", "demo", "--yes", *cfg_args(proj)) == 1
    assert "боев" in capsys.readouterr().err
    assert default_marker.read_text() == "2026-11-26\n"


def test_pull_hint_without_yes_names_the_marker_in_the_default_place(proj, default_marker, pull_calls, capsys):
    assert run("supabase", "pull", "demo", *cfg_args(proj)) == 2
    err = capsys.readouterr().err
    assert str(default_marker) in err and "откажет" in err


def test_files_is_refused_by_the_marker_in_the_default_place_too(proj, default_marker, fake_sb, forbid, capsys):
    forbid(supabase_import, "copy_storage")
    assert run("supabase", "files", "demo", *cfg_args(proj)) == 1
    err = capsys.readouterr().err
    assert "боев" in err and "Traceback" not in err


@pytest.fixture
def fake_sb(monkeypatch):
    sb = FakeSupabase()

    async def factory():
        return sb

    monkeypatch.setattr(cli_supabase, "_supabase_client", factory)
    return sb


def test_files_mirror_without_yes_exits_2_and_touches_nothing(proj, fake_sb, forbid, capsys):
    forbid(supabase_import, "copy_storage")
    assert run("supabase", "files", "demo", "--mirror", *cfg_args(proj)) == 2
    err = capsys.readouterr().err
    assert "--yes" in err and "УДАЛИТ" in err and str(proj.storage) in err


def test_files_copies_without_mirror_and_without_yes(proj, fake_sb, capsys):
    fake_sb.add_bucket("docs", public=False, files={"a.txt": b"hello"})
    (proj.storage / "private" / "docs").mkdir()
    (proj.storage / "private" / "docs" / "extra.txt").write_text("мой")
    assert run("supabase", "files", "demo", *cfg_args(proj)) == 0
    assert (proj.storage / "private" / "docs" / "a.txt").read_bytes() == b"hello"
    assert (proj.storage / "private" / "docs" / "extra.txt").exists()  # без --mirror лишнее не трогается
    assert "docs" in capsys.readouterr().out


def test_files_mirror_yes_deletes_extras_and_passes_allow_empty(proj, fake_sb, monkeypatch):
    fake_sb.add_bucket("docs", public=False, files={"a.txt": b"hello"})
    (proj.storage / "private" / "docs").mkdir()
    (proj.storage / "private" / "docs" / "extra.txt").write_text("лишний")
    seen = {}
    real = supabase_import.copy_storage

    async def spy(sb, storage, *, mirror=False, allow_empty=()):
        seen.update(mirror=mirror, allow_empty=set(allow_empty))
        return await real(sb, storage, mirror=mirror, allow_empty=allow_empty)

    monkeypatch.setattr(supabase_import, "copy_storage", spy)
    argv = ["supabase", "files", "demo", "--mirror", "--yes", "--allow-empty", "docs", "--allow-empty", "pics"]
    assert run(*argv[:3], *argv[3:], *cfg_args(proj)) == 1  # «pics» нет в Supabase: опечатка не разрешает молча
    assert (proj.storage / "private" / "docs" / "extra.txt").exists()
    assert seen == {"mirror": True, "allow_empty": {"docs", "pics"}}
    assert run("supabase", "files", "demo", "--mirror", "--yes", *cfg_args(proj)) == 0
    assert not (proj.storage / "private" / "docs" / "extra.txt").exists()


@pytest.mark.parametrize("extra", [[], ["--mirror"], ["--mirror", "--yes"]], ids=["plain", "mirror", "mirror-yes"])
def test_files_refused_by_the_live_marker_is_code_1_and_changes_nothing(proj, fake_sb, forbid, capsys, extra):
    marker = proj.etc / "demo.live"
    marker.write_text("2026-11-26\n")
    fake_sb.add_bucket("docs", public=False, files={"a.txt": b"hello"})
    forbid(supabase_import, "copy_storage")
    assert run("supabase", "files", "demo", *extra, *cfg_args(proj)) == 1
    err = capsys.readouterr().err
    assert "боев" in err and "Traceback" not in err and err.strip().count("\n") == 0
    assert marker.read_text() == "2026-11-26\n"
    assert not (proj.storage / "private" / "docs").exists()


def test_files_help_mentions_the_live_marker(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["supabase", "files", "--help"])
    assert ".live" in " ".join(capsys.readouterr().out.split())


def test_supabase_client_needs_variables_and_package(monkeypatch):
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    with pytest.raises(cli.UsageError, match="SUPABASE_URL"):
        asyncio.run(cli_supabase._supabase_client())
    monkeypatch.setenv("SUPABASE_URL", "https://x.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "k")
    monkeypatch.setitem(sys.modules, "supabase", None)
    with pytest.raises(Exception, match=r'pip install "duckbase\[supabase\]"'):
        asyncio.run(cli_supabase._supabase_client())


# ---------- parity / rewrite-urls / push-back на настоящей базе ----------


@pytest.fixture
def items_db(proj):
    sql(
        proj.dsn,
        "create table public.items (id serial primary key, url text)",
        "insert into public.items (url) values ('https://old.example/a.png'), ('https://old.example/b.png')",
    )
    return proj


def test_parity_exit_code_1_on_difference_and_0_when_equal(items_db, fake_sb, capsys):
    fake_sb.tables["items"] = [{"id": 1, "url": "https://old.example/a.png"}, {"id": 2, "url": "ДРУГОЕ"}]
    assert run("supabase", "parity", "demo", "--tables", "items:id", *cfg_args(items_db)) == 1
    out = capsys.readouterr()
    assert "ДРУГОЕ" in out.out + out.err
    fake_sb.tables["items"][1]["url"] = "https://old.example/b.png"
    assert run("supabase", "parity", "demo", *cfg_args(items_db)) == 0
    assert "Совпало" in capsys.readouterr().out


def test_rewrite_urls_dry_run_counts_apply_changes(items_db, capsys):
    base = [
        "supabase",
        "rewrite-urls",
        "demo",
        "--old-base",
        "https://old.example",
        "--new-base",
        "https://new.example",
    ]
    assert run(*base, "--dry-run", *cfg_args(items_db)) == 0
    assert "items.url" in capsys.readouterr().out
    assert {r["url"][:15] for r in fetch(items_db.dsn, "select url from items")} == {"https://old.exa"}
    assert run(*base, "--apply", *cfg_args(items_db)) == 0
    assert {r["url"][:15] for r in fetch(items_db.dsn, "select url from items")} == {"https://new.exa"}


def test_push_back_dry_run_changes_nothing_and_prints_plan_and_setval(items_db, fake_sb, monkeypatch, capsys):
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    fake_sb.tables["items"] = []
    argv = ["supabase", "push-back", "demo", "--tables", "items", "--old-base", "https://old.example"]
    argv += ["--new-base", "https://new.example"]
    assert run(*argv, "--dry-run", *cfg_args(items_db)) == 0
    out = capsys.readouterr().out
    assert "items" in out and "setval" in out and "вручную" in out
    assert fake_sb.mutations == []


def test_push_back_apply_writes_and_reports_statements_to_run_by_hand(items_db, fake_sb, monkeypatch, capsys):
    monkeypatch.delenv("SUPABASE_DB_URL", raising=False)
    fake_sb.tables["items"] = []
    argv = ["supabase", "push-back", "demo", "--tables", "items", "--old-base", "https://old.example"]
    argv += ["--new-base", "https://new.example"]
    assert run(*argv, "--apply", *cfg_args(items_db)) == 0
    assert len(fake_sb.tables["items"]) == 2 and fake_sb.mutations
    assert "setval" in capsys.readouterr().out


def test_push_back_passes_allow_flags_and_the_sequence_dsn(items_db, fake_sb, monkeypatch):
    seen = {}

    async def spy(db, sb, storage, tables, **kw):
        seen.update(tables=tables, **kw)
        from duckbase.supabase_push import PushBackResult

        return PushBackResult(sequences=["SELECT 1;"])

    monkeypatch.setattr(cli_supabase.supabase_push, "push_back", spy)
    monkeypatch.setenv("MY_SB", "postgresql://sb@x/postgres")
    argv = ["supabase", "push-back", "demo", "--tables", "items,notes", "--old-base", "a", "--new-base", "b"]
    argv += ["--apply", "--allow-wipe", "notes", "--allow-empty", "docs", "--sb-dsn-env", "MY_SB"]
    assert run(*argv, *cfg_args(items_db)) == 0
    assert seen["tables"] == ["items", "notes"] and seen["dry_run"] is False
    assert seen["allow_wipe"] == {"notes", "docs"} and seen["sb_dsn"] == "postgresql://sb@x/postgres"


def test_push_back_default_sequence_dsn_is_supabase_db_url_only_on_apply(items_db, fake_sb, monkeypatch):
    seen = []

    async def spy(db, sb, storage, tables, **kw):
        seen.append(kw["sb_dsn"])
        from duckbase.supabase_push import PushBackResult

        return PushBackResult()

    monkeypatch.setattr(cli_supabase.supabase_push, "push_back", spy)
    monkeypatch.setenv("SUPABASE_DB_URL", "postgresql://sb@x/postgres")
    base = ["supabase", "push-back", "demo", "--tables", "items", "--old-base", "a", "--new-base", "b"]
    assert run(*base, "--apply", *cfg_args(items_db)) == 0
    assert run(*base, "--dry-run", *cfg_args(items_db)) == 0
    assert seen == ["postgresql://sb@x/postgres", None]
    assert run(*base, "--apply", "--sb-dsn-env", "NOPE_UNSET", *cfg_args(items_db)) == 2


# ---------- go-live ----------


def test_go_live_creates_marker_and_is_idempotent(proj, capsys):
    marker = proj.etc / "demo.live"
    assert run("supabase", "go-live", "demo", *cfg_args(proj)) == 0
    first = marker.read_text()
    assert len(first.strip()) == 10 and first.strip()[4] == "-"  # дата
    os.utime(marker, (1, 1))
    assert run("supabase", "go-live", "demo", *cfg_args(proj)) == 0
    assert marker.read_text() == first and marker.stat().st_mtime == 1
    assert "уже" in capsys.readouterr().out


def test_go_live_help_and_output_name_both_refusing_commands(proj, capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["supabase", "--help"])
    line = next(x for x in capsys.readouterr().out.splitlines() if "go-live" in x)
    assert "pull" in line and "files" in line
    assert run("supabase", "go-live", "demo", *cfg_args(proj)) == 0
    out = capsys.readouterr().out
    assert "supabase pull" in out and "supabase files" in out


def test_there_is_no_command_that_removes_the_marker():
    names = {n for path, _ in walk_parsers(cli.build_parser()) for n in path}
    assert {n for n in names if "live" in n} == {"go-live"}


# ---------- init ----------


def test_init_builds_the_admin_dsn_from_the_password_file_and_prints_only_the_path(tmp_path, monkeypatch, capsys):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "postgres.pass").write_text("p@ss/word\n")
    got = {}

    async def fake(project, user, **kw):
        got.update(project=project, user=user, **kw)
        return etc / f"{project}.env"

    monkeypatch.setattr(server, "init_project", fake)
    code = run("init", "demo", "--user", "app", "--public-url", "https://x.example", "--etc-dir", str(etc))
    assert code == 0
    assert got["admin_dsn"] == "postgresql://postgres:p%40ss%2Fword@127.0.0.1:5433/postgres"
    assert got["public_url"] == "https://x.example" and got["user"] == "app"
    out = capsys.readouterr()
    assert str(etc / "demo.env") in out.out
    assert "p@ss" not in out.out + out.err and "p%40ss" not in out.out + out.err


def test_init_passes_icu_locale(tmp_path, monkeypatch):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "postgres.pass").write_text("pw\n")
    got = {}

    async def fake(project, user, **kw):
        got.update(kw)
        return etc / f"{project}.env"

    monkeypatch.setattr(server, "init_project", fake)
    assert run("init", "demo", "--user", "app", "--etc-dir", str(etc), "--icu-locale", "en-US") == 0
    assert got["icu_locale"] == "en-US"
    assert run("init", "demo2", "--user", "app", "--etc-dir", str(etc)) == 0
    assert got["icu_locale"] is None


def test_doctor_passes_alert_flag(tmp_path, monkeypatch):
    from duckbase import doctor

    got = {}

    async def fake(path, project, **kw):
        got.update(project=project, **kw)
        return 0

    monkeypatch.setattr(doctor, "run_doctor", fake)
    assert run("doctor", "demo", "--config", str(tmp_path / "demo.env"), "--alert") == 0
    assert got["alert"] is True
    assert run("doctor", "demo", "--config", str(tmp_path / "demo.env")) == 0
    assert got["alert"] is False


def test_init_without_password_file_is_code_1(tmp_path, capsys):
    assert run("init", "demo", "--user", "app", "--etc-dir", str(tmp_path)) == 1
    assert "postgres.pass" in capsys.readouterr().err


# ---------- studio ----------


class Docker(list):
    """Подмена docker: помнит вызовы и то, остался ли контейнер pgweb от прежней версии. `fail` — падающие команды."""

    exists = False
    fail: tuple = ()

    def __call__(self, args, env, quiet=False):
        self.append((list(args), dict(env)))
        if args[0] in self.fail:
            return 3
        if args[:2] == ["container", "inspect"]:
            return 0 if self.exists else 1
        if args[0] == "rm":
            self.exists = False
        return 0

    @property
    def commands(self):
        return [a for a, _ in self]


@pytest.fixture
def docker(monkeypatch):
    fake = Docker()
    monkeypatch.setattr(server, "run_docker", fake)
    return fake


@pytest.fixture
def served(monkeypatch):
    """Подмена сервера студии: запоминает, с чем его вызвали; сервер сразу «останавливается»."""
    calls = []

    def fake(cfg, port=studio.DEFAULT_PORT, ready=None):
        calls.append((cfg, port))
        if ready:
            ready(port)

    monkeypatch.setattr(studio, "serve", fake)
    return calls


INSPECT = ["container", "inspect", "duckbase-pgweb"]
STOP, RM = ["stop", "duckbase-pgweb"], ["rm", "duckbase-pgweb"]


def test_studio_serves_the_project_database_directly_without_docker(proj, docker, served, capsys):
    assert run("studio", "demo", *cfg_args(proj)) == 0
    assert docker == []  # ни pgweb, ни compose: студия сама ходит в Postgres
    pass_file = proj.etc / "studio.pass"
    password = pass_file.read_text().strip()
    assert stat.S_IMODE(pass_file.stat().st_mode) == 0o600 and len(password) >= 20
    ((cfg, port),) = served
    database = proj.dsn.rsplit("/", 1)[1]
    assert port == 8090 and cfg.project == "demo" and cfg.password == password and cfg.database == database
    assert cfg.dsn == proj.dsn and cfg.readonly is False
    assert cfg.storage_dir == proj.storage and cfg.backup_dir == proj.tmp / "bk" and cfg.signing_key == "k"
    assert password not in repr(cfg) and proj.dsn not in repr(cfg) and "'k'" not in repr(cfg)
    out = capsys.readouterr().out
    # ExitOnForwardFailure: занятый порт на своём компьютере — ошибка ssh, а не туннель только на [::1]
    assert "ssh -o ExitOnForwardFailure=yes -N -L 8090:127.0.0.1:8090 <пользователь>@<сервер>" in out
    # пароль копируется без перевода строки
    assert f"\"tr -d '\\n' < {pass_file}\" | pbcopy" in out
    assert "только чтения" not in out
    assert password not in out and "postgresql://" not in out
    assert run("studio", "demo", *cfg_args(proj)) == 0
    assert pass_file.read_text().strip() == password  # пароль студии не пересоздаётся


def test_studio_readonly_flag_reaches_the_server_and_the_message(proj, docker, served, capsys):
    assert run("studio", "demo", "--readonly", *cfg_args(proj)) == 0
    ((cfg, _),) = served
    assert cfg.readonly is True
    assert "только чтения" in capsys.readouterr().out


def test_studio_port_option_moves_the_studio(proj, docker, served, capsys):
    assert run("studio", "demo", "--port", "9001", *cfg_args(proj)) == 0
    ((_, port),) = served
    assert port == 9001
    assert "9001:127.0.0.1:9001" in capsys.readouterr().out


@pytest.mark.parametrize("port", ["70000", "-1", "abc", "65536"])
def test_studio_port_out_of_range_is_a_usage_error(proj, docker, served, port, capsys):
    assert run("studio", "demo", f"--port={port}", *cfg_args(proj)) == 2
    assert served == [] and docker == [] and "65535" in capsys.readouterr().err


def test_studio_on_a_busy_port_says_so_and_suggests_another(proj, docker, served, monkeypatch, capsys):
    def busy(cfg, port=studio.DEFAULT_PORT, ready=None):
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(studio, "serve", busy)
    assert run("studio", "demo", *cfg_args(proj)) == 1
    err = capsys.readouterr().err
    assert "8090" in err and "занят" in err and "--port 8091" in err


def test_studio_that_cannot_reach_the_database_does_not_start(proj, docker, served, monkeypatch, capsys):
    def down(cfg, port=studio.DEFAULT_PORT, ready=None):
        raise studio.StudioError("нет связи с базой проекта")

    monkeypatch.setattr(studio, "serve", down)
    assert run("studio", "demo", *cfg_args(proj)) == 1
    assert "Студия не запущена: нет связи с базой проекта" in capsys.readouterr().err


def test_studio_interrupted_before_it_listens_is_code_1(proj, docker, served, monkeypatch, capsys):
    def interrupt(cfg, port=studio.DEFAULT_PORT, ready=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(studio, "serve", interrupt)
    assert run("studio", "demo", *cfg_args(proj)) == 1
    captured = capsys.readouterr()
    assert "прерван" in captured.err and "Студия остановлена" not in captured.out


def test_studio_old_flags_are_accepted_and_ignored(proj, docker, served, capsys):
    # строки запуска от прежних версий не ломаются: pgweb и compose студии больше не нужны
    assert (
        run("studio", "demo", "--pgweb-url", "http://127.0.0.1:9999", "--compose-file", "/nope", *cfg_args(proj)) == 0
    )
    assert docker == [] and len(served) == 1
    assert "--pgweb-url больше не нужен" in capsys.readouterr().err


def test_studio_old_flags_are_hidden_from_help(capsys):
    assert run("studio", "--help") == 0
    out = capsys.readouterr().out
    assert "--readonly" in out and "--pgweb-url" not in out and "--compose-file" not in out


def test_studio_checks_are_the_doctor_lines(proj, docker, served, monkeypatch):
    async def fake_doctor(config_path, project, *, user=None, say=print):
        say(doctor.format_check(doctor.Check(doctor.OK, "база отвечает")))
        say(doctor.format_check(doctor.Check(doctor.WARN, "нет токена")))
        say(doctor.format_check(doctor.Check(doctor.FAIL, "нет ключа: копии не уйдут")))
        say("строка не по форме")
        say("  ")
        return 1

    monkeypatch.setattr(doctor, "run_doctor", fake_doctor)
    assert run("studio", "demo", *cfg_args(proj)) == 0
    ((cfg, _),) = served
    assert cfg.doctor() == [
        {"level": "ok", "text": "база отвечает"},
        {"level": "warn", "text": "нет токена"},
        {"level": "fail", "text": "нет ключа: копии не уйдут"},
        {"level": "warn", "text": "строка не по форме"},  # незнакомая строка не теряется молча
    ]


def test_studio_refuses_a_password_file_open_to_others(proj, docker, served):
    (proj.etc / "studio.pass").write_text("x\n")
    (proj.etc / "studio.pass").chmod(0o644)
    assert run("studio", "demo", *cfg_args(proj)) == 1
    assert docker == [] and served == []


def test_studio_stop_has_nothing_to_stop_now(docker, capsys):
    assert run("studio", "--stop") == 0
    assert docker.commands == [INSPECT, ["info"]]
    assert "Ctrl+C" in capsys.readouterr().out


def test_studio_stop_removes_a_pgweb_left_by_an_older_version(docker, capsys):
    docker.exists = True
    assert run("studio", "--stop") == 0
    assert docker.commands == [INSPECT, STOP, RM] and not docker.exists
    assert "pgweb" in capsys.readouterr().out


def test_studio_stop_reports_a_leftover_pgweb_it_could_not_remove(docker, capsys):
    docker.exists = True
    docker.fail = ("stop",)
    assert run("studio", "--stop") == 1
    assert "duckbase-pgweb" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["no-daemon", "no-binary"])
def test_studio_stop_without_docker_is_still_fine(monkeypatch, missing, capsys):
    def fake(args, env, quiet=False):
        if missing == "no-binary":
            raise server.InitError("Не найдена команда docker")
        return 1  # и inspect, и info: демон docker недоступен

    monkeypatch.setattr(server, "run_docker", fake)
    assert run("studio", "--stop") == 0
    assert "Ctrl+C" in capsys.readouterr().out


def test_studio_stop_does_not_take_a_project(docker, capsys):
    assert run("studio", "demo", "--stop") == 2
    assert docker == []


# ---------- doctor и kit ----------


def test_doctor_returns_1_on_a_failed_check_and_prints_one_line_each(proj, capsys):
    assert run("doctor", "demo", *cfg_args(proj)) == 1  # нет ключа age
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("ОШИБКА") and "AGE" in line for line in lines)
    assert all(line.split()[0] in ("OK", "ПРЕДУПРЕЖДЕНИЕ", "ОШИБКА") for line in lines)
    assert proj.dsn not in "\n".join(lines)


def test_kit_copies_then_refuses_to_overwrite(tmp_path, capsys):
    dest = tmp_path / "kit"
    assert run("kit", str(dest)) == 0
    assert (dest / "compose.yml").is_file()
    (dest / "compose.yml").write_text("моё")
    assert run("kit", str(dest)) == 1
    assert (dest / "compose.yml").read_text() == "моё"
    assert "compose.yml" in capsys.readouterr().err


def test_kit_timezone_flag(tmp_path):
    dest = tmp_path / "kit"
    assert run("kit", str(dest), "--timezone", "Asia/Tashkent") == 0
    assert "Asia/Tashkent" in (dest / "systemd/duckbase-doctor@.timer").read_text(encoding="utf-8")


def test_kit_unknown_timezone_is_exit_1(tmp_path, capsys):
    assert run("kit", str(tmp_path / "kit"), "--timezone", "Mars/Base") == 1
    assert "Mars/Base" in capsys.readouterr().err
