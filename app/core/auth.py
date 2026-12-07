from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import service_unavailable
from app.core.security import decode_access_token
from app.db.session import get_db_session

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class CurrentUser:
    id: UUID
    username: str
    employee_id: UUID | None
    is_active: bool
    session_id: UUID


async def is_system_administrator(session: AsyncSession, user_id: UUID) -> bool:
    """The named system role is globally privileged; database safeguards still apply."""
    result = await session.execute(text("""SELECT EXISTS(
        SELECT 1 FROM rhv.user_role_assignment ura
        JOIN rhv.role r ON r.id=ura.role_id
        WHERE ura.user_id=:user AND r.name='System Administrator' AND r.is_active
          AND ura.department_id IS NULL AND ura.location_id IS NULL
          AND (ura.valid_from IS NULL OR ura.valid_from<=now())
          AND (ura.valid_to IS NULL OR ura.valid_to>now()))"""), {"user": user_id})
    return bool(result.scalar_one())


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> CurrentUser:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Sign in to continue.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized
    try:
        user_id, session_id = decode_access_token(credentials.credentials)
    except (jwt.InvalidTokenError, ValueError, KeyError):
        raise unauthorized from None
    except RuntimeError as exc:
        raise service_unavailable("Sign-in is temporarily unavailable.") from exc

    result = await session.execute(
        text("""
            SELECT u.id, u.username, u.employee_id, u.is_active
            FROM rhv.user_account AS u
            JOIN rhv.user_session AS s ON s.user_id = u.id
            WHERE u.id = :user_id
              AND s.id = :session_id
              AND s.revoked_at IS NULL
              AND s.expires_at > :now
              AND u.is_active = TRUE
        """),
        {"user_id": user_id, "session_id": session_id, "now": datetime.now(UTC)},
    )
    row = result.mappings().first()
    if row is None:
        raise unauthorized
    return CurrentUser(
        id=row["id"],
        username=row["username"],
        employee_id=row["employee_id"],
        is_active=row["is_active"],
        session_id=session_id,
    )


async def user_has_permission(
    session: AsyncSession,
    user_id: UUID,
    permission_code: str,
    *,
    department_id: UUID | None = None,
    location_id: UUID | None = None,
) -> bool:
    """Check a direct or delegated permission within the requested record scope.

    A permission assignment with no department or location is global. A scoped
    assignment only grants access when its scope matches the target record.
    Callers that omit a target scope only receive globally assigned permissions.
    """
    if await is_system_administrator(session, user_id):
        return True
    result = await session.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM rhv.user_role_assignment AS ura
                JOIN rhv.role AS r ON r.id = ura.role_id AND r.is_active
                JOIN rhv.role_permission AS rp ON rp.role_id = r.id
                JOIN rhv.permission AS p ON p.id = rp.permission_id
                WHERE ura.user_id = :user_id
                  AND p.code = :permission_code
                  AND (ura.valid_from IS NULL OR ura.valid_from <= now())
                  AND (ura.valid_to IS NULL OR ura.valid_to > now())
                  AND (ura.department_id IS NULL OR ura.department_id = :department_id)
                  AND (ura.location_id IS NULL OR ura.location_id = :location_id)
            ) OR EXISTS (
                SELECT 1
                FROM rhv.delegation AS d
                JOIN rhv.permission AS p ON p.id = d.permission_id
                WHERE d.delegate_user_id = :user_id
                  AND p.code = :permission_code
                  AND (d.valid_from IS NULL OR d.valid_from <= now())
                  AND (d.valid_to IS NULL OR d.valid_to > now())
                  AND (d.department_id IS NULL OR d.department_id = :department_id)
                  AND (d.location_id IS NULL OR d.location_id = :location_id)
            )
        """),
        {
            "user_id": user_id,
            "permission_code": permission_code,
            "department_id": department_id,
            "location_id": location_id,
        },
    )
    return bool(result.scalar_one())


def require_permission(
    permission_code: str,
    *,
    department_id: UUID | None = None,
    location_id: UUID | None = None,
):
    async def dependency(
        user: Annotated[CurrentUser, Depends(get_current_user)],
        session: Annotated[AsyncSession, Depends(get_db_session)],
    ) -> CurrentUser:
        if not await user_has_permission(
            session,
            user.id,
            permission_code,
            department_id=department_id,
            location_id=location_id,
        ):
            raise HTTPException(status_code=403, detail="You are not allowed to do that.")
        return user

    return dependency


async def get_department_scope(session: AsyncSession, user_id: UUID) -> list[UUID] | None:
    """Return None for global scope, otherwise the department IDs available to the user."""
    if await is_system_administrator(session, user_id):
        return None
    result = await session.execute(
        text("""
            SELECT DISTINCT ura.department_id
            FROM rhv.user_role_assignment ura
            WHERE ura.user_id=:user_id AND ura.department_id IS NOT NULL
              AND (ura.valid_from IS NULL OR ura.valid_from<=now())
              AND (ura.valid_to IS NULL OR ura.valid_to>now())
        """), {"user_id": user_id}
    )
    scoped = [row[0] for row in result]
    global_result = await session.execute(
        text("""
            SELECT EXISTS(SELECT 1 FROM rhv.user_role_assignment ura
             WHERE ura.user_id=:user_id AND ura.department_id IS NULL AND ura.location_id IS NULL
               AND (ura.valid_from IS NULL OR ura.valid_from<=now())
               AND (ura.valid_to IS NULL OR ura.valid_to>now()))
        """), {"user_id": user_id}
    )
    return None if global_result.scalar_one() else scoped


async def get_location_scope(session: AsyncSession, user_id: UUID) -> list[UUID] | None:
    """Return None for global scope, otherwise directly assigned location IDs."""
    if await is_system_administrator(session, user_id):
        return None
    result = await session.execute(
        text("""
            SELECT DISTINCT ura.location_id FROM rhv.user_role_assignment ura
            WHERE ura.user_id=:user_id AND ura.location_id IS NOT NULL
              AND (ura.valid_from IS NULL OR ura.valid_from<=now())
              AND (ura.valid_to IS NULL OR ura.valid_to>now())
        """), {"user_id": user_id}
    )
    scoped = [row[0] for row in result]
    global_result = await session.execute(
        text("""
            SELECT EXISTS(SELECT 1 FROM rhv.user_role_assignment ura
             WHERE ura.user_id=:user_id AND ura.department_id IS NULL AND ura.location_id IS NULL
               AND (ura.valid_from IS NULL OR ura.valid_from<=now())
               AND (ura.valid_to IS NULL OR ura.valid_to>now()))
        """), {"user_id": user_id}
    )
    return None if global_result.scalar_one() else scoped


async def get_permission_location_scope(
    session: AsyncSession, user_id: UUID, permission_code: str
) -> list[UUID] | None:
    """Return the locations granted for one permission; None means global access."""
    if await is_system_administrator(session, user_id):
        return None
    result = await session.execute(
        text("""
            SELECT DISTINCT scope.location_id
            FROM (
                SELECT coalesce(ura.location_id, loc.id) AS location_id, ura.department_id
                FROM rhv.user_role_assignment ura
                LEFT JOIN rhv.storage_location loc ON loc.owner_department_id=ura.department_id
                    AND ura.location_id IS NULL
                JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
                JOIN rhv.role_permission rp ON rp.role_id=r.id
                JOIN rhv.permission p ON p.id=rp.permission_id AND p.code=:code
                WHERE ura.user_id=:user_id
                  AND (ura.valid_from IS NULL OR ura.valid_from<=now())
                  AND (ura.valid_to IS NULL OR ura.valid_to>now())
                UNION ALL
                SELECT coalesce(d.location_id, loc.id) AS location_id, d.department_id
                FROM rhv.delegation d
                LEFT JOIN rhv.storage_location loc ON loc.owner_department_id=d.department_id
                    AND d.location_id IS NULL
                JOIN rhv.permission p ON p.id=d.permission_id AND p.code=:code
                WHERE d.delegate_user_id=:user_id
                  AND d.valid_from<=now() AND d.valid_to>now()
            ) AS scope
            WHERE scope.location_id IS NOT NULL
              AND (scope.department_id IS NULL OR EXISTS (
                SELECT 1 FROM rhv.storage_location allowed_location
                WHERE allowed_location.id=scope.location_id
                  AND allowed_location.owner_department_id=scope.department_id
              ))
        """), {"user_id": user_id, "code": permission_code}
    )
    scoped = [row[0] for row in result]
    global_result = await session.execute(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM rhv.user_role_assignment ura
                JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
                JOIN rhv.role_permission rp ON rp.role_id=r.id
                JOIN rhv.permission p ON p.id=rp.permission_id AND p.code=:code
                WHERE ura.user_id=:user_id AND ura.department_id IS NULL AND ura.location_id IS NULL
                  AND (ura.valid_from IS NULL OR ura.valid_from<=now())
                  AND (ura.valid_to IS NULL OR ura.valid_to>now())
                UNION ALL
                SELECT 1 FROM rhv.delegation d
                JOIN rhv.permission p ON p.id=d.permission_id AND p.code=:code
                WHERE d.delegate_user_id=:user_id AND d.department_id IS NULL AND d.location_id IS NULL
                  AND d.valid_from<=now() AND d.valid_to>now()
            )
        """), {"user_id": user_id, "code": permission_code}
    )
    return None if global_result.scalar_one() else scoped


async def get_permission_department_scope(
    session: AsyncSession, user_id: UUID, permission_code: str
) -> list[UUID] | None:
    if await is_system_administrator(session, user_id):
        return None
    result = await session.execute(text("""
        SELECT DISTINCT scope.department_id FROM (
          SELECT ura.department_id FROM rhv.user_role_assignment ura
          JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
          JOIN rhv.role_permission rp ON rp.role_id=r.id
          JOIN rhv.permission p ON p.id=rp.permission_id AND p.code=:code
          WHERE ura.user_id=:user_id AND ura.department_id IS NOT NULL
            AND (ura.valid_from IS NULL OR ura.valid_from<=now()) AND (ura.valid_to IS NULL OR ura.valid_to>now())
          UNION ALL
          SELECT d.department_id FROM rhv.delegation d
          JOIN rhv.permission p ON p.id=d.permission_id AND p.code=:code
          WHERE d.delegate_user_id=:user_id AND d.department_id IS NOT NULL
            AND d.valid_from<=now() AND d.valid_to>now()
        ) scope
    """), {"user_id": user_id, "code": permission_code})
    scoped = [row[0] for row in result]
    global_result = await session.execute(text("""
        SELECT EXISTS (
          SELECT 1 FROM rhv.user_role_assignment ura
          JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
          JOIN rhv.role_permission rp ON rp.role_id=r.id
          JOIN rhv.permission p ON p.id=rp.permission_id AND p.code=:code
          WHERE ura.user_id=:user_id AND ura.department_id IS NULL AND ura.location_id IS NULL
            AND (ura.valid_from IS NULL OR ura.valid_from<=now()) AND (ura.valid_to IS NULL OR ura.valid_to>now())
          UNION ALL
          SELECT 1 FROM rhv.delegation d
          JOIN rhv.permission p ON p.id=d.permission_id AND p.code=:code
          WHERE d.delegate_user_id=:user_id AND d.department_id IS NULL AND d.location_id IS NULL
            AND d.valid_from<=now() AND d.valid_to>now()
        )
    """), {"user_id": user_id, "code": permission_code})
    return None if global_result.scalar_one() else scoped


async def user_can_use_location(
    session: AsyncSession, user_id: UUID, permission_code: str, location_id: UUID
) -> bool:
    result = await session.execute(
        text("SELECT owner_department_id FROM rhv.storage_location WHERE id=:id"), {"id": location_id}
    )
    department_id = result.scalar_one_or_none()
    return await user_has_permission(
        session, user_id, permission_code, department_id=department_id, location_id=location_id
    )

