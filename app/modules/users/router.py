import json
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, is_system_administrator, user_has_permission
from app.core.security import hash_password
from app.core.services import write_audit_log
from app.db.session import get_db_session
from app.modules.users.schemas import (
    AdminPasswordReset,
    DelegationCreate,
    RoleCreate,
    RolePermissions,
    RoleUpdate,
    UserCreate,
    UserRolesReplace,
    UserUpdate,
)

router = APIRouter(prefix="/users")
admin_router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def require_global_permission(session: AsyncSession, actor: CurrentUser, code: str) -> None:
    if not await user_has_permission(session, actor.id, code):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not allowed to do that.")


@router.get("", summary="Find user accounts")
async def list_users(
    actor: SignedInUser,
    session: DbSession,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    await require_global_permission(session, actor, "users.read")
    if not 1 <= limit <= 100 or offset < 0:
        raise HTTPException(status_code=422, detail="Choose a page size from 1 to 100.")
    result = await session.execute(
        text("""
            SELECT u.id,u.username,u.email,u.employee_id,u.is_active,e.first_name,e.last_name,d.name AS department_name
            FROM rhv.user_account u
            LEFT JOIN rhv.employee e ON e.id=u.employee_id
            LEFT JOIN rhv.department d ON d.id=e.department_id
            WHERE CAST(:q AS text) IS NULL
                OR u.username ILIKE '%' || CAST(:q AS text) || '%'
                OR u.email ILIKE '%' || CAST(:q AS text) || '%'
                OR e.first_name ILIKE '%' || CAST(:q AS text) || '%'
                OR e.last_name ILIKE '%' || CAST(:q AS text) || '%'
            ORDER BY u.username LIMIT :limit OFFSET :offset
        """),
        {"q": q.strip() if q else None, "limit": limit, "offset": offset},
    )
    return {"users": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create an account for an employee")
async def create_user(payload: UserCreate, actor: SignedInUser, session: DbSession) -> dict[str, object]:
    await require_global_permission(session, actor, "users.create")
    try:
        result = await session.execute(
            text("""
                INSERT INTO rhv.user_account(employee_id,username,email,password_hash)
                VALUES (:employee_id,:username,:email,:password_hash)
                RETURNING id,employee_id,username,email,is_active,created_at
            """),
            {
                "employee_id": payload.employee_id,
                "username": payload.username.strip(),
                "email": str(payload.email).lower() if payload.email else None,
                "password_hash": hash_password(payload.password.get_secret_value()),
            },
        )
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That sign-in name or email is already used by another account, or this staff member already has an account.")
    account = result.mappings().one()
    await session.execute(
        text("""
            INSERT INTO rhv.audit_log(actor_user_id,action,entity_type,entity_id,details)
            VALUES (:actor,'user_account_created','user_account',:entity,CAST(:details AS jsonb))
        """),
        {"actor": actor.id, "entity": account["id"], "details": json.dumps({"username": account["username"]})},
    )
    await session.commit()
    return dict(account)


@router.get("/{user_id}", summary="View a user account")
async def get_user(user_id: UUID, actor: SignedInUser, session: DbSession) -> dict[str, object]:
    await require_global_permission(session, actor, "users.read")
    result = await session.execute(
        text("""
            SELECT u.id,u.username,u.email,u.employee_id,u.is_active,u.created_at,e.first_name,e.last_name,
                   e.department_id,d.name AS department_name
            FROM rhv.user_account u LEFT JOIN rhv.employee e ON e.id=u.employee_id
            LEFT JOIN rhv.department d ON d.id=e.department_id WHERE u.id=:id
        """),
        {"id": user_id},
    )
    row = result.mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="User account was not found.")
    roles = await session.execute(
        text("""
            SELECT ura.role_id,r.name,ura.department_id,ura.location_id,ura.valid_to
            FROM rhv.user_role_assignment ura JOIN rhv.role r ON r.id=ura.role_id
            WHERE ura.user_id=:id AND (ura.valid_to IS NULL OR ura.valid_to>now())
              AND (ura.valid_from IS NULL OR ura.valid_from<=now())
            ORDER BY r.name
        """),
        {"id": user_id},
    )
    return {**dict(row), "roles": [dict(r) for r in roles.mappings()]}


@router.patch("/{user_id}", summary="Update a user account")
async def update_user(
    user_id: UUID, payload: UserUpdate, actor: SignedInUser, session: DbSession
) -> dict[str, object]:
    await require_global_permission(session, actor, "users.update")
    values = payload.model_dump(exclude_unset=True)
    if not values:
        raise HTTPException(status_code=422, detail="Choose at least one account detail to update.")
    if values.get("is_active") is False and await is_system_administrator(session, user_id):
        other_admin = await session.execute(text("""SELECT EXISTS(SELECT 1 FROM rhv.user_role_assignment ura
            JOIN rhv.role r ON r.id=ura.role_id WHERE r.name='System Administrator' AND r.is_active
              AND ura.user_id<>:id AND (ura.valid_to IS NULL OR ura.valid_to>now())
              AND (ura.valid_from IS NULL OR ura.valid_from<=now()))"""), {"id": user_id})
        if not other_admin.scalar_one():
            raise HTTPException(status_code=409, detail="Create or activate another System Administrator before deactivating this account.")
    if "username" in values and values["username"] is not None:
        values["username"] = values["username"].strip()
    if "email" in values and values["email"] is not None:
        values["email"] = str(values["email"]).lower()
    values["id"] = user_id
    assignments = ", ".join(f"{column} = :{column}" for column in values if column != "id")
    try:
        result = await session.execute(
            text(f"UPDATE rhv.user_account SET {assignments} WHERE id=:id "
                 "RETURNING id,employee_id,username,email,is_active,created_at"),
            values,
        )
    except IntegrityError as exc:
        await session.rollback()
        text_err = str(getattr(exc, "orig", exc))
        if "employee" in text_err.lower():
            raise HTTPException(status_code=409, detail="That staff member already has a sign-in account, or the staff member does not exist.")
        raise HTTPException(status_code=409, detail="That sign-in name or email is already used by another account.")
    row = result.mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="User account was not found.")
    if values.get("is_active") is False:
        await session.execute(
            text("UPDATE rhv.user_session SET revoked_at=now() WHERE user_id=:id AND revoked_at IS NULL"),
            {"id": user_id},
        )
        await write_audit_log(session, actor.id, "user_account.deactivated", "user_account", user_id,
                              {"active_sessions_revoked": True})
    elif values.get("is_active") is True:
        await write_audit_log(session, actor.id, "user_account.updated", "user_account", user_id, {"is_active": True})
    await session.commit()
    return dict(row)


@router.get("/{user_id}/sessions", summary="View a user's active and past sign-in sessions")
async def list_user_sessions(user_id: UUID, actor: SignedInUser, session: DbSession):
    await require_global_permission(session, actor, "sessions.read")
    exists = await session.execute(text("SELECT EXISTS(SELECT 1 FROM rhv.user_account WHERE id=:id)"), {"id": user_id})
    if not exists.scalar_one():
        raise HTTPException(status_code=404, detail="User account was not found.")
    rows = await session.execute(text("""SELECT id,created_at,expires_at,revoked_at,
        (revoked_at IS NULL AND expires_at>now()) AS active FROM rhv.user_session
        WHERE user_id=:id ORDER BY created_at DESC LIMIT 100"""), {"id": user_id})
    return {"sessions": [dict(row) for row in rows.mappings()]}


@router.post("/{user_id}/sessions/revoke", summary="Sign a user out of every device")
async def revoke_user_sessions(user_id: UUID, actor: SignedInUser, session: DbSession):
    await require_global_permission(session, actor, "sessions.revoke")
    rows = await session.execute(text("UPDATE rhv.user_session SET revoked_at=now() WHERE user_id=:id AND revoked_at IS NULL RETURNING id"), {"id": user_id})
    revoked = len(rows.all())
    await write_audit_log(session, actor.id, "user_sessions.revoked", "user_account", user_id, {"revoked_count": revoked})
    await session.commit()
    return {"user_id": user_id, "revoked_sessions": revoked, "message": "The user has been signed out on all devices."}


@router.post("/{user_id}/reset-password", status_code=status.HTTP_204_NO_CONTENT, summary="Set a user's password")
async def admin_reset_password(
    user_id: UUID,
    payload: AdminPasswordReset,
    actor: SignedInUser,
    session: DbSession,
) -> None:
    allowed = await user_has_permission(session, actor.id, "users.password_reset")
    if not allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not allowed to reset passwords.")

    result = await session.execute(
        text("SELECT id FROM rhv.user_account WHERE id = :user_id FOR UPDATE"), {"user_id": user_id}
    )
    if result.first() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User account was not found.")

    await session.execute(
        text("UPDATE rhv.user_account SET password_hash = :password_hash WHERE id = :user_id"),
        {"password_hash": hash_password(payload.new_password.get_secret_value()), "user_id": user_id},
    )
    await session.execute(
        text("UPDATE rhv.user_session SET revoked_at = now() WHERE user_id = :user_id AND revoked_at IS NULL"),
        {"user_id": user_id},
    )
    await session.execute(
        text("""
            INSERT INTO rhv.audit_log (actor_user_id, action, entity_type, entity_id, details)
            VALUES (:actor, 'admin_password_reset', 'user_account', :target, CAST(:details AS jsonb))
        """),
        {
            "actor": actor.id,
            "target": user_id,
            "details": json.dumps({"reason": "Password set by an authorized administrator"}),
        },
    )
    await session.commit()


@router.put("/{user_id}/roles", summary="Replace a user's role assignments")
async def replace_user_roles(
    user_id: UUID, payload: UserRolesReplace, actor: SignedInUser, session: DbSession
) -> dict[str, str]:
    await require_global_permission(session, actor, "users.roles.manage")
    account = await session.execute(text("SELECT id FROM rhv.user_account WHERE id=:id FOR UPDATE"), {"id": user_id})
    if account.first() is None:
        raise HTTPException(status_code=404, detail="User account was not found.")
    if await is_system_administrator(session, user_id):
        system_role = await session.execute(text("SELECT id FROM rhv.role WHERE name='System Administrator' AND is_active"))
        system_role_id = system_role.scalar_one_or_none()
        if system_role_id is not None and not any(item.role_id == system_role_id for item in payload.assignments):
            other_admin = await session.execute(text("""SELECT EXISTS(SELECT 1 FROM rhv.user_role_assignment ura
                JOIN rhv.role r ON r.id=ura.role_id WHERE r.name='System Administrator' AND r.is_active
                  AND ura.user_id<>:id AND (ura.valid_to IS NULL OR ura.valid_to>now())
                  AND (ura.valid_from IS NULL OR ura.valid_from<=now()))"""), {"id": user_id})
            if not other_admin.scalar_one():
                raise HTTPException(status_code=409, detail="Assign another System Administrator before removing this account's administrator role.")
    now = datetime.now(UTC)
    await session.execute(
        text("UPDATE rhv.user_role_assignment SET valid_to=:now WHERE user_id=:id AND (valid_to IS NULL OR valid_to>:now)"),
        {"id": user_id, "now": now},
    )
    for index, assignment in enumerate(payload.assignments):
        valid_from = assignment.valid_from or now + timedelta(microseconds=index)
        if assignment.valid_to is not None and assignment.valid_to <= valid_from:
            raise HTTPException(status_code=422, detail="A role assignment must end after it begins.")
        await session.execute(
            text("""
                INSERT INTO rhv.user_role_assignment(user_id,role_id,department_id,location_id,valid_from,valid_to)
                VALUES (:user_id,:role_id,:department_id,:location_id,:valid_from,:valid_to)
            """),
            {
                "user_id": user_id,
                "role_id": assignment.role_id,
                "department_id": assignment.department_id,
                "location_id": assignment.location_id,
                "valid_from": valid_from,
                "valid_to": assignment.valid_to,
            },
        )
    await session.commit()
    return {"status": "updated", "message": "Role assignments were updated."}


@admin_router.get("/roles", summary="List roles")
async def list_roles(actor: SignedInUser, session: DbSession) -> dict[str, list[dict[str, object]]]:
    await require_global_permission(session, actor, "roles.read")
    result = await session.execute(text("SELECT id,name,description,is_active FROM rhv.role ORDER BY name"))
    return {"roles": [dict(row) for row in result.mappings()]}


@admin_router.post("/roles", status_code=201, summary="Create a role")
async def create_role(payload: RoleCreate, actor: SignedInUser, session: DbSession) -> dict[str, object]:
    await require_global_permission(session, actor, "roles.manage")
    try:
        result = await session.execute(
            text("INSERT INTO rhv.role(name,description) VALUES (:name,:description) RETURNING id,name,description,is_active"),
            {"name": payload.name.strip(), "description": payload.description},
        )
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A role with this name already exists. Please choose a different name.")
    row = result.mappings().one()
    await session.commit()
    return dict(row)


@admin_router.get("/roles/{role_id}", summary="View a role and its permissions")
async def get_role(role_id: UUID, actor: SignedInUser, session: DbSession) -> dict[str, object]:
    await require_global_permission(session, actor, "roles.read")
    role = (await session.execute(text("SELECT id,name,description,is_active FROM rhv.role WHERE id=:id"), {"id": role_id})).mappings().first()
    if role is None:
        raise HTTPException(status_code=404, detail="Role was not found.")
    perms = await session.execute(text("SELECT permission_id FROM rhv.role_permission WHERE role_id=:id"), {"id": role_id})
    return {**dict(role), "permission_ids": [r[0] for r in perms.all()]}


@admin_router.patch("/roles/{role_id}", summary="Edit role details")
async def update_role(role_id: UUID, payload: RoleUpdate, actor: SignedInUser, session: DbSession) -> dict[str, object]:
    await require_global_permission(session, actor, "roles.manage")
    values = payload.model_dump(exclude_unset=True)
    if not values:
        raise HTTPException(status_code=422, detail="Choose at least one role detail to update.")
    if values.get("name") is not None:
        values["name"] = values["name"].strip()
    values["id"] = role_id
    assignments = ", ".join(f"{key} = :{key}" for key in values if key != "id")
    try:
        result = await session.execute(
            text(f"UPDATE rhv.role SET {assignments} WHERE id=:id RETURNING id,name,description,is_active"), values
        )
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A role with this name already exists. Please choose a different name.")
    row = result.mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Role was not found.")
    await session.commit()
    return dict(row)


@admin_router.put("/roles/{role_id}/permissions", summary="Configure role permissions")
async def replace_role_permissions(
    role_id: UUID, payload: RolePermissions, actor: SignedInUser, session: DbSession
) -> dict[str, str]:
    await require_global_permission(session, actor, "roles.manage")
    role = await session.execute(text("SELECT id FROM rhv.role WHERE id=:id FOR UPDATE"), {"id": role_id})
    if role.first() is None:
        raise HTTPException(status_code=404, detail="Role was not found.")
    ids = list(dict.fromkeys(payload.permission_ids))
    if ids:
        found = await session.execute(text("SELECT count(*) FROM rhv.permission WHERE id=ANY(CAST(:ids AS uuid[]))"), {"ids": ids})
        if found.scalar_one() != len(ids):
            raise HTTPException(status_code=422, detail="One or more permissions were not found.")
    await session.execute(text("DELETE FROM rhv.role_permission WHERE role_id=:id"), {"id": role_id})
    for permission_id in ids:
        await session.execute(
            text("INSERT INTO rhv.role_permission(role_id,permission_id) VALUES (:role,:permission)"),
            {"role": role_id, "permission": permission_id},
        )
    await session.commit()
    return {"status": "updated", "message": "Role permissions were updated."}


@admin_router.get("/permissions", summary="List available permissions")
async def list_permissions(actor: SignedInUser, session: DbSession) -> dict[str, list[dict[str, object]]]:
    await require_global_permission(session, actor, "roles.read")
    result = await session.execute(text("SELECT id,code,description,supports_department_scope,supports_location_scope FROM rhv.permission ORDER BY code"))
    return {"permissions": [dict(row) for row in result.mappings()]}


@admin_router.post("/delegations", status_code=201, summary="Give temporary delegated authority")
async def create_delegation(payload: DelegationCreate, actor: SignedInUser, session: DbSession) -> dict[str, object]:
    await require_global_permission(session, actor, "delegations.manage")
    if payload.delegate_user_id == actor.id:
        raise HTTPException(status_code=422, detail="Choose another user to receive the delegation.")
    product_ids = list(dict.fromkeys(payload.product_ids))
    permission_code = await session.scalar(text("SELECT code FROM rhv.permission WHERE id=:id"), {"id": payload.permission_id}) if payload.permission_id else None
    if product_ids and (payload.all_products or permission_code != "stock_requests.approve"):
        raise HTTPException(status_code=422, detail="Choose selected-item scope only for stock request approvals.")
    if permission_code == "stock_requests.approve" and not payload.all_products and not product_ids:
        raise HTTPException(status_code=422, detail="Choose at least one item, or allow all current and future items.")
    if product_ids:
        found = await session.scalar(text("SELECT count(*) FROM rhv.product WHERE id=ANY(CAST(:ids AS uuid[])) AND is_active AND is_stockable"),
                                     {"ids": product_ids})
        if found != len(product_ids):
            raise HTTPException(status_code=422, detail="Every selected item must be an active stock item.")
    result = await session.execute(
        text("""
            INSERT INTO rhv.delegation(delegator_user_id,delegate_user_id,permission_id,department_id,location_id,valid_from,valid_to,reason,all_products)
            VALUES (:actor,:delegate,:permission,:department,:location,:valid_from,:valid_to,:reason,:all_products)
            RETURNING id,delegator_user_id,delegate_user_id,permission_id,department_id,location_id,valid_from,valid_to,reason,all_products
        """),
        {
            "actor": actor.id, "delegate": payload.delegate_user_id, "permission": payload.permission_id,
            "department": payload.department_id, "location": payload.location_id,
            "valid_from": payload.valid_from, "valid_to": payload.valid_to, "reason": payload.reason.strip(),
            "all_products": payload.all_products,
        },
    )
    row = result.mappings().one()
    for product_id in product_ids:
        await session.execute(text("INSERT INTO rhv.delegation_product(delegation_id,product_id) VALUES (:delegation,:product)"),
                              {"delegation": row["id"], "product": product_id})
    await write_audit_log(session, actor.id, "delegation.created", "delegation", row["id"],
                          {"delegate_user_id": str(payload.delegate_user_id), "permission_code": permission_code,
                           "all_products": payload.all_products, "product_ids": [str(x) for x in product_ids]})
    await session.commit()
    return {**dict(row), "product_ids": product_ids}


@admin_router.get("/delegations/stock-items", summary="Find stock items to include in delegated approvals")
async def delegation_stock_items(actor: SignedInUser, session: DbSession, q: str | None = None) -> dict[str, object]:
    await require_global_permission(session, actor, "delegations.manage")
    rows = await session.execute(text("""SELECT id,sku,name FROM rhv.product WHERE is_active AND is_stockable
        AND (CAST(:query AS text) IS NULL OR name ILIKE '%'||CAST(:query AS text)||'%' OR sku ILIKE '%'||CAST(:query AS text)||'%')
        ORDER BY name LIMIT 100"""), {"query": q.strip() if q else None})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/{user_id}/delegations", summary="View delegated authority")
async def list_user_delegations(user_id: UUID, actor: SignedInUser, session: DbSession) -> dict[str, list[dict[str, object]]]:
    if user_id != actor.id:
        await require_global_permission(session, actor, "delegations.manage")
    result = await session.execute(
        text("""
            SELECT d.id,d.delegator_user_id,d.delegate_user_id,d.permission_id,d.department_id,d.location_id,d.valid_from,d.valid_to,d.reason,d.all_products,
              coalesce((SELECT jsonb_agg(jsonb_build_object('id',p.id,'sku',p.sku,'name',p.name) ORDER BY p.name)
                FROM rhv.delegation_product dp JOIN rhv.product p ON p.id=dp.product_id WHERE dp.delegation_id=d.id),'[]'::jsonb) AS products
            FROM rhv.delegation d WHERE delegator_user_id=:id OR delegate_user_id=:id ORDER BY valid_from DESC
        """), {"id": user_id}
    )
    return {"delegations": [dict(row) for row in result.mappings()]}


@admin_router.post("/delegations/{delegation_id}/revoke", status_code=204, summary="End a delegation early")
async def revoke_delegation(delegation_id: UUID, actor: SignedInUser, session: DbSession) -> None:
    await require_global_permission(session, actor, "delegations.manage")
    result = await session.execute(
        text("UPDATE rhv.delegation SET valid_to=now() WHERE id=:id AND valid_to>now() RETURNING id"),
        {"id": delegation_id},
    )
    if result.first() is None:
        raise HTTPException(status_code=404, detail="Active delegation was not found.")
    await write_audit_log(session, actor.id, "delegation.revoked", "delegation", delegation_id, {})
    await session.commit()







from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, EmailStr, Field, SecretStr
from sqlalchemy import text

from app.core.security import hash_password
# DbSession = your existing dependency alias

router = APIRouter(prefix="/setup", tags=["setup"])


class BootstrapAdmin(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    email: EmailStr | None = None
    password: SecretStr = Field(min_length=12)


@router.post(
    "/bootstrap-admin",
    status_code=status.HTTP_201_CREATED,
    summary="Create the initial administrator (only works before any user exists)",
)
async def bootstrap_admin(payload: BootstrapAdmin, session: DbSession) -> dict[str, object]:
    # Serialize concurrent attempts for the rest of this transaction.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('rhv.bootstrap_admin'))"))

    exists = await session.execute(text("SELECT EXISTS(SELECT 1 FROM rhv.user_account)"))
    if exists.scalar_one():
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Bootstrap is only available before the first user account exists.",
        )

    permission_ids = (
        await session.execute(text("SELECT id FROM rhv.permission"))
    ).scalars().all()
    if not permission_ids:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No permissions are seeded. Seed rhv.permission before bootstrapping.",
        )

    role_id = (
        await session.execute(
            text("""
                INSERT INTO rhv.role(name,description)
                VALUES ('System Administrator','Initial system administrator role')
                ON CONFLICT(name) DO UPDATE SET name=EXCLUDED.name
                RETURNING id
            """)
        )
    ).scalar_one()

    user_id = (
        await session.execute(
            text("""
                INSERT INTO rhv.user_account(username,email,password_hash)
                VALUES (:username,:email,:password_hash)
                RETURNING id
            """),
            {
                "username": payload.username.strip(),
                "email": str(payload.email).lower() if payload.email else None,
                "password_hash": hash_password(payload.password.get_secret_value()),
            },
        )
    ).scalar_one()

    for permission_id in permission_ids:
        await session.execute(
            text("""
                INSERT INTO rhv.role_permission(role_id,permission_id)
                VALUES (:role,:permission) ON CONFLICT DO NOTHING
            """),
            {"role": role_id, "permission": permission_id},
        )

    await session.execute(
        text("INSERT INTO rhv.user_role_assignment(user_id,role_id) VALUES (:user,:role)"),
        {"user": user_id, "role": role_id},
    )
    await session.commit()
    return {
        "id": user_id,
        "username": payload.username.strip(),
        "granted_permissions": len(permission_ids),
    }