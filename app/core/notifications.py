# backend/app/core/notifications.py
"""Shared in-app notification helper.

Rules this file enforces for every caller:
* Notifications are written inside the caller's open transaction, BEFORE the
  caller's commit. If the action fails and rolls back, no notification exists.
* A notification can never break the action it describes: each insert runs in
  a savepoint and any failure is logged and swallowed.
* No duplicates: every notification has a dedupe_key (event + record + token +
  recipient). The column is UNIQUE, so a repeat is silently ignored.
* The person who did the action is never notified about their own action.
"""
import logging
from typing import Iterable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger(__name__)

# One place to change if the frontend routes differ.
LINKS = {
    "stock_request": "/inventory/requests/{id}",
    "workflow_task": "/tasks/{id}",
    "goods_receipt": "/procurement/receipts/{id}",
}


def link_to(kind: str, record_id: UUID) -> str:
    return LINKS[kind].format(id=record_id)


async def notify_users(
    session: AsyncSession,
    user_ids: Iterable[UUID],
    message: str,
    *,
    event: str,
    entity_type: str,
    entity_id: UUID,
    action_url: str,
    token: str | UUID | None = None,
    exclude: Iterable[UUID] = (),
) -> int:
    """Create one notification per recipient. Returns how many were new."""
    skip = set(exclude)
    created = 0
    for user_id in dict.fromkeys(user_ids):
        if user_id in skip:
            continue
        key = f"{event}:{entity_id}:{token or ''}:{user_id}"
        try:
            async with session.begin_nested():
                result = await session.execute(
                    text("""INSERT INTO rhv.notification(recipient_user_id,entity_type,entity_id,action_url,message,dedupe_key)
                        VALUES (:user,:etype,:eid,:url,:msg,:key)
                        ON CONFLICT (dedupe_key) DO NOTHING RETURNING id"""),
                    {"user": user_id, "etype": entity_type, "eid": entity_id,
                     "url": action_url, "msg": message, "key": key},
                )
                if result.first():
                    created += 1
        except Exception:  # never let a notification break the real action
            log.exception("Could not create notification %s for %s", event, user_id)
    return created


# ---------- who should be told ----------

async def users_for_employees(session: AsyncSession, employee_ids: Iterable[UUID]) -> list[UUID]:
    ids = [e for e in dict.fromkeys(employee_ids) if e is not None]
    if not ids:
        return []
    rows = await session.execute(
        text("SELECT id FROM rhv.user_account WHERE is_active AND employee_id=ANY(CAST(:ids AS uuid[]))"),
        {"ids": ids})
    return [r[0] for r in rows]


async def department_manager_users(session: AsyncSession, department_id: UUID | None) -> list[UUID]:
    if department_id is None:
        return []
    row = await session.execute(
        text("SELECT default_manager_employee_id FROM rhv.department WHERE id=:id"), {"id": department_id})
    manager = row.scalar_one_or_none()
    return await users_for_employees(session, [manager]) if manager else []


# scope modes for users_with_permission
ANY_SCOPE = "any"            # holds the permission anywhere (e.g. Store staff, scoped to a location)
DEPARTMENT_ONLY = "dept"     # holds it specifically for this department
APPLICABLE = "applicable"    # global, or scoped to this department / location (same as user_has_permission)


async def users_with_permission(
    session: AsyncSession, code: str, *, department_id: UUID | None = None,
    location_id: UUID | None = None, scope: str = APPLICABLE,
) -> list[UUID]:
    if scope == ANY_SCOPE:
        role_scope = deleg_scope = "TRUE"
    elif scope == DEPARTMENT_ONLY:
        role_scope = "ura.department_id = CAST(:dept AS uuid)"
        deleg_scope = "d.department_id = CAST(:dept AS uuid)"
    else:
        role_scope = ("(ura.department_id IS NULL OR ura.department_id = CAST(:dept AS uuid)) "
                      "AND (ura.location_id IS NULL OR ura.location_id = CAST(:loc AS uuid))")
        deleg_scope = ("(d.department_id IS NULL OR d.department_id = CAST(:dept AS uuid)) "
                       "AND (d.location_id IS NULL OR d.location_id = CAST(:loc AS uuid))")
    rows = await session.execute(text(f"""
        SELECT u.id FROM rhv.user_account u WHERE u.is_active AND (
          EXISTS (SELECT 1 FROM rhv.user_role_assignment ura
                  JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
                  JOIN rhv.role_permission rp ON rp.role_id=r.id
                  JOIN rhv.permission p ON p.id=rp.permission_id
                  WHERE ura.user_id=u.id AND p.code=:code
                    AND (ura.valid_from IS NULL OR ura.valid_from<=now())
                    AND (ura.valid_to IS NULL OR ura.valid_to>now()) AND {role_scope})
          OR EXISTS (SELECT 1 FROM rhv.delegation d JOIN rhv.permission p ON p.id=d.permission_id
                  WHERE d.delegate_user_id=u.id AND p.code=:code
                    AND d.valid_from<=now() AND d.valid_to>now() AND {deleg_scope})
        )"""), {"code": code, "dept": department_id, "loc": location_id})
    return [r[0] for r in rows]


async def users_with_role(
    session: AsyncSession, role_id: UUID, *, department_id: UUID | None = None,
    location_id: UUID | None = None,
) -> list[UUID]:
    rows = await session.execute(text("""
        SELECT DISTINCT ura.user_id FROM rhv.user_role_assignment ura
        JOIN rhv.user_account u ON u.id=ura.user_id AND u.is_active
        WHERE ura.role_id=:role
          AND (ura.valid_from IS NULL OR ura.valid_from<=now())
          AND (ura.valid_to IS NULL OR ura.valid_to>now())
          AND (ura.department_id IS NULL OR ura.department_id = CAST(:dept AS uuid))
          AND (ura.location_id IS NULL OR ura.location_id = CAST(:loc AS uuid))"""),
        {"role": role_id, "dept": department_id, "loc": location_id})
    return [r[0] for r in rows]