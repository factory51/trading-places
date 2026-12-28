"""Strategies can trade every hour on exchanges that never close: an instance
has a timeframe, and a run is recorded per bar rather than per day."""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("strategy_instances", sa.Column("timeframe", sa.String(4), nullable=True))
    # The old "one run per instance per day" rule has no name to drop it by, so the table is rebuilt.
    op.create_table(
        "instance_runs_new",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("instance_id", sa.Integer, nullable=False),
        sa.Column("bar_date", sa.Date, nullable=False),
        sa.Column("slot", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("instance_id", "bar_date", "slot", name="uq_instance_runs_bar"),
    )
    op.execute("INSERT INTO instance_runs_new (id, instance_id, bar_date, slot, status, detail, created_at) "
               "SELECT id, instance_id, bar_date, 0, status, detail, created_at FROM instance_runs")
    op.drop_table("instance_runs")
    op.rename_table("instance_runs_new", "instance_runs")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SELECT setval(pg_get_serial_sequence('instance_runs', 'id'), "
                   "(SELECT COALESCE(MAX(id), 0) + 1 FROM instance_runs), false)")
