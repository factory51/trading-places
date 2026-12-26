"""Fills can record quantity an exchange kept as its fee."""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    with op.batch_alter_table("fills") as fills:
        fills.add_column(sa.Column("kind", sa.String(8), nullable=False, server_default="trade"))
        fills.alter_column("order_id", existing_type=sa.Integer, nullable=True)
    with op.batch_alter_table("fills") as fills:
        fills.alter_column("kind", server_default=None)
