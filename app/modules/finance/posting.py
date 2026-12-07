"""Transactional double-entry posting helpers for operational finance records."""

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.services import write_audit_log


def _money(value: Decimal | int | str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def _role_account(session: AsyncSession, role_key: str) -> dict[str, Any]:
    row = (await session.execute(text("""SELECT a.id,a.code,a.name,a.account_type,a.posting_allowed,a.is_active,
        r.expected_account_type
        FROM rhv.finance_account_role r JOIN rhv.accounting_account a ON a.id=r.account_id
        WHERE r.role_key=:role"""), {"role": role_key})).mappings().first()
    if not row or not row["is_active"] or not row["posting_allowed"] or row["account_type"] != row["expected_account_type"]:
        raise HTTPException(status_code=409, detail=f"Accounting setup is incomplete: configure the '{role_key}' account role.")
    return dict(row)


async def _category_account(session: AsyncSession, entry_kind: str, category: str,
                            fallback_role: str) -> dict[str, Any]:
    normalized = (category or "general").strip().casefold() or "general"
    row = (await session.execute(text("""SELECT a.id,a.code,a.name,a.account_type,a.posting_allowed,a.is_active
        FROM rhv.finance_category_account c JOIN rhv.accounting_account a ON a.id=c.account_id
        WHERE c.entry_kind=:kind AND lower(c.category_key)=:category AND c.is_active"""),
        {"kind": entry_kind, "category": normalized})).mappings().first()
    if row:
        if not row["is_active"] or not row["posting_allowed"]:
            raise HTTPException(status_code=409, detail=f"The account mapped to category '{normalized}' is inactive or is a grouping account.")
        return dict(row)
    return await _role_account(session, fallback_role)


async def _product_account(session: AsyncSession, product_id: UUID | None, kind: str,
                           fallback_role: str) -> dict[str, Any]:
    if product_id:
        row = (await session.execute(text(f"""SELECT a.id,a.code,a.name,a.account_type,a.posting_allowed,a.is_active
            FROM rhv.product p JOIN rhv.finance_product_category_account m ON m.product_category_id=p.category_id
            JOIN rhv.accounting_account a ON a.id=m.{kind}_account_id
            WHERE p.id=:product AND m.{kind}_account_id IS NOT NULL"""),
            {"product": product_id})).mappings().first()
        if row:
            expected = "asset" if kind == "inventory" else "expense"
            if not row["is_active"] or not row["posting_allowed"] or row["account_type"] != expected:
                raise HTTPException(status_code=409, detail="A product category maps to an inactive or non-posting account.")
            return dict(row)
    return await _role_account(session, fallback_role)


async def _post_journal(
    session: AsyncSession,
    actor_id: UUID,
    *,
    event_key: str,
    source_type: str,
    source_id: UUID,
    reference_prefix: str,
    description: str,
    entry_date: date,
    lines: list[dict[str, Any]],
    finance_period_id: UUID | None = None,
    reversal_of_id: UUID | None = None,
    journal_reference_prefix: str | None = None,
) -> UUID:
    previous = await session.scalar(text("""SELECT journal_entry_id FROM rhv.accounting_posting_log
        WHERE source_type=:type AND source_id=:id AND event_key=:event"""),
        {"type": source_type, "id": source_id, "event": event_key})
    if previous:
        return previous
    if len(lines) < 2:
        raise HTTPException(status_code=409, detail="The accounting rule did not create enough journal lines.")
    debit = sum((_money(line.get("debit", 0)) for line in lines), Decimal("0"))
    credit = sum((_money(line.get("credit", 0)) for line in lines), Decimal("0"))
    if debit <= 0 or debit != credit:
        raise HTTPException(status_code=409, detail="The generated journal is not balanced. Check the configured account rules.")

    if finance_period_id:
        period = (await session.execute(text("""SELECT id,status,starts_on,ends_on FROM rhv.finance_period
            WHERE id=:id FOR UPDATE"""), {"id": finance_period_id})).mappings().first()
    else:
        period = (await session.execute(text("""SELECT id,status,starts_on,ends_on FROM rhv.finance_period
            WHERE :day BETWEEN starts_on AND ends_on ORDER BY starts_on LIMIT 1 FOR UPDATE"""),
            {"day": entry_date})).mappings().first()
    if not period or period["status"] != "open" or not period["starts_on"] <= entry_date <= period["ends_on"]:
        raise HTTPException(status_code=409, detail="There is no open finance period for this transaction date.")

    for line in lines:
        if line["debit"] and line["credit"]:
            raise HTTPException(status_code=409, detail="A journal line cannot contain both a debit and a credit.")
        account = (await session.execute(text("""SELECT account_type,is_active,posting_allowed
            FROM rhv.accounting_account WHERE id=:id"""), {"id": line["account_id"]})).mappings().first()
        if not account or not account["is_active"] or not account["posting_allowed"]:
            raise HTTPException(status_code=409, detail="A posting rule points to an inactive or non-posting account.")

    reference = f"{(journal_reference_prefix or reference_prefix)[:87]}-{source_id.hex}"
    idempotency = f"auto:{event_key}:{source_id}"
    entry_id = (await session.execute(text("""INSERT INTO rhv.journal_entry
        (reference,description,entry_date,finance_period_id,status,source_type,source_id,reversal_of_id,idempotency_key,created_by)
        VALUES (:reference,:description,:day,:period,'draft',:type,:source,:reversal,:key,:actor) RETURNING id"""), {
            "reference": reference, "description": description[:500], "day": entry_date,
            "period": period["id"], "type": source_type, "source": source_id,
            "reversal": reversal_of_id, "key": idempotency, "actor": actor_id,
        })).scalar_one()
    for number, line in enumerate(lines, 1):
        journal_line_id = await session.scalar(text("""INSERT INTO rhv.journal_line
            (journal_entry_id,line_no,account_id,description,debit,credit,department_id,partner_type,partner_id)
            VALUES (:entry,:number,:account,:description,:debit,:credit,:department,:partner_type,:partner_id)
            RETURNING id"""), {
                "entry": entry_id, "number": number, "account": line["account_id"],
                "description": (line.get("description") or description)[:300],
                "debit": _money(line.get("debit", 0)), "credit": _money(line.get("credit", 0)),
                "department": line.get("department_id"), "partner_type": line.get("partner_type"),
                "partner_id": line.get("partner_id"),
            })
        for dimension, shares in (line.get("analytic_distribution") or {}).items():
            for share in shares:
                await session.execute(text("""INSERT INTO rhv.journal_line_analytic_distribution
                    (journal_line_id,dimension_key,analytic_account_id,percentage)
                    VALUES (:line,:dimension,:account,:percentage)"""), {
                    "line": journal_line_id,
                    "dimension": dimension, "account": share["analytic_account_id"],
                    "percentage": share["percentage"],
                })
    await session.execute(text("""UPDATE rhv.journal_entry SET status='posted',posted_by=:actor,posted_at=now()
        WHERE id=:id"""), {"actor": actor_id, "id": entry_id})
    await session.execute(text("""INSERT INTO rhv.accounting_posting_log
        (source_type,source_id,event_key,journal_entry_id) VALUES (:type,:source,:event,:journal)"""), {
            "type": source_type, "source": source_id, "event": event_key, "journal": entry_id,
        })
    await write_audit_log(session, actor_id, "journal_entry.auto_posted", "journal_entry", entry_id,
                          {"source_type": source_type, "source_id": str(source_id), "event": event_key})
    return entry_id


async def post_supplier_bill(session: AsyncSession, actor_id: UUID, bill_id: UUID) -> UUID:
    bill = (await session.execute(text("""SELECT id,bill_no,supplier_id,bill_date,finance_period_id,total,tax_total
        FROM rhv.supplier_bill WHERE id=:id"""), {"id": bill_id})).mappings().first()
    if not bill:
        raise HTTPException(status_code=404, detail="Supplier bill was not found for accounting.")
    lines = (await session.execute(text("""SELECT bl.id,bl.product_id,bl.description,bl.line_total,bl.tax_amount,
        p.is_stockable,p.category_id,(bl.goods_receipt_line_id IS NOT NULL OR EXISTS(
          SELECT 1 FROM rhv.bill_receipt_match m WHERE m.bill_line_id=bl.id)) AS receipt_matched
        FROM rhv.supplier_bill_line bl
        LEFT JOIN rhv.product p ON p.id=bl.product_id WHERE bl.bill_id=:id ORDER BY bl.id"""),
        {"id": bill_id})).mappings().all()
    if not lines:
        raise HTTPException(status_code=409, detail="A bill needs at least one line before it can post to accounting.")
    journal_lines: list[dict[str, Any]] = []
    for line in lines:
        base = _money(Decimal(line["line_total"]) - Decimal(line["tax_amount"]))
        if base:
            if line["product_id"] and line["is_stockable"] and line["receipt_matched"]:
                account = await _role_account(session, "goods_received_not_invoiced")
            elif line["product_id"] and line["is_stockable"]:
                account = await _product_account(session, line["product_id"], "inventory", "inventory_default")
            elif line["product_id"]:
                account = await _product_account(session, line["product_id"], "expense", "expense_general")
            else:
                account = await _role_account(session, "expense_general")
            journal_lines.append({"account_id": account["id"], "description": line["description"],
                                  "debit": base, "credit": 0})
        tax = _money(line["tax_amount"])
        if tax:
            account = await _role_account(session, "tax_input")
            journal_lines.append({"account_id": account["id"], "description": f"Input tax: {line['description']}",
                                  "debit": tax, "credit": 0})
    payable = await _role_account(session, "payable_trade")
    journal_lines.append({"account_id": payable["id"], "description": f"Supplier payable {bill['bill_no']}",
                          "debit": 0, "credit": _money(bill["total"]),
                          "partner_type": "supplier", "partner_id": bill["supplier_id"]})
    return await _post_journal(session, actor_id, event_key="supplier_bill.approved", source_type="supplier_bill",
        source_id=bill_id, reference_prefix="BILL", description=f"Supplier bill {bill['bill_no']}",
        entry_date=bill["bill_date"], finance_period_id=bill["finance_period_id"], lines=journal_lines)


async def post_revenue_entry(session: AsyncSession, actor_id: UUID, entry_id: UUID) -> UUID:
    revenue = (await session.execute(text("""SELECT id,reference,description,amount,recognized_on,finance_period_id,
        department_id,category,revenue_source,service_key,revenue_account_id,analytic_account_id
        FROM rhv.revenue_entry WHERE id=:id"""), {"id": entry_id})).mappings().first()
    if not revenue:
        raise HTTPException(status_code=404, detail="Revenue record was not found for accounting.")
    pharmacy = await session.scalar(text("""SELECT EXISTS(SELECT 1 FROM rhv.pharmacy_dispense_detail
        WHERE revenue_entry_id=:id)"""), {"id": entry_id})
    if revenue["revenue_account_id"]:
        account = (await session.execute(text("""SELECT id,code,name,account_type,posting_allowed,is_active
            FROM rhv.accounting_account WHERE id=:id"""), {"id": revenue["revenue_account_id"]})).mappings().first()
        if not account or account["account_type"] != "revenue" or not account["is_active"] or not account["posting_allowed"]:
            raise HTTPException(status_code=409, detail="The revenue entry is mapped to an inactive or non-posting revenue account.")
    elif revenue["department_id"]:
        mapped = (await session.execute(text("""SELECT m.account_id,m.analytic_account_id,a.code,a.name,a.account_type,
            a.posting_allowed,a.is_active FROM rhv.finance_department_revenue_account m
            JOIN rhv.accounting_account a ON a.id=m.account_id
            WHERE m.department_id=:department AND m.service_key=:service AND m.is_active"""), {
            "department": revenue["department_id"], "service": revenue["service_key"],
        })).mappings().first()
        if mapped:
            account = dict(mapped)
            if not revenue["analytic_account_id"] and mapped["analytic_account_id"]:
                revenue = dict(revenue) | {"analytic_account_id": mapped["analytic_account_id"]}
        else:
            account = await _category_account(session, "revenue", revenue["category"],
                                              "revenue_pharmacy" if pharmacy else "revenue_services")
    else:
        account = await _category_account(session, "revenue", revenue["category"],
                                          "revenue_pharmacy" if pharmacy else "revenue_services")
    if not account["is_active"] or not account["posting_allowed"] or account["account_type"] != "revenue":
        raise HTTPException(status_code=409, detail="The revenue mapping is inactive or does not allow posting.")
    source = revenue["revenue_source"] or "credit"
    debit_account = await _role_account(session, {
        "cash": "cash_default", "bank": "bank_default", "credit": "receivable_trade",
    }.get(source, "receivable_trade"))
    amount = _money(revenue["amount"])
    debit_label = {"cash": "Cash received", "bank": "Bank receipt", "credit": "Receivable"}.get(source, "Receivable")
    analytic_distribution: dict[str, list[dict[str, Any]]] = {}
    if revenue["analytic_account_id"]:
        analytic_distribution["patient_type"] = [{
            "analytic_account_id": revenue["analytic_account_id"], "percentage": Decimal("100"),
        }]
    journal_lines = [
        {"account_id": debit_account["id"], "description": f"{debit_label}: {revenue['description']}",
         "debit": amount, "credit": 0, "department_id": revenue["department_id"]},
        {"account_id": account["id"], "description": revenue["description"],
         "debit": 0, "credit": amount, "department_id": revenue["department_id"],
         "analytic_distribution": analytic_distribution},
    ]
    return await _post_journal(session, actor_id, event_key="revenue_entry.posted", source_type="revenue_entry",
        source_id=entry_id, reference_prefix="REV", description=revenue["description"],
        entry_date=revenue["recognized_on"], finance_period_id=revenue["finance_period_id"], lines=journal_lines,
        journal_reference_prefix=revenue["reference"] or None)


async def post_expense_entry(session: AsyncSession, actor_id: UUID, entry_id: UUID) -> UUID | None:
    expense = (await session.execute(text("""SELECT id,reference,description,amount,incurred_on,finance_period_id,
        department_id,supplier_bill_id,category FROM rhv.expense_entry WHERE id=:id"""),
        {"id": entry_id})).mappings().first()
    if not expense:
        raise HTTPException(status_code=404, detail="Expense record was not found for accounting.")
    # A linked supplier bill already creates the liability and cost journal.
    if expense["supplier_bill_id"]:
        return None
    account = await _category_account(session, "expense", expense["category"], "expense_general")
    payable = await _role_account(session, "payable_trade")
    amount = _money(expense["amount"])
    lines = [
        {"account_id": account["id"], "description": expense["description"],
         "debit": amount, "credit": 0, "department_id": expense["department_id"]},
        {"account_id": payable["id"], "description": f"Accrued payable: {expense['description']}",
         "debit": 0, "credit": amount, "department_id": expense["department_id"]},
    ]
    return await _post_journal(session, actor_id, event_key="expense_entry.approved", source_type="expense_entry",
        source_id=entry_id, reference_prefix="EXP", description=expense["description"],
        entry_date=expense["incurred_on"], finance_period_id=expense["finance_period_id"], lines=lines)


async def post_supplier_payment(session: AsyncSession, actor_id: UUID, payment_id: UUID) -> UUID:
    payment = (await session.execute(text("""SELECT id,supplier_id,payment_reference,amount,paid_at,status
        FROM rhv.supplier_payment WHERE id=:id"""), {"id": payment_id})).mappings().first()
    if not payment:
        raise HTTPException(status_code=404, detail="Supplier payment was not found for accounting.")
    payable = await _role_account(session, "payable_trade")
    advance = await _role_account(session, "supplier_advances_clearing")
    bank = await _role_account(session, "bank_default")
    amount = _money(payment["amount"])
    lines = [
        {"account_id": advance["id"], "description": f"Supplier advance: {payment['payment_reference']}",
         "debit": amount, "credit": 0, "partner_type": "supplier", "partner_id": payment["supplier_id"]},
        {"account_id": bank["id"], "description": f"Bank payment: {payment['payment_reference']}",
         "debit": 0, "credit": amount},
    ]
    return await _post_journal(session, actor_id, event_key="supplier_payment.recorded", source_type="supplier_payment",
        source_id=payment_id, reference_prefix="PAY", description=f"Supplier payment {payment['payment_reference']}",
        entry_date=payment["paid_at"].date(), lines=lines)


async def post_payment_allocation(session: AsyncSession, actor_id: UUID, allocation_id: UUID) -> UUID:
    allocation = (await session.execute(text("""SELECT a.id,a.amount,p.supplier_id,p.paid_at,p.payment_reference,
        b.supplier_id AS bill_supplier,b.supplier_reference FROM rhv.payment_allocation a
        JOIN rhv.supplier_payment p ON p.id=a.payment_id JOIN rhv.supplier_bill b ON b.id=a.bill_id
        WHERE a.id=:id"""), {"id": allocation_id})).mappings().first()
    if not allocation:
        raise HTTPException(status_code=404, detail="Payment allocation was not found for accounting.")
    if allocation["supplier_id"] != allocation["bill_supplier"]:
        raise HTTPException(status_code=409, detail="Payment and bill suppliers do not match.")
    payable = await _role_account(session, "payable_trade")
    advance = await _role_account(session, "supplier_advances_clearing")
    amount = _money(allocation["amount"])
    lines = [
        {"account_id": payable["id"], "description": f"Apply payment to {allocation['bill_supplier']}",
         "debit": amount, "credit": 0, "partner_type": "supplier", "partner_id": allocation["supplier_id"]},
        {"account_id": advance["id"], "description": f"Clear supplier advance {allocation['payment_reference']}",
         "debit": 0, "credit": amount, "partner_type": "supplier", "partner_id": allocation["supplier_id"]},
    ]
    return await _post_journal(session, actor_id, event_key="payment_allocation.created", source_type="payment_allocation",
        source_id=allocation_id, reference_prefix="ALLOC", description=f"Apply payment to bill {allocation['bill_supplier']}",
        entry_date=allocation["paid_at"].date(), lines=lines)


async def post_cash_receipt(session: AsyncSession, actor_id: UUID, receipt_id: UUID) -> UUID:
    receipt = (await session.execute(text("""SELECT id,receipt_reference,amount,received_at,status,customer_id,payment_source
        FROM rhv.cash_receipt WHERE id=:id"""), {"id": receipt_id})).mappings().first()
    if not receipt:
        raise HTTPException(status_code=404, detail="Cash receipt was not found for accounting.")
    cash = await _role_account(session, "cash_default" if receipt["payment_source"] == "cash" else "bank_default")
    unapplied = await _role_account(session, "unapplied_receipts")
    amount = _money(receipt["amount"])
    lines = [
        {"account_id": cash["id"], "description": f"Receipt {receipt['receipt_reference']}", "debit": amount, "credit": 0},
        {"account_id": unapplied["id"], "description": "Unapplied customer receipt", "debit": 0, "credit": amount,
         "partner_type": "customer" if receipt["customer_id"] else None,
         "partner_id": receipt["customer_id"]},
    ]
    return await _post_journal(session, actor_id, event_key="cash_receipt.recorded", source_type="cash_receipt",
        source_id=receipt_id, reference_prefix="RCPT", description=f"Cash receipt {receipt['receipt_reference']}",
        entry_date=receipt["received_at"].date(), lines=lines)


async def post_revenue_receipt_allocation(session: AsyncSession, actor_id: UUID, allocation_id: UUID) -> UUID:
    allocation = (await session.execute(text("""SELECT a.id,a.amount,r.receipt_reference,r.received_at,e.department_id
        FROM rhv.revenue_receipt_allocation a JOIN rhv.cash_receipt r ON r.id=a.receipt_id
        JOIN rhv.revenue_entry e ON e.id=a.revenue_entry_id WHERE a.id=:id"""),
        {"id": allocation_id})).mappings().first()
    if not allocation:
        raise HTTPException(status_code=404, detail="Receipt allocation was not found for accounting.")
    unapplied = await _role_account(session, "unapplied_receipts")
    receivable = await _role_account(session, "receivable_trade")
    amount = _money(allocation["amount"])
    lines = [
        {"account_id": unapplied["id"], "description": f"Allocate receipt {allocation['receipt_reference']}",
         "debit": amount, "credit": 0},
        {"account_id": receivable["id"], "description": "Settle customer receivable", "debit": 0,
         "credit": amount, "department_id": allocation["department_id"]},
    ]
    return await _post_journal(session, actor_id, event_key="revenue_receipt_allocation.created",
        source_type="revenue_receipt_allocation", source_id=allocation_id, reference_prefix="RCPT-ALLOC",
        description=f"Allocate receipt {allocation['receipt_reference']}",
        entry_date=allocation["received_at"].date(), lines=lines)


async def record_accounting_exception(session: AsyncSession, source_type: str, source_id: UUID,
                                      event_key: str, message: str, details: dict[str, Any] | None = None) -> None:
    await session.execute(text("""INSERT INTO rhv.finance_accounting_exception
        (source_type,source_id,event_key,message,details) VALUES (:type,:id,:event,:message,CAST(:details AS jsonb))
        ON CONFLICT(source_type,source_id,event_key) DO UPDATE SET
          message=EXCLUDED.message,details=EXCLUDED.details
        WHERE rhv.finance_accounting_exception.status='open'"""), {
            "type": source_type, "id": source_id, "event": event_key, "message": message,
            "details": json.dumps(details or {}, default=str),
        })


async def post_stock_movement(session: AsyncSession, actor_id: UUID, movement_id: UUID) -> UUID | None:
    movement = (await session.execute(text("""SELECT id,movement_no,movement_type,reference_type,reference_id,
        reversal_of_id,posted_at,reason FROM rhv.stock_movement WHERE id=:id"""), {"id": movement_id})).mappings().first()
    if not movement:
        return None
    movement_type = movement["movement_type"]
    event = f"stock_movement.{movement_type}"
    if movement_type == "reversal" and movement["reversal_of_id"]:
        original_type = await session.scalar(text("SELECT movement_type FROM rhv.stock_movement WHERE id=:id"),
                                             {"id": movement["reversal_of_id"]})
        if original_type in {"receipt", "issue", "opening", "adjustment", "return"}:
            return await reverse_auto_journal(session, actor_id, "stock_movement", movement["reversal_of_id"],
                f"stock_movement.{original_type}", movement["reason"] or "Stock reversal",
                movement["posted_at"].date() if movement["posted_at"] else None)
        return None
    if movement_type in {"transfer_in", "transfer_out"}:
        return None
    if movement_type not in {"receipt", "issue", "opening", "adjustment", "return"}:
        return None
    lines = (await session.execute(text("""SELECT ml.product_id,ml.quantity,ml.direction,ml.unit_cost,ml.cost_known,
        p.is_stockable,p.category_id,l.owner_department_id
        FROM rhv.stock_movement_line ml JOIN rhv.product p ON p.id=ml.product_id
        JOIN rhv.storage_location l ON l.id=ml.location_id WHERE ml.movement_id=:id ORDER BY ml.product_id,ml.location_id"""),
        {"id": movement_id})).mappings().all()
    if not lines:
        return None
    missing = [line for line in lines if not line["cost_known"] or line["unit_cost"] is None]
    if missing:
        await record_accounting_exception(session, "stock_movement", movement_id, event,
            "Stock was posted but one or more lines have no known unit cost; the accounting journal is waiting for valuation.",
            {"unvalued_line_count": len(missing), "movement_no": movement["movement_no"]})
        return None
    journal_lines: list[dict[str, Any]] = []
    total_value = Decimal("0")
    for line in lines:
        amount = _money(Decimal(line["quantity"]) * Decimal(line["unit_cost"]))
        if amount == 0:
            continue
        total_value += amount
        inventory = await _product_account(session, line["product_id"], "inventory", "inventory_default")
        base = {"department_id": line["owner_department_id"]}
        if movement_type in {"receipt", "opening", "return"}:
            journal_lines.append({"account_id": inventory["id"], "description": "Stock received into inventory",
                                  "debit": amount, "credit": 0, **base})
            if movement_type == "receipt":
                offset = await _role_account(session, "goods_received_not_invoiced")
            elif movement_type == "opening":
                offset = await _role_account(session, "equity_opening")
            else:
                offset = await _product_account(session, line["product_id"], "expense", "expense_stock_consumption")
            journal_lines.append({"account_id": offset["id"], "description": "Offset for stock received",
                                  "debit": 0, "credit": amount, **base})
        elif movement_type == "issue":
            is_pharmacy = movement["reference_type"] == "pharmacy_issue"
            expense = await _product_account(session, line["product_id"], "expense",
                "expense_medicines_consumed" if is_pharmacy else "expense_stock_consumption")
            journal_lines.append({"account_id": expense["id"], "description": "Stock issued for use",
                                  "debit": amount, "credit": 0, **base})
            journal_lines.append({"account_id": inventory["id"], "description": "Inventory issued",
                                  "debit": 0, "credit": amount, **base})
        else:  # stock adjustment, direction is positive for a gain and negative for a loss
            direction = int(line["direction"])
            variance = await _role_account(session, "expense_inventory_variance")
            if direction > 0:
                journal_lines.append({"account_id": inventory["id"], "description": "Stock count increase",
                                      "debit": amount, "credit": 0, **base})
                gain = await _role_account(session, "inventory_gain")
                journal_lines.append({"account_id": gain["id"], "description": "Inventory adjustment gain",
                                      "debit": 0, "credit": amount, **base})
            else:
                journal_lines.append({"account_id": variance["id"], "description": "Stock count decrease",
                                      "debit": amount, "credit": 0, **base})
                journal_lines.append({"account_id": inventory["id"], "description": "Inventory adjustment loss",
                                      "debit": 0, "credit": amount, **base})
    if total_value == 0:
        await record_accounting_exception(session, "stock_movement", movement_id, event,
            "Stock movement has no positive accounting value.", {"movement_no": movement["movement_no"]})
        return None
    return await _post_journal(session, actor_id, event_key=event, source_type="stock_movement",
        source_id=movement_id, reference_prefix="STOCK", description=f"Stock movement {movement['movement_no']}",
        entry_date=movement["posted_at"].date(), lines=journal_lines)


async def post_pharmacy_cost_split(session: AsyncSession, actor_id: UUID, issue_id: UUID) -> UUID | None:
    previous = await session.scalar(text("""SELECT journal_entry_id FROM rhv.accounting_posting_log
        WHERE source_type='pharmacy_issue' AND source_id=:id AND event_key='pharmacy_issue.cost_split'"""),
        {"id": issue_id})
    if previous:
        return previous
    rows = (await session.execute(text("""SELECT d.sold_quantity,il.product_id,ml.unit_cost,ml.cost_known,
        l.owner_department_id FROM rhv.pharmacy_dispense_detail d
        JOIN rhv.pharmacy_issue_line il ON il.id=d.issue_line_id
        JOIN rhv.stock_movement_line ml ON ml.id=il.movement_line_id
        JOIN rhv.pharmacy_issue i ON i.id=il.issue_id
        JOIN rhv.storage_location l ON l.id=i.location_id
        WHERE i.id=:id AND d.sold_quantity>0"""), {"id": issue_id})).mappings().all()
    if not rows:
        return None
    if any(not row["cost_known"] or row["unit_cost"] is None for row in rows):
        await record_accounting_exception(session, "pharmacy_issue", issue_id, "pharmacy_issue.cost_split",
            "Sold pharmacy quantities cannot be classified until their stock cost is known.")
        return None
    lines: list[dict[str, Any]] = []
    total = Decimal("0")
    for row in rows:
        amount = _money(Decimal(row["sold_quantity"]) * Decimal(row["unit_cost"]))
        if amount == 0:
            continue
        cogs = await _product_account(session, row["product_id"], "expense", "expense_medicines_sold")
        consumption = await _product_account(session, row["product_id"], "expense", "expense_medicines_consumed")
        lines.extend([
            {"account_id": cogs["id"], "description": "Cost of medicines sold", "debit": amount, "credit": 0,
             "department_id": row["owner_department_id"]},
            {"account_id": consumption["id"], "description": "Reclassify medicines sold from consumption", "debit": 0,
             "credit": amount, "department_id": row["owner_department_id"]},
        ])
        total += amount
    if total == 0:
        return None
    issue_date = await session.scalar(text("SELECT issued_at::date FROM rhv.pharmacy_issue WHERE id=:id"), {"id": issue_id})
    return await _post_journal(session, actor_id, event_key="pharmacy_issue.cost_split", source_type="pharmacy_issue",
        source_id=issue_id, reference_prefix="PHARM-COST", description="Classify sold pharmacy stock cost",
        entry_date=issue_date, lines=lines)


async def _tax_account(session: AsyncSession, tax_rate_id: UUID | None) -> dict[str, Any]:
    if tax_rate_id:
        row = (await session.execute(text("""SELECT a.id,a.code,a.name,a.account_type,a.is_active,a.posting_allowed
            FROM rhv.finance_tax_rate t JOIN rhv.accounting_account a ON a.id=t.account_id
            WHERE t.id=:id AND t.is_active"""), {"id": tax_rate_id})).mappings().first()
        if row:
            if row["account_type"] != "liability" or not row["is_active"] or not row["posting_allowed"]:
                raise HTTPException(status_code=409, detail="A sales tax rate must map to an active posting liability account.")
            return dict(row)
    return await _role_account(session, "tax_output")


async def post_customer_invoice(session: AsyncSession, actor_id: UUID, invoice_id: UUID) -> UUID:
    invoice = (await session.execute(text("""SELECT id,invoice_no,customer_id,invoice_date,finance_period_id,
        total,department_id,description FROM rhv.customer_invoice WHERE id=:id"""),
        {"id": invoice_id})).mappings().first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Customer invoice was not found for accounting.")
    rows = (await session.execute(text("""SELECT l.*,c.display_name FROM rhv.customer_invoice_line l
        JOIN rhv.customer_invoice i ON i.id=l.invoice_id JOIN rhv.finance_customer c ON c.id=i.customer_id
        WHERE l.invoice_id=:id ORDER BY l.line_no"""), {"id": invoice_id})).mappings().all()
    if not rows:
        raise HTTPException(status_code=409, detail="Add invoice lines before posting this invoice.")
    receivable = await _role_account(session, "receivable_trade")
    lines: list[dict[str, Any]] = [{"account_id": receivable["id"],
        "description": f"Receivable from {invoice['description']}", "debit": _money(invoice["total"]), "credit": 0,
        "partner_type": "customer", "partner_id": invoice["customer_id"],
        "department_id": invoice["department_id"]}]
    tax_rows = []
    for row in rows:
        revenue = await _product_account(session, row["product_id"], "revenue", "revenue_services") \
            if row["product_id"] else await _category_account(session, "revenue", row["category"], "revenue_services")
        if row["net_amount"]:
            lines.append({"account_id": revenue["id"], "description": row["description"],
                          "debit": 0, "credit": _money(row["net_amount"]),
                          "department_id": invoice["department_id"]})
        if row["tax_amount"]:
            tax_account = await _tax_account(session, row["tax_rate_id"])
            lines.append({"account_id": tax_account["id"], "description": f"Sales tax: {row['description']}",
                          "debit": 0, "credit": _money(row["tax_amount"]),
                          "department_id": invoice["department_id"]})
            tax_rows.append((row["tax_rate_id"], row["net_amount"], row["tax_amount"]))
    journal_id = await _post_journal(session, actor_id, event_key="customer_invoice.posted",
        source_type="customer_invoice", source_id=invoice_id, reference_prefix="INV",
        description=f"Customer invoice {invoice['invoice_no']}: {invoice['description']}",
        entry_date=invoice["invoice_date"], finance_period_id=invoice["finance_period_id"], lines=lines)
    for tax_id, base, tax in tax_rows:
        await session.execute(text("""INSERT INTO rhv.finance_tax_transaction
            (tax_rate_id,source_type,source_id,journal_entry_id,tax_date,tax_kind,taxable_amount,tax_amount)
            VALUES (:tax,'customer_invoice',:source,:journal,:day,'output',:base,:amount)"""),
            {"tax": tax_id, "source": invoice_id, "journal": journal_id, "day": invoice["invoice_date"],
             "base": _money(base), "amount": _money(tax)})
    return journal_id


async def post_customer_credit_note(session: AsyncSession, actor_id: UUID, credit_id: UUID) -> UUID:
    credit = (await session.execute(text("""SELECT c.*,i.invoice_no,i.department_id
        FROM rhv.customer_credit_note c JOIN rhv.customer_invoice i ON i.id=c.invoice_id WHERE c.id=:id"""),
        {"id": credit_id})).mappings().first()
    if not credit:
        raise HTTPException(status_code=404, detail="Customer credit note was not found for accounting.")
    invoice_lines = (await session.execute(text("SELECT product_id,category,description,net_amount FROM rhv.customer_invoice_line WHERE invoice_id=:id ORDER BY line_no"),
        {"id": credit["invoice_id"]})).mappings().all()
    net_total = sum((Decimal(line["net_amount"]) for line in invoice_lines), Decimal("0"))
    if net_total <= 0:
        raise HTTPException(status_code=409, detail="The original invoice has no net lines to credit.")
    remaining = _money(credit["net_amount"])
    lines: list[dict[str, Any]] = []
    for index, line in enumerate(invoice_lines):
        if index == len(invoice_lines)-1:
            amount = remaining
        else:
            amount = _money(Decimal(credit["net_amount"]) * Decimal(line["net_amount"]) / net_total)
            remaining -= amount
        if amount <= 0:
            continue
        account = await _product_account(session, line["product_id"], "revenue", "revenue_services") \
            if line["product_id"] else await _category_account(session, "revenue", line["category"], "revenue_services")
        lines.append({"account_id": account["id"], "description": f"Credit: {line['description']}",
                      "debit": amount, "credit": 0, "department_id": credit["department_id"]})
    if credit["tax_amount"]:
        tax_account = await _tax_account(session, None)
        lines.append({"account_id": tax_account["id"], "description": "Reverse sales tax",
                      "debit": _money(credit["tax_amount"]), "credit": 0,
                      "department_id": credit["department_id"]})
    receivable = await _role_account(session, "receivable_trade")
    lines.append({"account_id": receivable["id"], "description": f"Credit note for invoice {credit['invoice_no']}",
                  "debit": 0, "credit": _money(credit["total"]), "partner_type": "customer",
                  "partner_id": credit["customer_id"], "department_id": credit["department_id"]})
    journal_id = await _post_journal(session, actor_id, event_key="customer_credit_note.posted",
        source_type="customer_credit_note", source_id=credit_id, reference_prefix="CN",
        description=f"Credit note {credit['credit_note_no']}: {credit['reason']}",
        entry_date=credit["credit_date"], finance_period_id=credit["finance_period_id"], lines=lines)
    if credit["tax_amount"]:
        await session.execute(text("""INSERT INTO rhv.finance_tax_transaction
            (source_type,source_id,journal_entry_id,tax_date,tax_kind,taxable_amount,tax_amount)
            VALUES ('customer_credit_note',:source,:journal,:day,'output',:base,:amount)"""),
            {"source": credit_id, "journal": journal_id, "day": credit["credit_date"],
             "base": -_money(credit["net_amount"]), "amount": -_money(credit["tax_amount"])})
    return journal_id


async def post_customer_invoice_allocation(session: AsyncSession, actor_id: UUID, allocation_id: UUID) -> UUID:
    row = (await session.execute(text("""SELECT a.id,a.amount,r.receipt_reference,r.received_at,
        i.invoice_no,i.customer_id,i.department_id FROM rhv.customer_invoice_allocation a
        JOIN rhv.cash_receipt r ON r.id=a.receipt_id JOIN rhv.customer_invoice i ON i.id=a.invoice_id
        WHERE a.id=:id"""), {"id": allocation_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Invoice payment allocation was not found for accounting.")
    unapplied = await _role_account(session, "unapplied_receipts")
    receivable = await _role_account(session, "receivable_trade")
    amount = _money(row["amount"])
    lines = [
        {"account_id": unapplied["id"], "description": f"Allocate receipt {row['receipt_reference']}",
         "debit": amount, "credit": 0},
        {"account_id": receivable["id"], "description": f"Settle invoice {row['invoice_no']}",
         "debit": 0, "credit": amount, "partner_type": "customer", "partner_id": row["customer_id"],
         "department_id": row["department_id"]},
    ]
    return await _post_journal(session, actor_id, event_key="customer_invoice_allocation.created",
        source_type="customer_invoice_allocation", source_id=allocation_id, reference_prefix="INV-PAY",
        description=f"Receipt allocation to invoice {row['invoice_no']}",
        entry_date=row["received_at"].date(), lines=lines)


async def reverse_auto_journal(session: AsyncSession, actor_id: UUID, source_type: str,
                               source_id: UUID, event_key: str, reason: str,
                               reversal_date: date | None = None) -> UUID | None:
    original_id = await session.scalar(text("""SELECT journal_entry_id FROM rhv.accounting_posting_log
        WHERE source_type=:type AND source_id=:id AND event_key=:event"""),
        {"type": source_type, "id": source_id, "event": event_key})
    if not original_id:
        return None
    original = (await session.execute(text("SELECT id,reference,entry_date FROM rhv.journal_entry WHERE id=:id AND status='posted'"),
                                     {"id": original_id})).mappings().first()
    if not original:
        return None
    rows = (await session.execute(text("""SELECT id,account_id,description,debit,credit,department_id,partner_type,partner_id
        FROM rhv.journal_line WHERE journal_entry_id=:id ORDER BY line_no"""), {"id": original_id})).mappings().all()
    reverse_lines = []
    for row in rows:
        shares = (await session.execute(text("""SELECT dimension_key,analytic_account_id,percentage
            FROM rhv.journal_line_analytic_distribution WHERE journal_line_id=:line ORDER BY dimension_key"""),
            {"line": row["id"]})).mappings().all()
        distribution: dict[str, list[dict[str, Any]]] = {}
        for share in shares:
            distribution.setdefault(share["dimension_key"], []).append({
                "analytic_account_id": share["analytic_account_id"], "percentage": share["percentage"],
            })
        reverse_lines.append({"account_id": row["account_id"], "description": f"Reversal: {row['description']}",
            "debit": row["credit"], "credit": row["debit"], "department_id": row["department_id"],
            "partner_type": row["partner_type"], "partner_id": row["partner_id"],
            "analytic_distribution": distribution})
    target_date = reversal_date or await session.scalar(text("SELECT current_date"))
    reverse_id = await _post_journal(session, actor_id, event_key=f"{event_key}.reversal",
        source_type=source_type, source_id=source_id, reference_prefix="REVERSAL",
        description=f"Reversal of {original['reference']}: {reason}", entry_date=target_date,
        lines=reverse_lines, reversal_of_id=original_id)
    return reverse_id
