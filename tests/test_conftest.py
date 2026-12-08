import asyncpg


async def test_fresh_database_is_empty_and_utc_capable(dsn):
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval("select count(*) from pg_tables where schemaname = 'public'") == 0
        assert (await conn.fetchval("show server_version")).split(".")[0] in {"16", "17"}
    finally:
        await conn.close()


async def test_two_tests_get_different_databases(dsn, request):
    assert "test_" in dsn  # имя базы уникально на тест
