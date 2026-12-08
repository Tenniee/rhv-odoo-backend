
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from app.api.router import api_router
from app.core.config import get_settings
from app.db.session import dispose_engine

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    yield
    await dispose_engine()


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.exception_handler(IntegrityError)
async def handle_database_integrity_error(_: Request, __: IntegrityError) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": "This change conflicts with existing records."})


#if settings.frontend_origins:
#    app.add_middleware(
#        CORSMiddleware,
#        allow_origins=settings.frontend_origins,
#        allow_credentials=False,
#        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
#        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
#    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "https://rhv-odoo-frontend.vercel.app",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(api_router, prefix=settings.api_prefix)

