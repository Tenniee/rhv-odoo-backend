from typing import Annotated
import json
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_has_permission
from app.core.services import validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.workflows.schemas import (WorkflowDecision, WorkflowDefinitionCreate, WorkflowDraft,
    WorkflowRejection, WorkflowStepsReplace, WorkflowReassignment, WorkflowMigration, WorkflowTriggerUpdate)
from app.modules.workflows.service import act_on_task, can_user_act_on_task
from app.modules.workflows.entity_summary import summarize_entity
from app.modules.workflows.events import WORKFLOW_EVENTS

router=APIRouter()
DbSession=Annotated[AsyncSession,Depends(get_db_session)]
SignedInUser=Annotated[CurrentUser,Depends(get_current_user)]


@router.get("/workflows/tasks/my",summary="See workflow tasks needing my attention")
async def my_workflow_tasks(user:SignedInUser,session:DbSession,status: str=Query(default="pending")):
    if status not in {"pending","approved","rejected","cancelled","reassigned","completed","skipped"}:
        raise HTTPException(status_code=422,detail="Choose a valid workflow task status.")
    result=await session.execute(text("""SELECT DISTINCT t.id AS task_id,t.status,t.due_at,t.assignee_user_id,t.instance_id,
        i.entity_type,i.entity_id,i.started_at,s.step_key,s.step_order,s.approver_role_id,p.code AS required_permission
        FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id
        JOIN rhv.workflow_step s ON s.id=t.step_id LEFT JOIN rhv.permission p ON p.id=s.required_permission_id
        WHERE t.status=:status AND (t.assignee_user_id=:user OR t.assignee_user_id IS NULL)
        ORDER BY t.due_at NULLS LAST,t.id"""),{"status":status,"user":user.id})
    items=[]
    for row in result.mappings():
        if await can_user_act_on_task(session,user.id,row):
            item={key:value for key,value in dict(row).items() if key not in {"approver_role_id","required_permission"}}
            # A one-line description of the record, so the list says more than "Leave request".
            entity=await summarize_entity(session,row["entity_type"],row["entity_id"],detail=False)
            if entity:
                item["subject"]=entity["title"]
                item["subject_detail"]=entity["subtitle"]
            items.append(item)
    return {"items":items}


@router.get("/workflows/tasks/{task_id}",summary="View a workflow task")
async def get_workflow_task(task_id:UUID,user:SignedInUser,session:DbSession):
    result=await session.execute(text("""SELECT t.id AS task_id,t.status,t.due_at,t.assignee_user_id,i.id AS instance_id,
        i.entity_type,i.entity_id,i.status AS workflow_status,i.started_at,s.step_key,s.step_order,s.approver_role_id,p.code AS required_permission
        FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id
        JOIN rhv.workflow_step s ON s.id=t.step_id LEFT JOIN rhv.permission p ON p.id=s.required_permission_id WHERE t.id=:id"""),{"id":task_id})
    row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Workflow task was not found.")
    can_act=await can_user_act_on_task(session,user.id,row)
    if row["assignee_user_id"]!=user.id and not await user_has_permission(session,user.id,"workflows.read") and not can_act:
        raise HTTPException(status_code=403,detail="You cannot view this workflow task.")
    history=await session.execute(text("SELECT action,comment,actor_user_id,created_at FROM rhv.workflow_action WHERE task_id=:id ORDER BY created_at"),{"id":task_id})
    entity=await summarize_entity(session,row["entity_type"],row["entity_id"])
    return {"task":dict(row),"history":[dict(r) for r in history.mappings()],"entity":entity,
        "can_act":row["status"]=="pending" and can_act}


async def run_action(task_id:UUID,action:str,user:CurrentUser,session:AsyncSession,comment:str|None,key:str|None):
    return await act_on_task(session,user.id,task_id,action,comment=comment,idempotency_key=validate_idempotency_key(key))


@router.post("/workflows/tasks/{task_id}/approve",summary="Approve a workflow task")
async def approve_task(task_id:UUID,payload:WorkflowDecision,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    return await run_action(task_id,"approve",user,session,payload.comment,idempotency_key)


@router.post("/workflows/tasks/{task_id}/reject",summary="Reject a workflow task")
async def reject_task(task_id:UUID,payload:WorkflowRejection,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    return await run_action(task_id,"reject",user,session,payload.reason,idempotency_key)


@router.post("/workflows/tasks/{task_id}/return",summary="Return a task to the previous approver")
async def return_task(task_id:UUID,payload:WorkflowDecision,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    return await run_action(task_id,"return",user,session,payload.comment,idempotency_key)


@router.post("/workflows/tasks/{task_id}/reassign",summary="Assign a task to another authorised user")
async def reassign_task(task_id:UUID,payload:WorkflowReassignment,user:SignedInUser,session:DbSession):
    task=(await session.execute(text("""SELECT t.id,t.status,t.assignee_user_id,t.instance_id,t.step_id,
        i.entity_type,i.entity_id,s.approver_role_id,p.code AS required_permission
        FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id
        JOIN rhv.workflow_step s ON s.id=t.step_id LEFT JOIN rhv.permission p ON p.id=s.required_permission_id
        WHERE t.id=:id FOR UPDATE OF t"""),{"id":task_id})).mappings().first()
    if not task: raise HTTPException(status_code=404,detail="Workflow task was not found.")
    if task["status"]!="pending": raise HTTPException(status_code=409,detail="Only a pending task can be reassigned.")
    if not await user_has_permission(session,user.id,"workflows.manage") and not await can_user_act_on_task(session,user.id,task):
        raise HTTPException(status_code=403,detail="You cannot reassign this task.")
    target=(await session.execute(text("SELECT id FROM rhv.user_account WHERE id=:id AND is_active"),{"id":payload.to_user_id})).scalar_one_or_none()
    if target is None: raise HTTPException(status_code=422,detail="Choose an active user for the reassignment.")
    target_task=dict(task)
    target_task["assignee_user_id"]=None
    if not await can_user_act_on_task(session,payload.to_user_id,target_task):
        raise HTTPException(status_code=422,detail="The selected user is not eligible to approve this task.")
    previous=task["assignee_user_id"]
    await session.execute(text("""INSERT INTO rhv.workflow_reassignment(task_id,from_user_id,to_user_id,reassigned_by,reason)
        VALUES (:task,:previous,:target,:actor,:reason)"""),
        {"task":task_id,"previous":previous,"target":payload.to_user_id,"actor":user.id,"reason":payload.reason.strip()})
    await session.execute(text("UPDATE rhv.workflow_task SET assignee_user_id=:target WHERE id=:task"),{"target":payload.to_user_id,"task":task_id})
    await write_audit_log(session,user.id,"workflow_task.reassigned","workflow_instance",task["instance_id"],
        {"task_id":task_id,"to_user_id":payload.to_user_id,"reason":payload.reason.strip()})
    await session.commit()
    return {"task_id":task_id,"status":"pending","assignee_user_id":payload.to_user_id,"message":"Task reassigned."}


@router.get("/workflows/instances/{instance_id}",summary="View workflow progress")
async def get_workflow_instance(instance_id:UUID,user:SignedInUser,session:DbSession):
    result=await session.execute(text("SELECT id,version_id,entity_type,entity_id,status,started_at,completed_at FROM rhv.workflow_instance WHERE id=:id"),{"id":instance_id})
    instance=result.mappings().first()
    if not instance:raise HTTPException(status_code=404,detail="Workflow was not found.")
    if not await user_has_permission(session,user.id,"workflows.read"):
        own=await session.execute(text("""SELECT t.assignee_user_id,i.entity_type,i.entity_id,s.approver_role_id,p.code AS required_permission
            FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id JOIN rhv.workflow_step s ON s.id=t.step_id
            LEFT JOIN rhv.permission p ON p.id=s.required_permission_id WHERE t.instance_id=:instance"""),{"instance":instance_id})
        allowed=False
        for candidate in own.mappings():
            if candidate["assignee_user_id"]==user.id or await can_user_act_on_task(session,user.id,candidate):
                allowed=True;break
        if not allowed:raise HTTPException(status_code=403,detail="You cannot view this workflow.")
    steps=await session.execute(text("""SELECT s.step_key,s.step_order,t.status,t.assignee_user_id,t.due_at,t.completed_at
        FROM rhv.workflow_step s LEFT JOIN rhv.workflow_task t ON t.step_id=s.id AND t.instance_id=:instance
        WHERE s.version_id=:version ORDER BY s.step_order"""),{"instance":instance_id,"version":instance["version_id"]})
    return {"instance":dict(instance),"steps":[dict(r) for r in steps.mappings()]}


@router.get("/workflows/instances/{instance_id}/history",summary="View workflow actions and comments")
async def workflow_history(instance_id:UUID,user:SignedInUser,session:DbSession):
    instance=await session.execute(text("SELECT id FROM rhv.workflow_instance WHERE id=:id"),{"id":instance_id})
    if not instance.first():raise HTTPException(status_code=404,detail="Workflow was not found.")
    if not await user_has_permission(session,user.id,"workflows.read"):
        own=await session.execute(text("""SELECT t.assignee_user_id,i.entity_type,i.entity_id,s.approver_role_id,p.code AS required_permission
            FROM rhv.workflow_task t JOIN rhv.workflow_instance i ON i.id=t.instance_id JOIN rhv.workflow_step s ON s.id=t.step_id
            LEFT JOIN rhv.permission p ON p.id=s.required_permission_id WHERE t.instance_id=:instance"""),{"instance":instance_id})
        allowed=False
        for candidate in own.mappings():
            if candidate["assignee_user_id"]==user.id or await can_user_act_on_task(session,user.id,candidate):
                allowed=True;break
        if not allowed:raise HTTPException(status_code=403,detail="You cannot view this workflow.")
    result=await session.execute(text("""SELECT a.action,a.comment,a.actor_user_id,a.created_at,a.task_id FROM rhv.workflow_action a
        JOIN rhv.workflow_task t ON t.id=a.task_id WHERE t.instance_id=:id ORDER BY a.created_at"""),{"id":instance_id})
    return {"items":[dict(r) for r in result.mappings()]}


@router.get("/admin/workflows",summary="List workflow definitions")
async def admin_list_workflows(user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    result=await session.execute(text("""SELECT d.id,d.code,d.name,d.is_active,v.version_no,v.status AS latest_version_status,
        v.trigger_key
        FROM rhv.workflow_definition d LEFT JOIN rhv.v_latest_published_workflow_version latest ON latest.definition_id=d.id
        LEFT JOIN rhv.workflow_version v ON v.id=latest.version_id ORDER BY d.name"""))
    return {"items":[dict(r) for r in result.mappings()]}


@router.get("/admin/workflows/triggers",summary="List events that can start a workflow")
async def admin_workflow_triggers(user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):
        raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    return {"items":[{"key":key,"label":label,"entity_type":entity_type}
        for key,(label,entity_type) in WORKFLOW_EVENTS.items()]}


@router.post("/admin/workflows",status_code=201,summary="Create a workflow definition")
async def admin_create_workflow(payload:WorkflowDefinitionCreate,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    row=(await session.execute(text("INSERT INTO rhv.workflow_definition(code,name) VALUES (:code,:name) RETURNING id,code,name,is_active"),
        {"code":payload.code.strip(),"name":payload.name.strip()})).mappings().one()
    version_id=(await session.execute(text("""INSERT INTO rhv.workflow_version(definition_id,version_no,status)
        VALUES (:definition,1,'draft') RETURNING id"""),{"definition":row["id"]})).scalar_one()
    await session.commit();return {**dict(row),"draft_version_id":version_id}


@router.get("/admin/workflows/{workflow_id}",summary="View workflow details and versions")
async def admin_get_workflow(workflow_id:UUID,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    workflow=(await session.execute(text("SELECT id,code,name,is_active FROM rhv.workflow_definition WHERE id=:id"),{"id":workflow_id})).mappings().first()
    if not workflow:raise HTTPException(status_code=404,detail="Workflow was not found.")
    versions=await session.execute(text("SELECT id,version_no,status,published_at,trigger_key FROM rhv.workflow_version WHERE definition_id=:id ORDER BY version_no DESC"),{"id":workflow_id})
    return {"workflow":dict(workflow),"versions":[dict(r) for r in versions.mappings()]}


@router.post("/admin/workflows/{workflow_id}/draft",status_code=201,summary="Create a draft from the published version")
async def admin_clone_workflow(workflow_id:UUID,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    try:
        result=await session.execute(text("SELECT rhv.clone_workflow_version(:id)"),{"id":workflow_id})
        version_id=result.scalar_one()
    except DBAPIError as exc:
        raise HTTPException(status_code=404,detail="Workflow was not found.") from exc
    await session.commit();return {"version_id":version_id,"status":"draft"}


@router.put("/admin/workflows/versions/{version_id}/trigger",summary="Choose what starts a workflow draft")
async def admin_set_workflow_trigger(version_id:UUID,payload:WorkflowTriggerUpdate,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):
        raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    if payload.trigger_key is not None and payload.trigger_key not in WORKFLOW_EVENTS:
        raise HTTPException(status_code=422,detail="Choose a supported workflow start event.")
    version=(await session.execute(text("SELECT id,status FROM rhv.workflow_version WHERE id=:id FOR UPDATE"),
        {"id":version_id})).mappings().first()
    if version is None:
        raise HTTPException(status_code=404,detail="Workflow version was not found.")
    if version["status"]!="draft":
        raise HTTPException(status_code=409,detail="Only a draft workflow version can have its start event edited.")
    await session.execute(text("UPDATE rhv.workflow_version SET trigger_key=:trigger WHERE id=:id"),
        {"trigger":payload.trigger_key,"id":version_id})
    await write_audit_log(session,user.id,"workflow.trigger_updated","workflow_version",version_id,
        {"trigger_key":payload.trigger_key})
    await session.commit()
    return {"version_id":version_id,"trigger_key":payload.trigger_key,
        "message":"Start event saved. Publish this workflow version to activate it."}


@router.put("/admin/workflows/versions/{version_id}/steps",summary="Replace the steps in a draft")
async def admin_replace_steps(version_id:UUID,payload:WorkflowStepsReplace,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    version=(await session.execute(text("SELECT id,status FROM rhv.workflow_version WHERE id=:id FOR UPDATE"),{"id":version_id})).mappings().first()
    if not version:raise HTTPException(status_code=404,detail="Workflow draft was not found.")
    if version["status"]!="draft":raise HTTPException(status_code=409,detail="Only a draft workflow version can be edited.")
    orders=[step.step_order for step in payload.steps];keys=[step.step_key for step in payload.steps]
    if len(orders)!=len(set(orders)) or len(keys)!=len(set(keys)):raise HTTPException(status_code=422,detail="Step names and order numbers must be unique.")
    await session.execute(text("DELETE FROM rhv.workflow_step WHERE version_id=:id"),{"id":version_id})
    for step in payload.steps:
        if step.approver_role_id is None and step.required_permission_id is None:
            raise HTTPException(status_code=422,detail="Each step needs an approver role or required permission.")
        await session.execute(text("""INSERT INTO rhv.workflow_step(version_id,step_key,step_order,approver_role_id,required_permission_id,config)
            VALUES (:version,:key,:order,:role,:permission,CAST(:config AS jsonb))"""),
            {"version":version_id,"key":step.step_key,"order":step.step_order,"role":step.approver_role_id,
             "permission":step.required_permission_id,"config":json.dumps(step.config)})
    await session.commit();return {"version_id":version_id,"steps_saved":len(payload.steps)}


@router.post("/admin/workflows/versions/{version_id}/publish",summary="Publish a validated workflow draft")
async def admin_publish_workflow(version_id:UUID,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):raise HTTPException(status_code=403,detail="You are not allowed to manage workflows.")
    version=(await session.execute(text("SELECT id,definition_id,status,trigger_key FROM rhv.workflow_version WHERE id=:id FOR UPDATE"),{"id":version_id})).mappings().first()
    if not version:raise HTTPException(status_code=404,detail="Workflow version was not found.")
    if version["status"]!="draft":raise HTTPException(status_code=409,detail="Only a draft version can be published.")
    count=await session.execute(text("SELECT count(*) FROM rhv.workflow_step WHERE version_id=:id"),{"id":version_id})
    if count.scalar_one()==0:raise HTTPException(status_code=422,detail="Add at least one approval step before publishing.")
    if version.get("trigger_key") is not None:
        occupied=await session.execute(text("""SELECT EXISTS(SELECT 1 FROM rhv.workflow_version other
            WHERE other.trigger_key=:trigger AND other.status='published' AND other.definition_id<>:definition)"""),
            {"trigger":version["trigger_key"],"definition":version["definition_id"]})
        if occupied.scalar_one():
            raise HTTPException(status_code=409,detail="Another published workflow already starts on this event. Edit or retire it first.")
    await session.execute(text("UPDATE rhv.workflow_version SET status='retired' WHERE definition_id=:definition AND status='published'"),{"definition":version["definition_id"]})
    result=await session.execute(text("UPDATE rhv.workflow_version SET status='published',published_at=now() WHERE id=:id RETURNING id,definition_id,version_no,status,published_at,trigger_key"),{"id":version_id})
    published=dict(result.mappings().one())
    await session.commit();return published


@router.post("/admin/workflows/instances/{instance_id}/migrate",summary="Move an active workflow to a compatible published version")
async def admin_migrate_instance(instance_id:UUID,payload:WorkflowMigration,user:SignedInUser,session:DbSession):
    if not await user_has_permission(session,user.id,"workflows.manage"):
        raise HTTPException(status_code=403,detail="You are not allowed to migrate workflow instances.")
    instance=(await session.execute(text("""SELECT i.id,i.version_id,i.status,old.definition_id FROM rhv.workflow_instance i
        JOIN rhv.workflow_version old ON old.id=i.version_id WHERE i.id=:id FOR UPDATE OF i"""),{"id":instance_id})).mappings().first()
    if not instance:raise HTTPException(status_code=404,detail="Workflow instance was not found.")
    if instance["status"]!="active":raise HTTPException(status_code=409,detail="Only an active workflow can be migrated.")
    target=(await session.execute(text("SELECT id,definition_id,status FROM rhv.workflow_version WHERE id=:id"),{"id":payload.version_id})).mappings().first()
    if not target or target["status"]!="published" or target["definition_id"]!=instance["definition_id"]:
        raise HTTPException(status_code=422,detail="Choose a published version of the same workflow.")
    tasks=(await session.execute(text("""SELECT t.id,t.step_id,t.version_id,t.status,s.step_key FROM rhv.workflow_task t
        JOIN rhv.workflow_step s ON s.id=t.step_id AND s.version_id=t.version_id
        WHERE t.instance_id=:instance FOR UPDATE OF t"""),{"instance":instance_id})).mappings().all()
    if not tasks or not any(task["status"]=="pending" for task in tasks):
        raise HTTPException(status_code=409,detail="Only a workflow with a pending approval task can be migrated.")
    step_map={}
    for task in tasks:
        target_step=(await session.execute(text("SELECT id FROM rhv.workflow_step WHERE version_id=:version AND step_key=:key"),
            {"version":payload.version_id,"key":task["step_key"]})).scalar_one_or_none()
        if target_step is None:
            raise HTTPException(status_code=409,detail=f"The published version is missing workflow step '{task['step_key']}'. No tasks were changed.")
        step_map[task["id"]]=target_step
    await session.execute(text("SET CONSTRAINTS task_instance_version_fk, task_step_version_fk DEFERRED"))
    await session.execute(text("UPDATE rhv.workflow_instance SET version_id=:version WHERE id=:id"),{"version":payload.version_id,"id":instance_id})
    for task_id,target_step in step_map.items():
        await session.execute(text("UPDATE rhv.workflow_task SET step_id=:step,version_id=:version WHERE id=:task"),
            {"step":target_step,"version":payload.version_id,"task":task_id})
    await write_audit_log(session,user.id,"workflow_instance.migrated","workflow_instance",instance_id,
        {"from_version_id":instance["version_id"],"to_version_id":payload.version_id,"task_count":len(tasks)})
    await session.commit()
    return {"instance_id":instance_id,"version_id":payload.version_id,"status":"active","message":"Workflow moved to a version with matching step names; approval history was retained."}