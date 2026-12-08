"""Подпись временных ссылок: HMAC-SHA256 от бакета, пути, срока и имени для скачивания."""

from __future__ import annotations

import hashlib
import hmac
import time


def has_control_chars(value: str) -> bool:
    """Управляющий символ (< 0x20 или 0x7f): в сообщении подписи `\\n` разделяет поля, поэтому ему там не место."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def sign(key: str, bucket: str, path: str, expires_at: int, download: str | None) -> str:
    """Hex-подпись. Пустое имя и `None` равнозначны. Управляющий символ в бакете, пути или имени — `ValueError`."""
    if has_control_chars(bucket) or has_control_chars(path) or has_control_chars(download or ""):
        raise ValueError("Управляющие символы в подписываемых полях недопустимы")
    message = f"{bucket}\n{path}\n{expires_at}\n{download or ''}"
    return hmac.new(key.encode(), message.encode(), hashlib.sha256).hexdigest()


def verify(
    key: str,
    bucket: str,
    path: str,
    expires_at: int,
    download: str | None,
    token: str,
    *,
    now: int | None = None,
) -> bool:
    """Подпись верна и срок не вышел. Кривой токен (длина, не hex, не ASCII) — `False`, без исключений."""
    if has_control_chars(bucket) or has_control_chars(path) or has_control_chars(download or ""):
        return False
    if not isinstance(token, str) or len(token) != 64 or not token.isascii():
        return False
    try:
        int(token, 16)
    except ValueError:
        return False
    if (time.time() if now is None else now) > expires_at:
        return False
    expected = sign(key, bucket, path, expires_at, download)
    return hmac.compare_digest(expected.encode(), token.lower().encode())
