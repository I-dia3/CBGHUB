"""Alembic environment: async, owner role (MIGRATION_DATABASE_URL)."""

import asyncio
import os

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings
from app.db.models import Base, HalfVec

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    return config.attributes.get("url") or os.environ.get("MIGRATION_DATABASE_URL") or Settings().migration_database_url


def _compare_type(ctx, inspected_column, metadata_column, inspected_type, metadata_type):  # noqa: ANN001
    """pgvector columns reflect without their dimension; compare by kind only."""
    if isinstance(metadata_type, HalfVec):
        return not isinstance(inspected_type, HalfVec)
    return None  # default comparison


def _do_run(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=_compare_type)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    engine = create_async_engine(_url())
    async with engine.connect() as conn:
        await conn.run_sync(_do_run)
    await engine.dispose()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:  # programmatic use with an existing sync connection
        _do_run(connection)
    else:
        asyncio.run(_run_async())


if context.is_offline_mode():
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    run_migrations_online()
