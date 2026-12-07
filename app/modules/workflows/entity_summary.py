# backend/app/modules/workflows/entity_summary.py
"""Plain-language summaries of the record a workflow task is about.

Shape returned by summarize_entity():
    {"title": str, "subtitle": str | None,
     "fields": [{"label", "value", "kind"}],          # kind: text | number | money | date | datetime
     "table": {"title", "columns": [{"key","label","kind"}], "rows": [dict], "note": str | None} | None}

Access control is the task assignment itself (the caller has already checked the user may see the task),
so approvers do not need read permission on the underlying module.
"""
import json
import logging
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.workflows.service import describe_entity, task_scope

log = logging.getLogger(__name__)

PREVIEW_ROWS = 10
TABLE_ROWS = 50

IMPORT_LABELS = {
    "hr.employees": "Employee list",
    "store.stock_count": "Store stock count",
    "finance.revenue": "Finance revenue",
    "finance.expenses": "Finance expenses",
    "pharmacy.daily_dispensing": "Pharmacy daily dispensing",
}
IMPORT_PREVIEW_COLUMNS = {
    "hr.employees": [("employee_no", "Employee no", "text"), ("first_name", "First name", "text"),
                     ("last_name", "Last name", "text"), ("employee_category", "Category", "text"),
                     ("hired_on", "Hired on", "date")],
    "store.stock_count": [("product_name", "Product", "text"), ("batch_no", "Batch", "text"),
                          ("counted_qty", "Counted", "number")],
    "finance.revenue": [("description", "Description", "text"), ("amount", "Amount", "money"),
                        ("recognized_on", "Date", "date")],
    "finance.expenses": [("description", "Description", "text"), ("amount", "Amount", "money"),
                         ("incurred_on", "Date", "date")],
    "pharmacy.daily_dispensing": [("product_name", "Product", "text"), ("batch_no", "Batch", "text"),
                                  ("sold_qty", "Sold", "number"), ("ward_qty", "To ward", "number"),
                                  ("ward_name", "Ward", "text")],
}
DISPOSITION_LABELS = {"restock": "Put back into stock"}


def _field(label: str, value: Any, kind: str = "text") -> dict[str, Any]:
    return {"label": label, "value": value, "kind": kind}


def _humanize(value: Any) -> str:
    text_value = str(value or "").replace("_", " ").replace(".", " ").strip()
    return text_value[:1].upper() + text_value[1:]


def _qty(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return format(Decimal(str(value)).normalize(), "f")
    except Exception:
        return str(value)


def _name(first: Any, last: Any) -> str:
    return " ".join(part for part in (first, last) if part)


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def _result(title: str, subtitle: str | None, fields: list[dict[str, Any]],
            table: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"title": title, "subtitle": subtitle,
            "fields": [f for f in fields if f["value"] not in (None, "")], "table": table}


async def _leave_request(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT r.status,r.requested_amount,r.submitted_at,
        e.first_name,e.last_name,e.employee_no,d.name AS department_name,p.name AS policy_name,p.unit,
        coalesce((SELECT sum(ll.amount) FROM rhv.leave_ledger_entry ll WHERE ll.entitlement_id=r.entitlement_id),0) AS balance
        FROM rhv.leave_request r JOIN rhv.employee e ON e.id=r.employee_id
        LEFT JOIN rhv.department d ON d.id=e.department_id
        JOIN rhv.leave_entitlement le ON le.id=r.entitlement_id JOIN rhv.leave_policy p ON p.id=le.policy_id
        WHERE r.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    unit = row["unit"] or ""
    person = _name(row["first_name"], row["last_name"])
    fields = [
        _field("Employee", f"{person} ({row['employee_no']})" if row["employee_no"] else person),
        _field("Department", row["department_name"]),
        _field("Leave type", row["policy_name"]),
        _field("Requested", f"{_qty(row['requested_amount'])} {unit}".strip()),
        _field("Balance now", f"{_qty(row['balance'])} {unit}".strip()),
    ]
    if row["status"] == "submitted":
        # Leave is only deducted when the request is approved, so this is what is left afterwards.
        fields.append(_field("Balance if approved", f"{_qty(row['balance'] - row['requested_amount'])} {unit}".strip()))
    fields.append(_field("Submitted", row["submitted_at"], "datetime"))
    table = None
    if detail:
        periods = (await session.execute(text("""SELECT starts_on,ends_on,amount FROM rhv.leave_request_period
            WHERE request_id=:id ORDER BY starts_on"""), {"id": entity_id})).mappings().all()
        if periods:
            table = {"title": "Dates requested",
                     "columns": [{"key": "starts_on", "label": "From", "kind": "date"},
                                 {"key": "ends_on", "label": "To", "kind": "date"},
                                 {"key": "amount", "label": unit.capitalize() or "Amount", "kind": "number"}],
                     "rows": [dict(p) for p in periods], "note": None}
    return _result(f"Leave request: {person}", f"{row['policy_name']} · {_qty(row['requested_amount'])} {unit}".strip(), fields, table)


async def _pharmacy_return(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT r.return_no,r.disposition,i.issue_no,i.issued_at,l.name AS location_name,
        (SELECT count(*) FROM rhv.pharmacy_return_line x WHERE x.return_id=r.id) AS line_count
        FROM rhv.pharmacy_return r JOIN rhv.pharmacy_issue i ON i.id=r.issue_id
        JOIN rhv.storage_location l ON l.id=i.location_id WHERE r.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    disposition = DISPOSITION_LABELS.get(row["disposition"], _humanize(row["disposition"]))
    fields = [
        _field("Return number", row["return_no"]),
        _field("Original dispensing", row["issue_no"]),
        _field("Dispensed on", row["issued_at"], "datetime"),
        _field("Pharmacy location", row["location_name"]),
        _field("What happens to the items", disposition),
        _field("Items returned", row["line_count"], "number"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT p.name AS product,b.batch_no,rl.quantity,il.quantity AS dispensed
            FROM rhv.pharmacy_return_line rl JOIN rhv.pharmacy_issue_line il ON il.id=rl.issue_line_id
            JOIN rhv.product p ON p.id=il.product_id LEFT JOIN rhv.stock_batch b ON b.id=il.batch_id
            WHERE rl.return_id=:id ORDER BY p.name"""), {"id": entity_id})).mappings().all()
        if lines:
            table = {"title": "Items being returned",
                     "columns": [{"key": "product", "label": "Product", "kind": "text"},
                                 {"key": "batch_no", "label": "Batch", "kind": "text"},
                                 {"key": "quantity", "label": "Returning", "kind": "number"},
                                 {"key": "dispensed", "label": "Originally dispensed", "kind": "number"}],
                     "rows": [dict(line) for line in lines], "note": None}
    return _result(f"Pharmacy return {row['return_no']}", f"{disposition} · {row['line_count']} item(s)", fields, table)


async def _import_batch(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT b.operation_type,b.source_name,b.reporting_date,b.created_at,
        l.name AS location_name,u.username AS uploaded_by,
        (SELECT count(*) FROM rhv.import_row x WHERE x.batch_id=b.id) AS row_count
        FROM rhv.import_batch b LEFT JOIN rhv.storage_location l ON l.id=b.location_id
        LEFT JOIN rhv.user_account u ON u.id=b.created_by WHERE b.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    operation = row["operation_type"]
    label = IMPORT_LABELS.get(operation, _humanize(operation))
    fields = [
        _field("Upload type", label),
        _field("File", row["source_name"]),
        _field("Uploaded by", row["uploaded_by"]),
        _field("Uploaded on", row["created_at"], "datetime"),
        _field("Reporting date", row["reporting_date"], "date"),
        _field("Location", row["location_name"]),
        _field("Rows", row["row_count"], "number"),
    ]
    if operation in {"finance.revenue", "finance.expenses"}:
        total = (await session.execute(text("""SELECT coalesce(sum(CAST(normalized_data->>'amount' AS numeric)),0)
            FROM rhv.import_row WHERE batch_id=:id"""), {"id": entity_id})).scalar_one()
        fields.append(_field("Total amount", total, "money"))
    table = None
    columns = IMPORT_PREVIEW_COLUMNS.get(operation)
    if detail and columns:
        data_rows = (await session.execute(text("""SELECT normalized_data FROM rhv.import_row
            WHERE batch_id=:id ORDER BY row_number LIMIT :limit"""), {"id": entity_id, "limit": PREVIEW_ROWS})).scalars().all()
        rows = [{key: _as_dict(data).get(key) for key, _, _ in columns} for data in data_rows]
        if rows:
            shown = len(rows)
            table = {"title": "Preview of the rows", "rows": rows,
                     "columns": [{"key": key, "label": col_label, "kind": kind} for key, col_label, kind in columns],
                     "note": f"Showing the first {shown} of {row['row_count']} rows." if row["row_count"] > shown else None}
    return _result(f"Upload: {label}", f"{row['source_name']} · {row['row_count']} rows", fields, table)


async def _expense_entry(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT x.reference,x.description,x.amount,x.incurred_on,d.name AS department_name
        FROM rhv.expense_entry x LEFT JOIN rhv.department d ON d.id=x.department_id WHERE x.id=:id"""),
        {"id": entity_id})).mappings().first()
    if row is None:
        return None
    fields = [
        _field("Reference", row["reference"]),
        _field("Description", row["description"]),
        _field("Amount", row["amount"], "money"),
        _field("Date incurred", row["incurred_on"], "date"),
        _field("Department", row["department_name"]),
    ]
    return _result(f"Expense: {row['description']}", f"{Decimal(str(row['amount'])):,.2f}", fields)


async def _stock_count(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT c.count_no,c.counted_at,l.name AS location_name,u.username AS counted_by
        FROM rhv.stock_count c JOIN rhv.storage_location l ON l.id=c.location_id
        LEFT JOIN rhv.user_account u ON u.id=c.counted_by WHERE c.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    totals = (await session.execute(text("""SELECT count(*) AS line_count,count(*) FILTER(WHERE variance<>0) AS differing
        FROM rhv.stock_count_line WHERE count_id=:id"""), {"id": entity_id})).mappings().one()
    fields = [
        _field("Count number", row["count_no"]),
        _field("Location", row["location_name"]),
        _field("Counted by", row["counted_by"]),
        _field("Counted on", row["counted_at"], "datetime"),
        _field("Products counted", totals["line_count"], "number"),
        _field("Products with a difference", totals["differing"], "number"),
    ]
    table = None
    if detail and totals["differing"]:
        lines = (await session.execute(text("""SELECT p.name AS product,b.batch_no,cl.expected_qty,cl.counted_qty,cl.variance
            FROM rhv.stock_count_line cl JOIN rhv.product p ON p.id=cl.product_id
            LEFT JOIN rhv.stock_batch b ON b.id=cl.batch_id WHERE cl.count_id=:id AND cl.variance<>0
            ORDER BY abs(cl.variance) DESC,p.name LIMIT :limit"""), {"id": entity_id, "limit": TABLE_ROWS})).mappings().all()
        table = {"title": "Differences found",
                 "columns": [{"key": "product", "label": "Product", "kind": "text"},
                             {"key": "batch_no", "label": "Batch", "kind": "text"},
                             {"key": "expected_qty", "label": "System says", "kind": "number"},
                             {"key": "counted_qty", "label": "Counted", "kind": "number"},
                             {"key": "variance", "label": "Difference", "kind": "number"}],
                 "rows": [dict(line) for line in lines],
                 "note": f"Showing the {TABLE_ROWS} largest differences." if totals["differing"] > TABLE_ROWS else None}
    return _result(f"Stock count {row['count_no']}", f"{row['location_name']} · {totals['differing']} difference(s)", fields, table)


def _who_join(column: str) -> str:
    # The "who" column may hold a user id or an employee id, so accept either.
    return f"""LEFT JOIN rhv.user_account ua ON ua.id={column}
        LEFT JOIN rhv.employee pe ON pe.id=coalesce(ua.employee_id,{column})"""


_WHO_COLUMNS = "pe.first_name AS by_first,pe.last_name AS by_last,ua.username AS by_username"


def _who(row: Any) -> str | None:
    return _name(row["by_first"], row["by_last"]) or row["by_username"]


def _table(title: str, columns: list[tuple[str, str, str]], rows: list[Any], note: str | None = None):
    if not rows:
        return None
    return {"title": title, "columns": [{"key": k, "label": label, "kind": kind} for k, label, kind in columns],
            "rows": [dict(r) for r in rows], "note": note}


def _money(value: Any) -> str:
    return f"{Decimal(str(value or 0)):,.2f}"


async def _stock_request(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text(f"""SELECT r.request_no,r.requested_at,d.name AS department_name,{_WHO_COLUMNS},
        (SELECT count(*) FROM rhv.stock_request_line x WHERE x.request_id=r.id) AS line_count
        FROM rhv.stock_request r LEFT JOIN rhv.department d ON d.id=r.department_id
        {_who_join('r.requested_by')} WHERE r.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    fields = [
        _field("Request number", row["request_no"]),
        _field("Requested by", _who(row)),
        _field("Department", row["department_name"]),
        _field("Requested on", row["requested_at"], "datetime"),
        _field("Items requested", row["line_count"], "number"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT coalesce(p.name,l.free_text_description) AS item,u.code AS unit,
            l.requested_qty FROM rhv.stock_request_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            LEFT JOIN rhv.unit_of_measure u ON u.id=l.unit_id WHERE l.request_id=:id ORDER BY 1"""),
            {"id": entity_id})).mappings().all()
        # act_on_task approves every line at the requested quantity, so say so.
        table = _table("What is being requested",
                       [("item", "Item", "text"), ("unit", "Unit", "text"), ("requested_qty", "Quantity", "number")],
                       lines, "Approving this approves every item at the quantity requested.")
    return _result(f"Stock request {row['request_no']}",
                   f"{row['department_name'] or 'No department'} · {row['line_count']} item(s)", fields, table)


async def _purchase_request(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text(f"""SELECT r.request_no,r.requested_at,d.name AS department_name,{_WHO_COLUMNS},
        (SELECT count(*) FROM rhv.purchase_request_line x WHERE x.request_id=r.id) AS line_count,
        (SELECT coalesce(sum(x.quantity*x.estimated_unit_price),0) FROM rhv.purchase_request_line x WHERE x.request_id=r.id) AS estimated_total
        FROM rhv.purchase_request r LEFT JOIN rhv.department d ON d.id=r.department_id
        {_who_join('r.requested_by')} WHERE r.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    fields = [
        _field("Request number", row["request_no"]),
        _field("Requested by", _who(row)),
        _field("Department", row["department_name"]),
        _field("Requested on", row["requested_at"], "datetime"),
        _field("Items requested", row["line_count"], "number"),
        _field("Estimated total", row["estimated_total"], "money"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT coalesce(p.name,l.description) AS item,u.code AS unit,l.quantity,
            l.estimated_unit_price,l.quantity*l.estimated_unit_price AS estimated_total
            FROM rhv.purchase_request_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            LEFT JOIN rhv.unit_of_measure u ON u.id=l.unit_id WHERE l.request_id=:id ORDER BY 1"""),
            {"id": entity_id})).mappings().all()
        table = _table("What is being requested",
                       [("item", "Item", "text"), ("unit", "Unit", "text"), ("quantity", "Quantity", "number"),
                        ("estimated_unit_price", "Estimated unit price", "money"),
                        ("estimated_total", "Estimated total", "money")], lines)
    return _result(f"Purchase request {row['request_no']}",
                   f"{row['department_name'] or 'No department'} · about {_money(row['estimated_total'])}", fields, table)


async def _purchase_order(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text(f"""SELECT o.po_no,o.ordered_at,o.currency,s.name AS supplier_name,{_WHO_COLUMNS},
        (SELECT count(*) FROM rhv.purchase_order_line x WHERE x.purchase_order_id=o.id) AS line_count,
        (SELECT coalesce(sum(x.ordered_qty*x.unit_price),0) FROM rhv.purchase_order_line x WHERE x.purchase_order_id=o.id) AS total
        FROM rhv.purchase_order o LEFT JOIN rhv.supplier s ON s.id=o.supplier_id
        {_who_join('o.created_by')} WHERE o.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    currency = (row["currency"] or "").strip()
    fields = [
        _field("Order number", row["po_no"]),
        _field("Supplier", row["supplier_name"]),
        _field("Prepared by", _who(row)),
        _field("Ordered on", row["ordered_at"], "datetime"),
        _field("Items ordered", row["line_count"], "number"),
        _field(f"Order total ({currency})" if currency else "Order total", row["total"], "money"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT coalesce(p.name,l.description) AS item,u.code AS unit,l.ordered_qty,
            l.unit_price,l.ordered_qty*l.unit_price AS line_total
            FROM rhv.purchase_order_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            LEFT JOIN rhv.unit_of_measure u ON u.id=l.unit_id WHERE l.purchase_order_id=:id ORDER BY 1"""),
            {"id": entity_id})).mappings().all()
        table = _table("What is being ordered",
                       [("item", "Item", "text"), ("unit", "Unit", "text"), ("ordered_qty", "Quantity", "number"),
                        ("unit_price", "Unit price", "money"), ("line_total", "Total", "money")], lines)
    return _result(f"Purchase order {row['po_no']}",
                   f"{row['supplier_name'] or 'No supplier'} · {currency} {_money(row['total'])}".replace("  ", " "), fields, table)


async def _goods_receipt(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text(f"""SELECT g.receipt_no,g.received_at,po.po_no,s.name AS supplier_name,
        l.name AS location_name,{_WHO_COLUMNS},
        (SELECT count(*) FROM rhv.goods_receipt_line x WHERE x.goods_receipt_id=g.id) AS line_count,
        (SELECT coalesce(sum(x.rejected_qty),0) FROM rhv.goods_receipt_line x WHERE x.goods_receipt_id=g.id) AS rejected_total
        FROM rhv.goods_receipt g LEFT JOIN rhv.purchase_order po ON po.id=g.purchase_order_id
        LEFT JOIN rhv.supplier s ON s.id=po.supplier_id LEFT JOIN rhv.storage_location l ON l.id=g.destination_location_id
        {_who_join('g.received_by')} WHERE g.id=:id"""), {"id": entity_id})).mappings().first()
    if row is None:
        return None
    fields = [
        _field("Receipt number", row["receipt_no"]),
        _field("Against purchase order", row["po_no"]),
        _field("Supplier", row["supplier_name"]),
        _field("Received into", row["location_name"]),
        _field("Received by", _who(row)),
        _field("Received on", row["received_at"], "datetime"),
        _field("Items received", row["line_count"], "number"),
        _field("Units rejected", row["rejected_total"], "number"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT p.name AS item,b.batch_no,l.received_qty,l.accepted_qty,l.rejected_qty,l.unit_cost
            FROM rhv.goods_receipt_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id WHERE l.goods_receipt_id=:id ORDER BY 1"""),
            {"id": entity_id})).mappings().all()
        table = _table("What was delivered",
                       [("item", "Item", "text"), ("batch_no", "Batch", "text"), ("received_qty", "Received", "number"),
                        ("accepted_qty", "Accepted", "number"), ("rejected_qty", "Rejected", "number"),
                        ("unit_cost", "Unit cost", "money")], lines)
    return _result(f"Goods receipt {row['receipt_no']}",
                   f"{row['supplier_name'] or 'No supplier'} · {row['line_count']} item(s)", fields, table)


async def _supplier_bill(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT b.bill_no,b.supplier_reference,b.bill_date,b.due_date,b.currency,
        b.subtotal,b.tax_total,b.total,b.delivery_status,s.name AS supplier_name
        FROM rhv.supplier_bill b LEFT JOIN rhv.supplier s ON s.id=b.supplier_id WHERE b.id=:id"""),
        {"id": entity_id})).mappings().first()
    if row is None:
        return None
    currency = (row["currency"] or "").strip()
    suffix = f" ({currency})" if currency else ""
    fields = [
        _field("Bill number", row["bill_no"]),
        _field("Supplier", row["supplier_name"]),
        _field("Supplier's reference", row["supplier_reference"]),
        _field("Bill date", row["bill_date"], "date"),
        _field("Due date", row["due_date"], "date"),
        _field("Goods delivery", _humanize(row["delivery_status"]) if row["delivery_status"] else None),
        _field(f"Subtotal{suffix}", row["subtotal"], "money"),
        _field(f"Tax{suffix}", row["tax_total"], "money"),
        _field(f"Total to pay{suffix}", row["total"], "money"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT coalesce(p.name,l.description) AS item,l.quantity,l.unit_price,
            l.tax_amount,l.line_total FROM rhv.supplier_bill_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            WHERE l.bill_id=:id ORDER BY 1"""), {"id": entity_id})).mappings().all()
        table = _table("What the bill is for",
                       [("item", "Item", "text"), ("quantity", "Quantity", "number"), ("unit_price", "Unit price", "money"),
                        ("tax_amount", "Tax", "money"), ("line_total", "Line total", "money")], lines)
    return _result(f"Supplier bill {row['bill_no']}",
                   f"{row['supplier_name'] or 'No supplier'} · {currency} {_money(row['total'])}".replace("  ", " "), fields, table)


async def _stock_adjustment(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT a.adjustment_no,a.reason,l.name AS location_name,
        (SELECT count(*) FROM rhv.stock_adjustment_line x WHERE x.adjustment_id=a.id) AS line_count
        FROM rhv.stock_adjustment a LEFT JOIN rhv.storage_location l ON l.id=a.location_id WHERE a.id=:id"""),
        {"id": entity_id})).mappings().first()
    if row is None:
        return None
    fields = [
        _field("Adjustment number", row["adjustment_no"]),
        _field("Location", row["location_name"]),
        _field("Reason given", row["reason"]),
        _field("Products affected", row["line_count"], "number"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT p.name AS item,b.batch_no,l.quantity_delta
            FROM rhv.stock_adjustment_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id WHERE l.adjustment_id=:id ORDER BY 1"""),
            {"id": entity_id})).mappings().all()
        table = _table("Stock changes",
                       [("item", "Item", "text"), ("batch_no", "Batch", "text"), ("quantity_delta", "Change", "delta")], lines)
    return _result(f"Stock adjustment {row['adjustment_no']}",
                   f"{row['location_name'] or 'No location'} · {row['line_count']} product(s)", fields, table)


async def _stock_transfer(session: AsyncSession, entity_id: UUID, detail: bool):
    row = (await session.execute(text("""SELECT t.transfer_no,src.name AS source_name,dst.name AS destination_name,
        (SELECT count(*) FROM rhv.stock_transfer_line x WHERE x.transfer_id=t.id) AS line_count
        FROM rhv.stock_transfer t LEFT JOIN rhv.storage_location src ON src.id=t.source_location_id
        LEFT JOIN rhv.storage_location dst ON dst.id=t.destination_location_id WHERE t.id=:id"""),
        {"id": entity_id})).mappings().first()
    if row is None:
        return None
    fields = [
        _field("Transfer number", row["transfer_no"]),
        _field("Moving from", row["source_name"]),
        _field("Moving to", row["destination_name"]),
        _field("Products", row["line_count"], "number"),
    ]
    table = None
    if detail:
        lines = (await session.execute(text("""SELECT p.name AS item,b.batch_no,l.dispatched_qty
            FROM rhv.stock_transfer_line l LEFT JOIN rhv.product p ON p.id=l.product_id
            LEFT JOIN rhv.stock_batch b ON b.id=l.batch_id WHERE l.transfer_id=:id ORDER BY 1"""),
            {"id": entity_id})).mappings().all()
        table = _table("What is being moved",
                       [("item", "Item", "text"), ("batch_no", "Batch", "text"), ("dispatched_qty", "Quantity", "number")], lines)
    return _result(f"Stock transfer {row['transfer_no']}",
                   f"{row['source_name'] or '?'} → {row['destination_name'] or '?'}", fields, table)


async def _generic(session: AsyncSession, entity_type: str, entity_id: UUID):
    """Types without a dedicated summary yet: show the record number plus where it belongs."""
    title = await describe_entity(session, entity_type, entity_id)
    department_id, location_id = await task_scope(session, entity_type, entity_id)
    fields = []
    if department_id:
        name = (await session.execute(text("SELECT name FROM rhv.department WHERE id=:id"), {"id": department_id})).scalar_one_or_none()
        fields.append(_field("Department", name))
    if location_id:
        name = (await session.execute(text("SELECT name FROM rhv.storage_location WHERE id=:id"), {"id": location_id})).scalar_one_or_none()
        fields.append(_field("Location", name))
    return _result(title, None, fields)


BUILDERS = {
    "leave_request": _leave_request,
    "pharmacy_return": _pharmacy_return,
    "import_batch": _import_batch,
    "expense_entry": _expense_entry,
    "stock_count": _stock_count,
    "stock_request": _stock_request,
    "purchase_request": _purchase_request,
    "purchase_order": _purchase_order,
    "goods_receipt": _goods_receipt,
    "supplier_bill": _supplier_bill,
    "stock_adjustment": _stock_adjustment,
    "stock_transfer": _stock_transfer,
}


async def summarize_entity(session: AsyncSession, entity_type: str, entity_id: UUID, *, detail: bool = True):
    """Never raises: a failing summary must not stop someone from opening or deciding their task.

    The savepoint keeps a bad query from poisoning the caller's transaction.
    """
    try:
        async with session.begin_nested():
            builder = BUILDERS.get(entity_type)
            summary = await builder(session, entity_id, detail) if builder else await _generic(session, entity_type, entity_id)
            return summary
    except Exception:
        log.exception("Could not summarise %s %s for a workflow task", entity_type, entity_id)
        return None