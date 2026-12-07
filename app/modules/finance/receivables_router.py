from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_has_permission
from app.core.pagination import Page
from app.core.services import validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.finance.posting import (
    post_customer_credit_note,
    post_customer_invoice,
    post_customer_invoice_allocation,
)
from app.modules.finance.receivables_schemas import (
    CreditNoteCreate,
    CustomerCreate,
    CustomerPatch,
    InvoiceAllocationCreate,
    InvoiceCreate,
    TaxRateCreate,
)

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


async def _require(session: AsyncSession, user: CurrentUser, permission: str) -> None:
    if not await user_has_permission(session, user.id, permission):
        raise HTTPException(status_code=403, detail="You are not allowed to do that.")


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def _period(session: AsyncSession, period_id: UUID, day: date) -> None:
    row = (await session.execute(text("""SELECT status,starts_on,ends_on FROM rhv.finance_period
        WHERE id=:id FOR UPDATE"""), {"id": period_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=422, detail="Choose a finance period that contains this date.")
    if row["status"] != "open":
        raise HTTPException(status_code=409, detail="This finance period is closed.")
    if not row["starts_on"] <= day <= row["ends_on"]:
        raise HTTPException(status_code=422, detail="The transaction date must fall inside its finance period.")


@router.get("/finance/customers", summary="Search customers, insurers and organisations")
async def list_customers(user: SignedInUser, session: DbSession,
                         q: str | None = None, customer_type: str | None = None,
                         active: bool | None = None,
                         limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    await _require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=200)
    rows = await session.execute(text("""SELECT id,customer_code,display_name,customer_type,tax_id,email,phone,
        billing_address,payment_terms_days,is_active,created_at FROM rhv.finance_customer
        WHERE (CAST(:q AS text) IS NULL OR customer_code ILIKE '%'||CAST(:q AS text)||'%' OR display_name ILIKE '%'||CAST(:q AS text)||'%'
            OR tax_id ILIKE '%'||CAST(:q AS text)||'%')
          AND (CAST(:type AS text) IS NULL OR customer_type=CAST(:type AS text))
          AND (CAST(:active AS boolean) IS NULL OR is_active=CAST(:active AS boolean))
        ORDER BY display_name LIMIT :limit OFFSET :offset"""),
        {"q": q.strip() if q else None, "type": customer_type, "active": active,
         "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.post("/finance/customers", status_code=201, summary="Add a customer or payer")
async def create_customer(payload: CustomerCreate, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.manage")
    row = (await session.execute(text("""INSERT INTO rhv.finance_customer
        (customer_code,display_name,customer_type,tax_id,email,phone,billing_address,payment_terms_days,created_by)
        VALUES (:code,:name,:type,:tax_id,:email,:phone,:address,:terms,:actor)
        RETURNING id,customer_code,display_name,customer_type,tax_id,email,phone,billing_address,payment_terms_days,is_active"""), {
            "code": payload.customer_code.strip(), "name": payload.display_name.strip(),
            "type": payload.customer_type, "tax_id": payload.tax_id, "email": payload.email,
            "phone": payload.phone, "address": payload.billing_address,
            "terms": payload.payment_terms_days, "actor": user.id,
        })).mappings().one()
    await write_audit_log(session, user.id, "finance_customer.created", "finance_customer", row["id"],
                          {"customer_code": row["customer_code"], "customer_type": row["customer_type"]})
    await session.commit()
    return dict(row)


@router.patch("/finance/customers/{customer_id}", summary="Update customer contact or active status")
async def patch_customer(customer_id: UUID, payload: CustomerPatch,
                         user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.manage")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Provide a customer field to update.")
    for key in ("display_name", "is_active", "payment_terms_days"):
        if key in changes and changes[key] is None:
            raise HTTPException(status_code=422, detail=f"{key.replace('_',' ').title()} cannot be empty.")
    if changes.get("display_name") is not None:
        changes["display_name"] = changes["display_name"].strip()
    assignments = ",".join(f"{key}=:{key}" for key in changes)
    changes["id"] = customer_id
    row = (await session.execute(text(f"""UPDATE rhv.finance_customer SET {assignments}
        WHERE id=:id RETURNING id,customer_code,display_name,customer_type,tax_id,email,phone,billing_address,
        payment_terms_days,is_active"""), changes)).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Customer not found.")
    await write_audit_log(session, user.id, "finance_customer.updated", "finance_customer", customer_id, changes)
    await session.commit()
    return dict(row)


@router.get("/finance/taxes/rates", summary="List configured tax rates")
async def list_tax_rates(user: SignedInUser, session: DbSession, active: bool | None = None):
    await _require(session, user, "finance.read")
    rows = await session.execute(text("""SELECT t.id,t.code,t.name,t.rate_percent,t.tax_type,t.account_id,
        a.code AS account_code,a.name AS account_name,t.is_active,t.effective_from,t.effective_to
        FROM rhv.finance_tax_rate t LEFT JOIN rhv.accounting_account a ON a.id=t.account_id
        WHERE (CAST(:active AS boolean) IS NULL OR t.is_active=CAST(:active AS boolean)) ORDER BY t.code"""), {"active": active})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.post("/finance/taxes/rates", status_code=201, summary="Configure a tax rate")
async def create_tax_rate(payload: TaxRateCreate, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.accounting.configure")
    if payload.effective_to and payload.effective_to < payload.effective_from:
        raise HTTPException(status_code=422, detail="Tax end date must be on or after its start date.")
    if payload.tax_type == "both" and payload.account_id:
        raise HTTPException(status_code=422, detail="A tax used for both purchases and sales needs separate input and output account mappings.")
    if payload.account_id:
        account = (await session.execute(text("SELECT account_type,is_active,posting_allowed FROM rhv.accounting_account WHERE id=:id"),
                                         {"id": payload.account_id})).mappings().first()
        expected = "liability" if payload.tax_type == "sales" else "asset"
        if not account or not account["is_active"] or not account["posting_allowed"] or account["account_type"] != expected:
            raise HTTPException(status_code=422, detail=f"Choose an active posting {expected} account for this tax rate.")
    row = (await session.execute(text("""INSERT INTO rhv.finance_tax_rate
        (code,name,rate_percent,tax_type,account_id,effective_from,effective_to)
        VALUES (:code,:name,:rate,:type,:account,:from_date,:to_date)
        RETURNING id,code,name,rate_percent,tax_type,account_id,is_active,effective_from,effective_to"""), {
            "code": payload.code.strip().upper(), "name": payload.name.strip(), "rate": payload.rate_percent,
            "type": payload.tax_type, "account": payload.account_id,
            "from_date": payload.effective_from, "to_date": payload.effective_to,
        })).mappings().one()
    await write_audit_log(session, user.id, "finance_tax_rate.created", "finance_tax_rate", row["id"],
                          {"code": row["code"], "rate_percent": str(row["rate_percent"])})
    await session.commit()
    return dict(row)


@router.post("/finance/invoices", status_code=201, summary="Create a customer invoice draft")
async def create_invoice(payload: InvoiceCreate, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.manage")
    await _period(session, payload.finance_period_id, payload.invoice_date)
    customer = (await session.execute(text("SELECT id,is_active FROM rhv.finance_customer WHERE id=:id"),
                                      {"id": payload.customer_id})).mappings().first()
    if not customer or not customer["is_active"]:
        raise HTTPException(status_code=422, detail="Choose an active customer.")
    subtotal = Decimal("0")
    tax_total = Decimal("0")
    computed = []
    for line in payload.lines:
        net = _money(line.quantity * line.unit_price)
        tax_amount = Decimal("0")
        if line.tax_rate_id:
            tax = (await session.execute(text("""SELECT rate_percent,tax_type,is_active,effective_from,effective_to
                FROM rhv.finance_tax_rate WHERE id=:id"""), {"id": line.tax_rate_id})).mappings().first()
            if not tax or not tax["is_active"] or tax["tax_type"] not in ("sales", "both"):
                raise HTTPException(status_code=422, detail="A selected tax rate is unavailable for sales.")
            if payload.invoice_date < tax["effective_from"] or (tax["effective_to"] and payload.invoice_date > tax["effective_to"]):
                raise HTTPException(status_code=422, detail="The selected tax rate is not effective on this invoice date.")
            tax_amount = _money(net * tax["rate_percent"] / Decimal("100"))
        if line.product_id:
            product = await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.product WHERE id=:id AND is_active)"),
                                           {"id": line.product_id})
            if not product:
                raise HTTPException(status_code=422, detail="One of the invoice products is unavailable.")
        subtotal += net
        tax_total += tax_amount
        computed.append((line, net, tax_amount, net + tax_amount))
    total = subtotal + tax_total
    try:
        invoice_id = (await session.execute(text("""INSERT INTO rhv.customer_invoice
            (invoice_no,customer_id,invoice_date,due_date,finance_period_id,description,subtotal,tax_total,total,
             department_id,source_type,source_id,created_by)
            VALUES (:number,:customer,:day,:due,:period,:description,:subtotal,:tax,:total,:department,:source_type,:source_id,:actor)
            RETURNING id"""), {
                "number": payload.invoice_no.strip(), "customer": payload.customer_id,
                "day": payload.invoice_date, "due": payload.due_date, "period": payload.finance_period_id,
                "description": payload.description.strip(), "subtotal": _money(subtotal),
                "tax": _money(tax_total), "total": _money(total), "department": payload.department_id,
                "source_type": payload.source_type, "source_id": payload.source_id, "actor": user.id,
            })).scalar_one()
        for index, (line, net, tax_amount, line_total) in enumerate(computed, 1):
            await session.execute(text("""INSERT INTO rhv.customer_invoice_line
                (invoice_id,line_no,product_id,description,category,quantity,unit_price,tax_rate_id,net_amount,tax_amount,line_total)
                VALUES (:invoice,:number,:product,:description,:category,:quantity,:price,:tax_rate,:net,:tax,:total)"""), {
                    "invoice": invoice_id, "number": index, "product": line.product_id,
                    "description": line.description.strip(), "category": line.category.strip().casefold(),
                    "quantity": line.quantity, "price": line.unit_price, "tax_rate": line.tax_rate_id,
                    "net": net, "tax": tax_amount, "total": line_total,
                })
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That invoice number is already in use.") from exc
    await write_audit_log(session, user.id, "customer_invoice.created", "customer_invoice", invoice_id,
                          {"invoice_no": payload.invoice_no, "total": str(_money(total))})
    await session.commit()
    return await _invoice_detail(session, invoice_id)


async def _invoice_detail(session: AsyncSession, invoice_id: UUID):
    invoice = (await session.execute(text("""SELECT i.*,c.customer_code,c.display_name AS customer_name,p.name AS period_name
        FROM rhv.customer_invoice i JOIN rhv.finance_customer c ON c.id=i.customer_id
        JOIN rhv.finance_period p ON p.id=i.finance_period_id WHERE i.id=:id"""),
        {"id": invoice_id})).mappings().first()
    if not invoice:
        return None
    lines = await session.execute(text("""SELECT l.*,t.code AS tax_code,t.rate_percent,p.name AS product_name
        FROM rhv.customer_invoice_line l LEFT JOIN rhv.finance_tax_rate t ON t.id=l.tax_rate_id
        LEFT JOIN rhv.product p ON p.id=l.product_id WHERE l.invoice_id=:id ORDER BY l.line_no"""),
        {"id": invoice_id})
    result = dict(invoice)
    result["lines"] = [dict(row) for row in lines.mappings()]
    result["paid_amount"] = (await session.scalar(text("""SELECT coalesce(sum(amount),0)
        FROM rhv.customer_invoice_allocation WHERE invoice_id=:id AND status='active'"""), {"id": invoice_id}))
    result["credited_amount"] = (await session.scalar(text("""SELECT coalesce(sum(total),0)
        FROM rhv.customer_credit_note WHERE invoice_id=:id AND status='posted'"""), {"id": invoice_id}))
    result["outstanding"] = result["total"] - result["paid_amount"] - result["credited_amount"]
    result["journal_entry_id"] = await session.scalar(text("""SELECT journal_entry_id FROM rhv.accounting_posting_log
        WHERE source_type='customer_invoice' AND source_id=:id AND event_key='customer_invoice.posted'"""),
        {"id": invoice_id})
    return result


@router.get("/finance/invoices", summary="Search customer invoices and balances")
async def list_invoices(user: SignedInUser, session: DbSession, q: str | None = None,
                        status: str | None = None, limit: int = Query(50, ge=1, le=200),
                        offset: int = Query(0, ge=0)):
    await _require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=200)
    rows = await session.execute(text("""SELECT i.id,i.invoice_no,i.customer_id,c.customer_code,c.display_name AS customer_name,
        i.invoice_date,i.due_date,i.status,i.subtotal,i.tax_total,i.total,i.department_id,
        i.total-coalesce(a.paid,0)-coalesce(cr.credited,0) AS outstanding
        FROM rhv.customer_invoice i JOIN rhv.finance_customer c ON c.id=i.customer_id
        LEFT JOIN (SELECT invoice_id,sum(amount) paid FROM rhv.customer_invoice_allocation WHERE status='active' GROUP BY invoice_id) a
          ON a.invoice_id=i.id
        LEFT JOIN (SELECT invoice_id,sum(total) credited FROM rhv.customer_credit_note WHERE status='posted' GROUP BY invoice_id) cr
          ON cr.invoice_id=i.id
        WHERE (CAST(:status AS text) IS NULL OR i.status=CAST(:status AS text)) AND (CAST(:q AS text) IS NULL OR i.invoice_no ILIKE '%'||CAST(:q AS text)||'%'
          OR c.customer_code ILIKE '%'||CAST(:q AS text)||'%' OR c.display_name ILIKE '%'||CAST(:q AS text)||'%')
        ORDER BY i.invoice_date DESC,i.invoice_no DESC LIMIT :limit OFFSET :offset"""), {
            "status": status, "q": q.strip() if q else None, "limit": limit, "offset": offset,
        })
    return {"items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.get("/finance/invoices/{invoice_id}", summary="View an invoice, its lines, and outstanding balance")
async def get_invoice(invoice_id: UUID, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.read")
    result = await _invoice_detail(session, invoice_id)
    if not result:
        raise HTTPException(status_code=404, detail="Customer invoice not found.")
    return result


@router.post("/finance/invoices/{invoice_id}/post", summary="Post an invoice and create its journal entry")
async def post_invoice(invoice_id: UUID, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.manage")
    invoice = (await session.execute(text("SELECT id,status FROM rhv.customer_invoice WHERE id=:id FOR UPDATE"),
                                     {"id": invoice_id})).mappings().first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Customer invoice not found.")
    if invoice["status"] != "draft":
        if invoice["status"] in {"posted", "partially_paid", "paid"}:
            journal_id = await post_customer_invoice(session, user.id, invoice_id)
            await session.commit()
            return {"invoice_id": invoice_id, "status": invoice["status"], "journal_entry_id": journal_id}
        raise HTTPException(status_code=409, detail="This invoice cannot be posted in its current status.")
    await session.execute(text("UPDATE rhv.customer_invoice SET status='posted',posted_at=now() WHERE id=:id"),
                          {"id": invoice_id})
    journal_id = await post_customer_invoice(session, user.id, invoice_id)
    await write_audit_log(session, user.id, "customer_invoice.posted", "customer_invoice", invoice_id,
                          {"journal_entry_id": str(journal_id)})
    await session.commit()
    return {"invoice_id": invoice_id, "status": "posted", "journal_entry_id": journal_id,
            "next_action": "Record or allocate payment when received"}


@router.get("/finance/credit-notes", summary="Search customer credit notes")
async def list_credit_notes(user: SignedInUser, session: DbSession, customer_id: UUID | None = None,
                            limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    await _require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=200)
    rows = await session.execute(text("""SELECT n.id,n.credit_note_no,n.customer_id,c.display_name AS customer_name,
        n.invoice_id,i.invoice_no,n.credit_date,n.reason,n.net_amount,n.tax_amount,n.total,n.status
        FROM rhv.customer_credit_note n JOIN rhv.finance_customer c ON c.id=n.customer_id
        JOIN rhv.customer_invoice i ON i.id=n.invoice_id
        WHERE (CAST(:customer AS uuid) IS NULL OR n.customer_id=CAST(:customer AS uuid))
        ORDER BY n.credit_date DESC,n.credit_note_no DESC LIMIT :limit OFFSET :offset"""),
        {"customer": customer_id, "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.post("/finance/credit-notes", status_code=201, summary="Create a customer credit note draft")
async def create_credit_note(payload: CreditNoteCreate, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.manage")
    await _period(session, payload.finance_period_id, payload.credit_date)
    invoice = (await session.execute(text("""SELECT id,customer_id,invoice_date,total,status
        FROM rhv.customer_invoice WHERE id=:id FOR UPDATE"""), {"id": payload.invoice_id})).mappings().first()
    if not invoice or invoice["customer_id"] != payload.customer_id or invoice["status"] not in {"posted", "partially_paid", "paid"}:
        raise HTTPException(status_code=422, detail="Choose a posted invoice belonging to this customer.")
    if payload.credit_date < invoice["invoice_date"]:
        raise HTTPException(status_code=422, detail="Credit note date cannot be before the original invoice.")
    try:
        row = (await session.execute(text("""INSERT INTO rhv.customer_credit_note
            (credit_note_no,customer_id,invoice_id,credit_date,finance_period_id,reason,net_amount,tax_amount,created_by)
            VALUES (:number,:customer,:invoice,:day,:period,:reason,:net,:tax,:actor)
            RETURNING id,credit_note_no,customer_id,invoice_id,credit_date,reason,net_amount,tax_amount,total,status"""), {
                "number": payload.credit_note_no.strip(), "customer": payload.customer_id,
                "invoice": payload.invoice_id, "day": payload.credit_date, "period": payload.finance_period_id,
                "reason": payload.reason.strip(), "net": _money(payload.net_amount),
                "tax": _money(payload.tax_amount), "actor": user.id,
            })).mappings().one()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That credit note number is already in use.") from exc
    await write_audit_log(session, user.id, "customer_credit_note.created", "customer_credit_note", row["id"],
                          {"invoice_id": str(payload.invoice_id), "total": str(row["total"])})
    await session.commit()
    return dict(row)


@router.post("/finance/credit-notes/{credit_id}/post", summary="Post a customer credit note")
async def post_credit_note(credit_id: UUID, user: SignedInUser, session: DbSession):
    await _require(session, user, "finance.manage")
    credit = (await session.execute(text("SELECT id,status FROM rhv.customer_credit_note WHERE id=:id FOR UPDATE"),
                                    {"id": credit_id})).mappings().first()
    if not credit:
        raise HTTPException(status_code=404, detail="Customer credit note not found.")
    if credit["status"] == "posted":
        journal_id = await post_customer_credit_note(session, user.id, credit_id)
        await session.commit()
        return {"credit_note_id": credit_id, "status": "posted", "journal_entry_id": journal_id}
    if credit["status"] != "draft":
        raise HTTPException(status_code=409, detail="Only a draft credit note can be posted.")
    await session.execute(text("UPDATE rhv.customer_credit_note SET status='posted',posted_at=now() WHERE id=:id"),
                          {"id": credit_id})
    journal_id = await post_customer_credit_note(session, user.id, credit_id)
    await write_audit_log(session, user.id, "customer_credit_note.posted", "customer_credit_note", credit_id,
                          {"journal_entry_id": str(journal_id)})
    await session.commit()
    return {"credit_note_id": credit_id, "status": "posted", "journal_entry_id": journal_id}


@router.post("/finance/receipts/{receipt_id}/invoice-allocations", status_code=201,
             summary="Apply a customer receipt to an invoice")
async def allocate_receipt(receipt_id: UUID, payload: InvoiceAllocationCreate,
                           user: SignedInUser, session: DbSession,
                           idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    await _require(session, user, "finance.manage")
    key = validate_idempotency_key(idempotency_key)
    existing = (await session.execute(text("""SELECT id,receipt_id,invoice_id,amount,status FROM rhv.customer_invoice_allocation
        WHERE idempotency_key=:key"""), {"key": key})).mappings().first()
    if existing:
        if existing["receipt_id"] != receipt_id or existing["invoice_id"] != payload.invoice_id or existing["amount"] != payload.amount:
            raise HTTPException(status_code=409, detail="This Idempotency-Key belongs to another allocation.")
        return dict(existing)
    try:
        await session.execute(text("SELECT id FROM rhv.cash_receipt WHERE id=:id FOR UPDATE"), {"id": receipt_id})
        row = (await session.execute(text("""INSERT INTO rhv.customer_invoice_allocation
            (receipt_id,invoice_id,amount,idempotency_key) VALUES (:receipt,:invoice,:amount,:key)
            RETURNING id,receipt_id,invoice_id,amount,status"""), {
                "receipt": receipt_id, "invoice": payload.invoice_id,
                "amount": _money(payload.amount), "key": key,
            })).mappings().one()
        journal_id = await post_customer_invoice_allocation(session, user.id, row["id"])
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="Receipt and invoice must match the customer and the amount must fit both remaining balances.") from exc
    invoice = (await session.execute(text("""SELECT i.total,i.status,i.customer_id FROM rhv.customer_invoice i
        WHERE i.id=:id FOR UPDATE"""), {"id": payload.invoice_id})).mappings().one()
    paid = await session.scalar(text("""SELECT coalesce(sum(amount),0) FROM rhv.customer_invoice_allocation
        WHERE invoice_id=:id AND status='active'"""), {"id": payload.invoice_id})
    credits = await session.scalar(text("""SELECT coalesce(sum(total),0) FROM rhv.customer_credit_note
        WHERE invoice_id=:id AND status='posted'"""), {"id": payload.invoice_id})
    new_status = "paid" if paid + credits >= invoice["total"] else "partially_paid"
    await session.execute(text("UPDATE rhv.customer_invoice SET status=:status WHERE id=:id"),
                          {"status": new_status, "id": payload.invoice_id})
    await write_audit_log(session, user.id, "customer_invoice.payment_allocated", "customer_invoice", payload.invoice_id,
                          {"allocation_id": str(row["id"]), "amount": str(row["amount"])})
    await session.commit()
    return dict(row) | {"journal_entry_id": journal_id, "invoice_status": new_status}


@router.get("/finance/reports/receivables/aged", summary="Show outstanding customer invoices by age")
async def aged_receivables(user: SignedInUser, session: DbSession,
                           as_of: date = Query(default_factory=date.today)):
    await _require(session, user, "finance.read")
    rows = await session.execute(text("""WITH balances AS (
        SELECT i.id,i.invoice_no,i.customer_id,c.customer_code,c.display_name AS customer_name,
            i.invoice_date,i.due_date,
            i.total
             - coalesce((SELECT sum(a.amount) FROM rhv.customer_invoice_allocation a
                WHERE a.invoice_id=i.id AND a.status='active' AND a.created_at::date<=:as_of),0)
             - coalesce((SELECT sum(n.total) FROM rhv.customer_credit_note n
                WHERE n.invoice_id=i.id AND n.status='posted' AND n.posted_at::date<=:as_of),0) AS outstanding
        FROM rhv.customer_invoice i JOIN rhv.finance_customer c ON c.id=i.customer_id
        WHERE i.status IN ('posted','partially_paid','paid') AND i.invoice_date<=:as_of)
        SELECT *,CASE WHEN due_date>=:as_of THEN 'current'
            WHEN due_date>=:as_of-30 THEN '1_30_days'
            WHEN due_date>=:as_of-60 THEN '31_60_days'
            WHEN due_date>=:as_of-90 THEN '61_90_days' ELSE 'over_90_days' END AS age_bucket
        FROM balances WHERE outstanding>0 ORDER BY due_date,customer_name"""), {"as_of": as_of})
    items = [dict(row) for row in rows.mappings()]
    totals: dict[str, Decimal] = {}
    for item in items:
        totals[item["age_bucket"]] = totals.get(item["age_bucket"], Decimal("0")) + item["outstanding"]
    return {"as_of": as_of, "totals": totals, "items": items}


@router.get("/finance/customers/{customer_id}/statement", summary="Show a customer's invoices, credits and receipts")
async def customer_statement(customer_id: UUID, user: SignedInUser, session: DbSession,
                             date_from: date | None = None, date_to: date | None = None):
    await _require(session, user, "finance.read")
    customer = (await session.execute(text("SELECT id,customer_code,display_name FROM rhv.finance_customer WHERE id=:id"),
                                      {"id": customer_id})).mappings().first()
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found.")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""WITH activity AS (
        SELECT i.invoice_date AS activity_date,'invoice'::text AS activity_type,i.invoice_no AS reference,
            i.description, i.total AS debit,0::numeric AS credit
        FROM rhv.customer_invoice i WHERE i.customer_id=:customer AND i.status IN ('posted','partially_paid','paid')
        UNION ALL
        SELECT n.credit_date,'credit_note',n.credit_note_no,n.reason,0::numeric,n.total
        FROM rhv.customer_credit_note n WHERE n.customer_id=:customer AND n.status='posted'
        UNION ALL
        SELECT r.received_at::date,'receipt',r.receipt_reference,'Payment received',0::numeric,a.amount
        FROM rhv.customer_invoice_allocation a JOIN rhv.cash_receipt r ON r.id=a.receipt_id
        WHERE a.status='active' AND r.customer_id=:customer)
        SELECT activity_date,activity_type,reference,description,debit,credit,
            sum(debit-credit) OVER (ORDER BY activity_date,reference ROWS UNBOUNDED PRECEDING) AS balance
        FROM activity WHERE (CAST(:from_date AS date) IS NULL OR activity_date>=CAST(:from_date AS date))
          AND (CAST(:to_date AS date) IS NULL OR activity_date<=CAST(:to_date AS date))
        ORDER BY activity_date,reference"""), {"customer": customer_id, "from_date": date_from, "to_date": date_to})
    return {"customer": dict(customer), "items": [dict(row) for row in rows.mappings()],
            "date_from": date_from, "date_to": date_to}


@router.get("/finance/reports/tax-summary", summary="Summarise posted tax transactions")
async def tax_summary(user: SignedInUser, session: DbSession, date_from: date, date_to: date):
    await _require(session, user, "finance.read")
    if date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""SELECT t.tax_kind,t.tax_rate_id,r.code AS tax_code,r.name AS tax_name,
        sum(t.taxable_amount) AS taxable_amount,sum(t.tax_amount) AS tax_amount
        FROM rhv.finance_tax_transaction t LEFT JOIN rhv.finance_tax_rate r ON r.id=t.tax_rate_id
        JOIN rhv.journal_entry j ON j.id=t.journal_entry_id AND j.status='posted'
        WHERE t.tax_date BETWEEN :from_date AND :to_date
        GROUP BY t.tax_kind,t.tax_rate_id,r.code,r.name ORDER BY t.tax_kind,r.code"""),
        {"from_date": date_from, "to_date": date_to})
    items = [dict(row) for row in rows.mappings()]
    output_tax = sum((row["tax_amount"] for row in items if row["tax_kind"] == "output"), Decimal("0"))
    input_tax = sum((row["tax_amount"] for row in items if row["tax_kind"] == "input"), Decimal("0"))
    return {"date_from": date_from, "date_to": date_to, "items": items,
            "output_tax": output_tax, "input_tax": input_tax, "net_tax_payable": output_tax-input_tax}
