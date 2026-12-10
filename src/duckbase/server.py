"""Серверная часть: `init_project` (новый проект на сервере) и набор файлов сервера (`duckbase kit`)."""

from __future__ import annotations

import os
import pwd
import re
import secrets
import shutil
import stat
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from urllib.parse import quote, urlsplit

import asyncpg

from duckbase import config
from duckbase.errors import BackupError

PROJECT_RE = re.compile(r"[a-z][a-z0-9_]{1,30}")  # имя становится именем роли и базы
APP_PORT = 5433
PG_EXEC = "docker exec -i duckbase-postgres"
PG_TOOLS_DSN = "postgresql://postgres@/postgres?host=/var/run/postgresql"
CONTAINER = "duckbase-postgres"


class InitError(Exception):
    """Проект не создан или создан не до конца. Текст не содержит паролей и ключей."""


def check_project_name(project: str) -> None:
    if not PROJECT_RE.fullmatch(project):
        raise InitError(
            "Недопустимое имя проекта: нужна латиница нижнего регистра, цифры и _, первая буква, от 2 до 31 знака "
            "(имя становится именем роли и базы Postgres)"
        )


def _new_secret() -> str:
    return secrets.token_urlsafe(32)


def app_dsn(project: str, password: str) -> str:
    """DSN приложения; пароль кодируется целиком (`@`, `/`, `:`, `%` и кавычки не ломают адрес)."""
    return f"postgresql://{quote(project, safe='')}:{quote(password, safe='')}@127.0.0.1:{APP_PORT}/{project}"


def admin_dsn_from_file(pass_file: Path) -> str:
    """DSN суперпользователя из файла с паролем (путь, а не пароль, приходит от пользователя)."""
    try:
        password = Path(pass_file).read_text(encoding="utf-8").strip()
    except OSError as e:
        raise InitError(f"Не удалось прочитать файл с паролем Postgres {pass_file}: {e.strerror}") from None
    if not password:
        raise InitError(f"Файл с паролем Postgres {pass_file} пуст")
    return f"postgresql://postgres:{quote(password, safe='')}@127.0.0.1:{APP_PORT}/postgres"


# ---------- права ----------


def _chown(path: Path, uid: int, gid: int, say: Callable[[str], None]) -> None:
    """Владелец и группа. Не от root меняется только группа; каждая пропущенная смена — одна строка."""
    if os.geteuid() == 0:
        os.chown(path, uid, gid)
        return
    st = path.stat()
    if st.st_uid != uid:
        say(f"Пропущено (нужен root): владелец {path} → uid {uid}")
    if st.st_gid != gid:
        try:
            os.chown(path, -1, gid)
        except PermissionError:
            say(f"Пропущено (нужен root): группа {path} → gid {gid}")


def adopt_tree(root: Path, uid: int, gid: int, *, include_root: bool = False) -> int:
    """От root: каждая папка и обычный файл ниже `root` отдаются `uid:gid` (`lchown`, по ссылкам не идёт).

    Сама `root` меняется только при `include_root`. Не от root ничего не делает. Возвращает число изменённых записей.
    Нужна после команд, которые от root пишут в хранилище: приложение работает не от root и иначе не сможет писать.
    """
    if os.geteuid() != 0:
        return 0
    root = Path(root)
    changed = 0
    if include_root and root.is_dir() and not root.is_symlink():
        os.lchown(root, uid, gid)
        changed += 1
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in (*dirnames, *filenames):
            path = os.path.join(dirpath, name)
            try:
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(mode) or stat.S_ISREG(mode):
                os.lchown(path, uid, gid)
                changed += 1
    return changed


def folder_owner(path: Path) -> tuple[int, int]:
    """uid и gid папки."""
    st = os.stat(path)
    return st.st_uid, st.st_gid


def adopt_storage(storage_dir: Path) -> int:
    """Всё ниже `public/` и `private/` — владельцу этой папки (его назначил `init`). Папка у root — ничего."""
    changed = 0
    for kind in ("public", "private"):
        folder = Path(storage_dir) / kind
        if not folder.is_dir():
            continue
        uid, gid = folder_owner(folder)
        if uid != 0:
            changed += adopt_tree(folder, uid, gid)
    return changed


def _makedirs(path: Path, mode: int, made: list[Path]) -> None:
    """Создаёт папку и недостающие родительские, каждую записывает в `made`; права выставляются явно (не по umask)."""
    missing = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        cur = cur.parent
    for d in reversed(missing):
        d.mkdir()
        d.chmod(mode)
        made.append(d)


# ---------- init ----------


def _write_new(path: Path, text: str, mode: int) -> bool:
    """Новый файл (существующий — ошибка) с правами `mode` независимо от umask. Истина, если файл появился."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)
        f = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with f:
        f.write(text)
    return True


def _preflight_paths(project: str, env_path: Path, project_dir: Path, backup_path: Path) -> None:
    if os.path.lexists(env_path):
        raise InitError(f"Ничего не создано: уже есть файл проекта {env_path}")
    for p in (project_dir, backup_path):
        if os.path.lexists(p):
            raise InitError(f"Ничего не создано: уже есть папка {p}")


async def _preflight_db(conn: asyncpg.Connection, project: str) -> None:
    if await conn.fetchval("select 1 from pg_roles where rolname = $1", project):
        raise InitError(f"Ничего не создано: в Postgres уже есть роль {project}")
    if await conn.fetchval("select 1 from pg_database where datname = $1", project):
        raise InitError(f"Ничего не создано: в Postgres уже есть база {project}")


async def _quiet_logs(conn: asyncpg.Connection) -> None:
    """Пароль уходит в `create role`: не даём серверу записать текст запроса в журнал (если хватает прав)."""
    for setting in ("log_statement = 'none'", "log_min_error_statement = 'panic'", "log_min_duration_statement = -1"):
        try:
            await conn.execute(f"set {setting}")
        except asyncpg.InsufficientPrivilegeError:
            return


# Тег языка BCP 47 (en-US, ru-RU, und-u-ks-level2): буквы, цифры, дефисы; проверяется до любых изменений
_ICU_LOCALE_RE = re.compile(r"[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*")


def _check_icu_locale(icu_locale: str) -> None:
    if not _ICU_LOCALE_RE.fullmatch(icu_locale):
        raise InitError(f"--icu-locale: {icu_locale!r} — ожидается тег языка вида en-US")


async def _create_role_and_db(
    conn: asyncpg.Connection, project: str, password: str, created: list[str], icu_locale: str | None = None
) -> None:
    # идентификаторы и пароль собирает сервер: format('%I') и format('%L'), строки из Python в SQL не подставляются
    await _quiet_logs(conn)
    await conn.execute(
        await conn.fetchval("select format('create role %I login password %L', $1::text, $2::text)", project, password)
    )
    created.append(f'роль Postgres "{project}"')
    if icu_locale is None:
        create_db = await conn.fetchval("select format('create database %I owner %I', $1::text, $1::text)", project)
    else:
        # по умолчанию Postgres о неизвестной локали ICU только предупреждает и берёт корневые правила
        await conn.execute("set icu_validation_level = error")
        create_db = await conn.fetchval(
            "select format('create database %I owner %I template template0 locale_provider icu icu_locale %L',"
            " $1::text, $1::text, $2::text)",
            project,
            icu_locale,
        )
    await conn.execute(create_db)
    created.append(f'база Postgres "{project}"')
    await conn.execute(
        await conn.fetchval("select format('alter database %I set timezone = %L', $1::text, 'UTC')", project)
    )


def _manual_commands(
    project: str, made_dirs: list[Path], env_path: Path | None, db_created: bool, role_created: bool
) -> list[str]:
    psql = f"docker exec -i {CONTAINER} psql -U postgres -c"
    cmds = []
    if db_created:
        cmds.append(f"""{psql} 'DROP DATABASE "{project}"'""")
    if role_created:
        cmds.append(f"""{psql} 'DROP ROLE "{project}"'""")
    if env_path is not None:
        cmds.append(f"rm {env_path}")
    cmds += [f"rmdir {d}" for d in reversed(made_dirs)]
    return cmds


async def init_project(
    project: str,
    user: str,
    *,
    admin_dsn: str,
    etc_dir: Path = Path("/etc/duckbase"),
    data_dir: Path = Path("/var/lib/duckbase"),
    backup_dir: Path = Path("/var/backups/duckbase"),
    public_url: str | None = None,
    icu_locale: str | None = None,
    timezone: str = config.DEFAULT_TZ,
    say: Callable[[str], None] = print,
) -> Path:
    """Создаёт проект: роль и базу в Postgres, папки файлов и копий, файл `<etc_dir>/<проект>.env`. Возвращает путь к файлу.

    Всё проверяется до первого изменения: имя, пользователь Unix, адрес, существующие роль, база, файл и папки.
    Сбой посередине ничего не удаляет: ошибка перечисляет, что уже создано, и команды ручной очистки.
    Не от root смена владельца пропускается (по строке на каждую). Пароль и ключ нигде не печатаются.
    """
    check_project_name(project)
    _check_zone(timezone)
    if icu_locale is not None:
        _check_icu_locale(icu_locale)
    if public_url is not None:
        parts = urlsplit(public_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise InitError("--public-url должен быть адресом вида https://example.com")
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        raise InitError(f"Нет пользователя Unix {user}") from None
    etc_dir, data_dir, backup_dir = Path(etc_dir), Path(data_dir), Path(backup_dir)
    env_path = etc_dir / f"{project}.env"
    project_dir = data_dir / project
    storage = project_dir / "storage"
    backup_path = backup_dir / project
    _preflight_paths(project, env_path, project_dir, backup_path)

    try:
        conn = await asyncpg.connect(admin_dsn)
    except (OSError, asyncpg.PostgresError) as e:
        raise InitError(
            f"Не удалось подключиться к Postgres ({type(e).__name__}); проверьте контейнер и пароль"
        ) from None
    password, signing_key = _new_secret(), _new_secret()
    created: list[str] = []
    made_dirs: list[Path] = []
    env_made = False
    try:
        try:
            await _preflight_db(conn, project)
            await _create_role_and_db(conn, project, password, created, icu_locale)
            for d, mode in ((storage / "public", 0o755), (storage / "private", 0o755), (backup_path, 0o700)):
                _makedirs(d, mode, made_dirs)
            for d in (project_dir, storage, storage / "public", storage / "private"):
                _chown(d, pw.pw_uid, pw.pw_gid, say)
            _chown(backup_path, 0, 0, say)
            values = {
                "DUCKBASE_PROJECT": project,
                "DUCKBASE_DSN": app_dsn(project, password),
                "DUCKBASE_STORAGE_DIR": str(storage),
                "DUCKBASE_BACKUP_DIR": str(backup_path),
                "DUCKBASE_PG_EXEC": PG_EXEC,
                "DUCKBASE_PG_TOOLS_DSN": PG_TOOLS_DSN,
                "DUCKBASE_SIGNING_KEY": signing_key,
                "DUCKBASE_TZ": timezone,
            }
            if public_url:
                values["DUCKBASE_PUBLIC_URL"] = public_url
            _makedirs(etc_dir, 0o755, made_dirs)
            env_made = _write_new(env_path, config.render_env(values), 0o640)
            _chown(env_path, 0, pw.pw_gid, say)
        finally:
            await conn.close()
    except InitError:
        raise
    except Exception as e:
        raise _half_way(
            project,
            created,
            made_dirs,
            env_path if env_made or os.path.lexists(env_path) else None,
            e,
            (password, signing_key),
        ) from None
    return env_path


def _half_way(
    project: str, created: list[str], made: list[Path], env_path: Path | None, exc: Exception, secrets_: tuple[str, ...]
) -> InitError:
    reason = f"{type(exc).__name__}: {exc}"
    for s in secrets_:
        reason = reason.replace(s, "***")
    exists = [*created, *[f"папка {d}" for d in made], *([f"файл {env_path}"] if env_path else [])]
    cmds = _manual_commands(
        project, made, env_path, any("база" in c for c in created), any("роль" in c for c in created)
    )
    lines = [
        f"Проект {project} создан не до конца ({reason}). Автоматически ничего не удалено.",
        "Сейчас существует: " + "; ".join(exists) + ".",
        "Чтобы повторить, удалите вручную (по порядку; rmdir не удалит непустую папку):",
        *[f"  {c}" for c in cmds],
    ]
    return InitError("\n".join(lines))


# ---------- набор файлов сервера ----------


def kit_source() -> Path:
    """Папка с набором: внутри установленного пакета (`duckbase/_server`) или `server/` в дереве исходников."""
    packed = resources.files("duckbase").joinpath("_server")
    if packed.is_dir():
        return Path(str(packed))
    return Path(__file__).resolve().parents[2] / "server"


def kit_files() -> list[Path]:
    """Относительные пути всех файлов набора."""
    src = kit_source()
    return sorted(p.relative_to(src) for p in src.rglob("*") if p.is_file() and not p.name.startswith("."))


def _check_zone(name: str) -> None:
    try:
        config.zone(name)
    except BackupError as e:
        raise InitError(str(e)) from None


_ON_CALENDAR = re.compile(r"^(OnCalendar=.*\S)\s+UTC[ \t]*$", re.M)


def copy_kit(dest: Path, *, timezone: str = config.DEFAULT_TZ) -> list[Path]:
    """Копирует набор в `dest`. Любой существующий файл с тем же именем — отказ до копирования, ничего не изменено.

    Таймеры в наборе записаны в UTC; `timezone` подставляется в их строки `OnCalendar` (тот же пояс, что
    `DUCKBASE_TZ` в файле проекта: иначе недельная копия придётся не на воскресенье проекта).
    """
    _check_zone(timezone)
    dest = Path(dest)
    files = kit_files()
    if not files:
        raise InitError("Набор серверных файлов не найден в пакете")
    conflicts = [dest / f for f in files if os.path.lexists(dest / f)]
    if conflicts:
        raise InitError("Файлы уже существуют, ничего не скопировано:\n" + "\n".join(f"  {c}" for c in conflicts))
    src = kit_source()
    copied = []
    for rel in files:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel.suffix == ".timer":
            text = (src / rel).read_text(encoding="utf-8")
            target.write_text(_ON_CALENDAR.sub(lambda m: f"{m.group(1)} {timezone}", text), encoding="utf-8")
        else:
            shutil.copyfile(src / rel, target)
        target.chmod(0o644)
        copied.append(target)
    return copied


# ---------- студия (`duckbase studio`) ----------

# контейнер pgweb, который поднимали прежние версии студии: `duckbase studio --stop` убирает его, если он остался
OLD_PGWEB_CONTAINER = "duckbase-pgweb"


def studio_password(pass_file: Path) -> str:
    """Пароль студии из файла (`0o600`); файла нет — создаётся новый случайный. Файл с широкими правами — отказ."""
    pass_file = Path(pass_file)
    if os.path.lexists(pass_file):
        mode = pass_file.stat().st_mode & 0o777
        if mode & 0o077:
            raise InitError(f"Права файла {pass_file} {mode:04o}: нужны 0600 (пароль студии). Исправьте и повторите")
        password = pass_file.read_text(encoding="utf-8").strip()
        if not password:
            raise InitError(f"Файл {pass_file} пуст")
        return password
    password = _new_secret()
    _write_new(pass_file, password + "\n", 0o600)
    return password


def run_docker(args: list[str], env: dict[str, str], quiet: bool = False) -> int:
    """Единственное место запуска `docker`. Секреты — только в `env`, не в `args`. Возвращает код выхода.

    `quiet` — вывод docker скрыт (для проверок вроде `container inspect`)."""
    import subprocess

    try:
        out = subprocess.DEVNULL if quiet else None
        return subprocess.run(
            ["docker", *args], env={**os.environ, **env}, check=False, stdout=out, stderr=out
        ).returncode
    except FileNotFoundError:
        raise InitError("Не найдена команда docker") from None
