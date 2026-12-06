from asyncio import run

import env  # noqa: F401  (loads .env before db.engine reads DATABASE_URL)
from db.engine import Base, close_db, engine


async def reset_db() -> None:
    """Drop and recreate the domain tables (ADK session tables are left alone)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    await close_db()


if __name__ == "__main__":
    run(reset_db())
