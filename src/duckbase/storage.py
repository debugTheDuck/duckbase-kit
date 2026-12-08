"""Файлы на диске: `<root>/public/<бакет>/…` и `<root>/private/<бакет>/…`.

Публичность бакета — свойство папки, а не настройки. Запись атомарная (временный файл + os.replace),
выход за пределы бакета отклоняется.
"""

from __future__ import annotations

import asyncio
import builtins
import mimetypes
import os
import re
import secrets
import shutil
import stat
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

from duckbase.errors import StorageError
from duckbase.signing import has_control_chars, sign

BUCKET_RE = r"^[a-z0-9][a-z0-9-]{1,62}$"
_TRUE = ("true", True)


@dataclass(frozen=True)
class BucketInfo:
    name: str
    public: bool


_SUPPORTED_LIST_OPTIONS = ("limit", "offset")
_SUPPORTED_SIGN_OPTIONS = ("download",)


def _check_path(path: str) -> None:
    """Лексическая проверка пути (без обращения к диску): пустой, `/` в начале, `..`, `.`, `\\`, управляющие символы — 400."""
    if (
        not path
        or has_control_chars(path)
        or path.startswith("/")
        or "\\" in path
        or any(seg in ("", ".", "..") for seg in path.split("/"))
    ):
        raise StorageError(f"Недопустимый путь: {path!r}", 400)


class Storage:
    def __init__(self, root: Path, public_url: str | None = None, signing_key: str | None = None):
        self.root = Path(root)
        self.public_url = public_url.rstrip("/") if public_url else None
        self.signing_key = signing_key

    def from_(self, bucket: str) -> Bucket:
        return Bucket(self, bucket)

    def create_bucket(self, name: str, *, public: bool) -> None:
        """Создаёт папку бакета. Повтор с тем же видом — без ошибки; с другим — 409; в обеих папках — 500."""
        if not re.fullmatch(BUCKET_RE, name):
            raise StorageError(f"Недопустимое имя бакета: {name!r}", 400)
        public_dir, private_dir = self._dirs(name)
        if public_dir.exists() and private_dir.exists():
            raise StorageError(f"Бакет {name} лежит и в public/, и в private/", 500)
        mine, other = (public_dir, private_dir) if public else (private_dir, public_dir)
        if other.exists():
            raise StorageError(f"Бакет {name} уже есть с другой публичностью", 409)
        _make_dirs(mine, self.root)

    def list_buckets(self) -> list[BucketInfo]:
        found: dict[str, bool] = {}
        for kind, public in (("public", True), ("private", False)):
            base = self.root / kind
            if not base.is_dir():
                continue
            for p in base.iterdir():
                if p.is_symlink() or not p.is_dir() or not re.fullmatch(BUCKET_RE, p.name):
                    continue
                if p.name in found:
                    raise StorageError(f"Бакет {p.name} лежит и в public/, и в private/", 500)
                found[p.name] = public
        return [BucketInfo(n, found[n]) for n in sorted(found)]

    def bucket_dir(self, name: str) -> Path:
        """Папка существующего бакета. Нет бакета — 404 (сам не создаётся); в обеих папках или ссылка — 500."""
        if not re.fullmatch(BUCKET_RE, name):
            raise StorageError("Bucket not found", 404)
        public_dir, private_dir = self._dirs(name)
        pub, priv = public_dir.is_dir(), private_dir.is_dir()
        if pub and priv:
            raise StorageError(f"Бакет {name} лежит и в public/, и в private/", 500)
        if not pub and not priv:
            raise StorageError("Bucket not found", 404)
        folder = public_dir if pub else private_dir
        if folder.is_symlink():
            raise StorageError(f"Папка бакета {name} — символическая ссылка", 500)
        return folder

    def is_public(self, name: str) -> bool:
        return self.bucket_dir(name).parent.name == "public"

    def _dirs(self, name: str) -> tuple[Path, Path]:
        return self.root / "public" / name, self.root / "private" / name


class Bucket:
    """Методы асинхронные; всё обращение к диску (в том числе проверка путей) идёт в потоке."""

    def __init__(self, storage: Storage, name: str):
        self._storage = storage
        self.name = name

    def _resolve(self, path: str, *, allow_empty: bool = False) -> tuple[Path, Path]:
        """(папка бакета, целевой путь); ссылки наружу бакета — 400. Вызывать только из потока."""
        if not (path == "" and allow_empty):
            _check_path(path)
        base = self._storage.bucket_dir(self.name)
        if path == "" and allow_empty:
            return base, base
        target = base / path
        if not target.resolve().is_relative_to(base.resolve()):
            raise StorageError(f"Путь выходит за пределы бакета: {path!r}", 400)
        return base, target

    async def upload(self, path: str, file: bytes | Path | BinaryIO, file_options: dict | None = None) -> dict:
        opts = file_options or {}
        upsert = opts.get("upsert") in _TRUE or opts.get("x-upsert") in _TRUE
        return await asyncio.to_thread(self._upload, path, file, upsert)

    def _upload(self, path: str, file: bytes | Path | BinaryIO, upsert: bool) -> dict:
        base, target = self._resolve(path)
        _write(base, target, file, upsert)
        return {"Key": f"{self.name}/{path}"}

    async def download(self, path: str) -> bytes:
        return await asyncio.to_thread(self._download, path)

    def _download(self, path: str) -> bytes:
        _, target = self._resolve(path)
        try:
            return target.read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise StorageError("Object not found", 404) from None

    async def remove(self, paths: list[str]) -> list[dict]:
        return await asyncio.to_thread(self._remove, paths)

    def _remove(self, paths: list[str]) -> list[dict]:
        targets = [(p, self._resolve(p)[1]) for p in paths]  # сначала проверяем всё, потом удаляем
        for name, target in targets:
            if target.is_dir():
                raise StorageError(f"Это папка, а не файл: {name!r}", 400)
        removed = []
        for name, target in targets:
            try:
                target.unlink()
            except (FileNotFoundError, NotADirectoryError):
                continue
            removed.append({"name": name})
        return removed

    async def list(self, path: str = "", options: dict | None = None) -> builtins.list[dict]:
        opts = options or {}
        for key in opts:
            if key not in _SUPPORTED_LIST_OPTIONS:
                raise NotImplementedError(f"list option {key}")
        limit, offset = int(opts.get("limit", 100)), int(opts.get("offset", 0))
        return await asyncio.to_thread(self._list, path, limit, offset)

    def _list(self, path: str, limit: int, offset: int) -> builtins.list[dict]:
        _, folder = self._resolve(path, allow_empty=True)
        prefix = f"{path}/" if path else ""
        return _list(folder, f"{self.name}/{prefix}", limit, offset)

    async def move(self, from_path: str, to_path: str) -> dict:
        return await asyncio.to_thread(self._move, from_path, to_path)

    def _move(self, from_path: str, to_path: str) -> dict:
        base, src = self._resolve(from_path)
        _, dst = self._resolve(to_path)
        _move(base, src, dst)
        return {"message": "Successfully moved"}

    async def get_public_url(self, path: str) -> str:
        _check_path(path)
        if not await asyncio.to_thread(self._storage.is_public, self.name):
            raise StorageError("Бакет закрытый: публичной ссылки нет", 400)
        if not self._storage.public_url:
            raise StorageError("public_url не настроен", 500)
        return f"{self._storage.public_url}/storage/v1/object/public/{self.name}/{quote(path)}"

    def regular_file(self, path: str) -> Path:
        """Путь к обычному файлу внутри бакета. Нет файла, папка или ссылка — 404. Вызывать только из потока."""
        _, target = self._resolve(path)
        try:
            mode = target.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            raise StorageError("Object not found", 404) from None
        if not stat.S_ISREG(mode):
            raise StorageError("Object not found", 404)
        return target

    async def create_signed_url(self, path: str, expires_in: int, options: dict | None = None) -> dict:
        opts = options or {}
        for key in opts:
            if key not in _SUPPORTED_SIGN_OPTIONS:
                raise NotImplementedError(f"create_signed_url option {key}")
        if not self._storage.signing_key or not self._storage.public_url:
            raise RuntimeError("Для create_signed_url нужны signing_key и public_url")
        if isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in <= 0:
            raise StorageError("expires_in должен быть положительным целым числом секунд", 400)
        download = opts.get("download")
        if download is True:
            download = path.rsplit("/", 1)[-1]
        elif download is False or download is None:
            download = None
        elif not isinstance(download, str):
            raise StorageError("download должен быть строкой, True, False или None", 400)
        if download and has_control_chars(download):
            raise StorageError("Имя для скачивания содержит управляющие символы", 400)
        await asyncio.to_thread(self._check_signable, path)
        expires_at = int(time.time()) + expires_in
        token = sign(self._storage.signing_key, self.name, path, expires_at, download)
        url = f"{self._storage.public_url}/storage/v1/object/sign/{self.name}/{quote(path)}?token={token}&expires={expires_at}"
        if download:
            url += f"&download={quote(download, safe='')}"
        return {"signedURL": url, "signedUrl": url}

    def _check_signable(self, path: str) -> None:
        _check_path(path)
        if self._storage.is_public(self.name):
            raise StorageError("Бакет публичный: временные ссылки для него не выдаются", 400)
        self.regular_file(path)


# --- блокирующая часть (вызывается из потока) ---


def _make_dirs(folder: Path, stop: Path) -> None:
    """Создаёт папки с правами 0o755 (umask не мешает). Файл на пути — 400."""
    missing = []
    cur = folder
    try:
        while not cur.exists() and cur != stop.parent:
            missing.append(cur)
            cur = cur.parent
        for d in reversed(missing):
            d.mkdir(exist_ok=True)
            d.chmod(0o755)
    except (NotADirectoryError, FileExistsError):
        raise StorageError("Часть пути — файл, а не папка", 400) from None


def _write(base: Path, target: Path, file: bytes | Path | BinaryIO, upsert: bool) -> None:
    _make_dirs(target.parent, base)
    if not target.parent.is_dir():
        raise StorageError("Часть пути — файл, а не папка", 400)
    tmp = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "wb") as out:
            if isinstance(file, bytes | bytearray | memoryview):
                out.write(file)
            elif isinstance(file, Path):
                with open(file, "rb") as src:
                    shutil.copyfileobj(src, out)
            else:
                shutil.copyfileobj(file, out)
        tmp.chmod(0o644)
        if upsert:
            try:
                os.replace(tmp, target)
            except IsADirectoryError:
                raise StorageError("На этом месте папка, а не файл", 400) from None
        else:
            try:
                os.link(tmp, target)  # атомарно: не перезапишет, если файл появился
            except FileExistsError:
                raise StorageError("The resource already exists", 409) from None
    except NotADirectoryError:
        raise StorageError("Часть пути — файл, а не папка", 400) from None
    finally:
        tmp.unlink(missing_ok=True)


def _list(folder: Path, key_prefix: str, limit: int, offset: int) -> builtins.list[dict]:
    if not folder.is_dir():
        return []
    items = []
    for entry in folder.iterdir():
        if entry.name.startswith(".") and entry.name.endswith(".tmp"):
            continue
        try:
            st = entry.lstat()
        except FileNotFoundError:
            continue  # исчез во время обхода
        if stat.S_ISLNK(st.st_mode):
            continue  # ссылки код не создаёт; наружу не показываем
        updated = datetime.fromtimestamp(st.st_mtime, UTC).isoformat()
        if stat.S_ISDIR(st.st_mode):
            items.append({"name": entry.name, "id": None, "metadata": None, "updated_at": updated})
        elif stat.S_ISREG(st.st_mode):
            mime = mimetypes.guess_type(entry.name)[0] or "application/octet-stream"
            meta = {"size": st.st_size, "mimetype": mime}
            items.append({"name": entry.name, "id": key_prefix + entry.name, "metadata": meta, "updated_at": updated})
    items.sort(key=lambda i: i["name"])
    return items[offset : offset + limit]


def _move(base: Path, src: Path, dst: Path) -> None:
    try:
        st = src.lstat()
    except (FileNotFoundError, NotADirectoryError):
        raise StorageError("Object not found", 404) from None
    if not stat.S_ISREG(st.st_mode):
        raise StorageError("Object not found", 404)
    _make_dirs(dst.parent, base)
    try:
        os.link(src, dst)  # атомарно: не перезапишет файл, появившийся между проверкой и переносом
    except FileExistsError:
        raise StorageError("The resource already exists", 409) from None
    except NotADirectoryError:
        raise StorageError("Часть пути — файл, а не папка", 400) from None
    os.unlink(src)
