from datetime import UTC, datetime
import secrets
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user
from app.core.errors import service_unavailable
from app.core.security import create_access_token, hash_password, verify_password
from app.db.session import get_db_session
from app.modules.auth.schema import ChangePasswordRequest, LoginRequest, LoginResponse

router = APIRouter(prefix="/auth")
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


@router.post("/login", response_model=LoginResponse, summary="Sign in")
async def login(payload: LoginRequest, session: DbSession) -> LoginResponse:
    result = await session.execute(
        text("""
            SELECT id, username, password_hash
            FROM rhv.user_account
            WHERE (username = :login OR lower(email) = lower(:login)) AND is_active = TRUE
        """),
        {"login": payload.username.strip()},
    )
    account = result.mappings().first()
    password = payload.password.get_secret_value()
    password_ok = verify_password(password, account["password_hash"] if account else DUMMY_PASSWORD_HASH)
    if account is None or not password_ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Username or password is incorrect.")

    session_id = uuid4()
    try:
        token, expires_at = create_access_token(account["id"], session_id)
    except RuntimeError as exc:
        raise service_unavailable("Sign-in is not configured yet.") from exc
    await session.execute(
        text("""
            INSERT INTO rhv.user_session (id, user_id, expires_at)
            VALUES (:id, :user_id, :expires_at)
        """),
        {"id": session_id, "user_id": account["id"], "expires_at": expires_at},
    )
    await session.commit()
    return LoginResponse(access_token=token, expires_at=expires_at)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Sign out")
async def logout(user: SignedInUser, session: DbSession) -> None:
    await session.execute(
        text("UPDATE rhv.user_session SET revoked_at = now() WHERE id = :id AND revoked_at IS NULL"),
        {"id": user.session_id},
    )
    await session.commit()


@router.get("/me", summary="Get my account and roles")
async def me(user: SignedInUser, session: DbSession) -> dict[str, object]:
    profile_result = await session.execute(
        text("""
            SELECT u.id, u.username, u.email, u.employee_id, e.first_name, e.last_name,
                   e.department_id, d.name AS department_name
            FROM rhv.user_account AS u
            LEFT JOIN rhv.employee AS e ON e.id = u.employee_id
            LEFT JOIN rhv.department AS d ON d.id = e.department_id
            WHERE u.id = :user_id
        """),
        {"user_id": user.id},
    )
    profile = profile_result.mappings().one()
    roles_result = await session.execute(
        text("""
            SELECT DISTINCT r.id, r.name, ura.department_id, ura.location_id
            FROM rhv.user_role_assignment AS ura
            JOIN rhv.role AS r ON r.id = ura.role_id AND r.is_active
            WHERE ura.user_id = :user_id
              AND (ura.valid_from IS NULL OR ura.valid_from <= now())
              AND (ura.valid_to IS NULL OR ura.valid_to > now())
            ORDER BY r.name
        """),
        {"user_id": user.id},
    )
    return {"user": dict(profile), "roles": [dict(row) for row in roles_result.mappings()]}


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT, summary="Change my password")
async def change_password(payload: ChangePasswordRequest, user: SignedInUser, session: DbSession) -> None:
    result = await session.execute(
        text("SELECT password_hash FROM rhv.user_account WHERE id = :user_id FOR UPDATE"),
        {"user_id": user.id},
    )
    account = result.mappings().one()
    if not verify_password(payload.current_password.get_secret_value(), account["password_hash"]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect.")
    await session.execute(
        text("UPDATE rhv.user_account SET password_hash = :password_hash WHERE id = :user_id"),
        {"password_hash": hash_password(payload.new_password.get_secret_value()), "user_id": user.id},
    )
    await session.execute(
        text("""
            UPDATE rhv.user_session SET revoked_at = :now
            WHERE user_id = :user_id AND id <> :current_session AND revoked_at IS NULL
        """),
        {"now": datetime.now(UTC), "user_id": user.id, "current_session": user.session_id},
    )
    await session.commit()


@router.get("/permissions", summary="Get my effective permissions")
async def permissions(user: SignedInUser, session: DbSession) -> dict[str, list[dict[str, object]]]:
    result = await session.execute(
        text("""
            SELECT DISTINCT p.code, ura.department_id, ura.location_id
            FROM rhv.user_role_assignment AS ura
            JOIN rhv.role AS r ON r.id = ura.role_id AND r.is_active
            JOIN rhv.role_permission AS rp ON rp.role_id = r.id
            JOIN rhv.permission AS p ON p.id = rp.permission_id
            WHERE ura.user_id = :user_id
              AND (ura.valid_from IS NULL OR ura.valid_from <= now())
              AND (ura.valid_to IS NULL OR ura.valid_to > now())
            ORDER BY p.code
        """),
        {"user_id": user.id},
    )
    return {"permissions": [dict(row) for row in result.mappings()]}

