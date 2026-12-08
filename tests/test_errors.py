import asyncpg
import pytest

from duckbase import APIError, StorageError
from duckbase.errors import from_postgres


def test_api_error_exposes_postgrest_fields():
    e = APIError({"code": "23505", "message": "duplicate", "details": "Key (id)=(1)", "hint": None})
    assert (e.code, e.message, e.details, e.hint) == ("23505", "duplicate", "Key (id)=(1)", None)
    assert "duplicate" in str(e)


def test_storage_error_has_message_and_status():
    e = StorageError("not found", 404)
    assert (e.message, e.status) == ("not found", 404)


async def test_from_postgres_keeps_sqlstate(dsn):
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("create table t (id int primary key); insert into t values (1)")
        with pytest.raises(asyncpg.PostgresError) as info:
            await conn.execute("insert into t values (1)")
    finally:
        await conn.close()
    err = from_postgres(info.value)
    assert err.code == "23505"
    assert "duplicate" in err.message
    assert err.details is not None
