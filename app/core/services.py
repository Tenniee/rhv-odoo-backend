import json
import re
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def validate_idempotency_key(value: str | None) -> str:
    if value is None or not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", value):
        raise HTTPException(status_code=400, detail="This action needs a valid Idempotency-Key header.")
    return value


async def create_document_number(session: AsyncSession, prefix: str) -> str:
    result = await session.execute(
        text("""
            INSERT INTO rhv.document_number_counter(prefix,last_value)
            VALUES (:prefix,1)
            ON CONFLICT(prefix) DO UPDATE SET last_value=rhv.document_number_counter.last_value+1
            RETURNING last_value
        """), {"prefix": prefix}
    )
    return f"{prefix}-{result.scalar_one():06d}"


async def write_audit_log(
    session: AsyncSession, actor_id: UUID | None, action: str, entity_type: str,
    entity_id: UUID, details: dict[str, Any] | None = None,
) -> None:
    await session.execute(
        text("""
            INSERT INTO rhv.audit_log(actor_user_id,action,entity_type,entity_id,details)
            VALUES (:actor,:action,:entity_type,:entity_id,CAST(:details AS jsonb))
        """),
        {"actor": actor_id, "action": action, "entity_type": entity_type,
         "entity_id": entity_id, "details": json.dumps(details or {}, default=str)},
    )


async def record_correction(
    session: AsyncSession, actor_id: UUID, entity_type: str, entity_id: UUID,
    previous_values: dict[str, Any], new_values: dict[str, Any], reason: str,
) -> None:
    if not reason.strip():
        raise HTTPException(status_code=422, detail="Add a reason for this correction.")
    await session.execute(
        text("""
            INSERT INTO rhv.correction_event(entity_type,entity_id,action,previous_values,new_values,reason,actor_user_id)
            VALUES (:type,:id,'corrected',CAST(:previous AS jsonb),CAST(:new AS jsonb),:reason,:actor)
        """),
        {"type": entity_type, "id": entity_id, "previous": json.dumps(previous_values, default=str),
         "new": json.dumps(new_values, default=str), "reason": reason.strip(), "actor": actor_id},
    )
