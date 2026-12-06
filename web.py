"""HTTP API of the access pipeline (contract routes arrive with the workflow)."""

from contextlib import asynccontextmanager

import env  # noqa: F401  (loads .env before db/ reads the environment)
from fastapi import FastAPI

from db.engine import close_db, init_db


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    yield
    await close_db()


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=lifespan)
