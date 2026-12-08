"""Роут выдачи закрытых файлов по временной ссылке (нужен extra `fastapi`).

Файл отдаёт nginx через `X-Accel-Redirect`; приложение только проверяет подпись.
"""

from __future__ import annotations

import asyncio
import mimetypes
import time
from collections.abc import Callable
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.convertors import PathConvertor, register_url_convertor

from duckbase.errors import StorageError
from duckbase.signing import has_control_chars, verify
from duckbase.storage import Storage, _check_path


class _AnyPathConvertor(PathConvertor):
    """Как `path`, но принимает и переводы строк: без этого путь с `%0A` дал бы 404 вместо единого 403."""

    regex = r"[\s\S]*"


register_url_convertor("duckbase_path", _AnyPathConvertor())

_FORBIDDEN = {"error": "Forbidden"}


def _forbidden() -> JSONResponse:
    """Один и тот же ответ на любой отказ: по нему не понять, что именно не сошлось."""
    return JSONResponse(_FORBIDDEN, status_code=403, headers={"Cache-Control": "private, no-store"})


def _check_access(storage: Storage, bucket: str, path: str, expires_at: int, download: str | None, token: str) -> bool:
    """Шаги 2–3: путь и закрытый бакет, затем подпись и срок. Блокирующая часть — вызывать из потока."""
    try:
        _check_path(path)
        if storage.is_public(bucket):
            return False
    except StorageError:
        return False
    key = storage.signing_key
    return bool(key) and verify(key, bucket, path, expires_at, download, token, now=int(time.time()))


def storage_router(
    get_storage: Callable[[], Storage],
    *,
    internal_prefix: str = "/_duckbase_private",
    serve_directly: bool = False,
) -> APIRouter:
    """`GET` (и `HEAD`) `/storage/v1/object/sign/{bucket}/{path}`: проверяет подпись и отдаёт файл закрытого бакета.

    `serve_directly=True` отдаёт байты сам — только для локальной разработки без nginx.
    """
    router = APIRouter()
    prefix = internal_prefix.rstrip("/")

    # HEAD — как GET без тела: проверки ссылок и мониторинг шлют HEAD, а 405 выглядел бы как поломка
    # В схему OpenAPI маршрут не входит: два метода на одной функции дали бы «Duplicate Operation ID» в приложении
    @router.api_route(
        "/storage/v1/object/sign/{bucket}/{path:duckbase_path}", methods=["GET", "HEAD"], include_in_schema=False
    )
    async def serve_private(bucket: str, path: str, request: Request) -> Response:
        # 1. параметры на месте и разборчивы
        token = request.query_params.get("token")
        raw_expires = request.query_params.get("expires")
        if (
            not token
            or not raw_expires
            or not (raw_expires.isascii() and raw_expires.isdigit() and len(raw_expires) <= 12)
        ):
            return _forbidden()
        download = request.query_params.get("download") or None
        if has_control_chars(path) or (download and has_control_chars(download)):
            return _forbidden()
        storage = get_storage()
        # 2–3. бакет закрытый, путь допустим, подпись верна и не просрочена
        allowed = await asyncio.to_thread(_check_access, storage, bucket, path, int(raw_expires), download, token)
        if not allowed:
            return _forbidden()
        # 4. только теперь смотрим на диск
        try:
            file_path = await asyncio.to_thread(storage.from_(bucket).regular_file, path)
        except StorageError:
            return JSONResponse({"error": "Not found"}, status_code=404, headers={"Cache-Control": "private, no-store"})

        headers = {"Cache-Control": "private, no-store"}
        if download:
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(download, safe='')}"
        media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if serve_directly:
            return FileResponse(file_path, media_type=media_type, headers=headers)
        headers["X-Accel-Redirect"] = f"{prefix}/{bucket}/{quote(path)}"
        return Response(content=b"", media_type=media_type, headers=headers)

    return router
