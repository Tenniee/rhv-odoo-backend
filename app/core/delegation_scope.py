from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import is_system_administrator


async def stock_request_items_in_delegation_scope(
    session: AsyncSession, user_id: UUID, request_id: UUID,
    product_ids: Iterable[UUID | None] | None = None,
) -> bool:
    """Enforce item limits on delegated stock-request approval authority.

    A user's own permission remains unrestricted by a delegation's product list.
    Delegated authority applies only when every stock item in the request is in
    at least one active delegation's allowed scope. All-products delegations
    automatically include products added later.
    """
    if await is_system_administrator(session, user_id):
        return True

    request = (await session.execute(text("SELECT department_id FROM rhv.stock_request WHERE id=:id"),
                                     {"id": request_id})).mappings().first()
    if request is None:
        return False
    department_id = request["department_id"]

    direct = await session.scalar(text("""SELECT EXISTS(
        SELECT 1 FROM rhv.user_role_assignment ura
        JOIN rhv.role r ON r.id=ura.role_id AND r.is_active
        JOIN rhv.role_permission rp ON rp.role_id=r.id
        JOIN rhv.permission p ON p.id=rp.permission_id AND p.code='stock_requests.approve'
        WHERE ura.user_id=:user AND (ura.department_id IS NULL OR ura.department_id=:department)
          AND ura.location_id IS NULL AND (ura.valid_from IS NULL OR ura.valid_from<=now())
          AND (ura.valid_to IS NULL OR ura.valid_to>now()))"""),
                               {"user": user_id, "department": department_id})
    if direct:
        return True

    items = (list(product_ids) if product_ids is not None else
             (await session.execute(text("SELECT DISTINCT product_id FROM rhv.stock_request_line WHERE request_id=:id"),
                                    {"id": request_id})).scalars().all())
    items = list(dict.fromkeys(items))
    if not items or any(product_id is None for product_id in items):
        return False
    delegations = (await session.execute(text("""SELECT d.id,d.all_products FROM rhv.delegation d
        JOIN rhv.permission p ON p.id=d.permission_id AND p.code='stock_requests.approve'
        WHERE d.delegate_user_id=:user AND d.valid_from<=now() AND d.valid_to>now()
          AND (d.department_id IS NULL OR d.department_id=:department) AND d.location_id IS NULL"""),
                                      {"user": user_id, "department": department_id})).mappings().all()
    for delegation in delegations:
        if delegation["all_products"]:
            return True
        allowed = (await session.execute(text("SELECT product_id FROM rhv.delegation_product WHERE delegation_id=:id"),
                                         {"id": delegation["id"]})).scalars().all()
        if set(items) <= set(allowed):
            return True
    return False
