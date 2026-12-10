"""Серверный набор: compose, шаблон nginx, юниты systemd; доставка набора в wheel и `copy_kit`."""

import importlib.util
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

from duckbase import server

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
KIT = [
    "compose.yml",
    "nginx/duckbase-http.conf",
    "nginx/storage.conf.template",
    "systemd/duckbase-backup-daily@.service",
    "systemd/duckbase-backup-daily@.timer",
    "systemd/duckbase-backup-weekly@.service",
    "systemd/duckbase-backup-weekly@.timer",
    "systemd/duckbase-doctor@.service",
    "systemd/duckbase-doctor@.timer",
]


def read(rel: str) -> str:
    return (SERVER / rel).read_text(encoding="utf-8")


def locations(text: str) -> dict[str, str]:
    """Тела `location …{}` шаблона: путь → текст (тело — до закрывающей скобки в начале строки)."""
    return {m.group(1): m.group(2) for m in re.finditer(r"location\s+(?:\^~\s+)?(\S+)\s*\{\n(.*?)\n\}", text, re.S)}


# ---------- compose ----------


def test_compose_has_no_interpolation_and_only_postgres():
    """Любая переменная `${…}` в файле ломает обычные `up`/`ps`: compose подставляет значения во весь файл."""
    text = read("compose.yml")
    assert "${" not in text
    doc = yaml.safe_load(text)
    assert doc["name"] == "duckbase" and set(doc["services"]) == {"postgres"}


def test_compose_pins_the_spec_values():
    c = yaml.safe_load(read("compose.yml"))["services"]
    pg = c["postgres"]
    assert pg["image"] == "postgres:17-alpine" and pg["container_name"] == "duckbase-postgres"
    assert pg["ports"] == ["127.0.0.1:5433:5432"] and pg["mem_limit"] == "384m"
    assert pg["restart"] == "unless-stopped"
    assert "/var/lib/duckbase/pg:/var/lib/postgresql/data" in pg["volumes"]
    assert pg["environment"]["POSTGRES_PASSWORD_FILE"] == "/run/secrets/pg_admin"
    for opt in ("shared_buffers=64MB", "max_connections=30", "timezone=UTC", "log_min_duration_statement=500"):
        assert opt in pg["command"]
    assert "pg_isready" in " ".join(pg["healthcheck"]["test"])
    secrets = yaml.safe_load(read("compose.yml"))["secrets"]
    assert secrets["pg_admin"]["file"] == "/etc/duckbase/postgres.pass"
    assert pg["secrets"] == ["pg_admin"]


def test_the_kit_has_no_pgweb_any_more():
    # студия ходит в Postgres сама: отдельного контейнера и файла compose для неё нет
    assert not (SERVER / "compose.pgweb.yml").exists()
    assert "pgweb" not in read("compose.yml")


@pytest.mark.parametrize(("rel", "service"), [("compose.yml", "postgres")])
def test_container_logs_are_capped(rel, service):
    # log_min_duration_statement пишет запросы со значениями: без предела журнал docker растёт без конца
    logging = yaml.safe_load(read(rel))["services"][service]["logging"]
    assert logging == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}


# ---------- nginx ----------


def test_nginx_template_warns_about_the_trailing_slash_of_backend():
    head = read("nginx/storage.conf.template").split("location", 1)[0]
    assert "{{BACKEND}}" in head and "без завершающей косой черты" in head


def test_nginx_template_keeps_private_internal():
    t = read("nginx/storage.conf.template")
    private_block = t.split("location ^~ /_duckbase_private/")[1]
    assert "internal;" in private_block and "/private/" in private_block
    assert (
        "/private/" not in t.split("location ^~ /_duckbase_private/")[0]
    )  # ни одна внешняя локация не смотрит в private


def test_nginx_template_has_only_the_two_placeholders_and_three_locations():
    t = read("nginx/storage.conf.template")
    assert set(re.findall(r"\{\{(\w+)\}\}", t)) == {"STORAGE", "BACKEND"}
    assert set(locations(t)) == {"/storage/v1/object/public/", "/storage/v1/object/sign/", "/_duckbase_private/"}


def test_nginx_template_has_no_try_files():
    assert "try_files" not in read("nginx/storage.conf.template")


def test_nginx_file_locations_have_every_header_themselves():
    """`add_header` в location заменяет унаследованные, поэтому все заголовки — в каждой файловой локации."""
    locs = locations(read("nginx/storage.conf.template"))
    for path in ("/storage/v1/object/public/", "/_duckbase_private/"):
        body = locs[path]
        assert 'add_header X-Content-Type-Options "nosniff"' in body
        assert "add_header Content-Security-Policy $duckbase_csp" in body
    assert 'add_header Cache-Control "public, max-age=3600"' in locs["/storage/v1/object/public/"]


def test_all_three_locations_are_prefix_priority_so_a_projects_regex_locations_cannot_win():
    t = read("nginx/storage.conf.template")
    for path in ("/storage/v1/object/public/", "/storage/v1/object/sign/", "/_duckbase_private/"):
        assert f"location ^~ {path} {{" in t


def test_sign_location_forwards_the_client_headers():
    """`proxy_set_header` в location заменяет все унаследованные, поэтому все нужные — здесь."""
    body = locations(read("nginx/storage.conf.template"))["/storage/v1/object/sign/"]
    for line in (
        "proxy_set_header Host $host;",
        "proxy_set_header X-Real-IP $remote_addr;",
        "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
    ):
        assert line in body


def _csp_pattern() -> re.Pattern:
    t = read("nginx/duckbase-http.conf")
    m = re.search(r'^\s*~\*(\S+)\s+"sandbox";', t, re.M)
    assert m, "в карте нет правила sandbox"
    return re.compile(m.group(1), re.I)


@pytest.mark.parametrize(
    "content_type",
    [
        "text/html",
        "text/html; charset=utf-8",
        "image/svg+xml",
        "application/xhtml+xml; charset=utf-8",
        "application/rss+xml",
        "application/atom+xml",
        "text/xml",
        "application/xml",
        "text/mathml",
        "TEXT/HTML",
    ],
)
def test_csp_map_sandboxes_every_xml_family_type(content_type):
    assert _csp_pattern().match(content_type)


@pytest.mark.parametrize(
    "content_type",
    ["image/png", "image/jpeg", "application/pdf", "text/plain", "application/json", "text/css", "video/mp4", ""],
)
def test_csp_map_leaves_other_types_alone(content_type):
    assert not _csp_pattern().match(content_type)


def test_nginx_http_snippet_is_a_map_only():
    t = read("nginx/duckbase-http.conf")
    assert "map $sent_http_content_type $duckbase_csp" in t
    assert '"sandbox"' in t and 'default ""' in t
    assert "server {" not in t and "location" not in t  # только контекст http


def test_nginx_template_never_points_an_external_location_into_private():
    for path, body in locations(read("nginx/storage.conf.template")).items():
        if path != "/_duckbase_private/":
            assert "private" not in body


# ---------- systemd ----------


def test_timer_templates_use_utc_until_kit_sets_a_zone():
    # копия дня обновляется каждые 3 часа (последняя за день остаётся): при сбое теряется не больше 3 часов
    assert "OnCalendar=*-*-* 00/3:10:00 UTC" in read("systemd/duckbase-backup-daily@.timer")
    assert "OnCalendar=Sun *-*-* 03:30:00 UTC" in read("systemd/duckbase-backup-weekly@.timer")
    for name in ("daily", "weekly"):
        t = read(f"systemd/duckbase-backup-{name}@.timer")
        assert "Persistent=true" in t and "WantedBy=timers.target" in t


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_services_run_the_command_as_root_after_docker(kind):
    s = read(f"systemd/duckbase-backup-{kind}@.service")
    assert f"ExecStart=/opt/duckbase/venv/bin/duckbase backup {kind} %i" in s
    for line in ("Type=oneshot", "User=root", "Nice=10", "After=docker.service", "Wants=docker.service"):
        assert line in s
    # зависший docker exec не держит .lock бэкапа вечно
    assert "TimeoutStartSec=3h" in s.splitlines()


def test_ci_runs_once_per_push_updates_apt_first_and_treats_warnings_as_errors():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    triggers = ci.get("on", ci.get(True))  # YAML 1.1 читает ключ `on` как True
    assert set(triggers) == {"push", "workflow_dispatch"}
    steps = ci["jobs"]["test"]["steps"]
    script = "\n".join(s.get("run", "") for s in steps)
    assert script.index("apt-get update") < script.index("apt-get install")
    assert any(s.get("run", "").strip() == "pytest -q -W error" for s in steps)


# ---------- набор в пакете ----------


def test_kit_source_finds_every_kit_file_in_the_source_tree():
    assert sorted(p.as_posix() for p in server.kit_files()) == sorted(KIT)


def test_copy_kit_copies_everything(tmp_path):
    copied = server.copy_kit(tmp_path / "kit")
    assert sorted(p.relative_to(tmp_path / "kit").as_posix() for p in copied) == sorted(KIT)
    assert (tmp_path / "kit/compose.yml").read_text() == read("compose.yml")


def test_copy_kit_refuses_to_overwrite_and_changes_nothing(tmp_path):
    dest = tmp_path / "kit"
    (dest / "nginx").mkdir(parents=True)
    (dest / "nginx" / "storage.conf.template").write_text("моё")
    with pytest.raises(server.InitError, match="storage.conf.template"):
        server.copy_kit(dest)
    assert (dest / "nginx" / "storage.conf.template").read_text() == "моё"
    assert not (dest / "compose.yml").exists()


def wheel_build_command(out: Path, *, uv: str | None, has_pip: bool) -> list[str] | None:
    """Команда сборки wheel: `uv build`, если есть uv; иначе `pip wheel` текущего Python; иначе None (пропуск)."""
    if uv:
        return [uv, "build", "--wheel", "-o", str(out), str(ROOT)]
    if has_pip:
        return [sys.executable, "-m", "pip", "wheel", str(ROOT), "--no-deps", "-w", str(out)]
    return None


def test_wheel_build_command_picks_uv_then_pip_then_nothing(tmp_path):
    assert wheel_build_command(tmp_path, uv="/bin/uv", has_pip=True)[1] == "build"
    assert wheel_build_command(tmp_path, uv=None, has_pip=True)[1:4] == ["-m", "pip", "wheel"]
    assert wheel_build_command(tmp_path, uv=None, has_pip=False) is None


def test_built_wheel_contains_the_kit(tmp_path):
    out = tmp_path / "wheel"
    cmd = wheel_build_command(out, uv=shutil.which("uv"), has_pip=importlib.util.find_spec("pip") is not None)
    if cmd is None:
        pytest.skip("нет ни uv, ни pip: wheel собрать нечем")
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    (wheel,) = out.glob("duckbase-*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    for rel in KIT:
        assert f"duckbase/_server/{rel}" in names
    # интерфейс студии едет в том же пакете — целиком, вместе с лицензиями шрифтов и значков
    static = ROOT / "src" / "duckbase" / "_studio"
    shipped = sorted(
        p.relative_to(static).as_posix() for p in static.rglob("*") if p.is_file() and p.name != ".DS_Store"
    )
    assert {"index.html", "studio.css", "studio.js", "core.mjs", "icons.svg", "LICENSE-tabler-icons.txt"} <= set(
        shipped
    )
    assert {f"fonts/OFL-{n}.txt" for n in ("Inter", "InterTight", "MartianMono")} <= set(shipped)
    for rel in shipped:
        assert f"duckbase/_studio/{rel}" in names, rel
    assert "duckbase/studio.py" in names
    # тесты и исходники значков в пакет не попадают
    assert not [n for n in names if n.startswith(("tests/", "studio/")) or "/tests/" in n]


def test_version_is_the_same_everywhere_and_install_lines_pin_its_tag():
    import tomllib

    import duckbase

    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert duckbase.__version__ == version
    for doc in ("README.md", "docs/CONNECT.md", "docs/SERVER.md"):
        # раздел «Обновление» показывает на примере следующую версию: он в сверку не входит
        text = (ROOT / doc).read_text(encoding="utf-8").split("\n## Обновление\n")[0]
        pins = set(re.findall(r"duckbase(?:-kit)?\.git@(v[0-9.]+)", text))
        assert pins == {f"v{version}"}, (doc, pins)


def test_doctor_runs_daily_with_alert():
    t = read("systemd/duckbase-doctor@.timer")
    assert "OnCalendar=*-*-* 09:00:00 UTC" in t
    assert "Persistent=true" in t and "WantedBy=timers.target" in t
    s = read("systemd/duckbase-doctor@.service")
    assert "ExecStart=/opt/duckbase/venv/bin/duckbase doctor %i --alert" in s
    for line in ("Type=oneshot", "User=root", "After=docker.service"):
        assert line in s
    # doctor с проваленной проверкой выходит с кодом 1 — это не сбой юнита, тревогу он уже отправил
    assert "SuccessExitStatus=3" in s and "SuccessExitStatus=1" not in s


TIMERS = ("duckbase-backup-daily@.timer", "duckbase-backup-weekly@.timer", "duckbase-doctor@.timer")


def _zones(dest):
    zones = set()
    for name in TIMERS:
        for line in (dest / "systemd" / name).read_text(encoding="utf-8").splitlines():
            if line.startswith("OnCalendar="):
                zones.add(line.split()[-1])
    return zones


def test_copy_kit_writes_the_timezone_into_every_timer(tmp_path):
    server.copy_kit(tmp_path / "kit", timezone="Europe/Berlin")
    assert _zones(tmp_path / "kit") == {"Europe/Berlin"}
    weekly = (tmp_path / "kit/systemd/duckbase-backup-weekly@.timer").read_text(encoding="utf-8")
    assert "OnCalendar=Sun *-*-* 03:30:00 Europe/Berlin" in weekly


def test_copy_kit_timers_are_utc_by_default(tmp_path):
    server.copy_kit(tmp_path / "kit")
    assert _zones(tmp_path / "kit") == {"UTC"}


def test_copy_kit_refuses_an_unknown_zone_before_copying(tmp_path):
    with pytest.raises(server.InitError, match="Mars/Base"):
        server.copy_kit(tmp_path / "kit", timezone="Mars/Base")
    assert not (tmp_path / "kit").exists()
