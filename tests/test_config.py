"""Единый реестр ключей конфига проекта: `config.KEYS`."""

import pytest

from duckbase import config
from duckbase.backup import load_config
from duckbase.errors import BackupError

REQUIRED = {
    "DUCKBASE_PROJECT": "demo",
    "DUCKBASE_DSN": "postgresql://demo:pw@127.0.0.1:5433/demo",
    "DUCKBASE_STORAGE_DIR": "/tmp",
    "DUCKBASE_BACKUP_DIR": "/var/backups/duckbase/demo",
}


def test_registry_has_every_key_the_client_and_the_backup_read():
    names = {k.name for k in config.KEYS}
    assert {
        "DUCKBASE_PROJECT",
        "DUCKBASE_DSN",
        "DUCKBASE_STORAGE_DIR",
        "DUCKBASE_BACKUP_DIR",
        "DUCKBASE_PG_EXEC",
        "DUCKBASE_PG_TOOLS_DSN",
        "DUCKBASE_AGE_RECIPIENT",
        "DUCKBASE_TG_TOKEN",
        "DUCKBASE_TG_CHAT",
        "DUCKBASE_ALERT_CHATS",
        "DUCKBASE_SIGNING_KEY",
        "DUCKBASE_PUBLIC_URL",
        "DUCKBASE_POOL_MAX",
    } <= names


def test_registry_entries_are_well_formed():
    names = [k.name for k in config.KEYS]
    assert len(names) == len(set(names))
    for k in config.KEYS:
        assert k.name.startswith("DUCKBASE_") and k.description.strip()
    assert {k.name for k in config.KEYS if k.required} == set(REQUIRED)
    secrets = {k.name for k in config.KEYS if k.secret}
    assert {"DUCKBASE_DSN", "DUCKBASE_SIGNING_KEY", "DUCKBASE_TG_TOKEN"} <= secrets
    assert "DUCKBASE_PUBLIC_URL" not in secrets


def test_load_config_accepts_every_key_of_the_registry(tmp_path):
    values = {**REQUIRED, **{k.name: "x" for k in config.KEYS if not k.required}}
    values["DUCKBASE_POOL_MAX"] = "4"
    values["DUCKBASE_PG_EXEC"] = ""
    values["DUCKBASE_TZ"] = "Asia/Tashkent"
    p = tmp_path / "demo.env"
    p.write_text(config.render_env(values), encoding="utf-8")
    assert load_config(p).project == "demo"


def test_unknown_key_is_still_loud_and_value_is_not_echoed(tmp_path):
    p = tmp_path / "demo.env"
    p.write_text(config.render_env(REQUIRED) + "DUCKBASE_SIGNING_KAY=topsecret\n", encoding="utf-8")
    with pytest.raises(BackupError, match="DUCKBASE_SIGNING_KAY") as e:
        load_config(p)
    assert "topsecret" not in str(e.value)
    with pytest.raises(BackupError, match="DUCKBASE_SIGNING_KAY"):
        config.read_env(p)


def test_lenient_read_skips_unknown_keys_only(tmp_path):
    p = tmp_path / "demo.env"
    p.write_text(config.render_env(REQUIRED) + "DUCKBASE_SIGNING_KAY=topsecret\n", encoding="utf-8")
    assert config.read_env(p, strict=False) == REQUIRED


def test_malformed_line_never_echoes_its_text(tmp_path):
    # «KEY: значение» вместо «KEY=значение»: всё до первого `=` — не имя ключа, а кусок значения с паролем
    p = tmp_path / "demo.env"
    bad = "DUCKBASE_DSN: postgresql://u:topsecret@h/db?sslmode=disable\n"
    p.write_text(config.render_env(REQUIRED) + bad, encoding="utf-8")
    with pytest.raises(BackupError, match="строка") as e:
        config.read_env(p)
    assert "topsecret" not in str(e.value) and "postgresql" not in str(e.value)


def test_lenient_read_skips_malformed_lines_too(tmp_path):
    # нестрогое чтение нужно только чтобы послать тревогу о самом файле — кривая строка не должна её отменить
    p = tmp_path / "demo.env"
    bad = "без знака равенства\nDUCKBASE_DSN: postgresql://u:topsecret@h/db?sslmode=disable\n"
    p.write_text(config.render_env(REQUIRED) + bad, encoding="utf-8")
    assert config.read_env(p, strict=False) == REQUIRED
    with pytest.raises(BackupError, match="строка"):
        config.read_env(p)


def test_project_name_description_matches_the_real_rule():
    from duckbase.server import PROJECT_RE

    text = config.BY_NAME["DUCKBASE_PROJECT"].description
    assert "`.`" not in text and "`-`" not in text and "2" in text and "31" in text
    assert PROJECT_RE.fullmatch("demo_1") and not PROJECT_RE.fullmatch("demo-1")


def test_render_then_read_round_trips(tmp_path):
    values = {**REQUIRED, "DUCKBASE_SIGNING_KEY": "a=b=c", "DUCKBASE_PUBLIC_URL": "https://x.example/p?q=1"}
    p = tmp_path / "demo.env"
    p.write_text(config.render_env(values), encoding="utf-8")
    assert config.read_env(p) == values


def test_render_refuses_newline_and_unknown_key():
    with pytest.raises(ValueError, match="DUCKBASE_DSN"):
        config.render_env({**REQUIRED, "DUCKBASE_DSN": "a\nb"})
    with pytest.raises(ValueError, match="DUCKBASE_NOPE"):
        config.render_env({**REQUIRED, "DUCKBASE_NOPE": "x"})


def test_markdown_table_lists_every_key_once():
    table = config.markdown_table()
    for k in config.KEYS:
        assert table.count(f"`{k.name}`") == 1
    assert "Секрет" in table
