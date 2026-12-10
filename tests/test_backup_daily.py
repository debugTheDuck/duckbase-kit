"""Бэкап: ежедневная копия, проверка восстановлением, ротация."""

import asyncio
import dataclasses
import hashlib
import json
import os
import stat
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg
import pytest

from duckbase import backup, pgtools
from duckbase.backup import (
    BackupConfig,
    BackupError,
    daily,
    load_config,
    pg_env,
    rotate,
    run_pg,
    snapshot_files,
    verify,
)

D = date(2026, 11, 25)


@pytest.fixture
async def cfg(dsn: str, tmp_path: Path) -> BackupConfig:
    """База с двумя таблицами, файлы в двух бакетах, пустая папка копий."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(
            "create table users (id int generated always as identity primary key, name text);"
            "create table purchases (id int generated always as identity primary key, user_id int);"
            "insert into users(name) values ('a'), ('b'), ('c');"
            "insert into purchases(user_id) values (1), (2);"
        )
    finally:
        await conn.close()
    storage = tmp_path / "storage"
    (storage / "public/avatars").mkdir(parents=True)
    (storage / "private/cheat-sheets").mkdir(parents=True)
    (storage / "public/avatars/1.webp").write_bytes(b"avatar")
    (storage / "private/cheat-sheets/a.pdf").write_bytes(b"%PDF secret")
    return BackupConfig(project="test", dsn=dsn, storage_dir=storage, backup_dir=tmp_path / "backups", pg_exec=[])


async def _sql(dsn: str, sql: str):
    conn = await asyncpg.connect(dsn)
    try:
        if ";" in sql.strip().rstrip(";"):
            await conn.execute(sql)
            return []
        return await conn.fetch(sql)
    finally:
        await conn.close()


async def _verify_dbs(dsn: str) -> list[str]:
    rows = await _sql(dsn, "select datname from pg_database where datname like 'duckbase\\_verify\\_%'")
    return [r["datname"] for r in rows]


def _names(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir() if not p.name.startswith("."))


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


# ---------- основной сценарий ----------


async def test_daily_creates_restorable_copy(cfg):
    snap = await daily(cfg, today=D)
    assert snap.name == "2026-11-25" and (snap / "db.dump").stat().st_size > 0
    m = json.loads((snap / "manifest.json").read_text())
    assert m["counts"] == {"users": 3, "purchases": 2}
    assert m["project"] == "test"
    assert m["db_dump_sha256"] == hashlib.sha256((snap / "db.dump").read_bytes()).hexdigest()
    assert m["files"]["public/avatars/1.webp"] == {"size": 6, "sha256": hashlib.sha256(b"avatar").hexdigest()}
    assert (snap / "files/public/avatars/1.webp").read_bytes() == b"avatar"
    assert (snap / "files/private/cheat-sheets/a.pdf").exists()
    created = datetime.fromisoformat(m["created_at"])
    assert created.utcoffset() == timedelta(0)
    assert await verify(cfg, snap) == {"users": 3, "purchases": 2}


async def test_counts_include_migrations_table_with_quoted_names(cfg):
    await _sql(cfg.dsn, 'create table "Weird ""name"" t" (x int); insert into "Weird ""name"" t" values (1);')
    await _sql(cfg.dsn, "create table duckbase_migrations (id int); insert into duckbase_migrations values (1), (2);")
    snap = await daily(cfg, today=D)
    counts = json.loads((snap / "manifest.json").read_text())["counts"]
    assert counts == {"users": 3, "purchases": 2, 'Weird "name" t': 1, "duckbase_migrations": 2}
    assert await verify(cfg, snap) == counts


async def test_unchanged_files_are_hardlinked(cfg):
    a = await daily(cfg, today=D)
    b = await daily(cfg, today=D + timedelta(days=1))
    assert (a / "files/public/avatars/1.webp").stat().st_ino == (b / "files/public/avatars/1.webp").stat().st_ino


async def test_changed_file_is_copied_and_old_copy_keeps_old_bytes(cfg):
    a = await daily(cfg, today=D)
    f = cfg.storage_dir / "public/avatars/1.webp"
    st = f.stat()
    f.write_bytes(b"AVATAR")  # тот же размер, другое время
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    b = await daily(cfg, today=D + timedelta(days=1))
    assert (a / "files/public/avatars/1.webp").read_bytes() == b"avatar"
    assert (b / "files/public/avatars/1.webp").read_bytes() == b"AVATAR"
    assert (a / "files/public/avatars/1.webp").stat().st_ino != (b / "files/public/avatars/1.webp").stat().st_ino
    # неизменённый файл по-прежнему общий
    pdf = "files/private/cheat-sheets/a.pdf"
    assert (a / pdf).stat().st_ino == (b / pdf).stat().st_ino


async def test_replace_same_date_keeps_one_copy_with_new_data(cfg):
    await daily(cfg, today=D)
    await _sql(cfg.dsn, "insert into users(name) values ('d')")
    snap = await daily(cfg, today=D)
    d = cfg.backup_dir / "daily"
    assert sorted(p.name for p in d.iterdir()) == ["2026-11-25"]  # и нет .partial/.old
    assert json.loads((snap / "manifest.json").read_text())["counts"]["users"] == 4
    assert await verify(cfg, snap) == {"users": 4, "purchases": 2}


async def test_stale_working_dirs_are_cleaned_and_old_is_recovered(cfg):
    d = cfg.backup_dir / "daily"
    await daily(cfg, today=D)
    (d / ".2026-11-24.partial/files").mkdir(parents=True)
    (d / ".2026-11-24.partial/junk").write_text("x")
    # сбой между двумя переименованиями: готовая копия осталась под именем .old
    (d / "2026-11-25").rename(d / ".2026-11-25.old")
    await daily(cfg, today=D + timedelta(days=1))
    assert sorted(p.name for p in d.iterdir()) == ["2026-11-25", "2026-11-26"]


# ---------- сбои ----------


async def test_verify_detects_mismatch(cfg):
    snap = await daily(cfg, today=D)
    mf = snap / "manifest.json"
    m = json.loads(mf.read_text())
    m["counts"]["users"] = 99
    mf.write_text(json.dumps(m))
    with pytest.raises(BackupError, match="users"):
        await verify(cfg, snap)
    assert await _verify_dbs(cfg.dsn) == []


async def test_verify_detects_missing_and_extra_tables(cfg):
    snap = await daily(cfg, today=D)
    mf = snap / "manifest.json"
    m = json.loads(mf.read_text())
    del m["counts"]["purchases"]  # в базе есть, в манифесте нет
    m["counts"]["ghost"] = 7  # в манифесте есть, в базе нет
    mf.write_text(json.dumps(m))
    with pytest.raises(BackupError) as e:
        await verify(cfg, snap)
    assert "purchases" in str(e.value) and "ghost" in str(e.value) and "7" in str(e.value)
    assert await _verify_dbs(cfg.dsn) == []


async def test_verify_checks_dump_hash_before_restoring(cfg, monkeypatch):
    snap = await daily(cfg, today=D)
    with (snap / "db.dump").open("ab") as f:
        f.write(b"x")
    launched: list[list[str]] = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        launched.append(list(args))
        return await real(*args, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    with pytest.raises(BackupError, match="sha256"):
        await verify(cfg, snap)
    assert launched == []  # ничего не восстанавливалось


async def test_verify_failed_restore_drops_temp_database(cfg):
    snap = await daily(cfg, today=D)
    dump = snap / "db.dump"
    dump.write_bytes(dump.read_bytes()[:200])  # оборванный дамп
    mf = snap / "manifest.json"
    m = json.loads(mf.read_text())
    m["db_dump_sha256"] = hashlib.sha256(dump.read_bytes()).hexdigest()
    mf.write_text(json.dumps(m))
    with pytest.raises(BackupError, match="pg_restore"):
        await verify(cfg, snap)
    assert await _verify_dbs(cfg.dsn) == []


async def _lingering_connections(dsn: str) -> int:
    rows = await _sql(
        dsn,
        "select count(*) as n from pg_stat_activity where datname = current_database() and pid <> pg_backend_pid()",
    )
    return rows[0]["n"]


async def test_failed_dump_keeps_old_copies_and_leaves_no_snapshot(cfg):
    for d in range(18, 25):
        await daily(cfg, today=date(2026, 11, d))
    cfg.pg_exec = ["false"]  # pg_dump «падает»
    with pytest.raises(BackupError):
        await daily(cfg, today=date(2026, 11, 25))
    daily_dir = cfg.backup_dir / "daily"
    assert _names(daily_dir) == [f"2026-11-{d}" for d in range(18, 25)]
    assert sorted(p.name for p in daily_dir.iterdir()) == _names(daily_dir)  # .partial не остался
    for _ in range(50):  # сервер закрывает сессию не мгновенно
        if await _lingering_connections(cfg.dsn) == 0:
            break
        await asyncio.sleep(0.1)
    assert await _lingering_connections(cfg.dsn) == 0


async def test_connection_lost_during_dump_keeps_the_dump_error(cfg, monkeypatch):
    # сбой pg_dump из-за потерянного соединения: в тревогу идёт текст pg_dump, а не ошибка закрытия транзакции
    async def dump_and_lose_connection(cfg_, snapshot_id, out):
        await _sql(
            cfg_.dsn,
            "select pg_terminate_backend(pid) from pg_stat_activity "
            "where datname = current_database() and pid <> pg_backend_pid()",
        )
        raise BackupError("pg_dump завершился с кодом 1: server closed the connection")

    monkeypatch.setattr(backup, "_run_dump", dump_and_lose_connection)
    with pytest.raises(BackupError, match="pg_dump завершился"):
        await daily(cfg, today=D)
    assert not (cfg.backup_dir / "daily" / D.isoformat()).exists()


async def test_failure_after_dump_removes_partial_and_does_not_rotate(cfg, monkeypatch):
    for d in range(18, 25):
        await daily(cfg, today=date(2026, 11, d))

    def boom(*a, **kw):
        raise OSError("диск")

    monkeypatch.setattr(backup, "snapshot_files", boom)
    with pytest.raises(OSError, match="диск"):
        await daily(cfg, today=date(2026, 11, 25))
    daily_dir = cfg.backup_dir / "daily"
    assert sorted(p.name for p in daily_dir.iterdir()) == [f"2026-11-{d}" for d in range(18, 25)]


async def test_dump_and_counts_are_one_snapshot(cfg, monkeypatch):
    real = backup._run_dump

    async def insert_then_dump(*args, **kw):
        await _sql(cfg.dsn, "insert into users(name) values ('late')")
        return await real(*args, **kw)

    monkeypatch.setattr(backup, "_run_dump", insert_then_dump)
    snap = await daily(cfg, today=D)
    assert json.loads((snap / "manifest.json").read_text())["counts"]["users"] == 3
    assert await verify(cfg, snap) == {"users": 3, "purchases": 2}
    assert (await _sql(cfg.dsn, "select count(*) as n from users"))[0]["n"] == 4


# ---------- ротация ----------


async def test_rotation_keeps_7_daily_and_4_weekly(cfg):
    start = date(2026, 10, 1)
    for i in range(40):
        await daily(cfg, today=start + timedelta(days=i))
    assert _names(cfg.backup_dir / "daily") == [f"2026-11-{d:02d}" for d in range(3, 10)]
    assert _names(cfg.backup_dir / "weekly") == ["2026-10-18", "2026-10-25", "2026-11-01", "2026-11-08"]


async def test_sunday_copy_also_lands_in_weekly(cfg):
    snap = await daily(cfg, today=date(2026, 11, 29))
    w = cfg.backup_dir / "weekly/2026-11-29"
    assert w.is_dir()
    for rel in ("db.dump", "manifest.json", "files/public/avatars/1.webp"):
        assert (w / rel).stat().st_ino == (snap / rel).stat().st_ino


async def test_weekday_copy_does_not_land_in_weekly(cfg):
    await daily(cfg, today=D)
    assert list((cfg.backup_dir / "weekly").iterdir()) == []


async def test_weekly_replace_same_date(cfg):
    await daily(cfg, today=date(2026, 11, 29))
    await _sql(cfg.dsn, "insert into users(name) values ('d')")
    await daily(cfg, today=date(2026, 11, 29))
    weekly = cfg.backup_dir / "weekly"
    assert sorted(p.name for p in weekly.iterdir()) == ["2026-11-29"]
    assert json.loads((weekly / "2026-11-29/manifest.json").read_text())["counts"]["users"] == 4


async def test_day_of_the_copy_follows_the_configured_timezone(cfg, monkeypatch):
    monkeypatch.setattr(backup, "_now", lambda: datetime(2026, 11, 28, 21, 30, tzinfo=UTC))  # 02:30 29.11 в Ташкенте
    snap = await daily(dataclasses.replace(cfg, timezone="Asia/Tashkent"))
    assert snap.name == "2026-11-29"
    assert (cfg.backup_dir / "weekly/2026-11-29").is_dir()  # воскресенье по Ташкенту
    assert json.loads((snap / "manifest.json").read_text())["created_at"].startswith("2026-11-28T21:30")


async def test_day_of_the_copy_is_utc_by_default(cfg, monkeypatch):
    monkeypatch.setattr(backup, "_now", lambda: datetime(2026, 11, 28, 21, 30, tzinfo=UTC))
    assert cfg.timezone == "UTC"
    snap = await daily(cfg)
    assert snap.name == "2026-11-28"
    assert not (cfg.backup_dir / "weekly").exists() or not any((cfg.backup_dir / "weekly").iterdir())


def _make_copies(root: Path, sub: str, names: list[str]) -> None:
    for n in names:
        (root / sub / n).mkdir(parents=True)
        (root / sub / n / "manifest.json").write_text("{}")


def test_rotate_removes_only_dated_dirs_and_ignores_strays(tmp_path):
    names = [f"2026-11-{d:02d}" for d in range(1, 11)]
    _make_copies(tmp_path, "daily", names)
    (tmp_path / "daily/notes").mkdir()
    (tmp_path / "daily/notes/keep.txt").write_text("x")
    (tmp_path / "daily/2020-01-01.txt").write_text("x")
    (tmp_path / "daily/.2026-11-01.partial").mkdir()  # рабочая папка не считается копией
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("x")
    (tmp_path / "daily/2020-01-01").symlink_to(outside, target_is_directory=True)
    (tmp_path / "daily/2021-01-01").write_text("файл с датой в имени")
    _make_copies(tmp_path, "weekly", ["2026-10-04", "2026-10-11", "2026-10-18"])

    removed = rotate(tmp_path, keep_daily=7, keep_weekly=2)

    assert sorted(p.name for p in removed) == ["2026-10-04", "2026-11-01", "2026-11-02", "2026-11-03"]
    assert _names(tmp_path / "daily") == sorted(
        [f"2026-11-{d:02d}" for d in range(4, 11)] + ["2020-01-01", "2020-01-01.txt", "2021-01-01", "notes"]
    )
    assert (tmp_path / "daily/notes/keep.txt").exists()
    assert (outside / "precious.txt").exists()
    assert (tmp_path / "daily/.2026-11-01.partial").exists()
    assert _names(tmp_path / "weekly") == ["2026-10-11", "2026-10-18"]


def test_rotate_refuses_nonpositive_keep(tmp_path):
    with pytest.raises(BackupError):
        rotate(tmp_path, keep_daily=0, keep_weekly=4)


def test_rotate_without_dirs_is_noop(tmp_path):
    assert rotate(tmp_path, keep_daily=7, keep_weekly=4) == []


# ---------- опасные конфигурации, блокировка, права ----------


async def test_refuses_dangerous_configs(cfg, tmp_path):
    storage = cfg.storage_dir
    cases = [
        ({"backup_dir": storage}, "совпадают"),
        ({"backup_dir": storage / "public" / "bk"}, "backup_dir внутри storage_dir"),
        ({"backup_dir": tmp_path}, "storage_dir внутри backup_dir"),
        ({"backup_dir": Path("relative-backups")}, "абсолютным"),
        ({"storage_dir": tmp_path / "нет-такой"}, "storage_dir не существует"),
    ]
    for patch, message in cases:
        bad = BackupConfig(**{**cfg.__dict__, **patch})
        with pytest.raises(BackupError, match=message):
            await daily(bad, today=D)
    assert not (storage / "public/bk").exists()
    assert not Path("relative-backups").exists()
    assert not (storage / ".lock").exists() and not (tmp_path / "daily").exists()


async def test_second_concurrent_run_is_refused(cfg):
    first, second = await asyncio.gather(
        daily(cfg, today=D), daily(cfg, today=D + timedelta(days=1)), return_exceptions=True
    )
    assert isinstance(first, Path)
    assert isinstance(second, BackupError) and "уже выполняется" in str(second)
    assert _names(cfg.backup_dir / "daily") == ["2026-11-25"]
    await daily(cfg, today=D + timedelta(days=1))  # блокировка снята


async def test_permissions_are_private_regardless_of_umask(cfg):
    old = os.umask(0)
    try:
        snap = await daily(cfg, today=date(2026, 11, 29))
    finally:
        os.umask(old)
    for d in (
        cfg.backup_dir,
        cfg.backup_dir / "daily",
        cfg.backup_dir / "weekly",
        snap,
        snap / "files",
        snap / "files/public",
        snap / "files/public/avatars",
        cfg.backup_dir / "weekly/2026-11-29",
    ):
        assert _mode(d) == 0o700, d
    assert _mode(snap / "db.dump") == 0o600
    assert _mode(snap / "manifest.json") == 0o600


# ---------- пароль ----------


async def test_password_not_in_process_args(cfg, monkeypatch):
    parts = urlsplit(cfg.dsn)
    cfg.dsn = f"postgresql://duck:s3cr3t-pw@127.0.0.1:{parts.port}{parts.path}"  # trust-авторизация пароль игнорирует
    launched: list[tuple[list[str], dict]] = []
    real = asyncio.create_subprocess_exec

    async def spy(*args, **kw):
        launched.append((list(args), dict(kw.get("env") or {})))
        return await real(*args, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    snap = await daily(cfg, today=D)
    await verify(cfg, snap)
    assert {"pg_dump", "createdb", "pg_restore", "dropdb"} <= {a[0] for a, _ in launched}
    for argv, env in launched:
        assert not any("s3cr3t-pw" in a for a in argv), argv
        assert env["PGPASSWORD"] == "s3cr3t-pw"


# ---------- snapshot_files ----------


def test_snapshot_files_skips_symlinks_and_temp_keeps_empty_dirs(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "public/b").mkdir(parents=True)
    (src / "public/empty").mkdir()
    (src / "private/c").mkdir(parents=True)
    (src / "public/b/f.txt").write_bytes(b"12345")
    (src / "public/b/.f.txt.1a2b3c4d.tmp").write_bytes(b"half")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s")
    (src / "public/b/link-file").symlink_to(outside / "secret.txt")
    (src / "public/b/link-dir").symlink_to(outside, target_is_directory=True)

    files, size = snapshot_files(src, dst, None)

    assert (files, size) == (1, 5)
    assert (dst / "public/b/f.txt").read_bytes() == b"12345"
    assert (dst / "public/empty").is_dir()
    assert (dst / "private/c").is_dir()
    assert not (dst / "public/b/.f.txt.1a2b3c4d.tmp").exists()
    for link in ("link-file", "link-dir"):
        assert not (dst / "public/b" / link).exists() and not (dst / "public/b" / link).is_symlink()
    assert (dst / "public/b/f.txt").stat().st_ino != (src / "public/b/f.txt").stat().st_ino
    assert (dst / "public/b/f.txt").stat().st_mtime_ns == (src / "public/b/f.txt").stat().st_mtime_ns


def test_snapshot_files_links_from_prev_and_falls_back_to_copy(tmp_path, monkeypatch):
    src = tmp_path / "src"
    (src / "public/b").mkdir(parents=True)
    (src / "public/b/f.txt").write_bytes(b"12345")
    snapshot_files(src, tmp_path / "c1/files", None)
    snapshot_files(src, tmp_path / "c2/files", tmp_path / "c1")
    c1 = tmp_path / "c1/files/public/b/f.txt"
    assert c1.stat().st_ino == (tmp_path / "c2/files/public/b/f.txt").stat().st_ino

    def no_links(*a, **kw):
        raise OSError("cross-device")

    monkeypatch.setattr(os, "link", no_links)
    snapshot_files(src, tmp_path / "c3/files", tmp_path / "c1")
    c3 = tmp_path / "c3/files/public/b/f.txt"
    assert c3.read_bytes() == b"12345" and c3.stat().st_ino != c1.stat().st_ino


# ---------- pg_env / run_pg ----------


def test_pg_env_full_dsn():
    assert pg_env("postgresql://u:p@h:5433/db?sslmode=require") == {
        "PGHOST": "h",
        "PGPORT": "5433",
        "PGUSER": "u",
        "PGPASSWORD": "p",
        "PGDATABASE": "db",
        "PGSSLMODE": "require",
    }


def test_pg_env_decodes_percent_and_omits_missing_port():
    env = pg_env("postgresql://us%40er:p%2Fw%3Ad@h/db")
    assert env == {"PGHOST": "h", "PGUSER": "us@er", "PGPASSWORD": "p/w:d", "PGDATABASE": "db"}


def test_pg_env_socket_form():
    assert pg_env("postgresql://postgres@/postgres?host=/var/run/postgresql") == {
        "PGHOST": "/var/run/postgresql",
        "PGUSER": "postgres",
        "PGDATABASE": "postgres",
    }


def test_pg_env_unknown_parameter_is_error():
    with pytest.raises(BackupError, match="application_name"):
        pg_env("postgresql://u@h/db?application_name=x")


def test_build_argv_docker_inserts_env_names_only():
    argv = pgtools.build_argv(["docker", "exec", "-i", "duckbase-postgres"], ["pg_dump", "-Fc"], ["PGHOST", "PGUSER"])
    assert argv == ["docker", "exec", "-e", "PGHOST", "-e", "PGUSER", "-i", "duckbase-postgres", "pg_dump", "-Fc"]
    assert pgtools.build_argv([], ["pg_dump"], ["PGHOST"]) == ["pg_dump"]
    assert pgtools.build_argv(["false"], ["pg_dump"], ["PGHOST"]) == ["false", "pg_dump"]


async def test_run_pg_error_has_tool_and_stderr_tail_without_password():
    script = 'for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo line$i >&2; done; echo "pw=$PGPASSWORD" >&2; exit 3'
    with pytest.raises(BackupError) as e:
        await run_pg([], ["sh", "-c", script], env={"PGPASSWORD": "s3cr3t-pw"})
    msg = str(e.value)
    assert "sh" in msg and "3" in msg and "line12" in msg and "line1\n" not in msg
    assert "s3cr3t-pw" not in msg


async def test_run_pg_missing_tool_is_backup_error():
    with pytest.raises(BackupError, match="no-such-tool-xyz"):
        await run_pg([], ["no-such-tool-xyz"], env={})


async def test_run_pg_stdout_file_is_private(tmp_path):
    out = tmp_path / "o"
    old = os.umask(0)
    try:
        await run_pg([], ["echo", "hi"], env={}, stdout=out)
    finally:
        os.umask(old)
    assert out.read_text() == "hi\n" and _mode(out) == 0o600


# ---------- load_config ----------


def _write_cfg(tmp_path, text):
    p = tmp_path / "backup.env"
    p.write_text(text)
    return p


REQUIRED = (
    "DUCKBASE_PROJECT=shop\nDUCKBASE_DSN=postgresql://u@h/db\n"
    "DUCKBASE_STORAGE_DIR=/srv/s\nDUCKBASE_BACKUP_DIR=/srv/b\n"
)


def test_load_config_parses_everything(tmp_path):
    p = _write_cfg(
        tmp_path,
        "# комментарий\n\n"
        + REQUIRED
        + 'DUCKBASE_PG_EXEC="docker exec -i duckbase-postgres"\n'
        + "DUCKBASE_PG_TOOLS_DSN='postgresql://postgres@/postgres?host=/var/run/postgresql'\n"
        + "DUCKBASE_AGE_RECIPIENT=age1abc\nDUCKBASE_TG_TOKEN=tok\nDUCKBASE_TG_CHAT=-100\n"
        + "DUCKBASE_ALERT_CHATS=1, 2,3\nOTHER_VAR=ignored\n",
    )
    c = load_config(p)
    assert (c.project, c.dsn) == ("shop", "postgresql://u@h/db")
    assert c.storage_dir == Path("/srv/s") and c.backup_dir == Path("/srv/b")
    assert c.pg_exec == ["docker", "exec", "-i", "duckbase-postgres"]
    assert c.tools_dsn == "postgresql://postgres@/postgres?host=/var/run/postgresql"
    assert (c.age_recipient, c.telegram_token, c.telegram_chat_id) == ("age1abc", "tok", "-100")
    assert c.alert_chat_ids == ["1", "2", "3"]
    assert (c.keep_daily, c.keep_weekly) == (7, 4)


def test_load_config_defaults_for_optional_keys(tmp_path):
    c = load_config(_write_cfg(tmp_path, REQUIRED))
    assert c.pg_exec == [] and c.tools_dsn is None and c.age_recipient is None and c.alert_chat_ids == []


def test_load_config_unknown_key_is_error_without_value(tmp_path):
    p = _write_cfg(tmp_path, REQUIRED + "DUCKBASE_TG_TOKN=very-secret-value\n")
    with pytest.raises(BackupError) as e:
        load_config(p)
    assert "DUCKBASE_TG_TOKN" in str(e.value) and "very-secret-value" not in str(e.value)


@pytest.mark.parametrize("key", ["DUCKBASE_PROJECT", "DUCKBASE_DSN", "DUCKBASE_STORAGE_DIR", "DUCKBASE_BACKUP_DIR"])
def test_load_config_missing_required_key(tmp_path, key):
    text = "".join(line + "\n" for line in REQUIRED.splitlines() if not line.startswith(key + "="))
    with pytest.raises(BackupError, match=key):
        load_config(_write_cfg(tmp_path, text))


def test_load_config_bad_line_does_not_leak_it(tmp_path):
    with pytest.raises(BackupError) as e:
        load_config(_write_cfg(tmp_path, REQUIRED + "topsecretgarbage\n"))
    assert "topsecretgarbage" not in str(e.value)


# ---------- второй раунд ----------


async def _admin(dsn: str, sql: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def test_verify_counts_through_tools_role_for_non_superuser_app(cfg):
    """Боевая форма: приложение — обычная роль-владелец таблиц, инструменты — суперпользователь."""
    role = f"app_{uuid.uuid4().hex[:8]}"
    parts = urlsplit(cfg.dsn)
    tools_dsn = cfg.dsn
    await _admin(
        cfg.dsn,
        f"create role {role} login; grant all on schema public to {role};"
        f"create table owned_a (x int); create table owned_b (x int);"
        f"insert into owned_a values (1), (2); insert into owned_b values (1);"
        f"alter table owned_a owner to {role}; alter table owned_b owner to {role};"
        f"alter table users owner to {role}; alter table purchases owner to {role};",
    )
    try:
        cfg.dsn = f"postgresql://{role}@{parts.hostname}:{parts.port}{parts.path}"
        cfg.tools_dsn = tools_dsn
        snap = await daily(cfg, today=D)
        expected = {"users": 3, "purchases": 2, "owned_a": 2, "owned_b": 1}
        assert json.loads((snap / "manifest.json").read_text())["counts"] == expected
        assert await verify(cfg, snap) == expected
        assert await _verify_dbs(tools_dsn) == []
    finally:
        await _admin(tools_dsn, f"drop owned by {role}; drop role {role}")


async def test_verify_counts_table_names_with_special_characters(cfg):
    weird = "we ird|\"é\nx;'--"
    quoted = '"' + weird.replace('"', '""') + '"'
    await _sql(cfg.dsn, f"create table {quoted} (a int); insert into {quoted} values (1), (2);")
    snap = await daily(cfg, today=D)
    counts = json.loads((snap / "manifest.json").read_text())["counts"]
    assert counts[weird] == 2
    assert await verify(cfg, snap) == counts


async def test_verify_counting_failure_is_backup_error_and_drops_db(cfg, monkeypatch):
    snap = await daily(cfg, today=D)
    real = backup.run_pg

    async def garbage_for_psql(pg_exec, argv, *, env, stdin=None, stdout=None):
        if argv[0] == "psql" and stdout is not None:
            stdout.write_bytes(b"not hex at all\n")
            return None
        return await real(pg_exec, argv, env=env, stdin=stdin, stdout=stdout)

    monkeypatch.setattr(backup, "run_pg", garbage_for_psql)
    with pytest.raises(BackupError):
        await verify(cfg, snap)
    assert await _verify_dbs(cfg.dsn) == []


async def test_verify_tool_failure_in_counting_is_backup_error(cfg, monkeypatch):
    snap = await daily(cfg, today=D)
    real = backup.run_pg

    async def fail_psql(pg_exec, argv, *, env, stdin=None, stdout=None):
        if argv[0] == "psql":
            raise BackupError("psql завершился с кодом 2")
        return await real(pg_exec, argv, env=env, stdin=stdin, stdout=stdout)

    monkeypatch.setattr(backup, "run_pg", fail_psql)
    with pytest.raises(BackupError, match="psql"):
        await verify(cfg, snap)
    assert await _verify_dbs(cfg.dsn) == []


@pytest.mark.parametrize("name", ["2020-01-01\n", ".2026-11-25.old\n"])
async def test_names_with_trailing_newline_are_not_copies(cfg, name):
    d = cfg.backup_dir / "daily"
    for day in range(18, 25):
        await daily(cfg, today=date(2026, 11, day))
    (d / name).mkdir()
    (d / name / "x").write_text("x")
    removed = rotate(cfg.backup_dir, keep_daily=7, keep_weekly=4)
    assert removed == [] and (d / name / "x").exists()
    await daily(cfg, today=date(2026, 11, 25))  # очистка рабочих папок тоже не трогает такое имя
    assert (d / name / "x").exists() and not (d / "2026-11-25\n").exists()


async def test_older_date_than_kept_copies_is_refused_and_copy_stays(cfg):
    for day in range(18, 25):
        await daily(cfg, today=date(2026, 11, day))
    with pytest.raises(BackupError, match="старше"):
        await daily(cfg, today=date(2026, 11, 10))
    names = sorted(p.name for p in (cfg.backup_dir / "daily").iterdir())
    assert names == ["2026-11-10"] + [f"2026-11-{d}" for d in range(18, 25)]


async def test_older_weekly_date_than_kept_copies_is_refused(cfg):
    weekly = cfg.backup_dir / "weekly"
    _make_copies(cfg.backup_dir, "weekly", ["2026-11-08", "2026-11-15", "2026-11-22", "2026-11-29"])
    with pytest.raises(BackupError, match="старше"):
        await daily(cfg, today=date(2026, 11, 1))  # воскресенье, старше всех недельных
    assert sorted(p.name for p in weekly.iterdir()) == [
        "2026-11-01",
        "2026-11-08",
        "2026-11-15",
        "2026-11-22",
        "2026-11-29",
    ]
    assert (cfg.backup_dir / "daily/2026-11-01").is_dir()


async def test_existing_dirs_are_tightened_to_0700(cfg):
    for d in (cfg.backup_dir, cfg.backup_dir / "daily", cfg.backup_dir / "weekly"):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o755)
    await daily(cfg, today=D)
    for d in (cfg.backup_dir, cfg.backup_dir / "daily", cfg.backup_dir / "weekly"):
        assert _mode(d) == 0o700, d


async def test_verify_drops_only_stale_databases_with_its_own_marker(cfg):
    marker = backup._verify_marker(cfg.backup_dir)
    own_stale = f"duckbase_verify_{marker}_deadbeef"
    foreign = "duckbase_verify_aaaaaa_deadbeef"  # другой проект на том же кластере
    names = [own_stale, foreign, "duckbase_verify_deadbeef", "duckbase_verify_keep_me"]
    for name in names:
        await _admin(cfg.dsn, f'create database "{name}"')
    try:
        snap = await daily(cfg, today=D)
        await verify(cfg, snap)
        assert sorted(await _verify_dbs(cfg.dsn)) == sorted(set(names) - {own_stale})
    finally:
        for name in names:
            await _admin(cfg.dsn, f'drop database if exists "{name}"')


def test_verify_marker_depends_on_resolved_backup_dir(tmp_path):
    a = backup._verify_marker(tmp_path / "a")
    assert len(a) == 6 and a == backup._verify_marker(tmp_path / "x" / ".." / "a")
    assert a != backup._verify_marker(tmp_path / "b")


async def test_verify_runs_full_config_check(cfg, tmp_path):
    snap = await daily(cfg, today=D)
    bad = dataclasses.replace(cfg, storage_dir=tmp_path / "no-such-dir")
    with pytest.raises(BackupError, match="storage_dir"):
        await verify(bad, snap)
    bad = dataclasses.replace(cfg, keep_daily=0)
    with pytest.raises(BackupError, match="keep_daily"):
        await verify(bad, snap)


async def test_verify_refuses_while_backup_lock_is_held(cfg):
    snap = await daily(cfg, today=D)
    fd = backup._acquire_lock(cfg.backup_dir)
    try:
        with pytest.raises(BackupError, match="уже выполняется"):
            await verify(cfg, snap)
    finally:
        os.close(fd)
    assert await verify(cfg, snap) == {"users": 3, "purchases": 2}


async def test_weekly_tree_falls_back_to_copy_when_links_fail(cfg, monkeypatch):
    snap_dir = None

    def no_links(*a, **kw):
        raise OSError("cross-device")

    monkeypatch.setattr(os, "link", no_links)
    snap_dir = await daily(cfg, today=date(2026, 11, 29))
    w = cfg.backup_dir / "weekly/2026-11-29"
    for rel in ("db.dump", "manifest.json", "files/public/avatars/1.webp"):
        assert (w / rel).read_bytes() == (snap_dir / rel).read_bytes()
        assert (w / rel).stat().st_ino != (snap_dir / rel).stat().st_ino


def test_snapshot_files_copies_when_size_changed_but_mtime_same(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    f = src / "f.txt"
    f.write_bytes(b"12345")
    snapshot_files(src, tmp_path / "c1/files", None)
    st = f.stat()
    f.write_bytes(b"123456789")
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    snapshot_files(src, tmp_path / "c2/files", tmp_path / "c1")
    c1, c2 = tmp_path / "c1/files/f.txt", tmp_path / "c2/files/f.txt"
    assert c1.read_bytes() == b"12345" and c2.read_bytes() == b"123456789"
    assert c1.stat().st_ino != c2.stat().st_ino
