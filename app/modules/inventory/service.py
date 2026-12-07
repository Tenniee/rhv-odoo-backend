from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.services import create_document_number, write_audit_log
from app.modules.finance.posting import post_stock_movement as post_stock_movement_accounting
from app.modules.inventory.schemas import MovementCreate


async def create_movement(
    session: AsyncSession,
    actor_id: UUID,
    movement_type: str,
    idempotency_key: str,
    payload: MovementCreate,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    existing = await session.execute(
        text("SELECT id,movement_no,movement_type,status,reason,reference_type,reference_id FROM rhv.stock_movement WHERE idempotency_key=:key FOR UPDATE"),
        {"key": idempotency_key},
    )
    row = existing.mappings().first()
    if row:
        prepared_by = await session.execute(text("""SELECT actor_user_id FROM rhv.audit_log
            WHERE entity_type='stock_movement' AND entity_id=:id AND action='stock_movement.prepared'"""),
            {"id": row["id"]})
        if prepared_by.scalar_one_or_none() != actor_id:
            raise HTTPException(status_code=409, detail="This Idempotency-Key belongs to another user's movement.")
        old_lines = await session.execute(
            text("""SELECT product_id,location_id,batch_id,quantity,unit_cost FROM rhv.stock_movement_line
                   WHERE movement_id=:id ORDER BY product_id,location_id,batch_id NULLS FIRST"""),
            {"id": row["id"]},
        )
        expected = sorted(
            [(line.product_id, line.location_id, line.batch_id, line.quantity, line.unit_cost)
             for line in payload.lines],
            key=lambda item: (str(item[0]), str(item[1]), str(item[2] or "")),
        )
        actual = [(line["product_id"], line["location_id"], line["batch_id"],
                   line["quantity"], line["unit_cost"]) for line in old_lines.mappings()]
        if (row["movement_type"] != movement_type or row["reason"] != payload.reason
            or row["reference_type"] != payload.reference_type or row["reference_id"] != payload.reference_id
            or expected != actual):
            raise HTTPException(status_code=409, detail="This Idempotency-Key was already used for a different request.")
        return dict(row)

    number = await create_document_number(session, "MOV")
    created = await session.execute(
        text("""INSERT INTO rhv.stock_movement(movement_no,movement_type,reason,reference_type,reference_id,idempotency_key)
               VALUES (:number,:type,:reason,:reference_type,:reference_id,:key)
               RETURNING id,movement_no,movement_type,status"""),
        {"number": number, "type": movement_type, "reason": payload.reason,
         "reference_type": payload.reference_type, "reference_id": payload.reference_id,
         "key": idempotency_key},
    )
    movement = dict(created.mappings().one())
    for line in payload.lines:
        await session.execute(
            text("""INSERT INTO rhv.stock_movement_line(movement_id,product_id,location_id,batch_id,quantity,unit_cost,cost_known,direction)
                   VALUES (:movement,:product,:location,:batch,:quantity,:cost,:known,1)"""),
            {"movement": movement["id"], "product": line.product_id, "location": line.location_id,
             "batch": line.batch_id, "quantity": line.quantity, "cost": line.unit_cost,
             "known": line.unit_cost is not None},
        )
    await write_audit_log(session, actor_id, "stock_movement.prepared", "stock_movement",
                           movement["id"], {"type": movement_type})
    if commit:
        await session.commit()
    return movement


async def post_movement(
    session: AsyncSession, actor_id: UUID, movement_id: UUID, *, commit: bool = True
) -> dict[str, Any]:
    movement_result = await session.execute(
        text("SELECT id,movement_no,movement_type,status FROM rhv.stock_movement WHERE id=:id FOR UPDATE"),
        {"id": movement_id},
    )
    movement = movement_result.mappings().first()
    if movement is None:
        raise HTTPException(status_code=404, detail="Stock movement was not found.")
    if movement["status"] == "posted":
        await post_stock_movement_accounting(session, actor_id, movement_id)
        if commit:
            await session.commit()
        return dict(movement)
    if movement["status"] != "draft":
        raise HTTPException(status_code=409, detail="Only a draft movement can be posted.")

    try:
        # The schema function locks balances in stable order and updates the ledger
        # and balance tables together. Do not duplicate those writes in Python.
        await session.execute(text("SELECT rhv.post_stock_movement(:movement,:actor)"),
                              {"movement": movement_id, "actor": actor_id})
    except DBAPIError as exc:
        message = str(getattr(exc, "orig", exc)).lower()
        if "available stock" in message or "negative stock" in message or "issue exceeds" in message or "batch stock" in message:
            raise HTTPException(status_code=409, detail="Not enough available stock to post this movement.") from exc
        if "no lines" in message:
            raise HTTPException(status_code=422, detail="Add at least one item before posting this movement.") from exc
        if "batch" in message and ("product" in message or "foreign key" in message):
            raise HTTPException(status_code=422, detail="The selected batch does not belong to this product.") from exc
        if "only draft" in message:
            raise HTTPException(status_code=409, detail="Only a draft movement can be posted.") from exc
        raise HTTPException(status_code=409, detail="The stock movement could not be posted. Check its items and current stock.") from exc

    posted_result = await session.execute(
        text("SELECT id,movement_no,movement_type,status,posted_at FROM rhv.stock_movement WHERE id=:id"),
        {"id": movement_id},
    )
    posted = dict(posted_result.mappings().one())
    await write_audit_log(session, actor_id, "stock_movement.posted", "stock_movement",
                           movement_id, {"movement_no": posted["movement_no"]})
    await post_stock_movement_accounting(session, actor_id, movement_id)
    if commit:
        await session.commit()
    return posted
