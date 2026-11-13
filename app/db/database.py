"""One engine per service process; short-lived sessions per operation."""

import asyncio
import time

from sqlalchemy import select, text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from app.observability.telemetry import instrument_engine

from app.db.tables import EnvironmentRow, OrderRow, PaymentRow, ProductRow


class Database:
    def __init__(self, url: str, *, telemetry=None, pool_size: int = 5,
                 max_overflow: int = 5, pool_timeout: float = 5):
        # SQLite is a disposable test backend; avoid retaining file handles on Windows.
        options = {"poolclass": NullPool} if url.startswith("sqlite") else {
            "pool_size": pool_size, "max_overflow": max_overflow, "pool_timeout": pool_timeout}
        self.engine = create_async_engine(url, pool_pre_ping=True, **options)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.telemetry = telemetry
        if telemetry:
            instrument_engine(self.engine, telemetry)
            telemetry.pool_in_use.labels(telemetry.service).set_function(
                lambda: getattr(self.engine.pool, "checkedout", lambda: 0)())

    async def hold_for_lab(self, seconds: float):
        """Actually check out a connection, then release it after a bounded delay."""
        started = time.perf_counter()
        try:
            connection = await self.engine.connect()
        except PoolTimeout:
            if self.telemetry:
                self.telemetry.pool_acquire.labels(self.telemetry.service, "timeout").observe(time.perf_counter() - started)
            raise
        if self.telemetry:
            self.telemetry.pool_acquire.labels(self.telemetry.service, "acquired").observe(time.perf_counter() - started)
        try:
            await connection.execute(text("SELECT 1"))
            await asyncio.sleep(seconds)
        finally:
            await connection.close()

    async def ready(self, service: str):
        async with self.sessions() as session:
            revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
            if revision != "0002_week03":
                raise RuntimeError("Run Alembic migrations before starting services")
            await session.execute(select(EnvironmentRow).limit(1))
            if service == "order":
                await session.execute(select(ProductRow).limit(1))
                await session.execute(select(OrderRow).limit(1))
            else:
                await session.execute(select(PaymentRow).limit(1))

    async def close(self):
        await self.engine.dispose()
