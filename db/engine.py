import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from env import ROOT

from .models import Base

_DEFAULT_SQLITE_PATH = ROOT / "var" / "esteira.db"

DATABASE_URL = os.environ.get("DATABASE_URL") or f"sqlite+aiosqlite:///{_DEFAULT_SQLITE_PATH}"

# ADK sessions (workflow pauses) live in the same database unless told otherwise.
SESSION_DB_URL = os.environ.get("SESSION_DB_URL") or DATABASE_URL

if DATABASE_URL.startswith("sqlite"):
    _DEFAULT_SQLITE_PATH.parent.mkdir(parents=True, exist_ok=True)

engine = create_async_engine(DATABASE_URL, pool_pre_ping=True)

async_session: async_sessionmaker[AsyncSession] = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    """Create tables if they do not exist (idempotent)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def close_db() -> None:
    """Close the connection pool — called on shutdown."""
    await engine.dispose()
