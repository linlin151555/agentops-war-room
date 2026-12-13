"""Run: python -m uvicorn app.payment:app --host 127.0.0.1 --port 8002."""

import os
import asyncio
import hmac
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from sqlalchemy.exc import TimeoutError as PoolTimeout
from pydantic import BaseModel, ConfigDict, Field

from app.common import ApiError, configure_http, request_id_context, utc_now
from app.models import FaultSettings, Payment, PayRequest
from app.db.database import Database
from app.db.repositories import PaymentRepository
from app.settings import Settings
from app.observability.telemetry import Telemetry


class RestoreDelayRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
    )

    expected_delay_seconds: float = Field(
        gt=0,
        le=10,
        allow_inf_nan=False,
    )


def create_app(*, lab_mode: bool = False, lab_token: str = "", database_url: str | None = None,
               telemetry: Telemetry | None = None, pool_size: int = 5,
               max_overflow: int = 5, pool_timeout: float = 5) -> FastAPI:
    if lab_mode and not lab_token:
        raise ValueError("实验模式必须配置非空 LAB_TOKEN")
    telemetry = telemetry or Telemetry("payment")
    url = database_url or Settings.from_env().database_url
    db = Database(url, telemetry=telemetry, pool_size=pool_size, max_overflow=max_overflow, pool_timeout=pool_timeout)
    # A separate, small control pool keeps recovery available while the business pool is saturated.
    control_db = Database(url, pool_size=1, max_overflow=0, pool_timeout=2) if lab_mode else None
    repo = PaymentRepository(db)
    control_repo = PaymentRepository(control_db) if control_db else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await db.ready("payment")
            yield
        finally:
            await db.close()
            if control_db:
                await control_db.close()
            telemetry.close()

    app = FastAPI(title="Payment", version="0.3.0", lifespan=lifespan)
    logger = configure_http(app, "payment")
    app.state.db = db

    @app.get("/ready")
    async def ready():
        try:
            await db.ready("payment")
        except Exception:
            raise ApiError(503, "DATABASE_UNAVAILABLE", "Payment 数据库尚未就绪")
        return {"status": "ready", "service_name": "payment"}

    @app.post("/payments", response_model=Payment, status_code=201)
    async def pay(body: PayRequest, response: Response):
        fields = {"order_id": body.order_id, "payment_id": body.payment_id, "amount_cents": body.amount_cents}
        # Control-pool failures must not be mislabeled as business-pool saturation.
        faults = await control_repo.faults() if lab_mode else FaultSettings()
        try:
            return await process_payment(body, response, faults)
        except PoolTimeout:
            telemetry.pool_timeouts.labels("payment").inc()
            logger.warning("db_pool_wait_timeout", extra={"fields": {
                **fields, "pool_size": pool_size, "max_overflow": max_overflow, "pool_timeout_seconds": pool_timeout,
            }})
            raise ApiError(503, "DB_POOL_TIMEOUT", "数据库连接池等待超时；支付结果需查询确认", **fields)

    async def process_payment(body: PayRequest, response: Response, faults: FaultSettings):
        if faults.db_hold_seconds:
            with telemetry.tracer.start_as_current_span("db.pool_hold", attributes={
                "lab.db_hold_seconds": faults.db_hold_seconds, "db.pool.size": pool_size,
                "db.pool.max_overflow": max_overflow, "db.pool.timeout_seconds": pool_timeout,
            }):
                await db.hold_for_lab(faults.db_hold_seconds)
        payment = Payment(**body.model_dump(), status="PENDING",
                          request_id=request_id_context.get(), created_at=utc_now())
        payment, created = await repo.reserve(payment)
        if not created:
            response.status_code = 200
            return payment
        fields = {"order_id": body.order_id, "payment_id": body.payment_id,
                  "amount_cents": body.amount_cents, "delay_seconds": faults.delay_seconds}
        logger.info("payment_started", extra={"fields": fields})
        # A client timeout does not imply the server work was cancelled.
        await asyncio.sleep(faults.delay_seconds)
        payment = await repo.finish(body.payment_id, "FAILED" if faults.decline_payments else "SUCCEEDED")
        logger.info("payment_completed", extra={"fields": {**fields, "payment_status": payment.status}})
        return payment

    @app.get("/payments/{payment_id}", response_model=Payment)
    async def get_payment(payment_id: str):
        payment = await repo.get(payment_id)
        if payment is None:
            raise ApiError(404, "PAYMENT_NOT_FOUND", "未找到支付记录")
        return payment

    if lab_mode:
        def authorize(request: Request):
            supplied = request.headers.get("X-Lab-Token", "")
            if not hmac.compare_digest(supplied.encode(), lab_token.encode()):
                raise ApiError(403, "LAB_FORBIDDEN", "实验开关需要有效的 X-Lab-Token")

        @app.get("/lab/faults", response_model=FaultSettings)
        async def get_faults(request: Request,response: Response):
            authorize(request)
            response.headers["X-Lab-Environment"] = (
                os.getenv("LAB_ENVIRONMENT", "unmarked")
            )
            return await control_repo.faults()

        @app.put("/lab/faults", response_model=FaultSettings)
        async def set_faults(body: FaultSettings, request: Request):
            authorize(request)
            await control_repo.set_faults(body)
            logger.info("faults_changed", extra={"fields": body.model_dump()})
            return await control_repo.faults()

        @app.put("/lab/faults/restore-delay", response_model=FaultSettings)
        async def restore_delay(
            body: RestoreDelayRequest,
            request: Request,
        ):
            authorize(request)

            if os.getenv("LAB_ENVIRONMENT") != "lab-primary":
                raise ApiError(
                    403,
                    "WRONG_LAB_ENVIRONMENT",
                    "当前环境未启用目标恢复接口",
                )

            changed = await control_repo.restore_delay(
                body.expected_delay_seconds
            )

            if not changed:
                raise ApiError(
                    409,
                    "FAULT_STATE_CONFLICT",
                    "目标故障配置已发生变化",
                )

            logger.info(
                "payment_delay_restored",
                extra={
                    "fields": {
                        "expected_delay_seconds":
                            body.expected_delay_seconds,
                        "delay_seconds": 0,
                    }
                },
            )

            return await control_repo.faults()

    telemetry.install(app)
    return app


settings = Settings.from_env()
app = create_app(lab_mode=settings.lab_mode, lab_token=settings.lab_token, database_url=settings.database_url,
                 pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow,
                 pool_timeout=settings.db_pool_timeout)
