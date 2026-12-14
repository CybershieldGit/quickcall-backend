from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy import create_engine, event, exc
from app.config import settings
import time

Base = declarative_base()

is_sqlite = "sqlite" in settings.DATABASE_URL.lower()

# A stuck connection attempt used to hold a caller in silence for over a minute before failing
DB_CONNECT_TIMEOUT_S = 6
# pool_pre_ping tested the connection on every checkout: one extra round trip to the remote database per request.
# Connections used within this window are assumed alive; older ones are still tested before use.
PING_IF_IDLE_S = 30.0


def _ping_only_when_idle(engine):
    @event.listens_for(engine, "checkin")
    def _checkin(dbapi_conn, record):
        record.info["last_used"] = time.monotonic()

    @event.listens_for(engine, "checkout")
    def _checkout(dbapi_conn, record, proxy):
        last = record.info.get("last_used")
        if last is None or time.monotonic() - last < PING_IF_IDLE_S:
            return
        try:
            alive = engine.dialect.do_ping(dbapi_conn)
        except Exception:
            alive = False
        if not alive:
            record.info.pop("last_used", None)
            raise exc.DisconnectionError("stale pooled connection")  # the pool reconnects and retries


# Async engine for FastAPI
async_engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    future=True,
    **({} if is_sqlite else {"pool_size": 10, "max_overflow": 10, "pool_recycle": 1800,
                             "connect_args": {"timeout": DB_CONNECT_TIMEOUT_S}})
)

AsyncSessionLocal = sessionmaker(
    async_engine,
    class_=AsyncSession,
    expire_on_commit=False
)

is_sync_sqlite = "sqlite" in settings.SYNC_DATABASE_URL.lower()

# Sync engine for scripts and migrations
sync_engine = create_engine(
    settings.SYNC_DATABASE_URL,
    echo=False,
    **({} if is_sync_sqlite else {"pool_size": 20, "max_overflow": 0, "pool_recycle": 1800,
                                  "connect_args": {"connect_timeout": DB_CONNECT_TIMEOUT_S}})
)

_ping_only_when_idle(async_engine.sync_engine)
_ping_only_when_idle(sync_engine)

# For SELECT-only work. Shares sync_engine's pool, but autocommit skips the BEGIN and ROLLBACK round trips, so a
# one-query lookup costs one trip to the database instead of three. Never use it for multi-statement writes.
read_engine = sync_engine if is_sync_sqlite else sync_engine.execution_options(isolation_level="AUTOCOMMIT")

# Same idea for a read-only AsyncSession: `await db.connection(execution_options=READ_ONLY_OPTIONS)` before querying
READ_ONLY_OPTIONS = {} if is_sqlite else {"isolation_level": "AUTOCOMMIT"}


async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

