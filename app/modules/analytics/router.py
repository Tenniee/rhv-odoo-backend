import csv
import io
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (CurrentUser, get_current_user, get_permission_department_scope,
    get_permission_location_scope, user_has_permission)
from app.db.session import get_db_session

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def analytics_scopes(session: AsyncSession, user: CurrentUser):
    departments = await get_permission_department_scope(session, user.id, "analytics.read")
    locations = await get_permission_location_scope(session, user.id, "analytics.read")
    if departments == [] and locations == [] and not await user_has_permission(session, user.id, "analytics.read"):
        raise HTTPException(status_code=403, detail="You are not allowed to view analytics.")
    return departments, locations


@router.get("/analytics/overview", summary="View a high-level operational summary")
async def overview(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    stock = await session.execute(text("""SELECT coalesce(sum(on_hand),0) units_on_hand,count(*) FILTER(WHERE on_hand>0) stocked_items
        FROM rhv.inventory_balance b JOIN rhv.storage_location l ON l.id=b.location_id
        WHERE (CAST(:locations AS uuid[]) IS NULL OR b.location_id=ANY(CAST(:locations AS uuid[])))
          AND (:global_dept OR l.owner_department_id=ANY(CAST(:departments AS uuid[])))"""),
        {"locations": locations,"global_dept":departments is None,"departments":departments or []})
    workforce=None
    if locations is None or locations == []:
        workforce_result = await session.execute(text("""SELECT count(*) active_employees FROM rhv.employee
            WHERE is_active AND (:global_scope OR department_id=ANY(CAST(:departments AS uuid[])))"""),
            {"global_scope": departments is None,"departments": departments or []})
        workforce=dict(workforce_result.mappings().one())
    purchasing=None
    if locations is None or locations == []:
        purchasing_result = await session.execute(text("""SELECT count(*) open_requests FROM rhv.purchase_request
            WHERE status IN ('submitted','approved') AND (:global_scope OR department_id=ANY(CAST(:departments AS uuid[])))"""),
            {"global_scope": departments is None,"departments": departments or []})
        purchasing=dict(purchasing_result.mappings().one())
    return {"inventory": dict(stock.mappings().one()), "workforce": workforce, "procurement": purchasing}


@router.get("/analytics/inventory", summary="Summarise inventory by location")
async def inventory(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    rows = await session.execute(text("""SELECT l.id location_id,l.name location_name,count(DISTINCT b.product_id) stocked_products,
        coalesce(sum(b.on_hand),0) units_on_hand,coalesce(sum(b.valued_quantity*b.average_unit_cost),0) estimated_value
        FROM rhv.storage_location l LEFT JOIN rhv.inventory_balance b ON b.location_id=l.id
        WHERE (CAST(:locations AS uuid[]) IS NULL OR l.id=ANY(CAST(:locations AS uuid[])))
          AND (:global_dept OR l.owner_department_id=ANY(CAST(:departments AS uuid[])))
        GROUP BY l.id,l.name ORDER BY l.name"""), {"locations": locations,"global_dept":departments is None,"departments":departments or []})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/analytics/procurement", summary="Summarise purchasing activity")
async def procurement(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    if locations: raise HTTPException(status_code=403,detail="Procurement analytics requires department or global analytics access.")
    rows = await session.execute(text("""SELECT status,count(*) request_count FROM rhv.purchase_request
        WHERE (:global_scope OR department_id=ANY(CAST(:departments AS uuid[]))) GROUP BY status ORDER BY status"""),
        {"global_scope": departments is None,"departments": departments or []})
    orders = await session.execute(text("""SELECT po.status,count(DISTINCT po.id) order_count FROM rhv.purchase_order po
        LEFT JOIN rhv.purchase_order_line pol ON pol.purchase_order_id=po.id
        LEFT JOIN rhv.request_sourcing_link sl ON sl.purchase_order_line_id=pol.id
        LEFT JOIN rhv.purchase_request_line prl ON prl.id=sl.purchase_request_line_id
        LEFT JOIN rhv.purchase_request pr ON pr.id=prl.request_id
        WHERE (:global_scope OR pr.department_id=ANY(CAST(:departments AS uuid[])))
        GROUP BY po.status ORDER BY po.status"""),{"global_scope":departments is None,"departments":departments or []})
    return {"requests": [dict(row) for row in rows.mappings()], "purchase_orders": [dict(row) for row in orders.mappings()]}


@router.get("/analytics/finance", summary="Summarise bills, payments and recorded revenue")
async def finance(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    if departments is not None or locations is not None:
        raise HTTPException(status_code=403, detail="Finance analytics requires global analytics access.")
    bills = await session.execute(text("SELECT status,count(*) record_count,coalesce(sum(total),0) amount FROM rhv.supplier_bill GROUP BY status ORDER BY status"))
    payments = await session.execute(text("SELECT status,count(*) record_count,coalesce(sum(amount),0) amount FROM rhv.supplier_payment GROUP BY status ORDER BY status"))
    revenue = await session.execute(text("SELECT status,count(*) record_count,coalesce(sum(amount),0) amount FROM rhv.revenue_entry GROUP BY status ORDER BY status"))
    expenses = await session.execute(text("SELECT status,count(*) record_count,coalesce(sum(amount),0) amount FROM rhv.expense_entry GROUP BY status ORDER BY status"))
    return {"bills": [dict(row) for row in bills.mappings()], "payments": [dict(row) for row in payments.mappings()],
        "revenue": [dict(row) for row in revenue.mappings()], "expenses": [dict(row) for row in expenses.mappings()]}


@router.get("/analytics/pharmacy", summary="Summarise pharmacy issues and returns")
async def pharmacy(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    rows = await session.execute(text("""SELECT date_trunc('month',i.issued_at)::date month,count(*) issues,
        coalesce(sum(r.return_count),0) returns,coalesce(sum(d.sold_units),0) sold_units,
        coalesce(sum(d.ward_units),0) ward_supply_units,coalesce(sum(d.sales_revenue),0) recorded_sales_revenue,
        CASE WHEN sum(d.sold_units) IS NULL OR bool_or(coalesce(d.has_unknown_cost,false)) THEN NULL
          ELSE coalesce(sum(d.sales_revenue),0)-coalesce(sum(d.sold_cost),0) END estimated_gross_profit
        FROM rhv.pharmacy_issue i JOIN rhv.storage_location l ON l.id=i.location_id
        LEFT JOIN LATERAL (SELECT count(*) return_count FROM rhv.pharmacy_return pr WHERE pr.issue_id=i.id) r ON true
        LEFT JOIN LATERAL (SELECT sum(pd.sold_quantity) sold_units,sum(pd.ward_quantity) ward_units,
          sum(pd.sold_quantity*pd.sale_unit_price) sales_revenue,
          sum(pd.sold_quantity*ml.unit_cost) FILTER(WHERE ml.cost_known) sold_cost,
          bool_or(pd.sold_quantity>0 AND NOT ml.cost_known) has_unknown_cost
          FROM rhv.pharmacy_issue_line pil JOIN rhv.pharmacy_dispense_detail pd ON pd.issue_line_id=pil.id
          LEFT JOIN rhv.stock_movement_line ml ON ml.id=pil.movement_line_id WHERE pil.issue_id=i.id) d ON true
        WHERE (CAST(:locations AS uuid[]) IS NULL OR i.location_id=ANY(CAST(:locations AS uuid[])))
          AND (:global_dept OR l.owner_department_id=ANY(CAST(:departments AS uuid[])))
        GROUP BY 1 ORDER BY 1 DESC"""), {"locations": locations,"global_dept":departments is None,"departments":departments or []})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/analytics/hr", summary="Summarise workforce by department")
async def hr(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    if locations: raise HTTPException(status_code=403,detail="HR analytics requires department or global analytics access.")
    rows = await session.execute(text("""SELECT d.id department_id,d.name department_name,
        count(e.id) FILTER(WHERE e.is_active) active_employees FROM rhv.department d
        LEFT JOIN rhv.employee e ON e.department_id=d.id
        WHERE (:global_scope OR d.id=ANY(CAST(:departments AS uuid[]))) GROUP BY d.id,d.name ORDER BY d.name"""),
        {"global_scope": departments is None,"departments": departments or []})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/analytics/external", summary="Review connected data sources and refresh history")
async def external(user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    if departments is not None or locations is not None:
        raise HTTPException(status_code=403, detail="External data-source analytics requires global analytics access.")
    rows = await session.execute(text("""SELECT s.id,s.code,s.name,s.source_type,s.is_active,
        max(l.completed_at) last_refresh_at,max(l.status) FILTER(WHERE l.completed_at=(SELECT max(l2.completed_at) FROM rhv.report_refresh_log l2 WHERE l2.data_source_id=s.id)) last_refresh_status
        FROM rhv.analytics_data_source s LEFT JOIN rhv.report_refresh_log l ON l.data_source_id=s.id
        GROUP BY s.id ORDER BY s.name"""))
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/analytics/exports/{report_name}", summary="Download a supported report as CSV")
async def export_report(report_name: str, user: SignedInUser, session: DbSession):
    departments, locations = await analytics_scopes(session, user)
    if departments is not None or locations is not None:
        raise HTTPException(status_code=403, detail="Report exports require global analytics access.")
    queries = {
        "inventory": "SELECT p.sku,p.name product,l.name location,b.on_hand,b.average_unit_cost FROM rhv.inventory_balance b JOIN rhv.product p ON p.id=b.product_id JOIN rhv.storage_location l ON l.id=b.location_id ORDER BY p.name,l.name",
        "procurement": "SELECT pr.request_no,pr.status,pr.requested_at,d.name department FROM rhv.purchase_request pr LEFT JOIN rhv.department d ON d.id=pr.department_id ORDER BY pr.requested_at DESC",
        "payables": "SELECT b.bill_no,b.supplier_reference,s.name supplier,b.bill_date,b.due_date,b.total,b.status FROM rhv.supplier_bill b JOIN rhv.supplier s ON s.id=b.supplier_id ORDER BY b.bill_date DESC",
        "revenue": "SELECT reference,description,department_id,amount,recognized_on,status FROM rhv.revenue_entry ORDER BY recognized_on DESC",
        "expenses": "SELECT reference,description,department_id,amount,incurred_on,status FROM rhv.expense_entry ORDER BY incurred_on DESC",
        "headcount": "SELECT d.name department,count(e.id) FILTER(WHERE e.is_active) active_employees FROM rhv.department d LEFT JOIN rhv.employee e ON e.department_id=d.id GROUP BY d.name ORDER BY d.name",
    }
    query = queries.get(report_name)
    if query is None:
        raise HTTPException(status_code=404, detail="Choose one of the supported report names: inventory, procurement, payables, revenue, expenses, or headcount.")
    rows = await session.execute(text(query))
    output = io.StringIO()
    writer = csv.writer(output)
    result = rows.mappings()
    writer.writerow(result.keys())
    for row in result:
        writer.writerow([row[key] for key in row.keys()])
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{report_name}.csv"'})
