"""Клиент: создание, переменные окружения, громкие отказы."""

from pathlib import Path

import pytest

import duckbase
from duckbase import Client, Storage, create_client, from_env


def test_public_exports():
    assert {"APIError", "StorageError", "Client", "create_client", "from_env"} <= set(duckbase.__all__)


async def test_create_client_keeps_storage_settings_and_session_settings(dsn, tmp_path):
    db = await create_client(dsn, storage_dir=str(tmp_path), public_url="https://x.test", signing_key="k" * 32)
    try:
        assert isinstance(db, Client)
        assert db.storage_dir == Path(tmp_path) and db.public_url == "https://x.test" and db.signing_key == "k" * 32
        assert await db.sql.fetchval("show application_name") == "duckbase"
        assert isinstance(db.storage, Storage)
        assert db.storage is db.storage
    finally:
        await db.close()


async def test_storage_without_storage_dir_is_loud(dsn):
    db = await create_client(dsn)
    try:
        with pytest.raises(RuntimeError, match="storage_dir"):
            _ = db.storage
    finally:
        await db.close()


async def test_unsupported_methods_are_not_implemented(dsn):
    db = await create_client(dsn)
    try:
        with pytest.raises(NotImplementedError, match="rpc"):
            db.rpc("f", {})
        with pytest.raises(NotImplementedError, match="contains"):
            db.table("t").select("*").contains("tags", ["a"])
        with pytest.raises(NotImplementedError, match="text_search"):
            db.table("t").select("*").text_search("name", "x")
        with pytest.raises(AttributeError):
            _ = db._nope
    finally:
        await db.close()


async def test_from_env_reads_prefixed_variables(dsn, monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DSN", dsn)
    monkeypatch.setenv("APP_STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("APP_PUBLIC_URL", "https://app.test")
    monkeypatch.setenv("APP_SIGNING_KEY", "")  # пустая = не задана
    monkeypatch.setenv("APP_POOL_MAX", "2")
    db = await from_env("APP_")
    try:
        assert db.storage_dir == Path(tmp_path) and db.public_url == "https://app.test" and db.signing_key is None
        assert db._pool.get_max_size() == 2
        assert await db.sql.fetchval("select 1") == 1
    finally:
        await db.close()


async def test_from_env_without_dsn_is_loud(monkeypatch):
    monkeypatch.delenv("DUCKBASE_DSN", raising=False)
    with pytest.raises(RuntimeError, match="DUCKBASE_DSN"):
        await from_env()
