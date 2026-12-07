from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import service_unavailable
from app.db.session import get_db_session

router = APIRouter()


@router.get("/health", summary="Check API status")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready", summary="Check service readiness")
async def readiness(session: AsyncSession = Depends(get_db_session)) -> dict[str, str]:
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:
        raise service_unavailable("The database is not ready.") from exc
    return {"status": "ready", "database": "ready"}

