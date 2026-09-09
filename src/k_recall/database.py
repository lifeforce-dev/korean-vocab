"""Async SQLAlchemy engine and request session resources."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from k_recall.config import ConfigurationError, Settings, as_async_url

__all__ = ["DatabaseResources", "create_database_resources"]


@dataclass(frozen=True, slots=True)
class DatabaseResources:
    """Own one process-wide engine and its per-request session factory."""

    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        """Yield a session and roll it back if request work fails."""
        async with self.session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    async def dispose(self) -> None:
        """Close the process-wide connection pool."""
        await self.engine.dispose()


def create_database_resources(settings: Settings) -> DatabaseResources:
    """Create an async engine without opening a database connection."""
    database_url = as_async_url(settings.database_url)
    application_name = database_url.query.get("application_name")
    if application_name is not None and not isinstance(application_name, str):
        raise ConfigurationError("DATABASE_URL contains duplicate connection options")
    connect_args: dict[str, object] = {}
    if application_name is not None:
        connect_args["server_settings"] = {"application_name": application_name}
    engine = create_async_engine(
        database_url.difference_update_query(["application_name"]),
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_recycle=settings.database_pool_recycle_seconds,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    return DatabaseResources(engine=engine, session_factory=session_factory)
