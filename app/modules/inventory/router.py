from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, get_permission_location_scope, user_can_use_location, user_has_permission
from app.core.pagination import Page
from app.core.services import validate_idempotency_key, create_document_number
from app.db.session import get_db_session
from app.modules.inventory.schemas import (BatchCreate, MovementCreate, MovementLineInput, MovementReversal,
    StockCountCreate, StockCountLinesReplace, StockAdjustmentCreate, StockTransferCreate)
from app.modules.inventory.service import create_movement, post_movement
from app.modules.workflows.service import has_active_workflow, start_workflow_for_trigger
from app.core.services import write_audit_log

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def require_stock_read(session: AsyncSession, user: CurrentUser) -> list[UUID] | None:
    locations = await get_permission_location_scope(session, user.id, "inventory.read")
    if locations == [] and not await user_has_permission(session, user.id, "inventory.read"):
        raise HTTPException(status_code=403, detail="You are not allowed to view stock.")
    return locations


@router.get("/inventory/summary", summary="See stock at my authorised locations")
async def inventory_summary(user: SignedInUser, session: DbSession) -> dict[str, object]:
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""
        SELECT count(DISTINCT b.product_id) AS products,
               coalesce(sum(b.valued_quantity*coalesce(b.average_unit_cost,0)),0) AS inventory_value,
               (SELECT count(*) FROM rhv.product_location_policy pol
                LEFT JOIN rhv.inventory_balance low ON low.product_id=pol.product_id AND low.location_id=pol.location_id
                WHERE coalesce(low.on_hand,0)<=pol.reorder_point
                  AND (:global_scope OR pol.location_id=ANY(CAST(:locations AS uuid[])))) AS low_stock_lines
        FROM rhv.inventory_balance b
        JOIN rhv.product p ON p.id=b.product_id
        LEFT JOIN rhv.product_location_policy pol ON pol.product_id=b.product_id AND pol.location_id=b.location_id
        WHERE (:global_scope OR b.location_id=ANY(CAST(:locations AS uuid[])))
    """), {"global_scope": locations is None, "locations": locations or []})
    return dict(result.mappings().one())


@router.get("/inventory/stock", summary="Search available stock")
async def list_stock(
    user: SignedInUser, session: DbSession,
    q: str | None = None, location_id: UUID | None = None,
    limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    if location_id is not None and locations is not None and location_id not in locations:
        raise HTTPException(status_code=403, detail="You cannot view stock at that location.")
    result = await session.execute(text("""
        SELECT p.id AS product_id,p.sku,p.name,u.code AS unit_code,b.location_id,l.name AS location_name,
               b.on_hand,b.reserved,b.on_hand-b.reserved AS available,b.average_unit_cost,
               coalesce(pol.reorder_point,0) AS reorder_point
        FROM rhv.inventory_balance b JOIN rhv.product p ON p.id=b.product_id
        JOIN rhv.unit_of_measure u ON u.id=p.base_unit_id
        JOIN rhv.storage_location l ON l.id=b.location_id
        LEFT JOIN rhv.product_location_policy pol ON pol.product_id=b.product_id AND pol.location_id=b.location_id
        WHERE (:global_scope OR b.location_id=ANY(CAST(:locations AS uuid[])))
            AND (CAST(:location_id AS uuid) IS NULL
                OR b.location_id = CAST(:location_id AS uuid))
            AND (CAST(:q AS text) IS NULL
                OR p.name ILIKE '%' || CAST(:q AS text) || '%'
                OR p.sku ILIKE '%' || CAST(:q AS text) || '%')
        ORDER BY p.name,l.name LIMIT :limit OFFSET :offset
    """), {"global_scope": locations is None, "locations": locations or [], "location_id": location_id,
          "q": q.strip() if q else None, "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.get("/inventory/stock/{product_id}", summary="See stock and valuation for an item")
async def product_stock(product_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""
        SELECT p.id AS product_id,p.sku,p.name,u.code AS unit_code,b.location_id,l.name AS location_name,
               b.on_hand,b.reserved,b.on_hand-b.reserved AS available,b.average_unit_cost,b.valued_quantity
        FROM rhv.inventory_balance b JOIN rhv.product p ON p.id=b.product_id
        JOIN rhv.unit_of_measure u ON u.id=p.base_unit_id JOIN rhv.storage_location l ON l.id=b.location_id
        WHERE p.id=:product AND (:global_scope OR b.location_id=ANY(CAST(:locations AS uuid[])))
        ORDER BY l.name
    """), {"product": product_id, "global_scope": locations is None, "locations": locations or []})
    rows = [dict(row) for row in result.mappings()]
    if not rows:
        raise HTTPException(status_code=404, detail="No stock record for that item was found.")
    return {"product_id": product_id, "locations": rows}


@router.get("/inventory/stock/{product_id}/locations", summary="See an item at each authorised location")
async def product_locations(product_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await product_stock(product_id, user, session)


@router.get("/inventory/low-stock", summary="Find items at or below reorder levels")
async def low_stock(user: SignedInUser, session: DbSession, limit: int = Query(default=50, ge=1, le=100)) -> dict[str, object]:
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""
        SELECT p.id AS product_id,p.sku,p.name,l.id AS location_id,l.name AS location_name,coalesce(b.on_hand,0) AS on_hand,coalesce(b.reserved,0) AS reserved,
               pol.reorder_point,pol.reorder_quantity
        FROM rhv.product_location_policy pol JOIN rhv.product p ON p.id=pol.product_id
        JOIN rhv.storage_location l ON l.id=pol.location_id
        LEFT JOIN rhv.inventory_balance b ON b.product_id=pol.product_id AND b.location_id=pol.location_id
        WHERE p.is_active AND p.is_stockable AND coalesce(b.on_hand,0)<=pol.reorder_point
          AND (:global_scope OR pol.location_id=ANY(CAST(:locations AS uuid[])))
        ORDER BY (pol.reorder_point-coalesce(b.on_hand,0)) DESC,p.name LIMIT :limit
    """), {"global_scope": locations is None, "locations": locations or [], "limit": limit})
    return {"items": [dict(row) for row in result.mappings()]}


@router.get("/inventory/expiring", summary="Find batches approaching expiry")
async def expiring_stock(
    user: SignedInUser, session: DbSession, days: int = Query(default=90, ge=1, le=730),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""
        SELECT p.id AS product_id,p.name,l.id AS location_id,l.name AS location_name,
               sb.id AS batch_id,sb.batch_no,sb.expiry_date,bb.on_hand
        FROM rhv.inventory_batch_balance bb JOIN rhv.stock_batch sb ON sb.id=bb.batch_id
        JOIN rhv.product p ON p.id=bb.product_id JOIN rhv.storage_location l ON l.id=bb.location_id
        WHERE sb.expiry_date IS NOT NULL AND sb.expiry_date<=current_date+CAST(:days AS integer)
          AND bb.on_hand>0 AND (:global_scope OR bb.location_id=ANY(CAST(:locations AS uuid[])))
        ORDER BY sb.expiry_date,p.name LIMIT :limit
    """), {"days": days, "global_scope": locations is None, "locations": locations or [], "limit": limit})
    return {"items": [dict(row) for row in result.mappings()]}


@router.get("/inventory/ledger", summary="Search stock movement history")
async def inventory_ledger(
    user: SignedInUser, session: DbSession, product_id: UUID | None = None,
    location_id: UUID | None = None, limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    if location_id is not None and locations is not None and location_id not in locations:
        raise HTTPException(status_code=403, detail="You cannot view stock at that location.")
    result = await session.execute(text("""
        SELECT m.id AS movement_id,m.movement_no,m.movement_type,m.status,m.occurred_at,m.posted_at,
               ml.product_id,p.name AS product_name,ml.location_id,l.name AS location_name,ml.batch_id,
               ml.quantity,ml.direction,ml.unit_cost,m.reason
        FROM rhv.stock_movement m JOIN rhv.stock_movement_line ml ON ml.movement_id=m.id
        JOIN rhv.product p ON p.id=ml.product_id JOIN rhv.storage_location l ON l.id=ml.location_id
        WHERE (:global_scope OR ml.location_id=ANY(CAST(:locations AS uuid[])))
          AND (
            CAST(:product_id AS uuid) IS NULL
            OR ml.product_id = CAST(:product_id AS uuid)
        )
        AND (
            CAST(:location_id AS uuid) IS NULL
            OR ml.location_id = CAST(:location_id AS uuid)
        )
        ORDER BY coalesce(m.posted_at,m.occurred_at) DESC,m.id DESC LIMIT :limit OFFSET :offset
    """), {"global_scope": locations is None, "locations": locations or [], "product_id": product_id,
          "location_id": location_id, "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.get("/inventory/reconciliation", summary="Compare balances against the stock ledger")
async def inventory_reconciliation(user: SignedInUser, session: DbSession,
    location_id: UUID | None = None, limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0)) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    if location_id is not None and locations is not None and location_id not in locations:
        raise HTTPException(status_code=403, detail="You cannot view stock at that location.")
    result = await session.execute(text("""SELECT r.product_id,p.name AS product_name,r.location_id,l.name AS location_name,
        r.summary_on_hand,r.ledger_on_hand,r.discrepancy FROM rhv.v_inventory_ledger_reconciliation r
        JOIN rhv.product p ON p.id=r.product_id JOIN rhv.storage_location l ON l.id=r.location_id
        WHERE (:global_scope OR r.location_id=ANY(CAST(:locations AS uuid[])))
          AND (
            CAST(:location_id AS uuid) IS NULL
            OR r.location_id = CAST(:location_id AS uuid)
        ) AND r.discrepancy<>0
        ORDER BY abs(r.discrepancy) DESC,p.name LIMIT :limit OFFSET :offset"""),
        {"global_scope": locations is None, "locations": locations or [], "location_id": location_id,
         "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.get("/inventory/movements/{movement_id}", summary="View any stock movement")
async def get_any_movement(movement_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await get_movement_detail(movement_id, None, user, session)


@router.get("/inventory/receipts/{movement_id}", summary="View a prepared or posted receipt")
async def get_receipt(movement_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await get_movement_detail(movement_id, "receipt", user, session)


@router.get("/inventory/issues/{movement_id}", summary="View a prepared or posted issue")
async def get_issue(movement_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await get_movement_detail(movement_id, "issue", user, session)


async def get_movement_detail(movement_id: UUID, movement_type: str | None, user: CurrentUser, session: AsyncSession):
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""SELECT m.id,m.movement_no,m.movement_type,m.status,m.reason,m.occurred_at,m.posted_at,
        l.id AS line_id,l.product_id,p.name AS product_name,l.location_id,sl.name AS location_name,l.batch_id,b.batch_no,l.quantity,l.unit_cost
        FROM rhv.stock_movement m JOIN rhv.stock_movement_line l ON l.movement_id=m.id
        JOIN rhv.product p ON p.id=l.product_id JOIN rhv.storage_location sl ON sl.id=l.location_id
        LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id
        WHERE m.id=:id AND (CAST(:type AS text) IS NULL OR m.movement_type=CAST(:type AS text)) AND (:global_scope OR l.location_id=ANY(CAST(:locations AS uuid[])))
        ORDER BY p.name"""), {"id": movement_id, "type": movement_type,
            "global_scope": locations is None, "locations": locations or []})
    rows = [dict(row) for row in result.mappings()]
    if not rows:
        raise HTTPException(status_code=404, detail="Stock movement was not found.")
    head = {key: rows[0][key] for key in ("id", "movement_no", "movement_type", "status", "reason", "occurred_at", "posted_at")}
    head["lines"] = [{key: row[key] for key in ("line_id", "product_id", "product_name", "location_id", "location_name", "batch_id", "batch_no", "quantity", "unit_cost")} for row in rows]
    return head


@router.get("/inventory/batches", summary="Search batches and expiry dates")
async def list_batches(
    user: SignedInUser, session: DbSession, product_id: UUID | None = None,
    limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0),
) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""
        SELECT sb.id AS batch_id,sb.product_id,p.name AS product_name,sb.batch_no,sb.expiry_date,
               bb.location_id,l.name AS location_name,bb.on_hand
        FROM rhv.stock_batch sb JOIN rhv.product p ON p.id=sb.product_id
        LEFT JOIN rhv.inventory_batch_balance bb ON bb.batch_id=sb.id
        LEFT JOIN rhv.storage_location l ON l.id=bb.location_id
        WHERE (
            CAST(:product AS uuid) IS NULL
            OR sb.product_id = CAST(:product AS uuid)
        )
          AND (bb.location_id IS NULL OR :global_scope OR bb.location_id=ANY(CAST(:locations AS uuid[])))
        ORDER BY sb.expiry_date NULLS LAST,p.name,sb.batch_no LIMIT :limit OFFSET :offset
    """), {"product": product_id, "global_scope": locations is None, "locations": locations or [], "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in result.mappings()], "limit": limit, "offset": offset}


@router.post("/inventory/batches", status_code=201, summary="Register a product batch")
async def create_batch(payload: BatchCreate, user: SignedInUser, session: DbSession) -> dict[str, object]:
    if not await user_has_permission(session, user.id, "inventory.batches.manage"):
        raise HTTPException(status_code=403, detail="You are not allowed to register batches.")
    try:
        result = await session.execute(text("""INSERT INTO rhv.stock_batch(product_id,batch_no,expiry_date)
            VALUES (:product,:batch,:expiry) RETURNING id,product_id,batch_no,expiry_date,created_at"""),
            {"product": payload.product_id, "batch": payload.batch_no.strip(), "expiry": payload.expiry_date})
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That batch number already exists for this item, or the item does not exist.")
    batch = dict(result.mappings().one())
    await session.commit()
    return batch


async def prepare_movement(
    movement_type: str, payload: MovementCreate, user: SignedInUser, session: DbSession,
    idempotency_key: str | None,
) -> dict[str, object]:
    permission = "inventory.receipts.prepare" if movement_type == "receipt" else "inventory.issues.prepare"
    for line in payload.lines:
        if not await user_can_use_location(session, user.id, permission, line.location_id):
            raise HTTPException(status_code=403, detail="You are not allowed to use one of these locations.")
    key = validate_idempotency_key(idempotency_key)
    return await create_movement(session, user.id, movement_type, key, payload)


@router.post("/inventory/receipts", status_code=201, summary="Prepare a stock receipt")
async def prepare_receipt(
    payload: MovementCreate, user: SignedInUser, session: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, object]:
    return await prepare_movement("receipt", payload, user, session, idempotency_key)


@router.post("/inventory/issues", status_code=201, summary="Prepare a stock issue")
async def prepare_issue(
    payload: MovementCreate, user: SignedInUser, session: DbSession,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, object]:
    return await prepare_movement("issue", payload, user, session, idempotency_key)


async def post_authorised(movement_id: UUID, movement_type: str, user: CurrentUser, session: AsyncSession) -> dict[str, object]:
    permission = "inventory.receipts.post" if movement_type == "receipt" else "inventory.issues.post"
    kind = await session.execute(text("SELECT movement_type FROM rhv.stock_movement WHERE id=:id"), {"id": movement_id})
    actual_type = kind.scalar_one_or_none()
    if actual_type != movement_type:
        raise HTTPException(status_code=404, detail="That stock movement was not found.")
    lines = await session.execute(text("SELECT DISTINCT location_id FROM rhv.stock_movement_line WHERE movement_id=:id"), {"id": movement_id})
    for (location_id,) in lines:
        if not await user_can_use_location(session, user.id, permission, location_id):
            raise HTTPException(status_code=403, detail="You are not allowed to post stock at one of these locations.")
    return await post_movement(session, user.id, movement_id)


@router.post("/inventory/receipts/{movement_id}/post", summary="Post a stock receipt")
async def post_receipt(movement_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await post_authorised(movement_id, "receipt", user, session)


@router.post("/inventory/issues/{movement_id}/post", summary="Post a stock issue")
async def post_issue(movement_id: UUID, user: SignedInUser, session: DbSession) -> dict[str, object]:
    return await post_authorised(movement_id, "issue", user, session)


@router.post("/inventory/movements/{movement_id}/reverse", summary="Correct a posted movement with a reversal")
async def reverse_movement(movement_id: UUID, payload: MovementReversal, user: SignedInUser, session: DbSession) -> dict[str, object]:
    original = await session.execute(text("""SELECT movement_type,status FROM rhv.stock_movement WHERE id=:id FOR UPDATE"""), {"id": movement_id})
    row = original.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Stock movement was not found.")
    existing = await session.execute(text("SELECT id,movement_no,status FROM rhv.stock_movement WHERE reversal_of_id=:id AND status IN ('posted','reversed')"), {"id": movement_id})
    prior = existing.mappings().first()
    if prior:
        return {"original_movement_id": movement_id, "reversal": dict(prior), "message": "This movement already has a posted reversal."}
    if row["status"] != "posted":
        raise HTTPException(status_code=409, detail="Only a posted movement can be reversed.")
    lines = await session.execute(text("SELECT DISTINCT location_id FROM rhv.stock_movement_line WHERE movement_id=:id"), {"id": movement_id})
    for (location_id,) in lines:
        if not await user_can_use_location(session, user.id, "inventory.adjustments.manage", location_id):
            raise HTTPException(status_code=403, detail="You are not allowed to reverse stock at one of these locations.")
    try:
        reversal_id = (await session.execute(text("SELECT rhv.create_stock_reversal(:id,:actor,:reason)"),
            {"id": movement_id, "actor": user.id, "reason": payload.reason.strip()})).scalar_one()
    except Exception as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="The reversal could not be completed. Check the movement status and current stock.") from exc
    reversal = (await session.execute(text("SELECT id,movement_no,status,posted_at FROM rhv.stock_movement WHERE id=:id"), {"id": reversal_id})).mappings().one()
    await write_audit_log(session, user.id, "stock_movement.reversed", "stock_movement", movement_id,
        {"reversal_id": reversal_id, "reason": payload.reason.strip()})
    await session.commit()
    return {"original_movement_id": movement_id, "reversal": dict(reversal), "message": "Reversal posted. The original movement remains in the ledger."}


@router.post("/inventory/counts", status_code=201, summary="Start a stock count")
async def start_stock_count(payload: StockCountCreate, user: SignedInUser, session: DbSession):
    location_id=payload.location_id
    if not await user_can_use_location(session, user.id, "inventory.adjustments.manage", location_id):
        raise HTTPException(status_code=403, detail="You are not allowed to count stock at this location.")
    number = await create_document_number(session, "CNT")
    result = await session.execute(text("""INSERT INTO rhv.stock_count(count_no,location_id,counted_by)
        VALUES (:number,:location,:actor) RETURNING id,count_no,location_id,status"""),
        {"number": number, "location": location_id, "actor": user.id})
    row = dict(result.mappings().one())
    await session.execute(text("""INSERT INTO rhv.stock_count_line(count_id,product_id,batch_id,expected_qty,counted_qty)
        SELECT :count,b.product_id,NULL::uuid,b.on_hand,b.on_hand FROM rhv.inventory_balance b
        WHERE b.location_id=:location AND b.on_hand>0
        ON CONFLICT DO NOTHING"""), {"count": row["id"], "location": location_id})
    await write_audit_log(session,user.id,"stock_count.started","stock_count",row["id"],{"location_id":location_id})
    await session.commit()
    return row


@router.get("/inventory/counts/{count_id}", summary="View count lines and variances")
async def get_stock_count(count_id: UUID, user: SignedInUser, session: DbSession):
    count=(await session.execute(text("SELECT * FROM rhv.stock_count WHERE id=:id"),{"id":count_id})).mappings().first()
    if not count: raise HTTPException(status_code=404,detail="Stock count was not found.")
    if not await user_can_use_location(session,user.id,"inventory.read",count["location_id"]):
        raise HTTPException(status_code=403,detail="You are not allowed to view stock at this location.")
    lines=await session.execute(text("""SELECT l.*,p.name AS product_name,b.batch_no FROM rhv.stock_count_line l
        JOIN rhv.product p ON p.id=l.product_id LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id
        WHERE l.count_id=:id ORDER BY p.name,b.batch_no"""),{"id":count_id})
    return {"count":dict(count),"lines":[dict(r) for r in lines.mappings()]}


@router.put("/inventory/counts/{count_id}/lines", summary="Save physical count quantities")
async def replace_stock_count_lines(count_id: UUID,payload: StockCountLinesReplace,user: SignedInUser,session: DbSession):
    count=(await session.execute(text("SELECT id,status,location_id FROM rhv.stock_count WHERE id=:id FOR UPDATE"),{"id":count_id})).mappings().first()
    if not count: raise HTTPException(status_code=404,detail="Stock count was not found.")
    if count["status"]!="draft": raise HTTPException(status_code=409,detail="Only a draft count can be edited.")
    if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",count["location_id"]):
        raise HTTPException(status_code=403,detail="You are not allowed to count stock at this location.")
    keys=[(x.product_id,x.batch_id) for x in payload.lines]
    if len(keys)!=len(set(keys)): raise HTTPException(status_code=422,detail="A product and batch can appear only once in a count.")
    await session.execute(text("DELETE FROM rhv.stock_count_line WHERE count_id=:id"),{"id":count_id})
    for line in payload.lines:
        if line.batch_id:
            valid=(await session.execute(text("SELECT 1 FROM rhv.stock_batch WHERE id=:batch AND product_id=:product"),{"batch":line.batch_id,"product":line.product_id})).first()
            if not valid: raise HTTPException(status_code=422,detail="A selected batch does not belong to its product.")
        expected=(await session.execute(text("""SELECT coalesce(sum(on_hand),0) FROM rhv.inventory_batch_balance
            WHERE product_id=:product AND location_id=:location AND (CAST(:batch AS uuid) IS NULL OR batch_id=CAST(:batch AS uuid))"""),
            {"product":line.product_id,"location":count["location_id"],"batch":line.batch_id})).scalar_one()
        if line.batch_id is None:
            expected=(await session.execute(text("SELECT coalesce(on_hand,0) FROM rhv.inventory_balance WHERE product_id=:product AND location_id=:location"),
                {"product":line.product_id,"location":count["location_id"]})).scalar_one_or_none() or 0
        await session.execute(text("""INSERT INTO rhv.stock_count_line(count_id,product_id,batch_id,expected_qty,counted_qty)
            VALUES (:count,:product,:batch,:expected,:counted)"""),
            {"count":count_id,"product":line.product_id,"batch":line.batch_id,"expected":expected,"counted":line.counted_qty})
    await session.commit()
    return {"count_id":count_id,"lines_saved":len(payload.lines)}


@router.post("/inventory/counts/{count_id}/submit", summary="Submit a stock count")
async def submit_stock_count(count_id: UUID,user: SignedInUser,session: DbSession):
    count=(await session.execute(text("SELECT id,status,location_id FROM rhv.stock_count WHERE id=:id FOR UPDATE"),{"id":count_id})).mappings().first()
    if not count: raise HTTPException(status_code=404,detail="Stock count was not found.")
    if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",count["location_id"]):
        raise HTTPException(status_code=403,detail="You are not allowed to submit counts at this location.")
    if count["status"]=="submitted":
        waiting=await has_active_workflow(session,"stock_count",count_id)
        return {"count_id":count_id,"status":"submitted","next_action":"Waiting for approval" if waiting else "Ready to apply count variances"}
    if count["status"]!="draft": raise HTTPException(status_code=409,detail="Only a draft count can be submitted.")
    result=await session.execute(text("UPDATE rhv.stock_count SET status='submitted',counted_at=now() WHERE id=:id RETURNING status"),{"id":count_id})
    await write_audit_log(session,user.id,"stock_count.submitted","stock_count",count_id,{})
    # If a workflow is published for this event, it decides who must approve the count before it can be applied.
    workflow_id=await start_workflow_for_trigger(session,"stock_count.submitted","stock_count",count_id)
    await session.commit()
    return {"count_id":count_id,"status":result.scalar_one(),"workflow_instance_id":workflow_id,
        "next_action":"Waiting for approval" if workflow_id else "Ready to apply count variances"}


@router.post("/inventory/counts/{count_id}/apply", summary="Apply stock count variances")
async def apply_stock_count(count_id: UUID,user: SignedInUser,session: DbSession):
    count=(await session.execute(text("SELECT * FROM rhv.stock_count WHERE id=:id FOR UPDATE"),{"id":count_id})).mappings().first()
    if not count: raise HTTPException(status_code=404,detail="Stock count was not found.")
    if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",count["location_id"]):
        raise HTTPException(status_code=403,detail="You are not allowed to apply counts at this location.")
    if await has_active_workflow(session,"stock_count",count_id):
        raise HTTPException(status_code=409,detail="This stock count is waiting for its configured workflow approval.")
    if count["status"]=="applied": return {"count_id":count_id,"status":"applied","movement_id":count["applied_movement_id"]}
    # 'approved' is the status a finished workflow leaves behind; 'submitted' is the no-workflow path.
    if count["status"] not in {"submitted","approved"}: raise HTTPException(status_code=409,detail="Submit or approve the count before applying it.")
    lines=(await session.execute(text("SELECT product_id,batch_id,variance FROM rhv.stock_count_line WHERE count_id=:id AND variance<>0 ORDER BY product_id,batch_id NULLS FIRST"),{"id":count_id})).mappings().all()
    movement_id=None
    if lines:
        number=await create_document_number(session,"MOV")
        movement_id=(await session.execute(text("""INSERT INTO rhv.stock_movement(movement_no,movement_type,status,reference_type,reference_id,reason)
            VALUES (:number,'adjustment','draft','stock_count',:id,'Stock count variance') RETURNING id"""),{"number":number,"id":count_id})).scalar_one()
        for line in lines:
            await session.execute(text("""INSERT INTO rhv.stock_movement_line(movement_id,product_id,location_id,batch_id,quantity,direction)
                VALUES (:movement,:product,:location,:batch,abs(CAST(:variance AS numeric)),CASE WHEN CAST(:variance AS numeric)>0 THEN 1 ELSE -1 END)"""),
                {"movement":movement_id,"product":line["product_id"],"location":count["location_id"],"batch":line["batch_id"],"variance":line["variance"]})
        await post_movement(session,user.id,movement_id,commit=False)
    await session.execute(text("UPDATE rhv.stock_count SET status='applied',applied_movement_id=:movement WHERE id=:id"),{"movement":movement_id,"id":count_id})
    await write_audit_log(session,user.id,"stock_count.applied","stock_count",count_id,{"movement_id":movement_id})
    await session.commit()
    return {"count_id":count_id,"status":"applied","movement_id":movement_id}


@router.post("/inventory/adjustments",status_code=201,summary="Prepare a stock adjustment")
async def create_stock_adjustment(payload:StockAdjustmentCreate,user:SignedInUser,session:DbSession):
    if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",payload.location_id):
        raise HTTPException(status_code=403,detail="You are not allowed to adjust stock at this location.")
    keys=[(x.product_id,x.batch_id) for x in payload.lines]
    if len(keys)!=len(set(keys)) or any(x.quantity_delta==0 for x in payload.lines):
        raise HTTPException(status_code=422,detail="Each product and batch must be unique, with a non-zero adjustment.")
    number=await create_document_number(session,"ADJ")
    adjustment=dict((await session.execute(text("""INSERT INTO rhv.stock_adjustment(adjustment_no,location_id,reason)
        VALUES (:number,:location,:reason) RETURNING id,adjustment_no,status"""),
        {"number":number,"location":payload.location_id,"reason":payload.reason.strip()})).mappings().one())
    for line in payload.lines:
        await session.execute(text("""INSERT INTO rhv.stock_adjustment_line(adjustment_id,product_id,batch_id,quantity_delta)
            VALUES (:adjustment,:product,:batch,:delta)"""),{"adjustment":adjustment["id"],"product":line.product_id,"batch":line.batch_id,"delta":line.quantity_delta})
    await write_audit_log(session,user.id,"stock_adjustment.prepared","stock_adjustment",adjustment["id"],{"line_count":len(payload.lines)})
    workflow_id=await start_workflow_for_trigger(session,"stock_adjustment.prepared","stock_adjustment",adjustment["id"])
    await session.commit()
    if workflow_id:adjustment.update({"workflow_instance_id":workflow_id,"next_action":"Waiting for approval"})
    return adjustment


@router.get("/inventory/adjustments/{adjustment_id}",summary="View a stock adjustment")
async def get_stock_adjustment(adjustment_id:UUID,user:SignedInUser,session:DbSession):
    row=(await session.execute(text("SELECT * FROM rhv.stock_adjustment WHERE id=:id"),{"id":adjustment_id})).mappings().first()
    if not row: raise HTTPException(status_code=404,detail="Stock adjustment was not found.")
    if not await user_can_use_location(session,user.id,"inventory.read",row["location_id"]): raise HTTPException(status_code=403,detail="You cannot view this location.")
    lines=await session.execute(text("""SELECT l.*,p.name AS product_name,b.batch_no FROM rhv.stock_adjustment_line l
        JOIN rhv.product p ON p.id=l.product_id LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id
        WHERE l.adjustment_id=:id ORDER BY p.name,l.id"""),{"id":adjustment_id})
    return {"adjustment":dict(row),"lines":[dict(x) for x in lines.mappings()]}


@router.post("/inventory/adjustments/{adjustment_id}/approve",summary="Approve a stock adjustment")
async def approve_stock_adjustment(adjustment_id:UUID,user:SignedInUser,session:DbSession):
    row=(await session.execute(text("SELECT id,status,location_id FROM rhv.stock_adjustment WHERE id=:id FOR UPDATE"),{"id":adjustment_id})).mappings().first()
    if not row: raise HTTPException(status_code=404,detail="Stock adjustment was not found.")
    if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",row["location_id"]): raise HTTPException(status_code=403,detail="You cannot approve adjustments at this location.")
    if await has_active_workflow(session,"stock_adjustment",adjustment_id):
        raise HTTPException(status_code=409,detail="This adjustment is waiting for its configured workflow approval.")
    if row["status"]=="approved": return {"adjustment_id":adjustment_id,"status":"approved"}
    if row["status"]!="draft": raise HTTPException(status_code=409,detail="Only a draft adjustment can be approved.")
    await session.execute(text("UPDATE rhv.stock_adjustment SET status='approved',approved_by=:actor WHERE id=:id"),{"actor":user.id,"id":adjustment_id})
    await write_audit_log(session,user.id,"stock_adjustment.approved","stock_adjustment",adjustment_id,{})
    await session.commit()
    return {"adjustment_id":adjustment_id,"status":"approved","next_action":"Ready to apply"}


@router.post("/inventory/adjustments/{adjustment_id}/apply",summary="Apply an approved adjustment")
async def apply_stock_adjustment(adjustment_id:UUID,user:SignedInUser,session:DbSession):
    row=(await session.execute(text("SELECT * FROM rhv.stock_adjustment WHERE id=:id FOR UPDATE"),{"id":adjustment_id})).mappings().first()
    if not row: raise HTTPException(status_code=404,detail="Stock adjustment was not found.")
    if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",row["location_id"]): raise HTTPException(status_code=403,detail="You cannot apply adjustments at this location.")
    if row["status"]=="applied": return {"adjustment_id":adjustment_id,"status":"applied","movement_id":row["applied_movement_id"]}
    if row["status"]!="approved": raise HTTPException(status_code=409,detail="Approve the adjustment before applying it.")
    lines=(await session.execute(text("SELECT product_id,batch_id,quantity_delta FROM rhv.stock_adjustment_line WHERE adjustment_id=:id ORDER BY product_id,batch_id NULLS FIRST"),{"id":adjustment_id})).mappings().all()
    if not lines: raise HTTPException(status_code=422,detail="Add adjustment lines before applying it.")
    number=await create_document_number(session,"MOV")
    movement_id=(await session.execute(text("""INSERT INTO rhv.stock_movement(movement_no,movement_type,status,reference_type,reference_id,reason)
        VALUES (:number,'adjustment','draft','stock_adjustment',:id,:reason) RETURNING id"""),{"number":number,"id":adjustment_id,"reason":row["reason"]})).scalar_one()
    for line in lines:
        await session.execute(text("""INSERT INTO rhv.stock_movement_line(movement_id,product_id,location_id,batch_id,quantity,direction)
            VALUES (:movement,:product,:location,:batch,abs(CAST(:delta AS numeric)),CASE WHEN CAST(:delta AS numeric)>0 THEN 1 ELSE -1 END)"""),
            {"movement":movement_id,"product":line["product_id"],"location":row["location_id"],"batch":line["batch_id"],"delta":line["quantity_delta"]})
    await post_movement(session,user.id,movement_id,commit=False)
    await session.execute(text("UPDATE rhv.stock_adjustment SET status='applied',applied_movement_id=:movement WHERE id=:id"),{"movement":movement_id,"id":adjustment_id})
    await write_audit_log(session,user.id,"stock_adjustment.applied","stock_adjustment",adjustment_id,{"movement_id":movement_id})
    await session.commit()
    return {"adjustment_id":adjustment_id,"status":"applied","movement_id":movement_id}


@router.post("/inventory/opening-balances",status_code=201,summary="Record initial stock balances")
async def create_opening_balances(payload:MovementCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    key=validate_idempotency_key(idempotency_key)
    if not await user_has_permission(session,user.id,"inventory.adjustments.manage"):
        raise HTTPException(status_code=403,detail="You are not allowed to enter opening stock balances.")
    for line in payload.lines:
        if not await user_can_use_location(session,user.id,"inventory.adjustments.manage",line.location_id):
            raise HTTPException(status_code=403,detail="You are not allowed to enter balances for one of these locations.")
        already=await session.execute(text("""SELECT 1 FROM rhv.stock_movement m JOIN rhv.stock_movement_line l ON l.movement_id=m.id
            WHERE m.movement_type='opening' AND m.status IN ('posted','reversed') AND l.product_id=:product
              AND l.location_id=:location AND l.batch_id IS NOT DISTINCT FROM :batch LIMIT 1"""),
            {"product":line.product_id,"location":line.location_id,"batch":line.batch_id})
        if already.first(): raise HTTPException(status_code=409,detail="An opening balance already exists for one of these product, batch and location combinations.")
    movement=await create_movement(session,user.id,"opening",key,payload,commit=False)
    result=await post_movement(session,user.id,movement["id"],commit=False)
    await write_audit_log(session,user.id,"inventory.opening_balance.posted","stock_movement",movement["id"],{"movement_no":movement["movement_no"]})
    await session.commit()
    return {"movement":result,"message":"Opening balances recorded."}


@router.post("/inventory/transfers",status_code=201,summary="Prepare a stock transfer")
async def create_stock_transfer(payload:StockTransferCreate,user:SignedInUser,session:DbSession):
    if payload.source_location_id==payload.destination_location_id:
        raise HTTPException(status_code=422,detail="Choose two different locations.")
    for location_id in (payload.source_location_id,payload.destination_location_id):
        if not await user_can_use_location(session,user.id,"inventory.transfers.manage",location_id):
            raise HTTPException(status_code=403,detail="You are not allowed to transfer stock between one of these locations.")
    keys=[(line.product_id,line.batch_id) for line in payload.lines]
    if len(keys)!=len(set(keys)): raise HTTPException(status_code=422,detail="Combine repeated product and batch lines.")
    number=await create_document_number(session,"TRF")
    transfer=dict((await session.execute(text("""INSERT INTO rhv.stock_transfer(transfer_no,source_location_id,destination_location_id)
        VALUES (:number,:source,:destination) RETURNING id,transfer_no,source_location_id,destination_location_id,status"""),
        {"number":number,"source":payload.source_location_id,"destination":payload.destination_location_id})).mappings().one())
    for line in payload.lines:
        if line.batch_id:
            valid=(await session.execute(text("SELECT 1 FROM rhv.stock_batch WHERE id=:batch AND product_id=:product"),
                {"batch":line.batch_id,"product":line.product_id})).first()
            if not valid: raise HTTPException(status_code=422,detail="A selected batch does not belong to its product.")
        await session.execute(text("""INSERT INTO rhv.stock_transfer_line(transfer_id,product_id,batch_id,dispatched_qty)
            VALUES (:transfer,:product,:batch,:quantity)"""),
            {"transfer":transfer["id"],"product":line.product_id,"batch":line.batch_id,"quantity":line.quantity})
    workflow_id=await start_workflow_for_trigger(session,"stock_transfer.prepared","stock_transfer",transfer["id"])
    await write_audit_log(session,user.id,"stock_transfer.prepared","stock_transfer",transfer["id"],{"line_count":len(payload.lines)})
    await session.commit()
    if workflow_id:transfer.update({"workflow_instance_id":workflow_id,"next_action":"Waiting for approval"})
    return transfer


@router.get("/inventory/transfers/{transfer_id}",summary="View a stock transfer")
async def get_stock_transfer(transfer_id:UUID,user:SignedInUser,session:DbSession):
    transfer=(await session.execute(text("SELECT * FROM rhv.stock_transfer WHERE id=:id"),{"id":transfer_id})).mappings().first()
    if not transfer: raise HTTPException(status_code=404,detail="Stock transfer was not found.")
    for location_id in (transfer["source_location_id"],transfer["destination_location_id"]):
        if not await user_can_use_location(session,user.id,"inventory.read",location_id):
            raise HTTPException(status_code=403,detail="You are not allowed to view one of these locations.")
    lines=await session.execute(text("""SELECT l.*,p.name AS product_name,b.batch_no FROM rhv.stock_transfer_line l
        JOIN rhv.product p ON p.id=l.product_id LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id
        WHERE l.transfer_id=:id ORDER BY p.name,b.batch_no"""),{"id":transfer_id})
    return {"transfer":dict(transfer),"lines":[dict(r) for r in lines.mappings()]}


@router.post("/inventory/transfers/{transfer_id}/dispatch",summary="Dispatch stock to another location")
async def dispatch_stock_transfer(transfer_id:UUID,user:SignedInUser,session:DbSession):
    transfer=(await session.execute(text("SELECT * FROM rhv.stock_transfer WHERE id=:id FOR UPDATE"),{"id":transfer_id})).mappings().first()
    if not transfer: raise HTTPException(status_code=404,detail="Stock transfer was not found.")
    if not await user_can_use_location(session,user.id,"inventory.transfers.manage",transfer["source_location_id"]):
        raise HTTPException(status_code=403,detail="You are not allowed to dispatch from this location.")
    if await has_active_workflow(session,"stock_transfer",transfer_id):
        raise HTTPException(status_code=409,detail="This transfer is waiting for its configured workflow approval.")
    if transfer["status"] in {"dispatched","received"}:
        return {"transfer_id":transfer_id,"status":transfer["status"],"next_action":"Waiting for receiving location" if transfer["status"]=="dispatched" else "Transfer completed"}
    # 'approved' is the status a finished workflow leaves behind; 'draft' is the no-workflow path.
    if transfer["status"] not in {"draft","approved"}: raise HTTPException(status_code=409,detail="This transfer cannot be dispatched in its current status.")
    lines=(await session.execute(text("SELECT product_id,batch_id,dispatched_qty FROM rhv.stock_transfer_line WHERE transfer_id=:id ORDER BY product_id,batch_id NULLS FIRST"),{"id":transfer_id})).mappings().all()
    if not lines: raise HTTPException(status_code=422,detail="Add transfer items before dispatching.")
    movement_payload=MovementCreate(reason=f"Transfer {transfer['transfer_no']}",reference_type="stock_transfer",reference_id=transfer_id,
        lines=[MovementLineInput(product_id=l["product_id"],location_id=transfer["source_location_id"],batch_id=l["batch_id"],quantity=l["dispatched_qty"]) for l in lines])
    movement=await create_movement(session,user.id,"transfer_out",f"transfer:{transfer_id}:dispatch",movement_payload,commit=False)
    await post_movement(session,user.id,movement["id"],commit=False)
    await session.execute(text("UPDATE rhv.stock_transfer SET status='dispatched',dispatched_at=now() WHERE id=:id"),{"id":transfer_id})
    await write_audit_log(session,user.id,"stock_transfer.dispatched","stock_transfer",transfer_id,{"movement_id":movement["id"]})
    await session.commit()
    return {"transfer_id":transfer_id,"status":"dispatched","next_action":"Waiting for receiving location"}


@router.post("/inventory/transfers/{transfer_id}/receive",summary="Receive dispatched stock")
async def receive_stock_transfer(transfer_id:UUID,user:SignedInUser,session:DbSession):
    transfer=(await session.execute(text("SELECT * FROM rhv.stock_transfer WHERE id=:id FOR UPDATE"),{"id":transfer_id})).mappings().first()
    if not transfer: raise HTTPException(status_code=404,detail="Stock transfer was not found.")
    if not await user_can_use_location(session,user.id,"inventory.transfers.manage",transfer["destination_location_id"]):
        raise HTTPException(status_code=403,detail="You are not allowed to receive stock at this location.")
    if transfer["status"]=="received": return {"transfer_id":transfer_id,"status":"received","next_action":"Transfer completed"}
    if transfer["status"]!="dispatched": raise HTTPException(status_code=409,detail="Dispatch this transfer before receiving it.")
    lines=(await session.execute(text("SELECT product_id,batch_id,dispatched_qty FROM rhv.stock_transfer_line WHERE transfer_id=:id ORDER BY product_id,batch_id NULLS FIRST"),{"id":transfer_id})).mappings().all()
    movement_payload=MovementCreate(reason=f"Transfer {transfer['transfer_no']}",reference_type="stock_transfer",reference_id=transfer_id,
        lines=[MovementLineInput(product_id=l["product_id"],location_id=transfer["destination_location_id"],batch_id=l["batch_id"],quantity=l["dispatched_qty"]) for l in lines])
    movement=await create_movement(session,user.id,"transfer_in",f"transfer:{transfer_id}:receive",movement_payload,commit=False)
    await post_movement(session,user.id,movement["id"],commit=False)
    await session.execute(text("UPDATE rhv.stock_transfer_line SET received_qty=dispatched_qty WHERE transfer_id=:id"),{"id":transfer_id})
    await session.execute(text("UPDATE rhv.stock_transfer SET status='received',received_at=now() WHERE id=:id"),{"id":transfer_id})
    await write_audit_log(session,user.id,"stock_transfer.received","stock_transfer",transfer_id,{"movement_id":movement["id"]})
    await session.commit()
    return {"transfer_id":transfer_id,"status":"received","next_action":"Transfer completed"}


def _scope_args(locations):
    return {"global_scope": locations is None, "locations": locations or []}


@router.get("/inventory/transfers", summary="List stock transfers")
async def list_stock_transfers(user: SignedInUser, session: DbSession, status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0)) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""SELECT t.id,t.transfer_no,t.status,t.source_location_id,s.name AS source_name,
        t.destination_location_id,d.name AS destination_name,t.dispatched_at,t.received_at,
        (SELECT count(*) FROM rhv.stock_transfer_line l WHERE l.transfer_id=t.id) AS line_count
        FROM rhv.stock_transfer t JOIN rhv.storage_location s ON s.id=t.source_location_id
        JOIN rhv.storage_location d ON d.id=t.destination_location_id
        WHERE (:global_scope OR t.source_location_id=ANY(CAST(:locations AS uuid[])) OR t.destination_location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:status AS text) IS NULL OR t.status=CAST(:status AS text))
        ORDER BY t.transfer_no DESC LIMIT :limit OFFSET :offset"""),
        {**_scope_args(locations), "status": status_filter, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}


@router.get("/inventory/counts", summary="List stock counts")
async def list_stock_counts(user: SignedInUser, session: DbSession, status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0)) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""SELECT c.id,c.count_no,c.status,c.location_id,l.name AS location_name,c.counted_at,
        (SELECT count(*) FROM rhv.stock_count_line x WHERE x.count_id=c.id) AS line_count
        FROM rhv.stock_count c JOIN rhv.storage_location l ON l.id=c.location_id
        WHERE (:global_scope OR c.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:status AS text) IS NULL OR c.status=CAST(:status AS text))
        ORDER BY c.count_no DESC LIMIT :limit OFFSET :offset"""),
        {**_scope_args(locations), "status": status_filter, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}


@router.get("/inventory/adjustments", summary="List stock adjustments")
async def list_stock_adjustments(user: SignedInUser, session: DbSession, status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=100), offset: int = Query(default=0, ge=0)) -> dict[str, object]:
    Page(limit, offset).validate()
    locations = await require_stock_read(session, user)
    result = await session.execute(text("""SELECT a.id,a.adjustment_no,a.status,a.reason,a.location_id,l.name AS location_name,
        (SELECT count(*) FROM rhv.stock_adjustment_line x WHERE x.adjustment_id=a.id) AS line_count
        FROM rhv.stock_adjustment a JOIN rhv.storage_location l ON l.id=a.location_id
        WHERE (:global_scope OR a.location_id=ANY(CAST(:locations AS uuid[])))
          AND (CAST(:status AS text) IS NULL OR a.status=CAST(:status AS text))
        ORDER BY a.adjustment_no DESC LIMIT :limit OFFSET :offset"""),
        {**_scope_args(locations), "status": status_filter, "limit": limit, "offset": offset})
    return {"items": [dict(r) for r in result.mappings()], "limit": limit, "offset": offset}