"""Exchange connections, strategy instances, the fills ledger, per-instance
runs and value snapshots. Orders learn who they belong to."""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "exchange_connections",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("exchange", sa.String(32), nullable=False),
        sa.Column("label", sa.String(64), nullable=False),
        sa.Column("credentials", sa.Text, nullable=False),
        sa.Column("key_hint", sa.String(16), nullable=False),
        sa.Column("key_fingerprint", sa.String(64), nullable=False),
        sa.Column("budget", sa.Float, nullable=False),
        sa.Column("currency", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("status_detail", sa.Text, nullable=False),
        sa.Column("last_checked_at", TS, nullable=True),
        sa.Column("paused", sa.Boolean, nullable=False),
        sa.Column("pause_reason", sa.Text, nullable=False),
        sa.Column("killed", sa.Boolean, nullable=False),
        sa.Column("kill_handled", sa.Boolean, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("removed_at", TS, nullable=True),
    )
    op.create_index("ix_exchange_connections_user_id", "exchange_connections", ["user_id"])
    op.create_index("ix_exchange_connections_key_fingerprint", "exchange_connections", ["key_fingerprint"])

    op.create_table(
        "strategy_instances",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("connection_id", sa.Integer, sa.ForeignKey("exchange_connections.id"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("strategy", sa.String(64), nullable=False),
        sa.Column("params", sa.JSON, nullable=False),
        sa.Column("symbols", sa.JSON, nullable=False),
        sa.Column("allocation_pct", sa.Float, nullable=False),
        sa.Column("max_position_pct", sa.Float, nullable=False),
        sa.Column("max_gross_exposure_pct", sa.Float, nullable=False),
        sa.Column("max_daily_loss_pct", sa.Float, nullable=False),
        sa.Column("max_drawdown_pct", sa.Float, nullable=False),
        sa.Column("max_orders_per_day", sa.Integer, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False),
        sa.Column("wind_down", sa.Boolean, nullable=False),
        sa.Column("paused", sa.Boolean, nullable=False),
        sa.Column("pause_reason", sa.Text, nullable=False),
        sa.Column("baseline_at", TS, nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("removed_at", TS, nullable=True),
    )
    op.create_index("ix_strategy_instances_connection_id", "strategy_instances", ["connection_id"])
    op.create_index("ix_strategy_instances_user_id", "strategy_instances", ["user_id"])

    op.create_table(
        "fills",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("order_id", sa.Integer, sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("instance_id", sa.Integer, nullable=False),
        sa.Column("connection_id", sa.Integer, nullable=False),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("qty", sa.Float, nullable=False),
        sa.Column("price", sa.Float, nullable=False),
        sa.Column("fee", sa.Float, nullable=False),
        sa.Column("ts", TS, nullable=False),
    )
    op.create_index("ix_fills_instance_id", "fills", ["instance_id"])
    op.create_index("ix_fills_connection_id", "fills", ["connection_id"])

    op.create_table(
        "instance_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("instance_id", sa.Integer, nullable=False),
        sa.Column("bar_date", sa.Date, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("instance_id", "bar_date"),
    )

    op.create_table(
        "snapshots",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("ts", TS, nullable=False),
        sa.Column("user_id", sa.Integer, nullable=False),
        sa.Column("connection_id", sa.Integer, nullable=False),
        sa.Column("instance_id", sa.Integer, nullable=True),
        sa.Column("equity", sa.Float, nullable=False),
        sa.Column("cash", sa.Float, nullable=False),
        sa.Column("benchmark_price", sa.Float, nullable=True),
    )
    for col in ("ts", "connection_id", "instance_id"):
        op.create_index(f"ix_snapshots_{col}", "snapshots", [col])

    with op.batch_alter_table("orders") as orders:
        orders.add_column(sa.Column("user_id", sa.Integer, nullable=True))
        orders.add_column(sa.Column("connection_id", sa.Integer, nullable=True))
        orders.add_column(sa.Column("instance_id", sa.Integer, nullable=True))
        orders.create_index("ix_orders_connection_id", ["connection_id"])
        orders.create_index("ix_orders_instance_id", ["instance_id"])
