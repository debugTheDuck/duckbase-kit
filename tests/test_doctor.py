"""`duckbase doctor`: каждая проверка — маленькая функция, вызываемая отдельно."""

import getpass
import json
import os
import time

import asyncpg
import pytest

from duckbase import doctor
from duckbase.backup import BackupConfig
from duckbase.doctor import FAIL, OK, WARN

USER = getpass.getuser()


def test_check_levels_are_the_three_words():
    assert (OK, WARN, FAIL) == ("OK", "ПРЕДУПРЕЖДЕНИЕ", "ОШИБКА")
    assert doctor.format_check(doctor.Check(WARN, "текст")).startswith("ПРЕДУПРЕЖДЕНИЕ")


@pytest.mark.parametrize(
    ("mode", "level"), [(0o600, OK), (0o640, OK), (0o644, FAIL), (0o660, FAIL), (0o750, FAIL), (0o666, FAIL)]
)
def test_env_mode_not_more_permissive_than_0640(tmp_path, mode, level):
    p = tmp_path / "x.env"
    p.write_text("")
    p.chmod(mode)
    assert doctor.check_env_mode(p).level == level


async def test_database_answers(dsn):
    assert (await doctor.check_database(dsn)).level == OK


async def test_database_down_is_error_without_leaking_the_dsn():
    c = await doctor.check_database("postgresql://u:topsecretpw@127.0.0.1:1/x")
    assert c.level == FAIL and "topsecretpw" not in c.text


async def test_timezone_must_be_utc(dsn):
    conn = await asyncpg.connect(dsn)
    try:
        name = await conn.fetchval("select current_database()")
        await conn.execute(f"alter database \"{name}\" set timezone = 'Asia/Tashkent'")
    finally:
        await conn.close()
    assert (await doctor.check_timezone(dsn)).level == FAIL
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f"alter database \"{name}\" set timezone = 'UTC'")
    finally:
        await conn.close()
    assert (await doctor.check_timezone(dsn)).level == OK


def test_storage_dirs_exist(tmp_path):
    assert doctor.check_storage_dirs(tmp_path, None).level == FAIL
    (tmp_path / "public").mkdir()
    assert doctor.check_storage_dirs(tmp_path, None).level == FAIL
    (tmp_path / "private").mkdir()
    assert doctor.check_storage_dirs(tmp_path, USER).level == OK


@pytest.mark.skipif(os.geteuid() == 0, reason="от root владелец всегда root")
def test_storage_dirs_owner_must_match_the_named_user(tmp_path):
    (tmp_path / "public").mkdir()
    (tmp_path / "private").mkdir()
    assert doctor.check_storage_dirs(tmp_path, "root").level == FAIL
    assert doctor.check_storage_dirs(tmp_path, "no_such_user_xyz").level == FAIL


def test_storage_dirs_without_named_user_warn_when_owned_by_root(tmp_path, monkeypatch):
    (tmp_path / "public").mkdir()
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(doctor, "_owner_name", lambda p: "root")
    assert doctor.check_storage_dirs(tmp_path, None).level == WARN


def _tree(tmp_path):
    for kind in ("public", "private"):
        (tmp_path / kind).mkdir()
    for i in range(7):
        (tmp_path / "private" / "docs" / f"d{i}").mkdir(parents=True)
    (tmp_path / "private" / "docs" / "a.pdf").write_bytes(b"x")
    (tmp_path / "public" / "pics").mkdir()
    (tmp_path / "public" / "pics" / "link").symlink_to(tmp_path / "private" / "docs" / "a.pdf")


def _owned_by_root_below(monkeypatch, tmp_path):
    """Всё ниже папок (кроме самих public/ и private/) «принадлежит root»."""
    real = doctor._entry_uid
    tops = {tmp_path / "public", tmp_path / "private"}
    monkeypatch.setattr(doctor, "_entry_uid", lambda p: real(p) if p in tops else 0)


def test_storage_entries_owned_by_someone_else_fail_with_user(tmp_path, monkeypatch):
    _tree(tmp_path)
    assert doctor.check_storage_dirs(tmp_path, USER).level == OK
    _owned_by_root_below(monkeypatch, tmp_path)
    c = doctor.check_storage_dirs(tmp_path, USER)
    assert c.level == FAIL
    assert "10" in c.text  # docs, d0…d6, a.pdf, pics; ссылка не считается
    assert c.text.count(str(tmp_path)) <= 5 + 2  # не больше пяти путей и сами папки в команде chown
    assert f"chown -R {USER}:" in c.text and "link" not in c.text


def test_storage_entries_owned_by_root_warn_without_user(tmp_path, monkeypatch):
    _tree(tmp_path)
    assert doctor.check_storage_dirs(tmp_path, None).level == OK
    _owned_by_root_below(monkeypatch, tmp_path)
    c = doctor.check_storage_dirs(tmp_path, None)
    assert c.level == WARN and "root" in c.text and "chown -R" in c.text and "10" in c.text


def test_bucket_in_both_folders_is_error(tmp_path):
    for kind in ("public", "private"):
        (tmp_path / kind / "docs").mkdir(parents=True)
    assert doctor.check_buckets(tmp_path).level == FAIL
    (tmp_path / "private" / "docs").rmdir()
    (tmp_path / "private" / "other").mkdir()
    assert doctor.check_buckets(tmp_path).level == OK


def test_age_recipient_required():
    assert doctor.check_age_recipient(None).level == FAIL
    assert doctor.check_age_recipient("").level == FAIL
    pyrage = pytest.importorskip("pyrage")
    public = str(pyrage.x25519.Identity.generate().to_public())
    assert doctor.check_age_recipient(public).level == OK
    assert doctor.check_age_recipient("age1notakey").level == FAIL


def _copy(tmp_path, name, age_hours):
    d = tmp_path / "daily" / name
    d.mkdir(parents=True)
    m = d / "manifest.json"
    m.write_text(json.dumps({}))
    t = time.time() - age_hours * 3600
    os.utime(m, (t, t))


def test_last_daily_copy_age(tmp_path):
    assert doctor.check_last_daily(tmp_path).level == WARN  # копий ещё нет — предупреждение, не ошибка
    _copy(tmp_path, "2026-01-01", 100)
    assert doctor.check_last_daily(tmp_path).level == FAIL
    # копии каждые 3 часа: старше 7 часов — пропущены два запуска подряд
    _copy(tmp_path, "2026-01-02", 6)
    assert doctor.check_last_daily(tmp_path).level == OK
    _copy(tmp_path, "2026-01-03", 8)  # берётся самая свежая по имени
    assert doctor.check_last_daily(tmp_path).level == FAIL


def test_last_daily_ignores_unfinished_copy_without_manifest(tmp_path):
    (tmp_path / "daily" / "2026-01-05").mkdir(parents=True)
    assert doctor.check_last_daily(tmp_path).level == WARN


def test_disk_space_threshold(tmp_path):
    gb = 1024**3

    def usage(free):
        return lambda _p: type("U", (), {"free": free})()

    assert doctor.check_disk(tmp_path, usage=usage(3 * gb)).level == OK
    assert doctor.check_disk(tmp_path, usage=usage(2 * gb)).level == FAIL  # строго больше 2 ГБ
    assert doctor.check_disk(tmp_path / "нет" / "такой", usage=usage(3 * gb)).level == OK  # ближайший существующий


async def test_tools_path_answers_select_1(dsn):
    cfg = BackupConfig("p", dsn, None, None, [])
    assert (await doctor.check_tools(cfg)).level == OK


async def test_tools_path_broken_is_error(dsn):
    cfg = BackupConfig("p", dsn, None, None, ["/no/such/tool"])
    c = await doctor.check_tools(cfg)
    assert c.level == FAIL and dsn not in c.text


def test_signing_key_required():
    assert doctor.check_signing_key({}).level == FAIL
    assert doctor.check_signing_key({"DUCKBASE_SIGNING_KEY": ""}).level == FAIL
    assert doctor.check_signing_key({"DUCKBASE_SIGNING_KEY": "k"}).level == OK


def test_optional_keys_warn_but_do_not_fail():
    checks = doctor.check_optional({})
    assert checks and all(c.level == WARN for c in checks)
    text = " ".join(c.text for c in checks)
    for key in ("DUCKBASE_PUBLIC_URL", "DUCKBASE_TG_TOKEN", "DUCKBASE_TG_CHAT", "DUCKBASE_ALERT_CHATS"):
        assert key in text
    full = {k: "x" for k in ("DUCKBASE_PUBLIC_URL", "DUCKBASE_TG_TOKEN", "DUCKBASE_TG_CHAT", "DUCKBASE_ALERT_CHATS")}
    assert all(c.level == OK for c in doctor.check_optional(full))


async def test_text_order_is_one_information_line(dsn):
    c = await doctor.check_text_order(dsn)
    assert c.level == OK and c.text.startswith("порядок текста: ")
    assert ("побайтовый" in c.text) or ("языковой" in c.text)
    assert "локаль базы" in c.text and "провайдер" in c.text and "\n" not in c.text


async def test_text_order_never_fails_even_without_a_database():
    c = await doctor.check_text_order("postgresql://u:topsecretpw@127.0.0.1:1/x")
    assert c.level == OK and "не проверен" in c.text and "topsecretpw" not in c.text


async def test_run_doctor_prints_the_text_order_line(dsn, tmp_path):
    lines: list[str] = []
    await doctor.run_doctor(_env_file(tmp_path, dsn), "demo", say=lines.append)
    assert sum("порядок текста" in line for line in lines) == 1


def test_live_marker_is_information(tmp_path):
    marker = tmp_path / "p.live"
    c = doctor.check_live_marker(marker)
    assert c.level == OK and "нет" in c.text
    marker.write_text("2026-11-26\n")
    c = doctor.check_live_marker(marker)
    assert c.level == OK and "2026-11-26" in c.text


async def test_run_doctor_exit_code_follows_failures(dsn, tmp_path):
    from duckbase import config

    storage = tmp_path / "storage"
    (storage / "public").mkdir(parents=True)
    (storage / "private").mkdir()
    bk = tmp_path / "bk"
    bk.mkdir()
    values = {
        "DUCKBASE_PROJECT": "demo",
        "DUCKBASE_DSN": dsn,
        "DUCKBASE_STORAGE_DIR": str(storage),
        "DUCKBASE_BACKUP_DIR": str(bk),
        "DUCKBASE_SIGNING_KEY": "k",
    }
    env = tmp_path / "demo.env"
    env.write_text(config.render_env(values))
    env.chmod(0o640)
    lines: list[str] = []
    code = await doctor.run_doctor(env, "demo", say=lines.append)
    assert code == 1  # нет ключа age и база не в UTC? — как минимум age
    assert any(line.startswith("ОШИБКА") and "AGE" in line for line in lines)
    assert dsn not in "\n".join(lines)


def _env_file(tmp_path, dsn):
    from duckbase import config

    storage = tmp_path / "storage"
    (storage / "public").mkdir(parents=True)
    (storage / "private").mkdir()
    (tmp_path / "bk").mkdir()
    env = tmp_path / "demo.env"
    env.write_text(
        config.render_env(
            {
                "DUCKBASE_PROJECT": "demo",
                "DUCKBASE_DSN": dsn,
                "DUCKBASE_STORAGE_DIR": str(storage),
                "DUCKBASE_BACKUP_DIR": str(tmp_path / "bk"),
                "DUCKBASE_SIGNING_KEY": "k",
            }
        )
    )
    env.chmod(0o640)
    return env


async def test_a_raising_check_becomes_one_error_line_and_the_rest_still_run(dsn, tmp_path, monkeypatch):
    def boom(values):
        raise RuntimeError("postgresql://u:secret@h/db")

    monkeypatch.setattr(doctor, "check_signing_key", boom)
    lines: list[str] = []
    code = await doctor.run_doctor(_env_file(tmp_path, dsn), "demo", say=lines.append)
    text = "\n".join(lines)
    assert code == 1 and "secret" not in text
    bad = [line for line in lines if "RuntimeError" in line]
    assert len(bad) == 1 and bad[0].startswith("ОШИБКА")
    assert any("метк" in line and "боевой базы" in line for line in lines)  # последняя проверка всё равно выполнена


async def test_malformed_dsn_prints_lines_and_returns_1_without_traceback(tmp_path, capsys):
    lines: list[str] = []
    code = await doctor.run_doctor(_env_file(tmp_path, "это не dsn: s3cret"), "demo", say=lines.append)
    assert code == 1 and len(lines) >= 10
    assert "s3cret" not in "\n".join(lines) and "Traceback" not in "\n".join(lines)


async def test_each_line_is_printed_as_soon_as_its_check_finishes(dsn, tmp_path, monkeypatch):
    lines: list[str] = []
    seen: list[int] = []

    def late(values):
        seen.append(len(lines))
        return doctor.Check(OK, "поздняя")

    monkeypatch.setattr(doctor, "check_signing_key", late)
    await doctor.run_doctor(_env_file(tmp_path, dsn), "demo", say=lines.append)
    assert seen and seen[0] >= 5  # к этому моменту предыдущие проверки уже напечатаны


async def test_text_order_names_the_icu_locale_of_an_icu_database(pg_server):
    # у базы на ICU datcollate — от кластера, а сортирует локаль ICU: её и надо сверять с Supabase
    import uuid
    from urllib.parse import urlsplit, urlunsplit

    import asyncpg

    name = f"icu{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(pg_server)
    try:
        await admin.execute(f"create database \"{name}\" template template0 locale_provider icu icu_locale 'en-US'")
        c = await doctor.check_text_order(urlunsplit(urlsplit(pg_server)._replace(path=f"/{name}")))
    finally:
        await admin.execute(f'drop database if exists "{name}" with (force)')
        await admin.close()
    assert "языковой" in c.text and "провайдер icu" in c.text and "локаль ICU en-US" in c.text


async def test_alert_sends_one_message_with_every_failed_check(dsn, tmp_path, monkeypatch):
    # duckbase doctor --alert по таймеру: проваленная проверка (нет копии, мало места) не должна остаться незамеченной
    from duckbase import shipping

    sent = []

    async def fake_alert(cfg, step, error):
        sent.append((cfg.project, step, str(error)))

    monkeypatch.setattr(shipping, "alert", fake_alert)
    lines: list[str] = []
    code = await doctor.run_doctor(_env_file(tmp_path, dsn), "demo", say=lines.append, alert=True)
    # 3 — «проверки провалены, тревога отправлена»: systemd считает это успехом юнита, а падение самого doctor (1) — нет
    assert code == 3
    assert len(sent) == 1
    project, step, text = sent[0]
    assert project == "demo" and "doctor" in step
    failed = [line for line in lines if line.startswith("ОШИБКА")]
    assert failed and all(line.split(None, 1)[1] in text for line in failed)
    assert dsn not in text


async def test_without_alert_flag_nothing_is_sent(dsn, tmp_path, monkeypatch):
    from duckbase import shipping

    sent = []

    async def fake_alert(cfg, step, error):
        sent.append(step)

    monkeypatch.setattr(shipping, "alert", fake_alert)
    assert await doctor.run_doctor(_env_file(tmp_path, dsn), "demo", say=lambda _: None) == 1
    assert sent == []
