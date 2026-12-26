"""Connections remember the latest prices of what they hold; slice snapshots
remember how much the strategy had been given."""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.add_column("exchange_connections", sa.Column("last_prices", sa.JSON, nullable=True))
    op.add_column("snapshots", sa.Column("allocated", sa.Float, nullable=True))
