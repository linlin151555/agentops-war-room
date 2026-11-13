"""Persist bounded connection-pool experiment settings without deleting lab data."""

from alembic import op
import sqlalchemy as sa

revision = "0002_week03"
down_revision = "0001_week02"
branch_labels = depends_on = None


def upgrade():
    with op.batch_alter_table("lab_faults") as batch:
        batch.add_column(sa.Column("db_hold_ms", sa.Integer(), server_default="0", nullable=False))
        batch.create_check_constraint("ck_lab_db_hold", "db_hold_ms BETWEEN 0 AND 5000")


def downgrade():
    with op.batch_alter_table("lab_faults") as batch:
        batch.drop_constraint("ck_lab_db_hold", type_="check")
        batch.drop_column("db_hold_ms")
