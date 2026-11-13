"""Database tables (ORM) are separate from HTTP data contracts (Pydantic)."""

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class ProductRow(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("unit_price_cents > 0", name="ck_product_price"),)
    product_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    unit_price_cents: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3), default="CNY")


class OrderRow(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("quantity BETWEEN 1 AND 100", name="ck_order_quantity"),
        CheckConstraint("unit_price_cents > 0 AND amount_cents = unit_price_cents * quantity", name="ck_order_amount"),
        CheckConstraint("status IN ('PENDING_PAYMENT','PAID','PAYMENT_FAILED','PAYMENT_UNKNOWN')", name="ck_order_status"),
    )
    order_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    payment_id: Mapped[str] = mapped_column(String(100), unique=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.product_id"))
    product_name: Mapped[str] = mapped_column(String(200))
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price_cents: Mapped[int] = mapped_column(BigInteger)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(32))
    request_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(40))


class PaymentRow(Base):
    __tablename__ = "payments"
    __table_args__ = (
        UniqueConstraint("order_id", name="uq_payment_order"),
        CheckConstraint("amount_cents > 0", name="ck_payment_amount"),
        CheckConstraint("status IN ('PENDING','SUCCEEDED','FAILED')", name="ck_payment_status"),
    )
    payment_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    # No FK to orders: Payment owns its data and does not query Order's table.
    order_id: Mapped[str] = mapped_column(String(100))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(20))
    request_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(40))


class FaultRow(Base):
    __tablename__ = "lab_faults"
    __table_args__ = (
        CheckConstraint("id = 1 AND delay_ms BETWEEN 0 AND 10000", name="ck_lab_fault"),
        CheckConstraint("db_hold_ms BETWEEN 0 AND 5000", name="ck_lab_db_hold"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    delay_ms: Mapped[int] = mapped_column(Integer)
    decline_payments: Mapped[bool] = mapped_column(Boolean)
    db_hold_ms: Mapped[int] = mapped_column(Integer, server_default="0")


class EnvironmentRow(Base):
    __tablename__ = "lab_environment"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
