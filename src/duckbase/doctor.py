"""`duckbase doctor`: проверки проекта. Каждая проверка — маленькая функция, возвращающая `Check`.

Значения из конфига (DSN, токены) в текст проверок не попадают.
"""

from __future__ import annotations

import grp
import inspect
import os
import pwd
import shlex
import shutil
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import asyncpg

from duckbase import config
from duckbase.backup import BackupConfig, load_config
from duckbase.errors import BackupError, StorageError
from duckbase.pgtools import run_pg, tools_env
from duckbase.storage import Storage

OK, WARN, FAIL = "OK", "ПРЕДУПРЕЖДЕНИЕ", "ОШИБКА"

# копия дня снимается каждые 3 часа: старше 7 часов — пропущены два запуска подряд
MAX_DAILY_AGE = 7 * 3600
# код выхода doctor --alert: проверки провалены, тревога отправлена
ALERTED = 3
MIN_FREE = 2 * 1024**3
SYSTEMD_DIR = Path("/etc/systemd/system")
_OPTIONAL = (
    ("DUCKBASE_PUBLIC_URL", "ссылки на открытые файлы нельзя построить"),
    ("DUCKBASE_TG_TOKEN", "бэкап и тревоги не смогут писать в Telegram"),
    ("DUCKBASE_TG_CHAT", "недельная копия не будет отправлена"),
    ("DUCKBASE_ALERT_CHATS", "тревоги о сбоях некому получить"),
)


@dataclass(frozen=True)
class Check:
    level: str
    text: str


def format_check(c: Check) -> str:
    return f"{c.level:<14} {c.text}"


def check_env_mode(path: Path) -> Check:
    mode = path.stat().st_mode & 0o777
    if mode & ~0o640:
        return Check(FAIL, f"права файла {path.name}: {mode:04o}, должно быть не шире 0640 (в файле пароли и ключи)")
    return Check(OK, f"права файла {path.name}: {mode:04o}")


async def check_database(dsn: str) -> Check:
    try:
        conn = await asyncpg.connect(dsn, timeout=10)
    except (OSError, asyncpg.PostgresError, TimeoutError) as e:
        return Check(FAIL, f"база не отвечает ({type(e).__name__})")
    try:
        await conn.fetchval("select 1")
    finally:
        await conn.close()
    return Check(OK, "база отвечает")


async def check_timezone(dsn: str) -> Check:
    """Часовой пояс самой базы (не сессии клиента, она всегда UTC)."""
    try:
        conn = await asyncpg.connect(dsn, timeout=10)
    except (OSError, asyncpg.PostgresError, TimeoutError) as e:
        return Check(FAIL, f"часовой пояс базы не проверен: база не отвечает ({type(e).__name__})")
    try:
        tz = await conn.fetchval("show timezone")
    finally:
        await conn.close()
    if tz != "UTC":
        return Check(FAIL, f"часовой пояс базы {tz}, нужен UTC (ALTER DATABASE … SET timezone = 'UTC')")
    return Check(OK, "часовой пояс базы UTC")


def _timer_zone(timer: Path) -> str | None:
    """Пояс из строки `OnCalendar` таймера; `""` — пояс не указан (время сервера); None — строки нет."""
    for line in timer.read_text(encoding="utf-8").splitlines():
        if line.startswith("OnCalendar="):
            last = line.split()[-1]
            return "" if ":" in last else last
    return None


def check_backup_timezone(values: Mapping[str, str], tz: str, systemd_dir: Path) -> Check:
    """Пояс суток копий (`DUCKBASE_TZ`) и пояс установленного таймера недельной копии.

    Разные пояса — недельная копия проекта может прийтись не на воскресенье: таймер запускает её в воскресенье по
    своему поясу, а копия считает день по `DUCKBASE_TZ`.
    """
    timer = systemd_dir / "duckbase-backup-weekly@.timer"
    if not values.get("DUCKBASE_TZ"):
        return Check(WARN, f"DUCKBASE_TZ не задан: сутки копий считаются по {tz}; задайте пояс, как у таймеров")
    if not timer.is_file():
        return Check(OK, f"пояс копий {tz} (таймер недельной копии не установлен)")
    timer_tz = _timer_zone(timer)
    if timer_tz == "":
        return Check(WARN, f"таймер недельной копии идёт по местному времени сервера, копии — по {tz}; укажите пояс")
    if timer_tz is not None and timer_tz != tz:
        return Check(
            WARN,
            f"таймер недельной копии в поясе {timer_tz}, а копии — в {tz} (DUCKBASE_TZ): недельная копия может "
            "прийтись не на воскресенье; сделайте пояса одинаковыми",
        )
    return Check(OK, f"пояс копий {tz}, как у таймеров")


_PROVIDERS = {"c": "libc", "i": "icu", "b": "builtin", "d": "по умолчанию"}


async def check_text_order(dsn: str) -> Check:
    """Сведения (никогда не ОШИБКА и не ПРЕДУПРЕЖДЕНИЕ): как база сравнивает и сортирует текст.

    От этого зависят `order()` и `gt/lt` по текстовым колонкам; в Supabase порядок может быть другим.
    Проба `'a' < 'B'`: истина — языковой порядок, ложь — побайтовый, как в локали C.
    """
    try:
        conn = await asyncpg.connect(dsn, timeout=10)
    except Exception as e:
        return Check(OK, f"порядок текста не проверен: база не отвечает ({type(e).__name__})")
    try:
        row = await conn.fetchrow(
            # локаль ICU: datlocale в 17, daticulocale в 16 — через jsonb, чтобы не зависеть от версии
            "select datcollate, datctype, datlocprovider::text as provider, 'a' < 'B' as linguistic, "
            "coalesce(to_jsonb(d) ->> 'datlocale', to_jsonb(d) ->> 'daticulocale') as icu_locale "
            "from pg_database d where datname = current_database()"
        )
    except Exception as e:
        return Check(OK, f"порядок текста не проверен ({type(e).__name__})")
    finally:
        with suppress(Exception):
            await conn.close()
    kind = (
        "языковой — регистр не разделяет алфавит"
        if row["linguistic"]
        else "побайтовый (как в локали C) — заглавные латинские раньше строчных, Ё/ё вне алфавита"
    )
    provider = _PROVIDERS.get(row["provider"], row["provider"])
    if row["provider"] == "i" and row["icu_locale"]:
        provider += f", локаль ICU {row['icu_locale']}"
    return Check(
        OK,
        f"порядок текста: {kind}; локаль базы {row['datcollate']}, ctype {row['datctype']}, провайдер {provider}. "
        "Сверьте с Supabase до переезда (docs/API.md, «Отличия от supabase-py», пункт 4)",
    )


def _owner_name(path: Path) -> str:
    uid = path.stat().st_uid
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


_SHOW_ENTRIES = 5


def _entry_uid(path: Path) -> int:
    """Владелец записи без перехода по ссылке."""
    return os.lstat(path).st_uid


def _offenders(folder: Path, bad: Callable[[int], bool]) -> tuple[int, list[Path]]:
    """Папки и обычные файлы ниже `folder` (ссылки не в счёт), чей владелец `bad`: (сколько всего, первые пять)."""
    count, shown = 0, []
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames.sort()
        for name in (*dirnames, *sorted(filenames)):
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                uid = _entry_uid(path)
            except OSError:
                continue
            if bad(uid):
                count += 1
                if len(shown) < _SHOW_ENTRIES:
                    shown.append(path)
    return count, shown


def _group_name(gid: int) -> str:
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def _offenders_text(storage_dir: Path, count: int, shown: list[Path]) -> str:
    listed = ", ".join(str(p.relative_to(storage_dir)) for p in shown)
    return f"{count} записей ниже public/ и private/ ({listed}{', …' if count > len(shown) else ''})"


def check_storage_dirs(storage_dir: Path, user: str | None) -> Check:
    """`public/` и `private/` есть и принадлежат приложению, и всё ниже них — тоже (root пишет, например, `files`)."""
    missing = [k for k in ("public", "private") if not (storage_dir / k).is_dir()]
    if missing:
        return Check(FAIL, f"в {storage_dir} нет папок: {', '.join(missing)}")
    tops = [storage_dir / k for k in ("public", "private")]
    owners = {_owner_name(p) for p in tops}
    if user is not None:
        if owners != {user}:
            return Check(FAIL, f"public/ и private/ принадлежат {', '.join(sorted(owners))}, а не {user}")
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            return Check(FAIL, f"нет пользователя Unix {user}")
        count, shown = 0, []
        for top in tops:
            n, s = _offenders(top, lambda uid: uid != pw.pw_uid)
            count, shown = count + n, (shown + s)[:_SHOW_ENTRIES]
        if count:
            dirs = " ".join(shlex.quote(str(p)) for p in tops)
            return Check(
                FAIL,
                f"{_offenders_text(storage_dir, count, shown)} принадлежат не {user}: приложение не сможет в них "
                f"писать. Исправить: chown -R {user}:{_group_name(pw.pw_gid)} {dirs}",
            )
        return Check(OK, f"public/ и private/ есть, владелец {user} (и всего, что внутри)")
    if "root" in owners:
        return Check(
            WARN, "public/ или private/ принадлежат root: приложение не от root не сможет писать (укажите --user)"
        )
    count, shown, fixes = 0, [], []
    for top in tops:
        n, s = _offenders(top, lambda uid: uid == 0)
        if n:
            st = top.stat()
            fixes.append(f"chown -R {_owner_name(top)}:{_group_name(st.st_gid)} {shlex.quote(str(top))}")
        count, shown = count + n, (shown + s)[:_SHOW_ENTRIES]
    if count:
        return Check(
            WARN,
            f"{_offenders_text(storage_dir, count, shown)} принадлежат root, а папки — нет: приложение не сможет "
            f"в них писать. Исправить: {'; '.join(fixes)}",
        )
    return Check(OK, f"public/ и private/ есть, владелец {', '.join(sorted(owners))}")


def check_buckets(storage_dir: Path) -> Check:
    try:
        buckets = Storage(storage_dir).list_buckets()
    except StorageError as e:
        return Check(FAIL, e.message)
    return Check(OK, f"бакетов: {len(buckets)}, ни один не лежит в обеих папках")


def check_age_recipient(recipient: str | None) -> Check:
    if not recipient:
        return Check(FAIL, "не задан DUCKBASE_AGE_RECIPIENT: недельный бэкап не запустится")
    try:
        from duckbase.shipping import _parse_recipient

        _parse_recipient(recipient)
    except BackupError as e:
        if "pyrage" in str(e):
            return Check(WARN, "DUCKBASE_AGE_RECIPIENT задан, но пакет pyrage не установлен: ключ не проверен")
        return Check(FAIL, "DUCKBASE_AGE_RECIPIENT не похож на открытый ключ age1…")
    return Check(OK, "DUCKBASE_AGE_RECIPIENT задан и разбирается")


def check_last_daily(backup_dir: Path, now: float | None = None) -> Check:
    now = time.time() if now is None else now
    done = [
        d for d in sorted((backup_dir / "daily").glob("????-??-??"), reverse=True) if (d / "manifest.json").is_file()
    ]
    if not done:
        return Check(WARN, "ежедневных копий ещё нет")
    age = now - (done[0] / "manifest.json").stat().st_mtime
    hours = age / 3600
    if age >= MAX_DAILY_AGE:
        return Check(FAIL, f"последняя копия {done[0].name} старше 7 часов ({hours:.0f} ч): копии перестали делаться")
    return Check(OK, f"последняя ежедневная копия {done[0].name}, {hours:.0f} ч назад")


def check_disk(path: Path, usage: Callable = shutil.disk_usage) -> Check:
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = usage(probe).free
    gb = free / 1024**3
    if free <= MIN_FREE:
        return Check(FAIL, f"на диске {probe} свободно {gb:.1f} ГБ, нужно больше 2 ГБ")
    return Check(OK, f"на диске {probe} свободно {gb:.1f} ГБ")


async def check_tools(cfg: BackupConfig) -> Check:
    """`psql` тем же путём, что `pg_dump` в бэкапе (`DUCKBASE_PG_EXEC` + `DUCKBASE_PG_TOOLS_DSN`)."""
    try:
        await run_pg(
            cfg.pg_exec,
            ["psql", "-X", "-tA", "-v", "ON_ERROR_STOP=1", "-c", "select 1"],
            env=tools_env(cfg.dsn, cfg.tools_dsn),
        )
    except BackupError as e:
        first = str(e).splitlines()[0] if str(e) else "сбой"
        return Check(FAIL, f"инструменты Postgres не отвечают: {first}")
    return Check(OK, "инструменты Postgres (psql через DUCKBASE_PG_EXEC) отвечают")


def check_signing_key(values: Mapping[str, str]) -> Check:
    if not values.get("DUCKBASE_SIGNING_KEY"):
        return Check(FAIL, "не задан DUCKBASE_SIGNING_KEY: ссылки на закрытые файлы подписать нечем")
    return Check(OK, "DUCKBASE_SIGNING_KEY задан")


def check_optional(values: Mapping[str, str]) -> list[Check]:
    return [
        Check(OK, f"{key} задан") if values.get(key) else Check(WARN, f"не задан {key}: {why}")
        for key, why in _OPTIONAL
    ]


def check_live_marker(marker: Path) -> Check:
    if marker.is_file():
        when = marker.read_text(encoding="utf-8", errors="replace").strip() or "дата не записана"
        return Check(OK, f"метка боевой базы есть ({when}): `supabase pull` и `supabase files` отказывают")
    return Check(
        OK,
        "метки боевой базы нет: `supabase pull` и `supabase files` разрешены (после переключения — `supabase go-live`)",
    )


async def run_doctor(
    config_path: Path,
    project: str,
    *,
    user: str | None = None,
    say: Callable[[str], None] = print,
    alert: bool = False,
    systemd_dir: Path = SYSTEMD_DIR,
) -> int:
    """Все проверки по порядку; код 1, если хоть одна `ОШИБКА`.

    `alert` — для запуска по таймеру: проваленные проверки уходят одной тревогой в `DUCKBASE_ALERT_CHATS`
    (нет свежей копии, мало места, база не отвечает), иначе их никто не увидит. С `alert` проваленные проверки дают
    код 3 («проверки провалены, тревога отправлена» — для systemd это не сбой), а код 1 остаётся за поломкой самого
    doctor (не читается файл проекта): такой запуск юнит считает сбоем и его видно в `systemctl --failed`.
    """
    try:
        values = config.read_env(config_path)
        cfg = load_config(config_path)
    except BackupError as e:
        say(format_check(Check(FAIL, str(e))))
        return 1
    marker = config_path.parent / f"{project}.live"
    steps: list[tuple[str, Callable[[], object]]] = [
        ("проект в файле", lambda: _check_project(values, project)),
        ("права файла", lambda: check_env_mode(config_path)),
        ("база", lambda: check_database(cfg.dsn)),
        ("часовой пояс", lambda: check_timezone(cfg.dsn)),
        ("пояс копий", lambda: check_backup_timezone(values, cfg.timezone, systemd_dir)),
        ("порядок текста", lambda: check_text_order(cfg.dsn)),
        ("папки файлов", lambda: check_storage_dirs(cfg.storage_dir, user)),
        ("бакеты", lambda: check_buckets(cfg.storage_dir)),
        ("ключ age", lambda: check_age_recipient(cfg.age_recipient)),
        ("последняя копия", lambda: check_last_daily(cfg.backup_dir)),
        ("место на диске файлов", lambda: check_disk(cfg.storage_dir)),
        ("место на диске копий", lambda: check_disk(cfg.backup_dir)),
        ("инструменты Postgres", lambda: check_tools(cfg)),
        ("ключ подписи", lambda: check_signing_key(values)),
        ("необязательные ключи", lambda: check_optional(values)),
        ("метка боевой базы", lambda: check_live_marker(marker)),
    ]
    failed_lines: list[str] = []

    def collect(line: str) -> None:
        if line.startswith(FAIL):
            failed_lines.append(line[len(FAIL) :].strip())
        say(line)

    failed = False
    for name, make in steps:
        failed |= await _run_step(name, make, collect)
    if alert and failed_lines:
        from duckbase import shipping  # не тянуть Telegram в обычный запуск doctor

        await shipping.alert(cfg, "проверка duckbase doctor", BackupError("\n".join(failed_lines)))
        return ALERTED
    return 1 if failed else 0


def _check_project(values: Mapping[str, str], project: str) -> Check:
    if values["DUCKBASE_PROJECT"] != project:
        return Check(FAIL, f"в конфиге проект {values['DUCKBASE_PROJECT']}, а в команде {project}")
    return Check(OK, f"проект в файле: {project}")


async def _run_step(name: str, make: Callable[[], object], say: Callable[[str], None]) -> bool:
    """Одна проверка: любое исключение — строка `ОШИБКА` с именем проверки и типом исключения (текст исключения
    не печатается: в нём может быть DSN). Строки печатаются сразу. Истина, если была `ОШИБКА`."""
    try:
        result = make()
        if inspect.isawaitable(result):
            result = await result
    except Exception as e:
        result = Check(FAIL, f"{name}: {type(e).__name__}")
    checks = result if isinstance(result, list) else [result]
    for c in checks:
        say(format_check(c))
    return any(c.level == FAIL for c in checks)
