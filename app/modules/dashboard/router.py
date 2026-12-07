from typing import Annotated
from datetime import date, datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, get_permission_department_scope, user_has_permission
from app.core.pagination import Page, parse_date_range
from app.db.session import get_db_session
from app.modules.workflows.service import can_user_act_on_task

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def _my_actionable_workflow_tasks(
    session: AsyncSession, user: CurrentUser, status: str | None = None,
) -> list[dict[str, object]]:
    result = await session.execute(text("""SELECT t.id AS task_id,t.status,t.status AS task_status,t.due_at,
            t.assignee_user_id,t.step_id,t.instance_id,i.id AS workflow_instance_id,
            i.entity_type,i.entity_id,i.status AS record_status,s.step_key,s.step_order,
            s.approver_role_id,p.code AS required_permission
        FROM rhv.workflow_task t
        JOIN rhv.workflow_instance i ON i.id=t.instance_id
        JOIN rhv.workflow_step s ON s.id=t.step_id AND s.version_id=i.version_id
        LEFT JOIN rhv.permission p ON p.id=s.required_permission_id
        WHERE (CAST(:status AS text) IS NULL OR t.status::text = CAST(:status AS text))
          AND (t.assignee_user_id=:user OR t.assignee_user_id IS NULL)
        ORDER BY t.due_at NULLS LAST,t.id DESC"""), {"status": status, "user": user.id})
    tasks: list[dict[str, object]] = []
    for row in result.mappings():
        if await can_user_act_on_task(session, user.id, row):
            tasks.append(dict(row))
    return tasks


@router.get("/search", summary="Find a record by number, name or reference")
async def search_records(
    user: SignedInUser, session: DbSession, q: str = Query(min_length=2, max_length=120),
    limit: int = Query(default=8, ge=1, le=20),
) -> dict[str, list[dict[str, object]]]:
    needle = q.strip()
    if len(needle) < 2:
        raise HTTPException(status_code=422, detail="Enter at least two characters to search.")
    results: list[dict[str, object]] = []
    if await user_has_permission(session, user.id, "catalogue.read"):
        products = await session.execute(text("""SELECT id AS record_id,'product' AS record_type,coalesce(sku||' · ','')||name AS label
            FROM rhv.product WHERE is_active AND (name ILIKE '%'||:q||'%' OR sku ILIKE '%'||:q||'%') ORDER BY name LIMIT :limit"""), {"q": needle, "limit": limit})
        results.extend(dict(row) for row in products.mappings())
        suppliers = await session.execute(text("""SELECT id AS record_id,'supplier' AS record_type,code||' · '||name AS label
            FROM rhv.supplier WHERE name ILIKE '%'||:q||'%' OR code ILIKE '%'||:q||'%' ORDER BY name LIMIT :limit"""), {"q": needle, "limit": limit})
        results.extend(dict(row) for row in suppliers.mappings())
    department_scope = await get_permission_department_scope(session, user.id, "employees.read")
    if department_scope is None or department_scope:
        employees = await session.execute(text("""SELECT e.id AS record_id,'employee' AS record_type,
            e.employee_no||' · '||e.first_name||' '||e.last_name AS label
            FROM rhv.employee e WHERE (:global_scope OR e.department_id=ANY(CAST(:scope AS uuid[])))
              AND (e.employee_no ILIKE '%'||:q||'%' OR e.first_name ILIKE '%'||:q||'%' OR e.last_name ILIKE '%'||:q||'%')
            ORDER BY e.last_name,e.first_name LIMIT :limit"""), {"global_scope": department_scope is None,
                "scope": department_scope or [], "q": needle, "limit": limit})
        results.extend(dict(row) for row in employees.mappings())
    request_scope = await get_permission_department_scope(session, user.id, "stock_requests.read")
    if request_scope is None or request_scope:
        requests = await session.execute(text("""SELECT r.id AS record_id,'stock_request' AS record_type,
            r.request_no||' · '||d.name AS label FROM rhv.stock_request r JOIN rhv.department d ON d.id=r.department_id
            WHERE (:global_scope OR r.department_id=ANY(CAST(:scope AS uuid[]))) AND r.request_no ILIKE '%'||:q||'%'
            ORDER BY r.requested_at DESC LIMIT :limit"""), {"global_scope": request_scope is None,
                "scope": request_scope or [], "q": needle, "limit": limit})
        results.extend(dict(row) for row in requests.mappings())
    return {"results": results[:limit * 4]}


@router.get("/activity", summary="View authorised audit history")
async def activity_history(
    user: SignedInUser, session: DbSession, start_date: date | None = None, end_date: date | None = None,
    limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    Page(limit, offset).validate()
    if not await user_has_permission(session, user.id, "audit.read"):
        raise HTTPException(status_code=403, detail="You are not allowed to view audit history.")
    parse_date_range(start_date, end_date)
    result = await session.execute(text("""SELECT id,actor_user_id,action,entity_type,entity_id,occurred_at,details
        FROM rhv.audit_log WHERE (:start_date IS NULL OR occurred_at>=:start_date)
          AND (:end_date IS NULL OR occurred_at<(CAST(:end_date AS date)+1))
        ORDER BY occurred_at DESC,id DESC LIMIT :limit OFFSET :offset"""),
        {"start_date": start_date, "end_date": end_date, "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.get("/dashboard/summary", summary="See what needs attention")
async def dashboard_summary(user: SignedInUser, session: DbSession) -> dict[str, int]:
    pending = await _my_actionable_workflow_tasks(session, user, "pending")
    unread = await session.execute(
        text("SELECT count(*) FROM rhv.notification WHERE recipient_user_id=:user AND read_at IS NULL"),
        {"user": user.id},
    )
    return {"pending_tasks": len(pending), "unread_notifications": unread.scalar_one()}


@router.get("/dashboard", summary="Open my home summary")
async def dashboard(user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await dashboard_summary(user, session)


@router.get("/dashboard/recent-activity", summary="See my recent activity")
async def recent_activity(
    user: SignedInUser, session: DbSession, limit: int = Query(default=10, ge=1, le=50)
) -> dict[str, list[dict[str, object]]]:
    result = await session.execute(
        text("""
            SELECT id,event_type,entity_type,entity_id,payload,created_at
            FROM rhv.activity_event WHERE actor_user_id=:user
            ORDER BY created_at DESC LIMIT :limit
        """), {"user": user.id, "limit": limit}
    )
    return {"items": [dict(row) for row in result.mappings()]}


@router.get("/tasks/my", summary="See tasks assigned to me")
async def my_tasks(
    user: SignedInUser,
    session: DbSession,
    status_filter: str | None = Query(default="pending", alias="status"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    Page(limit, offset).validate()
    if status_filter not in {None, "pending", "approved", "rejected", "cancelled", "completed", "skipped"}:
        raise HTTPException(status_code=422, detail="Choose a valid task status.")
    tasks = await _my_actionable_workflow_tasks(session, user, status_filter)
    visible = [{key: value for key, value in task.items()
                if key not in {"status", "assignee_user_id", "approver_role_id", "required_permission"}}
               for task in tasks]
    return {"tasks": visible[offset:offset + limit], "limit": limit, "offset": offset}


@router.get("/tasks/my/counts", summary="Count my pending and overdue tasks")
async def my_task_counts(user: SignedInUser, session: DbSession) -> dict[str, int]:
    now = datetime.now(timezone.utc)
    tasks = await _my_actionable_workflow_tasks(session, user, "pending")
    completed = await session.scalar(text("""SELECT count(DISTINCT t.id)
        FROM rhv.workflow_task t LEFT JOIN rhv.workflow_action a ON a.task_id=t.id AND a.actor_user_id=:user
        WHERE t.status IN ('approved','rejected','completed','skipped')
          AND (t.assignee_user_id=:user OR a.actor_user_id=:user)"""), {"user": user.id})
    return {
        "pending": len(tasks),
        "overdue": sum(task["due_at"] is not None and task["due_at"] < now for task in tasks),
        "completed": int(completed or 0),
    }


@router.get("/tasks/{task_id}", summary="View a task and its linked record")
async def get_task(task_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    result = await session.execute(
        text("""
            SELECT t.id AS task_id,t.status AS task_status,t.due_at,t.assignee_user_id,
                   i.id AS workflow_instance_id,i.entity_type,i.entity_id,i.status AS workflow_status,
                   s.step_key,s.step_order,s.approver_role_id,p.code AS required_permission
            FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id
            JOIN rhv.workflow_step s ON s.id=t.step_id AND s.version_id=i.version_id
            LEFT JOIN rhv.permission p ON p.id=s.required_permission_id
            WHERE t.id=:id AND (t.assignee_user_id=:user OR t.assignee_user_id IS NULL)
        """), {"id": task_id, "user": user.id}
    )
    row = result.mappings().first()
    if row is None or not await can_user_act_on_task(session, user.id, row):
        raise HTTPException(status_code=404, detail="That task was not found in your task list.")
    return {key: value for key, value in dict(row).items()
            if key not in {"assignee_user_id", "approver_role_id", "required_permission"}}


@router.get("/notifications", summary="See my notifications")
async def list_notifications(
    user: SignedInUser,
    session: DbSession,
    unread_only: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    Page(limit, offset).validate()
    result = await session.execute(
        text("""
            SELECT id,entity_type,entity_id,action_url,message,created_at,read_at
            FROM rhv.notification
            WHERE recipient_user_id=:user AND (NOT :unread OR read_at IS NULL)
            ORDER BY created_at DESC LIMIT :limit OFFSET :offset
        """), {"user": user.id, "unread": unread_only, "limit": limit, "offset": offset}
    )
    return {"notifications": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.post("/notifications/{notification_id}/read", status_code=204, summary="Mark a notification as read")
async def mark_notification_read(notification_id: UUID, user: SignedInUser, session: DbSession) -> None:
    result = await session.execute(
        text("UPDATE rhv.notification SET read_at=coalesce(read_at,now()) WHERE id=:id AND recipient_user_id=:user RETURNING id"),
        {"id": notification_id, "user": user.id},
    )
    if result.first() is None:
        raise HTTPException(status_code=404, detail="Notification was not found.")
    await session.commit()


@router.post("/notifications/read-all", summary="Mark all my notifications as read")
async def mark_all_notifications_read(user: SignedInUser, session: DbSession) -> dict[str, int]:
    result = await session.execute(
        text("UPDATE rhv.notification SET read_at=now() WHERE recipient_user_id=:user AND read_at IS NULL"),
        {"user": user.id},
    )
    await session.commit()
    return {"updated": result.rowcount or 0}

