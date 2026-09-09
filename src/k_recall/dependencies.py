"""FastAPI dependencies shared by application routers."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from k_recall.database import DatabaseResources
from k_recall.service import StorageUnavailableError

__all__ = ["SessionDependency"]


def _get_database_resources(request: Request) -> DatabaseResources:
    resources = request.app.state.database_resources
    if not isinstance(resources, DatabaseResources):
        raise StorageUnavailableError("database configuration is unavailable")
    return resources


async def _get_session(
    resources: Annotated[DatabaseResources, Depends(_get_database_resources)],
) -> AsyncIterator[AsyncSession]:
    async with resources.session() as session:
        yield session


type SessionDependency = Annotated[AsyncSession, Depends(_get_session)]
