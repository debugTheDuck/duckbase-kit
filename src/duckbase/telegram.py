"""Отправка в Telegram Bot API: документы и сообщения.

Токен бота лежит в пути URL, поэтому он не должен попасть ни в текст ошибок, ни в логи httpx
(он пишет полный URL на уровне INFO). Тайм-ауты заданы всегда: загрузка файла может зависнуть без ответа.
`httpx` подключается лениво (extra `backup`).
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from duckbase.errors import BackupError

__all__ = ["send_document", "send_message"]

_API = "https://api.telegram.org"
_ATTEMPTS = 3
_NETWORK_WAITS = (2, 5)  # пауза перед 2-й и 3-й попыткой после тайм-аута или обрыва
_MAX_RETRY_AFTER = 60
_CONNECT_TIMEOUT = 10
_DOCUMENT_TIMEOUT = 120  # чтение и запись для документов
_MESSAGE_TIMEOUT = 30

_log = logging.getLogger(__name__)
_BOT_PATH = re.compile(r"/bot[^/\s\"']+/")


class _RedactBotToken(logging.Filter):
    """Заменяет `/bot<токен>/` на `/bot***/` в записях логгера httpx."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "/bot" in message:
            record.msg, record.args = _BOT_PATH.sub("/bot***/", message), ()
        return True


def _install_log_filter() -> None:
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _RedactBotToken) for f in logger.filters):
        logger.addFilter(_RedactBotToken())


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _make_client(timeout: Any):
    """Единственное место создания HTTP-клиента (тесты подменяют его транспортом)."""
    import httpx

    return httpx.AsyncClient(timeout=timeout)


def _timeout(seconds: int) -> Any:
    import httpx

    return httpx.Timeout(connect=_CONNECT_TIMEOUT, read=seconds, write=seconds, pool=_CONNECT_TIMEOUT)


async def _call(token: str, method: str, *, data: dict[str, str], file: Path | None, seconds: int) -> None:
    """Один вызов метода Bot API с повторами. Ошибки — без токена и без URL."""
    try:
        import httpx
    except ImportError:
        raise BackupError('Для отправки в Telegram нужен пакет httpx: pip install "duckbase[backup]"') from None
    _install_log_filter()
    url = f"{_API}/bot{token}/{method}"
    timeout = _timeout(seconds)
    problem = "нет ответа"
    for attempt in range(1, _ATTEMPTS + 1):
        wait: float = 0
        fatal: str | None = (
            None  # ошибка без повторов: поднимается после выхода из except (иначе в __context__ остаётся URL с токеном)
        )
        try:
            async with _make_client(timeout) as client:
                if file is None:
                    response = await client.post(url, data=data)
                else:
                    with file.open("rb") as fh:  # на каждую попытку файл открывается заново
                        response = await client.post(url, data=data, files={"document": (file.name, fh)})
        except OSError as e:
            fatal = f"Telegram {method}: не удалось прочитать файл: {e.strerror}"
        except httpx.InvalidURL:
            fatal = f"Telegram {method}: недопустимый токен бота"
        except httpx.HTTPError as e:
            problem = f"сбой сети ({type(e).__name__})"
            wait = _NETWORK_WAITS[min(attempt - 1, len(_NETWORK_WAITS) - 1)]
        else:
            answer = _answer(response)
            if answer.get("ok") is True:
                return
            description = str(answer.get("description") or response.reason_phrase or "")
            problem = f"HTTP {response.status_code}: {description.replace(token, '***')}"
            if response.status_code != 429:
                raise BackupError(f"Telegram {method}: {problem}")
            params = answer.get("parameters")
            retry_after = params.get("retry_after") if isinstance(params, dict) else None
            wait = min(retry_after if isinstance(retry_after, int | float) else 5, _MAX_RETRY_AFTER)
        if fatal:
            raise BackupError(fatal)
        if attempt < _ATTEMPTS:
            _log.warning("Telegram %s: %s; повтор через %s с", method, problem, wait)
            await _sleep(wait)
    raise BackupError(f"Telegram {method}: {problem}; попыток: {_ATTEMPTS}")


def _answer(response: Any) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def send_document(token: str, chat_id: str, path: Path, caption: str) -> None:
    """Отправляет файл как документ. Ответ не `ok` — `BackupError` с описанием из ответа."""
    await _call(
        token, "sendDocument", data={"chat_id": chat_id, "caption": caption}, file=path, seconds=_DOCUMENT_TIMEOUT
    )


async def send_message(token: str, chat_id: str, text: str) -> None:
    await _call(token, "sendMessage", data={"chat_id": chat_id, "text": text}, file=None, seconds=_MESSAGE_TIMEOUT)
