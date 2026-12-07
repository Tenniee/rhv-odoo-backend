from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_has_permission
from app.core.pagination import Page
from app.db.session import get_db_session

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


class ImportApprovalPolicy(BaseModel):
    model_config = {"extra": "forbid"}
    values: dict[str, bool] = Field(default_factory=dict)


@router.get("/admin/settings", summary="View supported operational settings")
async def get_settings(user: SignedInUser, session: DbSession):
    if not await user_has_permission(session, user.id, "settings.manage"):
        raise HTTPException(status_code=403, detail="You are not allowed to view system settings.")
    row = (await session.execute(text("SELECT setting_key,setting_value,updated_at FROM rhv.system_setting ORDER BY setting_key"))).mappings().all()
    return {"settings": [dict(item) for item in row]}


@router.put("/admin/settings/import-approval-policy", summary="Set manager approval requirements for imports")
async def update_import_policy(payload: ImportApprovalPolicy, user: SignedInUser, session: DbSession):
    if not await user_has_permission(session, user.id, "settings.manage"):
        raise HTTPException(status_code=403, detail="You are not allowed to change system settings.")
    supported = {"hr.employees", "store.stock_count", "pharmacy.daily_dispensing"}
    if set(payload.values) - supported:
        raise HTTPException(status_code=422, detail="Choose only a supported HR, Store or Pharmacy import type.")
    values = {key: payload.values.get(key, False) for key in sorted(supported)}
    # Approval is enabled only where a published operational_import workflow exists.
    if any(values.values()):
        exists = await session.execute(text("""SELECT EXISTS(
            SELECT 1 FROM rhv.workflow_version v JOIN rhv.workflow_definition d ON d.id=v.definition_id
            WHERE v.status='published' AND (v.trigger_key='import_batch.confirmed' OR d.code='operational_import'))"""))
        if not exists.scalar_one():
            raise HTTPException(status_code=409, detail="Publish an operational_import workflow before requiring manager approval.")
    import json
    await session.execute(text("""INSERT INTO rhv.system_setting(setting_key,setting_value,updated_by,updated_at)
        VALUES ('import_approval_policy',CAST(:value AS jsonb),:actor,now())
        ON CONFLICT(setting_key) DO UPDATE SET setting_value=EXCLUDED.setting_value,updated_by=EXCLUDED.updated_by,updated_at=now()"""),
        {"value": json.dumps(values), "actor": user.id})
    await session.execute(text("""INSERT INTO rhv.audit_log(actor_user_id,action,entity_type,entity_id,details)
        VALUES (:actor,'settings.import_approval_policy_updated','system_setting',gen_random_uuid(),CAST(:details AS jsonb))"""),
        {"actor": user.id, "details": json.dumps(values)})
    await session.commit()
    return {"setting": "import_approval_policy", "value": values, "message": "Import approval settings saved."}


async def require_audit_read(session: AsyncSession, user: CurrentUser) -> None:
    if not await user_has_permission(session, user.id, "audit.read"):
        raise HTTPException(status_code=403, detail="You are not allowed to view administration records.")


@router.get("/admin/numbering", summary="View document number sequences")
async def numbering(user: SignedInUser, session: DbSession):
    await require_audit_read(session, user)
    rows = await session.execute(text("SELECT prefix,last_value FROM rhv.document_number_counter ORDER BY prefix"))
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/admin/audit-logs", summary="Search the audit history")
async def audit_logs(
    user: SignedInUser,
    session: DbSession,
    action: str | None = None,
    entity_type: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    await require_audit_read(session, user)
    Page(limit, offset).validate()

    rows = await session.execute(
        text("""
            SELECT
                a.id,
                a.actor_user_id,
                u.username,
                a.action,
                a.entity_type,
                a.entity_id,
                a.occurred_at,
                a.details
            FROM rhv.audit_log a
            LEFT JOIN rhv.user_account u
                ON u.id = a.actor_user_id
            WHERE
                (
                    CAST(:action AS text) IS NULL
                    OR a.action = CAST(:action AS text)
                )
                AND (
                    CAST(:entity AS text) IS NULL
                    OR a.entity_type = CAST(:entity AS text)
                )
            ORDER BY a.occurred_at DESC, a.id DESC
            LIMIT :limit OFFSET :offset
        """),
        {
            "action": action,
            "entity": entity_type,
            "limit": limit,
            "offset": offset,
        },
    )

    return {
        "items": [dict(row) for row in rows.mappings()],
        "limit": limit,
        "offset": offset,
    }


@router.get("/admin/corrections", summary="Review authorised record corrections")
async def corrections(
    user: SignedInUser,
    session: DbSession,
    entity_type: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    await require_audit_read(session, user)
    Page(limit, offset).validate()

    rows = await session.execute(
        text("""
            SELECT
                c.id,
                c.entity_type,
                c.entity_id,
                c.action,
                c.previous_values,
                c.new_values,
                c.reason,
                c.actor_user_id,
                u.username,
                c.occurred_at
            FROM rhv.correction_event c
            LEFT JOIN rhv.user_account u
                ON u.id = c.actor_user_id
            WHERE (
                CAST(:entity AS text) IS NULL
                OR c.entity_type = CAST(:entity AS text)
            )
            ORDER BY c.occurred_at DESC, c.id DESC
            LIMIT :limit OFFSET :offset
        """),
        {
            "entity": entity_type,
            "limit": limit,
            "offset": offset,
        },
    )

    return {
        "items": [dict(row) for row in rows.mappings()],
        "limit": limit,
        "offset": offset,
    }


@router.get("/admin/integrations", summary="View configured external systems")
async def integrations(user: SignedInUser, session: DbSession):
    await require_audit_read(session, user)
    rows = await session.execute(text("""SELECT s.id,s.code,s.name,s.is_active,count(e.id) event_count,
        count(e.id) FILTER(WHERE e.status='failed') failed_events,
        max(e.received_at) last_event_at FROM rhv.external_system s
        LEFT JOIN rhv.integration_event e ON e.system_id=s.id GROUP BY s.id ORDER BY s.name"""))
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/admin/integrations/{integration_id}", summary="View an external system and recent events")
async def integration_detail(integration_id: UUID, user: SignedInUser, session: DbSession):
    await require_audit_read(session, user)
    system = (await session.execute(text("SELECT id,code,name,is_active FROM rhv.external_system WHERE id=:id"),
        {"id": integration_id})).mappings().first()
    if not system:
        raise HTTPException(status_code=404, detail="External system was not found.")
    events = await session.execute(text("""SELECT id,external_event_id,status,received_at,processed_at,outcome,failure_detail
        FROM rhv.integration_event WHERE system_id=:id ORDER BY received_at DESC LIMIT 50"""), {"id": integration_id})
    return {"integration": dict(system), "recent_events": [dict(row) for row in events.mappings()]}


@router.get("/admin/imports/{import_id}", summary="Review an employee import batch")
async def import_detail(import_id: UUID, user: SignedInUser, session: DbSession):
    if not await user_has_permission(session, user.id, "employees.manage"):
        raise HTTPException(status_code=403, detail="You are not allowed to review employee imports.")
    batch = (await session.execute(text("SELECT * FROM rhv.employee_import_batch WHERE id=:id"),
        {"id": import_id})).mappings().first()
    if not batch:
        raise HTTPException(status_code=404, detail="Employee import was not found.")
    rows = await session.execute(text("""SELECT row_number,raw_data,validation_errors,matched_employee_id
        FROM rhv.employee_import_row WHERE batch_id=:id ORDER BY row_number"""), {"id": import_id})
    return {"batch": dict(batch), "rows": [dict(row) for row in rows.mappings()]}


@router.get("/admin/system/status", summary="Check API database readiness")
async def system_status(user: SignedInUser, session: DbSession):
    await require_audit_read(session, user)
    await session.execute(text("SELECT 1"))
    return {"api": "available", "database": "available"}