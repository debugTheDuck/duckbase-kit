"""Недельный бэкап: шифрование ключом age, части по 45 МБ, отправка в Telegram, восстановление.

В Telegram уходит только зашифрованное. Порядок `weekly`: ежедневная копия → проверка восстановлением →
tar → шифрование → разбиение → части → итоговое сообщение; рабочие файлы лежат в `<backup_dir>/outbox/`
и удаляются при любом исходе. `pyrage` и `httpx` подключаются лениво (extra `backup`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from duckbase.backup import (
    _CHUNK,
    BackupConfig,
    _acquire_lock,
    _check_config,
    _count_via_psql,
    _daily_locked,
    _hash_tree,
    _mkdir_private,
    _prepare_dirs,
    _psql_lines,
    _rmtree,
    _sha256_file,
    _today,
    _verify_locked,
)
from duckbase.errors import BackupError
from duckbase.pgtools import pg_env, run_pg
from duckbase.telegram import send_document, send_message

__all__ = [
    "alert",
    "decrypt",
    "encrypt",
    "human_size",
    "join",
    "keygen",
    "make_archive",
    "restore",
    "split",
    "weekly",
]

_log = logging.getLogger(__name__)

_INSTALL_HINT = 'pip install "duckbase[backup]"'
_MAX_PART = 49 * 1024 * 1024  # лимит Bot API на файл — 50 МБ
_PART_RE = re.compile(r"(?P<base>.+)\.part(?P<n>\d{2,})of(?P<m>\d{2,})")
_PROJECT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ALERT_LIMIT = 500
_ROLE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")


# ---------- мелочи ----------


def human_size(n: int) -> str:
    """Размер двоичными единицами: `512 Б`, `1,5 КБ`, `52,7 МБ`, `2,0 ГБ` (один знак после запятой)."""
    if n < 1024:
        return f"{n} Б"
    units = ("КБ", "МБ", "ГБ")
    value, i = n / 1024, 0
    while round(value, 1) >= 1024 and i < len(units) - 1:  # 1023,96 КБ — это уже «1,0 МБ»
        value, i = value / 1024, i + 1
    return f"{value:.1f}".replace(".", ",") + f" {units[i]}"


def _pyrage() -> Any:
    try:
        import pyrage
        import pyrage.x25519  # noqa: F401  # подмодуль подключается явно
    except ImportError:
        raise BackupError(f"Для шифрования нужен пакет pyrage: {_INSTALL_HINT}") from None
    return pyrage


def _open_new_private(path: Path) -> int:
    """Создаёт новый файл 0o600 и возвращает дескриптор (существующий не трогает и по ссылке не идёт)."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise BackupError(f"Файл {path.name} уже есть: поверх он не пишется") from None
    except OSError as e:
        raise BackupError(f"Не удалось создать {path.name}: {e.strerror}") from None
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _create_private(path: Path) -> None:
    os.close(_open_new_private(path))


# ---------- ключи и шифрование ----------


def keygen(out: Path) -> str:
    """Создаёт пару ключей age: закрытый — в файл `out` (0o600, существующий не перезаписывается), открытый — результат.

    Файл читается и командой `age -d -i`. Закрытый ключ нигде не печатается и в ошибки не попадает.
    """
    x25519 = _pyrage().x25519
    out = Path(out)
    identity = x25519.Identity.generate()
    public = str(identity.to_public())
    content = f"# created: {datetime.now(UTC).isoformat(timespec='seconds')}\n# public key: {public}\n{identity}\n"
    fd = _open_new_private(out)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:  # запись через тот же дескриптор, без второго open по пути
            f.write(content)
    except OSError as e:
        with suppress(OSError):
            out.unlink()
        raise BackupError(f"Не удалось записать ключ в {out.name}: {e.strerror}") from None
    except BaseException:
        with suppress(OSError):
            out.unlink()
        raise
    return public


def _load_identities(identity_file: Path) -> list[Any]:
    x25519 = _pyrage().x25519
    try:
        text = Path(identity_file).read_text(encoding="utf-8")
    except (OSError, ValueError):
        raise BackupError("Не удалось прочитать файл с закрытым ключом") from None
    identities = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            identities.append(x25519.Identity.from_str(line))
        except Exception:
            raise BackupError("В файле нет корректного закрытого ключа age (AGE-SECRET-KEY-1…)") from None
    if not identities:
        raise BackupError("В файле нет закрытого ключа age (AGE-SECRET-KEY-1…)")
    return identities


def _parse_recipient(recipient: str) -> Any:
    x25519 = _pyrage().x25519
    try:
        return x25519.Recipient.from_str(recipient.strip())
    except Exception:
        raise BackupError("Неверный получатель age: ожидается открытый ключ вида age1…") from None


def encrypt(src: Path, dst: Path, recipient: str) -> None:
    """Файл → файл, шифрование ключом age. Новый файл 0o600; при сбое недописанный файл удаляется."""
    pyrage = _pyrage()
    rcpt = _parse_recipient(recipient)
    src, dst = Path(src), Path(dst)
    _create_private(dst)
    try:
        pyrage.encrypt_file(str(src), str(dst), [rcpt])
    except BaseException as e:
        with suppress(OSError):
            dst.unlink()
        if isinstance(e, Exception):
            raise BackupError(f"Не удалось зашифровать {src.name}") from None
        raise


def decrypt(src: Path, dst: Path, identity_file: Path) -> None:
    """Файл → файл, расшифровка закрытым ключом из `identity_file`. При любой ошибке выходного файла не остаётся."""
    pyrage = _pyrage()
    identities = _load_identities(identity_file)
    src, dst = Path(src), Path(dst)
    _create_private(dst)
    try:
        pyrage.decrypt_file(str(src), str(dst), identities)
    except BaseException as e:
        with suppress(OSError):
            dst.unlink()
        if isinstance(e, Exception):
            raise BackupError("Не удалось расшифровать: ключ не подходит или архив повреждён") from None
        raise


# ---------- архив ----------


def _tar_info(name: str, st: os.stat_result, *, is_dir: bool) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE if is_dir else tarfile.REGTYPE
    info.mode = 0o700 if is_dir else 0o600
    info.mtime = int(st.st_mtime)
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.size = 0 if is_dir else st.st_size
    return info


def _add_file(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    """Обычный файл целиком (жёсткая ссылка из соседней копии тоже кладётся содержимым, а не ссылкой)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if stat.S_ISREG(st.st_mode):
            tar.addfile(_tar_info(arcname, st, is_dir=False), f)


def _add_tree(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    tar.addfile(_tar_info(arcname, os.lstat(path), is_dir=True))
    for entry in sorted(os.scandir(path), key=lambda e: e.name):
        if entry.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            _add_tree(tar, Path(entry.path), f"{arcname}/{entry.name}")
        elif entry.is_file(follow_symlinks=False):
            _add_file(tar, Path(entry.path), f"{arcname}/{entry.name}")


def make_archive(snapshot: Path, out: Path) -> Path:
    """Копия → tar без сжатия: `db.dump`, `manifest.json`, `files/…` (по порядку имён; ссылки пропускаются)."""
    snapshot, out = Path(snapshot), Path(out)
    for name in ("db.dump", "manifest.json"):
        try:
            ok = stat.S_ISREG(os.lstat(snapshot / name).st_mode)
        except OSError:
            ok = False
        if not ok:
            raise BackupError(f"В копии нет {name}: архив не собрать")
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    except OSError as e:
        raise BackupError(f"Не удалось создать {out.name}: {e.strerror}") from None
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f, tarfile.open(fileobj=f, mode="w", format=tarfile.PAX_FORMAT) as tar:
            _add_file(tar, snapshot / "db.dump", "db.dump")
            _add_file(tar, snapshot / "manifest.json", "manifest.json")
            files = snapshot / "files"
            if files.is_dir() and not files.is_symlink():
                _add_tree(tar, files, "files")
    except BaseException as e:
        with suppress(OSError):
            out.unlink()
        if isinstance(e, OSError):
            raise BackupError(f"Не удалось собрать архив: {e.strerror}") from None
        raise
    return out


def _check_member(m: tarfile.TarInfo) -> None:
    name = m.name
    shown = repr(name[:80])
    if not (m.isreg() or m.isdir()):
        raise BackupError(f"Недопустимый элемент архива (не файл и не папка): {shown}")
    if name.startswith("/") or any(p in ("", ".", "..") for p in name.split("/")):
        raise BackupError(f"Недопустимое имя в архиве: {shown}")
    if name in ("db.dump", "manifest.json"):
        ok = m.isreg()
    elif name == "files":
        ok = m.isdir()
    else:
        ok = name.startswith("files/")
    if not ok:
        raise BackupError(f"Неожиданный элемент в архиве: {shown}")


def _safe_extract(tar_path: Path, dest: Path) -> None:
    """Распаковка с проверкой каждого элемента до записи чего-либо; дополнительно фильтр `data` стандартной библиотеки."""
    try:
        with tarfile.open(tar_path, "r:") as tar:
            members = tar.getmembers()
            seen: set[str] = set()
            for m in members:
                _check_member(m)
                if m.name in seen:
                    raise BackupError(f"Имя повторяется в архиве: {m.name[:80]!r}")
                seen.add(m.name)
            tar.extractall(dest, members=members, filter="data")
            for m in members:  # фильтр `data` права папок не задаёт: данные внутри открытые, папки закрываем
                if m.isdir():
                    (Path(dest) / m.name).chmod(0o700)
    except (tarfile.TarError, OSError) as e:
        raise BackupError(f"Архив не распаковать: {type(e).__name__}") from None


# ---------- части ----------


def split(src: Path, part_size: int) -> list[Path]:
    """Режет файл на части `<имя>.partNNofMM` рядом с ним (суффикс есть и у единственной части)."""
    src = Path(src)
    if part_size <= 0:
        raise BackupError("part_size должен быть больше нуля")
    try:
        size = src.stat().st_size
    except OSError as e:
        raise BackupError(f"Не удалось прочитать {src.name}: {e.strerror}") from None
    if size == 0:
        raise BackupError(f"{src.name} пуст: резать нечего")
    count = -(-size // part_size)
    width = max(2, len(str(count)))
    created: list[Path] = []
    try:
        with src.open("rb") as f:
            for i in range(1, count + 1):
                part = src.with_name(f"{src.name}.part{i:0{width}d}of{count:0{width}d}")
                _create_private(part)
                created.append(part)
                with part.open("wb") as o:
                    left = part_size
                    while left > 0 and (chunk := f.read(min(_CHUNK, left))):
                        o.write(chunk)
                        left -= len(chunk)
            if f.read(1):
                raise BackupError(f"{src.name} изменился во время разбиения")
    except BaseException as e:
        for p in created:
            with suppress(OSError):
                p.unlink()
        if isinstance(e, OSError):
            raise BackupError(f"Не удалось разбить {src.name}: {e.strerror}") from None
        raise
    return created


def join(parts_dir: Path, out: Path) -> Path:
    """Склеивает части из папки в `out`. Все части — одного архива, номера 1..MM без пропусков и повторов.

    Файлы, не похожие на часть, игнорируются; похожий на часть, но неподходящий — ошибка.
    """
    parts_dir, out = Path(parts_dir), Path(out)
    try:
        names = sorted(os.listdir(parts_dir))
    except OSError as e:
        raise BackupError(f"Не удалось прочитать папку с частями: {e.strerror}") from None
    found = []
    for name in names:
        m = _PART_RE.fullmatch(name)
        if m:
            found.append((name, m["base"], int(m["n"]), int(m["m"])))
    if not found:
        raise BackupError("В папке нет частей архива (*.partNNofMM)")
    if len({base for _, base, _, _ in found}) > 1:
        raise BackupError("В папке части разных архивов: уберите лишние")
    totals = {total for *_, total in found}
    if len(totals) > 1:
        raise BackupError("У частей разное число в имени (MM): " + ", ".join(str(t) for t in sorted(totals)))
    total = totals.pop()
    numbers = [n for _, _, n, _ in found]
    if len(set(numbers)) != len(numbers):
        raise BackupError("Номера частей повторяются")
    missing = sorted(set(range(1, total + 1)) - set(numbers))
    if missing or any(not 1 <= n <= total for n in numbers):
        raise BackupError("Не хватает частей: " + (", ".join(f"{i:02d}" for i in missing) or "номера вне 1..MM"))
    ordered = sorted(found, key=lambda x: x[2])
    for name, *_ in ordered:
        try:
            ok = stat.S_ISREG(os.lstat(parts_dir / name).st_mode)
        except OSError:
            ok = False
        if not ok:
            raise BackupError(f"{name} — не обычный файл")
    sizes = [os.lstat(parts_dir / name).st_size for name, *_ in ordered]
    if len(sizes) > 1:
        expected = max(sizes[:-1])
        for (name, *_), size in zip(ordered[:-1], sizes[:-1], strict=True):
            if size != expected:
                raise BackupError(
                    f"Размер {name} ({size} Б) не равен размеру остальных частей ({expected} Б): неполная загрузка?"
                )
        if sizes[-1] > expected:
            raise BackupError(
                f"Размер {ordered[-1][0]} ({sizes[-1]} Б) больше остальных ({expected} Б): части от разных запусков?"
            )
    _create_private(out)
    try:
        with out.open("wb") as o:
            for name, *_ in ordered:
                fd = os.open(parts_dir / name, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as f:
                    shutil.copyfileobj(f, o, _CHUNK)
    except BaseException as e:
        with suppress(OSError):
            out.unlink()
        if isinstance(e, OSError):
            raise BackupError(f"Не удалось склеить части: {e.strerror}") from None
        raise
    return out


# ---------- тревога ----------


def _redact(cfg: BackupConfig, text: str) -> str:
    """Убирает из текста токен Telegram и пароли из DSN."""
    secrets = {cfg.telegram_token}
    for dsn in (cfg.dsn, cfg.tools_dsn):
        if not dsn:
            continue
        try:
            password = urlsplit(dsn).password
        except ValueError:
            continue
        if password:
            secrets.update({password, unquote(password)})
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


async def alert(cfg: BackupConfig, step: str, error: Exception) -> None:
    """Тревога во все `alert_chat_ids`. Недоступность одного чата другие не останавливает; сама не бросает."""
    if not cfg.telegram_token or not cfg.alert_chat_ids:
        return
    detail = _redact(cfg, str(error) or type(error).__name__)[:_ALERT_LIMIT]
    text = f"🔴 Бэкап {cfg.project}: сбой на шаге «{step}»\n{detail}"
    for chat in cfg.alert_chat_ids:
        try:
            await send_message(cfg.telegram_token, chat, text)
        except Exception as e:
            _log.warning("Тревога в чат %s не доставлена: %s", chat, _redact(cfg, str(e)))


@asynccontextmanager
async def _step(cfg: BackupConfig, label: str) -> AsyncIterator[None]:
    """Сбой шага → тревога → `BackupError`. Сбой самой тревоги исходную ошибку не заслоняет."""
    try:
        yield
    except Exception as e:
        with suppress(Exception):
            await alert(cfg, label, e)
        if isinstance(e, BackupError):
            raise
        text = _redact(cfg, str(e))
        e.args = (text,)  # исходное исключение остаётся в __context__: секретов в нём быть не должно
        raise BackupError(f"{label}: {type(e).__name__}: {text}") from None


# ---------- weekly ----------


def _check_weekly(cfg: BackupConfig) -> None:
    if not cfg.age_recipient:
        raise BackupError("Не задан получатель age (DUCKBASE_AGE_RECIPIENT): без шифрования бэкап не отправляется")
    if not cfg.telegram_token:
        raise BackupError("Не задан токен Telegram-бота (DUCKBASE_TG_TOKEN)")
    if not cfg.telegram_chat_id:
        raise BackupError("Не задан чат Telegram для бэкапов (DUCKBASE_TG_CHAT)")
    if not _PROJECT_RE.fullmatch(cfg.project):
        raise BackupError("Имя проекта допускает только латиницу, цифры, точку, дефис и подчёркивание")
    if not 0 < cfg.part_size <= _MAX_PART:
        raise BackupError(f"part_size должен быть от 1 байта до {_MAX_PART} (лимит Telegram — 50 МБ)")
    _parse_recipient(cfg.age_recipient)
    _check_config(cfg)


def _prepare_outbox(outbox: Path) -> None:
    """Пустая рабочая папка 0o700; остаток убитого запуска (открытый tar и т. п.) удаляется."""
    if outbox.is_symlink():
        raise BackupError("outbox — символическая ссылка: рабочая папка не создаётся")
    _rmtree(outbox)
    _mkdir_private(outbox)


class _Lock:
    """Дескриптор flock, который можно отпустить раньше конца запуска."""

    def __init__(self) -> None:
        self.fd: int | None = None

    def take(self, backup_dir: Path, name: str) -> None:
        self.fd = _acquire_lock(backup_dir, name)

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


async def weekly(cfg: BackupConfig, *, today: date | None = None) -> None:
    """Недельный бэкап: `daily` → `verify` → tar → age → части → Telegram → итог. Любой сбой — тревога и `BackupError`.

    `.weekly.lock` держится весь запуск, `.lock` — от начала до готового tar: копия, которую проверил `verify`,
    и есть та, что попадёт в архив (параллельный `daily` отказывает). Шифрование и отправка работают с outbox.
    """
    day = today or _today(cfg.timezone)
    weekly_lock, main_lock = _Lock(), _Lock()
    try:
        async with _step(cfg, "настройка"):
            _check_weekly(cfg)
            daily_dir, weekly_dir = _prepare_dirs(cfg)
            weekly_lock.take(cfg.backup_dir, ".weekly.lock")
            main_lock.take(cfg.backup_dir, ".lock")
        await _weekly_locked(cfg, day, daily_dir, weekly_dir, main_lock)
    finally:
        main_lock.release()
        weekly_lock.release()


async def _weekly_locked(cfg: BackupConfig, day: date, daily_dir: Path, weekly_dir: Path, main_lock: _Lock) -> None:
    assert cfg.age_recipient and cfg.telegram_token and cfg.telegram_chat_id  # проверено в _check_weekly
    outbox = cfg.backup_dir / "outbox"
    try:
        await _weekly_steps(cfg, day, daily_dir, weekly_dir, main_lock, outbox)
    except BaseException:
        with suppress(OSError):  # сбой очистки не заслоняет исходную ошибку
            _rmtree(outbox)
        raise
    async with _step(cfg, "очистка"):
        try:
            _rmtree(outbox)
        except OSError:
            raise BackupError(
                f"Не удалось удалить рабочую папку {outbox}: в ней могут остаться данные, удали её вручную"
            ) from None


async def _weekly_steps(
    cfg: BackupConfig, day: date, daily_dir: Path, weekly_dir: Path, main_lock: _Lock, outbox: Path
) -> None:
    assert cfg.age_recipient and cfg.telegram_token and cfg.telegram_chat_id
    stem = f"{cfg.project}-{day.isoformat()}"
    async with _step(cfg, "рабочая папка"):
        await asyncio.to_thread(_prepare_outbox, outbox)
    async with _step(cfg, "ежедневная копия"):
        snapshot = await _daily_locked(cfg, day, daily_dir, weekly_dir)
    async with _step(cfg, "проверка восстановлением"):
        await _verify_locked(cfg, snapshot)

    tar, enc = outbox / f"{stem}.tar", outbox / f"{stem}.tar.age"
    async with _step(cfg, "архив"):
        manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
        await asyncio.to_thread(make_archive, snapshot, tar)
        main_lock.release()  # архив готов: дальше работа только с outbox
    async with _step(cfg, "шифрование"):
        await asyncio.to_thread(encrypt, tar, enc, cfg.age_recipient)
        tar.unlink()  # открытый архив — персональные данные: он не живёт дольше шифрования
    async with _step(cfg, "разбиение"):
        digest = await asyncio.to_thread(_sha256_file, enc)
        archive_size = enc.stat().st_size
        parts = await asyncio.to_thread(split, enc, cfg.part_size)

    for i, part in enumerate(parts, 1):
        async with _step(cfg, f"отправка части {i}/{len(parts)}"):
            caption = f"{cfg.project} · {day.isoformat()} · часть {i}/{len(parts)}"
            await send_document(cfg.telegram_token, cfg.telegram_chat_id, part, caption)

    async with _step(cfg, "итоговое сообщение"):
        counts: dict[str, int] = manifest["counts"]
        files: dict[str, dict[str, Any]] = manifest["files"]
        text = (
            f"✅ Бэкап {cfg.project} за {day:%d.%m.%Y}\n"
            f"База: {sum(counts.values())} строк в {len(counts)} таблицах, "
            f"{human_size((snapshot / 'db.dump').stat().st_size)}\n"
            f"Файлы: {len(files)} шт., {human_size(sum(f['size'] for f in files.values()))}\n"
            f"Архив: {human_size(archive_size)}, частей: {len(parts)}\n"
            f"SHA-256: {digest[:16]}\n"
            "Проверка восстановления пройдена"
        )
        await send_message(cfg.telegram_token, cfg.telegram_chat_id, text)


# ---------- restore ----------


def _dir_is_free(path: Path) -> bool:
    """Папки нет или она пустая настоящая папка."""
    if not os.path.lexists(path):
        return True
    return path.is_dir() and not path.is_symlink() and not any(path.iterdir())


async def _check_database_empty(pg_exec: list[str], env: dict[str, str]) -> None:
    sql = "select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public'"
    lines = await _psql_lines(pg_exec, env, sql)
    try:
        objects = int(lines[0])
    except (IndexError, ValueError):
        raise BackupError("psql: не удалось проверить, пуста ли целевая база") from None
    if objects:
        raise BackupError(
            f"Целевая база не пуста: в схеме public {objects} объектов (таблицы, представления, последовательности…). "
            "Восстановление поверх данных не делается."
        )


def _read_manifest(folder: Path) -> dict[str, Any]:
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        manifest["counts"], manifest["files"], manifest["db_dump_sha256"]  # noqa: B018  # проверка наличия
    except (OSError, ValueError, KeyError, TypeError):
        raise BackupError("manifest.json в архиве не читается или повреждён") from None
    return manifest


def _verify_unpacked(folder: Path) -> dict[str, Any]:
    """Дамп и каждый файл сверяются с manifest.json: sha256, размер, ни лишних, ни пропавших."""
    manifest = _read_manifest(folder)
    try:
        dump_sha = _sha256_file(folder / "db.dump")
    except OSError:
        raise BackupError("В архиве нет db.dump") from None
    if dump_sha != manifest["db_dump_sha256"]:
        raise BackupError("sha256 db.dump не совпадает с manifest.json — архив повреждён")
    expected, actual = manifest["files"], _hash_tree(folder / "files")
    problems = [f"нет файла {p}" for p in sorted(set(expected) - set(actual))]
    problems += [f"лишний файл {p}" for p in sorted(set(actual) - set(expected))]
    problems += [f"не совпадает {p}" for p in sorted(set(expected) & set(actual)) if expected[p] != actual[p]]
    if problems:
        raise BackupError("Файлы в архиве не совпадают с manifest.json:\n" + "\n".join(problems[:20]))
    return manifest


def _copy_files(src: Path, dst: Path, files: dict[str, dict[str, Any]]) -> int:
    """Файлы бэкапа → `dst` (папки 0o755, файлы 0o644), затем sha256 каждого сверяется с манифестом."""
    dst.mkdir(parents=True, exist_ok=True)
    dst.chmod(0o755)
    count = 0
    for dirpath, dirnames, names in os.walk(src, followlinks=False):
        dirnames.sort()
        rel = Path(dirpath).relative_to(src)
        for d in dirnames:
            target = dst / rel / d
            target.mkdir(exist_ok=True)
            target.chmod(0o755)
        for name in sorted(names):
            target = dst / rel / name
            shutil.copyfile(Path(dirpath) / name, target)
            target.chmod(0o644)
            count += 1
    for rel_name, meta in files.items():
        if _sha256_file(dst / rel_name) != meta["sha256"]:
            raise BackupError(f"После копирования {rel_name} не совпал sha256")
    return count


async def restore(
    parts_dir: Path,
    identity_file: Path,
    *,
    target_dsn: str | None = None,
    target_storage: Path | None = None,
    pg_exec: list[str] | tuple[str, ...] = (),
    owner_role: str | None = None,
) -> Path:
    """Части → расшифрованная и сверенная копия в `<parts_dir>/restored/`; при целях — ещё база и файлы.

    Цели проверяются до того, как что-то записано: база без объектов в `public`, папка пуста или её нет.
    Ничего в целях не удаляется и не перезаписывается. Папка `restored/` содержит данные в открытом виде.
    `owner_role`: роль, которой будут принадлежать объекты (`pg_restore --role`, нужна, если база
    восстанавливается суперпользователем, а приложение ходит под другой ролью); только вместе с `target_dsn`.
    Без `owner_role` права (GRANT) не восстанавливаются (`--no-acl`): объекты принадлежат восстанавливающей роли,
    а ролей с сервера на другой машине может не быть.
    """
    if owner_role is not None and not _ROLE_RE.fullmatch(owner_role):
        raise BackupError("owner_role: допустимы латиница, цифры, _ и $ (не с цифры), до 63 знаков")
    if owner_role is not None and not target_dsn:
        raise BackupError("owner_role имеет смысл только с target_dsn (база-цель): без неё он ни на что не влияет")
    parts_dir, pg_exec = Path(parts_dir), list(pg_exec)
    restored = parts_dir / "restored"
    if not _dir_is_free(restored):
        raise BackupError("Папка restored/ рядом с частями не пуста: уберите её или уберите части в другую папку")
    env = pg_env(target_dsn) if target_dsn else None
    if env is not None and not env.get("PGDATABASE"):
        raise BackupError("В target_dsn не указана база")
    if env is not None:
        await _check_database_empty(pg_exec, env)
        if owner_role is not None:
            await _check_role_exists(pg_exec, env, owner_role)
    if target_storage is not None and not _dir_is_free(Path(target_storage)):
        raise BackupError("Целевая папка файлов не пуста: восстановление поверх файлов не делается")

    created = not os.path.lexists(restored)
    work = Path(tempfile.mkdtemp(prefix=".restore-", dir=parts_dir))
    try:
        joined, tar = work / "joined.age", work / "archive.tar"
        await asyncio.to_thread(join, parts_dir, joined)
        await asyncio.to_thread(_load_identities, identity_file)  # свои сообщения о файле ключа не маскируются
        try:
            await asyncio.to_thread(decrypt, joined, tar, identity_file)
        except BackupError:
            digest = await asyncio.to_thread(_sha256_file, joined)
            raise BackupError(
                "Расшифровать не удалось: либо ключ не подходит, либо части повреждены или от разных запусков. "
                f"SHA-256 склеенного файла (первые 16 знаков): {digest[:16]} — он должен совпасть со строкой "
                "«SHA-256» в итоговом сообщении в Telegram."
            ) from None
        joined.unlink()
        _mkdir_private(restored)
        try:
            await asyncio.to_thread(_safe_extract, tar, restored)
            tar.unlink()
            manifest = await asyncio.to_thread(_verify_unpacked, restored)
        except BaseException:
            _clear_restored(restored, remove=created)
            raise
    finally:
        _rmtree(work)

    if env is not None:
        await _restore_database(restored, env, pg_exec, manifest["counts"], owner_role)
    if target_storage is not None:
        try:
            await asyncio.to_thread(_copy_files, restored / "files", Path(target_storage), manifest["files"])
        except (OSError, BackupError) as e:
            reason = (e.strerror or type(e).__name__) if isinstance(e, OSError) else str(e)
            done = "База уже восстановлена в цель. " if env is not None else ""
            raise BackupError(
                f"{done}Файлы в целевую папку скопированы не полностью ({reason}); "
                "часть уже записана, ничего не удалено — разберите вручную."
            ) from None
    return restored


def _clear_restored(restored: Path, *, remove: bool) -> None:
    """Неудачная распаковка не оставляет открытых данных: убирается то, что записали мы."""
    with suppress(OSError):
        for child in list(restored.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
        if remove:
            restored.rmdir()


async def _check_role_exists(pg_exec: list[str], env: dict[str, str], role: str) -> None:
    lines = await _psql_lines(
        pg_exec, env, f"select 1 from pg_roles where rolname = '{role}'"
    )  # имя проверено по _ROLE_RE
    if not lines:
        raise BackupError(f"В целевом кластере нет роли {role} (owner_role)")


async def _restore_database(
    restored: Path, env: dict[str, str], pg_exec: list[str], expected: dict[str, int], owner_role: str | None
) -> None:
    written = "В целевую базу уже записаны данные (возможно, частично): пересоздайте её пустой и повторите. "
    try:
        await run_pg(
            pg_exec,
            [
                "pg_restore",
                "--no-owner",
                "--exit-on-error",
                # без owner_role — восстановление на другую машину: всё принадлежит восстанавливающей роли, а GRANT
                # ролям, которых там нет, оборвал бы pg_restore; с owner_role (свой сервер) права сохраняются
                *([f"--role={owner_role}"] if owner_role else ["--no-acl"]),
                "-d",
                env["PGDATABASE"],
            ],
            env=env,
            stdin=restored / "db.dump",
        )
        counts = await _count_via_psql(pg_exec, env)
    except BackupError as e:
        raise BackupError(f"{written}\n{e}") from None
    expected = {str(k): int(v) for k, v in expected.items()}
    if counts != expected:
        diff = [
            f"{t}: в манифесте {expected.get(t, 'нет')}, в базе {counts.get(t, 'нет')}"
            for t in sorted(set(expected) | set(counts))
            if expected.get(t) != counts.get(t)
        ]
        raise BackupError(f"{written}Число строк не совпало с манифестом:\n" + "\n".join(diff))
