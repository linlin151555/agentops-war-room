"""Persistence, concurrent payment deduplication, migrations and lab boundaries."""

import asyncio

import httpx
from sqlalchemy import func, select, update

from app.db.tables import OrderRow, PaymentRow, ProductRow
from app.order import create_app as order_app
from app.payment import create_app as payment_app
from app.scripts.reset_lab import reset
from app.settings import Settings
from app.tests.support import DatabaseTestCase, successful_payment


class PersistenceTests(DatabaseTestCase):
    async def test_server_price_and_snapshot_survive_new_application(self):
        app = order_app(database_url=self.url, transport=httpx.MockTransport(successful_payment))
        async with self.client(app) as client:
            response = await client.post("/orders", json={"product_id": "book", "quantity": 2})
            self.assertEqual(response.status_code, 201)
            order = response.json()
            self.assertEqual(order["amount_cents"], 11800)
        async with self.db.sessions.begin() as session:
            await session.execute(update(ProductRow).where(ProductRow.product_id == "book").values(unit_price_cents=100))
        restarted = order_app(database_url=self.url)
        async with self.client(restarted) as client:
            saved = (await client.get("/orders/" + order["order_id"])).json()
            self.assertEqual(saved, order)
            self.assertEqual(saved["unit_price_cents"], 5900)

    async def test_concurrent_payment_replay_and_conflicting_order(self):
        app = payment_app(database_url=self.url, lab_mode=True, lab_token="test-token")
        async with self.client(app) as client:
            await client.put("/lab/faults", headers={"X-Lab-Token": "test-token"}, json={"delay_seconds": 0.1})
            body = {"payment_id": "pay_concurrent", "order_id": "ord_concurrent", "amount_cents": 5900}
            results = await asyncio.gather(*(client.post("/payments", json=body) for _ in range(8)))
            self.assertEqual(sum(r.status_code == 201 for r in results), 1)
            self.assertTrue(all(r.status_code in {200, 201} for r in results))
            self.assertEqual((await client.get("/payments/pay_concurrent")).json()["status"], "SUCCEEDED")
            for change in [{"amount_cents": 1}, {"payment_id": "pay_other"}]:
                self.assertEqual((await client.post("/payments", json={**body, **change})).status_code, 409)
        async with self.db.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(PaymentRow)), 1)

    async def test_timeout_status_is_committed(self):
        def timeout(request):
            raise httpx.ReadTimeout("injected timeout", request=request)
        app = order_app(database_url=self.url, transport=httpx.MockTransport(timeout))
        async with self.client(app) as client:
            response = await client.post("/orders", json={"product_id": "coffee", "quantity": 1})
            self.assertEqual(response.status_code, 504)
            order_id = response.json()["error"]["order_id"]
        async with self.db.sessions() as session:
            self.assertEqual((await session.get(OrderRow, order_id)).status, "PAYMENT_UNKNOWN")

    async def test_fault_auth_and_persistence(self):
        app = payment_app(database_url=self.url, lab_mode=True, lab_token="test-token")
        async with self.client(app) as client:
            self.assertEqual((await client.put("/lab/faults", json={})).status_code, 403)
            self.assertEqual((await client.put("/lab/faults", headers={"X-Lab-Token": "wrong"}, json={})).status_code, 403)
            await client.put("/lab/faults", headers={"X-Lab-Token": "test-token"},
                             json={"delay_seconds": 2, "db_hold_seconds": 0.1234})
        restarted = payment_app(database_url=self.url, lab_mode=True, lab_token="test-token")
        async with self.client(restarted) as client:
            result = await client.get("/lab/faults", headers={"X-Lab-Token": "test-token"})
            self.assertEqual(result.json()["delay_seconds"], 2)
            self.assertEqual(result.json()["db_hold_seconds"], 0.123)
        disabled = payment_app(database_url=self.url)
        self.assertNotIn("/lab/faults", disabled.openapi()["paths"])

    async def test_transaction_rolls_back_and_constraints_reject_bad_data(self):
        with self.assertRaises(RuntimeError):
            async with self.db.sessions.begin() as session:
                session.add(ProductRow(product_id="rolled_back", name="not committed", unit_price_cents=10, currency="CNY"))
                await session.flush()
                raise RuntimeError("rollback example")
        async with self.db.sessions() as session:
            self.assertIsNone(await session.get(ProductRow, "rolled_back"))
        from sqlalchemy.exc import IntegrityError
        with self.assertRaises(IntegrityError):
            async with self.db.sessions.begin() as session:
                session.add(ProductRow(product_id="bad_price", name="invalid", unit_price_cents=0, currency="CNY"))

    async def test_migration_reentrant_and_matches_orm(self):
        self.migrate("upgrade", "head")
        from alembic.autogenerate import compare_metadata
        from alembic.migration import MigrationContext
        from app.db.tables import Base
        async with self.db.engine.connect() as connection:
            differences = await connection.run_sync(lambda conn: compare_metadata(MigrationContext.configure(conn), Base.metadata))
        self.assertEqual(differences, [])

    async def test_reset_rejects_unrelated_databases(self):
        for url, enabled in [(self.url, True), ("postgresql+asyncpg://x:x@remote.example/agentops_lab_week02", True),
                             ("postgresql+asyncpg://x:x@127.0.0.1/production", True),
                             ("postgresql+asyncpg://x:x@127.0.0.1/agentops_lab_week02", False)]:
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                await reset(Settings(url, "", 1, enabled, "token"))

    async def test_migration_downgrade_and_upgrade_in_disposable_database(self):
        self.migrate("downgrade", "base")
        self.migrate("upgrade", "head")
        await self.db.ready("order")
        async with self.db.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(ProductRow)), 2)

    async def test_previous_database_revision_upgrades_without_losing_orders(self):
        app = order_app(database_url=self.url, transport=httpx.MockTransport(successful_payment))
        async with self.client(app) as client:
            order = (await client.post("/orders", json={"product_id": "book", "quantity": 2})).json()
        self.migrate("downgrade", "0001_week02")
        self.migrate("upgrade", "head")
        restarted = order_app(database_url=self.url)
        async with self.client(restarted) as client:
            self.assertEqual((await client.get("/orders/" + order["order_id"])).json(), order)
            self.assertEqual((await client.get("/ready")).status_code, 200)
