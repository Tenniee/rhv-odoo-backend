# backend/app/modules/workflows/service.py
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import is_system_administrator, user_has_permission
from app.core.delegation_scope import stock_request_items_in_delegation_scope
from app.core.notifications import ANY_SCOPE, link_to, notify_users, users_for_employees, users_with_permission, users_with_role
from app.core.services import write_audit_log
from app.modules.finance.posting import post_supplier_bill, post_expense_entry

# Entity types whose status column is set to 'approved' / 'rejected' when a workflow finishes.
ENTITY_TABLES = {
    "stock_request": "stock_request",
    "purchase_request": "purchase_request",
    "purchase_order": "purchase_order",
    "goods_receipt": "goods_receipt",
    "supplier_bill": "supplier_bill",
    "expense_entry": "expense_entry",
    "leave_request": "leave_request",
    "stock_count": "stock_count",
    "stock_adjustment": "stock_adjustment",
    "stock_transfer": "stock_transfer",
    "pharmacy_return": "pharmacy_return",
    "import_batch": "import_batch",
}

# How to find the department/location an entity belongs to, so role and permission checks can be scoped.
ENTITY_SCOPE_QUERIES = {
    "stock_request": "SELECT department_id,NULL::uuid AS location_id FROM rhv.stock_request WHERE id=:id",
    "purchase_request": "SELECT department_id,NULL::uuid AS location_id FROM rhv.purchase_request WHERE id=:id",
    "leave_request": "SELECT e.department_id,NULL::uuid AS location_id FROM rhv.leave_request r JOIN rhv.employee e ON e.id=r.employee_id WHERE r.id=:id",
    "goods_receipt": "SELECT l.owner_department_id AS department_id,g.destination_location_id AS location_id FROM rhv.goods_receipt g JOIN rhv.storage_location l ON l.id=g.destination_location_id WHERE g.id=:id",
    "purchase_order": "SELECT NULL::uuid AS department_id,NULL::uuid AS location_id WHERE EXISTS(SELECT 1 FROM rhv.purchase_order WHERE id=:id)",
    "supplier_bill": "SELECT NULL::uuid AS department_id,NULL::uuid AS location_id WHERE EXISTS(SELECT 1 FROM rhv.supplier_bill WHERE id=:id)",
    "expense_entry": "SELECT department_id,NULL::uuid AS location_id FROM rhv.expense_entry WHERE id=:id",
    "stock_adjustment": "SELECT l.owner_department_id AS department_id,a.location_id FROM rhv.stock_adjustment a JOIN rhv.storage_location l ON l.id=a.location_id WHERE a.id=:id",
    "stock_count": "SELECT l.owner_department_id AS department_id,c.location_id FROM rhv.stock_count c JOIN rhv.storage_location l ON l.id=c.location_id WHERE c.id=:id",
    "pharmacy_issue": "SELECT l.owner_department_id AS department_id,i.location_id FROM rhv.pharmacy_issue i JOIN rhv.storage_location l ON l.id=i.location_id WHERE i.id=:id",
    "pharmacy_return": "SELECT l.owner_department_id AS department_id,i.location_id FROM rhv.pharmacy_return r JOIN rhv.pharmacy_issue i ON i.id=r.issue_id JOIN rhv.storage_location l ON l.id=i.location_id WHERE r.id=:id",
    "import_batch": "SELECT l.owner_department_id AS department_id,b.location_id FROM rhv.import_batch b LEFT JOIN rhv.storage_location l ON l.id=b.location_id WHERE b.id=:id",
}


ENTITY_NUMBER_QUERIES = {
    "stock_request": ("Stock request", "SELECT request_no FROM rhv.stock_request WHERE id=:id"),
    "purchase_request": ("Purchase request", "SELECT request_no FROM rhv.purchase_request WHERE id=:id"),
    "goods_receipt": ("Goods receipt", "SELECT receipt_no FROM rhv.goods_receipt WHERE id=:id"),
}


async def task_scope(session: AsyncSession, entity_type: str, entity_id: UUID):
    if entity_type not in ENTITY_SCOPE_QUERIES:
        return None, None
    record = await session.execute(text(ENTITY_SCOPE_QUERIES[entity_type]), {"id": entity_id})
    scope = record.mappings().first()
    return (scope["department_id"], scope["location_id"]) if scope else (None, None)


async def describe_entity(session: AsyncSession, entity_type: str, entity_id: UUID) -> str:
    if entity_type in ENTITY_NUMBER_QUERIES:
        label, query = ENTITY_NUMBER_QUERIES[entity_type]
        number = (await session.execute(text(query), {"id": entity_id})).scalar_one_or_none()
        if number:
            return f"{label} {number}"
    return entity_type.replace("_", " ").capitalize()


async def notify_task_assigned(
    session: AsyncSession, task_id: UUID, *, entity_type: str, entity_id: UUID,
    approver_role_id: UUID | None, required_permission: str | None,
    assignee_user_id: UUID | None = None, exclude=(), event: str = "workflow_task.assigned",
) -> int:
    """Tell the person (or everyone eligible) that a task now needs them."""
    if assignee_user_id is not None:
        people = [assignee_user_id]
    else:
        department_id, location_id = await task_scope(session, entity_type, entity_id)
        people = []
        if approver_role_id is not None:
            people += await users_with_role(session, approver_role_id, department_id=department_id, location_id=location_id)
        if required_permission:
            people += await users_with_permission(session, required_permission, department_id=department_id, location_id=location_id)
    if entity_type == "stock_request":
        candidate_task={"assignee_user_id":assignee_user_id,"entity_type":entity_type,"entity_id":entity_id,
            "approver_role_id":approver_role_id,"required_permission":required_permission}
        eligible=[]
        for person in dict.fromkeys(people):
            if await can_user_act_on_task(session,person,candidate_task):
                eligible.append(person)
        people=eligible
    what = await describe_entity(session, entity_type, entity_id)
    return await notify_users(session, people, f"{what} needs your approval.", event=event,
        entity_type=entity_type, entity_id=entity_id,
        action_url=link_to("workflow_task", task_id), token=task_id, exclude=exclude)


async def start_workflow_for_trigger(
    session: AsyncSession, trigger_key: str, entity_type: str, entity_id: UUID
) -> UUID | None:
    """Start the published workflow whose trigger_key matches an event.

    Runs inside the caller's transaction (no commit here) so the request and its
    workflow are saved together. Returns the new instance id, or None when no
    published workflow is configured for this trigger, so the caller decides
    what "no workflow" means (usually: skip approval).
    """
    workflow = (await session.execute(text("""SELECT v.id AS version_id,s.id AS step_id,
            s.approver_role_id,p.code AS required_permission
        FROM rhv.workflow_version v
        JOIN rhv.workflow_definition d ON d.id=v.definition_id AND d.is_active
        JOIN rhv.workflow_step s ON s.version_id=v.id
        LEFT JOIN rhv.permission p ON p.id=s.required_permission_id
        WHERE v.status='published' AND v.trigger_key=:trigger
        ORDER BY v.published_at DESC,s.step_order LIMIT 1"""), {"trigger": trigger_key})).mappings().first()
    if workflow is None:
        return None
    instance_id = (await session.execute(text("""INSERT INTO rhv.workflow_instance
        (version_id,entity_type,entity_id,status) VALUES (:version,:type,:entity,'active') RETURNING id"""),
        {"version": workflow["version_id"], "type": entity_type, "entity": entity_id})).scalar_one()
    task_id = (await session.execute(text("""INSERT INTO rhv.workflow_task(instance_id,step_id,version_id,status)
        VALUES (:instance,:step,:version,'pending') RETURNING id"""),
        {"instance": instance_id, "step": workflow["step_id"], "version": workflow["version_id"]})).scalar_one()
    await notify_task_assigned(session, task_id, entity_type=entity_type, entity_id=entity_id,
        approver_role_id=workflow["approver_role_id"], required_permission=workflow["required_permission"])
    return instance_id


async def has_active_workflow(session: AsyncSession, entity_type: str, entity_id: UUID) -> bool:
    """True while a workflow is still waiting on approvers for this record."""
    return bool(await session.scalar(text("""SELECT EXISTS(SELECT 1 FROM rhv.workflow_instance
        WHERE entity_type=:type AND entity_id=:id AND status='active')"""),
        {"type": entity_type, "id": entity_id}))


async def can_user_act_on_task(
    session: AsyncSession, user_id: UUID, task: Any
) -> bool:
    if await is_system_administrator(session, user_id):
        return True
    if task["assignee_user_id"] is not None:
        if task["assignee_user_id"] != user_id:
            return False
        if task["entity_type"] == "stock_request" and task.get("required_permission") == "stock_requests.approve":
            return await stock_request_items_in_delegation_scope(session,user_id,task["entity_id"])
        return True
    department_id, location_id = await task_scope(session, task["entity_type"], task["entity_id"])
    role_id = task.get("approver_role_id")
    if role_id is not None:
        role_check = await session.execute(text("""SELECT EXISTS(SELECT 1 FROM rhv.user_role_assignment
            WHERE user_id=:user AND role_id=:role AND (department_id IS NULL OR department_id=:department)
              AND (location_id IS NULL OR location_id=:location)
              AND (valid_from IS NULL OR valid_from<=now()) AND (valid_to IS NULL OR valid_to>now()))"""),
            {"user": user_id, "role": role_id, "department": department_id, "location": location_id})
        if role_check.scalar_one():
            return True
    permission_code = task.get("required_permission")
    if permission_code:
        allowed=await user_has_permission(session, user_id, permission_code, department_id=department_id, location_id=location_id)
        if allowed and task["entity_type"] == "stock_request" and permission_code == "stock_requests.approve":
            return await stock_request_items_in_delegation_scope(session,user_id,task["entity_id"])
        return allowed
    return False


async def notify_new_task(session: AsyncSession, new_task_id: UUID, step_id: UUID, task, actor_id: UUID, event: str):
    step = (await session.execute(text("""SELECT s.approver_role_id,p.code AS required_permission FROM rhv.workflow_step s
        LEFT JOIN rhv.permission p ON p.id=s.required_permission_id WHERE s.id=:id"""), {"id": step_id})).mappings().first()
    if step:
        await notify_task_assigned(session, new_task_id, entity_type=task["entity_type"], entity_id=task["entity_id"],
            approver_role_id=step["approver_role_id"], required_permission=step["required_permission"],
            exclude=[actor_id], event=event)


async def notify_stock_request_outcome(session: AsyncSession, request_id: UUID, actor_id: UUID, approved: bool) -> None:
    request = (await session.execute(text("""SELECT r.id,r.request_no,r.requested_by,d.name AS department_name
        FROM rhv.stock_request r JOIN rhv.department d ON d.id=r.department_id WHERE r.id=:id"""),
        {"id": request_id})).mappings().first()
    if request is None:
        return
    requester = await users_for_employees(session, [request["requested_by"]])
    if approved:
        await notify_users(session, requester,
            f"Your stock request {request['request_no']} was approved and is waiting for Store to prepare the items.",
            event="stock_request.workflow_approved", entity_type="stock_request", entity_id=request_id,
            action_url=link_to("stock_request", request_id), exclude=[actor_id])
        store = await users_with_permission(session, "inventory.issues.post", scope=ANY_SCOPE)
        await notify_users(session, store,
            f"Stock request {request['request_no']} from {request['department_name']} was approved. Please prepare the items.",
            event="stock_request.ready_to_fulfil", entity_type="stock_request", entity_id=request_id,
            action_url=link_to("stock_request", request_id), exclude=[actor_id])
    else:
        await notify_users(session, requester,
            f"Your stock request {request['request_no']} was not approved. Open it to see the approver’s reason.",
            event="stock_request.workflow_rejected", entity_type="stock_request", entity_id=request_id,
            action_url=link_to("stock_request", request_id), exclude=[actor_id])


async def act_on_task(
    session: AsyncSession,
    actor_id: UUID,
    task_id: UUID,
    action: str,
    *,
    comment: str | None = None,
    idempotency_key: str,
) -> dict[str, Any]:
    prior = await session.execute(text("""SELECT a.task_id,a.actor_user_id,a.action,t.status
        FROM rhv.workflow_action a JOIN rhv.workflow_task t ON t.id=a.task_id
        WHERE a.idempotency_key=:key"""), {"key": idempotency_key})
    prior_row = prior.mappings().first()
    if prior_row:
        if prior_row["task_id"] != task_id or prior_row["actor_user_id"] != actor_id or prior_row["action"] != action:
            raise HTTPException(status_code=409, detail="This Idempotency-Key was already used for another workflow action.")
        return {"task_id": task_id, "status": prior_row["status"], "action": action}

    result = await session.execute(text("""SELECT t.id,t.status,t.assignee_user_id,t.instance_id,t.step_id,
        i.version_id,i.entity_type,i.entity_id,i.status AS instance_status,s.step_order,
        s.approver_role_id,p.code AS required_permission
        FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id
        JOIN rhv.workflow_step s ON s.id=t.step_id AND s.version_id=i.version_id
        LEFT JOIN rhv.permission p ON p.id=s.required_permission_id
        WHERE t.id=:id FOR UPDATE OF t,i"""), {"id": task_id})
    task = result.mappings().first()
    if task is None:
        raise HTTPException(status_code=404, detail="Workflow task was not found.")
    if task["status"] != "pending" or task["instance_status"] != "active":
        raise HTTPException(status_code=409, detail="This task has already been handled.")
    if task["assignee_user_id"] is not None and task["assignee_user_id"] != actor_id:
        raise HTTPException(status_code=403, detail="This task is assigned to another person.")

    if not await can_user_act_on_task(session, actor_id, task):
        raise HTTPException(status_code=403, detail="You are not authorised to take this workflow action.")

    try:
        await session.execute(text("""INSERT INTO rhv.workflow_action(task_id,actor_user_id,action,comment,idempotency_key)
            VALUES (:task,:actor,:action,:comment,:key)"""),
            {"task": task_id, "actor": actor_id, "action": action, "comment": comment, "key": idempotency_key})
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="This workflow action was already recorded.") from exc

    # workflow_task_status_ck has no 'returned' value, so a returned task is closed as 'cancelled'
    # (the workflow_action row still records that it was a return).
    task_status = "approved" if action == "approve" else "rejected" if action == "reject" else "cancelled"
    await session.execute(text("UPDATE rhv.workflow_task SET status=:status,completed_at=now() WHERE id=:id"),
                          {"status": task_status, "id": task_id})
    next_action = "completed"
    if action == "return":
        previous = await session.execute(text("""SELECT id FROM rhv.workflow_step WHERE version_id=:version
            AND step_order<:order ORDER BY step_order DESC LIMIT 1"""),
            {"version": task["version_id"], "order": task["step_order"]})
        previous_step = previous.scalar_one_or_none()
        if previous_step is None:
            raise HTTPException(status_code=409, detail="This is the first workflow step and cannot be returned to a previous approver.")
        new_task = (await session.execute(text("""INSERT INTO rhv.workflow_task(instance_id,step_id,version_id,status)
            VALUES (:instance,:step,:version,'pending') RETURNING id"""),
            {"instance": task["instance_id"], "step": previous_step, "version": task["version_id"]})).scalar_one()
        next_action = "returned_to_previous_approver"
        await notify_new_task(session, new_task, previous_step, task, actor_id, "workflow_task.returned")
    elif action == "approve":
        following = await session.execute(text("""SELECT id FROM rhv.workflow_step WHERE version_id=:version
            AND step_order>:order ORDER BY step_order LIMIT 1"""),
            {"version": task["version_id"], "order": task["step_order"]})
        next_step = following.scalar_one_or_none()
        if next_step:
            new_task = (await session.execute(text("""INSERT INTO rhv.workflow_task(instance_id,step_id,version_id,status)
                VALUES (:instance,:step,:version,'pending') RETURNING id"""),
                {"instance": task["instance_id"], "step": next_step, "version": task["version_id"]})).scalar_one()
            next_action = "waiting_for_next_approver"
            await notify_new_task(session, new_task, next_step, task, actor_id, "workflow_task.assigned")
        else:
            await session.execute(text("UPDATE rhv.workflow_instance SET status='completed',completed_at=now() WHERE id=:id"),
                                  {"id": task["instance_id"]})
            # Entity-specific work that must happen when the LAST approval is given.
            if task["entity_type"] == "stock_request":
                # Approving a stock request approves every line at the requested quantity.
                await session.execute(text("""UPDATE rhv.stock_request_line
                    SET approved_qty=requested_qty WHERE request_id=:id"""), {"id": task["entity_id"]})
            if task["entity_type"] == "leave_request":
                leave = (await session.execute(text("""SELECT entitlement_id,requested_amount
                    FROM rhv.leave_request WHERE id=:id FOR UPDATE"""), {"id": task["entity_id"]})).mappings().first()
                if leave is None:
                    raise HTTPException(status_code=409, detail="The leave request no longer exists.")
                try:
                    await session.execute(text("SELECT rhv.apply_leave_deduction(:entitlement,:request,:amount,:key,:actor)"),
                        {"entitlement": leave["entitlement_id"], "request": task["entity_id"],
                         "amount": leave["requested_amount"], "key": f"workflow-leave:{task['instance_id']}",
                         "actor": actor_id})
                except DBAPIError as exc:
                    raise HTTPException(status_code=409, detail="The leave balance is no longer sufficient to approve this request.") from exc
            if task["entity_type"] == "stock_adjustment":
                await session.execute(text("UPDATE rhv.stock_adjustment SET approved_by=:actor WHERE id=:id"),
                    {"actor": actor_id, "id": task["entity_id"]})
            # Then mark the record itself approved (import_batch included).
            table = ENTITY_TABLES.get(task["entity_type"])
            if table:
                await session.execute(text(f"UPDATE rhv.{table} SET status='approved' WHERE id=:id"), {"id": task["entity_id"]})
            if task["entity_type"] == "stock_request":
                await notify_stock_request_outcome(session, task["entity_id"], actor_id, True)
            # Create the accounting journal in the same transaction as the final
            # workflow approval so a failed posting cannot leave a false approval.
            if task["entity_type"] == "supplier_bill":
                await post_supplier_bill(session, actor_id, task["entity_id"])
            elif task["entity_type"] == "expense_entry":
                await post_expense_entry(session, actor_id, task["entity_id"])
    else:
        await session.execute(text("UPDATE rhv.workflow_instance SET status='rejected',completed_at=now() WHERE id=:id"),
                              {"id": task["instance_id"]})
        table = ENTITY_TABLES.get(task["entity_type"])
        if table:
            await session.execute(text(f"UPDATE rhv.{table} SET status='rejected' WHERE id=:id"), {"id": task["entity_id"]})
        if task["entity_type"] == "stock_request":
            await notify_stock_request_outcome(session, task["entity_id"], actor_id, False)

    await write_audit_log(session, actor_id, f"workflow_task.{action}", "workflow_instance",
                          task["instance_id"], {"task_id": task_id, "comment": comment})
    await session.commit()
    return {"task_id": task_id, "status": task_status, "next_action": next_action}
