import json
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import ValidationError

from app.core.auth import (CurrentUser, get_current_user, get_permission_department_scope,
                           user_has_permission)
from app.core.pagination import Page
from app.core.services import validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.organisation.schemas import (DepartmentCreate, DepartmentManagerSet,
    DepartmentPatch, EmployeeCreate, EmployeePatch, EmployeeImportCreate, LocationCreate, LocationPatch, SupervisorSet)

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def require_global(session: AsyncSession, user: CurrentUser, code: str) -> None:
    if not await user_has_permission(session, user.id, code):
        raise HTTPException(status_code=403, detail="You are not allowed to do that.")


async def filtered_employee(employee_id: UUID, session: AsyncSession, user: CurrentUser, code: str) -> dict[str, Any]:
    result = await session.execute(text("""SELECT e.*,d.name AS department_name FROM rhv.employee e
        LEFT JOIN rhv.department d ON d.id=e.department_id WHERE e.id=:id"""), {"id": employee_id})
    row = result.mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Employee was not found.")
    if not await user_has_permission(session, user.id, code, department_id=row["department_id"]):
        raise HTTPException(status_code=403, detail="You cannot view or change this employee record.")
    return dict(row)


@router.get("/departments", summary="List departments")
async def departments(user: SignedInUser, session: DbSession, q: str | None = None,
                      limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    await require_global(session, user, "departments.read")
    Page(limit, offset).validate()
    result = await session.execute(text("""SELECT d.id,d.code,d.name,d.default_manager_employee_id,
        e.first_name||' '||e.last_name AS manager_name,d.is_active
        FROM rhv.department d LEFT JOIN rhv.employee e ON e.id=d.default_manager_employee_id
        WHERE (
            CAST(:q AS text) IS NULL
            OR d.name ILIKE '%' || CAST(:q AS text) || '%'
            OR d.code ILIKE '%' || CAST(:q AS text) || '%'
        )
        ORDER BY d.name LIMIT :limit OFFSET :offset"""),
        {"q": q.strip() if q else None, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}


@router.post("/departments", status_code=201, summary="Create a department")
async def create_department(payload: DepartmentCreate, user: SignedInUser, session: DbSession):
    await require_global(session, user, "departments.manage")
    try:
        result = await session.execute(text("INSERT INTO rhv.department(code,name) VALUES (:code,:name) RETURNING id,code,name,is_active"),
            {"code": payload.code.strip(), "name": payload.name.strip()})
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A department with this name already exists. Please choose a different name.")
    record = dict(result.mappings().one()); await session.commit(); return record


@router.get("/departments/{department_id}", summary="View a department")
async def get_department(department_id: UUID, user: SignedInUser, session: DbSession):
    await require_global(session, user, "departments.read")
    result = await session.execute(text("""SELECT d.id,d.code,d.name,d.default_manager_employee_id,
        e.first_name||' '||e.last_name AS manager_name,d.is_active,d.created_at,d.updated_at
        FROM rhv.department d LEFT JOIN rhv.employee e ON e.id=d.default_manager_employee_id WHERE d.id=:id"""), {"id": department_id})
    row = result.mappings().first()
    if not row: raise HTTPException(status_code=404, detail="Department was not found.")
    return dict(row)


@router.patch("/departments/{department_id}", summary="Update department details")
async def patch_department(department_id: UUID, payload: DepartmentPatch, user: SignedInUser, session: DbSession):
    await require_global(session, user, "departments.manage")
    changes = payload.model_dump(exclude_unset=True)
    if not changes: raise HTTPException(status_code=422, detail="Choose at least one detail to update.")
    assignments = ",".join(f"{key}=:{key}" for key in changes)
    changes["id"] = department_id
    try:
        result = await session.execute(text(f"UPDATE rhv.department SET {assignments},updated_at=now() WHERE id=:id RETURNING id,code,name,default_manager_employee_id,is_active,updated_at"), changes)
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A department with this name or code already exists.")
    row = result.mappings().first()
    if not row: raise HTTPException(status_code=404, detail="Department was not found.")
    await session.commit(); return dict(row)


@router.get("/departments/{department_id}/employees", summary="List employees in a department")
async def department_employees(department_id: UUID, user: SignedInUser, session: DbSession,
    q: str | None = None, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    Page(limit, offset).validate()
    if not await user_has_permission(session, user.id, "employees.read", department_id=department_id):
        raise HTTPException(status_code=403, detail="You cannot view employees in this department.")
    result = await session.execute(text("""SELECT id,employee_no,first_name,last_name,email,phone,department_id,is_active
        FROM rhv.employee WHERE department_id = CAST(:department AS uuid)
        AND (
            CAST(:q AS text) IS NULL
            OR employee_no ILIKE '%' || CAST(:q AS text) || '%'
            OR first_name ILIKE '%' || CAST(:q AS text) || '%'
            OR last_name ILIKE '%' || CAST(:q AS text) || '%'
        )
        ORDER BY last_name,first_name LIMIT :limit OFFSET :offset"""),
        {"department": department_id, "q": q.strip() if q else None, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}


@router.put("/departments/{department_id}/manager", summary="Set the department manager")
async def set_manager(department_id: UUID, payload: DepartmentManagerSet, user: SignedInUser, session: DbSession):
    await require_global(session, user, "departments.manage")
    await session.execute(text("UPDATE rhv.manager_assignment SET valid_to=greatest(valid_from,current_date) WHERE department_id=:dept AND valid_to IS NULL"), {"dept": department_id})
    result = await session.execute(text("UPDATE rhv.department SET default_manager_employee_id=:employee,updated_at=now() WHERE id=:dept RETURNING id"), {"employee": payload.manager_employee_id, "dept": department_id})
    if not result.first(): raise HTTPException(status_code=404, detail="Department was not found.")
    await session.execute(text("INSERT INTO rhv.manager_assignment(department_id,manager_employee_id,valid_from) VALUES (:dept,:employee,current_date)"), {"dept": department_id, "employee": payload.manager_employee_id})
    await session.commit(); return {"message": "Department manager updated."}


@router.get("/locations", summary="List store and stock locations")
async def locations(user: SignedInUser, session: DbSession, q: str | None = None,
                    limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    await require_global(session, user, "locations.read")
    Page(limit, offset).validate()
    result = await session.execute(text("""SELECT id,code,name,owner_department_id,is_active FROM rhv.storage_location
        WHERE (CAST(:q AS text) IS NULL OR name ILIKE '%' || CAST(:q AS text) || '%' OR code ILIKE '%' || CAST(:q AS text) || '%') ORDER BY name LIMIT :limit OFFSET :offset"""),
        {"q": q.strip() if q else None, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}


@router.post("/locations", status_code=201, summary="Create a stock location")
async def create_location(payload: LocationCreate, user: SignedInUser, session: DbSession):
    await require_global(session, user, "locations.manage")
    try:
        result = await session.execute(text("INSERT INTO rhv.storage_location(code,name,owner_department_id) VALUES (:code,:name,:department) RETURNING id,code,name,owner_department_id,is_active"),
            {"code": payload.code.strip(), "name": payload.name.strip(), "department": payload.owner_department_id})
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A location with this name already exists. Please choose a different name.")
    row = dict(result.mappings().one()); await session.commit(); return row


@router.get("/locations/{location_id}", summary="View a location")
async def get_location(location_id: UUID, user: SignedInUser, session: DbSession):
    await require_global(session, user, "locations.read")
    result = await session.execute(text("""SELECT l.id,l.code,l.name,l.owner_department_id,d.name AS owner_department_name,l.is_active,l.created_at,l.updated_at
        FROM rhv.storage_location l LEFT JOIN rhv.department d ON d.id=l.owner_department_id WHERE l.id=:id"""), {"id": location_id})
    row = result.mappings().first()
    if not row: raise HTTPException(status_code=404, detail="Location was not found.")
    return dict(row)


@router.patch("/locations/{location_id}", summary="Update location details")
async def patch_location(location_id: UUID, payload: LocationPatch, user: SignedInUser, session: DbSession):
    await require_global(session, user, "locations.manage")
    changes = payload.model_dump(exclude_unset=True)
    if not changes: raise HTTPException(status_code=422, detail="Choose at least one detail to update.")
    assignments = ",".join(f"{key}=:{key}" for key in changes); changes["id"] = location_id
    try:
        result = await session.execute(text(f"UPDATE rhv.storage_location SET {assignments},updated_at=now() WHERE id=:id RETURNING id,code,name,owner_department_id,is_active,updated_at"), changes)
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="A location with this name or code already exists.")
    row = result.mappings().first()
    if not row: raise HTTPException(status_code=404, detail="Location was not found.")
    await session.commit(); return dict(row)


@router.get("/employees", summary="Search employees")
async def employees(user: SignedInUser, session: DbSession, q: str | None = None,
    department_id: UUID | None = None, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    Page(limit, offset).validate()
    scope = await get_permission_department_scope(session, user.id, "employees.read")
    if scope == [] and not await user_has_permission(session, user.id, "employees.read"):
        raise HTTPException(status_code=403, detail="You are not allowed to view employee records.")
    if department_id is not None and scope is not None and department_id not in scope:
        raise HTTPException(status_code=403, detail="You cannot view employees in that department.")
    result = await session.execute(text("""SELECT e.id,e.employee_no,e.first_name,e.last_name,e.email,e.phone,e.department_id,d.name AS department_name,e.is_active
        FROM rhv.employee e LEFT JOIN rhv.department d ON d.id=e.department_id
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
        ORDER BY e.last_name,e.first_name LIMIT :limit OFFSET :offset"""),
        {"global_scope": scope is None, "scope": scope or [], "department": department_id,
         "q": q.strip() if q else None, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}


@router.post("/employees", status_code=201, summary="Add an employee")
async def create_employee(payload: EmployeeCreate, user: SignedInUser, session: DbSession):
    if not await user_has_permission(session, user.id, "employees.manage", department_id=payload.department_id):
        raise HTTPException(status_code=403, detail="You are not allowed to add employees in this department.")
    try:
        result = await session.execute(text("""INSERT INTO rhv.employee(employee_no,first_name,last_name,email,phone,department_id,supervisor_employee_id,employee_category,hired_on)
            VALUES (:employee_no,:first_name,:last_name,:email,:phone,:department_id,:supervisor_employee_id,:employee_category,:hired_on)
            RETURNING id,employee_no,first_name,last_name,email,phone,department_id,supervisor_employee_id,is_active"""), payload.model_dump())
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="An employee with this staff number or email already exists.")
    row = dict(result.mappings().one()); await session.commit(); return row


@router.get("/employees/{employee_id}", summary="View an employee profile")
async def get_employee(employee_id: UUID, user: SignedInUser, session: DbSession):
    return await filtered_employee(employee_id, session, user, "employees.read")


@router.patch("/employees/{employee_id}", summary="Update employee details")
async def patch_employee(employee_id: UUID, payload: EmployeePatch, user: SignedInUser, session: DbSession):
    current = await filtered_employee(employee_id, session, user, "employees.manage")
    changes = payload.model_dump(exclude_unset=True)
    if not changes: raise HTTPException(status_code=422, detail="Choose at least one detail to update.")
    if "department_id" in changes and changes["department_id"] != current["department_id"] and not await user_has_permission(session,user.id,"employees.manage",department_id=changes["department_id"]):
        raise HTTPException(status_code=403, detail="You cannot move this employee into that department.")
    assignments = ",".join(f"{key}=:{key}" for key in changes); changes["id"] = employee_id
    try:
        result = await session.execute(text(f"UPDATE rhv.employee SET {assignments},updated_at=now() WHERE id=:id RETURNING id,employee_no,first_name,last_name,email,phone,department_id,supervisor_employee_id,is_active,updated_at"), changes)
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Another employee already has this staff number or email.")
    row = dict(result.mappings().one()); await session.commit(); return row


@router.get("/employees/{employee_id}/supervisor", summary="View an employee's supervisor")
async def get_supervisor(employee_id: UUID, user: SignedInUser, session: DbSession):
    employee = await filtered_employee(employee_id, session, user, "employees.read")
    if employee["supervisor_employee_id"] is None: return {"supervisor": None}
    await filtered_employee(employee["supervisor_employee_id"], session, user, "employees.read")
    result = await session.execute(text("SELECT id,employee_no,first_name,last_name FROM rhv.employee WHERE id=:id"), {"id": employee["supervisor_employee_id"]})
    return {"supervisor": dict(result.mappings().one())}


@router.put("/employees/{employee_id}/supervisor", summary="Set or clear the supervisor")
async def set_supervisor(employee_id: UUID, payload: SupervisorSet, user: SignedInUser, session: DbSession):
    employee = await filtered_employee(employee_id, session, user, "employees.manage")
    if payload.supervisor_employee_id == employee_id: raise HTTPException(status_code=422, detail="An employee cannot supervise themselves.")
    result = await session.execute(text("UPDATE rhv.employee SET supervisor_employee_id=:supervisor,updated_at=now() WHERE id=:id RETURNING id,supervisor_employee_id"),
        {"supervisor": payload.supervisor_employee_id, "id": employee_id})
    row = dict(result.mappings().one()); await session.commit(); return row


@router.post("/employees/imports",status_code=201,summary="Preview an employee import")
async def preview_employee_import(payload:EmployeeImportCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    await require_global(session,user,"employees.manage")
    key=validate_idempotency_key(idempotency_key)
    previous=(await session.execute(text("SELECT id FROM rhv.employee_import_batch WHERE idempotency_key=:key"),{"key":key})).mappings().first()
    if previous:
        stored=await session.execute(text("SELECT raw_data FROM rhv.employee_import_row WHERE batch_id=:id ORDER BY row_number"),{"id":previous["id"]})
        if [json.dumps(r[0],sort_keys=True,default=str) for r in stored]!=[json.dumps(r,sort_keys=True,default=str) for r in payload.rows]:
            raise HTTPException(status_code=409,detail="This Idempotency-Key was used for a different import.")
        return await get_import_preview(previous["id"],session)
    batch=(await session.execute(text("""INSERT INTO rhv.employee_import_batch(source_name,created_by,idempotency_key)
        VALUES (:source,:actor,:key) RETURNING id,source_name,status,created_at"""),
        {"source":payload.source_name,"actor":user.id,"key":key})).mappings().one()
    seen_numbers=set();valid_count=error_count=0
    for index,raw in enumerate(payload.rows,start=1):
        errors=[]
        try:
            employee=EmployeeCreate.model_validate(raw)
            number=employee.employee_no.strip().casefold()
            if number in seen_numbers:errors.append("Employee number is repeated in this file.")
            seen_numbers.add(number)
            duplicate = (
                await session.execute(
                    text("""
                        SELECT 1
                        FROM rhv.employee
                        WHERE lower(employee_no) = lower(:number)
                        OR (
                            CAST(:email AS text) IS NOT NULL
                            AND lower(email) = lower(CAST(:email AS text))
                        )
                        LIMIT 1
                    """),
                    {
                        "number": employee.employee_no.strip(),
                        "email": str(employee.email) if employee.email else None,
                    },
                )
            ).first()
            if duplicate:errors.append("Employee number or email already exists.")
            if employee.department_id and not await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.department WHERE id=:id AND is_active)"),{"id":employee.department_id}):
                errors.append("The selected department does not exist or is inactive.")
            if employee.supervisor_employee_id and not await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.employee WHERE id=:id AND is_active)"),{"id":employee.supervisor_employee_id}):
                errors.append("The selected supervisor does not exist or is inactive.")
        except ValidationError as exc:
            errors.append(str(exc))
        if errors:error_count+=1
        else:valid_count+=1
        await session.execute(text("""INSERT INTO rhv.employee_import_row(batch_id,row_number,raw_data,validation_errors)
            VALUES (:batch,:number,CAST(:data AS jsonb),CAST(:errors AS jsonb))"""),
            {"batch":batch["id"],"number":index,"data":json.dumps(raw,default=str),"errors":json.dumps(errors)})
    await write_audit_log(session,user.id,"employee_import.previewed","employee_import_batch",batch["id"],
        {"row_count":len(payload.rows),"valid_count":valid_count,"error_count":error_count})
    await session.commit()
    return {"batch":dict(batch),"row_count":len(payload.rows),"valid_count":valid_count,"error_count":error_count,
        "next_action":"Correct the rows with errors and preview a new import" if error_count else "Review the preview and confirm import"}


async def get_import_preview(import_id:UUID,session:AsyncSession):
    batch=(await session.execute(text("SELECT id,source_name,status,created_at FROM rhv.employee_import_batch WHERE id=:id"),{"id":import_id})).mappings().first()
    counts=(await session.execute(text("""SELECT count(*) row_count,count(*) FILTER(WHERE jsonb_array_length(validation_errors)=0) valid_count,
        count(*) FILTER(WHERE jsonb_array_length(validation_errors)>0) error_count FROM rhv.employee_import_row WHERE batch_id=:id"""),{"id":import_id})).mappings().one()
    return {"batch":dict(batch),**dict(counts),"next_action":"Review the preview and confirm import" if counts["error_count"]==0 else "Correct the rows with errors and preview a new import"}


@router.get("/employees/imports/{import_id}",summary="Review an employee import preview")
async def employee_import_detail(import_id:UUID,user:SignedInUser,session:DbSession):
    await require_global(session,user,"employees.manage")
    batch=(await session.execute(text("SELECT id,source_name,status,created_at,applied_at FROM rhv.employee_import_batch WHERE id=:id"),{"id":import_id})).mappings().first()
    if not batch:raise HTTPException(status_code=404,detail="Employee import was not found.")
    rows=await session.execute(text("SELECT row_number,raw_data,validation_errors,matched_employee_id FROM rhv.employee_import_row WHERE batch_id=:id ORDER BY row_number"),{"id":import_id})
    return {"batch":dict(batch),"rows":[dict(r) for r in rows.mappings()]}


@router.post("/employees/imports/{import_id}/confirm",summary="Create employees from a clean import preview")
async def confirm_employee_import(import_id:UUID,user:SignedInUser,session:DbSession):
    await require_global(session,user,"employees.manage")
    batch=(await session.execute(text("SELECT id,status FROM rhv.employee_import_batch WHERE id=:id FOR UPDATE"),{"id":import_id})).mappings().first()
    if not batch:raise HTTPException(status_code=404,detail="Employee import was not found.")
    if batch["status"]=="applied":return {"import_id":import_id,"status":"applied","message":"Employees from this import were already created."}
    if batch["status"]!="preview":raise HTTPException(status_code=409,detail="Only a previewed import can be confirmed.")
    rows=(await session.execute(text("SELECT row_number,raw_data,validation_errors FROM rhv.employee_import_row WHERE batch_id=:id ORDER BY row_number FOR UPDATE"),{"id":import_id})).mappings().all()
    if not rows:raise HTTPException(status_code=422,detail="This import has no rows.")
    if any(row["validation_errors"] for row in rows):raise HTTPException(status_code=409,detail="Fix every row error before confirming this import.")
    for row in rows:
        employee=EmployeeCreate.model_validate(row["raw_data"])
        await session.execute(text("""INSERT INTO rhv.employee(employee_no,first_name,last_name,email,phone,department_id,supervisor_employee_id,employee_category,hired_on)
            VALUES (:number,:first,:last,:email,:phone,:department,:supervisor,:category,:hired)"""),
            {"number":employee.employee_no.strip(),"first":employee.first_name.strip(),"last":employee.last_name.strip(),
             "email":str(employee.email) if employee.email else None,"phone":employee.phone,"department":employee.department_id,
             "supervisor":employee.supervisor_employee_id,"category":employee.employee_category,"hired":employee.hired_on})
    await session.execute(text("UPDATE rhv.employee_import_batch SET status='applied',applied_at=now() WHERE id=:id"),{"id":import_id})
    await write_audit_log(session,user.id,"employee_import.applied","employee_import_batch",import_id,{"employee_count":len(rows)})
    await session.commit()
    return {"import_id":import_id,"status":"applied","employees_created":len(rows)}