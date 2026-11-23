from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from garmonia_demo.telegram.transport import local_settings

url = local_settings()["B2B_DATABASE_URL"].replace("postgresql://", "postgresql+psycopg://", 1)
engine = create_engine(url, poolclass=NullPool)
with engine.connect() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
