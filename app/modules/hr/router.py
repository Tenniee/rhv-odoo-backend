from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (CurrentUser, get_current_user, get_permission_department_scope,
    user_has_permission)
from app.core.pagination import Page
from app.core.services import create_document_number, validate_idempotency_key, write_audit_log
from app.core.services import record_correction
from app.db.session import get_db_session
from app.modules.workflows.service import has_active_workflow, start_workflow_for_trigger
from app.modules.hr.schemas import (LeaveAdjustmentCreate, LeaveDecision, LeaveEntitlementCreate,
    LeaveRequestCreate, HrEmployeePatch)

router=APIRouter()
DbSession=Annotated[AsyncSession,Depends(get_db_session)]
SignedInUser=Annotated[CurrentUser,Depends(get_current_user)]


async def employee_access(employee_id:UUID,user:CurrentUser,session:AsyncSession,permission:str):
    if user.employee_id==employee_id and permission=="hr.read":return
    result=await session.execute(text("SELECT department_id FROM rhv.employee WHERE id=:id"),{"id":employee_id})
    department_id=result.scalar_one_or_none()
    if department_id is None or not await user_has_permission(session,user.id,permission,department_id=department_id):
        raise HTTPException(status_code=403,detail="You cannot view or change this employee's HR records.")


@router.get("/hr/overview",summary="See HR work summary")
async def hr_overview(user:SignedInUser,session:DbSession):
    scope=await get_permission_department_scope(session,user.id,"hr.read")
    if scope==[] and not await user_has_permission(session,user.id,"hr.read"):raise HTTPException(status_code=403,detail="You are not allowed to view HR records.")
    result=await session.execute(text("""SELECT count(*) FILTER (WHERE is_active) AS active_employees,
        count(*) FILTER (WHERE NOT is_active) AS inactive_employees FROM rhv.employee
        WHERE (:global_scope OR department_id=ANY(CAST(:scope AS uuid[])))"""),{"global_scope":scope is None,"scope":scope or []})
    return dict(result.mappings().one())


@router.get("/hr/employees",summary="Search employees for HR")
async def hr_employees(user:SignedInUser,session:DbSession,q:str|None=None,department_id:UUID|None=None,
    limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    Page(limit,offset).validate();scope=await get_permission_department_scope(session,user.id,"hr.read")
    if scope==[] and user.employee_id is None and not await user_has_permission(session,user.id,"hr.read"):
        raise HTTPException(status_code=403,detail="You are not allowed to view HR records.")
    if department_id is not None and scope is not None and department_id not in scope and not await user_has_permission(session,user.id,"hr.read",department_id=department_id):
        raise HTTPException(status_code=403,detail="You cannot view employees in that department.")
    result=await session.execute(text("""SELECT e.id,e.employee_no,e.first_name,e.last_name,e.email,e.phone,e.department_id,d.name AS department_name,
        e.employee_category,e.hired_on,e.ended_on,e.is_active FROM rhv.employee e LEFT JOIN rhv.department d ON d.id=e.department_id
        WHERE (:global_scope OR e.department_id = ANY(CAST(:scope AS uuid[])))
        AND (
            CAST(:department AS uuid) IS NULL
            OR e.department_id = CAST(:department AS uuid)
        )
        AND (
            CAST(:q AS text) IS NULL
            OR e.employee_no ILIKE '%' || CAST(:q AS text) || '%'
            OR e.first_name ILIKE '%' || CAST(:q AS text) || '%'
            OR e.last_name ILIKE '%' || CAST(:q AS text) || '%'
        )
        ORDER BY e.last_name,e.first_name LIMIT :limit OFFSET :offset"""),{"global_scope":scope is None,"scope":scope or [],"department":department_id,"q":q.strip() if q else None,"limit":limit,"offset":offset})
    rows=[dict(r) for r in result.mappings()]
    if user.employee_id and not rows:
        self_row=await session.execute(text("SELECT id,employee_no,first_name,last_name,email,phone,department_id,employee_category,hired_on,ended_on,is_active FROM rhv.employee WHERE id=:id AND (:q IS NULL OR employee_no ILIKE '%'||:q||'%' OR first_name ILIKE '%'||:q||'%' OR last_name ILIKE '%'||:q||'%')"),{"id":user.employee_id,"q":q.strip() if q else None})
        rows=[dict(self_row.mappings().one())] if self_row.first() else []
    return {"items":rows,"limit":limit,"offset":offset}


@router.get("/hr/employees/{employee_id}",summary="View an employee's HR details")
async def get_hr_employee(employee_id:UUID,user:SignedInUser,session:DbSession):
    await employee_access(employee_id,user,session,"hr.read")
    result=await session.execute(text("""SELECT e.id,e.employee_no,e.first_name,e.last_name,e.email,e.phone,e.department_id,d.name AS department_name,
        e.employee_category,e.hired_on,e.ended_on,e.is_active FROM rhv.employee e LEFT JOIN rhv.department d ON d.id=e.department_id WHERE e.id=:id"""),{"id":employee_id})
    row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Employee was not found.")
    return dict(row)


@router.patch("/hr/employees/{employee_id}",summary="Update authorised HR details")
async def patch_hr_employee(employee_id:UUID,payload:HrEmployeePatch,user:SignedInUser,session:DbSession):
    await employee_access(employee_id,user,session,"hr.manage")
    changes=payload.model_dump(exclude_unset=True,exclude={"reason"})
    if not changes:raise HTTPException(status_code=422,detail="Choose at least one HR detail to update.")
    if not payload.reason or not payload.reason.strip():raise HTTPException(status_code=422,detail="Add a reason for this HR record correction.")
    old=(await session.execute(text("SELECT employee_category,hired_on,ended_on,is_active FROM rhv.employee WHERE id=:id FOR UPDATE"),{"id":employee_id})).mappings().one()
    assignments=",".join(f"{name}=:{name}" for name in changes)
    changes["id"]=employee_id
    row=(await session.execute(text(f"UPDATE rhv.employee SET {assignments},updated_at=now() WHERE id=:id RETURNING employee_category,hired_on,ended_on,is_active"),changes)).mappings().one()
    await record_correction(session,user.id,"employee",employee_id,dict(old),dict(row),payload.reason)
    await session.commit();return {"employee_id":employee_id,"message":"HR details updated with a correction record."}


@router.post("/hr/leave-entitlements",status_code=201,summary="Grant a leave entitlement")
async def grant_entitlement(payload:LeaveEntitlementCreate,user:SignedInUser,session:DbSession):
    await employee_access(payload.employee_id,user,session,"hr.manage")
    result=await session.execute(text("""INSERT INTO rhv.leave_entitlement(employee_id,policy_id,entitlement_year,starts_on,ends_on,granted_amount)
        VALUES (:employee,:policy,:year,:starts,:ends,:amount) RETURNING id,employee_id,policy_id,entitlement_year,starts_on,ends_on,granted_amount"""),
        {"employee":payload.employee_id,"policy":payload.policy_id,"year":payload.entitlement_year,"starts":payload.starts_on,"ends":payload.ends_on,"amount":payload.granted_amount})
    entitlement=dict(result.mappings().one())
    if payload.granted_amount>0:
        await session.execute(text("""INSERT INTO rhv.leave_ledger_entry(entitlement_id,entry_type,amount,created_by)
            VALUES (:id,'grant',:amount,:actor)"""),{"id":entitlement["id"],"amount":payload.granted_amount,"actor":user.id})
    await write_audit_log(session,user.id,"leave_entitlement.granted","employee",payload.employee_id,{"entitlement_id":entitlement["id"],"amount":payload.granted_amount})
    await session.commit();return entitlement


@router.get("/hr/leave-entitlements",summary="List leave entitlements")
async def list_entitlements(user:SignedInUser,session:DbSession,employee_id:UUID|None=None,year:int|None=None,
    limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    Page(limit,offset).validate()
    if employee_id:
        await employee_access(employee_id,user,session,"hr.read")
    elif not await user_has_permission(session,user.id,"hr.read"):
        raise HTTPException(status_code=403,detail="Choose your employee record or ask HR to view entitlements.")
    result=await session.execute(text("""SELECT le.id,le.employee_id,e.employee_no,e.first_name,e.last_name,le.policy_id,p.name AS policy_name,
        le.entitlement_year,le.starts_on,le.ends_on,le.granted_amount,p.unit,
        coalesce((SELECT sum(amount) FROM rhv.leave_ledger_entry ll WHERE ll.entitlement_id=le.id),0) AS balance
        FROM rhv.leave_entitlement le JOIN rhv.employee e ON e.id=le.employee_id JOIN rhv.leave_policy p ON p.id=le.policy_id
        WHERE (
            CAST(:employee AS uuid) IS NULL
            OR le.employee_id = CAST(:employee AS uuid)
        )
        AND (
            CAST(:year AS integer) IS NULL
            OR le.entitlement_year = CAST(:year AS integer)
        )
        ORDER BY le.entitlement_year DESC,e.last_name LIMIT :limit OFFSET :offset"""),{"employee":employee_id,"year":year,"limit":limit,"offset":offset})
    items=[]
    for row in result.mappings():
        if employee_id or await user_has_permission(session,user.id,"hr.read",department_id=await _employee_department(session,row["employee_id"])):
            items.append(dict(row))
    return {"items":items,"limit":limit,"offset":offset}


async def _employee_department(session:AsyncSession,employee_id:UUID):
    return (await session.execute(text("SELECT department_id FROM rhv.employee WHERE id=:id"),{"id":employee_id})).scalar_one_or_none()


@router.get("/hr/leave-entitlements/{entitlement_id}",summary="View granted, used and remaining leave")
async def get_entitlement(entitlement_id:UUID,user:SignedInUser,session:DbSession):
    row=(await session.execute(text("""SELECT le.id,le.employee_id,e.employee_no,e.first_name,e.last_name,p.name AS policy_name,p.unit,
        le.entitlement_year,le.starts_on,le.ends_on,le.granted_amount,coalesce(sum(ll.amount),0) AS remaining
        FROM rhv.leave_entitlement le JOIN rhv.employee e ON e.id=le.employee_id JOIN rhv.leave_policy p ON p.id=le.policy_id
        LEFT JOIN rhv.leave_ledger_entry ll ON ll.entitlement_id=le.id WHERE le.id=:id
        GROUP BY le.id,e.employee_no,e.first_name,e.last_name,p.name,p.unit"""),{"id":entitlement_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Leave entitlement was not found.")
    await employee_access(row["employee_id"],user,session,"hr.read")
    record=dict(row);record["used_amount"]=record["granted_amount"]-record["remaining"]
    return record


@router.post("/hr/leave-requests",status_code=201,summary="Submit a leave request")
async def submit_leave_request(payload:LeaveRequestCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    key=validate_idempotency_key(idempotency_key)
    entitlement=(await session.execute(text("SELECT id,employee_id,granted_amount FROM rhv.leave_entitlement WHERE id=:id"),{"id":payload.entitlement_id})).mappings().first()
    if not entitlement:raise HTTPException(status_code=404,detail="Leave entitlement was not found.")
    if user.employee_id!=entitlement["employee_id"] and not await user_has_permission(session,user.id,"hr.manage"):
        raise HTTPException(status_code=403,detail="You can only request leave against your own entitlement.")
    if sum((period.amount for period in payload.periods),start=0)!=payload.requested_amount:
        raise HTTPException(status_code=422,detail="The leave periods must add up to the requested amount.")
    entitlement_detail=await session.execute(text("SELECT starts_on,ends_on FROM rhv.leave_entitlement WHERE id=:id"),{"id":payload.entitlement_id})
    entitlement_range=entitlement_detail.mappings().one()
    if any(period.starts_on>period.ends_on or period.starts_on<entitlement_range["starts_on"] or period.ends_on>entitlement_range["ends_on"] for period in payload.periods):
        raise HTTPException(status_code=422,detail="Each leave period must fall within the entitlement dates.")
    old=await session.execute(text("SELECT id,status,requested_amount,entitlement_id FROM rhv.leave_request WHERE idempotency_key=:key"),{"key":key})
    previous=old.mappings().first()
    if previous:
        if previous["requested_amount"]!=payload.requested_amount or previous["entitlement_id"]!=payload.entitlement_id:raise HTTPException(status_code=409,detail="This Idempotency-Key belongs to a different leave request.")
        return dict(previous)
    result=await session.execute(text("""INSERT INTO rhv.leave_request(employee_id,entitlement_id,requested_amount,idempotency_key,status,submitted_at)
        VALUES (:employee,:entitlement,:amount,:key,'submitted',now()) RETURNING id,employee_id,entitlement_id,status,requested_amount"""),
        {"employee":entitlement["employee_id"],"entitlement":payload.entitlement_id,"amount":payload.requested_amount,"key":key})
    request=dict(result.mappings().one())
    for period in payload.periods:
        await session.execute(text("INSERT INTO rhv.leave_request_period(request_id,starts_on,ends_on,amount) VALUES (:id,:starts,:ends,:amount)"),
            {"id":request["id"],"starts":period.starts_on,"ends":period.ends_on,"amount":period.amount})
    workflow_id=await start_workflow_for_trigger(session,"leave_request.submitted","leave_request",request["id"])
    await session.commit()
    if workflow_id:request.update({"workflow_instance_id":workflow_id,"next_action":"Waiting for approval"})
    return request


@router.get("/hr/leave-requests",summary="List leave requests I can view")
async def list_leave_requests(user:SignedInUser,session:DbSession,status:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    Page(limit,offset).validate()
    if user.employee_id is None and not await user_has_permission(session,user.id,"hr.read"):raise HTTPException(status_code=403,detail="You are not allowed to view leave requests.")
    result=await session.execute(text("""SELECT r.id,r.employee_id,e.employee_no,e.first_name,e.last_name,r.entitlement_id,r.status,r.requested_amount,r.submitted_at,
        (SELECT p.name FROM rhv.leave_entitlement le JOIN rhv.leave_policy p ON p.id=le.policy_id WHERE le.id=r.entitlement_id) AS policy_name,
        (SELECT min(x.starts_on) FROM rhv.leave_request_period x WHERE x.request_id=r.id) AS starts_on
        FROM rhv.leave_request r JOIN rhv.employee e ON e.id=r.employee_id
        WHERE (
            CAST(:status AS text) IS NULL
            OR r.status = CAST(:status AS text)
        ) 
        ORDER BY r.submitted_at DESC NULLS LAST LIMIT :limit OFFSET :offset"""),{"status":status,"limit":limit,"offset":offset})
    items=[]
    for row in result.mappings():
        dept=await _employee_department(session,row["employee_id"])
        if user.employee_id==row["employee_id"] or await user_has_permission(session,user.id,"hr.read",department_id=dept):items.append(dict(row))
    return {"items":items,"limit":limit,"offset":offset}


@router.get("/hr/leave-requests/{request_id}",summary="View a leave request")
async def get_leave_request(request_id:UUID,user:SignedInUser,session:DbSession):
    row=(await session.execute(text("""SELECT r.id,r.employee_id,e.department_id,e.first_name,e.last_name,r.entitlement_id,p.name AS policy_name,p.unit,
        r.status,r.requested_amount,r.submitted_at,
        coalesce((SELECT sum(ll.amount) FROM rhv.leave_ledger_entry ll WHERE ll.entitlement_id=r.entitlement_id),0) AS remaining
        FROM rhv.leave_request r JOIN rhv.employee e ON e.id=r.employee_id
        JOIN rhv.leave_entitlement le ON le.id=r.entitlement_id JOIN rhv.leave_policy p ON p.id=le.policy_id WHERE r.id=:id"""),{"id":request_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Leave request was not found.")
    await employee_access(row["employee_id"],user,session,"hr.read")
    periods=await session.execute(text("SELECT starts_on,ends_on,amount FROM rhv.leave_request_period WHERE request_id=:id ORDER BY starts_on"),{"id":request_id})
    decision=(await session.execute(text("""SELECT action,occurred_at,details->>'reason' AS note FROM rhv.audit_log
        WHERE entity_type='leave_request' AND entity_id=:id AND action IN ('leave_request.approved','leave_request.rejected','leave_request.cancelled')
        ORDER BY occurred_at DESC LIMIT 1"""),{"id":request_id})).mappings().first()
    return {"request":dict(row),"periods":[dict(r) for r in periods.mappings()],"decision":dict(decision) if decision else None}


@router.post("/hr/leave-requests/{request_id}/approve",summary="Approve a leave request")
async def approve_leave_request(request_id:UUID,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    key=validate_idempotency_key(idempotency_key)
    row=(await session.execute(text("SELECT id,employee_id,entitlement_id,status,requested_amount FROM rhv.leave_request WHERE id=:id FOR UPDATE"),{"id":request_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Leave request was not found.")
    await employee_access(row["employee_id"],user,session,"hr.manage")
    if row["status"]=="approved":return {"request_id":request_id,"status":"approved"}
    if row["status"]!="submitted":raise HTTPException(status_code=409,detail="Only a submitted leave request can be approved.")
    if await has_active_workflow(session,"leave_request",request_id):
        raise HTTPException(status_code=409,detail="This leave request is waiting for its configured workflow approval.")
    prior=await session.execute(text("SELECT id,request_id,entitlement_id,amount FROM rhv.leave_ledger_entry WHERE idempotency_key=:key"),{"key":key})
    prior_entry=prior.mappings().first()
    if prior_entry and (prior_entry["request_id"]!=request_id or prior_entry["entitlement_id"]!=row["entitlement_id"] or prior_entry["amount"]!=-row["requested_amount"]):
        raise HTTPException(status_code=409,detail="This Idempotency-Key was used for a different leave balance change.")
    try:
        await session.execute(text("SELECT rhv.apply_leave_deduction(:entitlement,:request,:amount,:key,:actor)"),
            {"entitlement":row["entitlement_id"],"request":request_id,"amount":row["requested_amount"],"key":key,"actor":user.id})
    except DBAPIError as exc:
        raise HTTPException(status_code=409,detail="The leave balance is no longer sufficient to approve this request.") from exc
    await session.execute(text("UPDATE rhv.leave_request SET status='approved' WHERE id=:id"),{"id":request_id})
    await write_audit_log(session,user.id,"leave_request.approved","leave_request",request_id)
    await session.commit();return {"request_id":request_id,"status":"approved","next_action":"Leave approved"}


@router.post("/hr/leave-requests/{request_id}/reject",summary="Reject a leave request")
async def reject_leave_request(request_id:UUID,payload:LeaveDecision,user:SignedInUser,session:DbSession):
    if not payload.reason or not payload.reason.strip():raise HTTPException(status_code=422,detail="Add a reason for rejecting this leave request.")
    row=(await session.execute(text("SELECT id,employee_id,status FROM rhv.leave_request WHERE id=:id FOR UPDATE"),{"id":request_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Leave request was not found.")
    await employee_access(row["employee_id"],user,session,"hr.manage")
    if await has_active_workflow(session,"leave_request",request_id):
        raise HTTPException(status_code=409,detail="This leave request is waiting for its configured workflow approval.")
    if row["status"]!="submitted":raise HTTPException(status_code=409,detail="Only a submitted leave request can be rejected.")
    await session.execute(text("UPDATE rhv.leave_request SET status='rejected' WHERE id=:id"),{"id":request_id})
    await write_audit_log(session,user.id,"leave_request.rejected","leave_request",request_id,{"reason":payload.reason.strip()})
    await session.commit();return {"request_id":request_id,"status":"rejected"}


@router.post("/hr/leave-requests/{request_id}/cancel",summary="Cancel an eligible leave request")
async def cancel_leave_request(request_id:UUID,payload:LeaveDecision,user:SignedInUser,session:DbSession):
    row=(await session.execute(text("SELECT id,employee_id,status,entitlement_id FROM rhv.leave_request WHERE id=:id FOR UPDATE"),{"id":request_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Leave request was not found.")
    if await has_active_workflow(session,"leave_request",request_id):
        raise HTTPException(status_code=409,detail="This leave request cannot be cancelled while it is waiting for workflow approval.")
    if user.employee_id!=row["employee_id"] and not await user_has_permission(session,user.id,"hr.manage",department_id=await _employee_department(session,row["employee_id"])):
        raise HTTPException(status_code=403,detail="You cannot cancel this leave request.")
    if row["status"] not in {"draft","submitted"}:raise HTTPException(status_code=409,detail="An approved leave request requires a controlled balance reversal.")
    await session.execute(text("UPDATE rhv.leave_request SET status='cancelled' WHERE id=:id"),{"id":request_id})
    await write_audit_log(session,user.id,"leave_request.cancelled","leave_request",request_id,{"reason":payload.reason})
    await session.commit();return {"request_id":request_id,"status":"cancelled"}


@router.get("/hr/leave-balances/{employee_id}",summary="View remaining leave balances")
async def leave_balances(employee_id:UUID,user:SignedInUser,session:DbSession):
    await employee_access(employee_id,user,session,"hr.read")
    result=await session.execute(text("""SELECT le.id AS entitlement_id,p.name AS policy_name,p.unit,le.entitlement_year,
        le.granted_amount,coalesce(sum(ll.amount),0) AS remaining
        FROM rhv.leave_entitlement le JOIN rhv.leave_policy p ON p.id=le.policy_id
        LEFT JOIN rhv.leave_ledger_entry ll ON ll.entitlement_id=le.id WHERE le.employee_id=:employee
        GROUP BY le.id,p.name,p.unit ORDER BY le.entitlement_year DESC,p.name"""),{"employee":employee_id})
    return {"employee_id":employee_id,"balances":[dict(r) for r in result.mappings()]}


@router.get("/hr/leave-ledger/{employee_id}",summary="View leave balance history")
async def leave_ledger(employee_id:UUID,user:SignedInUser,session:DbSession):
    await employee_access(employee_id,user,session,"hr.read")
    result=await session.execute(text("""SELECT ll.id,ll.entitlement_id,ll.request_id,ll.entry_type,ll.amount,ll.reverses_entry_id,ll.created_by,ll.created_at
        FROM rhv.leave_ledger_entry ll JOIN rhv.leave_entitlement le ON le.id=ll.entitlement_id
        WHERE le.employee_id=:employee ORDER BY ll.created_at DESC"""),{"employee":employee_id})
    return {"items":[dict(r) for r in result.mappings()]}


@router.post("/hr/leave-adjustments",status_code=201,summary="Make an authorised leave balance correction")
async def adjust_leave_balance(payload:LeaveAdjustmentCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    key=validate_idempotency_key(idempotency_key)
    if payload.amount==0:raise HTTPException(status_code=422,detail="Enter a non-zero balance adjustment.")
    entitlement=(await session.execute(text("SELECT id,employee_id FROM rhv.leave_entitlement WHERE id=:id FOR UPDATE"),{"id":payload.entitlement_id})).mappings().first()
    if not entitlement:raise HTTPException(status_code=404,detail="Leave entitlement was not found.")
    await employee_access(entitlement["employee_id"],user,session,"hr.manage")
    old=await session.execute(text("SELECT id,amount FROM rhv.leave_ledger_entry WHERE idempotency_key=:key"),{"key":key})
    previous=old.mappings().first()
    if previous:
        if previous["amount"]!=payload.amount:raise HTTPException(status_code=409,detail="This Idempotency-Key was used for a different balance change.")
        return dict(previous)
    if payload.amount<0:
        balance=await session.execute(text("SELECT coalesce(sum(amount),0) FROM rhv.leave_ledger_entry WHERE entitlement_id=:id"),{"id":payload.entitlement_id})
        if balance.scalar_one()+payload.amount<0:raise HTTPException(status_code=409,detail="The adjustment cannot reduce the balance below zero.")
    result=await session.execute(text("""INSERT INTO rhv.leave_ledger_entry(entitlement_id,entry_type,amount,idempotency_key,created_by)
        VALUES (:id,'adjustment',:amount,:key,:actor) RETURNING id,amount"""),{"id":payload.entitlement_id,"amount":payload.amount,"key":key,"actor":user.id})
    entry=dict(result.mappings().one())
    await write_audit_log(session,user.id,"leave_balance.adjusted","employee",entitlement["employee_id"],{"entry_id":entry["id"],"amount":payload.amount,"reason":payload.reason.strip()})
    await session.commit();return entry


@router.get("/hr/reports/leave",summary="Summarise leave balances and requests")
async def report_leave(user:SignedInUser,session:DbSession):
    scope=await get_permission_department_scope(session,user.id,"hr.read")
    if scope==[] and not await user_has_permission(session,user.id,"hr.read"):
        raise HTTPException(status_code=403,detail="You are not allowed to view HR reports.")
    rows=await session.execute(text("""SELECT d.id department_id,d.name department_name,
        coalesce(ent.employees_with_entitlements,0) employees_with_entitlements,coalesce(ent.granted,0) granted,
        coalesce(ent.remaining,0) remaining,coalesce(req.pending_requests,0) pending_requests
        FROM rhv.department d
        LEFT JOIN LATERAL (SELECT count(DISTINCT e.id) employees_with_entitlements,sum(le.granted_amount) granted,
            sum(coalesce(ledger.balance,0)) remaining FROM rhv.employee e
            JOIN rhv.leave_entitlement le ON le.employee_id=e.id AND current_date BETWEEN le.starts_on AND le.ends_on
            LEFT JOIN LATERAL (SELECT sum(x.amount) balance FROM rhv.leave_ledger_entry x WHERE x.entitlement_id=le.id) ledger ON true
            WHERE e.department_id=d.id AND e.is_active) ent ON true
        LEFT JOIN LATERAL (SELECT count(*) pending_requests FROM rhv.leave_request lr
            JOIN rhv.employee e ON e.id=lr.employee_id WHERE e.department_id=d.id AND lr.status='submitted') req ON true
        WHERE (:global_scope OR d.id=ANY(CAST(:scope AS uuid[]))) ORDER BY d.name"""),{"global_scope":scope is None,"scope":scope or []})
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/hr/reports/headcount",summary="Summarise current employee headcount")
async def report_headcount(user:SignedInUser,session:DbSession):
    scope=await get_permission_department_scope(session,user.id,"hr.read")
    if scope==[] and not await user_has_permission(session,user.id,"hr.read"):
        raise HTTPException(status_code=403,detail="You are not allowed to view HR reports.")
    rows=await session.execute(text("""SELECT d.id department_id,d.name department_name,
        count(e.id) FILTER(WHERE e.is_active) active_count,count(e.id) FILTER(WHERE NOT e.is_active) inactive_count
        FROM rhv.department d LEFT JOIN rhv.employee e ON e.department_id=d.id
        WHERE (:global_scope OR d.id=ANY(CAST(:scope AS uuid[]))) GROUP BY d.id,d.name ORDER BY d.name"""),
        {"global_scope":scope is None,"scope":scope or []})
    return {"items":[dict(r) for r in rows.mappings()]}



@router.get("/hr/leave-policies",summary="List leave policies that can be granted")
async def list_leave_policies(user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"hr.read"):raise HTTPException(status_code=403,detail="You are not allowed to view HR records.")
    rows=await session.execute(text("""SELECT id,name,employee_category,entitlement_amount,unit FROM rhv.leave_policy
        WHERE effective_to IS NULL OR effective_to>=current_date ORDER BY name"""))
    return {"items":[dict(r) for r in rows.mappings()]}