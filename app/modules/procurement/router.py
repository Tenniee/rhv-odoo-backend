# backend/app/modules/procurement/router.py
#procurement
from typing import Annotated
from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_can_use_location, user_has_permission
from app.core.notifications import ANY_SCOPE, department_manager_users, link_to, notify_users, users_with_permission
from app.core.pagination import Page
from app.core.services import create_document_number, validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.inventory.schemas import MovementCreate, MovementLineInput
from app.modules.inventory.service import create_movement, post_movement
from app.modules.procurement.schemas import (Decision, GoodsReceiptCreate, PurchaseOrderCreate,
    PurchaseRequestCreate, SupplierQuotationCreate)
from app.modules.workflows.service import has_active_workflow, start_workflow_for_trigger

router=APIRouter()
DbSession=Annotated[AsyncSession,Depends(get_db_session)]
SignedInUser=Annotated[CurrentUser,Depends(get_current_user)]


async def require(session:AsyncSession,user:CurrentUser,code:str):
    if not await user_has_permission(session,user.id,code):raise HTTPException(status_code=403,detail="You are not allowed to do that.")


@router.get("/procurement/requests",summary="Search purchase requests")
async def list_purchase_requests(user:SignedInUser,session:DbSession,status:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"procurement.read");Page(limit,offset).validate()
    result=await session.execute(text("SELECT r.id,r.request_no,r.department_id,d.name AS department_name,r.requested_by,r.status,r.requested_at,(SELECT count(*) FROM rhv.purchase_request_line x WHERE x.request_id=r.id) AS line_count FROM rhv.purchase_request r LEFT JOIN rhv.department d ON d.id=r.department_id WHERE (CAST(:status AS text) IS NULL OR r.status = CAST(:status AS text)) ORDER BY r.requested_at DESC LIMIT :limit OFFSET :offset"),{"status":status,"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in result.mappings()],"limit":limit,"offset":offset}


@router.post("/procurement/requests",status_code=201,summary="Create a purchase request")
async def create_purchase_request(payload:PurchaseRequestCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    await require(session,user,"procurement.manage");key=validate_idempotency_key(idempotency_key)
    old=await session.execute(text("SELECT id,request_no,department_id,requested_by,status FROM rhv.purchase_request WHERE idempotency_key=:key"),{"key":key})
    existing=old.mappings().first()
    if existing:
        if existing["requested_by"]!=user.id or existing["department_id"]!=payload.department_id:
            raise HTTPException(status_code=409,detail="This Idempotency-Key belongs to a different purchase request.")
        return dict(existing)
    number=await create_document_number(session,"PR")
    result=await session.execute(text("INSERT INTO rhv.purchase_request(request_no,department_id,requested_by,idempotency_key) VALUES (:no,:department,:user,:key) RETURNING id,request_no,department_id,requested_by,status,requested_at"),
        {"no":number,"department":payload.department_id,"user":user.id,"key":key})
    request=dict(result.mappings().one())
    for line in payload.lines:
        await session.execute(text("INSERT INTO rhv.purchase_request_line(request_id,product_id,description,unit_id,quantity,estimated_unit_price) VALUES (:request,:product,:description,:unit,:quantity,:price)"),
            {"request":request["id"],"product":line.product_id,"description":line.description,"unit":line.unit_id,"quantity":line.quantity,"price":line.estimated_unit_price})
    await write_audit_log(session,user.id,"purchase_request.created","purchase_request",request["id"])
    await session.commit();return request


@router.get("/procurement/requests/{request_id}",summary="View a purchase request")
async def get_purchase_request(request_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.read")
    request=await session.execute(text("SELECT r.id,r.request_no,r.department_id,d.name AS department_name,r.requested_by,r.status,r.requested_at FROM rhv.purchase_request r LEFT JOIN rhv.department d ON d.id=r.department_id WHERE r.id=:id"),{"id":request_id})
    row=request.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Purchase request was not found.")
    lines=await session.execute(text("SELECT l.*,p.name AS product_name,u.code AS unit_code FROM rhv.purchase_request_line l LEFT JOIN rhv.product p ON p.id=l.product_id JOIN rhv.unit_of_measure u ON u.id=l.unit_id WHERE l.request_id=:id ORDER BY l.id"),{"id":request_id})
    return {"request":dict(row),"lines":[dict(r) for r in lines.mappings()]}


@router.patch("/procurement/requests/{request_id}",summary="Edit a draft purchase request")
async def patch_purchase_request(request_id:UUID,payload:PurchaseRequestCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    row=(await session.execute(text("SELECT id,status,requested_by FROM rhv.purchase_request WHERE id=:id FOR UPDATE"),{"id":request_id})).mappings().first()
    if not row: raise HTTPException(status_code=404,detail="Purchase request was not found.")
    if row["status"]!="draft": raise HTTPException(status_code=409,detail="Only a draft purchase request can be edited.")
    if row["requested_by"]!=user.id and not await user_has_permission(session,user.id,"procurement.manage"):
        raise HTTPException(status_code=403,detail="You cannot edit this purchase request.")
    await session.execute(text("DELETE FROM rhv.purchase_request_line WHERE request_id=:id"),{"id":request_id})
    for line in payload.lines:
        await session.execute(text("""INSERT INTO rhv.purchase_request_line(request_id,product_id,description,unit_id,quantity,estimated_unit_price)
            VALUES (:request,:product,:description,:unit,:quantity,:price)"""),
            {"request":request_id,"product":line.product_id,"description":line.description,"unit":line.unit_id,"quantity":line.quantity,"price":line.estimated_unit_price})
    await session.execute(text("UPDATE rhv.purchase_request SET department_id=:department WHERE id=:id"),{"department":payload.department_id,"id":request_id})
    await write_audit_log(session,user.id,"purchase_request.corrected","purchase_request",request_id,{"line_count":len(payload.lines)})
    await session.commit()
    return {"request_id":request_id,"status":"draft","lines_saved":len(payload.lines)}


async def set_request_status(request_id:UUID,target:str,expected:set[str],actor:CurrentUser,session:AsyncSession,reason:str|None=None):
    row=(await session.execute(text("SELECT id,status FROM rhv.purchase_request WHERE id=:id FOR UPDATE"),{"id":request_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Purchase request was not found.")
    if row["status"]==target:return {"request_id":request_id,"status":target}
    if row["status"] not in expected:raise HTTPException(status_code=409,detail="This purchase request cannot take that action in its current status.")
    # While a workflow is active, approve/reject/cancel must go through the workflow task so its instance is closed too.
    if target in {"approved","rejected","cancelled"} and await has_active_workflow(session,"purchase_request",request_id):
        raise HTTPException(status_code=409,detail="This purchase request is waiting for its configured workflow approval.")
    await session.execute(text("UPDATE rhv.purchase_request SET status=:status WHERE id=:id"),{"status":target,"id":request_id})
    workflow_id=await start_workflow_for_trigger(session,"purchase_request.submitted","purchase_request",request_id) if target=="submitted" else None
    await write_audit_log(session,actor.id,f"purchase_request.{target}","purchase_request",request_id,{"reason":reason} if reason else {})
    await session.commit()
    response={"request_id":request_id,"status":target}
    if workflow_id:response.update({"workflow_instance_id":workflow_id,"next_action":"Waiting for approval"})
    return response


@router.post("/procurement/requests/{request_id}/submit",summary="Submit a purchase request")
async def submit_purchase_request(request_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage");return await set_request_status(request_id,"submitted",{"draft"},user,session)


@router.post("/procurement/requests/{request_id}/approve",summary="Approve a purchase request")
async def approve_purchase_request(request_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage");return await set_request_status(request_id,"approved",{"submitted"},user,session)


@router.post("/procurement/requests/{request_id}/reject",summary="Reject a purchase request")
async def reject_purchase_request(request_id:UUID,payload:Decision,user:SignedInUser,session:DbSession):
    if not payload.reason or not payload.reason.strip():raise HTTPException(status_code=422,detail="Add a reason for rejecting this request.")
    await require(session,user,"procurement.manage");return await set_request_status(request_id,"rejected",{"submitted"},user,session,payload.reason)


@router.post("/procurement/requests/{request_id}/cancel",summary="Cancel a purchase request")
async def cancel_purchase_request(request_id:UUID,payload:Decision,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage");return await set_request_status(request_id,"cancelled",{"draft","submitted","approved"},user,session,payload.reason)


@router.post("/procurement/purchase-orders",status_code=201,summary="Prepare a purchase order")
async def create_purchase_order(payload:PurchaseOrderCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    number=await create_document_number(session,"PO")
    result=await session.execute(text("INSERT INTO rhv.purchase_order(po_no,supplier_id,created_by) VALUES (:no,:supplier,:actor) RETURNING id,po_no,supplier_id,status,currency"),{"no":number,"supplier":payload.supplier_id,"actor":user.id})
    order=dict(result.mappings().one())
    for line in payload.lines:
        if line.purchase_request_line_id:
            request_line=(await session.execute(text("""SELECT l.product_id,l.unit_id,r.status FROM rhv.purchase_request_line l
                JOIN rhv.purchase_request r ON r.id=l.request_id WHERE l.id=:id FOR UPDATE OF l,r"""),
                {"id":line.purchase_request_line_id})).mappings().first()
            if not request_line or request_line["status"]!="approved":
                raise HTTPException(status_code=409,detail="Only approved purchase request items can be sourced on an order.")
            if request_line["product_id"]!=line.product_id or request_line["unit_id"]!=line.unit_id:
                raise HTTPException(status_code=422,detail="The order item and unit must match the approved purchase request item.")
        result=await session.execute(text("""INSERT INTO rhv.purchase_order_line(purchase_order_id,purchase_request_line_id,product_id,description,unit_id,ordered_qty,unit_price)
            VALUES (:order,:request_line,:product,:description,:unit,:quantity,:price) RETURNING id"""),
            {"order":order["id"],"request_line":line.purchase_request_line_id,"product":line.product_id,"description":line.description,
             "unit":line.unit_id,"quantity":line.ordered_qty,"price":line.unit_price})
        order_line_id=result.scalar_one()
        if line.purchase_request_line_id:
            await session.execute(text("INSERT INTO rhv.request_sourcing_link(purchase_request_line_id,purchase_order_line_id,sourced_qty) VALUES (:request_line,:order_line,:qty)"),
                {"request_line":line.purchase_request_line_id,"order_line":order_line_id,"qty":line.ordered_qty})
    await write_audit_log(session,user.id,"purchase_order.created","purchase_order",order["id"])
    workflow_id=await start_workflow_for_trigger(session,"purchase_order.prepared","purchase_order",order["id"])
    await session.commit()
    if workflow_id:order.update({"workflow_instance_id":workflow_id,"next_action":"Waiting for approval"})
    return order


@router.get("/procurement/purchase-orders",summary="List purchase orders")
async def list_purchase_orders(user:SignedInUser,session:DbSession,status:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"procurement.read");Page(limit,offset).validate()
    result=await session.execute(text("""SELECT po.id,po.po_no,po.supplier_id,s.name AS supplier_name,po.status,po.ordered_at,po.currency,
        (SELECT coalesce(sum(x.ordered_qty*x.unit_price),0) FROM rhv.purchase_order_line x WHERE x.purchase_order_id=po.id) AS total_amount
        FROM rhv.purchase_order po
        JOIN rhv.supplier s ON s.id = po.supplier_id
        WHERE (
            CAST(:status AS text) IS NULL
            OR po.status = CAST(:status AS text)
        )
        ORDER BY po.ordered_at DESC NULLS LAST,po.po_no LIMIT :limit OFFSET :offset"""),{"status":status,"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in result.mappings()],"limit":limit,"offset":offset}


@router.get("/procurement/purchase-orders/{order_id}",summary="View a purchase order")
async def get_purchase_order(order_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.read")
    order=await session.execute(text("SELECT po.*,s.name AS supplier_name FROM rhv.purchase_order po JOIN rhv.supplier s ON s.id=po.supplier_id WHERE po.id=:id"),{"id":order_id})
    row=order.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Purchase order was not found.")
    lines=await session.execute(text("""SELECT l.*,coalesce(p.name,l.description) AS product_name,u.code AS unit_code,
        coalesce(p.batch_tracking,'none') AS batch_tracking
        FROM rhv.purchase_order_line l LEFT JOIN rhv.product p ON p.id=l.product_id JOIN rhv.unit_of_measure u ON u.id=l.unit_id
        WHERE l.purchase_order_id=:id ORDER BY l.id"""),{"id":order_id})
    return {"order":dict(row),"lines":[dict(r) for r in lines.mappings()]}


@router.patch("/procurement/purchase-orders/{order_id}",summary="Edit a draft purchase order")
async def patch_purchase_order(order_id:UUID,payload:PurchaseOrderCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    order=(await session.execute(text("SELECT id,status FROM rhv.purchase_order WHERE id=:id FOR UPDATE"),{"id":order_id})).mappings().first()
    if not order:raise HTTPException(status_code=404,detail="Purchase order was not found.")
    if order["status"]!="draft":raise HTTPException(status_code=409,detail="Only a draft purchase order can be edited.")
    has_receipts=await session.execute(text("""SELECT 1 FROM rhv.goods_receipt_line grl JOIN rhv.goods_receipt gr ON gr.id=grl.goods_receipt_id
        JOIN rhv.purchase_order_line pol ON pol.id=grl.purchase_order_line_id WHERE pol.purchase_order_id=:id LIMIT 1"""),{"id":order_id})
    if has_receipts.first():raise HTTPException(status_code=409,detail="This order already has receipt records and cannot be replaced.")
    await session.execute(text("DELETE FROM rhv.request_sourcing_link WHERE purchase_order_line_id IN (SELECT id FROM rhv.purchase_order_line WHERE purchase_order_id=:id)"),{"id":order_id})
    await session.execute(text("DELETE FROM rhv.purchase_order_line WHERE purchase_order_id=:id"),{"id":order_id})
    await session.execute(text("UPDATE rhv.purchase_order SET supplier_id=:supplier WHERE id=:id"),{"supplier":payload.supplier_id,"id":order_id})
    for line in payload.lines:
        if line.purchase_request_line_id:
            request_line=(await session.execute(text("""SELECT l.product_id,l.unit_id,r.status FROM rhv.purchase_request_line l
                JOIN rhv.purchase_request r ON r.id=l.request_id WHERE l.id=:id FOR UPDATE OF l,r"""),{"id":line.purchase_request_line_id})).mappings().first()
            if not request_line or request_line["status"]!="approved":raise HTTPException(status_code=409,detail="Only approved purchase request items can be sourced on an order.")
            if request_line["product_id"]!=line.product_id or request_line["unit_id"]!=line.unit_id:raise HTTPException(status_code=422,detail="The order item and unit must match the approved request item.")
        line_id=(await session.execute(text("""INSERT INTO rhv.purchase_order_line(purchase_order_id,purchase_request_line_id,product_id,description,unit_id,ordered_qty,unit_price)
            VALUES (:order,:request_line,:product,:description,:unit,:quantity,:price) RETURNING id"""),
            {"order":order_id,"request_line":line.purchase_request_line_id,"product":line.product_id,"description":line.description,
             "unit":line.unit_id,"quantity":line.ordered_qty,"price":line.unit_price})).scalar_one()
        if line.purchase_request_line_id:
            await session.execute(text("INSERT INTO rhv.request_sourcing_link(purchase_request_line_id,purchase_order_line_id,sourced_qty) VALUES (:request_line,:order_line,:quantity)"),
                {"request_line":line.purchase_request_line_id,"order_line":line_id,"quantity":line.ordered_qty})
    await write_audit_log(session,user.id,"purchase_order.corrected","purchase_order",order_id,{"line_count":len(payload.lines)})
    await session.commit()
    return {"order_id":order_id,"status":"draft","lines_saved":len(payload.lines)}


async def order_transition(order_id:UUID,target:str,expected:set[str],user:CurrentUser,session:AsyncSession):
    result=await session.execute(text("SELECT id,status FROM rhv.purchase_order WHERE id=:id FOR UPDATE"),{"id":order_id});row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Purchase order was not found.")
    # While a workflow is active, approve/cancel must go through the workflow task so its instance is closed too.
    if target in {"approved","cancelled"} and await has_active_workflow(session,"purchase_order",order_id):
        raise HTTPException(status_code=409,detail="This purchase order is waiting for its configured workflow approval.")
    if row["status"]==target:return {"order_id":order_id,"status":target}
    if row["status"] not in expected:raise HTTPException(status_code=409,detail="This purchase order cannot take that action in its current status.")
    await session.execute(text("UPDATE rhv.purchase_order SET status=:status,ordered_at=CASE WHEN :status='issued' THEN now() ELSE ordered_at END WHERE id=:id"),{"status":target,"id":order_id})
    await write_audit_log(session,user.id,f"purchase_order.{target}","purchase_order",order_id)
    await session.commit();return {"order_id":order_id,"status":target}


@router.post("/procurement/purchase-orders/{order_id}/approve",summary="Approve a purchase order")
async def approve_order(order_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage");return await order_transition(order_id,"approved",{"draft"},user,session)


@router.post("/procurement/purchase-orders/{order_id}/issue",summary="Mark a purchase order as sent to supplier")
async def issue_order(order_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage");return await order_transition(order_id,"issued",{"approved"},user,session)


@router.post("/procurement/purchase-orders/{order_id}/cancel",summary="Cancel a purchase order")
async def cancel_order(order_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage");return await order_transition(order_id,"cancelled",{"draft","approved"},user,session)


@router.post("/procurement/goods-receipts",status_code=201,summary="Prepare a goods receipt")
async def prepare_goods_receipt(payload:GoodsReceiptCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    if not await user_can_use_location(session,user.id,"inventory.receipts.prepare",payload.destination_location_id):
        raise HTTPException(status_code=403,detail="You are not allowed to receive goods at this location.")
    number=await create_document_number(session,"GR")
    result=await session.execute(text("INSERT INTO rhv.goods_receipt(receipt_no,purchase_order_id,destination_location_id,received_by) VALUES (:no,:po,:location,:user) RETURNING id,receipt_no,purchase_order_id,destination_location_id,status"),
        {"no":number,"po":payload.purchase_order_id,"location":payload.destination_location_id,"user":user.id})
    receipt=dict(result.mappings().one())
    for line in payload.lines:
        po_line=(await session.execute(text("""SELECT pol.product_id,p.name AS product_name,p.batch_tracking FROM rhv.purchase_order_line pol
            JOIN rhv.product p ON p.id=pol.product_id WHERE pol.id=:line AND pol.purchase_order_id=:order"""),
            {"line":line.purchase_order_line_id,"order":payload.purchase_order_id})).mappings().first()
        if not po_line or po_line["product_id"]!=line.product_id:
            raise HTTPException(status_code=422,detail="A received item does not match this purchase order.")
        batch_no=(line.batch_no or "").strip() or None
        if po_line["batch_tracking"] in {"batch","expiry"} and not (batch_no or line.batch_id):
            raise HTTPException(status_code=422,detail=f"Enter the batch number for {po_line['product_name']}.")
        batch_id=line.batch_id
        if batch_id:
            batch=(await session.execute(text("SELECT id,batch_no,expiry_date FROM rhv.stock_batch WHERE id=:id AND product_id=:product FOR UPDATE"),
                {"id":batch_id,"product":line.product_id})).mappings().first()
            if not batch:
                raise HTTPException(status_code=422,detail="The selected batch does not belong to this product.")
            if batch_no and batch_no.casefold()!=batch["batch_no"].casefold():
                raise HTTPException(status_code=422,detail="The batch number does not match the selected batch.")
            if line.expiry_date and batch["expiry_date"] and batch["expiry_date"]!=line.expiry_date:
                raise HTTPException(status_code=409,detail="That batch already has a different expiry date.")
            if line.expiry_date and not batch["expiry_date"]:
                await session.execute(text("UPDATE rhv.stock_batch SET expiry_date=:expiry WHERE id=:id"),
                    {"expiry":line.expiry_date,"id":batch_id})
            expiry=line.expiry_date or batch["expiry_date"]
        elif batch_no:
            batch=(await session.execute(text("SELECT id,expiry_date FROM rhv.stock_batch WHERE product_id=:product AND lower(batch_no)=lower(:batch) FOR UPDATE"),
                {"product":line.product_id,"batch":batch_no})).mappings().first()
            if batch:
                batch_id=batch["id"]
                if line.expiry_date and batch["expiry_date"] and batch["expiry_date"]!=line.expiry_date:
                    raise HTTPException(status_code=409,detail="That batch already has a different expiry date.")
                if line.expiry_date and not batch["expiry_date"]:
                    await session.execute(text("UPDATE rhv.stock_batch SET expiry_date=:expiry WHERE id=:id"),
                        {"expiry":line.expiry_date,"id":batch_id})
                expiry=line.expiry_date or batch["expiry_date"]
            else:
                try:
                    batch_id=(await session.execute(text("""INSERT INTO rhv.stock_batch(product_id,batch_no,expiry_date)
                        VALUES (:product,:batch,:expiry) RETURNING id"""),
                        {"product":line.product_id,"batch":batch_no,"expiry":line.expiry_date})).scalar_one()
                except IntegrityError as exc:
                    raise HTTPException(status_code=409,detail="That batch number was added at the same time. Please retry the receipt.") from exc
                expiry=line.expiry_date
        else:
            expiry=None
        if po_line["batch_tracking"]=="expiry" and expiry is None:
            raise HTTPException(status_code=422,detail=f"Enter the batch expiry date for {po_line['product_name']}.")
        if expiry and expiry<date.today() and line.accepted_qty>0:
            raise HTTPException(status_code=422,detail="Expired goods cannot be accepted into stock. Mark them as rejected instead.")
        await session.execute(text("""INSERT INTO rhv.goods_receipt_line(goods_receipt_id,purchase_order_line_id,product_id,batch_id,received_qty,accepted_qty,rejected_qty,unit_cost)
            VALUES (:receipt,:po_line,:product,:batch,:received,:accepted,:rejected,:cost)"""),
            {"receipt":receipt["id"],"po_line":line.purchase_order_line_id,"product":line.product_id,"batch":batch_id,
             "received":line.received_qty,"accepted":line.accepted_qty,"rejected":line.rejected_qty,"cost":line.unit_cost})
    await session.commit();return receipt


@router.get("/procurement/goods-receipts/{receipt_id}",summary="View received and accepted quantities")
async def get_goods_receipt(receipt_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.read")
    result=await session.execute(text("""SELECT g.*,po.po_no,s.name AS supplier_name,sl.name AS location_name
        FROM rhv.goods_receipt g JOIN rhv.purchase_order po ON po.id=g.purchase_order_id JOIN rhv.supplier s ON s.id=po.supplier_id
        JOIN rhv.storage_location sl ON sl.id=g.destination_location_id WHERE g.id=:id"""),{"id":receipt_id});row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Goods receipt was not found.")
    lines=await session.execute(text("""SELECT l.*,p.name AS product_name,u.code AS unit_code,pol.ordered_qty,pol.received_qty AS order_received_qty,
        sb.batch_no,sb.expiry_date
        FROM rhv.goods_receipt_line l JOIN rhv.product p ON p.id=l.product_id
        JOIN rhv.purchase_order_line pol ON pol.id=l.purchase_order_line_id JOIN rhv.unit_of_measure u ON u.id=pol.unit_id
        LEFT JOIN rhv.stock_batch sb ON sb.id=l.batch_id
        WHERE l.goods_receipt_id=:id ORDER BY l.id"""),{"id":receipt_id})
    return {"receipt":dict(row),"lines":[dict(r) for r in lines.mappings()]}


@router.post("/procurement/goods-receipts/{receipt_id}/submit",summary="Submit a goods receipt")
async def submit_goods_receipt(receipt_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    result=await session.execute(text("UPDATE rhv.goods_receipt SET status='submitted' WHERE id=:id AND status='draft' RETURNING id"),{"id":receipt_id})
    if not result.first():raise HTTPException(status_code=409,detail="Only a draft receipt can be submitted.")
    # If a workflow is published for this event, it decides who must approve the receipt before it can be confirmed.
    workflow_id=await start_workflow_for_trigger(session,"goods_receipt.submitted","goods_receipt",receipt_id)
    await session.commit();return {"receipt_id":receipt_id,"status":"submitted","workflow_instance_id":workflow_id,
        "next_action":"Waiting for approval" if workflow_id else "Waiting for receipt confirmation"}


async def update_bill_delivery_status(session:AsyncSession,purchase_order_id:UUID,actor_id:UUID):
    """Set delivery_status on every live bill that bills items from this order.
    Runs in the confirm transaction, after the order lines' received_qty were updated."""
    rows=(await session.execute(text("""SELECT bl.bill_id,bl.quantity,pol.received_qty
        FROM rhv.supplier_bill_line bl
        JOIN rhv.supplier_bill b ON b.id=bl.bill_id AND b.status NOT IN ('cancelled','reversed')
        LEFT JOIN rhv.goods_receipt_line grl ON grl.id=bl.goods_receipt_line_id
        JOIN rhv.purchase_order_line pol ON pol.id=coalesce(bl.purchase_order_line_id,grl.purchase_order_line_id)
        WHERE pol.purchase_order_id=:po"""),{"po":purchase_order_id})).mappings().all()
    per_bill:dict[UUID,dict]={}
    for row in rows:
        entry=per_bill.setdefault(row["bill_id"],{"full":True,"some":False})
        entry["full"]=entry["full"] and row["received_qty"]>=row["quantity"]
        entry["some"]=entry["some"] or row["received_qty"]>0
    for bill_id,entry in per_bill.items():
        status="delivered" if entry["full"] else "partly_delivered" if entry["some"] else None
        if status:
            changed=await session.execute(text("UPDATE rhv.supplier_bill SET delivery_status=:status WHERE id=:id AND delivery_status<>:status RETURNING id"),
                {"status":status,"id":bill_id})
            if changed.first():
                await write_audit_log(session,actor_id,"supplier_bill.delivery_status_changed","supplier_bill",bill_id,
                    {"delivery_status":status,"purchase_order_id":str(purchase_order_id)})
                finance_users=await users_with_permission(session,"finance.read",scope=ANY_SCOPE)
                await notify_users(session,finance_users,
                    f"A linked supplier bill has been marked {status.replace('_',' ')} after goods were received.",
                    event="supplier_bill.delivery_status_changed",entity_type="supplier_bill",entity_id=bill_id,
                    action_url=f"/finance/bills/{bill_id}",token=status,exclude=[actor_id])


async def notify_goods_arrived(session:AsyncSession,receipt:dict,actor:CurrentUser):
    """Tell whoever asked for these goods (and their department manager) that they are now in Store."""
    requests=(await session.execute(text("""SELECT DISTINCT pr.request_no,pr.department_id,pr.requested_by,d.name AS department_name
        FROM rhv.goods_receipt_line grl
        JOIN rhv.request_sourcing_link rsl ON rsl.purchase_order_line_id=grl.purchase_order_line_id
        JOIN rhv.purchase_request_line prl ON prl.id=rsl.purchase_request_line_id
        JOIN rhv.purchase_request pr ON pr.id=prl.request_id
        LEFT JOIN rhv.department d ON d.id=pr.department_id
        WHERE grl.goods_receipt_id=:id AND grl.accepted_qty>0"""),{"id":receipt["id"]})).mappings().all()
    for request in requests:
        people=[request["requested_by"]]+await department_manager_users(session,request["department_id"])
        await notify_users(session,people,
            f"Goods for {request['department_name'] or 'your department'} (purchase request {request['request_no']}) have arrived at Store. Receipt {receipt['receipt_no']}.",
            event="goods_receipt.arrived",entity_type="goods_receipt",entity_id=receipt["id"],
            action_url=link_to("goods_receipt",receipt["id"]),token=request["request_no"],exclude=[actor.id])


@router.post("/procurement/goods-receipts/{receipt_id}/confirm",summary="Confirm accepted goods and update stock")
async def confirm_goods_receipt(receipt_id:UUID,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    await require(session,user,"procurement.manage")
    key=validate_idempotency_key(idempotency_key)
    receipt=(await session.execute(text("SELECT id,receipt_no,purchase_order_id,destination_location_id,status,movement_id FROM rhv.goods_receipt WHERE id=:id FOR UPDATE"),{"id":receipt_id})).mappings().first()
    if not receipt:raise HTTPException(status_code=404,detail="Goods receipt was not found.")
    if receipt["status"]=="confirmed":return {"receipt_id":receipt_id,"status":"confirmed","movement_id":receipt["movement_id"]}
    if await has_active_workflow(session,"goods_receipt",receipt_id):
        raise HTTPException(status_code=409,detail="This receipt is waiting for its configured workflow approval.")
    # 'approved' is the status a finished workflow leaves behind; 'submitted' is the no-workflow path.
    if receipt["status"] not in {"submitted","approved"}:raise HTTPException(status_code=409,detail="Submit or approve the goods receipt before confirming it.")
    location_id=receipt["destination_location_id"]
    if not await user_can_use_location(session,user.id,"inventory.receipts.post",location_id):raise HTTPException(status_code=403,detail="You are not allowed to post stock at this location.")
    po=(await session.execute(text("SELECT status FROM rhv.purchase_order WHERE id=:id FOR UPDATE"),{"id":receipt["purchase_order_id"]})).mappings().first()
    if not po or po["status"] not in {"issued","partially_received"}:
        raise HTTPException(status_code=409,detail="Only an issued purchase order can receive goods.")
    lines_result=await session.execute(text("SELECT id,purchase_order_line_id,product_id,batch_id,received_qty,accepted_qty,unit_cost FROM rhv.goods_receipt_line WHERE goods_receipt_id=:id ORDER BY purchase_order_line_id FOR UPDATE"),{"id":receipt_id})
    receipt_lines=list(lines_result.mappings())
    if not receipt_lines:raise HTTPException(status_code=422,detail="Add received items before confirming this receipt.")
    movement_lines=[]
    for line in receipt_lines:
        po_line=(await session.execute(text("SELECT id,purchase_order_id,product_id,unit_id,ordered_qty,received_qty FROM rhv.purchase_order_line WHERE id=:id FOR UPDATE"),{"id":line["purchase_order_line_id"]})).mappings().first()
        if not po_line or po_line["purchase_order_id"]!=receipt["purchase_order_id"] or po_line["product_id"]!=line["product_id"]:
            raise HTTPException(status_code=422,detail="A receipt line does not match this purchase order item.")
        result=await session.execute(text("UPDATE rhv.purchase_order_line SET received_qty=received_qty+:qty WHERE id=:id AND received_qty+:qty<=ordered_qty RETURNING id"),
            {"qty":line["accepted_qty"],"id":line["purchase_order_line_id"]})
        if not result.first():raise HTTPException(status_code=409,detail="Accepted quantities exceed the quantity still outstanding on the purchase order.")
        if line["accepted_qty"]>0:
            base_unit=(await session.execute(text("SELECT base_unit_id FROM rhv.product WHERE id=:id"),{"id":line["product_id"]})).scalar_one()
            factor=1
            if po_line["unit_id"]!=base_unit:
                factor=(await session.execute(text("SELECT factor FROM rhv.product_unit_conversion WHERE product_id=:product AND from_unit_id=:unit AND to_unit_id=:base"),
                    {"product":line["product_id"],"unit":po_line["unit_id"],"base":base_unit})).scalar_one_or_none()
                if factor is None:raise HTTPException(status_code=422,detail="The purchase order unit has no conversion to the product's stock unit.")
            movement_lines.append(MovementLineInput(product_id=line["product_id"],location_id=location_id,batch_id=line["batch_id"],
                quantity=line["accepted_qty"]*factor,unit_cost=(line["unit_cost"]/factor if line["unit_cost"] is not None else None)))
    movement_id=None
    if movement_lines:
        aggregated={}
        for line in movement_lines:
            token=(line.product_id,line.location_id,line.batch_id)
            if token not in aggregated:
                aggregated[token]={"quantity":line.quantity,"value":(line.quantity*line.unit_cost if line.unit_cost is not None else None)}
            else:
                entry=aggregated[token]
                entry["quantity"]+=line.quantity
                entry["value"]=(entry["value"]+line.quantity*line.unit_cost if entry["value"] is not None and line.unit_cost is not None else None)
        movement_payload=MovementCreate(reason=f"Goods receipt {receipt['receipt_no']}",reference_type="goods_receipt",reference_id=receipt_id,
            lines=[MovementLineInput(product_id=product,location_id=location,batch_id=batch,quantity=entry["quantity"],
                unit_cost=(entry["value"]/entry["quantity"] if entry["value"] is not None else None))
                for (product,location,batch),entry in aggregated.items()])
        movement=await create_movement(session,user.id,"receipt",key,movement_payload,commit=False)
        await post_movement(session,user.id,movement["id"],commit=False)
        movement_id=movement["id"]
    await session.execute(text("UPDATE rhv.goods_receipt SET status='confirmed',received_at=now(),movement_id=:movement WHERE id=:id"),{"movement":movement_id,"id":receipt_id})
    outstanding=await session.execute(text("SELECT coalesce(sum(ordered_qty-received_qty),0) FROM rhv.purchase_order_line WHERE purchase_order_id=:id"),{"id":receipt["purchase_order_id"]})
    order_status="received" if outstanding.scalar_one()==0 else "partially_received"
    await session.execute(text("UPDATE rhv.purchase_order SET status=:status WHERE id=:id"),{"status":order_status,"id":receipt["purchase_order_id"]})
    await update_bill_delivery_status(session,receipt["purchase_order_id"],user.id)
    await notify_goods_arrived(session,dict(receipt),user)
    await write_audit_log(session,user.id,"goods_receipt.confirmed","goods_receipt",receipt_id,{"movement_id":movement_id})
    await session.commit();return {"receipt_id":receipt_id,"status":"confirmed","movement_id":movement_id,
        "next_action":"Accepted goods are now available in stock" if movement_id else "Receipt confirmed; rejected goods were not added to stock"}


@router.get("/procurement/shortages",summary="Find approved demand not yet covered by orders")
async def procurement_shortages(user:SignedInUser,session:DbSession,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"procurement.read");Page(limit,offset).validate()
    result=await session.execute(text("""SELECT pr.id AS request_id,pr.request_no,pr.department_id,l.id AS request_line_id,l.product_id,
        coalesce(p.name,l.description) AS item_name,l.quantity,
        coalesce(sum(CASE WHEN po.status='cancelled' OR po.id IS NULL THEN 0 ELSE rsl.sourced_qty END),0) AS sourced_quantity,
        greatest(l.quantity-coalesce(sum(CASE WHEN po.status='cancelled' OR po.id IS NULL THEN 0 ELSE rsl.sourced_qty END),0),0) AS shortage_quantity
        FROM rhv.purchase_request_line l JOIN rhv.purchase_request pr ON pr.id=l.request_id
        LEFT JOIN rhv.product p ON p.id=l.product_id
        LEFT JOIN rhv.request_sourcing_link rsl ON rsl.purchase_request_line_id=l.id
        LEFT JOIN rhv.purchase_order_line pol ON pol.id=rsl.purchase_order_line_id
        LEFT JOIN rhv.purchase_order po ON po.id=pol.purchase_order_id
        WHERE pr.status='approved'
        GROUP BY pr.id,pr.request_no,pr.department_id,l.id,l.product_id,p.name,l.description,l.quantity
        HAVING greatest(l.quantity-coalesce(sum(CASE WHEN po.status='cancelled' OR po.id IS NULL THEN 0 ELSE rsl.sourced_qty END),0),0)>0
        ORDER BY pr.request_no,l.id LIMIT :limit OFFSET :offset"""),{"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in result.mappings()],"limit":limit,"offset":offset}


@router.get("/procurement/requests/{request_id}/quotations",summary="Compare supplier quotes for a purchase request")
async def list_request_quotations(request_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.read")
    exists=(await session.execute(text("SELECT 1 FROM rhv.purchase_request WHERE id=:id"),{"id":request_id})).first()
    if not exists: raise HTTPException(status_code=404,detail="Purchase request was not found.")
    rows=await session.execute(text("""SELECT q.id,q.rfq_id,q.supplier_id,s.name supplier_name,q.quotation_ref,q.valid_until,
        q.currency,q.submitted_at,q.status,coalesce(sum(l.quantity*l.unit_price+l.tax_amount),0) total
        FROM rhv.request_for_quotation f JOIN rhv.supplier_quotation q ON q.rfq_id=f.id
        JOIN rhv.supplier s ON s.id=q.supplier_id LEFT JOIN rhv.supplier_quotation_line l ON l.quotation_id=q.id
        WHERE f.purchase_request_id=:request GROUP BY q.id,s.name ORDER BY q.submitted_at,q.id"""),{"request":request_id})
    return {"items":[dict(r) for r in rows.mappings()]}


@router.post("/procurement/requests/{request_id}/quotations",status_code=201,summary="Record a supplier quote against an RFQ")
async def record_supplier_quotation(request_id:UUID,payload:SupplierQuotationCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    if payload.rfq_id is None:
        # No RFQ sent: use this request's open RFQ, or open one now, and invite the supplier.
        found=(await session.execute(text("""SELECT id FROM rhv.request_for_quotation
            WHERE purchase_request_id=:request AND status IN ('issued','open') ORDER BY issued_at LIMIT 1"""),{"request":request_id})).scalar_one_or_none()
        if found is None:
            found=(await session.execute(text("""INSERT INTO rhv.request_for_quotation(rfq_no,purchase_request_id,status,issued_at)
                VALUES (:no,:request,'issued',now()) RETURNING id"""),{"no":await create_document_number(session,"RFQ"),"request":request_id})).scalar_one()
        await session.execute(text("""INSERT INTO rhv.rfq_invitation(rfq_id,supplier_id) VALUES (:rfq,:supplier)
            ON CONFLICT (rfq_id,supplier_id) DO NOTHING"""),{"rfq":found,"supplier":payload.supplier_id})
        payload.rfq_id=found
    rfq=(await session.execute(text("""SELECT id,purchase_request_id,status,closes_at FROM rhv.request_for_quotation
        WHERE id=:rfq FOR UPDATE"""),{"rfq":payload.rfq_id})).mappings().first()
    if not rfq or rfq["purchase_request_id"]!=request_id: raise HTTPException(status_code=404,detail="An RFQ for this purchase request was not found.")
    if rfq["status"] not in {"issued","open"} or (rfq["closes_at"] is not None and rfq["closes_at"]<date.today()):
        raise HTTPException(status_code=409,detail="This RFQ is not open for supplier quotations.")
    invited=(await session.execute(text("SELECT status FROM rhv.rfq_invitation WHERE rfq_id=:rfq AND supplier_id=:supplier FOR UPDATE"),
        {"rfq":payload.rfq_id,"supplier":payload.supplier_id})).scalar_one_or_none()
    if invited is None: raise HTTPException(status_code=422,detail="Invite this supplier to the RFQ before recording a quote.")
    if invited not in {"invited","submitted"}: raise HTTPException(status_code=409,detail="This supplier invitation is no longer active.")
    quote=dict((await session.execute(text("""INSERT INTO rhv.supplier_quotation(rfq_id,supplier_id,quotation_ref,valid_until,submitted_at,status)
        VALUES (:rfq,:supplier,:reference,:valid,now(),'received') RETURNING id,rfq_id,supplier_id,quotation_ref,valid_until,currency,submitted_at,status"""),
        {"rfq":payload.rfq_id,"supplier":payload.supplier_id,"reference":payload.quotation_ref,"valid":payload.valid_until})).mappings().one())
    for line in payload.lines:
        if line.purchase_request_line_id:
            request_line=(await session.execute(text("SELECT product_id,unit_id FROM rhv.purchase_request_line WHERE id=:id AND request_id=:request"),
                {"id":line.purchase_request_line_id,"request":request_id})).mappings().first()
            if not request_line: raise HTTPException(status_code=422,detail="A quoted request item does not belong to this purchase request.")
            if line.product_id is not None and line.product_id!=request_line["product_id"]:
                raise HTTPException(status_code=422,detail="The quoted product does not match the selected request item.")
        await session.execute(text("""INSERT INTO rhv.supplier_quotation_line(quotation_id,purchase_request_line_id,product_id,description,unit_id,quantity,unit_price,tax_amount)
            VALUES (:quote,:request_line,:product,:description,:unit,:quantity,:price,:tax)"""),
            {"quote":quote["id"],"request_line":line.purchase_request_line_id,"product":line.product_id,"description":line.description,
             "unit":line.unit_id,"quantity":line.quantity,"price":line.unit_price,"tax":line.tax_amount})
    await session.execute(text("UPDATE rhv.rfq_invitation SET status='submitted' WHERE rfq_id=:rfq AND supplier_id=:supplier"),
        {"rfq":payload.rfq_id,"supplier":payload.supplier_id})
    await write_audit_log(session,user.id,"supplier_quotation.recorded","purchase_request",request_id,{"quotation_id":quote["id"],"rfq_id":payload.rfq_id})
    await session.commit()
    return quote


@router.get("/procurement/quotations/{quotation_id}",summary="View a supplier quote")
async def get_supplier_quotation(quotation_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.read")
    quote=(await session.execute(text("""SELECT q.*,s.name supplier_name,f.rfq_no,f.purchase_request_id
        FROM rhv.supplier_quotation q JOIN rhv.supplier s ON s.id=q.supplier_id
        LEFT JOIN rhv.request_for_quotation f ON f.id=q.rfq_id WHERE q.id=:id"""),{"id":quotation_id})).mappings().first()
    if not quote: raise HTTPException(status_code=404,detail="Supplier quote was not found.")
    lines=await session.execute(text("SELECT * FROM rhv.supplier_quotation_line WHERE quotation_id=:id ORDER BY id"),{"id":quotation_id})
    return {"quotation":dict(quote),"lines":[dict(r) for r in lines.mappings()]}


@router.post("/procurement/quotations/{quotation_id}/select",summary="Select a supplier quote for the request")
async def select_supplier_quotation(quotation_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.manage")
    quote=(await session.execute(text("""SELECT q.id,q.status,q.rfq_id,f.purchase_request_id FROM rhv.supplier_quotation q
        JOIN rhv.request_for_quotation f ON f.id=q.rfq_id WHERE q.id=:id FOR UPDATE OF q,f"""),{"id":quotation_id})).mappings().first()
    if not quote: raise HTTPException(status_code=404,detail="Supplier quote was not found.")
    if quote["status"]=="selected": return {"quotation_id":quotation_id,"status":"selected"}
    if quote["status"]!="received": raise HTTPException(status_code=409,detail="Only a received supplier quote can be selected.")
    await session.execute(text("UPDATE rhv.supplier_quotation SET status='declined' WHERE rfq_id=:rfq AND status='received' AND id<>:id"),
        {"rfq":quote["rfq_id"],"id":quotation_id})
    await session.execute(text("UPDATE rhv.supplier_quotation SET status='selected' WHERE id=:id"),{"id":quotation_id})
    await write_audit_log(session,user.id,"supplier_quotation.selected","purchase_request",quote["purchase_request_id"],{"quotation_id":quotation_id})
    await session.commit()
    return {"quotation_id":quotation_id,"status":"selected","next_action":"Prepare a purchase order for the selected supplier"}



@router.get("/procurement/requests/{request_id}/history",summary="View purchase request actions")
async def purchase_request_history(request_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"procurement.read")
    result=await session.execute(text("""SELECT id,action,actor_user_id,occurred_at,details FROM rhv.audit_log
        WHERE entity_type='purchase_request' AND entity_id=:id ORDER BY occurred_at"""),{"id":request_id})
    return {"items":[dict(r) for r in result.mappings()]}
