"""Сервер студии: пароль, защита от чужих страниц, вызовы данных к настоящему Postgres, файлы, состояние."""

import asyncio
import base64
import http.client
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path

import asyncpg
import pytest

from duckbase import server as kit
from duckbase import studio, studio_db

PASSWORD = "s3cret-studio-password-123"
MARK = {studio.HEADER: "1"}
DOWN = "postgresql://duck@127.0.0.1:9/nope"


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return thread


def sql(dsn: str, text: str) -> None:
    async def go():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(text)
        finally:
            await conn.close()

    asyncio.run(go())


@pytest.fixture
def project(tmp_path):
    storage = tmp_path / "storage"
    (storage / "public" / "avatars" / "teachers").mkdir(parents=True)
    (storage / "private" / "sheets").mkdir(parents=True)
    (storage / "public" / "avatars" / "teachers" / "a.png").write_bytes(b"12345")
    (storage / "public" / "avatars" / ".hidden.tmp").write_bytes(b"x")
    (storage / "public" / "avatars" / ".tmp-dir").mkdir()
    (storage / "public" / "avatars" / ".tmp-dir" / "part.bin").write_bytes(b"x")
    (storage / "private" / "sheets" / "note.pdf").write_bytes(b"%PDF")
    (tmp_path / "outside.txt").write_text("чужой файл")
    (storage / "public" / "avatars" / "link.txt").symlink_to(tmp_path / "outside.txt")
    (tmp_path / "outside-dir").mkdir()
    (tmp_path / "outside-dir" / "secret.txt").write_text("чужая папка")
    (storage / "public" / "linked-bucket").symlink_to(tmp_path / "outside-dir")
    daily = tmp_path / "backups" / "daily"
    (daily / "2026-11-26").mkdir(parents=True)
    (daily / "2026-11-26" / "db.dump").write_bytes(b"d" * 100)
    (daily / "2026-11-26" / "manifest.json").write_text(
        json.dumps({"created_at": "2026-11-26T12:00:00+00:00", "counts": {"lessons": 6}, "files": {"a": {}, "b": {}}})
    )
    (daily / "2026-11-25").mkdir()
    return type("Proj", (), {"storage": storage, "backups": tmp_path / "backups", "tmp": tmp_path})()


def _auth(password=PASSWORD, user=studio.USER):
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.fixture
def make_app(project, dsn):
    """Запускает студию с нужными настройками на временной базе; сервер останавливается после теста.

    `app.db_calls` — обращения к базе: проверки защиты смотрят, что до базы ничего не дошло.
    """
    servers = []

    def make(**overrides):
        cfg = studio.StudioConfig(
            **{
                "project": "demo",
                "storage_dir": project.storage,
                "backup_dir": project.backups,
                "public_url": "https://demo.example/",
                "signing_key": "sign-key-never-shown",
                "password": PASSWORD,
                "dsn": dsn,
                "doctor": lambda: [{"level": "ok", "text": "база отвечает"}, {"level": "fail", "text": "нет ключа"}],
                "max_upload": 1000,
                "database": "demo",
                **overrides,
            }
        )
        server = studio.make_server(cfg, port=0)
        servers.append(server)
        calls = []
        real_run = server.db.run

        def counted(work):
            calls.append(work)
            return real_run(work)

        server.db.run = counted
        _serve(server)
        port = server.server_address[1]

        def call(method, path, *, auth=PASSWORD, user=studio.USER, body=None, headers=None, host=None, mark=None):
            """Запрос к студии. `mark` — ставить ли служебный заголовок (по умолчанию — всем вызовам, как страница)."""
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            h = {"Host": host or f"127.0.0.1:{port}"}
            if auth is not None:
                h["Authorization"] = _auth(auth, user)
            if mark if mark is not None else path.startswith(("/api/", "/studio/")):
                h.update(MARK)
            h.update(headers or {})
            conn.request(method, path, body=body, headers=h)
            res = conn.getresponse()
            data = res.read()
            conn.close()
            return res, data

        def query(text):
            """Запрос SQL так, как его шлёт страница: форма с полем query."""
            res, data = call("POST", "/api/query", body=urllib.parse.urlencode({"query": text}).encode(), headers=FORM)
            return res, js(data)

        return type(
            "App",
            (),
            {
                "call": staticmethod(call),
                "query": staticmethod(query),
                "port": port,
                "cfg": cfg,
                "db_calls": calls,
                "project": project,
                "server": server,
                "dsn": dsn,
            },
        )()

    yield make
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def app(make_app):
    return make_app()


def js(data):
    return json.loads(data.decode())


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


# ---------- пароль ----------


def test_without_a_password_everything_is_401_and_asks_for_one(app):
    for path in ("/", "/studio/files", "/api/objects", "/studio.js"):
        res, data = app.call("GET", path, auth=None)
        assert res.status == 401, path
        assert res.getheader("WWW-Authenticate", "").startswith("Basic")
        assert "duckbase studio" in js(data)["error"]  # отказ говорит, где взять пароль
    assert app.db_calls == []  # без пароля до базы ничего не доходит


def test_a_wrong_password_or_login_is_401(app):
    assert app.call("GET", "/studio/files", auth="not-the-password")[0].status == 401
    assert app.call("GET", "/studio/files", user="admin")[0].status == 401
    assert app.call("GET", "/studio/files", auth=PASSWORD + "x")[0].status == 401


def test_the_server_refuses_an_empty_password(project):
    cfg = studio.StudioConfig(
        project="demo", storage_dir=project.storage, backup_dir=project.backups, password="", dsn=DOWN
    )
    with pytest.raises(ValueError):
        studio.make_server(cfg, port=0)


def test_the_server_listens_on_the_loopback_address_only(app):
    assert app.server.server_address[0] == "127.0.0.1"


def test_secrets_do_not_show_in_the_config_repr(app):
    text = repr(app.cfg)
    assert PASSWORD not in text and app.dsn not in text and "sign-key" not in text


# ---------- защита от чужих страниц ----------


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1", "127.0.0.1:1", "localhost", "[::1]:8090", ""])
def test_a_foreign_host_header_is_refused_and_the_answer_names_the_address(app, host):
    conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    conn.putrequest("GET", "/studio/files", skip_host=True)
    if host:
        conn.putheader("Host", host)
    conn.putheader("Authorization", _auth())
    conn.putheader(studio.HEADER, "1")
    conn.endheaders()
    res = conn.getresponse()
    body = js(res.read())
    conn.close()
    assert res.status == 403 and f"127.0.0.1:{app.port}" in body["error"] and "ssh" in body["error"]


def test_localhost_name_is_accepted_as_host_in_any_case(app):
    assert app.call("GET", "/studio/project", host=f"localhost:{app.port}")[0].status == 200
    assert app.call("GET", "/studio/project", host=f"LocalHost:{app.port}")[0].status == 200


CALLS = [
    ("GET", "/api/objects"),
    ("GET", "/api/tables/students/rows?where=1%3D1"),
    ("POST", "/api/query"),
    ("GET", "/studio/project"),
    ("GET", "/studio/files"),
    ("GET", "/studio/status"),
    ("POST", "/studio/upload?bucket=avatars&path=x.txt"),
]


@pytest.mark.parametrize(("method", "path"), CALLS)
def test_calls_without_the_studio_header_are_refused(app, method, path):
    # ссылка из письма или чужая страница заголовок поставить не может; пароль браузер подставит сам
    res, data = app.call(method, path, mark=False, body=b"query=select+1" if method == "POST" else None)
    assert res.status == 403 and "страницей студии" in js(data)["error"]
    assert app.db_calls == []
    assert not (app.project.storage / "public" / "avatars" / "x.txt").exists()


@pytest.mark.parametrize("site", ["cross-site", "same-site", "none"])
@pytest.mark.parametrize(("method", "path"), CALLS)
def test_calls_not_started_by_the_studio_page_are_refused_even_with_the_header(app, site, method, path):
    res, _ = app.call(
        method, path, headers={"Sec-Fetch-Site": site}, body=b"query=select+1" if method == "POST" else None
    )
    assert res.status == 403, (method, path)
    assert app.db_calls == []


def test_the_page_itself_opens_from_the_address_bar_but_not_from_another_site(app):
    assert app.call("GET", "/", headers={"Sec-Fetch-Site": "none"})[0].status == 200
    assert app.call("GET", "/studio.js", headers={"Sec-Fetch-Site": "same-origin"})[0].status == 200
    assert app.call("GET", "/", headers={"Sec-Fetch-Site": "cross-site"})[0].status == 403


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://127.0.0.1:1", "http://localhost"])
def test_a_foreign_origin_is_refused(app, origin):
    res, _ = app.call("POST", "/api/query", body=b"query=select+1", headers={"Origin": origin})
    assert res.status == 403
    assert app.db_calls == []


def test_same_origin_requests_pass(app):
    origin = f"http://127.0.0.1:{app.port}"
    res, _ = app.call(
        "POST",
        "/api/query",
        body=b"query=select+1",
        headers={"Sec-Fetch-Site": "same-origin", "Origin": origin, **FORM},
    )
    assert res.status == 200


def test_a_query_is_never_run_by_a_get_request(app):
    res, data = app.call("GET", "/api/query?query=delete+from+students")
    assert res.status == 405 and res.getheader("Allow") == "POST"
    assert app.db_calls == []


@pytest.mark.parametrize("path", ["/api/objects", "/api/query", "/studio/files", "/studio/status"])
def test_head_does_not_reach_calls(app, path):
    res, data = app.call("HEAD", path)
    assert res.status == 405 and data == b""
    assert app.db_calls == []


def test_head_of_the_page_answers_without_a_body(app):
    res, data = app.call("HEAD", "/")
    assert res.status == 200 and data == b"" and int(res.getheader("Content-Length")) > 100


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "OPTIONS"])
def test_other_methods_get_a_plain_405_only_after_the_password(app, method):
    res, data = app.call(method, "/api/query")
    assert res.status == 405 and js(data)["status"] == 405
    assert app.call(method, "/api/query", auth=None)[0].status == 401
    assert app.db_calls == []


def test_a_cross_origin_preflight_gets_no_permission(app):
    res, _ = app.call(
        "OPTIONS",
        "/api/query",
        auth=None,
        mark=False,
        headers={"Origin": "https://evil.example", "Access-Control-Request-Headers": "x-duckbase-studio"},
    )
    assert res.status in (401, 403)
    assert (
        res.getheader("Access-Control-Allow-Origin") is None and res.getheader("Access-Control-Allow-Headers") is None
    )


# ---------- файлы интерфейса ----------


def test_index_is_served_with_protective_headers(app):
    res, data = app.call("GET", "/")
    assert res.status == 200 and b"<title>duckbase" in data
    assert res.getheader("Content-Type").startswith("text/html")
    assert res.getheader("X-Content-Type-Options") == "nosniff"
    assert res.getheader("X-Frame-Options") == "DENY"
    assert res.getheader("Cache-Control") == "no-store"
    csp = res.getheader("Content-Security-Policy")
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "script-src 'self'" in csp
    assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]


@pytest.mark.parametrize(
    ("path", "ctype"),
    [
        ("/studio.css", "text/css"),
        ("/studio.js", "text/javascript"),
        ("/core.mjs", "text/javascript"),
        ("/icons.svg", "image/svg+xml"),
        ("/fonts/Inter-wght.ttf", "font/ttf"),
    ],
)
def test_static_files_are_served(app, path, ctype):
    res, data = app.call("GET", path)
    assert res.status == 200 and len(data) > 100
    assert res.getheader("Content-Type").startswith(ctype)


@pytest.mark.parametrize(
    "path",
    [
        "/nope.js",
        "/../studio.py",
        "/%2e%2e/studio.py",
        "/fonts/../../studio.py",
        "/fonts",
        "/studio.py",
        "//etc/passwd",
        "/fonts/OFL-Inter.txt",
        "/studio.js.bak",
        "/index.html/",
    ],
)
def test_nothing_outside_the_interface_files_is_served(app, path):
    res, data = app.call("GET", path)
    assert res.status == 404
    assert b"def make_server" not in data


def test_the_interface_has_no_inline_event_handlers():
    # политика содержимого запрещает встроенные скрипты: обработчик в атрибуте молча не сработал бы
    for name in ("index.html", "studio.js", "core.mjs"):
        text = (studio.STATIC_DIR / name).read_text(encoding="utf-8")
        found = re.findall(r"""[\s"'`]on[a-z]+\s*=\s*["'`$\\]""", text)
        assert not found, (name, found)
        assert "javascript:" not in text, name
    assert "<script>" not in (studio.STATIC_DIR / "index.html").read_text(encoding="utf-8")


# ---------- данные: свои вызовы к Postgres ----------


def test_connection_and_objects_describe_the_project_database(app):
    sql(app.dsn, "create table students (id int primary key, name text); create view v as select 1")
    res, data = app.call("GET", "/api/connection")
    info = js(data)
    assert res.status == 200 and info["current_database"] == app.dsn.rsplit("/", 1)[1]
    assert "PostgreSQL" in info["version"] and info["current_user"]
    assert "sandbox" in res.getheader("Content-Security-Policy")  # ответ с данными вкладкой не исполняется
    objects = js(app.call("GET", "/api/objects")[1])
    assert [t["name"] for t in objects["public"]["table"]] == ["students"]
    assert [t["name"] for t in objects["public"]["view"]] == ["v"]


def test_table_calls_give_columns_rows_info_indexes_and_constraints(app):
    sql(
        app.dsn,
        'create table "my table" (id int primary key, name text not null); '
        "insert into \"my table\" select g, 'имя ' || g from generate_series(1, 5) g",
    )
    cols = js(app.call("GET", "/api/tables/my%20table")[1])
    assert [r[:3] for r in cols["rows"]] == [["id", "integer", "NO"], ["name", "text", "NO"]]
    where = urllib.parse.quote("\"name\"::text ILIKE '%имя%'")
    res, data = app.call(
        "GET", f"/api/tables/my%20table/rows?limit=2&offset=2&sort_column=id&sort_order=DESC&where={where}"
    )
    page = js(data)
    assert res.status == 200 and page["columns"] == ["id", "name"]
    assert page["rows"] == [[3, "имя 3"], [2, "имя 2"]] and page["pagination"]["rows_count"] == 5
    info = js(app.call("GET", "/api/tables/my%20table/info")[1])
    assert isinstance(info["total_size"], str)
    assert [r[0] for r in js(app.call("GET", "/api/tables/my%20table/indexes")[1])["rows"]] == ["my table_pkey"]
    assert js(app.call("GET", "/api/tables/my%20table/constraints")[1])["rows"] == [
        ["my table_pkey", "PRIMARY KEY (id)"]
    ]


@pytest.mark.parametrize(
    "query",
    ["limit=x", "limit=-1", "offset=-5", "offset=1.5", "sort_column=id&sort_order=sideways", "limit=100001"],
)
def test_bad_row_parameters_are_refused_by_the_studio(app, query):
    sql(app.dsn, "create table t (id int)")
    res, data = app.call("GET", f"/api/tables/t/rows?{query}")
    assert res.status == 400 and js(data)["status"] == 400
    assert app.db_calls == []


def test_a_database_error_comes_back_without_a_status_field(app):
    res, data = app.call("GET", "/api/tables/nope/info")
    # у ошибки базы нет поля status: по нему интерфейс отличает её от отказа самой студии
    assert res.status == 400 and set(js(data)) == {"error"} and "nope" in js(data)["error"]
    res, body = app.query("selec 1")
    assert res.status == 400 and set(body) == {"error"} and "syntax" in body["error"]


def test_a_query_returns_columns_and_rows_and_dml_counts_rows(app):
    sql(app.dsn, "create table t (id int primary key, v text)")
    res, body = app.query("insert into t values (1, 'a'), (2, 'b')")
    assert res.status == 200 and body["columns"] == ["Rows Affected"] and body["rows"] == [[2]]
    res, body = app.query("update t set v = 'c' where id = 2 returning *")
    assert body["columns"] == ["id", "v"] and body["rows"] == [[2, "c"]]
    res, body = app.query("select id, v from t order by id")
    assert body["rows"] == [[1, "a"], [2, "c"]] and isinstance(body["stats"]["query_duration_ms"], int)


def test_a_query_also_comes_as_json(app):
    res, data = app.call(
        "POST",
        "/api/query",
        body=json.dumps({"query": "select 1 as one"}).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert res.status == 200 and js(data)["rows"] == [[1]]


@pytest.mark.parametrize("body", [b"", b"query=", b"query=%20%0A", b"other=1"])
def test_an_empty_query_is_refused(app, body):
    res, data = app.call("POST", "/api/query", body=body, headers=FORM)
    assert res.status == 400 and js(data)["status"] == 400


def test_a_multiline_value_with_a_comment_line_round_trips_unchanged(app):
    # pgweb обрезал строки запроса и выбрасывал строки с «--»: такое значение до базы не доходило целым
    sql(app.dsn, "create table notes (id int primary key, body text)")
    value = "первая\n-- вторая как комментарий\n   третья с отступом  \r\nконец"
    res, body = app.query("insert into notes values (1, '" + value + "')\nreturning body")
    assert res.status == 200 and body["rows"] == [[value]]
    assert app.query("select body from notes")[1]["rows"] == [[value]]


def test_a_script_of_several_statements_runs_as_one(app):
    res, body = app.query("create table s (id int primary key);\ninsert into s values (1);\ninsert into s values (2);")
    assert res.status == 200 and body["columns"] == ["Rows Affected"]
    res, body = app.query("insert into s values (3); insert into s values (1);")
    assert res.status == 400 and "status" not in body
    assert app.query("select count(*) from s")[1]["rows"] == [[2]]


def test_history_keeps_the_queries_run_here_but_not_the_studios_own(app):
    app.query("select 1")
    app.query("/* studio */ select 2")
    app.query("selec 3")  # с ошибкой — в историю не попадает
    app.query("select\n  4")
    items = js(app.call("GET", "/api/history")[1])
    assert [it["query"] for it in items] == ["select 1", "select\n  4"]
    assert all(re.match(r"\d{4}-\d\d-\d\dT", it["timestamp"]) for it in items)


def test_history_is_capped(app, monkeypatch):
    monkeypatch.setattr(studio, "_HISTORY", 3)
    for i in range(5):
        app.query(f"select {i}")
    assert [it["query"] for it in js(app.call("GET", "/api/history")[1])] == ["select 2", "select 3", "select 4"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/connect"),
        ("POST", "/api/switchdb"),
        ("POST", "/api/disconnect"),
        ("GET", "/api/bookmarks"),
        ("GET", "/api/export"),
        ("GET", "/api/info"),
        ("GET", "/api/../static/x"),
        ("GET", "/api/tables/.."),
        ("GET", "/api/tables/%2e%2e/rows"),
        ("GET", "/api/tables/students/../../connect"),
        ("GET", "/api/tables/students/unknown"),
        ("GET", "/api/tables/a/b/rows"),
        ("GET", "/api/tables/"),
        ("POST", "/api/tables/students/rows"),
    ],
)
def test_calls_the_studio_does_not_have_are_404(app, method, path):
    res, _ = app.call(method, path, body=b"" if method == "POST" else None)
    assert res.status == 404
    assert app.db_calls == []


def test_every_call_in_the_interface_code_is_one_the_server_accepts():
    code = (studio.STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    used = set(re.findall(r"""["'`](/(?:api|studio)/[a-z/]*)""", code))
    assert {"/api/query", "/api/objects", "/api/tables/", "/studio/upload"} <= used
    routes = {"/studio/project", "/studio/files", "/studio/status", "/studio/upload"}
    for path in used:
        ok = path in studio._API_GET or path in studio._API_POST or path == "/api/tables/" or path in routes
        assert ok, path
    # в коде страницы запрос SQL нигде не уходит в адресе
    assert "query=" not in code.replace("[data-", "")


def test_when_the_database_is_down_the_answer_is_a_clear_502(make_app):
    app = make_app(dsn=DOWN)
    res, data = app.call("GET", "/api/objects")
    assert res.status == 502 and js(data)["status"] == 502 and "Postgres" in js(data)["error"]


def test_a_slow_query_gets_504_and_a_warning_and_the_studio_keeps_working(make_app, monkeypatch):
    monkeypatch.setattr(studio_db, "QUERY_TIMEOUT", 0.5)
    app = make_app()
    started = time.monotonic()
    res, body = app.query("select pg_sleep(5)")
    assert res.status == 504 and "могла" in body["error"] and time.monotonic() - started < 4
    assert app.query("select 1")[1]["rows"] == [[1]]


def test_an_oversized_answer_is_refused_with_advice(make_app, monkeypatch):
    monkeypatch.setattr(studio_db, "MAX_ANSWER", 1000)
    res, body = make_app().query("select repeat('x', 100) from generate_series(1, 100)")
    assert res.status == 502 and "LIMIT" in body["error"]


def test_a_query_over_the_size_limit_is_refused_by_its_length_and_names_the_limit(app):
    # сервер отвечает по заявленной длине, не читая тело: само тело здесь не отправляется
    conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    conn.putrequest("POST", "/api/query")
    conn.putheader("Authorization", _auth())
    conn.putheader(studio.HEADER, "1")
    conn.putheader("Content-Length", str(2 * 1024 * 1024 + 1))
    conn.endheaders()
    res = conn.getresponse()
    body = js(res.read())
    conn.close()
    assert res.status == 413 and "2 МБ" in body["error"]
    assert app.db_calls == []


@pytest.mark.parametrize("length", [None, "²", "-1", "1e3", "ten"])
def test_a_body_without_a_plain_length_is_refused(app, length):
    conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    conn.putrequest("POST", "/api/query")
    conn.putheader("Authorization", _auth())
    conn.putheader(studio.HEADER, "1")
    if length is not None:
        conn.putheader("Content-Length", length.encode("latin-1"))
    conn.endheaders()
    res = conn.getresponse()
    body = js(res.read())
    conn.close()
    assert res.status == 411 and body["status"] == 411
    assert app.db_calls == []


def test_a_crash_in_a_handler_is_one_json_line_without_a_trace(app, monkeypatch, capfd):
    def crash(storage_dir):
        raise RuntimeError("select secret from payments")

    monkeypatch.setattr(studio, "list_files", crash)
    res, data = app.call("GET", "/studio/files")
    assert res.status == 500 and js(data)["error"].startswith("Сбой студии: RuntimeError")
    out = capfd.readouterr()
    assert "secret" not in out.err and "Traceback" not in out.err and out.out == ""
    assert app.call("GET", "/studio/project")[0].status == 200  # сервер жив


def test_requests_leave_nothing_in_the_server_output(app, capfd):
    app.call("POST", "/api/query", body=b"query=select+secret_column", headers=FORM)
    app.call("GET", "/api/tables/payments/rows?where=card%3D1")
    app.call("POST", "/studio/upload?bucket=avatars&path=private-name.txt", body=b"x")
    app.call("GET", "/nope")
    out = capfd.readouterr()
    assert out.out == "" and out.err == ""


def test_connection_close_is_respected(app):
    conn = http.client.HTTPConnection("127.0.0.1", app.port, timeout=10)
    conn.request("GET", "/studio/project", headers={"Authorization": _auth(), "Connection": "close", **MARK})
    res = conn.getresponse()
    res.read()
    assert res.status == 200 and res.getheader("Connection") == "close"
    conn.close()


# ---------- проект, файлы, состояние ----------


def test_project_info_has_no_secrets(app):
    res, data = app.call("GET", "/studio/project")
    # адрес сайта — без косой черты на конце: ссылки на файлы собираются приклейкой пути
    assert js(data) == {
        "project": "demo",
        "database": "demo",
        "public_url": "https://demo.example",
        "max_upload": 1000,
        "readonly": False,
    }
    assert b"sign-key" not in data and PASSWORD.encode() not in data and app.dsn.encode() not in data


def test_files_lists_buckets_without_links_and_hidden_files(app):
    res, data = app.call("GET", "/studio/files")
    buckets = {b["name"]: b for b in js(data)["buckets"]}
    assert set(buckets) == {"avatars", "sheets"}  # папка-ссылка бакетом не считается
    assert buckets["avatars"]["public"] is True and buckets["sheets"]["public"] is False
    assert [f["path"] for f in buckets["avatars"]["files"]] == ["teachers/a.png"]
    assert buckets["avatars"]["files"][0]["size"] == 5
    assert [f["path"] for f in buckets["sheets"]["files"]] == ["note.pdf"]
    assert "чужая" not in data.decode() and "secret.txt" not in data.decode()


def test_files_report_a_broken_storage_folder_instead_of_guessing(app):
    (app.project.storage / "private" / "avatars").mkdir()  # бакет сразу в public/ и private/
    res, data = app.call("GET", "/studio/files")
    assert res.status == 500 and "avatars" in js(data)["error"]


def test_status_shows_backups_and_checks(app):
    res, data = app.call("GET", "/studio/status")
    body = js(data)
    assert [c["level"] for c in body["checks"]] == ["ok", "fail"]
    newest, older = body["backups"]
    assert (
        newest["date"] == "2026-11-26"
        and newest["counts"] == {"lessons": 6}
        and newest["files"] == 2
        and newest["size"] > 100
    )
    assert older["date"] == "2026-11-25" and older["broken"] is True


def test_backups_are_only_finished_date_folders(project):
    daily = project.backups / "daily"
    (daily / ".2026-11-27.partial").mkdir()
    (daily / ".2026-11-24.old").mkdir()
    (daily / "notes").mkdir()
    (daily / "2026-11-28").symlink_to(project.tmp / "outside-dir")
    (daily / "2026-11-23").mkdir()
    (daily / "2026-11-23" / "manifest.json").write_text('{"counts": [1, 2], "files": 5}')
    (daily / "2026-11-22").mkdir()
    (daily / "2026-11-22" / "manifest.json").write_text("[]")
    found = studio.list_backups(project.backups)
    assert [b["date"] for b in found] == ["2026-11-26", "2026-11-25", "2026-11-23", "2026-11-22"]
    assert [bool(b.get("broken")) for b in found] == [False, True, True, True]


def test_checks_are_cached_and_a_failing_doctor_is_a_line_not_a_crash(make_app):
    calls = []

    def doctor():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("dsn=postgresql://user:pw@host/db")
        return [{"level": "ok", "text": "ок"}]

    app = make_app(doctor=doctor)
    first = js(app.call("GET", "/studio/status")[1])
    assert first["checks"] == [{"level": "fail", "text": "проверки не выполнились: RuntimeError"}]
    assert js(app.call("GET", "/studio/status")[1])["checks"] == first["checks"] and len(calls) == 1
    app.server.RequestHandlerClass.checks_cache["mono"] = float("-inf")  # полминуты прошло
    assert js(app.call("GET", "/studio/status")[1])["checks"] == [{"level": "ok", "text": "ок"}]


# ---------- загрузка файла ----------


def test_upload_puts_the_file_into_the_bucket(app):
    res, data = app.call(
        "POST", "/studio/upload?bucket=avatars&path=new/%D1%84%D0%BE%D1%82%D0%BE.png", body=b"png-bytes"
    )
    assert res.status == 200 and js(data) == {"ok": True, "key": "avatars/new/фото.png"}
    assert (app.project.storage / "public" / "avatars" / "new" / "фото.png").read_bytes() == b"png-bytes"


@pytest.mark.parametrize("word", ["", "upsert=", "upsert=0", "upsert=false", "upsert=no", "upsert=yes"])
def test_upload_does_not_replace_a_file_unless_asked_in_so_many_words(app, word):
    target = app.project.storage / "private" / "sheets" / "note.pdf"
    res, _ = app.call("POST", f"/studio/upload?bucket=sheets&path=note.pdf&{word}", body=b"new")
    assert res.status == 409 and target.read_bytes() == b"%PDF"


@pytest.mark.parametrize("word", ["upsert=1", "upsert=true"])
def test_upload_replaces_a_file_when_asked(app, word):
    target = app.project.storage / "private" / "sheets" / "note.pdf"
    res, _ = app.call("POST", f"/studio/upload?bucket=sheets&path=note.pdf&{word}", body=b"new")
    assert res.status == 200 and target.read_bytes() == b"new"


@pytest.mark.parametrize(
    ("query", "status"),
    [
        ("bucket=avatars&path=../../evil.txt", 400),
        ("bucket=nope&path=a.txt", 404),
        ("bucket=avatars&path=", 400),
        ("bucket=..&path=a.txt", 404),
        ("bucket=linked-bucket&path=evil.txt", 500),
        ("path=a.txt", 400),
    ],  # «..» — не имя бакета: хранилище отвечает «бакета нет»; папка-ссылка — сбой хранилища
)
def test_upload_refuses_bad_targets(app, query, status):
    res, _ = app.call("POST", f"/studio/upload?{query}", body=b"x")
    assert res.status == status
    assert not (app.project.tmp / "evil.txt").exists()
    assert not (app.project.tmp / "outside-dir" / "evil.txt").exists()


def test_upload_refuses_a_file_over_the_limit_before_storing_it(app):
    res, data = app.call("POST", "/studio/upload?bucket=avatars&path=big.bin", body=b"x" * 1001)
    assert res.status == 413 and "Файл больше" in js(data)["error"]
    assert not (app.project.storage / "public" / "avatars" / "big.bin").exists()


def test_upload_needs_post(app):
    res, _ = app.call("GET", "/studio/upload?bucket=avatars&path=a.txt")
    assert res.status == 405


def test_upload_as_root_hands_the_new_files_to_the_storage_owner(app, monkeypatch):
    adopted = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(kit, "adopt_storage", lambda folder: adopted.append(folder))
    res, data = app.call("POST", "/studio/upload?bucket=avatars&path=new/a.txt", body=b"x")
    assert res.status == 200 and "warning" not in js(data)
    assert adopted == [app.project.storage]


def test_upload_as_root_says_so_when_the_owner_could_not_be_set(app, monkeypatch):
    def fail(folder):
        raise PermissionError(1, "нельзя")

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(kit, "adopt_storage", fail)
    res, data = app.call("POST", "/studio/upload?bucket=avatars&path=b.txt", body=b"x")
    assert res.status == 200 and "root" in js(data)["warning"]


def test_upload_not_as_root_leaves_ownership_alone(app, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 501)
    monkeypatch.setattr(kit, "adopt_storage", lambda folder: pytest.fail("владелец не меняется"))
    assert app.call("POST", "/studio/upload?bucket=avatars&path=c.txt", body=b"x")[0].status == 200


def test_unknown_studio_route_is_404(app):
    res, _ = app.call("GET", "/studio/secret")
    assert res.status == 404
    assert app.call("POST", "/studio/files", body=b"")[0].status == 404


# ---------- настоящий запуск ----------


def test_serve_runs_until_stopped_and_frees_the_port(project, dsn, monkeypatch):
    cfg = studio.StudioConfig(
        project="demo", storage_dir=project.storage, backup_dir=project.backups, password=PASSWORD, dsn=dsn
    )
    made = []
    real = studio.make_server
    monkeypatch.setattr(studio, "make_server", lambda c, port: made.append(real(c, port)) or made[-1])
    ready = threading.Event()
    ports = []

    def on_ready(port):
        ports.append(port)
        ready.set()

    thread = threading.Thread(target=studio.serve, args=(cfg, 0, on_ready), daemon=True)
    thread.start()
    assert ready.wait(5)
    conn = http.client.HTTPConnection("127.0.0.1", ports[0], timeout=5)
    conn.request("GET", "/api/connection", headers={"Authorization": _auth(), **MARK})
    assert conn.getresponse().status == 200
    conn.close()
    made[0].shutdown()
    thread.join(5)
    assert not thread.is_alive()
    assert made[0].socket.fileno() == -1  # сокет закрыт: порт свободен
    assert made[0].db._closed  # и соединения с базой закрыты


def test_serve_does_not_start_when_the_database_does_not_answer(project, monkeypatch):
    cfg = studio.StudioConfig(
        project="demo", storage_dir=project.storage, backup_dir=project.backups, password=PASSWORD, dsn=DOWN
    )
    made = []
    real = studio.make_server
    monkeypatch.setattr(studio, "make_server", lambda c, port: made.append(real(c, port)) or made[-1])
    ready = []
    with pytest.raises(studio.StudioError, match="Postgres"):
        studio.serve(cfg, 0, ready.append)
    assert ready == [] and made[0].socket.fileno() == -1 and made[0].db._closed


def test_two_studios_run_side_by_side(make_app):
    first, second = make_app(), make_app(project="other")
    assert first.port != second.port
    assert first.query("select 1")[1]["rows"] == [[1]] and second.query("select 2")[1]["rows"] == [[2]]


def test_a_busy_port_is_an_os_error_naming_the_address(app, project, dsn):
    cfg = studio.StudioConfig(
        project="demo", storage_dir=project.storage, backup_dir=project.backups, password=PASSWORD, dsn=dsn
    )
    with pytest.raises(OSError):
        studio.make_server(cfg, port=app.port)


# ---------- пароль с пробелами и переводом строки ----------


@pytest.mark.parametrize("typed", [PASSWORD + "\n", " " + PASSWORD, PASSWORD + " \r\n", "\t" + PASSWORD + "\n"])
def test_a_password_copied_with_a_newline_or_spaces_is_accepted(app, typed):
    assert app.call("GET", "/studio/project", auth=typed)[0].status == 200


@pytest.mark.parametrize("typed", [PASSWORD[:-1], PASSWORD + "x", PASSWORD.upper(), "", " "])
def test_a_password_that_differs_in_more_than_edge_whitespace_is_refused(app, typed):
    assert app.call("GET", "/studio/project", auth=typed)[0].status == 401


def test_a_password_file_with_a_newline_matches_a_typed_password(make_app):
    assert make_app(password=PASSWORD + "\n").call("GET", "/studio/project")[0].status == 200


def test_a_broken_authorization_header_is_401(app):
    for value in ("Basic", "Basic !!!", "Bearer x", "Basic " + base64.b64encode(b"no-colon").decode()):
        res, _ = app.call("GET", "/studio/project", auth=None, headers={"Authorization": value})
        assert res.status == 401, value


# ---------- только чтение ----------


def test_readonly_studio_reads_but_postgres_refuses_writes(make_app):
    app = make_app(readonly=True)
    sql(app.dsn, "create table t (id int primary key); insert into t values (1)")
    assert js(app.call("GET", "/studio/project")[1])["readonly"] is True
    assert app.query("select count(*) from t")[1]["rows"] == [[1]]
    assert js(app.call("GET", "/api/tables/t/rows?limit=10")[1])["rows"] == [[1]]
    res, body = app.query("insert into t values (2)")
    # отказ базы: без поля status, интерфейс покажет его как «База ответила: …»
    assert res.status == 400 and set(body) == {"error"} and "read-only" in body["error"]
    res, body = app.query("begin read write; insert into t values (2); commit;")
    assert res.status == 400 and "одну команду" in body["error"]
    assert app.query("select count(*) from t")[1]["rows"] == [[1]]


def test_readonly_studio_refuses_uploads(make_app):
    app = make_app(readonly=True)
    res, data = app.call("POST", "/studio/upload?bucket=avatars&path=x.txt", body=b"x")
    assert res.status == 403 and "только чтения" in js(data)["error"] and js(data)["status"] == 403
    assert not (app.project.storage / "public" / "avatars" / "x.txt").exists()


# ---------- вспомогательное ----------


def test_static_dir_ships_every_file_the_page_needs():
    index = (studio.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (studio.STATIC_DIR / "studio.css").read_text(encoding="utf-8")
    code = (studio.STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    for name in ("studio.css", "studio.js", "icons.svg"):
        assert name in index and (studio.STATIC_DIR / name).is_file()
    assert '"./core.mjs"' in code and (studio.STATIC_DIR / "core.mjs").is_file()
    fonts = set(re.findall(r'url\("?fonts/([^")]+)"?\)', css))
    assert fonts == {"Inter-wght.ttf", "InterTight-wght.ttf", "MartianMono-wdth-wght.ttf"}
    for font in fonts:
        assert (studio.STATIC_DIR / "fonts" / font).is_file()


def test_every_third_party_file_ships_with_its_licence():
    names = {p.name for p in (studio.STATIC_DIR / "fonts").iterdir()}
    for font, licence in (
        ("Inter-wght.ttf", "OFL-Inter.txt"),
        ("InterTight-wght.ttf", "OFL-InterTight.txt"),
        ("MartianMono-wdth-wght.ttf", "OFL-MartianMono.txt"),
    ):
        assert {font, licence} <= names
        assert "SIL OPEN FONT LICENSE" in (studio.STATIC_DIR / "fonts" / licence).read_text(encoding="utf-8")
    tabler = (studio.STATIC_DIR / "LICENSE-tabler-icons.txt").read_text(encoding="utf-8")
    assert "MIT License" in tabler and "Paweł Kuna" in tabler
    assert "Tabler Icons" in (studio.STATIC_DIR / "icons.svg").read_text(encoding="utf-8")[:400]


def test_list_backups_of_a_missing_folder_is_empty(tmp_path):
    assert studio.list_backups(Path(tmp_path / "нет")) == []


def _argument(text: str, start: int, stops: str) -> str:
    """Текст выражения с позиции `start` до первого знака из `stops` вне скобок и кавычек."""
    depth, quote, i = 0, "", start
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c in stops and depth == 0:
            break
        i += 1
    return text[start:i]


def test_every_icon_the_interface_uses_is_in_the_sprite_and_comes_from_tabler():
    repo = Path(__file__).parent.parent
    sprite = (studio.STATIC_DIR / "icons.svg").read_text(encoding="utf-8")
    in_sprite = set(re.findall(r'<symbol id="([a-z0-9-]+)"', sprite))
    sources = {p.stem for p in (repo / "studio" / "icons").glob("*.svg")}
    assert in_sprite == sources  # спрайт собран из файлов Tabler в studio/icons и ни из чего больше
    code = (studio.STATIC_DIR / "studio.js").read_text(encoding="utf-8")
    index = (studio.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r"icons\.svg#([a-z0-9-]+)", index))
    # имя значка — первый аргумент ico(…), значение свойства icon: … и строки словаря «const icon = {…}»;
    # в выражении с условием берутся обе ветки
    pieces = [_argument(code, m.end(), ",") for m in re.finditer(r"\bico\(", code)]
    pieces += [_argument(code, m.end(), ",") for m in re.finditer(r"\bicon:\s", code)]
    pieces += [_argument(code, m.end(), ";") for m in re.finditer(r"\bconst icon = ", code)]
    pieces += [_argument(code, m.end(), ",)") for m in re.finditer(r"\.icon \|\| ", code)]
    for piece in pieces:
        # строки внутри вызовов (contains("rail"), сравнения с "ASC") — не имена значков
        piece = re.sub(r"\.\w+\(\"[^\"]*\"\)|={2,3}\s*\"[^\"]*\"", "", piece)
        used |= set(re.findall(r'"([a-z0-9-]+)"', piece))
    assert len(pieces) > 60 and len(used) > 40
    assert used <= in_sprite, sorted(used - in_sprite)
