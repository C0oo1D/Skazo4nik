from typing import Annotated
from logging import getLogger
from contextlib import asynccontextmanager

from fastapi import Depends
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.crud import check_admin_at_startup
from app.utils import settings
from app.models import TableBase


logger = getLogger(__name__)
_db_session_maker: async_sessionmaker[AsyncSession] | None = None


@asynccontextmanager
async def init_db(_=None):
    """Create async DB engine and prepare session maker, modify admin credentials if changed"""
    global _db_session_maker

    async with (engine := create_async_engine(**settings.DB_KW)).begin() as conn:
        await conn.run_sync(TableBase.metadata.create_all)

    _db_session_maker = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with _db_session_maker() as db:
        await check_admin_at_startup(db)

    yield

    await engine.dispose()


async def _get_db_gen():
    """Get DB session async generator for fastapi.Depends"""
    async with _db_session_maker() as db:
        hex_id = hex(id(db)).upper()[2:]
        logger.debug(f'Get DB connection: 0x{hex_id}')
        yield db
        logger.debug(f'Close DB connection: 0x{hex_id}')


get_db_for_async_tasks = asynccontextmanager(_get_db_gen)
DBDep = Depends(_get_db_gen)
DBAnDep = Annotated[AsyncSession, DBDep]
