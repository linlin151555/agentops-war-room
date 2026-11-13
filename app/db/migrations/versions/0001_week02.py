"""Initial tables and deterministic local-lab fixtures (immutable revision)."""

from alembic import op
import sqlalchemy as sa

revision = "0001_week02"
down_revision = None
branch_labels = depends_on = None


def upgrade():
    products = op.create_table("products",
        sa.Column("product_id", sa.String(100), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("unit_price_cents", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.CheckConstraint("unit_price_cents > 0", name="ck_product_price"))
    op.create_table("orders",
        sa.Column("order_id", sa.String(100), primary_key=True),
        sa.Column("payment_id", sa.String(100), nullable=False, unique=True),
        sa.Column("product_id", sa.String(100), sa.ForeignKey("products.product_id"), nullable=False),
        sa.Column("product_name", sa.String(200), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price_cents", sa.BigInteger(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.CheckConstraint("quantity BETWEEN 1 AND 100", name="ck_order_quantity"),
        sa.CheckConstraint("unit_price_cents > 0 AND amount_cents = unit_price_cents * quantity", name="ck_order_amount"),
        sa.CheckConstraint("status IN ('PENDING_PAYMENT','PAID','PAYMENT_FAILED','PAYMENT_UNKNOWN')", name="ck_order_status"))
    op.create_table("payments",
        sa.Column("payment_id", sa.String(100), primary_key=True),
        sa.Column("order_id", sa.String(100), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.String(40), nullable=False),
        sa.UniqueConstraint("order_id", name="uq_payment_order"),
        sa.CheckConstraint("amount_cents > 0", name="ck_payment_amount"),
        sa.CheckConstraint("status IN ('PENDING','SUCCEEDED','FAILED')", name="ck_payment_status"))
    faults = op.create_table("lab_faults",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("delay_ms", sa.Integer(), nullable=False),
        sa.Column("decline_payments", sa.Boolean(), nullable=False),
        sa.CheckConstraint("id = 1 AND delay_ms BETWEEN 0 AND 10000", name="ck_lab_fault"))
    environment = op.create_table("lab_environment",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False))
    op.bulk_insert(products, [
        {"product_id": "book", "name": "Python 学习手册", "unit_price_cents": 5900, "currency": "CNY"},
        {"product_id": "coffee", "name": "咖啡", "unit_price_cents": 1800, "currency": "CNY"},
    ])
    op.bulk_insert(faults, [{"id": 1, "delay_ms": 0, "decline_payments": False}])
    op.bulk_insert(environment, [{"id": 1, "name": "agentops-week02-lab"}])


def downgrade():
    for name in ["lab_environment", "lab_faults", "payments", "orders", "products"]:
        op.drop_table(name)
