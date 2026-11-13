"""Clear ONLY marked, local lab business rows; do not drop databases/volumes."""

import asyncio

from sqlalchemy import delete, update
from sqlalchemy.engine import make_url

from app.db.database import Database
from app.db.tables import EnvironmentRow, FaultRow, OrderRow, PaymentRow, ProductRow
from app.settings import Settings


async def reset(settings: Settings):
    url = make_url(settings.database_url)
    if (not settings.lab_mode or url.database != "agentops_lab_week02"
            or url.host not in {"postgres", "127.0.0.1", "localhost", "::1"}
            or url.get_backend_name() != "postgresql"):
        raise RuntimeError("Reset refuses anything except the named local PostgreSQL lab")
    db = Database(settings.database_url)
    try:
        async with db.sessions.begin() as session:
            marker = await session.get(EnvironmentRow, 1)
            if marker is None or marker.name != "agentops-week02-lab":
                raise RuntimeError("Missing lab marker; no records deleted")
            await session.execute(delete(PaymentRow))
            await session.execute(delete(OrderRow))
            await session.execute(update(FaultRow).where(FaultRow.id == 1).values(
                delay_ms=0, decline_payments=False, db_hold_ms=0))
            for product_id, price in [("book", 5900), ("coffee", 1800)]:
                await session.execute(update(ProductRow).where(ProductRow.product_id == product_id).values(unit_price_cents=price))
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(reset(Settings.from_env()))
    print("Reset only local lab orders/payments/faults and fixture prices.")
