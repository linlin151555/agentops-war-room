"""HTTP contracts and failure states against the current persistent services."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.db.repositories import PaymentRepository
from app.db.tables import OrderRow
from app.models import FaultSettings
from app.order import create_app as order_app
from app.payment import create_app as payment_app
from app.tests.support import DatabaseTestCase, successful_payment


class OrderAPITests(DatabaseTestCase):
    def app(self, handler=successful_payment, **kwargs):
        return order_app(database_url=self.url, transport=httpx.MockTransport(handler), **kwargs)

    async def assert_unknown(self, client, response, status, code):
        self.assertEqual(response.status_code, status)
        error = response.json()["error"]
        self.assertEqual(error["code"], code)
        saved = await client.get("/orders/" + error["order_id"])
        self.assertEqual(saved.json()["status"], "PAYMENT_UNKNOWN")
        self.assertEqual(saved.json()["payment_id"], error["payment_id"])

    async def test_success_price_and_request_correlation(self):
        def payment(request):
            self.assertEqual(request.headers["X-Request-ID"], "api-success")
            return successful_payment(request)

        async with self.client(self.app(payment)) as client:
            result = await client.post("/orders", json={"product_id": "book", "quantity": 2},
                                       headers={"X-Request-ID": "api-success"})
            self.assertEqual(result.status_code, 201)
            order = result.json()
            self.assertEqual((order["amount_cents"], order["status"]), (11800, "PAID"))
            self.assertEqual(result.headers["X-Request-ID"], "api-success")
            self.assertEqual((await client.get("/orders/" + order["order_id"])).json(), order)
            self.assertEqual((await client.get("/orders/missing")).status_code, 404)
            self.assertEqual(len((await client.get("/products")).json()), 2)

    async def test_invalid_requests_never_create_orders_or_call_payment(self):
        def forbidden(request):
            self.fail("Invalid orders must not reach Payment")

        async with self.client(self.app(forbidden)) as client:
            for quantity in [0, -1, 101, True, "2", 1.5]:
                with self.subTest(quantity=quantity):
                    result = await client.post("/orders", json={"product_id": "book", "quantity": quantity})
                    self.assertEqual(result.status_code, 422)
                    self.assertEqual(result.json()["error"]["code"], "VALIDATION_ERROR")
            self.assertEqual((await client.post("/orders", json={
                "product_id": "book", "quantity": 1, "amount_cents": 1})).status_code, 422)
            self.assertEqual((await client.post("/orders", json={
                "product_id": "missing", "quantity": 1})).status_code, 404)
            self.assertEqual((await client.post("/orders", content="{", headers={
                "Content-Type": "application/json"})).status_code, 422)
        async with self.db.sessions() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(OrderRow)), 0)

    async def test_total_deadline_retains_unknown_order(self):
        async def slow(request):
            await asyncio.sleep(0.1)
            return successful_payment(request)

        async with self.client(self.app(slow, payment_timeout=0.01)) as client:
            result = await client.post("/orders", json={"product_id": "book", "quantity": 1})
            await self.assert_unknown(client, result, 504, "PAYMENT_TIMEOUT")

    async def test_unavailable_retains_unknown_order(self):
        def unavailable(request):
            raise httpx.ConnectError("refused", request=request)

        async with self.client(self.app(unavailable)) as client:
            result = await client.post("/orders", json={"product_id": "book", "quantity": 1})
            await self.assert_unknown(client, result, 503, "PAYMENT_UNAVAILABLE")
            self.assertEqual((await client.get("/health")).status_code, 200)

    async def test_bad_or_pending_downstream_results_are_not_paid(self):
        def changed(**fields):
            def handler(request):
                return httpx.Response(200, json={**successful_payment(request).json(), **fields})
            return handler

        cases = [
            (lambda req: httpx.Response(500), "PAYMENT_BAD_RESPONSE"),
            (lambda req: httpx.Response(200, text="not-json"), "PAYMENT_BAD_RESPONSE"),
            (lambda req: httpx.Response(503, text="not-json"), "PAYMENT_BAD_RESPONSE"),
            (lambda req: httpx.Response(200, json={}), "PAYMENT_BAD_RESPONSE"),
            (changed(amount_cents=1), "PAYMENT_BAD_RESPONSE"),
            (changed(payment_id="pay_other"), "PAYMENT_BAD_RESPONSE"),
            (changed(order_id="ord_other"), "PAYMENT_BAD_RESPONSE"),
            (changed(currency="USD"), "PAYMENT_BAD_RESPONSE"),
            (changed(status="PENDING"), "PAYMENT_PENDING"),
        ]
        for handler, code in cases:
            with self.subTest(code=code, handler=handler):
                async with self.client(self.app(handler)) as client:
                    result = await client.post("/orders", json={"product_id": "book", "quantity": 1})
                    await self.assert_unknown(client, result, 502, code)

    async def test_pool_timeout_is_reported_as_unknown(self):
        def saturated(request):
            return httpx.Response(503, json={"error": {"code": "DB_POOL_TIMEOUT"}})

        async with self.client(self.app(saturated)) as client:
            result = await client.post("/orders", json={"product_id": "book", "quantity": 1})
            await self.assert_unknown(client, result, 503, "PAYMENT_DB_POOL_TIMEOUT")

    async def test_definite_decline_marks_order_failed(self):
        def declined(request):
            return httpx.Response(201, json={**successful_payment(request).json(), "status": "FAILED"})

        async with self.client(self.app(declined)) as client:
            result = await client.post("/orders", json={"product_id": "book", "quantity": 1})
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()["status"], "PAYMENT_FAILED")
            self.assertEqual((await client.get("/orders/" + result.json()["order_id"])).json(), result.json())

    async def test_internal_failure_hides_diagnostics_and_persists_unknown(self):
        def bug(request):
            raise RuntimeError("test-only secret diagnostic")

        async with self.client(self.app(bug)) as client:
            result = await client.post("/orders", json={"product_id": "book", "quantity": 1},
                                       headers={"X-Request-ID": "api-internal"})
            self.assertEqual(result.status_code, 500)
            self.assertEqual(result.json()["error"]["code"], "INTERNAL_ERROR")
            self.assertEqual(result.headers["X-Request-ID"], "api-internal")
            self.assertNotIn("secret", result.text)
        async with self.db.sessions() as session:
            self.assertEqual((await session.scalar(select(OrderRow))).status, "PAYMENT_UNKNOWN")

    async def test_bad_request_id_is_replaced(self):
        async with self.client(self.app()) as client:
            for supplied in ["bad value", "x" * 65, ""]:
                result = await client.get("/health", headers={"X-Request-ID": supplied})
                self.assertRegex(result.headers["X-Request-ID"], r"^[a-f0-9]{32}$")

    async def test_readiness_checks_database_independently_of_liveness(self):
        for app in [self.app(), payment_app(database_url=self.url)]:
            async with self.client(app) as client:
                self.assertEqual((await client.get("/ready")).status_code, 200)
                with patch.object(app.state.db, "ready", new=AsyncMock(side_effect=RuntimeError("DB down"))):
                    self.assertEqual((await client.get("/health")).status_code, 200)
                    result = await client.get("/ready")
                    self.assertEqual(result.status_code, 503)
                    self.assertEqual(result.json()["error"]["code"], "DATABASE_UNAVAILABLE")


class PaymentAPITests(DatabaseTestCase):
    body = {"payment_id": "pay_test", "order_id": "ord_test", "amount_cents": 5900}

    def app(self, **kwargs):
        return payment_app(database_url=self.url, **kwargs)

    async def test_payment_input_validation_and_missing_record(self):
        async with self.client(self.app()) as client:
            for amount in [0, -1, True, "1", 1.5]:
                self.assertEqual((await client.post("/payments", json={
                    **self.body, "amount_cents": amount})).status_code, 422)
            for fields in [{"payment_id": "bad/id"}, {"order_id": ""}, {"currency": "USD"}, {"extra": 1}]:
                self.assertEqual((await client.post("/payments", json={**self.body, **fields})).status_code, 422)
            self.assertEqual((await client.get("/payments/missing")).status_code, 404)

    async def test_lab_is_disabled_and_persisted_faults_are_ignored(self):
        await PaymentRepository(self.db).set_faults(FaultSettings(decline_payments=True, db_hold_seconds=1))
        app = self.app()
        async with self.client(app) as client:
            self.assertNotIn("/lab/faults", (await client.get("/openapi.json")).json()["paths"])
            self.assertEqual((await client.get("/lab/faults")).status_code, 404)
            self.assertEqual((await client.put("/lab/faults", json={})).status_code, 404)
            with patch.object(app.state.db, "hold_for_lab", new=AsyncMock()) as hold:
                result = await client.post("/payments", json=self.body)
            hold.assert_not_awaited()
            self.assertEqual(result.status_code, 201)
            self.assertEqual(result.json()["status"], "SUCCEEDED")

    async def test_lab_fault_validation_decline_and_recovery(self):
        async with self.client(self.app(lab_mode=True, lab_token="test-token")) as client:
            headers = {"X-Lab-Token": "test-token"}
            for body in [{"delay_seconds": -1}, {"delay_seconds": 11}, {"db_hold_seconds": -1},
                         {"db_hold_seconds": 6}, {"decline_payments": "true"}, {"unknown": 1}]:
                self.assertEqual((await client.put("/lab/faults", headers=headers, json=body)).status_code, 422)
            self.assertEqual((await client.get("/lab/faults")).status_code, 403)
            self.assertEqual((await client.put("/lab/faults", json={})).status_code, 403)
            await client.put("/lab/faults", headers=headers, json={"decline_payments": True})
            self.assertEqual((await client.post("/payments", json=self.body)).json()["status"], "FAILED")
            result = await client.put("/lab/faults", headers=headers, json={})
            self.assertEqual(result.json(), {"delay_seconds": 0, "decline_payments": False, "db_hold_seconds": 0})
            new_payment = {**self.body, "payment_id": "pay_recovered", "order_id": "ord_recovered"}
            self.assertEqual((await client.post("/payments", json=new_payment)).json()["status"], "SUCCEEDED")

    async def test_business_pool_timeout_has_specific_error_and_counter(self):
        app = self.app(lab_mode=True, lab_token="test-token")
        async with self.client(app) as client:
            await client.put("/lab/faults", headers={"X-Lab-Token": "test-token"}, json={"db_hold_seconds": 1})
            with patch.object(app.state.db, "hold_for_lab", new=AsyncMock(side_effect=PoolTimeout("busy"))):
                result = await client.post("/payments", json=self.body)
            self.assertEqual(result.status_code, 503)
            self.assertEqual(result.json()["error"]["code"], "DB_POOL_TIMEOUT")
            self.assertEqual(app.state.telemetry.registry.get_sample_value(
                "db_pool_wait_timeouts_total", {"service_name": "payment"}), 1)
