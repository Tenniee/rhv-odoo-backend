from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Header, Query
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_has_permission
from app.core.pagination import Page
from app.core.services import create_document_number, validate_idempotency_key, write_audit_log
from app.db.session import get_db_session
from app.modules.workflows.service import has_active_workflow, start_workflow_for_trigger
from app.modules.finance.posting import (post_supplier_bill, post_supplier_payment,
    post_payment_allocation, post_revenue_entry, post_cash_receipt,
    post_revenue_receipt_allocation, post_expense_entry, reverse_auto_journal)
from app.modules.finance.schemas import (PaymentAllocationCreate, PaymentCreate, PaymentReversal,
    SupplierBillCreate, SupplierBillPatch, FinancePeriodCreate, SupplierCreditCreate,
    CreditAllocationCreate, CreditRefundCreate, RevenueCreate, CashReceiptCreate,
    RevenueReceiptAllocationCreate, ExpenseCreate, BudgetCreate, BudgetPatch)

router=APIRouter()
DbSession=Annotated[AsyncSession,Depends(get_db_session)]
SignedInUser=Annotated[CurrentUser,Depends(get_current_user)]


async def require(session:AsyncSession,user:CurrentUser,code:str):
    if not await user_has_permission(session,user.id,code):raise HTTPException(status_code=403,detail="You are not allowed to do that.")


def money(value:Decimal)->Decimal:
    return value.quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)


@router.get("/finance/overview",summary="See finance items needing attention")
async def finance_overview(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    row=(await session.execute(text("""SELECT
        (SELECT count(*) FROM rhv.supplier_bill WHERE status IN ('draft','submitted','matched')) AS bills_for_review,
        (SELECT count(*) FROM rhv.supplier_bill WHERE status='approved') AS bills_ready_for_payment,
        (SELECT count(*) FROM rhv.customer_invoice WHERE status='draft') AS draft_invoices,
        (SELECT count(*) FROM rhv.revenue_entry WHERE status='draft') AS draft_revenue_entries,
        (SELECT count(*) FROM rhv.expense_entry WHERE status IN ('draft','submitted')) AS expense_entries_for_review,
        (SELECT count(*) FROM rhv.journal_entry WHERE status='draft') AS draft_journal_entries,
        (SELECT count(*) FROM rhv.finance_period p
         WHERE p.status='open' AND p.ends_on < (now() AT TIME ZONE 'Africa/Lagos')::date) AS periods_past_end_date,
        (SELECT count(*) FROM rhv.finance_period p
         WHERE p.status='open' AND p.ends_on < (now() AT TIME ZONE 'Africa/Lagos')::date
           AND NOT EXISTS (SELECT 1 FROM rhv.supplier_bill WHERE finance_period_id=p.id AND status IN ('draft','submitted','matched'))
           AND NOT EXISTS (SELECT 1 FROM rhv.expense_entry WHERE finance_period_id=p.id AND status IN ('draft','submitted'))
           AND NOT EXISTS (SELECT 1 FROM rhv.revenue_entry WHERE finance_period_id=p.id AND status='draft')
           AND NOT EXISTS (SELECT 1 FROM rhv.journal_entry WHERE finance_period_id=p.id AND status='draft')) AS periods_ready_to_close,
        (SELECT coalesce(sum(b.total-coalesce(a.allocated,0)-coalesce(c.credited,0)),0)
         FROM rhv.supplier_bill b LEFT JOIN (SELECT bill_id,sum(amount) allocated FROM rhv.payment_allocation WHERE status='active' GROUP BY bill_id) a ON a.bill_id=b.id
         LEFT JOIN (SELECT bill_id,sum(amount) credited FROM rhv.supplier_credit_allocation WHERE status='active' GROUP BY bill_id) c ON c.bill_id=b.id
         WHERE b.status='approved') AS outstanding_payables"""))).mappings().one()
    return dict(row)


@router.get("/finance/periods",summary="List finance periods")
async def list_finance_periods(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("SELECT id,name,starts_on,ends_on,status FROM rhv.finance_period ORDER BY starts_on DESC"))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.post("/finance/periods",status_code=201,summary="Create a finance period")
async def create_finance_period(payload:FinancePeriodCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('rhv.finance_period_ranges'))"))
    overlap=await session.execute(text("SELECT 1 FROM rhv.finance_period WHERE starts_on<=:end AND ends_on>=:start LIMIT 1"),
        {"start":payload.starts_on,"end":payload.ends_on})
    if overlap.first():raise HTTPException(status_code=409,detail="This date range overlaps an existing finance period.")
    row=(await session.execute(text("""INSERT INTO rhv.finance_period(name,starts_on,ends_on)
        VALUES (:name,:start,:end) RETURNING id,name,starts_on,ends_on,status"""),
        {"name":payload.name.strip(),"start":payload.starts_on,"end":payload.ends_on})).mappings().one()
    await write_audit_log(session,user.id,"finance_period.created","finance_period",row["id"],{})
    await session.commit();return dict(row)


@router.post("/finance/periods/{period_id}/close",summary="Close a finance period")
async def close_finance_period(period_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    period=(await session.execute(text("SELECT id,name,status FROM rhv.finance_period WHERE id=:id FOR UPDATE"),{"id":period_id})).mappings().first()
    if not period:raise HTTPException(status_code=404,detail="Finance period was not found.")
    if period["status"]=="closed":return {"period_id":period_id,"status":"closed"}
    drafts=await session.execute(text("SELECT count(*) FROM rhv.supplier_bill WHERE finance_period_id=:id AND status IN ('draft','submitted','matched')"),{"id":period_id})
    if drafts.scalar_one():raise HTTPException(status_code=409,detail="Resolve bills still being prepared or reviewed before closing this period.")
    pending=await session.execute(text("""SELECT
        (SELECT count(*) FROM rhv.expense_entry WHERE finance_period_id=:id AND status IN ('draft','submitted'))+
        (SELECT count(*) FROM rhv.revenue_entry WHERE finance_period_id=:id AND status='draft')"""),{"id":period_id})
    if pending.scalar_one():raise HTTPException(status_code=409,detail="Submit or resolve draft income and expense entries before closing this period.")
    journals=await session.execute(text("SELECT count(*) FROM rhv.journal_entry WHERE finance_period_id=:id AND status='draft'"),{"id":period_id})
    if journals.scalar_one():raise HTTPException(status_code=409,detail="Post or resolve draft journal entries before closing this period.")
    await session.execute(text("UPDATE rhv.finance_period SET status='closed' WHERE id=:id"),{"id":period_id})
    await write_audit_log(session,user.id,"finance_period.closed","finance_period",period_id,{})
    await session.commit();return {"period_id":period_id,"status":"closed"}


@router.get("/finance/reports/payables",summary="Report approved unpaid supplier bills")
async def report_payables(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("""SELECT b.id,b.bill_no,b.supplier_reference,s.name supplier_name,b.due_date,b.total,
        b.total-coalesce(p.paid,0)-coalesce(c.credited,0) outstanding
        FROM rhv.supplier_bill b JOIN rhv.supplier s ON s.id=b.supplier_id
        LEFT JOIN (SELECT bill_id,sum(amount) paid FROM rhv.payment_allocation WHERE status='active' GROUP BY bill_id) p ON p.bill_id=b.id
        LEFT JOIN (SELECT bill_id,sum(amount) credited FROM rhv.supplier_credit_allocation WHERE status='active' GROUP BY bill_id) c ON c.bill_id=b.id
        WHERE b.status='approved' AND b.total-coalesce(p.paid,0)-coalesce(c.credited,0)>0 ORDER BY b.due_date NULLS LAST,b.bill_date"""))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/finance/reports/expenditure",summary="Summarise recorded expenditure")
async def report_expenditure(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("""SELECT date_trunc('month',incurred_on)::date AS month,department_id,sum(amount) total
        FROM rhv.expense_entry WHERE status='approved' GROUP BY 1,2 ORDER BY 1 DESC,2"""))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/finance/reports/revenue",summary="Summarise recorded revenue")
async def report_revenue(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("SELECT date_trunc('month',recognized_on)::date AS month,department_id,sum(amount) total FROM rhv.revenue_entry WHERE status='posted' GROUP BY 1,2 ORDER BY 1 DESC,2"))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/finance/reports/budget-usage",summary="Compare budgets with recorded expenses")
async def report_budget_usage(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("""SELECT b.id budget_id,b.name budget_name,b.department_id,fp.name period_name,
        coalesce(lines.budget_amount,0) budget_amount,coalesce(spend.spent,0) spent
        FROM rhv.budget b JOIN rhv.finance_period fp ON fp.id=b.finance_period_id
        LEFT JOIN LATERAL (SELECT sum(bl.revised_amount) budget_amount FROM rhv.budget_line bl WHERE bl.budget_id=b.id) lines ON true
        LEFT JOIN LATERAL (SELECT sum(e.amount) spent FROM rhv.expense_entry e
            WHERE e.department_id=b.department_id AND e.finance_period_id=b.finance_period_id AND e.status='approved') spend ON true
        ORDER BY fp.starts_on DESC,b.name"""))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/finance/reports/inventory-valuation",summary="Show inventory valuation by product and location")
async def report_inventory_valuation(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("""SELECT b.product_id,p.name AS product_name,b.location_id,l.name AS location_name,
        b.on_hand,b.average_unit_cost,b.valued_quantity,b.average_unit_cost*b.valued_quantity AS inventory_value
        FROM rhv.inventory_balance b JOIN rhv.product p ON p.id=b.product_id JOIN rhv.storage_location l ON l.id=b.location_id
        WHERE b.on_hand>0 ORDER BY p.name,l.name"""))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.get("/finance/reports/payment-history",summary="Review recorded supplier payments")
async def report_payment_history(user:SignedInUser,session:DbSession,limit:int=Query(100,ge=1,le=500),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate(maximum=500)
    rows=await session.execute(text("""SELECT p.id,p.payment_reference,s.name supplier_name,p.amount,p.currency,p.paid_at,p.status,
        coalesce(sum(a.amount) FILTER(WHERE a.status='active'),0) allocated
        FROM rhv.supplier_payment p JOIN rhv.supplier s ON s.id=p.supplier_id LEFT JOIN rhv.payment_allocation a ON a.payment_id=p.id
        GROUP BY p.id,s.name ORDER BY p.paid_at DESC,p.id DESC LIMIT :limit OFFSET :offset"""),{"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in rows.mappings()],"limit":limit,"offset":offset}


@router.get("/finance/bills",summary="Search supplier bills")
async def list_bills(user:SignedInUser,session:DbSession,q:str|None=None,status:str|None=None,
    limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate()
    result=await session.execute(text("""SELECT b.id,b.supplier_id,s.name AS supplier_name,b.bill_no,b.supplier_reference,b.bill_date,b.due_date,b.status,b.total,
        b.total-coalesce((SELECT sum(a.amount) FROM rhv.payment_allocation a WHERE a.bill_id=b.id AND a.status='active'),0)
          -coalesce((SELECT sum(ca.amount) FROM rhv.supplier_credit_allocation ca WHERE ca.bill_id=b.id AND ca.status='active'),0) AS outstanding
        FROM rhv.supplier_bill b JOIN rhv.supplier s ON s.id=b.supplier_id
        WHERE (CAST(:status AS text) IS NULL OR b.status=CAST(:status AS text))
          AND (CAST(:q AS text) IS NULL OR b.bill_no ILIKE '%'||CAST(:q AS text)||'%' OR b.supplier_reference ILIKE '%'||CAST(:q AS text)||'%' OR s.name ILIKE '%'||CAST(:q AS text)||'%')
        ORDER BY b.bill_date DESC,b.id DESC LIMIT :limit OFFSET :offset"""),{"status":status,"q":q.strip() if q else None,"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in result.mappings()],"limit":limit,"offset":offset}


@router.post("/finance/bills",status_code=201,summary="Record a supplier bill")
async def create_bill(payload:SupplierBillCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    subtotal=tax_total=total=Decimal("0.00")
    computed=[]
    for line in payload.lines:
        line_subtotal=money(line.quantity*line.unit_price)
        line_total=money(line_subtotal+line.tax_amount)
        subtotal+=line_subtotal;tax_total+=line.tax_amount;total+=line_total
        supplier_ids=[]
        order_product=None
        if line.purchase_order_line_id:
            order=(await session.execute(text("""SELECT pol.product_id,po.supplier_id,po.id AS order_id FROM rhv.purchase_order_line pol
                JOIN rhv.purchase_order po ON po.id=pol.purchase_order_id WHERE pol.id=:id"""),{"id":line.purchase_order_line_id})).mappings().first()
            if not order:raise HTTPException(status_code=422,detail="A purchase-order line was not found.")
            supplier_ids.append(order["supplier_id"]);order_product=order["product_id"]
        if line.goods_receipt_line_id:
            receipt=(await session.execute(text("""SELECT gr.purchase_order_id,po.supplier_id,grl.product_id,grl.accepted_qty,grl.purchase_order_line_id
                FROM rhv.goods_receipt_line grl JOIN rhv.goods_receipt gr ON gr.id=grl.goods_receipt_id
                JOIN rhv.purchase_order po ON po.id=gr.purchase_order_id WHERE grl.id=:id AND gr.status='confirmed'"""),{"id":line.goods_receipt_line_id})).mappings().first()
            if not receipt:raise HTTPException(status_code=422,detail="A confirmed goods receipt line was not found.")
            supplier_ids.append(receipt["supplier_id"])
            if order_product is not None and order_product!=receipt["product_id"]:
                raise HTTPException(status_code=422,detail="The bill's purchase-order and goods-receipt items do not match.")
            if line.purchase_order_line_id is not None and line.purchase_order_line_id!=receipt["purchase_order_line_id"]:
                raise HTTPException(status_code=422,detail="The goods receipt must match the selected purchase-order line.")
            order_product=receipt["product_id"]
            if line.quantity>receipt["accepted_qty"]:raise HTTPException(status_code=422,detail="The bill quantity cannot exceed the accepted receipt quantity.")
        if any(supplier_id!=payload.supplier_id for supplier_id in supplier_ids):
            raise HTTPException(status_code=422,detail="The order or receipt must belong to the bill's supplier.")
        if order_product is not None and line.product_id is not None and line.product_id!=order_product:
            raise HTTPException(status_code=422,detail="The bill item does not match its order or receipt item.")
        computed.append((line,line_subtotal,line_total))
    result=await session.execute(text("""INSERT INTO rhv.supplier_bill(supplier_id,bill_no,supplier_reference,bill_date,due_date,subtotal,tax_total,total,finance_period_id)
        VALUES (:supplier,:bill_no,:reference,:bill_date,:due_date,:subtotal,:tax,:total,:period)
        RETURNING id,supplier_id,bill_no,supplier_reference,bill_date,due_date,status,subtotal,tax_total,total"""),
        {"supplier":payload.supplier_id,"bill_no":payload.bill_no.strip(),"reference":payload.supplier_reference.strip(),
         "bill_date":payload.bill_date,"due_date":payload.due_date,"subtotal":subtotal,"tax":tax_total,"total":total,"period":payload.finance_period_id})
    bill=dict(result.mappings().one())
    for line,line_subtotal,line_total in computed:
        await session.execute(text("""INSERT INTO rhv.supplier_bill_line(bill_id,purchase_order_line_id,goods_receipt_line_id,product_id,description,quantity,unit_price,tax_amount,line_total)
            VALUES (:bill,:order_line,:receipt_line,:product,:description,:quantity,:price,:tax,:total)"""),
            {"bill":bill["id"],"order_line":line.purchase_order_line_id,"receipt_line":line.goods_receipt_line_id,"product":line.product_id,
             "description":line.description.strip(),"quantity":line.quantity,"price":line.unit_price,"tax":line.tax_amount,"total":line_total})
    await write_audit_log(session,user.id,"supplier_bill.recorded","supplier_bill",bill["id"],{"line_count":len(computed),"total":total})
    await session.commit();return bill


@router.get("/finance/bills/{bill_id}",summary="View bill totals, matching and payment status")
async def get_bill(bill_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    bill=await session.execute(text("""SELECT b.*,s.name AS supplier_name,
        b.total-coalesce((SELECT sum(a.amount) FROM rhv.payment_allocation a WHERE a.bill_id=b.id AND a.status='active'),0)
          -coalesce((SELECT sum(ca.amount) FROM rhv.supplier_credit_allocation ca WHERE ca.bill_id=b.id AND ca.status='active'),0) AS outstanding
        FROM rhv.supplier_bill b JOIN rhv.supplier s ON s.id=b.supplier_id WHERE b.id=:id"""),{"id":bill_id})
    row=bill.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Supplier bill was not found.")
    lines=await session.execute(text("SELECT * FROM rhv.supplier_bill_line WHERE bill_id=:id ORDER BY id"),{"id":bill_id})
    return {"bill":dict(row),"lines":[dict(r) for r in lines.mappings()]}


@router.patch("/finance/bills/{bill_id}",summary="Correct a draft bill with an audit reason")
async def patch_bill(bill_id:UUID,payload:SupplierBillPatch,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    bill=(await session.execute(text("SELECT id,status,bill_date,due_date FROM rhv.supplier_bill WHERE id=:id FOR UPDATE"),{"id":bill_id})).mappings().first()
    if not bill:raise HTTPException(status_code=404,detail="Supplier bill was not found.")
    if bill["status"]!="draft":raise HTTPException(status_code=409,detail="Only draft bills can be edited. Submit a correction for a reviewed bill.")
    changes=payload.model_dump(exclude_unset=True,exclude={"reason"})
    if not changes:raise HTTPException(status_code=422,detail="Choose a bill date or due date to update.")
    if not payload.reason.strip():raise HTTPException(status_code=422,detail="Add a reason for this bill correction.")
    assignments=",".join(f"{key}=:{key}" for key in changes);changes["id"]=bill_id
    updated=(await session.execute(text(f"UPDATE rhv.supplier_bill SET {assignments} WHERE id=:id RETURNING bill_date,due_date"),changes)).mappings().one()
    await write_audit_log(session,user.id,"supplier_bill.corrected","supplier_bill",bill_id,{"before":dict(bill),"after":dict(updated),"reason":payload.reason.strip()})
    await session.commit();return {"bill_id":bill_id,"message":"Draft bill updated with an audit record."}


@router.post("/finance/bills/{bill_id}/submit",summary="Submit a supplier bill for review")
async def submit_bill(bill_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    existing=(await session.execute(text("SELECT id,status,total FROM rhv.supplier_bill WHERE id=:id FOR UPDATE"),{"id":bill_id})).mappings().first()
    if not existing:raise HTTPException(status_code=404,detail="Supplier bill was not found.")
    if existing["status"]=="submitted":return {"bill_id":bill_id,"status":"submitted","next_action":"Waiting for Finance review"}
    if existing["status"]!="draft":raise HTTPException(status_code=409,detail="Only a draft bill can be submitted.")
    result=await session.execute(text("UPDATE rhv.supplier_bill SET status='submitted' WHERE id=:id RETURNING id,total"),{"id":bill_id})
    row=result.mappings().one()
    await write_audit_log(session,user.id,"supplier_bill.submitted","supplier_bill",bill_id,{"total":row["total"]})
    await session.commit();return {"bill_id":bill_id,"status":"submitted","next_action":"Waiting for Finance review"}


@router.post("/finance/bills/{bill_id}/approve",summary="Approve a supplier bill")
async def approve_bill(bill_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    existing=(await session.execute(text("SELECT id,status,total FROM rhv.supplier_bill WHERE id=:id FOR UPDATE"),{"id":bill_id})).mappings().first()
    if not existing:raise HTTPException(status_code=404,detail="Supplier bill was not found.")
    if existing["status"]=="approved":return {"bill_id":bill_id,"status":"approved","next_action":"Ready for payment recording"}
    if await has_active_workflow(session,"supplier_bill",bill_id):
        raise HTTPException(status_code=409,detail="This bill is waiting for its configured workflow approval.")
    result=await session.execute(text("UPDATE rhv.supplier_bill SET status='approved' WHERE id=:id AND status IN ('submitted','matched') RETURNING id,total"),{"id":bill_id})
    row=result.mappings().first()
    if not row:raise HTTPException(status_code=409,detail="Submit or match the bill before approving it.")
    await post_supplier_bill(session,user.id,bill_id)
    await write_audit_log(session,user.id,"supplier_bill.approved","supplier_bill",bill_id,{"total":row["total"]})
    await session.commit();return {"bill_id":bill_id,"status":"approved","next_action":"Ready for payment recording"}


@router.post("/finance/bills/{bill_id}/match",summary="Match bill lines to confirmed goods receipts")
async def match_bill(bill_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    bill=(await session.execute(text("SELECT id,status FROM rhv.supplier_bill WHERE id=:id FOR UPDATE"),{"id":bill_id})).mappings().first()
    if not bill:raise HTTPException(status_code=404,detail="Supplier bill was not found.")
    if bill["status"]=="matched":return {"bill_id":bill_id,"status":"matched"}
    if bill["status"]!="submitted":raise HTTPException(status_code=409,detail="Submit the bill before matching it.")
    lines=(await session.execute(text("SELECT id,purchase_order_line_id,goods_receipt_line_id,product_id,quantity,line_total FROM rhv.supplier_bill_line WHERE bill_id=:id ORDER BY id FOR UPDATE"),{"id":bill_id})).mappings().all()
    if not lines:raise HTTPException(status_code=422,detail="Add bill lines before matching the bill.")
    for line in lines:
        receipt_line_id=line["goods_receipt_line_id"]
        if receipt_line_id is None and line["purchase_order_line_id"] is not None:
            receipt_line_id=await session.scalar(text("""SELECT grl.id FROM rhv.goods_receipt_line grl JOIN rhv.goods_receipt gr ON gr.id=grl.goods_receipt_id
                WHERE gr.purchase_order_id=(SELECT purchase_order_id FROM rhv.purchase_order_line WHERE id=:po_line)
                  AND grl.purchase_order_line_id=:po_line AND gr.status='confirmed' AND grl.accepted_qty>=:qty
                ORDER BY gr.received_at LIMIT 1"""),{"po_line":line["purchase_order_line_id"],"qty":line["quantity"]})
        if receipt_line_id is None:raise HTTPException(status_code=409,detail="Every bill line needs a confirmed goods receipt. Use an authorised exception for unmatched lines.")
        receipt=(await session.execute(text("""SELECT grl.id,grl.accepted_qty,grl.product_id,grl.purchase_order_line_id FROM rhv.goods_receipt_line grl
            JOIN rhv.goods_receipt gr ON gr.id=grl.goods_receipt_id WHERE grl.id=:id AND gr.status='confirmed' FOR UPDATE OF grl"""),{"id":receipt_line_id})).mappings().first()
        if not receipt:raise HTTPException(status_code=409,detail="A bill line refers to a receipt that is not confirmed.")
        if line["purchase_order_line_id"] and receipt["purchase_order_line_id"]!=line["purchase_order_line_id"]:
            raise HTTPException(status_code=422,detail="The confirmed receipt does not match the bill's purchase order line.")
        if line["product_id"] and receipt["product_id"]!=line["product_id"]:
            raise HTTPException(status_code=422,detail="The confirmed receipt product does not match the bill line.")
        used=await session.scalar(text("SELECT coalesce(sum(matched_qty),0) FROM rhv.bill_receipt_match WHERE receipt_line_id=:id"),{"id":receipt_line_id})
        if used+line["quantity"]>receipt["accepted_qty"]:
            raise HTTPException(status_code=409,detail="The bill quantity exceeds accepted goods remaining on the receipt.")
        await session.execute(text("INSERT INTO rhv.bill_receipt_match(bill_line_id,receipt_line_id,matched_qty,matched_value) VALUES (:line,:receipt,:quantity,:value)"),
            {"line":line["id"],"receipt":receipt_line_id,"quantity":line["quantity"],"value":line["line_total"]})
    await session.execute(text("UPDATE rhv.supplier_bill SET status='matched' WHERE id=:id"),{"id":bill_id})
    await write_audit_log(session,user.id,"supplier_bill.matched","supplier_bill",bill_id,{"line_count":len(lines)})
    workflow_id=await start_workflow_for_trigger(session,"supplier_bill.matched","supplier_bill",bill_id)
    await session.commit();return {"bill_id":bill_id,"status":"matched","workflow_instance_id":workflow_id,
        "next_action":"Waiting for approval" if workflow_id else "Ready for Finance approval"}


@router.post("/finance/bills/{bill_id}/approve-exception",summary="Approve a supplier bill with a recorded exception")
async def approve_bill_exception(bill_id:UUID,payload:PaymentReversal,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    bill=(await session.execute(text("SELECT id,status,total FROM rhv.supplier_bill WHERE id=:id FOR UPDATE"),{"id":bill_id})).mappings().first()
    if not bill:raise HTTPException(status_code=404,detail="Supplier bill was not found.")
    if bill["status"]=="approved":return {"bill_id":bill_id,"status":"approved"}
    if await has_active_workflow(session,"supplier_bill",bill_id):
        raise HTTPException(status_code=409,detail="This bill is waiting for its configured workflow approval.")
    if bill["status"] not in {"submitted","matched"}:raise HTTPException(status_code=409,detail="Submit the bill before approving an exception.")
    await session.execute(text("""INSERT INTO rhv.approval_exception(entity_type,entity_id,exception_type,reason,approved_by)
        VALUES ('supplier_bill',:id,'bill_matching',:reason,:actor)"""),{"id":bill_id,"reason":payload.reason.strip(),"actor":user.id})
    await session.execute(text("UPDATE rhv.supplier_bill SET status='approved' WHERE id=:id"),{"id":bill_id})
    await post_supplier_bill(session,user.id,bill_id)
    await write_audit_log(session,user.id,"supplier_bill.exception_approved","supplier_bill",bill_id,{"reason":payload.reason.strip(),"total":bill["total"]})
    await session.commit();return {"bill_id":bill_id,"status":"approved","exception_recorded":True,"next_action":"Ready for payment recording"}


@router.get("/finance/payments",summary="Search recorded supplier payments")
async def list_payments(user:SignedInUser,session:DbSession,q:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate()
    result=await session.execute(text("""SELECT p.id,p.payment_reference,p.supplier_id,s.name AS supplier_name,p.amount,p.currency,p.paid_at,p.status
        FROM rhv.supplier_payment p JOIN rhv.supplier s ON s.id=p.supplier_id
        WHERE (CAST(:q AS text) IS NULL OR p.payment_reference ILIKE '%'||CAST(:q AS text)||'%' OR s.name ILIKE '%'||CAST(:q AS text)||'%')
        ORDER BY p.paid_at DESC,p.id DESC LIMIT :limit OFFSET :offset"""),{"q":q.strip() if q else None,"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in result.mappings()],"limit":limit,"offset":offset}


@router.post("/finance/payments",status_code=201,summary="Record a payment already made")
async def record_payment(payload:PaymentCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    existing=await session.execute(text("""SELECT id,supplier_id,payment_reference,amount,currency,paid_at,status
        FROM rhv.supplier_payment WHERE payment_reference=:reference"""),{"reference":payload.payment_reference.strip()})
    row=existing.mappings().first()
    if row:
        if row["supplier_id"]!=payload.supplier_id or row["amount"]!=payload.amount or row["paid_at"]!=payload.paid_at:
            raise HTTPException(status_code=409,detail="That payment reference already belongs to a different payment.")
        await post_supplier_payment(session,user.id,row["id"])
        await session.commit()
        return dict(row)
    try:
        result=await session.execute(text("""INSERT INTO rhv.supplier_payment(supplier_id,payment_reference,amount,paid_at,recorded_by)
            VALUES (:supplier,:reference,:amount,:paid_at,:actor) RETURNING id,supplier_id,payment_reference,amount,currency,paid_at,status"""),
            {"supplier":payload.supplier_id,"reference":payload.payment_reference.strip(),"amount":payload.amount,"paid_at":payload.paid_at,"actor":user.id})
        payment=dict(result.mappings().one())
        await post_supplier_payment(session,user.id,payment["id"])
        await write_audit_log(session,user.id,"supplier_payment.recorded","supplier_payment",payment["id"],{"payment_reference":payment["payment_reference"]})
        await session.commit();return payment
    except DBAPIError as exc:
        raise HTTPException(status_code=409,detail="This payment could not be recorded. Check the supplier and reference.") from exc


@router.get("/finance/payments/{payment_id}",summary="View payment and allocations")
async def get_payment(payment_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    payment=await session.execute(text("""SELECT p.*,s.name AS supplier_name FROM rhv.supplier_payment p JOIN rhv.supplier s ON s.id=p.supplier_id WHERE p.id=:id"""),{"id":payment_id})
    row=payment.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Payment was not found.")
    allocations=await session.execute(text("""SELECT a.id,a.bill_id,b.supplier_reference,a.amount,a.status,a.idempotency_key
        FROM rhv.payment_allocation a JOIN rhv.supplier_bill b ON b.id=a.bill_id WHERE a.payment_id=:id ORDER BY a.id"""),{"id":payment_id})
    return {"payment":dict(row),"allocations":[dict(r) for r in allocations.mappings()]}


@router.post("/finance/payments/{payment_id}/allocations",status_code=201,summary="Allocate a payment to a bill")
async def allocate_payment(payment_id:UUID,payload:PaymentAllocationCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    await require(session,user,"finance.manage")
    key=validate_idempotency_key(idempotency_key)
    old=await session.execute(text("SELECT id,payment_id,bill_id,amount,status FROM rhv.payment_allocation WHERE idempotency_key=:key"),{"key":key})
    existing=old.mappings().first()
    if existing:
        if existing["payment_id"]!=payment_id or existing["bill_id"]!=payload.bill_id or existing["amount"]!=payload.amount:
            raise HTTPException(status_code=409,detail="This Idempotency-Key was used for a different allocation.")
        return dict(existing)
    try:
        # The database trigger locks both parents and enforces supplier and balance limits.
        await session.execute(text("SELECT id FROM rhv.supplier_payment WHERE id=:id FOR UPDATE"),{"id":payment_id})
        result=await session.execute(text("""INSERT INTO rhv.payment_allocation(payment_id,bill_id,amount,idempotency_key)
            VALUES (:payment,:bill,:amount,:key) RETURNING id,payment_id,bill_id,amount,status"""),
            {"payment":payment_id,"bill":payload.bill_id,"amount":payload.amount,"key":key})
        allocation=dict(result.mappings().one())
        await post_payment_allocation(session,user.id,allocation["id"])
        await write_audit_log(session,user.id,"payment_allocation.created","supplier_payment",payment_id,{"allocation_id":allocation["id"],"bill_id":payload.bill_id,"amount":payload.amount})
        await session.commit();return allocation
    except DBAPIError as exc:
        message=str(getattr(exc,"orig",exc)).lower()
        if "supplier" in message:detail="The payment and bill must belong to the same supplier."
        elif "over-allocation" in message or "exceed" in message:detail="This allocation exceeds the payment or bill balance."
        elif "ineligible" in message:detail="This payment or bill is not ready for allocation."
        else:detail="The allocation could not be completed. Check the payment and bill."
        raise HTTPException(status_code=409,detail=detail) from exc


@router.post("/finance/payments/{payment_id}/allocations/{allocation_id}/reverse",summary="Reverse an allocation with a reason")
async def reverse_payment_allocation(payment_id:UUID,allocation_id:UUID,payload:PaymentReversal,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    result=await session.execute(text("""UPDATE rhv.payment_allocation SET status='reversed'
        WHERE id=:allocation AND payment_id=:payment AND status='active' RETURNING id,bill_id,amount"""),{"allocation":allocation_id,"payment":payment_id})
    row=result.mappings().first()
    if not row:raise HTTPException(status_code=404,detail="An active allocation was not found.")
    await reverse_auto_journal(session,user.id,"payment_allocation",allocation_id,
        "payment_allocation.created",payload.reason.strip())
    await write_audit_log(session,user.id,"payment_allocation.reversed","supplier_payment",payment_id,{"allocation_id":allocation_id,"reason":payload.reason.strip()})
    await session.commit();return {"allocation_id":allocation_id,"status":"reversed","message":"Allocation reversed. The payment and bill history was kept."}


@router.post("/finance/payments/{payment_id}/reverse",summary="Record an authorised payment reversal")
async def reverse_payment(payment_id:UUID,payload:PaymentReversal,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    await session.execute(text("SELECT id FROM rhv.supplier_payment WHERE id=:id FOR UPDATE"),{"id":payment_id})
    active=await session.execute(text("SELECT coalesce(sum(amount),0) FROM rhv.payment_allocation WHERE payment_id=:id AND status='active'"),{"id":payment_id})
    if active.scalar_one()!=0:raise HTTPException(status_code=409,detail="Reverse active bill allocations before reversing this payment.")
    result=await session.execute(text("UPDATE rhv.supplier_payment SET status='reversed' WHERE id=:id AND status='recorded' RETURNING id"),{"id":payment_id})
    if not result.first():raise HTTPException(status_code=409,detail="Only a recorded payment can be reversed.")
    await reverse_auto_journal(session,user.id,"supplier_payment",payment_id,
        "supplier_payment.recorded",payload.reason.strip())
    await write_audit_log(session,user.id,"supplier_payment.reversed","supplier_payment",payment_id,{"reason":payload.reason.strip()})
    await session.commit();return {"payment_id":payment_id,"status":"reversed"}


@router.get("/finance/credits",summary="Search supplier credits")
async def list_supplier_credits(user:SignedInUser,session:DbSession,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate()
    rows=await session.execute(text("""SELECT c.id,c.supplier_id,s.name supplier_name,c.credit_reference,c.original_amount,
        c.refunded_amount,c.status,coalesce(a.allocated,0) allocated
        FROM rhv.supplier_credit_note c JOIN rhv.supplier s ON s.id=c.supplier_id
        LEFT JOIN (SELECT credit_id,sum(amount) allocated FROM rhv.supplier_credit_allocation WHERE status='active' GROUP BY credit_id) a ON a.credit_id=c.id
        ORDER BY c.id DESC LIMIT :limit OFFSET :offset"""),{"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in rows.mappings()],"limit":limit,"offset":offset}


@router.post("/finance/credits",status_code=201,summary="Record a supplier credit note")
async def create_supplier_credit(payload:SupplierCreditCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    row=(await session.execute(text("""INSERT INTO rhv.supplier_credit_note(supplier_id,credit_reference,original_amount)
        VALUES (:supplier,:reference,:amount) RETURNING id,supplier_id,credit_reference,original_amount,refunded_amount,status"""),
        {"supplier":payload.supplier_id,"reference":payload.credit_reference.strip(),"amount":payload.original_amount})).mappings().one()
    await write_audit_log(session,user.id,"supplier_credit.created","supplier_credit_note",row["id"],{"amount":payload.original_amount})
    await session.commit();return dict(row)


@router.get("/finance/credits/{credit_id}",summary="View a supplier credit and allocations")
async def get_supplier_credit(credit_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    credit=(await session.execute(text("SELECT c.*,s.name supplier_name FROM rhv.supplier_credit_note c JOIN rhv.supplier s ON s.id=c.supplier_id WHERE c.id=:id"),{"id":credit_id})).mappings().first()
    if not credit:raise HTTPException(status_code=404,detail="Supplier credit was not found.")
    allocations=await session.execute(text("SELECT a.id,a.bill_id,b.supplier_reference,a.amount,a.status FROM rhv.supplier_credit_allocation a JOIN rhv.supplier_bill b ON b.id=a.bill_id WHERE a.credit_id=:id ORDER BY a.id"),{"id":credit_id})
    refunds=await session.execute(text("SELECT id,external_reference,amount,refunded_at,reason FROM rhv.supplier_credit_refund WHERE credit_id=:id ORDER BY refunded_at"),{"id":credit_id})
    return {"credit":dict(credit),"allocations":[dict(r) for r in allocations.mappings()],"refunds":[dict(r) for r in refunds.mappings()]}


@router.post("/finance/credits/{credit_id}/allocations",status_code=201,summary="Apply credit to an unpaid bill")
async def allocate_supplier_credit(credit_id:UUID,payload:CreditAllocationCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    await require(session,user,"finance.manage")
    key=validate_idempotency_key(idempotency_key)
    previous=(await session.execute(text("SELECT id,credit_id,bill_id,amount,status FROM rhv.supplier_credit_allocation WHERE idempotency_key=:key"),{"key":key})).mappings().first()
    if previous:
        if previous["credit_id"]!=credit_id or previous["bill_id"]!=payload.bill_id or previous["amount"]!=payload.amount:
            raise HTTPException(status_code=409,detail="This Idempotency-Key was used for a different credit allocation.")
        return dict(previous)
    try:
        await session.execute(text("SELECT id FROM rhv.supplier_credit_note WHERE id=:id FOR UPDATE"),{"id":credit_id})
        row=(await session.execute(text("""INSERT INTO rhv.supplier_credit_allocation(credit_id,bill_id,amount,idempotency_key)
            VALUES (:credit,:bill,:amount,:key) RETURNING id,credit_id,bill_id,amount,status"""),
            {"credit":credit_id,"bill":payload.bill_id,"amount":payload.amount,"key":key})).mappings().one()
    except DBAPIError as exc:
        raise HTTPException(status_code=409,detail="The credit must belong to the bill's supplier and cannot exceed the remaining bill or credit balance.") from exc
    await write_audit_log(session,user.id,"supplier_credit.allocated","supplier_credit_note",credit_id,{"allocation_id":row["id"],"bill_id":payload.bill_id,"amount":payload.amount})
    await session.commit();return dict(row)


@router.post("/finance/credits/{credit_id}/refunds",status_code=201,summary="Record a supplier credit refund")
async def refund_supplier_credit(credit_id:UUID,payload:CreditRefundCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    try:
        result=await session.execute(text("SELECT rhv.record_supplier_credit_refund(:credit,:reference,:amount,:reason,:actor)"),
            {"credit":credit_id,"reference":payload.external_reference.strip(),"amount":payload.amount,"reason":payload.reason.strip(),"actor":user.id})
        refund_id=result.scalar_one()
    except DBAPIError as exc:
        raise HTTPException(status_code=409,detail="The refund exceeds the unused credit balance or its reference is already recorded.") from exc
    await write_audit_log(session,user.id,"supplier_credit.refunded","supplier_credit_note",credit_id,{"refund_id":refund_id,"amount":payload.amount})
    await session.commit()
    return {"refund_id":refund_id,"credit_id":credit_id,"status":"recorded"}


@router.get("/finance/revenue",summary="Search revenue records")
async def list_revenue(user:SignedInUser,session:DbSession,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate()
    rows=await session.execute(text("SELECT id,reference,description,department_id,amount,category,recognized_on,status,finance_period_id,revenue_source,service_key,revenue_account_id,analytic_account_id FROM rhv.revenue_entry ORDER BY recognized_on DESC,id DESC LIMIT :limit OFFSET :offset"),{"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in rows.mappings()],"limit":limit,"offset":offset}


@router.post("/finance/revenue",status_code=201,summary="Record a revenue entry")
async def create_revenue(payload:RevenueCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    mapped=None
    if payload.department_id:
        mapped=(await session.execute(text("""SELECT m.account_id,m.reference_prefix,m.analytic_account_id
            FROM rhv.finance_department_revenue_account m JOIN rhv.accounting_account a ON a.id=m.account_id
            JOIN rhv.department d ON d.id=m.department_id
            WHERE m.department_id=:department AND m.service_key=:service AND m.is_active
              AND d.is_active AND a.is_active AND a.posting_allowed AND a.account_type='revenue'"""),
            {"department":payload.department_id,"service":payload.service_key.casefold()})).mappings().first()
    analytic_id=payload.analytic_account_id or (mapped["analytic_account_id"] if mapped else None)
    if analytic_id and not await session.scalar(text("""SELECT EXISTS(SELECT 1 FROM rhv.finance_analytic_account
        WHERE id=:id AND dimension_key='patient_type' AND is_active)"""),{"id":analytic_id}):
        raise HTTPException(status_code=422,detail="Choose an active patient-type analytic value.")
    supplied_reference=payload.reference.strip() if payload.reference else ""
    if mapped:
        prefix=mapped["reference_prefix"]
        reference=(supplied_reference if supplied_reference.upper().startswith(f"{prefix}-")
                   else f"{prefix}-{supplied_reference}" if supplied_reference
                   else await create_document_number(session,prefix))
    else:
        reference=supplied_reference or await create_document_number(session,"REV")
    row=(await session.execute(text("""INSERT INTO rhv.revenue_entry(reference,description,department_id,amount,category,recognized_on,status,finance_period_id,
        revenue_account_id,revenue_source,service_key,analytic_account_id)
        VALUES (:reference,:description,:department,:amount,:category,:date,'draft',:period,:account,:source,:service,:analytic)
        RETURNING id,reference,description,department_id,amount,category,recognized_on,status,finance_period_id,
          revenue_account_id,revenue_source,service_key,analytic_account_id"""),
        {"reference":reference,"description":payload.description.strip(),"department":payload.department_id,
         "amount":payload.amount,"category":payload.category.strip().casefold(),"date":payload.recognized_on,"period":payload.finance_period_id,
         "account":mapped["account_id"] if mapped else None,"source":payload.revenue_source,"service":payload.service_key.casefold(),
         "analytic":analytic_id})).mappings().one()
    await write_audit_log(session,user.id,"revenue_entry.created","revenue_entry",row["id"],{})
    await session.commit();return dict(row)


@router.get("/finance/revenue/{entry_id}",summary="View a revenue entry")
async def get_revenue(entry_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    row=(await session.execute(text("SELECT * FROM rhv.revenue_entry WHERE id=:id"),{"id":entry_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Revenue entry was not found.")
    return dict(row)


@router.post("/finance/revenue/{entry_id}/post",summary="Post a revenue entry")
async def post_revenue(entry_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    row=(await session.execute(text("SELECT * FROM rhv.revenue_entry WHERE id=:id FOR UPDATE"),{"id":entry_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Revenue entry was not found.")
    if row["status"]=="posted":return {"entry_id":entry_id,"status":"posted"}
    if row["status"]!="draft":raise HTTPException(status_code=409,detail="Only a draft revenue entry can be posted.")
    if row["finance_period_id"] and not await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.finance_period WHERE id=:id AND status='open')"),{"id":row["finance_period_id"]}):
        raise HTTPException(status_code=409,detail="Choose an open finance period before posting this entry.")
    await session.execute(text("UPDATE rhv.revenue_entry SET status='posted' WHERE id=:id"),{"id":entry_id})
    journal_id=await post_revenue_entry(session,user.id,entry_id)
    await write_audit_log(session,user.id,"revenue_entry.posted","revenue_entry",entry_id,{})
    await session.commit();return {"entry_id":entry_id,"status":"posted","journal_entry_id":journal_id}


@router.post("/finance/revenue/{entry_id}/reverse",summary="Reverse a posted revenue entry")
async def reverse_revenue(entry_id:UUID,payload:PaymentReversal,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    row=(await session.execute(text("UPDATE rhv.revenue_entry SET status='reversed' WHERE id=:id AND status='posted' RETURNING id"),{"id":entry_id})).first()
    if not row:raise HTTPException(status_code=409,detail="Only a posted revenue entry can be reversed.")
    journal_id=await reverse_auto_journal(session,user.id,"revenue_entry",entry_id,
        "revenue_entry.posted",payload.reason.strip())
    await write_audit_log(session,user.id,"revenue_entry.reversed","revenue_entry",entry_id,{"reason":payload.reason.strip()})
    await session.commit();return {"entry_id":entry_id,"status":"reversed","reversal_journal_id":journal_id}


@router.get("/finance/cash-receipts",summary="List cash receipts")
async def list_cash_receipts(user:SignedInUser,session:DbSession,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate()
    rows=await session.execute(text("SELECT r.id,r.receipt_reference,r.amount,r.received_at,r.status,r.payment_source,coalesce(a.allocated,0) allocated FROM rhv.cash_receipt r LEFT JOIN (SELECT receipt_id,sum(amount) allocated FROM rhv.revenue_receipt_allocation WHERE status='active' GROUP BY receipt_id) a ON a.receipt_id=r.id ORDER BY r.received_at DESC LIMIT :limit OFFSET :offset"),{"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in rows.mappings()],"limit":limit,"offset":offset}


@router.post("/finance/cash-receipts",status_code=201,summary="Record a cash receipt")
async def create_cash_receipt(payload:CashReceiptCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    row=(await session.execute(text("INSERT INTO rhv.cash_receipt(receipt_reference,amount,received_at,customer_id,payment_source) VALUES (:reference,:amount,:date,:customer,:source) RETURNING id,receipt_reference,amount,received_at,status,customer_id,payment_source"),
        {"reference":payload.receipt_reference.strip(),"amount":payload.amount,"date":payload.received_at,"customer":payload.customer_id,"source":payload.payment_source})).mappings().one()
    journal_id=await post_cash_receipt(session,user.id,row["id"])
    await write_audit_log(session,user.id,"cash_receipt.created","cash_receipt",row["id"],{})
    await session.commit();return dict(row)|{"journal_entry_id":journal_id}


@router.post("/finance/cash-receipts/{receipt_id}/allocations",status_code=201,summary="Allocate cash to recognised revenue")
async def allocate_cash_receipt(receipt_id:UUID,payload:RevenueReceiptAllocationCreate,user:SignedInUser,session:DbSession,
    idempotency_key:Annotated[str|None,Header(alias="Idempotency-Key")]=None):
    await require(session,user,"finance.manage")
    key=validate_idempotency_key(idempotency_key)
    previous=(await session.execute(text("SELECT id,receipt_id,revenue_entry_id,amount,status FROM rhv.revenue_receipt_allocation WHERE idempotency_key=:key"),{"key":key})).mappings().first()
    if previous:
        if previous["receipt_id"]!=receipt_id or previous["revenue_entry_id"]!=payload.revenue_entry_id or previous["amount"]!=payload.amount:
            raise HTTPException(status_code=409,detail="This Idempotency-Key was used for a different receipt allocation.")
        return dict(previous)
    try:
        await session.execute(text("SELECT id FROM rhv.cash_receipt WHERE id=:id FOR UPDATE"),{"id":receipt_id})
        row=(await session.execute(text("INSERT INTO rhv.revenue_receipt_allocation(receipt_id,revenue_entry_id,amount,idempotency_key) VALUES (:receipt,:revenue,:amount,:key) RETURNING id,receipt_id,revenue_entry_id,amount,status"),
            {"receipt":receipt_id,"revenue":payload.revenue_entry_id,"amount":payload.amount,"key":key})).mappings().one()
        journal_id=await post_revenue_receipt_allocation(session,user.id,row["id"])
    except DBAPIError as exc:
        raise HTTPException(status_code=409,detail="This allocation exceeds the available receipt or revenue balance, or the revenue is not posted.") from exc
    await write_audit_log(session,user.id,"cash_receipt.allocated","cash_receipt",receipt_id,{"allocation_id":row["id"],"revenue_entry_id":payload.revenue_entry_id,"amount":payload.amount})
    await session.commit();return dict(row)|{"journal_entry_id":journal_id}


@router.get("/finance/expenses",summary="Search expense records")
async def list_expenses(user:SignedInUser,session:DbSession,status:str|None=None,limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0)):
    await require(session,user,"finance.read");Page(limit,offset).validate()
    rows=await session.execute(text("SELECT id,reference,department_id,description,amount,category,incurred_on,status,finance_period_id FROM rhv.expense_entry WHERE (CAST(:status AS text) IS NULL OR status=CAST(:status AS text)) ORDER BY incurred_on DESC,id DESC LIMIT :limit OFFSET :offset"),{"status":status,"limit":limit,"offset":offset})
    return {"items":[dict(r) for r in rows.mappings()],"limit":limit,"offset":offset}


@router.post("/finance/expenses",status_code=201,summary="Record an expense for review")
async def create_expense(payload:ExpenseCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    if payload.finance_period_id and not await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.finance_period WHERE id=:id AND status='open')"),{"id":payload.finance_period_id}):
        raise HTTPException(status_code=409,detail="Choose an open finance period.")
    row=(await session.execute(text("""INSERT INTO rhv.expense_entry(reference,department_id,supplier_bill_id,description,amount,category,incurred_on,status,finance_period_id)
        VALUES (:reference,:department,:bill,:description,:amount,:category,:date,'draft',:period) RETURNING id,reference,department_id,supplier_bill_id,description,amount,category,incurred_on,status,finance_period_id"""),
        {"reference":payload.reference.strip() if payload.reference else None,"department":payload.department_id,"bill":payload.supplier_bill_id,
         "description":payload.description.strip(),"amount":payload.amount,"category":payload.category.strip().casefold(),"date":payload.incurred_on,"period":payload.finance_period_id})).mappings().one()
    await write_audit_log(session,user.id,"expense_entry.created","expense_entry",row["id"],{})
    await session.commit();return dict(row)


@router.get("/finance/expenses/{expense_id}",summary="View an expense")
async def get_expense(expense_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    row=(await session.execute(text("SELECT * FROM rhv.expense_entry WHERE id=:id"),{"id":expense_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Expense was not found.")
    adjustments=await session.execute(text("SELECT amount_delta,reason,created_by,created_at FROM rhv.expense_adjustment WHERE expense_id=:id ORDER BY created_at"),{"id":expense_id})
    return {"expense":dict(row),"adjustments":[dict(r) for r in adjustments.mappings()]}


@router.post("/finance/expenses/{expense_id}/submit",summary="Submit an expense for approval")
async def submit_expense(expense_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    result=await session.execute(text("UPDATE rhv.expense_entry SET status='submitted' WHERE id=:id AND status='draft' RETURNING id"),{"id":expense_id})
    if not result.first():raise HTTPException(status_code=409,detail="Only a draft expense can be submitted.")
    workflow_id=await start_workflow_for_trigger(session,"expense_entry.submitted","expense_entry",expense_id)
    await write_audit_log(session,user.id,"expense_entry.submitted","expense_entry",expense_id,{})
    await session.commit();return {"expense_id":expense_id,"status":"submitted","workflow_instance_id":workflow_id,
        "next_action":"Waiting for approval" if workflow_id else "Waiting for Finance approval"}


@router.post("/finance/expenses/{expense_id}/approve",summary="Approve a submitted expense")
async def approve_expense(expense_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    if await has_active_workflow(session,"expense_entry",expense_id):
        raise HTTPException(status_code=409,detail="This expense is waiting for its configured workflow approval.")
    result=await session.execute(text("UPDATE rhv.expense_entry SET status='approved' WHERE id=:id AND status='submitted' RETURNING id"),{"id":expense_id})
    if not result.first():raise HTTPException(status_code=409,detail="Submit this expense before approving it.")
    journal_id=await post_expense_entry(session,user.id,expense_id)
    await write_audit_log(session,user.id,"expense_entry.approved","expense_entry",expense_id,{})
    await session.commit();return {"expense_id":expense_id,"status":"approved","journal_entry_id":journal_id}


@router.post("/finance/expenses/{expense_id}/reverse",summary="Reverse an approved expense")
async def reverse_expense(expense_id:UUID,payload:PaymentReversal,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    row=(await session.execute(text("SELECT id,amount,status FROM rhv.expense_entry WHERE id=:id FOR UPDATE"),{"id":expense_id})).mappings().first()
    if not row:raise HTTPException(status_code=404,detail="Expense was not found.")
    if row["status"]=="reversed":return {"expense_id":expense_id,"status":"reversed"}
    if row["status"]!="approved":raise HTTPException(status_code=409,detail="Only an approved expense can be reversed.")
    await session.execute(text("INSERT INTO rhv.expense_adjustment(expense_id,amount_delta,reason,created_by) VALUES (:id,:delta,:reason,:actor)"),
        {"id":expense_id,"delta":-row["amount"],"reason":payload.reason.strip(),"actor":user.id})
    await session.execute(text("UPDATE rhv.expense_entry SET status='reversed' WHERE id=:id"),{"id":expense_id})
    journal_id=await reverse_auto_journal(session,user.id,"expense_entry",expense_id,
        "expense_entry.approved",payload.reason.strip())
    await write_audit_log(session,user.id,"expense_entry.reversed","expense_entry",expense_id,{"reason":payload.reason.strip()})
    await session.commit();return {"expense_id":expense_id,"status":"reversed","reversal_journal_id":journal_id}


@router.get("/finance/budgets",summary="List department budgets")
async def list_budgets(user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    rows=await session.execute(text("SELECT b.id,b.department_id,d.name department_name,b.finance_period_id,p.name period_name,b.name FROM rhv.budget b JOIN rhv.department d ON d.id=b.department_id JOIN rhv.finance_period p ON p.id=b.finance_period_id ORDER BY p.starts_on DESC,d.name,b.name"))
    return {"items":[dict(r) for r in rows.mappings()]}


@router.post("/finance/budgets",status_code=201,summary="Create a department budget")
async def create_budget(payload:BudgetCreate,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    if len({line.category.strip().casefold() for line in payload.lines})!=len(payload.lines):raise HTTPException(status_code=422,detail="Budget categories must be unique.")
    period=(await session.execute(text("SELECT status FROM rhv.finance_period WHERE id=:id FOR UPDATE"),{"id":payload.finance_period_id})).scalar_one_or_none()
    if period is None:raise HTTPException(status_code=404,detail="Finance period was not found.")
    if period!="open":raise HTTPException(status_code=409,detail="Budgets can be created only in an open finance period.")
    budget=dict((await session.execute(text("INSERT INTO rhv.budget(department_id,finance_period_id,name) VALUES (:department,:period,:name) RETURNING id,department_id,finance_period_id,name"),
        {"department":payload.department_id,"period":payload.finance_period_id,"name":payload.name.strip()})).mappings().one())
    for line in payload.lines:
        await session.execute(text("INSERT INTO rhv.budget_line(budget_id,category,original_amount,revised_amount) VALUES (:budget,:category,:original,:revised)"),
            {"budget":budget["id"],"category":line.category.strip(),"original":line.original_amount,"revised":line.revised_amount})
    await write_audit_log(session,user.id,"budget.created","finance_period",budget["finance_period_id"],{"budget_id":budget["id"],"department_id":budget["department_id"]})
    await session.commit();return budget


@router.get("/finance/budgets/{budget_id}",summary="View a budget and its usage")
async def get_budget(budget_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    budget=(await session.execute(text("SELECT b.*,d.name department_name,p.name period_name FROM rhv.budget b JOIN rhv.department d ON d.id=b.department_id JOIN rhv.finance_period p ON p.id=b.finance_period_id WHERE b.id=:id"),{"id":budget_id})).mappings().first()
    if not budget:raise HTTPException(status_code=404,detail="Budget was not found.")
    lines=await session.execute(text("SELECT id,category,original_amount,revised_amount FROM rhv.budget_line WHERE budget_id=:id ORDER BY category"),{"id":budget_id})
    return {"budget":dict(budget),"lines":[dict(r) for r in lines.mappings()]}


@router.patch("/finance/budgets/{budget_id}",summary="Revise a budget")
async def patch_budget(budget_id:UUID,payload:BudgetPatch,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.manage")
    budget=(await session.execute(text("SELECT b.id,b.finance_period_id,p.status FROM rhv.budget b JOIN rhv.finance_period p ON p.id=b.finance_period_id WHERE b.id=:id FOR UPDATE OF b,p"),{"id":budget_id})).mappings().first()
    if not budget:raise HTTPException(status_code=404,detail="Budget was not found.")
    if budget["status"]!="open":raise HTTPException(status_code=409,detail="A budget in a closed period cannot be changed.")
    if len({line.category.strip().casefold() for line in payload.lines})!=len(payload.lines):raise HTTPException(status_code=422,detail="Budget categories must be unique.")
    await session.execute(text("UPDATE rhv.budget SET name=:name WHERE id=:id"),{"name":payload.name.strip(),"id":budget_id})
    for line in payload.lines:
        existing=(await session.execute(text("SELECT id FROM rhv.budget_line WHERE budget_id=:budget AND category=:category FOR UPDATE"),{"budget":budget_id,"category":line.category.strip()})).scalar_one_or_none()
        if existing:
            await session.execute(text("UPDATE rhv.budget_line SET revised_amount=:amount WHERE id=:id"),{"amount":line.revised_amount,"id":existing})
        else:
            await session.execute(text("INSERT INTO rhv.budget_line(budget_id,category,original_amount,revised_amount) VALUES (:budget,:category,:original,:revised)"),
                {"budget":budget_id,"category":line.category.strip(),"original":line.original_amount,"revised":line.revised_amount})
    await write_audit_log(session,user.id,"budget.revised","finance_period",budget["finance_period_id"],{"budget_id":budget_id,"name":payload.name})
    await session.commit();return {"budget_id":budget_id,"message":"Budget revised; original allocations have been retained."}


@router.get("/finance/periods/{period_id}",summary="See one finance period")
async def get_finance_period(period_id:UUID,user:SignedInUser,session:DbSession):
    await require(session,user,"finance.read")
    period=(await session.execute(text("""SELECT id,name,starts_on,ends_on,status,
        ends_on < (now() AT TIME ZONE 'Africa/Lagos')::date AS has_ended
        FROM rhv.finance_period WHERE id=:id"""),{"id":period_id})).mappings().first()
    if not period:raise HTTPException(status_code=404,detail="Finance period was not found.")
    open_items=dict((await session.execute(text("""SELECT
        (SELECT count(*) FROM rhv.supplier_bill WHERE finance_period_id=:id AND status IN ('draft','submitted','matched')) AS bills_in_progress,
        (SELECT count(*) FROM rhv.expense_entry WHERE finance_period_id=:id AND status IN ('draft','submitted')) AS expense_entries_in_progress,
        (SELECT count(*) FROM rhv.revenue_entry WHERE finance_period_id=:id AND status='draft') AS draft_revenue_entries,
        (SELECT count(*) FROM rhv.journal_entry WHERE finance_period_id=:id AND status='draft') AS draft_journal_entries"""),{"id":period_id})).mappings().one())
    result={**dict(period),**open_items}
    result["ready_to_close"]=period["status"]=="open" and period["has_ended"] and not any(open_items.values())
    return result