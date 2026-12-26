"""Strategies can sell on a profit target, a stop-loss or a time limit, and
remember which symbols those rules sold."""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.add_column("strategy_instances", sa.Column("exits", sa.JSON, nullable=True))
    op.add_column("strategy_instances", sa.Column("exit_state", sa.JSON, nullable=True))
