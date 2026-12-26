from alembic import context
from sqlalchemy import create_engine

from autotrader.db import Base

engine = create_engine(context.config.get_main_option("sqlalchemy.url"))
with engine.connect() as connection:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=connection.dialect.name == "sqlite",  # SQLite cannot ALTER in place
    )
    with context.begin_transaction():
        context.run_migrations()
engine.dispose()
