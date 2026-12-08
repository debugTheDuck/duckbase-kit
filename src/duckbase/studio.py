"""Студия duckbase: веб-интерфейс к базе и файлам проекта. Запускает её команда `duckbase studio <проект>`.

Сервер слушает только 127.0.0.1 и на всё требует пароль. Он раздаёт файлы интерфейса из папки `_studio` пакета,
сам ходит в Postgres проекта (слой `studio_db`: таблицы, строки, запросы SQL — только те вызовы, что нужны
интерфейсу), отдаёт список файлов бакетов, состояние копий и принимает загрузку файлов через хранилище duckbase.
Отдельного контейнера нет: несколько студий (разные проекты, разные порты) работают на сервере одновременно.

Через студию выполняются любые запросы SQL от роли приложения, поэтому защита от чужих страниц обязательна:
браузер помнит пароль и сам подставит его в запрос, который начала посторонняя вкладка или ссылка из письма.
Всё, кроме раздачи файлов страницы, выполняется только с заголовком `X-Duckbase-Studio`: его ставит код самой
студии, а чужая страница поставить не может — браузер сначала спросит разрешения у сервера и получит отказ.
Вдобавок запрос сверяется по заголовкам `Host`, `Sec-Fetch-Site` и `Origin`.

Режим «только чтение» (`--readonly`): запись запрещает сам Postgres (см. `studio_db`), загрузка файлов выключена.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import datetime as dt
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import asyncpg

from duckbase import backup, server, studio_db
from duckbase.errors import StorageError
from duckbase.storage import Storage

__all__ = [
    "DEFAULT_PORT",
    "HEADER",
    "MAX_UPLOAD",
    "STATIC_DIR",
    "USER",
    "StudioConfig",
    "StudioError",
    "list_backups",
    "list_files",
    "make_server",
    "serve",
]

STATIC_DIR = Path(__file__).parent / "_studio"
USER = "duckbase"
DEFAULT_PORT = 8090
MAX_UPLOAD = 50 * 1024 * 1024
HEADER = "X-Duckbase-Studio"
_MAX_QUERY = 2 * 1024 * 1024
_HISTORY = 200  # столько последних запросов помнит раздел «Запрос» (только в памяти, до остановки студии)
_ROWS_DEFAULT = 100
_ROWS_MAX = 100_000
# без object-src и base-uri страница всё равно их не использует; стили в атрибутах нужны разметке таблиц
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
# ответы с данными (JSON): если такой адрес открыть вкладкой, в нём ничего не исполнится
_CSP_DATA = "default-src 'none'; frame-ancestors 'none'; sandbox"
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ttf": "font/ttf",
}
# Вызовы данных, которые есть у студии (адреса и ответы — как были у pgweb, их понимает интерфейс).
# Запрос SQL принимается только методом POST.
_API_GET = ("/api/objects", "/api/connection", "/api/history")
_API_TABLE = re.compile(r"/api/tables/([^/?#]+)(?:/(rows|info|indexes|constraints))?")
_API_POST = ("/api/query",)
_INTERNAL = "/* studio */"  # служебные запросы страницы: в историю не попадают


class StudioError(Exception):
    """Студия не может начать работу; текст — для человека."""


@dataclass
class StudioConfig:
    """Что нужно серверу студии. `doctor` возвращает строки проверок: `[{"level": "ok|warn|fail", "text": …}]`.

    `dsn` — база проекта от роли приложения; `database` — её имя для заголовка страницы. `readonly` — режим
    только чтения. Секреты (пароль, DSN, ключ подписи) в `repr` не попадают.
    """

    project: str
    storage_dir: Path
    backup_dir: Path
    password: str = field(repr=False)
    dsn: str = field(repr=False)
    public_url: str | None = None
    signing_key: str | None = field(default=None, repr=False)
    doctor: Callable[[], list[dict]] | None = None
    max_upload: int = MAX_UPLOAD
    database: str | None = None
    readonly: bool = False


def list_files(storage_dir: Path) -> list[dict]:
    """Бакеты проекта и их файлы — по тому же правилу, что у хранилища. Ссылки и скрытые файлы не показываются."""
    store = Storage(storage_dir)
    buckets = []
    for info in store.list_buckets():
        folder = store.bucket_dir(info.name)
        files = []
        for f in sorted(folder.rglob("*")):
            rel = f.relative_to(folder)
            if any(part.startswith(".") for part in rel.parts):
                continue
            try:
                if f.is_symlink() or not f.is_file():
                    continue
                st = f.stat()
            except OSError:
                continue  # файл убрали, пока шёл обход
            files.append({"path": rel.as_posix(), "size": st.st_size, "mtime": int(st.st_mtime)})
        buckets.append({"name": info.name, "public": info.public, "files": files})
    return buckets


def _folder_size(folder: Path) -> int:
    total = 0
    for f in folder.rglob("*"):
        with suppress(OSError):
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
    return total


def list_backups(backup_dir: Path) -> list[dict]:
    """Ежедневные копии, новые сверху: дата, размер, число строк по таблицам и число файлов из manifest.json.

    Копией считается то же, что считает ею сам бэкап: папка с именем-датой. Недостроенные и чужие папки пропускаются.
    """
    out = []
    for d in reversed(backup.list_copies(Path(backup_dir) / "daily")):
        entry: dict = {"date": d.name, "size": _folder_size(d)}
        try:
            manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            counts, files = manifest.get("counts", {}), manifest.get("files", {})
            if not isinstance(counts, dict) or not isinstance(files, dict):
                raise TypeError("manifest")
            created = manifest.get("created_at")
            entry.update(created_at=created if isinstance(created, str) else None, counts=counts, files=len(files))
        except (OSError, ValueError, AttributeError, TypeError):
            entry["broken"] = True
        out.append(entry)
    return out


class _Handler(BaseHTTPRequestHandler):
    server_version = "duckbase-studio"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # молчащее соединение не держит поток сервера вечно
    cfg: StudioConfig
    hosts: frozenset[str]
    port: int
    checks_lock: threading.Lock
    checks_cache: dict
    db: studio_db.StudioDB
    history: list
    history_lock: threading.Lock

    def log_message(self, format, *args):  # noqa: A002 — имя задано базовым классом
        pass  # в запросах — текст SQL и имена файлов: в журнал сервера они не пишутся

    # ---------- ответы ----------
    def _send(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        if self.close_connection:
            self.send_header("Connection", "close")  # клиент узнаёт, что соединение дальше не используется
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _data(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
        self._send(status, body, ctype, {"Content-Security-Policy": _CSP_DATA, **(extra or {})})

    def _json(self, data, status: int = 200) -> None:
        self._data(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _error(self, status: int, text: str, extra: dict[str, str] | None = None) -> None:
        body = json.dumps({"error": text, "status": status}, ensure_ascii=False).encode()
        self._data(status, body, "application/json; charset=utf-8", extra)

    # ---------- проверки до любой работы ----------
    def _allowed(self, call: bool) -> bool:
        """Свой ли это запрос: адрес сервера, пароль, не начат ли он чужой страницей. Сам отвечает отказом.

        `call` — вызов, который что-то читает из базы или меняет (`/api/…`, `/studio/…`), а не файл страницы.
        """
        keep = self.close_connection
        self.close_connection = True  # тело отклонённого запроса не читаем: соединение не переиспользуется
        host = (self.headers.get("Host") or "").lower()
        if host not in self.hosts:
            self._error(
                403,
                f"Студия открывается по адресу http://127.0.0.1:{self.port}. Если туннель ssh ведёт на другой порт "
                "вашего компьютера, сделайте порт тем же: "
                f"ssh -o ExitOnForwardFailure=yes -N -L {self.port}:127.0.0.1:{self.port} …",
            )
            return False
        if not self._password_ok():
            self._error(
                401,
                f"Нужны логин {USER} и пароль студии: путь к файлу с паролем напечатала команда duckbase studio.",
                {"WWW-Authenticate": 'Basic realm="duckbase studio", charset="UTF-8"'},
            )
            return False
        foreign = "Запрос начат не страницей студии. Откройте студию по её адресу и повторите действие там."
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in (("same-origin",) if call else ("same-origin", "none")):
            self._error(403, foreign)
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() not in {f"http://{h}" for h in self.hosts}:
            self._error(403, foreign)
            return False
        if call and self.headers.get(HEADER) != "1":
            self._error(403, foreign)
            return False
        self.close_connection = keep
        return True

    def _password_ok(self) -> bool:
        """Логин и пароль из заголовка Basic. Пробелы и перевод строки по краям пароля не в счёт: пароль часто
        копируют вместе с переводом строки (`cat файл | pbcopy`). Сравнение — за постоянное время."""
        scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            user, sep, password = base64.b64decode(token.strip(), validate=True).decode("utf-8").partition(":")
        except (binascii.Error, ValueError):
            return False
        typed = password.strip().encode()
        user_ok = hmac.compare_digest(user.encode(), USER.encode())
        password_ok = hmac.compare_digest(typed, self.cfg.password.strip().encode())
        return bool(sep) and bool(typed) and user_ok and password_ok

    def _body(self, limit: int, what: str) -> bytes | None:
        """Тело запроса не длиннее `limit`; иначе отвечает отказом и возвращает None."""
        raw = self.headers.get("Content-Length")
        if raw is None or not (raw.isascii() and raw.isdigit()):
            self.close_connection = True
            self._error(411, "Нет длины тела запроса.")
            return None
        length = int(raw)
        if length > limit:
            self.close_connection = True
            self._error(413, f"{what} больше {limit // (1024 * 1024)} МБ: студия столько не принимает.")
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self.close_connection = True
            self._error(400, "Запрос оборвался: тело пришло не целиком.")
            return None
        return body

    # ---------- маршруты ----------
    def _handle(self, method: str) -> None:
        """Общая обёртка: любой сбой — ответ 500 одной строкой, без текста запроса в терминале."""
        try:
            parts = urllib.parse.urlsplit(self.path)
            path = parts.path
            call = path.startswith(("/api/", "/studio/"))
            if not self._allowed(call):
                return
            if method == "GET":
                self._get(path, parts.query)
            elif method == "POST":
                self._post(path, parts.query)
            elif method == "HEAD" and not call:
                self._static(path)
            else:
                self.close_connection = True
                self._error(405, "Такой метод студия не принимает.", {"Allow": "POST" if call else "GET, HEAD"})
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001 — сбой одного запроса не должен ронять поток с трассировкой
            self.close_connection = True
            with suppress(OSError):
                self._error(500, f"Сбой студии: {type(e).__name__}. Повторите; если повторяется — перезапустите её.")

    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def do_POST(self) -> None:
        self._handle("POST")

    def _other(self) -> None:
        self._handle(self.command)

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _other

    def _get(self, path: str, query: str) -> None:
        if path.startswith("/api/"):
            if path in _API_POST:
                return self._error(405, "Запрос SQL принимается только методом POST.", {"Allow": "POST"})
            if path == "/api/connection":
                return self._db(self.db.connection)
            if path == "/api/objects":
                return self._db(self.db.objects)
            if path == "/api/history":
                with self.history_lock:
                    return self._json(list(self.history))
            table = _API_TABLE.fullmatch(path)
            name = urllib.parse.unquote(table.group(1)) if table else ""
            if not table or name in (".", "..") or "\x00" in name:
                return self._error(404, "Такого вызова у студии нет.")
            return self._table(name, table.group(2), query)
        if path == "/studio/project":
            return self._json(
                {
                    "project": self.cfg.project,
                    "database": self.cfg.database,
                    "public_url": self.cfg.public_url.rstrip("/") if self.cfg.public_url else None,
                    "max_upload": self.cfg.max_upload,
                    "readonly": self.cfg.readonly,
                }
            )
        if path == "/studio/files":
            try:
                return self._json({"buckets": list_files(self.cfg.storage_dir)})
            except StorageError as e:
                return self._error(500, f"Папка файлов не в порядке: {e.message}")
        if path == "/studio/status":
            checks = self._checks()
            return self._json(
                {
                    "backups": list_backups(self.cfg.backup_dir),
                    "checks": checks,
                    "checked_at": int(self.checks_cache["at"]),
                }
            )
        if path == "/studio/upload":
            return self._error(405, "Загрузка — запросом POST.", {"Allow": "POST"})
        if path.startswith("/studio/"):
            return self._error(404, "Такого вызова у студии нет.")
        return self._static(path)

    def _post(self, path: str, query: str) -> None:
        if path in _API_POST:
            body = self._body(_MAX_QUERY, "Запрос")
            return None if body is None else self._query(body)
        if path == "/studio/upload":
            return self._upload(query)
        self.close_connection = True
        return self._error(404, "Такого вызова у студии нет.")

    def _static(self, path: str) -> None:
        name = "index.html" if path == "/" else path.lstrip("/")
        # имя — только из своих файлов: по списку папки, а не склейкой пути из запроса
        known = {
            p.relative_to(STATIC_DIR).as_posix(): p for p in STATIC_DIR.rglob("*") if p.is_file() and p.suffix in _TYPES
        }
        target = known.get(name)
        if target is None:
            return self._error(404, "Такого файла нет.")
        extra = {"Content-Security-Policy": _CSP} if target.suffix == ".html" else None
        return self._send(200, target.read_bytes(), _TYPES[target.suffix], extra)

    # ---------- данные ----------
    def _db(self, call: Callable[[], object], ok: Callable[[], None] | None = None) -> None:
        """Выполняет вызов слоя данных и отвечает. Ошибка базы — без поля status: так её узнаёт интерфейс."""
        try:
            answer = call()
        except asyncpg.PostgresError as e:
            text = e.message if getattr(e, "message", None) else str(e)
            detail = getattr(e, "detail", None)
            body = json.dumps({"error": f"{text} ({detail})" if detail else text}, ensure_ascii=False).encode()
            return self._data(400, body, "application/json; charset=utf-8")
        except studio_db.Refused as e:
            return self._error(400, str(e))
        except studio_db.Unreachable:
            return self._error(
                502, "База не отвечает: нет связи с Postgres. Проверьте, что он запущен (duckbase doctor), и повторите."
            )
        except studio_db.AnswerTooBig:
            return self._error(
                502,
                f"Ответ базы больше {studio_db.MAX_ANSWER // (1024 * 1024)} МБ. Сузьте запрос: добавьте LIMIT. "
                "Запрос отменён: если он что-то записывал, запись откатилась.",
            )
        except TimeoutError:
            return self._error(
                504,
                f"Запрос идёт дольше {self.db.timeout:g} с. Студия перестала ждать и попросила базу его отменить, "
                "но база могла успеть его выполнить: прежде чем повторять, проверьте данные.",
            )
        except asyncpg.InterfaceError as e:
            return self._error(400, f"Студия не выполнила запрос: {e}")
        if ok is not None:
            ok()
        if isinstance(answer, bytes):
            return self._data(200, answer, "application/json; charset=utf-8")
        return self._json(answer)

    def _table(self, name: str, what: str | None, query: str) -> None:
        if what is None:
            return self._db(lambda: self.db.table_columns(name))
        if what == "info":
            return self._db(lambda: self.db.table_info(name))
        if what == "indexes":
            return self._db(lambda: self.db.table_indexes(name))
        if what == "constraints":
            return self._db(lambda: self.db.table_constraints(name))
        args = urllib.parse.parse_qs(query, keep_blank_values=True)

        def one(key: str) -> str:
            return (args.get(key) or [""])[0]

        def number(key: str, default: int) -> int:
            raw = one(key)
            if not raw:
                return default
            return int(raw) if raw.isascii() and raw.isdigit() else -1

        limit, offset = number("limit", _ROWS_DEFAULT), number("offset", 0)
        order = one("sort_order").upper() or "ASC"
        if not (1 <= limit <= _ROWS_MAX) or offset < 0:
            return self._error(400, f"limit — целое от 1 до {_ROWS_MAX}, offset — целое от 0.")
        if order not in ("ASC", "DESC"):
            return self._error(400, "Порядок сортировки — ASC или DESC.")
        if "\x00" in one("sort_column") + one("where"):
            return self._error(400, "В параметрах запроса нулевой байт.")
        return self._db(
            lambda: self.db.table_rows(
                name,
                limit=limit,
                offset=offset,
                sort_column=one("sort_column") or None,
                sort_order=order,
                where=one("where") or None,
            )
        )

    def _query(self, body: bytes) -> None:
        """Запрос SQL из тела: форма `query=…` (так шлёт страница) или JSON `{"query": "…"}`. Текст — как есть."""
        try:
            text = body.decode("utf-8")
            if (self.headers.get("Content-Type") or "").startswith("application/json"):
                sql = json.loads(text).get("query") if text else None
            else:
                sql = (urllib.parse.parse_qs(text, keep_blank_values=True).get("query") or [None])[0]
        except (UnicodeDecodeError, ValueError, AttributeError):
            sql = None
        if not isinstance(sql, str) or not sql.strip():
            return self._error(400, "Запрос пустой — выполнять нечего.")
        if "\x00" in sql:
            return self._error(400, "В запросе нулевой байт: Postgres такой текст не принимает.")

        def remember() -> None:
            if sql.lstrip().startswith(_INTERNAL):
                return
            stamp = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
            with self.history_lock:
                self.history.append({"query": sql, "timestamp": stamp})
                del self.history[:-_HISTORY]

        return self._db(lambda: self.db.query(sql), remember)

    def _upload(self, query: str) -> None:
        """Кладёт тело запроса файлом в бакет через хранилище duckbase: те же проверки пути, что у приложения."""
        if self.cfg.readonly:
            self.close_connection = True  # тело не читаем
            return self._error(403, "Студия запущена в режиме только чтения: загрузка файлов выключена.")
        args = urllib.parse.parse_qs(query, keep_blank_values=True)
        bucket = (args.get("bucket") or [""])[0]
        rel = (args.get("path") or [""])[0]
        # заменить существующий файл — только по явному слову; «upsert=0» или пустое значение заменой не считается
        upsert = (args.get("upsert") or [""])[0] in ("1", "true")
        body = self._body(self.cfg.max_upload, "Файл")
        if body is None:
            return None
        if not bucket or not rel:
            return self._error(400, "Нужны бакет и путь файла.")
        storage = Storage(self.cfg.storage_dir, self.cfg.public_url, self.cfg.signing_key)
        try:
            asyncio.run(storage.from_(bucket).upload(rel, body, {"upsert": "true" if upsert else "false"}))
        except StorageError as e:
            return self._error(e.status if 400 <= e.status < 500 else 500, e.message)
        answer = {"ok": True, "key": f"{bucket}/{rel}"}
        if getattr(os, "geteuid", lambda: -1)() == 0:
            # студию запускают от root, а файлы читает приложение: новый файл и папки отдаются владельцу хранилища
            try:
                server.adopt_storage(self.cfg.storage_dir)
            except OSError:
                answer["warning"] = "загружен, но владельцем остался root: выполните duckbase init ещё раз"
        return self._json(answer)

    def _checks(self) -> list[dict]:
        """Строки проверок проекта; результат держится 30 секунд, чтобы не гонять их на каждый запрос."""
        if self.cfg.doctor is None:
            return []
        with self.checks_lock:
            if time.monotonic() - self.checks_cache["mono"] > 30:
                try:
                    lines = self.cfg.doctor()
                except Exception as e:  # noqa: BLE001 — сбой проверок не должен ронять страницу состояния
                    lines = [{"level": "fail", "text": f"проверки не выполнились: {type(e).__name__}"}]
                self.checks_cache.update(mono=time.monotonic(), at=time.time(), lines=lines)
            return self.checks_cache["lines"]


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    db: studio_db.StudioDB | None = None

    def handle_error(self, request, client_address):  # noqa: ARG002 — подпись задана базовым классом
        # без трассировки: в ней оказался бы текст запроса
        e = sys.exc_info()[1]
        if not isinstance(e, ConnectionError | TimeoutError):
            print(f"duckbase studio: сбой при ответе ({type(e).__name__})", file=sys.stderr)

    def server_close(self) -> None:
        super().server_close()
        if self.db is not None:
            self.db.close()


def make_server(cfg: StudioConfig, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Сервер студии на 127.0.0.1 (порт 0 — любой свободный). Без пароля не создаётся.

    Порт занимается сразу (занят — OSError); к базе сервер подключается при первом вызове данных.
    """
    if not cfg.password or not cfg.password.strip():
        raise ValueError("Студия без пароля не запускается")
    httpd = _Server(("127.0.0.1", port), _Handler)
    actual = httpd.server_address[1]
    httpd.db = studio_db.StudioDB(cfg.dsn, readonly=cfg.readonly)
    httpd.RequestHandlerClass = type(
        "StudioHandler",
        (_Handler,),
        {
            "cfg": cfg,
            "port": actual,
            "hosts": frozenset({f"127.0.0.1:{actual}", f"localhost:{actual}"}),
            "checks_lock": threading.Lock(),
            "checks_cache": {"mono": float("-inf"), "at": 0.0, "lines": []},
            "db": httpd.db,
            "history": [],
            "history_lock": threading.Lock(),
        },
    )
    return httpd


def serve(cfg: StudioConfig, port: int = DEFAULT_PORT, ready: Callable[[int], None] | None = None) -> None:
    """Запускает студию и ждёт Ctrl+C. Сначала проверяет связь с базой (нет — StudioError).

    `ready(порт)` вызывается, когда сервер уже слушает и база ответила.
    """
    httpd = make_server(cfg, port)
    try:
        try:
            httpd.db.ping()
        except studio_db.Unreachable:
            raise StudioError("нет связи с базой проекта: проверьте, что Postgres запущен (duckbase doctor)") from None
        except TimeoutError:
            raise StudioError("база проекта не ответила вовремя") from None
        except asyncpg.PostgresError as e:
            raise StudioError(f"база проекта отказала в подключении: {e}") from None
        if ready:
            ready(httpd.server_address[1])
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
