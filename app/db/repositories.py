"""All business SQL lives here. No transaction spans the payment HTTP call."""

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from app.common import ApiError
from app.db.database import Database
from app.db.tables import FaultRow, OrderRow, PaymentRow, ProductRow
from app.models import FaultSettings, Order, Payment, PayRequest, Product


def to_contract(row, contract):
    return contract(**{name: getattr(row, name) for name in contract.model_fields})


class OrderRepository:
    def __init__(self, db: Database):
        self.db = db

    async def products(self) -> list[Product]:
        async with self.db.sessions() as session:
            rows = (await session.scalars(select(ProductRow).order_by(ProductRow.product_id))).all()
            return [to_contract(row, Product) for row in rows]

    async def product(self, product_id: str) -> Product | None:
        async with self.db.sessions() as session:
            row = await session.get(ProductRow, product_id)
            return to_contract(row, Product) if row else None

    async def add(self, order: Order):
        async with self.db.sessions.begin() as session:
            session.add(OrderRow(**order.model_dump()))

    async def get(self, order_id: str) -> Order | None:
        async with self.db.sessions() as session:
            row = await session.get(OrderRow, order_id)
            return to_contract(row, Order) if row else None

    async def set_status(self, order_id: str, status: str):
        async with self.db.sessions.begin() as session:
            await session.execute(update(OrderRow).where(
                OrderRow.order_id == order_id, OrderRow.status == "PENDING_PAYMENT"
            ).values(status=status))


class PaymentRepository:
    def __init__(self, db: Database):
        self.db = db

    async def reserve(self, payment: Payment) -> tuple[Payment, bool]:
        try:
            async with self.db.sessions.begin() as session:
                session.add(PaymentRow(**payment.model_dump()))
            return payment, True
        except IntegrityError:
            # The failed transaction has rolled back. Query using a NEW session.
            async with self.db.sessions() as session:
                row = await session.scalar(select(PaymentRow).where(or_(
                    PaymentRow.payment_id == payment.payment_id,
                    PaymentRow.order_id == payment.order_id,
                )))
                if row is None:
                    raise
                existing = to_contract(row, Payment)
                if any(getattr(existing, name) != getattr(payment, name) for name in PayRequest.model_fields):
                    raise ApiError(409, "PAYMENT_CONFLICT", "支付 ID 或订单已有不同参数的支付记录")
                return existing, False

    async def get(self, payment_id: str) -> Payment | None:
        async with self.db.sessions() as session:
            row = await session.get(PaymentRow, payment_id)
            return to_contract(row, Payment) if row else None

    async def finish(self, payment_id: str, status: str) -> Payment:
        async with self.db.sessions.begin() as session:
            await session.execute(update(PaymentRow).where(
                PaymentRow.payment_id == payment_id, PaymentRow.status == "PENDING"
            ).values(status=status))
        return await self.get(payment_id)

    async def faults(self) -> FaultSettings:
        async with self.db.sessions() as session:
            row = await session.get(FaultRow, 1)
            return FaultSettings(delay_seconds=row.delay_ms / 1000, decline_payments=row.decline_payments,
                                 db_hold_seconds=row.db_hold_ms / 1000)

    async def set_faults(self, faults: FaultSettings):
        async with self.db.sessions.begin() as session:
            await session.execute(update(FaultRow).where(FaultRow.id == 1).values(
                delay_ms=round(faults.delay_seconds * 1000),
                decline_payments=faults.decline_payments,
                db_hold_ms=round(faults.db_hold_seconds * 1000))
            )


    async def restore_delay(
        self,
        expected_delay_seconds: float,
    ) -> bool:
        expected_ms = round(expected_delay_seconds * 1000)

        async with self.db.sessions.begin() as session:
            result = await session.execute(
                update(FaultRow)
                .where(
                    FaultRow.id == 1,
                    FaultRow.delay_ms == expected_ms,
                    FaultRow.decline_payments.is_(False),
                    FaultRow.db_hold_ms == 0,
                )
                .values(delay_ms=0)
            )

        return result.rowcount == 1