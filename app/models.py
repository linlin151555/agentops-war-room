"""HTTP contracts shared by the demo services. All money is in CNY cents."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


PositiveInt = Annotated[int, Field(strict=True, gt=0)]
Identifier = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]


class Product(Contract):
    product_id: str
    name: str
    unit_price_cents: PositiveInt
    currency: Literal["CNY"] = "CNY"


class CreateOrder(Contract):
    product_id: Identifier
    quantity: Annotated[int, Field(strict=True, ge=1, le=100)]


class Order(Contract):
    order_id: str
    payment_id: str
    product_id: str
    product_name: str
    quantity: int
    unit_price_cents: int
    amount_cents: int
    currency: Literal["CNY"] = "CNY"
    status: Literal["PENDING_PAYMENT", "PAID", "PAYMENT_FAILED", "PAYMENT_UNKNOWN"]
    request_id: str
    created_at: str


class PayRequest(Contract):
    payment_id: Identifier
    order_id: Identifier
    amount_cents: PositiveInt
    currency: Literal["CNY"] = "CNY"


class Payment(PayRequest):
    status: Literal["PENDING", "SUCCEEDED", "FAILED"]
    request_id: str
    created_at: str


class FaultSettings(Contract):
    delay_seconds: Annotated[float, Field(ge=0, le=10, allow_inf_nan=False)] = 0
    decline_payments: bool = Field(default=False, strict=True)
    # Bounded connection hold used ONLY in the dedicated local fault experiment.
    db_hold_seconds: Annotated[float, Field(ge=0, le=5, allow_inf_nan=False)] = 0
