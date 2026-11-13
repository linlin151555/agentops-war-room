"""Run: python -m uvicorn app.order:app --host 127.0.0.1 --port 8001."""

import asyncio
import math
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI
from pydantic import ValidationError
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

from app.common import ApiError, configure_http, request_id_context, utc_now
from app.models import CreateOrder, Order, Payment, Product
from app.db.database import Database
from app.db.repositories import OrderRepository
from app.settings import Settings
from app.observability.telemetry import Telemetry


def create_app(*, payment_url: str = "http://127.0.0.1:8002",
               payment_timeout: float = 3.0,
               transport: httpx.AsyncBaseTransport | None = None,
               database_url: str | None = None, telemetry: Telemetry | None = None) -> FastAPI:
    if not math.isfinite(payment_timeout) or payment_timeout <= 0:
        raise ValueError("PAYMENT_TIMEOUT_SECONDS 必须是有限正数")

    telemetry = telemetry or Telemetry("order")
    db = Database(database_url or Settings.from_env().database_url, telemetry=telemetry)
    repo = OrderRepository(db)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await db.ready("order")
            async with httpx.AsyncClient(base_url=payment_url, timeout=httpx.Timeout(payment_timeout),
                                         transport=transport, trust_env=False) as client:
                app.state.payment_client = client
                HTTPXClientInstrumentor.instrument_client(client, tracer_provider=telemetry.provider)
                yield
        finally:
            await db.close()
            telemetry.close()

    app = FastAPI(title="Order", version="0.3.0", lifespan=lifespan)
    logger = configure_http(app, "order")
    app.state.db = db

    @app.get("/ready")
    async def ready():
        try:
            await db.ready("order")
        except Exception:
            raise ApiError(503, "DATABASE_UNAVAILABLE", "Order 数据库尚未就绪")
        return {"status": "ready", "service_name": "order"}

    @app.get("/products", response_model=list[Product])
    async def list_products():
        return await repo.products()

    @app.get("/orders/{order_id}", response_model=Order)
    async def get_order(order_id: str):
        order = await repo.get(order_id)
        if order is None:
            raise ApiError(404, "ORDER_NOT_FOUND", "未找到订单")
        return order

    @app.post("/orders", response_model=Order, status_code=201)
    async def create_order(body: CreateOrder):
        product = await repo.product(body.product_id)
        if product is None:
            raise ApiError(404, "PRODUCT_NOT_FOUND", "商品不存在")
        order = Order(
            order_id=f"ord_{uuid4().hex}", payment_id=f"pay_{uuid4().hex}",
            product_id=product.product_id, product_name=product.name,
            quantity=body.quantity, unit_price_cents=product.unit_price_cents,
            amount_cents=product.unit_price_cents * body.quantity,
            status="PENDING_PAYMENT", request_id=request_id_context.get(), created_at=utc_now(),
        )
        await repo.add(order)  # COMMIT before calling Payment; never hold a DB transaction over HTTP.
        fields = {"order_id": order.order_id, "payment_id": order.payment_id}
        logger.info("order_created", extra={"fields": {**fields, "amount_cents": order.amount_cents}})

        async def uncertain(status: int, code: str, message: str) -> ApiError:
            order.status = "PAYMENT_UNKNOWN"
            await repo.set_status(order.order_id, order.status)
            logger.warning(code.lower(), extra={"fields": {**fields, "order_status": order.status}})
            return ApiError(status, code, message, order_id=order.order_id,
                            payment_id=order.payment_id, order_status=order.status)

        try:
            # HTTPX phase timeouts + a total deadline; no automatic payment retries.
            async with asyncio.timeout(payment_timeout):
                response = await app.state.payment_client.post("/payments", json={
                    "payment_id": order.payment_id, "order_id": order.order_id,
                    "amount_cents": order.amount_cents, "currency": order.currency,
                }, headers={"X-Request-ID": order.request_id})
            if response.status_code == 503 and response.json().get("error", {}).get("code") == "DB_POOL_TIMEOUT":
                raise await uncertain(503, "PAYMENT_DB_POOL_TIMEOUT", "支付服务数据库连接池等待超时，结果待确认")
            response.raise_for_status()
            payment = Payment.model_validate(response.json())
            if (payment.payment_id != order.payment_id or payment.order_id != order.order_id
                    or payment.amount_cents != order.amount_cents or payment.currency != order.currency):
                raise ValueError("Payment response does not match the order")
            if payment.status == "PENDING":
                raise await uncertain(502, "PAYMENT_PENDING", "支付仍在处理中，请查询支付结果")
        except (httpx.TimeoutException, TimeoutError):
            raise await uncertain(504, "PAYMENT_TIMEOUT", "等待支付超时，支付结果待确认；请勿盲目重复下单")
        except httpx.RequestError:
            raise await uncertain(503, "PAYMENT_UNAVAILABLE", "无法取得支付结果，请检查 Payment 服务并查询支付记录")
        except (httpx.HTTPStatusError, ValidationError, ValueError):
            raise await uncertain(502, "PAYMENT_BAD_RESPONSE", "支付服务响应异常，支付结果待确认")
        except ApiError:
            raise
        except Exception:
            # Even an unexpected local bug cannot prove that Payment did not execute.
            order.status = "PAYMENT_UNKNOWN"
            await repo.set_status(order.order_id, order.status)
            logger.exception("payment_internal_error", extra={"fields": fields})
            raise

        order.status = "PAID" if payment.status == "SUCCEEDED" else "PAYMENT_FAILED"
        await repo.set_status(order.order_id, order.status)
        logger.info("order_completed", extra={"fields": {**fields, "order_status": order.status}})
        return order

    telemetry.install(app)
    return app


settings = Settings.from_env()
app = create_app(payment_url=settings.payment_url, payment_timeout=settings.payment_timeout,
                 database_url=settings.database_url)
