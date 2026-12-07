# backend/app/modules/auth/access_router.py
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, is_system_administrator
from app.db.session import get_db_session

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


@router.get("/auth/access", summary="What I may do, and in which departments or locations")
async def my_access(user: SignedInUser, session: DbSession):
    """Scoped version of /auth/permissions, so the screens can hide what this person cannot use.

    Each permission says whether it is GLOBAL (assigned with no department or location, e.g. CEO/COO)
    or limited to certain departments / locations (one entry in `grants` each). This mirrors user_has_permission():
    the server still checks every action, this only decides what to show.
    """
    if await is_system_administrator(session, user.id):
        return {"is_admin": True, "employee_id": user.employee_id, "permissions": []}
    rows = await session.execute(text("""
        SELECT p.code, ura.department_id, ura.location_id
        FROM rhv.user_role_assignment ura
        JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
        JOIN rhv.role_permission rp ON rp.role_id=r.id
        JOIN rhv.permission p ON p.id=rp.permission_id
        WHERE ura.user_id=:user AND (ura.valid_from IS NULL OR ura.valid_from<=now()) AND (ura.valid_to IS NULL OR ura.valid_to>now())
        UNION ALL
        SELECT p.code, d.department_id, d.location_id
        FROM rhv.delegation d JOIN rhv.permission p ON p.id=d.permission_id
        WHERE d.delegate_user_id=:user AND (d.valid_from IS NULL OR d.valid_from<=now()) AND (d.valid_to IS NULL OR d.valid_to>now())
    """), {"user": user.id})
    found: dict[str, list[dict]] = {}
    for code, department_id, location_id in rows:
        grant = {"department_id": str(department_id) if department_id else None,
                 "location_id": str(location_id) if location_id else None}
        if grant not in found.setdefault(code, []):
            found[code].append(grant)
    permissions = [
        {"code": code, "global": any(g["department_id"] is None and g["location_id"] is None for g in grants), "grants": grants}
        for code, grants in sorted(found.items())
    ]
    return {"is_admin": False, "employee_id": user.employee_id, "permissions": permissions}