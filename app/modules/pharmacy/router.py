from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Header, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (CurrentUser, get_current_user, get_permission_location_scope,
    user_can_use_location, user_has_permission)
from app.core.pagination import Page
from app.core.services import create_document_number, validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.workflows.service import has_active_workflow, start_workflow_for_trigger
from app.modules.inventory.schemas import MovementCreate, MovementLineInput
from app.modules.inventory.service import create_movement, post_movement
from app.modules.pharmacy.schemas import (DispenseConfirm, PharmacyIssueCreate, PharmacyReturnCreate,
    PharmacyReversal)

router=APIRouter()
DbSession=Annotated[AsyncSession,Depends(get_db_session)]
SignedInUser=Annotated[CurrentUser,Depends(get_current_user)]


async def require(session:AsyncSession,user:CurrentUser,permission:str):
    if not await user_has_permission(session,user.id,permission):raise HTTPException(status_code=403,detail="You are not allowed to do that.")


async def allowed_locations(session:AsyncSession,user:CurrentUser,permission:str):
    scope=await get_permission_location_scope(session,user.id,permission)
    if scope==[] and not await user_has_permission(session,user.id,permission):raise HTTPException(status_code=403,detail="You are not allowed to view pharmacy records.")
    return scope


@router.get("/pharmacy/overview",summary="See pharmacy stock and work summary")
async def overview(user:SignedInUser,session:DbSession,location_id:UUID|None=None):
    scope=await allowed_locations(session,user,"pharmacy.read")
    if location_id and not await user_can_use_location(session,user.id,"pharmacy.read",location_id):raise HTTPException(status_code=403,detail="You cannot view pharmacy stock at that location.")
    result=await session.execute(text("""SELECT count(DISTINCT b.product_id) AS products_with_stock,
        (SELECT count(*) FROM rhv.pharmacy_issue i WHERE i.issued_at>=current_date
          AND (:global_scope OR i.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:location AS uuid) IS NULL OR i.location_id=CAST(:location AS uuid))) AS issues_today
        FROM rhv.inventory_balance b WHERE (:global_scope OR b.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:location AS uuid) IS NULL OR b.location_id=CAST(:location AS uuid))"""),{"global_scope":scope is None,"locations":scope or [],"location":location_id})
    return dict(result.mappings().one())


@router.get("/pharmacy/stock",summary="Search pharmacy stock")
async def pharmacy_stock(user:SignedInUser,session:DbSession,q:str|None=None,location_id:UUID|None=None,
    limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    scope=await allowed_locations(session,user,"pharmacy.read");Page(limit,offset).validate()
    if location_id and not await user_can_use_location(session,user.id,"pharmacy.read",location_id):raise HTTPException(status_code=403,detail="You cannot view stock at that location.")
    result=await session.execute(text("""SELECT p.id AS product_id,p.sku,p.name,u.code AS unit_code,b.location_id,l.name AS location_name,
        b.on_hand,b.reserved,b.on_hand-b.reserved AS available FROM rhv.inventory_balance b
        JOIN rhv.product p ON p.id=b.product_id JOIN rhv.unit_of_measure u ON u.id=p.base_unit_id JOIN rhv.storage_location l ON l.id=b.location_id
        WHERE p.is_active AND p.is_stockable AND (:global_scope OR b.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:location AS uuid) IS NULL OR b.location_id=CAST(:location AS uuid))
          AND (CAST(:q AS text) IS NULL OR p.name ILIKE '%'||CAST(:q AS text)||'%' OR p.sku ILIKE '%'||CAST(:q AS text)||'%')
        ORDER BY p.name,l.name LIMIT :limit OFFSET :offset"""),{"global_scope":scope is None,"locations":scope or [],"location":location_id,"q":q.strip() if q else None,"limit":limit,"offset":offset})
    rows=[]
    for row in result.mappings():
        if location_id is None or await user_can_use_location(session,user.id,"pharmacy.read",row["location_id"]):rows.append(dict(row))
    return {"items":rows,"limit":limit,"offset":offset}


@router.get("/pharmacy/stock/{product_id}/batches",summary="See available batches and expiry dates")
async def product_batches(product_id:UUID,user:SignedInUser,session:DbSession,location_id:UUID|None=None):
    scope=await allowed_locations(session,user,"pharmacy.read")
    if location_id and not await user_can_use_location(session,user.id,"pharmacy.read",location_id):raise HTTPException(status_code=403,detail="You cannot view stock at that location.")
    result=await session.execute(text("""SELECT b.id AS batch_id,b.batch_no,b.expiry_date,bb.location_id,bb.on_hand
        FROM rhv.stock_batch b JOIN rhv.inventory_batch_balance bb ON bb.batch_id=b.id
        WHERE b.product_id=:product AND bb.on_hand>0 AND (:global_scope OR bb.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:location AS uuid) IS NULL OR bb.location_id=CAST(:location AS uuid))
        ORDER BY b.expiry_date NULLS LAST,b.batch_no"""),{"product":product_id,"global_scope":scope is None,"locations":scope or [],"location":location_id})
    rows=[]
    for row in result.mappings():
        if location_id is None and not await user_can_use_location(session,user.id,"pharmacy.read",row["location_id"]):continue
        rows.append(dict(row))
    return {"batches":rows}


@router.get("/pharmacy/prescriptions/lookup",summary="Look up an EMR prescription reference")
async def prescription_lookup(user:SignedInUser,session:DbSession,prescription_id:str=Query(min_length=1,max_length=120),
    location_id:UUID=Query()):
    if not await user_can_use_location(session,user.id,"pharmacy.read",location_id):
        raise HTTPException(status_code=403,detail="Choose a pharmacy location you are allowed to use.")
    result=await session.execute(text("""SELECT pr.id,pr.patient_pid,pr.prescription_id,pr.encounter_id,es.name AS source_system,pr.created_at
        FROM rhv.prescription_reference pr JOIN rhv.external_system es ON es.id=pr.system_id WHERE pr.prescription_id=:id"""),{"id":prescription_id.strip()})
    row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="No matching prescription reference was found.")
    return dict(row)


@router.post("/pharmacy/issues",status_code=201,summary="Start a dispensing record")
async def create_pharmacy_issue(payload:PharmacyIssueCreate,user:SignedInUser,session:DbSession):
    
    if not await user_can_use_location(session,user.id,"pharmacy.manage",payload.location_id):raise HTTPException(status_code=403,detail="You cannot dispense from that location.")
    if payload.prescription_reference_id:
        exists=await session.execute(text("SELECT 1 FROM rhv.prescription_reference WHERE id=:id"),{"id":payload.prescription_reference_id})
        if not exists.first():raise HTTPException(status_code=422,detail="The prescription reference was not found.")
    number=await create_document_number(session,"RX")
    row=(await session.execute(text("""INSERT INTO rhv.pharmacy_issue(prescription_reference_id,issue_no,location_id,issued_by)
        VALUES (:prescription,:no,:location,:user) RETURNING id,issue_no,prescription_reference_id,location_id,issued_at"""),
        {"prescription":payload.prescription_reference_id,"no":number,"location":payload.location_id,"user":user.id})).mappings().one()
    issue=dict(row);await session.commit();return issue


@router.get("/pharmacy/issues",summary="Search previous dispensing records")
async def list_issues(user:SignedInUser,session:DbSession,q:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    scope=await allowed_locations(session,user,"pharmacy.read");Page(limit,offset).validate()
    result=await session.execute(text("""SELECT i.id,i.issue_no,i.location_id,l.name AS location_name,i.issued_at,
        pr.patient_pid,pr.prescription_id,count(il.id) AS line_count FROM rhv.pharmacy_issue i
        JOIN rhv.storage_location l ON l.id=i.location_id LEFT JOIN rhv.prescription_reference pr ON pr.id=i.prescription_reference_id
        LEFT JOIN rhv.pharmacy_issue_line il ON il.issue_id=i.id
        WHERE (:global_scope OR i.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:q AS text) IS NULL OR i.issue_no ILIKE '%'||CAST(:q AS text)||'%' OR pr.patient_pid ILIKE '%'||CAST(:q AS text)||'%' OR pr.prescription_id ILIKE '%'||CAST(:q AS text)||'%')
        GROUP BY i.id,l.name,pr.patient_pid,pr.prescription_id ORDER BY i.issued_at DESC LIMIT :limit OFFSET :offset"""),{"global_scope":scope is None,"locations":scope or [],"q":q.strip() if q else None,"limit":limit,"offset":offset})
    items=[]
    for row in result.mappings():
        if await user_can_use_location(session,user.id,"pharmacy.read",row["location_id"]):items.append(dict(row))
    return {"items":items,"limit":limit,"offset":offset}


@router.get("/pharmacy/issues/{issue_id}",summary="View a dispensing record")
async def get_issue(issue_id:UUID,user:SignedInUser,session:DbSession):
    scope=await allowed_locations(session,user,"pharmacy.read")
    issue=(await session.execute(text("""SELECT i.*,pr.patient_pid,pr.prescription_id,pr.encounter_id FROM rhv.pharmacy_issue i
        LEFT JOIN rhv.prescription_reference pr ON pr.id=i.prescription_reference_id WHERE i.id=:id"""),{"id":issue_id})).mappings().first()
    if not issue:raise HTTPException(status_code=404,detail="Dispensing record was not found.")
    if scope is not None and issue["location_id"] not in scope:raise HTTPException(status_code=403,detail="You cannot view this dispensing record.")
    lines=await session.execute(text("SELECT il.*,p.name AS product_name,b.batch_no FROM rhv.pharmacy_issue_line il JOIN rhv.product p ON p.id=il.product_id LEFT JOIN rhv.stock_batch b ON b.id=il.batch_id WHERE il.issue_id=:id ORDER BY p.name"),{"id":issue_id})
    details=await session.execute(text("""SELECT d.*,il.product_id,p.name AS product_name
        FROM rhv.pharmacy_dispense_detail d JOIN rhv.pharmacy_issue_line il ON il.id=d.issue_line_id
        JOIN rhv.product p ON p.id=il.product_id WHERE il.issue_id=:id ORDER BY p.name,d.id"""),{"id":issue_id})
    return {"issue":dict(issue),"lines":[dict(r) for r in lines.mappings()],
        "sale_and_ward_details":[dict(r) for r in details.mappings()]}


@router.post("/pharmacy/issues/{issue_id}/dispense",summary="Confirm quantities actually dispensed")
async def dispense(issue_id:UUID,payload:DispenseConfirm,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    key=validate_idempotency_key(idempotency_key)
    issue=(await session.execute(text("SELECT id,issue_no,location_id,movement_id FROM rhv.pharmacy_issue WHERE id=:id FOR UPDATE"),{"id":issue_id})).mappings().first()
    if not issue:raise HTTPException(status_code=404,detail="Dispensing record was not found.")
    if not await user_can_use_location(session,user.id,"pharmacy.manage",issue["location_id"]):raise HTTPException(status_code=403,detail="You cannot dispense from that location.")
    if issue["movement_id"]:
        return {"issue_id":issue_id,"movement_id":issue["movement_id"],"status":"dispensed"}
    movement_lines=[MovementLineInput(product_id=line.product_id,location_id=issue["location_id"],batch_id=line.batch_id,quantity=line.quantity)
        for line in payload.lines]
    movement_payload=MovementCreate(reason=f"Pharmacy issue {issue['issue_no']}",reference_type="pharmacy_issue",reference_id=issue_id,lines=movement_lines)
    movement=await create_movement(session,user.id,"issue",key,movement_payload,commit=False)
    await post_movement(session,user.id,movement["id"],commit=False)
    for line in payload.lines:
        movement_line=(await session.execute(text("""SELECT id FROM rhv.stock_movement_line WHERE movement_id=:movement
            AND product_id=:product AND location_id=:location AND batch_id IS NOT DISTINCT FROM CAST(:batch AS uuid)"""),
            {"movement":movement["id"],"product":line.product_id,"location":issue["location_id"],"batch":line.batch_id})).scalar_one()
        await session.execute(text("INSERT INTO rhv.pharmacy_issue_line(issue_id,product_id,batch_id,quantity,movement_line_id) VALUES (:issue,:product,:batch,:qty,:movement_line)"),
            {"issue":issue_id,"product":line.product_id,"batch":line.batch_id,"qty":line.quantity,"movement_line":movement_line})
    await session.execute(text("UPDATE rhv.pharmacy_issue SET movement_id=:movement,issued_at=now(),issued_by=:actor WHERE id=:id"),{"movement":movement["id"],"actor":user.id,"id":issue_id})
    await write_audit_log(session,user.id,"pharmacy_issue.dispensed","pharmacy_issue",issue_id,{"movement_id":movement["id"]})
    await session.commit();return {"issue_id":issue_id,"movement_id":movement["id"],"status":"dispensed","next_action":"Dispensing completed"}


@router.post("/pharmacy/issues/{issue_id}/reverse",summary="Reverse a dispensing record")
async def reverse_issue(issue_id:UUID,payload:PharmacyReversal,user:SignedInUser,session:DbSession):
    issue=(await session.execute(text("SELECT id,location_id,movement_id FROM rhv.pharmacy_issue WHERE id=:id FOR UPDATE"),{"id":issue_id})).mappings().first()
    if not issue or not issue["movement_id"]:raise HTTPException(status_code=404,detail="A posted dispensing record was not found.")
    if not await user_can_use_location(session,user.id,"pharmacy.manage",issue["location_id"]):raise HTTPException(status_code=403,detail="You cannot reverse a dispensing record at that location.")
    prior=await session.execute(text("SELECT id FROM rhv.stock_movement WHERE reversal_of_id=:id AND status IN ('posted','reversed')"),{"id":issue["movement_id"]})
    prior_id=prior.scalar_one_or_none()
    if prior_id:return {"issue_id":issue_id,"reversal_movement_id":prior_id,"status":"reversed"}
    result=await session.execute(text("SELECT rhv.create_stock_reversal(:movement,:actor,:reason)"),{"movement":issue["movement_id"],"actor":user.id,"reason":payload.reason or "Authorised pharmacy reversal"})
    reversal_id=result.scalar_one()
    await write_audit_log(session,user.id,"pharmacy_issue.reversed","pharmacy_issue",issue_id,{"reversal_id":reversal_id,"reason":payload.reason})
    await session.commit();return {"issue_id":issue_id,"reversal_movement_id":reversal_id,"status":"reversed"}


@router.post("/pharmacy/returns",status_code=201,summary="Start a return against an original issue")
async def create_return(payload:PharmacyReturnCreate,user:SignedInUser,session:DbSession):
    
    issue=(await session.execute(text("SELECT id,location_id FROM rhv.pharmacy_issue WHERE id=:id"),{"id":payload.issue_id})).mappings().first()
    if not issue:raise HTTPException(status_code=404,detail="Original dispensing record was not found.")
    if not await user_can_use_location(session,user.id,"pharmacy.manage",issue["location_id"]):raise HTTPException(status_code=403,detail="You cannot process returns for that pharmacy location.")
    number=await create_document_number(session,"PRT")
    result=await session.execute(text("INSERT INTO rhv.pharmacy_return(issue_id,return_no,disposition) VALUES (:issue,:no,:disposition) RETURNING id,issue_id,return_no,disposition,status"),
        {"issue":payload.issue_id,"no":number,"disposition":payload.disposition})
    record=dict(result.mappings().one())
    for line in payload.lines:
        original_line=await session.execute(text("SELECT id FROM rhv.pharmacy_issue_line WHERE id=:line AND issue_id=:issue FOR UPDATE"),
            {"line":line.issue_line_id,"issue":payload.issue_id})
        if not original_line.first():raise HTTPException(status_code=422,detail="A return item must belong to the original dispensing record.")
        await session.execute(text("INSERT INTO rhv.pharmacy_return_line(return_id,issue_line_id,quantity) VALUES (:return,:line,:quantity)"),
            {"return":record["id"],"line":line.issue_line_id,"quantity":line.quantity})
    workflow_id=await start_workflow_for_trigger(session,"pharmacy_return.prepared","pharmacy_return",record["id"])
    await session.commit()
    if workflow_id:record.update({"workflow_instance_id":workflow_id,"next_action":"Waiting for approval"})
    return record


@router.get("/pharmacy/returns/{return_id}",summary="View a pharmacy return")
async def get_return(return_id:UUID,user:SignedInUser,session:DbSession):
    scope=await allowed_locations(session,user,"pharmacy.read")
    result=await session.execute(text("SELECT r.*,i.location_id FROM rhv.pharmacy_return r JOIN rhv.pharmacy_issue i ON i.id=r.issue_id WHERE r.id=:id"),{"id":return_id});row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Pharmacy return was not found.")
    if scope is not None and row["location_id"] not in scope:raise HTTPException(status_code=403,detail="You cannot view this return.")
    lines=await session.execute(text("SELECT rl.*,il.product_id,p.name AS product_name FROM rhv.pharmacy_return_line rl JOIN rhv.pharmacy_issue_line il ON il.id=rl.issue_line_id JOIN rhv.product p ON p.id=il.product_id WHERE rl.return_id=:id"),{"id":return_id})
    return {"return":dict(row),"lines":[dict(r) for r in lines.mappings()]}


@router.post("/pharmacy/returns/{return_id}/confirm",summary="Confirm returned quantities and disposition")
async def confirm_return(return_id:UUID,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    key=validate_idempotency_key(idempotency_key)
    returned=(await session.execute(text("SELECT r.id,r.return_no,r.issue_id,r.disposition,r.status,r.movement_id,i.location_id FROM rhv.pharmacy_return r JOIN rhv.pharmacy_issue i ON i.id=r.issue_id WHERE r.id=:id FOR UPDATE OF r"),{"id":return_id})).mappings().first()
    if not returned:raise HTTPException(status_code=404,detail="Pharmacy return was not found.")
    if returned["status"]=="confirmed":return {"return_id":return_id,"status":"confirmed","movement_id":returned["movement_id"]}
    if await has_active_workflow(session,"pharmacy_return",return_id):
        raise HTTPException(status_code=409,detail="This return is waiting for its configured workflow approval.")
    if returned["status"] not in {"draft","approved"}:raise HTTPException(status_code=409,detail="Only a prepared or approved return can be confirmed.")
    if not await user_can_use_location(session,user.id,"pharmacy.manage",returned["location_id"]):raise HTTPException(status_code=403,detail="You cannot confirm returns for that location.")
    movement_id=None
    if returned["disposition"]=="restock":
        rows=await session.execute(text("""SELECT il.product_id,il.batch_id,rl.quantity FROM rhv.pharmacy_return_line rl
            JOIN rhv.pharmacy_issue_line il ON il.id=rl.issue_line_id WHERE rl.return_id=:id"""),{"id":return_id})
        aggregated={}
        for line in rows.mappings():
            token=(line["product_id"],line["batch_id"])
            aggregated[token]=aggregated.get(token,0)+line["quantity"]
        lines=[MovementLineInput(product_id=product,location_id=returned["location_id"],batch_id=batch,quantity=quantity)
            for (product,batch),quantity in aggregated.items()]
        if not lines:raise HTTPException(status_code=422,detail="Add return quantities before confirming this return.")
        movement=await create_movement(session,user.id,"return",key,MovementCreate(reason=f"Pharmacy return {returned['return_no']}",reference_type="pharmacy_return",reference_id=return_id,lines=lines),commit=False)
        await post_movement(session,user.id,movement["id"],commit=False);movement_id=movement["id"]
    await session.execute(text("UPDATE rhv.pharmacy_return SET status='confirmed',movement_id=:movement,returned_at=now() WHERE id=:id"),{"movement":movement_id,"id":return_id})
    await write_audit_log(session,user.id,"pharmacy_return.confirmed","pharmacy_return",return_id,{"disposition":returned["disposition"],"movement_id":movement_id})
    await session.commit();return {"return_id":return_id,"status":"confirmed","movement_id":movement_id}


@router.get("/pharmacy/reports/dispensing",summary="Summarise dispensed items")
async def report_dispensing(user:SignedInUser,session:DbSession):
    scope=await allowed_locations(session,user,"pharmacy.read")
    rows=await session.execute(text("""SELECT date_trunc('month',i.issued_at)::date month,i.location_id,p.id product_id,p.name product_name,
        count(DISTINCT i.id) issue_count,sum(il.quantity) quantity_dispensed,
        coalesce(sum(d.sold_quantity),0) sold_quantity,coalesce(sum(d.ward_quantity),0) ward_quantity,
        coalesce(sum(d.sold_quantity*d.sale_unit_price),0) recorded_sales_revenue,
        CASE WHEN sum(d.sold_quantity) IS NULL OR bool_or(d.sold_quantity>0 AND NOT ml.cost_known) THEN NULL
          ELSE coalesce(sum(d.sold_quantity*d.sale_unit_price),0)-coalesce(sum(d.sold_quantity*ml.unit_cost),0)
          END estimated_gross_profit
        FROM rhv.pharmacy_issue i JOIN rhv.pharmacy_issue_line il ON il.issue_id=i.id
        JOIN rhv.product p ON p.id=il.product_id
        LEFT JOIN rhv.pharmacy_dispense_detail d ON d.issue_line_id=il.id
        LEFT JOIN rhv.stock_movement_line ml ON ml.id=il.movement_line_id
        WHERE (CAST(:scope AS uuid[]) IS NULL OR i.location_id=ANY(CAST(:scope AS uuid[])))
        GROUP BY 1,i.location_id,p.id,p.name ORDER BY 1 DESC,p.name"""),{"scope":scope})
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/pharmacy/reports/returns",summary="Summarise pharmacy returns")
async def report_returns(user:SignedInUser,session:DbSession):
    scope=await allowed_locations(session,user,"pharmacy.read")
    rows=await session.execute(text("""SELECT date_trunc('month',r.returned_at)::date month,i.location_id,r.disposition,r.status,
        count(DISTINCT r.id) return_count,sum(rl.quantity) quantity_returned
        FROM rhv.pharmacy_return r JOIN rhv.pharmacy_issue i ON i.id=r.issue_id
        LEFT JOIN rhv.pharmacy_return_line rl ON rl.return_id=r.id
        WHERE (CAST(:scope AS uuid[]) IS NULL OR i.location_id=ANY(CAST(:scope AS uuid[])))
        GROUP BY 1,i.location_id,r.disposition,r.status ORDER BY 1 DESC,r.disposition"""),{"scope":scope})
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/pharmacy/reports/expiry",summary="Find expired and soon-to-expire pharmacy stock")
async def report_expiry(user:SignedInUser,session:DbSession,days:int=Query(90,ge=1,le=365)):
    scope=await allowed_locations(session,user,"pharmacy.read")
    rows=await session.execute(text("""SELECT b.location_id,l.name location_name,p.id product_id,p.name product_name,
        sb.id batch_id,sb.batch_no,sb.expiry_date,b.on_hand
        FROM rhv.inventory_batch_balance b JOIN rhv.stock_batch sb ON sb.id=b.batch_id
        JOIN rhv.product p ON p.id=b.product_id JOIN rhv.storage_location l ON l.id=b.location_id
        WHERE b.on_hand>0 AND sb.expiry_date<=current_date+CAST(:days AS integer)
          AND (CAST(:scope AS uuid[]) IS NULL OR b.location_id=ANY(CAST(:scope AS uuid[])))
        ORDER BY sb.expiry_date,p.name"""),{"days":days,"scope":scope})
    return {"items":[dict(r) for r in rows.mappings()],"days_ahead":days}