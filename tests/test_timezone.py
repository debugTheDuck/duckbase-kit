"""Пояс суток копий: ключ DUCKBASE_TZ, проверка имени пояса, `duckbase init --timezone`, проверка doctor."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from duckbase import backup, config, doctor
from duckbase.backup import load_config
from duckbase.errors import BackupError

BASE = (
    "DUCKBASE_PROJECT=shop\nDUCKBASE_DSN=postgresql://u@h/db\n"
    "DUCKBASE_STORAGE_DIR=/srv/s\nDUCKBASE_BACKUP_DIR=/srv/b\n"
)


def write(tmp_path: Path, extra: str = "") -> Path:
    p = tmp_path / "shop.env"
    p.write_text(BASE + extra, encoding="utf-8")
    return p


@pytest.mark.parametrize("name", ["UTC", "Asia/Tashkent", "Europe/Berlin", "America/New_York"])
def test_known_zones_are_accepted(name):
    assert config.zone(name) is not None


@pytest.mark.parametrize("name", ["Mars/Base", "", "../etc/passwd", "UTC+5", "asia/tashkent "])
def test_unknown_zone_is_an_error_naming_it(name):
    with pytest.raises(BackupError, match="часовой пояс"):
        config.zone(name)


def test_missing_key_means_utc(tmp_path):
    assert load_config(write(tmp_path)).timezone == "UTC"


def test_key_is_read(tmp_path):
    assert load_config(write(tmp_path, "DUCKBASE_TZ=Asia/Tashkent\n")).timezone == "Asia/Tashkent"


def test_bad_key_fails_when_reading_the_file(tmp_path):
    with pytest.raises(BackupError, match="DUCKBASE_TZ"):
        load_config(write(tmp_path, "DUCKBASE_TZ=Mars/Base\n"))


def test_today_in_a_zone(monkeypatch):
    monkeypatch.setattr(backup, "_now", lambda: datetime(2026, 11, 28, 21, 30, tzinfo=UTC))
    assert backup._today("Asia/Tashkent").isoformat() == "2026-11-29"
    assert backup._today("UTC").isoformat() == "2026-11-28"
    assert backup._today("America/New_York").isoformat() == "2026-11-28"


# ---------- doctor ----------


def timer(systemd_dir: Path, zone: str) -> None:
    systemd_dir.mkdir(parents=True, exist_ok=True)
    (systemd_dir / "duckbase-backup-weekly@.timer").write_text(
        f"[Timer]\nOnCalendar=Sun *-*-* 03:30:00 {zone}\nPersistent=true\n", encoding="utf-8"
    )


def test_doctor_warns_when_the_key_is_missing(tmp_path):
    timer(tmp_path / "sd", "UTC")
    c = doctor.check_backup_timezone({}, "UTC", tmp_path / "sd")
    assert c.level == doctor.WARN and "DUCKBASE_TZ" in c.text


def test_doctor_warns_when_the_weekly_timer_runs_in_another_zone(tmp_path):
    timer(tmp_path / "sd", "Asia/Tashkent")
    c = doctor.check_backup_timezone({"DUCKBASE_TZ": "UTC"}, "UTC", tmp_path / "sd")
    assert c.level == doctor.WARN and "Asia/Tashkent" in c.text and "UTC" in c.text


def test_doctor_is_ok_when_they_match(tmp_path):
    timer(tmp_path / "sd", "Asia/Tashkent")
    c = doctor.check_backup_timezone({"DUCKBASE_TZ": "Asia/Tashkent"}, "Asia/Tashkent", tmp_path / "sd")
    assert c.level == doctor.OK and "Asia/Tashkent" in c.text


def test_doctor_without_installed_timer_only_names_the_zone(tmp_path):
    c = doctor.check_backup_timezone({"DUCKBASE_TZ": "Europe/Berlin"}, "Europe/Berlin", tmp_path / "none")
    assert c.level == doctor.OK and "Europe/Berlin" in c.text


def test_doctor_timer_without_zone_counts_as_server_local_time(tmp_path):
    sd = tmp_path / "sd"
    sd.mkdir()
    (sd / "duckbase-backup-weekly@.timer").write_text("[Timer]\nOnCalendar=Sun *-*-* 03:30:00\n", encoding="utf-8")
    c = doctor.check_backup_timezone({"DUCKBASE_TZ": "UTC"}, "UTC", sd)
    assert c.level == doctor.WARN and "местному времени сервера" in c.text
