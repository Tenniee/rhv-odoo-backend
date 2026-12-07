# backend/app/modules/inventory/request_router.py
from typing import Annotated
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (CurrentUser, get_current_user, get_permission_department_scope,
    get_permission_location_scope, user_can_use_location, user_has_permission)
from app.core.delegation_scope import stock_request_items_in_delegation_scope
from app.core.notifications import (ANY_SCOPE, DEPARTMENT_ONLY, department_manager_users, link_to,
    notify_users, users_for_employees, users_with_permission)
from app.core.pagination import Page
from app.core.services import create_document_number, validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.inventory.request_schemas import (StockRequestApproval, StockRequestDecision,
    StockRequestFulfilment, StockRequestLinesReplace, StockRequestPatch)
from app.modules.inventory.schemas import MovementCreate, MovementLineInput
from app.modules.inventory.service import create_movement, post_movement
from app.modules.workflows.service import has_active_workflow, start_workflow_for_trigger

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def scoped_request(request_id: UUID, user: CurrentUser, session: AsyncSession, permission: str, lock: bool = False):
    result = await session.execute(text("SELECT id,request_no,department_id,requested_by,status,requested_at FROM rhv.stock_request WHERE id=:id" + (" FOR UPDATE" if lock else "")), {"id": request_id})
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Stock request was not found.")
    if not await user_has_permission(session, user.id, permission, department_id=row["department_id"]):
        raise HTTPException(status_code=403, detail="You cannot access this department's request.")
    return dict(row)


async def request_context(session: AsyncSession, request: dict):
    """Department name and requester account for notification wording."""
    row = (await session.execute(text("SELECT name FROM rhv.department WHERE id=:id"), {"id": request["department_id"]})).scalar_one_or_none()
    requester = await users_for_employees(session, [request["requested_by"]])
    return row or "a department", requester


async def notify_approvers_needed(session: AsyncSession, request: dict, actor: CurrentUser):
    """Department manager plus people approved for this department."""
    department, _ = await request_context(session, request)
    people = await department_manager_users(session, request["department_id"])
    people += await users_with_permission(session, "stock_requests.approve",
        department_id=request["department_id"], scope=DEPARTMENT_ONLY)
    eligible=[]
    for person in dict.fromkeys(people):
        if await stock_request_items_in_delegation_scope(session,person,request["id"]):
            eligible.append(person)
    await notify_users(session, eligible,
        f"Stock request {request['request_no']} from {department} needs your approval.",
        event="stock_request.needs_approval", entity_type="stock_request", entity_id=request["id"],
        action_url=link_to("stock_request", request["id"]), exclude=[actor.id])


async def notify_store_to_fulfil(session: AsyncSession, request: dict, actor: CurrentUser):
    department, _ = await request_context(session, request)
    store = await users_with_permission(session, "inventory.issues.post", scope=ANY_SCOPE)
    await notify_users(session, store,
        f"Stock request {request['request_no']} from {department} is approved. Please supply the items.",
        event="stock_request.ready_to_fulfil", entity_type="stock_request", entity_id=request["id"],
        action_url=link_to("stock_request", request["id"]), exclude=[actor.id])


async def notify_requester(session: AsyncSession, request: dict, actor: CurrentUser, message: str, event: str, token=None):
    _, requester = await request_context(session, request)
    await notify_users(session, requester, message, event=event, entity_type="stock_request",
        entity_id=request["id"], action_url=link_to("stock_request", request["id"]),
        token=token, exclude=[actor.id])


@router.get("/stock-requests", summary="List requests I am allowed to see")
async def list_stock_requests(user: SignedInUser, session: DbSession, status_filter: str | None = Query(default=None, alias="status"),
    department_id: UUID | None = None, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    Page(limit, offset).validate()
    scope = await get_permission_department_scope(session, user.id, "stock_requests.read")
    if scope == [] and not await user_has_permission(session, user.id, "stock_requests.read"):
        raise HTTPException(status_code=403, detail="You are not allowed to view stock requests.")
    if department_id and scope is not None and department_id not in scope:
        raise HTTPException(status_code=403, detail="You cannot view requests from that department.")
    result = await session.execute(text("""SELECT r.id,r.request_no,r.department_id,d.name AS department_name,r.requested_by,
        e.first_name||' '||e.last_name AS requester_name,r.status,r.requested_at,count(l.id) AS line_count
        FROM rhv.stock_request r JOIN rhv.department d ON d.id=r.department_id
        JOIN rhv.employee e ON e.id=r.requested_by LEFT JOIN rhv.stock_request_line l ON l.request_id=r.id
        WHERE (:global_scope OR r.department_id = ANY(CAST(:scope AS uuid[])))
        AND (
            CAST(:department AS uuid) IS NULL
            OR r.department_id = CAST(:department AS uuid)
        )
        AND (
            CAST(:status AS text) IS NULL
            OR r.status = CAST(:status AS text)
        )
        GROUP BY r.id,d.name,e.first_name,e.last_name ORDER BY r.requested_at DESC
        LIMIT :limit OFFSET :offset"""), {"global_scope":scope is None,"scope":scope or [],"department":department_id,
        "status":status_filter,"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in result.mappings()],"limit":limit,"offset":offset}


@router.post("/stock-requests", status_code=201, summary="Start a stock request")
async def start_stock_request(user: SignedInUser, session: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    key = validate_idempotency_key(idempotency_key)
    if not user.employee_id:
        raise HTTPException(status_code=422, detail="Your account must be linked to an employee before you can request supplies.")
    employee = await session.execute(text("SELECT department_id FROM rhv.employee WHERE id=:id AND is_active"), {"id":user.employee_id})
    department_id = employee.scalar_one_or_none()
    if department_id is None:
        raise HTTPException(status_code=422, detail="Your employee record needs an active department before you can request supplies.")
    if not await user_has_permission(session,user.id,"stock_requests.create",department_id=department_id):
        raise HTTPException(status_code=403,detail="You are not allowed to request supplies for this department.")
    existing = await session.execute(text("SELECT id,request_no,department_id,requested_by,status,requested_at FROM rhv.stock_request WHERE idempotency_key=:key"), {"key":key})
    row = existing.mappings().first()
    if row:
        if row["requested_by"] != user.employee_id:
            raise HTTPException(status_code=409,detail="This Idempotency-Key belongs to a different request.")
        return dict(row)
    number = await create_document_number(session,"SR")
    result = await session.execute(text("""INSERT INTO rhv.stock_request(request_no,department_id,requested_by,idempotency_key)
        VALUES (:number,:department,:employee,:key) RETURNING id,request_no,department_id,requested_by,status,requested_at"""),
        {"number":number,"department":department_id,"employee":user.employee_id,"key":key})
    request = dict(result.mappings().one())
    await write_audit_log(session,user.id,"stock_request.created","stock_request",request["id"])
    await session.commit();return request


@router.get("/stock-requests/{request_id}", summary="View request status and details")
async def get_stock_request(request_id:UUID,user:SignedInUser,session:DbSession):
    request = await scoped_request(request_id,user,session,"stock_requests.read")
    result=await session.execute(text("""SELECT l.id,l.product_id,p.name AS product_name,l.free_text_description,l.unit_id,u.code AS unit_code,
        l.requested_qty,l.approved_qty,l.issued_qty,l.cancelled_qty FROM rhv.stock_request_line l
        LEFT JOIN rhv.product p ON p.id=l.product_id JOIN rhv.unit_of_measure u ON u.id=l.unit_id
        WHERE l.request_id=:id ORDER BY p.name,l.id"""),{"id":request_id})
    next_action={
        "draft":"Add items and submit the request","submitted":"Waiting for Store review",
        "approved":"Waiting for Store to issue approved items","partially_fulfilled":"Some items are still outstanding",
        "fulfilled":"All approved items have been issued","rejected":"The request was not approved","cancelled":"The request was cancelled"
    }.get(request["status"],"Contact Store for the next step")
    if request["status"]=="submitted" and await has_active_workflow(session,"stock_request",request_id):
        next_action="Waiting for approval"
    lines=[dict(r) for r in result.mappings()]
    for line in lines:
        line["can_approve"] = await stock_request_items_in_delegation_scope(session,user.id,request_id,[line["product_id"]])
    request["can_reject"] = await stock_request_items_in_delegation_scope(session,user.id,request_id)
    if request["status"]=="partially_approved":
        next_action="Some lines have been approved; review the remaining items or let Store prepare approved items."
    return {"request":request,"lines":lines,"next_action":next_action}


@router.patch("/stock-requests/{request_id}",summary="Correct the department on a draft request")
async def patch_stock_request(request_id:UUID,payload:StockRequestPatch,user:SignedInUser,session:DbSession):
    request=await scoped_request(request_id,user,session,"stock_requests.create",lock=True)
    if request["requested_by"]!=user.employee_id and not await user_has_permission(session,user.id,"stock_requests.approve",department_id=request["department_id"]):
        raise HTTPException(status_code=403,detail="Only the requester or an authorised approver can correct this request.")
    if request["status"]!="draft": raise HTTPException(status_code=409,detail="Only a draft request can be corrected.")
    if not await user_has_permission(session,user.id,"stock_requests.create",department_id=payload.department_id):
        raise HTTPException(status_code=403,detail="You cannot create requests for the selected department.")
    old_department=request["department_id"]
    await session.execute(text("UPDATE rhv.stock_request SET department_id=:department WHERE id=:id"),{"department":payload.department_id,"id":request_id})
    from app.core.services import record_correction
    await record_correction(session,user.id,"stock_request",request_id,{"department_id":old_department},{"department_id":payload.department_id},payload.reason)
    await session.commit()
    return {"request_id":request_id,"department_id":payload.department_id,"status":"draft"}


@router.put("/stock-requests/{request_id}/lines", summary="Replace the items in a draft request")
async def replace_request_lines(request_id:UUID,payload:StockRequestLinesReplace,user:SignedInUser,session:DbSession):
    request=await scoped_request(request_id,user,session,"stock_requests.create",lock=True)
    if request["requested_by"] != user.employee_id or request["status"]!="draft":
        raise HTTPException(status_code=409,detail="Only the requester can edit a draft request.")
    await session.execute(text("DELETE FROM rhv.stock_request_line WHERE request_id=:id"),{"id":request_id})
    for line in payload.lines:
        if line.product_id is not None:
            product = await session.execute(text("SELECT base_unit_id,is_stockable FROM rhv.product WHERE id=:id AND is_active"), {"id":line.product_id})
            product_row = product.mappings().first()
            if not product_row or not product_row["is_stockable"]:
                raise HTTPException(status_code=422,detail="Choose an active stock item.")
            if product_row["base_unit_id"] != line.unit_id:
                conversion = await session.execute(text("SELECT 1 FROM rhv.product_unit_conversion WHERE product_id=:product AND from_unit_id=:unit AND to_unit_id=:base"),
                    {"product":line.product_id,"unit":line.unit_id,"base":product_row["base_unit_id"]})
                if not conversion.first():
                    raise HTTPException(status_code=422,detail="That unit is not configured for this product.")
        await session.execute(text("""INSERT INTO rhv.stock_request_line(request_id,product_id,free_text_description,unit_id,requested_qty)
            VALUES (:request,:product,:description,:unit,:quantity)"""),{"request":request_id,"product":line.product_id,
            "description":line.free_text_description.strip() if line.free_text_description else None,"unit":line.unit_id,"quantity":line.requested_qty})
    await write_audit_log(session,user.id,"stock_request.lines_replaced","stock_request",request_id,{"line_count":len(payload.lines)})
    await session.commit();return await get_stock_request(request_id,user,session)


@router.post("/stock-requests/{request_id}/submit", summary="Submit a stock request")
async def submit_stock_request(request_id:UUID,user:SignedInUser,session:DbSession):
    request=await scoped_request(request_id,user,session,"stock_requests.create",lock=True)
    if request["requested_by"]!=user.employee_id:raise HTTPException(status_code=403,detail="Only the requester can submit this request.")
    if request["status"]=="submitted":
        next_action="Waiting for approval" if await has_active_workflow(session,"stock_request",request_id) else "Waiting for Store review"
        return {"request_id":request_id,"status":"submitted","next_action":next_action}
    if request["status"]!="draft":raise HTTPException(status_code=409,detail="Only a draft request can be submitted.")
    count=await session.execute(text("SELECT count(*) FROM rhv.stock_request_line WHERE request_id=:id"),{"id":request_id})
    if count.scalar_one()==0:raise HTTPException(status_code=422,detail="Add at least one item before submitting this request.")
    await session.execute(text("UPDATE rhv.stock_request SET status='submitted' WHERE id=:id AND status='draft'"),{"id":request_id})
    await write_audit_log(session,user.id,"stock_request.submitted","stock_request",request_id)

    # 1) A published workflow is configured for this event: it decides who approves.
    #    start_workflow_for_trigger also notifies the first approvers, so nothing else to send here.
    workflow_instance_id=await start_workflow_for_trigger(session,"stock_request.submitted","stock_request",request_id)
    if workflow_instance_id:
        await session.commit()
        return {"request_id":request_id,"status":"submitted","workflow_instance_id":workflow_instance_id,
            "next_action":"Waiting for approval","message":"Your request was sent to the configured approver."}

    # 2) No workflow configured: keep the original behaviour.
    # A requester who can already approve for this department does not wait for anyone else.
    can_self_approve=await user_has_permission(session,user.id,"stock_requests.approve",department_id=request["department_id"])
    can_self_approve=can_self_approve and await stock_request_items_in_delegation_scope(session,user.id,request_id)
    if can_self_approve:
        approved=await session.execute(text("""UPDATE rhv.stock_request_line SET approved_qty=requested_qty
            WHERE request_id=:id AND product_id IS NOT NULL RETURNING id"""),{"id":request_id})
        if approved.first():
            await session.execute(text("UPDATE rhv.stock_request SET status='approved' WHERE id=:id"),{"id":request_id})
            await write_audit_log(session,user.id,"stock_request.approved","stock_request",request_id,
                {"auto_approved":True,"reason":"The requester can approve requests for this department."})
            await notify_store_to_fulfil(session,request,user)
            await session.commit()
            return {"request_id":request_id,"status":"approved","auto_approved":True,
                "next_action":"Approved automatically. Waiting for Store to issue the items"}
    await notify_approvers_needed(session,request,user)
    await session.commit();return {"request_id":request_id,"status":"submitted","next_action":"Waiting for Store review"}


@router.post("/stock-requests/{request_id}/approve", summary="Approve all or part of a stock request")
async def approve_stock_request(request_id:UUID,payload:StockRequestApproval,user:SignedInUser,session:DbSession):
    request=await scoped_request(request_id,user,session,"stock_requests.approve",lock=True)
    if await has_active_workflow(session,"stock_request",request_id):
        raise HTTPException(status_code=409,detail="This request is waiting for its configured workflow approval.")
    if request["status"] not in {"submitted","partially_approved","partially_fulfilled"}:raise HTTPException(status_code=409,detail="Only a request awaiting approval can be approved.")
    line_ids=[line_id for line_id,_ in payload.lines]
    product_rows=(await session.execute(text("SELECT id,product_id FROM rhv.stock_request_line WHERE request_id=:request AND id=ANY(CAST(:lines AS uuid[])) FOR UPDATE"),
        {"request":request_id,"lines":line_ids})).mappings().all()
    if len(product_rows)!=len(line_ids):
        raise HTTPException(status_code=422,detail="One or more selected lines do not belong to this request.")
    if sum((quantity for _,quantity in payload.lines),Decimal(0))<=0:
        raise HTTPException(status_code=422,detail="Approve a quantity greater than zero.")
    if not await stock_request_items_in_delegation_scope(session,user.id,request_id,[row["product_id"] for row in product_rows]):
        raise HTTPException(status_code=403,detail="This delegation does not include the selected item(s).")
    for line_id,quantity in payload.lines:
        result=await session.execute(text("UPDATE rhv.stock_request_line SET approved_qty=:qty WHERE id=:line AND request_id=:request AND :qty<=requested_qty RETURNING id"),
            {"qty":quantity,"line":line_id,"request":request_id})
        if not result.first():raise HTTPException(status_code=422,detail="Check that each approved quantity is no greater than the requested quantity.")
    counts=(await session.execute(text("""SELECT count(*) FILTER(WHERE approved_qty>0) AS approved_lines,
        count(*) FILTER(WHERE approved_qty<requested_qty) AS remaining_lines,
        count(*) FILTER(WHERE issued_qty>0) AS issued_lines
        FROM rhv.stock_request_line WHERE request_id=:id"""),{"id":request_id})).mappings().one()
    status_value=("partially_fulfilled" if counts["issued_lines"] else "partially_approved") if counts["remaining_lines"] else ("partially_fulfilled" if counts["issued_lines"] else "approved")
    await session.execute(text("UPDATE rhv.stock_request SET status=:status WHERE id=:id"),{"status":status_value,"id":request_id})
    await write_audit_log(session,user.id,"stock_request.approved" if status_value=="approved" else "stock_request.partially_approved",
        "stock_request",request_id,{"approved_line_count":len(payload.lines),"remaining_lines":counts["remaining_lines"]})
    await notify_store_to_fulfil(session,request,user)
    if status_value=="partially_approved":
        await notify_requester(session,request,user,
            f"Some items on stock request {request['request_no']} were approved. The other items still need review.",
            "stock_request.partially_approved")
    await session.commit();return {"request_id":request_id,"status":status_value,
        "next_action":"Store can prepare the approved items" if status_value=="partially_approved" else "Store can prepare the issue"}


@router.post("/stock-requests/{request_id}/reject", summary="Reject a request with a reason")
async def reject_stock_request(request_id:UUID,payload:StockRequestDecision,user:SignedInUser,session:DbSession):
    if not payload.reason or not payload.reason.strip():raise HTTPException(status_code=422,detail="Add a reason for rejecting this request.")
    request=await scoped_request(request_id,user,session,"stock_requests.approve",lock=True)
    if not await stock_request_items_in_delegation_scope(session,user.id,request_id):
        raise HTTPException(status_code=403,detail="This delegation does not include every item in the request.")
    # While a workflow is active, rejection must go through the workflow task so its instance is closed too.
    if await has_active_workflow(session,"stock_request",request_id):
        raise HTTPException(status_code=409,detail="This request is waiting for its configured workflow approval.")
    if request["status"]!="submitted":raise HTTPException(status_code=409,detail="Only a submitted request can be rejected.")
    await session.execute(text("UPDATE rhv.stock_request SET status='rejected' WHERE id=:id"),{"id":request_id})
    await write_audit_log(session,user.id,"stock_request.rejected","stock_request",request_id,{"reason":payload.reason.strip()})
    await notify_requester(session,request,user,
        f"Your stock request {request['request_no']} was not approved. Reason: {payload.reason.strip()}","stock_request.rejected")
    await session.commit();return {"request_id":request_id,"status":"rejected","next_action":"Requester can review the reason"}


@router.post("/stock-requests/{request_id}/cancel", summary="Cancel an eligible request")
async def cancel_stock_request(request_id:UUID,payload:StockRequestDecision,user:SignedInUser,session:DbSession):
    request=await scoped_request(request_id,user,session,"stock_requests.create",lock=True)
    if request["requested_by"]!=user.employee_id or request["status"] not in {"draft","submitted"}:
        raise HTTPException(status_code=409,detail="This request can no longer be cancelled by its requester.")
    # Cancelling mid-workflow would leave an open approval task that could later overwrite the status.
    if await has_active_workflow(session,"stock_request",request_id):
        raise HTTPException(status_code=409,detail="This request cannot be cancelled while it is waiting for workflow approval.")
    await session.execute(text("UPDATE rhv.stock_request SET status='cancelled' WHERE id=:id"),{"id":request_id})
    await write_audit_log(session,user.id,"stock_request.cancelled","stock_request",request_id,{"reason":payload.reason})
    await notify_requester(session,request,user,f"Stock request {request['request_no']} was cancelled.","stock_request.cancelled")
    if request["status"]=="submitted":  # approvers were asked to act, so tell them it is withdrawn
        department,_=await request_context(session,request)
        people=await department_manager_users(session,request["department_id"])
        people+=await users_with_permission(session,"stock_requests.approve",department_id=request["department_id"],scope=DEPARTMENT_ONLY)
        await notify_users(session,people,f"Stock request {request['request_no']} from {department} was cancelled by the requester. No action needed.",
            event="stock_request.withdrawn",entity_type="stock_request",entity_id=request_id,
            action_url=link_to("stock_request",request_id),exclude=[user.id])
    await session.commit();return {"request_id":request_id,"status":"cancelled"}


@router.post("/stock-requests/{request_id}/fulfil", summary="Record items issued by Store")
async def fulfil_stock_request(request_id:UUID,payload:StockRequestFulfilment,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    request=await scoped_request(request_id,user,session,"stock_requests.approve",lock=True)
    if request["status"] not in {"approved","partially_approved","partially_fulfilled"}:
        raise HTTPException(status_code=409,detail="Only an approved request can be fulfilled.")
    key=validate_idempotency_key(idempotency_key)
    previous=await session.execute(text("SELECT id,movement_type,status,reference_type,reference_id FROM rhv.stock_movement WHERE idempotency_key=:key FOR UPDATE"),{"key":key})
    prior_movement=previous.mappings().first()
    if prior_movement:
        if prior_movement["movement_type"]!="issue" or prior_movement["reference_type"]!="stock_request" or prior_movement["reference_id"]!=request_id:
            raise HTTPException(status_code=409,detail="This Idempotency-Key was already used for a different action.")
        if prior_movement["status"]=="posted":
            return {"request_id":request_id,"status":request["status"],"movement_id":prior_movement["id"],
                "next_action":"Request completed" if request["status"]=="fulfilled" else "Issue the remaining approved items"}
    aggregate:dict[tuple[UUID,UUID,UUID|None],Decimal]={}
    locked_lines=[]
    for item in payload.lines:
        result=await session.execute(text("SELECT id,product_id,unit_id,approved_qty,issued_qty FROM rhv.stock_request_line WHERE id=:line AND request_id=:request FOR UPDATE"),
            {"line":item.request_line_id,"request":request_id})
        line=result.mappings().first()
        if not line or line["product_id"] is None:
            raise HTTPException(status_code=422,detail="Only catalogue items can be issued from Store.")
        if line["approved_qty"] is None:
            raise HTTPException(status_code=422,detail="This item was not approved, so it cannot be issued.")
        if item.quantity>line["approved_qty"]-line["issued_qty"]:
            raise HTTPException(status_code=422,detail="The issue quantity cannot exceed the approved quantity still outstanding.")
        base=(await session.execute(text("SELECT base_unit_id FROM rhv.product WHERE id=:id AND is_active AND is_stockable"),{"id":line["product_id"]})).scalar_one_or_none()
        if base is None:raise HTTPException(status_code=422,detail="This requested product is no longer an active stock item.")
        factor=Decimal("1")
        if line["unit_id"]!=base:
            conversion=(await session.execute(text("SELECT factor FROM rhv.product_unit_conversion WHERE product_id=:product AND from_unit_id=:from_unit AND to_unit_id=:base"),
                {"product":line["product_id"],"from_unit":line["unit_id"],"base":base})).scalar_one_or_none()
            if conversion is None:raise HTTPException(status_code=422,detail="The product's unit conversion is no longer configured.")
            factor=conversion
        if not await user_can_use_location(session,user.id,"inventory.issues.post",item.location_id):
            raise HTTPException(status_code=403,detail="You are not allowed to issue stock from that location.")
        locked_lines.append((line,item))
        token=(line["product_id"],item.location_id,item.batch_id)
        aggregate[token]=aggregate.get(token,0)+item.quantity*factor
    movement_payload=MovementCreate(reason=f"Fulfil stock request {request['request_no']}",reference_type="stock_request",reference_id=request_id,
        lines=[MovementLineInput(product_id=product,location_id=location,batch_id=batch,quantity=quantity)
            for (product,location,batch),quantity in aggregate.items()])
    movement=await create_movement(session,user.id,"issue",key,movement_payload,commit=False)
    await post_movement(session,user.id,movement["id"],commit=False)
    for line,item in locked_lines:
        await session.execute(text("UPDATE rhv.stock_request_line SET issued_qty=issued_qty+:qty WHERE id=:id"),
            {"qty":item.quantity,"id":line["id"]})
    remaining=(await session.execute(text("""SELECT coalesce(sum(coalesce(approved_qty,0)-issued_qty),0) AS approved_remaining,
        count(*) FILTER(WHERE approved_qty<requested_qty) AS approval_remaining
        FROM rhv.stock_request_line WHERE request_id=:id"""),{"id":request_id})).mappings().one()
    final_status=("partially_fulfilled" if remaining["approved_remaining"]>0 else "partially_approved") if remaining["approval_remaining"] else ("partially_fulfilled" if remaining["approved_remaining"]>0 else "fulfilled")
    await session.execute(text("UPDATE rhv.stock_request SET status=:status WHERE id=:id"),{"status":final_status,"id":request_id})
    await write_audit_log(session,user.id,"stock_request.fulfilled","stock_request",request_id,{"movement_id":movement["id"]})
    counts=(await session.execute(text("""SELECT count(*) FILTER (WHERE approved_qty>0) AS total,
        count(*) FILTER (WHERE approved_qty>0 AND issued_qty>=approved_qty) AS done
        FROM rhv.stock_request_line WHERE request_id=:id"""),{"id":request_id})).mappings().one()
    if final_status=="fulfilled":
        text_msg=f"Your stock request {request['request_no']} has been fully supplied by Store."
    else:
        text_msg=(f"Store has supplied part of your stock request {request['request_no']}: "
            f"{counts['done']} of {counts['total']} items complete, {counts['total']-counts['done']} still to come.")
    await notify_requester(session,request,user,text_msg,f"stock_request.{final_status}",token=movement["id"])
    await session.commit()
    return {"request_id":request_id,"status":final_status,"movement_id":movement["id"],"next_action":"Request completed" if final_status=="fulfilled" else "Issue the remaining approved items"}


@router.get("/stock-requests/{request_id}/availability",summary="Check stock availability for the request")
async def request_availability(request_id:UUID,user:SignedInUser,session:DbSession):
    await scoped_request(request_id,user,session,"stock_requests.read")
    locations=await get_permission_location_scope(session,user.id,"inventory.read")
    if locations == []:
        raise HTTPException(status_code=403,detail="You do not have permission to view stock availability at any Store location. Ask an administrator to grant inventory read access for the relevant location.")
    result=await session.execute(text("""SELECT l.id AS line_id,l.product_id,p.name AS product_name,l.requested_qty,u.code AS unit_code,
        CASE WHEN l.product_id IS NULL THEN 0 ELSE coalesce(sum(b.on_hand-b.reserved),0)/coalesce(conv.factor,1) END AS available
        FROM rhv.stock_request_line l LEFT JOIN rhv.product p ON p.id=l.product_id
        JOIN rhv.unit_of_measure u ON u.id=l.unit_id
        LEFT JOIN rhv.product_unit_conversion conv ON conv.product_id=l.product_id AND conv.from_unit_id=l.unit_id AND conv.to_unit_id=p.base_unit_id
        LEFT JOIN rhv.inventory_balance b ON b.product_id=l.product_id
          AND (:global_scope OR b.location_id=ANY(CAST(:locations AS uuid[])))
        WHERE l.request_id=:request
        GROUP BY l.id,l.product_id,l.requested_qty,p.name,u.code,conv.factor
        ORDER BY p.name"""),
        {"request":request_id,"global_scope":locations is None,"locations":locations or []})
    return {"items":[dict(r) for r in result.mappings()]}


@router.get("/stock-requests/{request_id}/history",summary="View request actions")
async def stock_request_history(request_id:UUID,user:SignedInUser,session:DbSession):
    await scoped_request(request_id,user,session,"stock_requests.read")
    result=await session.execute(text("""SELECT id,action,actor_user_id,occurred_at,details FROM rhv.audit_log
        WHERE entity_type='stock_request' AND entity_id=:id ORDER BY occurred_at"""),{"id":request_id})
    return {"items":[dict(r) for r in result.mappings()]}


@router.post("/stock-requests/{request_id}/close",summary="Close a completed or cancelled stock request")
async def close_stock_request(request_id:UUID,user:SignedInUser,session:DbSession):
    request=await scoped_request(request_id,user,session,"stock_requests.approve",lock=True)
    if request["status"]=="closed": return {"request_id":request_id,"status":"closed"}
    if request["status"] not in {"fulfilled","rejected","cancelled"}:
        raise HTTPException(status_code=409,detail="Fulfil, reject or cancel the request before closing it.")
    await session.execute(text("UPDATE rhv.stock_request SET status='closed' WHERE id=:id"),{"id":request_id})
    await write_audit_log(session,user.id,"stock_request.closed","stock_request",request_id,{})
    await session.commit()
    return {"request_id":request_id,"status":"closed","next_action":"No further action is needed"}
