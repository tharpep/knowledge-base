import pytest

from core import migrations
from tests.conftest import FakeConn


@pytest.fixture
def conn(monkeypatch, tmp_path):
    (tmp_path / "001_pending.sql").write_text("BOOM;")
    monkeypatch.setattr(migrations, "_MIGRATIONS_DIR", tmp_path)
    fake = FakeConn()

    async def connect(_dsn):
        return fake

    async def close():
        fake.calls.append(("close", "", ()))

    fake.close = close
    monkeypatch.setattr(migrations.asyncpg, "connect", connect)
    return fake


async def test_lock_is_taken_before_applied_check_and_released_after(conn):
    """The advisory lock is taken before schema_migrations is read, and released before the connection closes."""
    await migrations.run_migrations("dsn")

    sql = [s for _, s, _ in conn.calls]
    lock = sql.index("SELECT pg_advisory_lock($1)")
    bootstrap = sql.index(migrations._BOOTSTRAP_SQL)
    read = sql.index("SELECT version FROM schema_migrations")
    unlock = sql.index("SELECT pg_advisory_unlock($1)")
    assert lock < bootstrap < read < unlock
    assert conn.calls[-1][0] == "close"
    assert conn.calls[lock][2] == (migrations._MIGRATION_LOCK_KEY,)
    assert conn.calls[unlock][2] == (migrations._MIGRATION_LOCK_KEY,)


async def test_lock_is_released_when_a_migration_raises(conn):
    """A failing migration still releases the advisory lock and closes the connection."""
    original = conn.execute

    async def failing(sql, *args):
        if sql == "BOOM;":
            msg = "boom"
            raise RuntimeError(msg)
        return await original(sql, *args)

    conn.execute = failing

    with pytest.raises(RuntimeError, match="boom"):
        await migrations.run_migrations("dsn")

    sql = [s for _, s, _ in conn.calls]
    assert "SELECT pg_advisory_unlock($1)" in sql
    assert conn.calls[-1][0] == "close"
