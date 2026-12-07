from datetime import date
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import CurrentUser, get_current_user, user_has_permission
from app.core.pagination import Page
from app.core.services import write_audit_log
from app.db.session import get_db_session
from app.modules.finance.accounting_schemas import (
    AccountCreate,
    AccountPatch,
    AccountRoleUpdate,
    AnalyticAccountCreate,
    AccountingExceptionResolve,
    CategoryAccountUpdate,
    DepartmentRevenueAccountUpsert,
    FinanceImportDescriptionRulePatch,
    JournalCreate,
    JournalPatch,
    JournalReversal,
    ProductCategoryAccountUpdate,
)

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]


@router.get("/finance/accounting/exceptions", summary="List transactions waiting for an accounting correction")
async def list_accounting_exceptions(user: SignedInUser, session: DbSession,
                                     status: str = "open",
                                     limit: int = Query(50, ge=1, le=200),
                                     offset: int = Query(0, ge=0)):
    await require(session, user, "finance.read")
    if status not in {"open", "resolved", "dismissed", "all"}:
        raise HTTPException(status_code=422, detail="Choose open, resolved, dismissed, or all.")
    Page(limit, offset).validate(maximum=200)
    rows = await session.execute(text("""SELECT e.id,e.source_type,e.source_id,e.event_key,e.message,e.details,
        e.status,e.created_at,e.resolved_by,e.resolved_at,e.resolution_note,
        rj.reference AS resolution_journal_reference
        FROM rhv.finance_accounting_exception e
        LEFT JOIN rhv.journal_entry rj ON rj.id=e.resolution_journal_entry_id
        WHERE (:status='all' OR e.status=:status)
        ORDER BY (e.status='open') DESC,e.created_at DESC LIMIT :limit OFFSET :offset"""),
        {"status": status, "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.post("/finance/accounting/exceptions/{exception_id}/resolve",
             summary="Resolve an accounting exception with its posted journal")
async def resolve_accounting_exception(exception_id: UUID, payload: AccountingExceptionResolve,
                                       user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    exception = (await session.execute(text("""SELECT id,source_type,source_id,event_key,status
        FROM rhv.finance_accounting_exception WHERE id=:id FOR UPDATE"""),
        {"id": exception_id})).mappings().first()
    if not exception:
        raise HTTPException(status_code=404, detail="Accounting exception not found.")
    if exception["status"] != "open":
        raise HTTPException(status_code=409, detail="This accounting exception is already resolved.")
    journal = (await session.execute(text("""SELECT id,reference,status,source_type,source_id
        FROM rhv.journal_entry WHERE id=:id"""), {"id": payload.journal_entry_id})).mappings().first()
    if (not journal or journal["status"] != "posted" or journal["source_type"] != exception["source_type"]
            or journal["source_id"] != exception["source_id"]):
        raise HTTPException(status_code=422,
                            detail="Link a posted journal whose source type and record match this exception.")
    await session.execute(text("""UPDATE rhv.finance_accounting_exception SET status='resolved',
        resolved_by=:actor,resolved_at=now(),resolution_note=:note,resolution_journal_entry_id=:journal
        WHERE id=:id"""),
        {"actor": user.id, "note": payload.resolution_note.strip(),
         "journal": journal["id"], "id": exception_id})
    await write_audit_log(session, user.id, "finance_accounting_exception.resolved",
                          "finance_accounting_exception", exception_id,
                          {"journal_entry_id": str(journal["id"]), "journal_reference": journal["reference"]})
    await session.commit()
    return {"exception_id": exception_id, "status": "resolved", "journal_entry_id": journal["id"],
            "journal_reference": journal["reference"]}


async def require(session: AsyncSession, user: CurrentUser, code: str) -> None:
    if not await user_has_permission(session, user.id, code):
        raise HTTPException(status_code=403, detail="You are not allowed to do that.")


async def _period_is_open(session: AsyncSession, period_id: UUID, entry_date: date) -> None:
    period = (await session.execute(text("""SELECT status,starts_on,ends_on FROM rhv.finance_period
        WHERE id=:id FOR UPDATE"""), {"id": period_id})).mappings().first()
    if not period:
        raise HTTPException(status_code=422, detail="Choose a finance period that contains this journal date.")
    if period["status"] != "open":
        raise HTTPException(status_code=409, detail="This finance period is closed.")
    if not period["starts_on"] <= entry_date <= period["ends_on"]:
        raise HTTPException(status_code=422, detail="The journal date must fall inside the selected finance period.")


async def _validate_accounts(session: AsyncSession, lines) -> None:
    ids = list({line.account_id for line in lines})
    result = await session.execute(text("""SELECT count(*) FROM rhv.accounting_account
        WHERE id=ANY(CAST(:ids AS uuid[])) AND is_active"""), {"ids": ids})
    if result.scalar_one() != len(ids):
        raise HTTPException(status_code=422, detail="One or more accounts are inactive or unavailable.")


async def _validate_line_dimensions(session: AsyncSession, lines) -> None:
    for line in lines:
        if line.department_id and not await session.scalar(text(
                "SELECT EXISTS(SELECT 1 FROM rhv.department WHERE id=:id AND is_active)"),
                {"id": line.department_id}):
            raise HTTPException(status_code=422, detail="A journal line uses an inactive or unavailable department.")
        if line.partner_id:
            table = "supplier" if line.partner_type == "supplier" else "finance_customer"
            if not await session.scalar(text(f"SELECT EXISTS(SELECT 1 FROM rhv.{table} WHERE id=:id)"),
                                        {"id": line.partner_id}):
                raise HTTPException(status_code=422, detail="A journal line uses an unavailable partner.")
        for dimension, shares in line.analytic_distribution.items():
            ids = list({share.analytic_account_id for share in shares})
            found = await session.scalar(text("""SELECT count(*) FROM rhv.finance_analytic_account
                WHERE dimension_key=:dimension AND id=ANY(CAST(:ids AS uuid[])) AND is_active"""),
                {"dimension": dimension, "ids": ids})
            if found != len(ids):
                raise HTTPException(status_code=422, detail=f"Choose active values for analytic dimension '{dimension}'.")


async def _insert_lines(session: AsyncSession, entry_id: UUID, lines) -> None:
    for number, line in enumerate(lines, start=1):
        line_id = await session.scalar(text("""INSERT INTO rhv.journal_line
            (journal_entry_id,line_no,account_id,description,debit,credit,department_id,partner_type,partner_id)
            VALUES (:entry,:number,:account,:description,:debit,:credit,:department,:partner_type,:partner_id)
            RETURNING id"""), {
                "entry": entry_id,
                "number": number,
                "account": line.account_id,
                "description": line.description.strip(),
                "debit": line.debit,
                "credit": line.credit,
                "department": line.department_id,
                "partner_type": line.partner_type,
                "partner_id": line.partner_id,
            })
        for dimension, shares in line.analytic_distribution.items():
            for share in shares:
                await session.execute(text("""INSERT INTO rhv.journal_line_analytic_distribution
                    (journal_line_id,dimension_key,analytic_account_id,percentage)
                    VALUES (:line,:dimension,:account,:percentage)"""), {
                    "line": line_id, "dimension": dimension,
                    "account": share.analytic_account_id, "percentage": share.percentage,
                })


async def _entry_with_lines(session: AsyncSession, entry_id: UUID):
    entry = (await session.execute(text("""SELECT j.*,p.name AS period_name
        FROM rhv.journal_entry j JOIN rhv.finance_period p ON p.id=j.finance_period_id
        WHERE j.id=:id"""), {"id": entry_id})).mappings().first()
    if not entry:
        return None
    lines = await session.execute(text("""SELECT l.id,l.line_no,l.account_id,a.code AS account_code,
        a.name AS account_name,a.account_type,l.description,l.debit,l.credit,l.department_id,d.name AS department_name,
        l.partner_type,l.partner_id,CASE WHEN l.partner_type='supplier' THEN s.name ELSE c.display_name END AS partner_name
        FROM rhv.journal_line l JOIN rhv.accounting_account a ON a.id=l.account_id
        LEFT JOIN rhv.department d ON d.id=l.department_id
        LEFT JOIN rhv.supplier s ON l.partner_type='supplier' AND s.id=l.partner_id
        LEFT JOIN rhv.finance_customer c ON l.partner_type='customer' AND c.id=l.partner_id
        WHERE l.journal_entry_id=:id ORDER BY l.line_no"""), {"id": entry_id})
    result = dict(entry)
    result["lines"] = [dict(row) for row in lines.mappings()]
    distributions = await session.execute(text("""SELECT ad.journal_line_id,ad.dimension_key,ad.analytic_account_id,
        aa.code,aa.name,ad.percentage FROM rhv.journal_line_analytic_distribution ad
        JOIN rhv.finance_analytic_account aa ON aa.id=ad.analytic_account_id
        JOIN rhv.journal_line jl ON jl.id=ad.journal_line_id WHERE jl.journal_entry_id=:id
        ORDER BY ad.dimension_key,aa.code"""), {"id": entry_id})
    by_line: dict[UUID, dict[str, list[dict[str, Any]]]] = {}
    for share in distributions.mappings():
        by_line.setdefault(share["journal_line_id"], {}).setdefault(share["dimension_key"], []).append({
            "analytic_account_id": share["analytic_account_id"], "code": share["code"],
            "name": share["name"], "percentage": share["percentage"],
        })
    for line in result["lines"]:
        line["analytic_distribution"] = by_line.get(line["id"], {})
    result["total_debit"] = sum((row["debit"] for row in result["lines"]), Decimal("0"))
    result["total_credit"] = sum((row["credit"] for row in result["lines"]), Decimal("0"))
    return result


@router.get("/finance/accounts", summary="List the chart of accounts")
async def list_accounts(user: SignedInUser, session: DbSession,
                        account_type: str | None = None, active: bool | None = None):
    await require(session, user, "finance.read")
    rows = await session.execute(text("""SELECT id,code,name,account_type,description,account_group,parent_account_id,
        allows_reconciliation,is_cash_account,is_control_account,posting_allowed,cash_flow_class,is_active,created_at,updated_at
        FROM rhv.accounting_account WHERE (CAST(:type AS text) IS NULL OR account_type=CAST(:type AS text))
        AND (CAST(:active AS boolean) IS NULL OR is_active=CAST(:active AS boolean)) ORDER BY code"""),
        {"type": account_type, "active": active})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.post("/finance/accounts", status_code=201, summary="Add an account to the chart of accounts")
async def create_account(payload: AccountCreate, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.manage")
    try:
        row = (await session.execute(text("""INSERT INTO rhv.accounting_account
            (code,name,account_type,description,account_group,parent_account_id,allows_reconciliation,is_cash_account,posting_allowed,cash_flow_class,created_by)
            VALUES (:code,:name,:type,:description,:group,:parent,:reconcile,:cash,:posting,:cash_flow,:actor)
            RETURNING id,code,name,account_type,description,account_group,parent_account_id,allows_reconciliation,
                is_cash_account,posting_allowed,cash_flow_class,is_active,created_at,updated_at"""), {
                "code": payload.code.strip(), "name": payload.name.strip(),
                "type": payload.account_type, "description": payload.description,
                "group": payload.account_group.strip(), "parent": payload.parent_account_id,
                "reconcile": payload.allows_reconciliation, "cash": payload.is_cash_account,
                "posting": payload.posting_allowed, "cash_flow": payload.cash_flow_class,
                "actor": user.id,
            })).mappings().one()
        await write_audit_log(session, user.id, "accounting_account.created", "accounting_account", row["id"],
                              {"code": row["code"], "account_type": row["account_type"]})
        await session.commit()
        return dict(row)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That account code is already in use.") from exc


@router.patch("/finance/accounts/{account_id}", summary="Edit an account name or active status")
async def patch_account(account_id: UUID, payload: AccountPatch, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.manage")
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Provide at least one account field to update.")
    if any(changes.get(key) is None for key in ("name", "is_active", "account_group", "cash_flow_class") if key in changes):
        raise HTTPException(status_code=422, detail="Account name and active status cannot be empty.")
    for key in ("name", "account_group"):
        if key in changes and changes[key] is not None:
            changes[key] = changes[key].strip()
    assignments = ",".join(f"{key}=:{key}" for key in changes)
    changes.update({"id": account_id})
    row = (await session.execute(text(f"""UPDATE rhv.accounting_account SET {assignments},updated_at=now()
        WHERE id=:id RETURNING id,code,name,account_type,description,account_group,allows_reconciliation,
        is_cash_account,cash_flow_class,is_active,updated_at"""), changes)).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Account not found.")
    await write_audit_log(session, user.id, "accounting_account.updated", "accounting_account", account_id, changes)
    await session.commit()
    return dict(row)


@router.get("/finance/accounting/setup", summary="View hospital posting rules and category mappings")
async def accounting_setup(user: SignedInUser, session: DbSession):
    await require(session, user, "finance.read")
    roles = await session.execute(text("""SELECT r.role_key,r.label,r.expected_account_type,a.id AS account_id,
        a.code,a.name,a.is_active,a.posting_allowed
        FROM rhv.finance_account_role r JOIN rhv.accounting_account a ON a.id=r.account_id ORDER BY r.role_key"""))
    categories = await session.execute(text("""SELECT c.id,c.entry_kind,c.category_key,c.account_id,a.code,a.name,c.is_active
        FROM rhv.finance_category_account c JOIN rhv.accounting_account a ON a.id=c.account_id
        ORDER BY c.entry_kind,c.category_key"""))
    product_categories = await session.execute(text("""SELECT pc.id,pc.name,m.revenue_account_id,ra.code revenue_code,
        m.expense_account_id,ea.code expense_code,m.inventory_account_id,ia.code inventory_code
        FROM rhv.product_category pc LEFT JOIN rhv.finance_product_category_account m ON m.product_category_id=pc.id
        LEFT JOIN rhv.accounting_account ra ON ra.id=m.revenue_account_id
        LEFT JOIN rhv.accounting_account ea ON ea.id=m.expense_account_id
        LEFT JOIN rhv.accounting_account ia ON ia.id=m.inventory_account_id
        WHERE pc.is_active ORDER BY pc.name"""))
    import_rules = await session.execute(text("""SELECT r.id,r.entry_kind,r.description_key,r.category_key,
        c.account_id,a.code AS account_code,a.name AS account_name,r.is_active,r.updated_at
        FROM rhv.finance_import_description_rule r
        JOIN rhv.finance_category_account c ON c.entry_kind=r.entry_kind
          AND lower(c.category_key)=lower(r.category_key)
        JOIN rhv.accounting_account a ON a.id=c.account_id
        WHERE r.is_active ORDER BY r.entry_kind,r.description_key"""))
    department_mappings = await session.execute(text("""SELECT m.id,m.department_id,d.code AS department_code,
        d.name AS department_name,m.service_key,m.account_id,a.code AS account_code,a.name AS account_name,
        m.reference_prefix,m.analytic_account_id,aa.code AS analytic_code,aa.name AS analytic_name,m.is_active
        FROM rhv.finance_department_revenue_account m JOIN rhv.department d ON d.id=m.department_id
        JOIN rhv.accounting_account a ON a.id=m.account_id
        LEFT JOIN rhv.finance_analytic_account aa ON aa.id=m.analytic_account_id
        ORDER BY d.name,m.service_key"""))
    departments = await session.execute(text("SELECT id,code,name FROM rhv.department WHERE is_active ORDER BY name"))
    analytic_accounts = await session.execute(text("SELECT id,dimension_key,code,name,is_active FROM rhv.finance_analytic_account WHERE is_active ORDER BY dimension_key,name"))
    return {"account_roles": [dict(row) for row in roles.mappings()],
            "categories": [dict(row) for row in categories.mappings()],
            "product_categories": [dict(row) for row in product_categories.mappings()],
            "import_description_rules": [dict(row) for row in import_rules.mappings()],
            "department_revenue_accounts": [dict(row) for row in department_mappings.mappings()],
            "departments": [dict(row) for row in departments.mappings()],
            "analytic_accounts": [dict(row) for row in analytic_accounts.mappings()]}


@router.put("/finance/accounting/department-revenue-accounts", summary="Map a department and service to its revenue account")
async def upsert_department_revenue_account(payload: DepartmentRevenueAccountUpsert,
                                             user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    department = (await session.execute(text("SELECT id,code,name FROM rhv.department WHERE id=:id AND is_active"),
                                        {"id": payload.department_id})).mappings().first()
    account = (await session.execute(text("SELECT id,code,account_type,is_active,posting_allowed FROM rhv.accounting_account WHERE id=:id"),
                                     {"id": payload.account_id})).mappings().first()
    if not department:
        raise HTTPException(status_code=422, detail="Choose an active department.")
    if not account or account["account_type"] != "revenue" or not account["is_active"] or not account["posting_allowed"]:
        raise HTTPException(status_code=422, detail="Choose an active posting revenue account.")
    if payload.analytic_account_id:
        valid_analytic = await session.scalar(text("""SELECT EXISTS(SELECT 1 FROM rhv.finance_analytic_account
            WHERE id=:id AND dimension_key='patient_type' AND is_active)"""), {"id": payload.analytic_account_id})
        if not valid_analytic:
            raise HTTPException(status_code=422, detail="Choose an active patient-type analytic value.")
    try:
        row = (await session.execute(text("""INSERT INTO rhv.finance_department_revenue_account
            (department_id,service_key,account_id,reference_prefix,analytic_account_id,created_by)
            VALUES (:department,:service,:account,:prefix,:analytic,:actor)
            ON CONFLICT (department_id,service_key) DO UPDATE SET account_id=EXCLUDED.account_id,
                reference_prefix=EXCLUDED.reference_prefix,analytic_account_id=EXCLUDED.analytic_account_id,
                is_active=true,updated_at=now()
            RETURNING id,department_id,service_key,account_id,reference_prefix,analytic_account_id,is_active"""), {
            "department": payload.department_id, "service": payload.service_key.casefold().strip(),
            "account": payload.account_id, "prefix": payload.reference_prefix.upper().strip(),
            "analytic": payload.analytic_account_id, "actor": user.id,
        })).mappings().one()
        await write_audit_log(session, user.id, "department_revenue_account.saved", "finance_department_revenue_account",
                              row["id"], {"department_id": str(payload.department_id), "service_key": payload.service_key,
                                          "account_id": str(payload.account_id), "reference_prefix": payload.reference_prefix})
        await session.commit()
        return dict(row)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That reference prefix is already in use, or the mapping conflicts with an existing one.") from exc


@router.delete("/finance/accounting/department-revenue-accounts/{mapping_id}", summary="Deactivate a department revenue mapping")
async def deactivate_department_revenue_account(mapping_id: UUID, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    row = (await session.execute(text("""UPDATE rhv.finance_department_revenue_account SET is_active=false,updated_at=now()
        WHERE id=:id AND is_active RETURNING department_id,service_key"""), {"id": mapping_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Department revenue mapping not found or already inactive.")
    await write_audit_log(session, user.id, "department_revenue_account.deactivated", "finance_department_revenue_account",
                          mapping_id, dict(row))
    await session.commit()
    return {"id": mapping_id, "is_active": False}


@router.post("/finance/accounting/analytic-accounts", status_code=201, summary="Add an analytic reporting value")
async def create_analytic_account(payload: AnalyticAccountCreate, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    try:
        row = (await session.execute(text("""INSERT INTO rhv.finance_analytic_account(dimension_key,code,name,created_by)
            VALUES (:dimension,:code,:name,:actor) RETURNING id,dimension_key,code,name,is_active"""), {
            "dimension": payload.dimension_key.casefold(), "code": payload.code.casefold().strip(),
            "name": payload.name.strip(), "actor": user.id,
        })).mappings().one()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="That value already exists in this analytic dimension.") from exc
    await write_audit_log(session, user.id, "analytic_account.created", "finance_analytic_account", row["id"], dict(row))
    await session.commit()
    return dict(row)


@router.put("/finance/accounting/roles/{role_key}", summary="Choose the account used for an automatic posting role")
async def update_account_role(role_key: str, payload: AccountRoleUpdate,
                              user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    role = (await session.execute(text("SELECT role_key,label,expected_account_type,account_id FROM rhv.finance_account_role WHERE role_key=:key"),
                                  {"key": role_key})).mappings().first()
    if not role:
        raise HTTPException(status_code=404, detail="Accounting role not found.")
    account = (await session.execute(text("""SELECT id,code,name,account_type,is_active,posting_allowed
        FROM rhv.accounting_account WHERE id=:id"""), {"id": payload.account_id})).mappings().first()
    if not account or not account["is_active"] or not account["posting_allowed"]:
        raise HTTPException(status_code=422, detail="Choose an active posting account.")
    if account["account_type"] != role["expected_account_type"]:
        raise HTTPException(status_code=422, detail=f"This role requires an {role['expected_account_type']} account.")
    await session.execute(text("""UPDATE rhv.finance_account_role SET account_id=:account,
        updated_by=:actor,updated_at=now() WHERE role_key=:key"""),
        {"account": payload.account_id, "actor": user.id, "key": role_key})
    await write_audit_log(session, user.id, "finance_account_role.updated", "accounting_account",
                          payload.account_id, {"role_key": role_key, "previous_account_id": str(role["account_id"])})
    await session.commit()
    return {"role_key": role_key, "account_id": account["id"], "account_code": account["code"],
            "account_name": account["name"]}


@router.put("/finance/accounting/categories", summary="Map an import category to a revenue or expense account")
async def update_category_mapping(payload: CategoryAccountUpdate,
                                  user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    account = (await session.execute(text("""SELECT id,code,name,account_type,is_active,posting_allowed
        FROM rhv.accounting_account WHERE id=:id"""), {"id": payload.account_id})).mappings().first()
    expected = "revenue" if payload.entry_kind == "revenue" else "expense"
    if not account or not account["is_active"] or not account["posting_allowed"] or account["account_type"] != expected:
        raise HTTPException(status_code=422, detail=f"Choose an active posting {expected} account.")
    category = payload.category_key.strip().casefold()
    row = (await session.execute(text("""INSERT INTO rhv.finance_category_account
        (entry_kind,category_key,account_id,is_active,created_by)
        VALUES (:kind,:category,:account,true,:actor)
        ON CONFLICT(entry_kind,category_key) DO UPDATE SET account_id=EXCLUDED.account_id,
            is_active=true,created_by=EXCLUDED.created_by,created_at=now()
        RETURNING id,entry_kind,category_key,account_id,is_active"""), {
            "kind": payload.entry_kind, "category": category, "account": payload.account_id, "actor": user.id,
        })).mappings().one()
    await write_audit_log(session, user.id, "finance_category_account.updated", "accounting_account",
                          payload.account_id, {"entry_kind": payload.entry_kind, "category": category})
    await session.commit()
    return dict(row) | {"account_code": account["code"], "account_name": account["name"]}


@router.patch("/finance/accounting/import-description-rules/{rule_id}",
              summary="Change the account category remembered for a transaction description")
async def update_import_description_rule(rule_id: UUID, payload: FinanceImportDescriptionRulePatch,
                                         user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    rule = (await session.execute(text("""SELECT id,entry_kind,description_key,category_key
        FROM rhv.finance_import_description_rule WHERE id=:id AND is_active FOR UPDATE"""),
        {"id": rule_id})).mappings().first()
    if not rule:
        raise HTTPException(status_code=404, detail="Saved upload rule was not found.")
    category = (await session.execute(text("""SELECT c.category_key,a.code,a.name
        FROM rhv.finance_category_account c JOIN rhv.accounting_account a ON a.id=c.account_id
        WHERE c.entry_kind=:kind AND lower(c.category_key)=lower(:key)
          AND c.is_active AND a.is_active AND a.posting_allowed"""),
        {"kind": rule["entry_kind"], "key": payload.category_key.strip()})).mappings().first()
    if not category:
        raise HTTPException(status_code=422, detail="Choose an active mapped Finance category.")
    await session.execute(text("""UPDATE rhv.finance_import_description_rule
        SET category_key=:category,updated_at=now() WHERE id=:id"""),
        {"category": category["category_key"], "id": rule_id})
    await write_audit_log(session, user.id, "finance_import_description_rule.updated",
                          "finance_import_description_rule", rule_id,
                          {"previous_category": rule["category_key"], "category": category["category_key"]})
    await session.commit()
    return {"id": rule_id, "category_key": category["category_key"],
            "account_code": category["code"], "account_name": category["name"]}


@router.delete("/finance/accounting/import-description-rules/{rule_id}",
               summary="Stop reusing a saved Finance upload rule")
async def deactivate_import_description_rule(rule_id: UUID, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    rule = (await session.execute(text("""UPDATE rhv.finance_import_description_rule
        SET is_active=false,updated_at=now() WHERE id=:id AND is_active
        RETURNING id,entry_kind,description_key,category_key"""), {"id": rule_id})).mappings().first()
    if not rule:
        raise HTTPException(status_code=404, detail="Active saved upload rule was not found.")
    await write_audit_log(session, user.id, "finance_import_description_rule.deactivated",
                          "finance_import_description_rule", rule_id, dict(rule))
    await session.commit()
    return {"id": rule_id, "is_active": False, "message": "The rule will no longer be used for future uploads."}


@router.put("/finance/accounting/product-categories/{category_id}", summary="Map a product category to its revenue, expense and inventory accounts")
async def update_product_category_mapping(category_id: UUID, payload: ProductCategoryAccountUpdate,
                                          user: SignedInUser, session: DbSession):
    await require(session, user, "finance.accounting.configure")
    category = (await session.execute(text("SELECT id,name FROM rhv.product_category WHERE id=:id AND is_active"),
                                      {"id": category_id})).mappings().first()
    if not category:
        raise HTTPException(status_code=404, detail="Active product category not found.")
    types = {"revenue_account_id": "revenue", "expense_account_id": "expense", "inventory_account_id": "asset"}
    for field, expected in types.items():
        account_id = getattr(payload, field)
        if account_id:
            account = (await session.execute(text("""SELECT account_type,is_active,posting_allowed
                FROM rhv.accounting_account WHERE id=:id"""), {"id": account_id})).mappings().first()
            if not account or not account["is_active"] or not account["posting_allowed"] or account["account_type"] != expected:
                raise HTTPException(status_code=422, detail=f"Choose an active posting {expected} account for {field}.")
    row = (await session.execute(text("""INSERT INTO rhv.finance_product_category_account
        (product_category_id,revenue_account_id,expense_account_id,inventory_account_id,updated_by)
        VALUES (:category,:revenue,:expense,:inventory,:actor)
        ON CONFLICT(product_category_id) DO UPDATE SET revenue_account_id=EXCLUDED.revenue_account_id,
            expense_account_id=EXCLUDED.expense_account_id,inventory_account_id=EXCLUDED.inventory_account_id,
            updated_by=EXCLUDED.updated_by,updated_at=now()
        RETURNING product_category_id,revenue_account_id,expense_account_id,inventory_account_id"""), {
            "category": category_id, "revenue": payload.revenue_account_id,
            "expense": payload.expense_account_id, "inventory": payload.inventory_account_id,
            "actor": user.id,
        })).mappings().one()
    await write_audit_log(session, user.id, "finance_product_category_account.updated", "product_category",
                          category_id, {"category_name": category["name"]})
    await session.commit()
    return dict(row) | {"category_name": category["name"]}


@router.get("/finance/journals", summary="Search journal entries")
async def list_journals(user: SignedInUser, session: DbSession,
                        status: str | None = None, date_from: date | None = None, date_to: date | None = None,
                        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    await require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=200)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""SELECT j.id,j.reference,j.description,j.entry_date,j.status,
        j.finance_period_id,p.name AS period_name,j.source_type,j.source_id,j.created_at,j.posted_at,
        coalesce(sum(l.debit),0) AS total_debit,coalesce(sum(l.credit),0) AS total_credit
        FROM rhv.journal_entry j JOIN rhv.finance_period p ON p.id=j.finance_period_id
        LEFT JOIN rhv.journal_line l ON l.journal_entry_id=j.id
        WHERE (CAST(:status AS text) IS NULL OR j.status=CAST(:status AS text))
        AND (CAST(:from_date AS date) IS NULL OR j.entry_date>=CAST(:from_date AS date))
        AND (CAST(:to_date AS date) IS NULL OR j.entry_date<=CAST(:to_date AS date))
        GROUP BY j.id,p.name ORDER BY j.entry_date DESC,j.created_at DESC
        LIMIT :limit OFFSET :offset"""), {"status": status, "from_date": date_from, "to_date": date_to,
                                                "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.post("/finance/journals", status_code=201, summary="Create a balanced draft journal entry")
async def create_journal(payload: JournalCreate, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.manage")
    await _period_is_open(session, payload.finance_period_id, payload.entry_date)
    await _validate_accounts(session, payload.lines)
    await _validate_line_dimensions(session, payload.lines)
    try:
        row = (await session.execute(text("""INSERT INTO rhv.journal_entry
            (reference,description,entry_date,finance_period_id,source_type,source_id,idempotency_key,created_by)
            VALUES (:reference,:description,:entry_date,:period,:source_type,:source_id,:idempotency_key,:actor)
            RETURNING id"""), {
                "reference": payload.reference.strip(), "description": payload.description.strip(),
                "entry_date": payload.entry_date, "period": payload.finance_period_id,
                "source_type": payload.source_type, "source_id": payload.source_id,
                "idempotency_key": payload.idempotency_key, "actor": user.id,
            })).mappings().one()
        await _insert_lines(session, row["id"], payload.lines)
        await write_audit_log(session, user.id, "journal_entry.created", "journal_entry", row["id"],
                              {"reference": payload.reference, "status": "draft"})
        await session.commit()
        return await _entry_with_lines(session, row["id"])
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="The journal reference or idempotency key is already in use.") from exc


@router.get("/finance/journals/{entry_id}", summary="View a journal entry and its lines")
async def get_journal(entry_id: UUID, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.read")
    entry = await _entry_with_lines(session, entry_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Journal entry not found.")
    return entry


@router.patch("/finance/journals/{entry_id}", summary="Replace the lines on a draft journal entry")
async def patch_journal(entry_id: UUID, payload: JournalPatch, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.manage")
    entry = (await session.execute(text("SELECT status FROM rhv.journal_entry WHERE id=:id FOR UPDATE"),
                                   {"id": entry_id})).mappings().first()
    if not entry:
        raise HTTPException(status_code=404, detail="Journal entry not found.")
    if entry["status"] != "draft":
        raise HTTPException(status_code=409, detail="Posted journal entries cannot be edited. Create a reversal instead.")
    await _period_is_open(session, payload.finance_period_id, payload.entry_date)
    await _validate_accounts(session, payload.lines)
    await _validate_line_dimensions(session, payload.lines)
    try:
        await session.execute(text("DELETE FROM rhv.journal_line WHERE journal_entry_id=:id"), {"id": entry_id})
        await session.execute(text("""UPDATE rhv.journal_entry SET reference=:reference,description=:description,
            entry_date=:entry_date,finance_period_id=:period WHERE id=:id"""), {
                "reference": payload.reference.strip(), "description": payload.description.strip(),
                "entry_date": payload.entry_date, "period": payload.finance_period_id, "id": entry_id,
            })
        await _insert_lines(session, entry_id, payload.lines)
        await write_audit_log(session, user.id, "journal_entry.updated", "journal_entry", entry_id,
                              {"reference": payload.reference})
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="The journal reference is already in use.") from exc
    return await _entry_with_lines(session, entry_id)


@router.post("/finance/journals/{entry_id}/post", summary="Post a balanced journal entry")
async def post_journal(entry_id: UUID, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.manage")
    entry = (await session.execute(text("""SELECT id,status,entry_date,finance_period_id
        FROM rhv.journal_entry WHERE id=:id FOR UPDATE"""), {"id": entry_id})).mappings().first()
    if not entry:
        raise HTTPException(status_code=404, detail="Journal entry not found.")
    if entry["status"] == "posted":
        await session.commit()
        return await _entry_with_lines(session, entry_id)
    await _period_is_open(session, entry["finance_period_id"], entry["entry_date"])
    totals = (await session.execute(text("""SELECT count(*) line_count,coalesce(sum(debit),0) debit,
        coalesce(sum(credit),0) credit FROM rhv.journal_line WHERE journal_entry_id=:id"""),
        {"id": entry_id})).mappings().one()
    if totals["line_count"] < 2 or totals["debit"] <= 0 or totals["debit"] != totals["credit"]:
        raise HTTPException(status_code=409, detail="This journal needs at least two lines with equal debit and credit totals.")
    await session.execute(text("""UPDATE rhv.journal_entry SET status='posted',posted_by=:actor,posted_at=now()
        WHERE id=:id"""), {"actor": user.id, "id": entry_id})
    await write_audit_log(session, user.id, "journal_entry.posted", "journal_entry", entry_id,
                          {"debit": str(totals["debit"]), "credit": str(totals["credit"])})
    await session.commit()
    return await _entry_with_lines(session, entry_id)


@router.post("/finance/journals/{entry_id}/reverse", status_code=201,
             summary="Create and post an equal and opposite journal entry")
async def reverse_journal(entry_id: UUID, payload: JournalReversal, user: SignedInUser, session: DbSession):
    await require(session, user, "finance.manage")
    original = (await session.execute(text("""SELECT * FROM rhv.journal_entry WHERE id=:id FOR UPDATE"""),
                                      {"id": entry_id})).mappings().first()
    if not original:
        raise HTTPException(status_code=404, detail="Journal entry not found.")
    if original["status"] != "posted":
        raise HTTPException(status_code=409, detail="Only a posted journal entry can be reversed.")
    prior = await session.execute(text("SELECT id FROM rhv.journal_entry WHERE reversal_of_id=:id"), {"id": entry_id})
    if prior.first():
        raise HTTPException(status_code=409, detail="This journal entry already has a reversal.")
    await _period_is_open(session, payload.finance_period_id, payload.entry_date)
    source_lines = (await session.execute(text("""SELECT account_id,description,debit,credit
        FROM rhv.journal_line WHERE journal_entry_id=:id ORDER BY line_no"""), {"id": entry_id})).mappings().all()
    try:
        reversal_id = (await session.execute(text("""INSERT INTO rhv.journal_entry
            (reference,description,entry_date,finance_period_id,source_type,source_id,reversal_of_id,created_by)
            VALUES (:reference,:description,:entry_date,:period,'journal_reversal',:source,:original,:actor)
            RETURNING id"""), {
                "reference": payload.reference.strip(), "description": payload.description.strip(),
                "entry_date": payload.entry_date, "period": payload.finance_period_id,
                "source": entry_id, "original": entry_id, "actor": user.id,
            })).scalar_one()
        reversal_lines = [type("Line", (), {"account_id": line["account_id"],
            "description": line["description"], "debit": line["credit"], "credit": line["debit"]})
            for line in source_lines]
        await _insert_lines(session, reversal_id, reversal_lines)
        total = sum((line["debit"] for line in source_lines), Decimal("0"))
        await session.execute(text("""UPDATE rhv.journal_entry SET status='posted',posted_by=:actor,posted_at=now()
            WHERE id=:id"""), {"actor": user.id, "id": reversal_id})
        await write_audit_log(session, user.id, "journal_entry.reversed", "journal_entry", reversal_id,
                              {"reverses": str(entry_id), "reason": payload.description, "total": str(total)})
        await session.commit()
        return await _entry_with_lines(session, reversal_id)
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail="The reversal reference is already in use or this entry was already reversed.") from exc


@router.get("/finance/reports/trial-balance", summary="Show debit and credit balances by account")
async def trial_balance(user: SignedInUser, session: DbSession,
                        date_from: date | None = None, date_to: date | None = None):
    await require(session, user, "finance.read")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""WITH totals AS (
        SELECT a.id,a.code,a.name,a.account_type,
            coalesce(sum(CASE WHEN j.id IS NOT NULL THEN l.debit ELSE 0 END),0) debit,
            coalesce(sum(CASE WHEN j.id IS NOT NULL THEN l.credit ELSE 0 END),0) credit
        FROM rhv.accounting_account a LEFT JOIN rhv.journal_line l ON l.account_id=a.id
        LEFT JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
            AND (CAST(:from_date AS date) IS NULL OR j.entry_date>=CAST(:from_date AS date))
            AND (CAST(:to_date AS date) IS NULL OR j.entry_date<=CAST(:to_date AS date))
        GROUP BY a.id,a.code,a.name,a.account_type)
        SELECT id,code,name,account_type,debit,credit,
            greatest(debit-credit,0) AS debit_balance,
            greatest(credit-debit,0) AS credit_balance,
            CASE WHEN account_type IN ('asset','expense') THEN debit-credit
                 ELSE credit-debit END AS normal_balance
        FROM totals ORDER BY code"""), {"from_date": date_from, "to_date": date_to})
    items = [dict(row) for row in rows.mappings() if row["normal_balance"] != 0]
    return {"items": items,
            "total_debits": sum((row["debit_balance"] for row in items), Decimal("0")),
            "total_credits": sum((row["credit_balance"] for row in items), Decimal("0")),
            "date_from": date_from, "date_to": date_to}


@router.get("/finance/reports/general-ledger/{account_id}", summary="Show posted journal activity for an account")
async def general_ledger(account_id: UUID, user: SignedInUser, session: DbSession,
                         date_from: date | None = None, date_to: date | None = None,
                         limit: int = Query(200, ge=1, le=500), offset: int = Query(0, ge=0)):
    await require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=500)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    account = (await session.execute(text("SELECT id,code,name,account_type FROM rhv.accounting_account WHERE id=:id"),
                                     {"id": account_id})).mappings().first()
    if not account:
        raise HTTPException(status_code=404, detail="Account not found.")
    sign = "1" if account["account_type"] in ("asset", "expense") else "-1"
    rows = await session.execute(text(f"""WITH activity AS (
        SELECT j.id entry_id,j.reference,j.description entry_description,j.entry_date,j.status,
            l.id line_id,l.line_no,l.description line_description,l.debit,l.credit,
            sum(({sign})*(l.debit-l.credit)) OVER (ORDER BY j.entry_date,j.created_at,j.id,l.line_no
                ROWS UNBOUNDED PRECEDING) AS running_balance
        FROM rhv.journal_line l JOIN rhv.journal_entry j ON j.id=l.journal_entry_id
        WHERE l.account_id=:account AND j.status='posted'
            AND (CAST(:to_date AS date) IS NULL OR j.entry_date<=CAST(:to_date AS date)))
        SELECT * FROM activity WHERE (CAST(:from_date AS date) IS NULL OR entry_date>=CAST(:from_date AS date))
        ORDER BY entry_date,entry_id,line_no LIMIT :limit OFFSET :offset"""), {
            "account": account_id, "from_date": date_from, "to_date": date_to,
            "limit": limit, "offset": offset,
        })
    opening = Decimal("0")
    if date_from:
        opening = (await session.execute(text(f"""SELECT coalesce(sum(({sign})*(l.debit-l.credit)),0)
            FROM rhv.journal_line l JOIN rhv.journal_entry j ON j.id=l.journal_entry_id
            WHERE l.account_id=:account AND j.status='posted' AND j.entry_date<:from_date"""),
            {"account": account_id, "from_date": date_from})).scalar_one()
    return {"account": dict(account), "opening_balance": opening,
            "items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.get("/finance/reports/general-ledger", summary="Show posted journal activity for all accounts")
async def general_ledger_all_accounts(user: SignedInUser, session: DbSession,
                                      date_from: date | None = None, date_to: date | None = None,
                                      limit: int = Query(500, ge=1, le=1000),
                                      offset: int = Query(0, ge=0)):
    await require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=1000)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""WITH opening AS (
        SELECT l.account_id,
            sum(CASE WHEN a.account_type IN ('asset','expense') THEN l.debit-l.credit ELSE l.credit-l.debit END) AS balance
        FROM rhv.journal_line l
        JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
        JOIN rhv.accounting_account a ON a.id=l.account_id
        WHERE CAST(:from_date AS date) IS NOT NULL AND j.entry_date<CAST(:from_date AS date)
        GROUP BY l.account_id
    ), activity AS (
        SELECT a.id AS account_id,a.code AS account_code,a.name AS account_name,a.account_type,
            j.id AS entry_id,j.reference,j.description AS entry_description,j.entry_date,
            l.id AS line_id,l.line_no,l.description AS line_description,l.debit,l.credit,
            coalesce(o.balance,0)+sum(CASE WHEN a.account_type IN ('asset','expense')
                THEN l.debit-l.credit ELSE l.credit-l.debit END)
                OVER (PARTITION BY a.id ORDER BY j.entry_date,j.created_at,j.id,l.line_no
                      ROWS UNBOUNDED PRECEDING) AS running_balance
        FROM rhv.journal_line l
        JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
        JOIN rhv.accounting_account a ON a.id=l.account_id
        LEFT JOIN opening o ON o.account_id=a.id
        WHERE CAST(:to_date AS date) IS NULL OR j.entry_date<=CAST(:to_date AS date)
    )
    SELECT * FROM activity
    WHERE CAST(:from_date AS date) IS NULL OR entry_date>=CAST(:from_date AS date)
    ORDER BY account_code,entry_date,entry_id,line_no LIMIT :limit OFFSET :offset"""), {
        "from_date": date_from, "to_date": date_to, "limit": limit, "offset": offset,
    })
    opening_rows = await session.execute(text("""SELECT a.id AS account_id,a.code AS account_code,a.name AS account_name,
        sum(CASE WHEN a.account_type IN ('asset','expense') THEN l.debit-l.credit ELSE l.credit-l.debit END) AS opening_balance
        FROM rhv.journal_line l JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
        JOIN rhv.accounting_account a ON a.id=l.account_id
        WHERE CAST(:from_date AS date) IS NOT NULL AND j.entry_date<CAST(:from_date AS date)
        GROUP BY a.id,a.code,a.name HAVING sum(CASE WHEN a.account_type IN ('asset','expense')
            THEN l.debit-l.credit ELSE l.credit-l.debit END)<>0 ORDER BY a.code"""),
        {"from_date": date_from})
    return {"account": None, "opening_balances": [dict(row) for row in opening_rows.mappings()],
            "items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.get("/finance/reports/department-ledger/{department_id}", summary="Trace posted accounting activity for one department")
async def department_ledger(department_id: UUID, user: SignedInUser, session: DbSession,
                            date_from: date | None = None, date_to: date | None = None,
                            limit: int = Query(200, ge=1, le=500), offset: int = Query(0, ge=0)):
    await require(session, user, "finance.read")
    Page(limit, offset).validate(maximum=500)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    department = (await session.execute(text("SELECT id,code,name FROM rhv.department WHERE id=:id AND is_active"),
                                        {"id": department_id})).mappings().first()
    if not department:
        raise HTTPException(status_code=404, detail="Department not found or inactive.")
    rows = await session.execute(text("""WITH opening AS (
        SELECT l.account_id,
            sum(CASE WHEN a.account_type IN ('asset','expense') THEN l.debit-l.credit ELSE l.credit-l.debit END) balance
        FROM rhv.journal_line l JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
        JOIN rhv.accounting_account a ON a.id=l.account_id
        WHERE l.department_id=:department AND CAST(:from_date AS date) IS NOT NULL
          AND j.entry_date<CAST(:from_date AS date)
        GROUP BY l.account_id
    ), activity AS (
        SELECT j.id AS entry_id,j.reference,j.description AS entry_description,j.entry_date,
            l.id AS line_id,l.line_no,l.description,l.account_id,a.code AS account_code,a.name AS account_name,a.account_type,
            l.debit,l.credit,l.partner_type,l.partner_id,
            CASE WHEN l.partner_type='supplier' THEN s.name ELSE c.display_name END AS partner_name,
            coalesce(o.balance,0)+sum(CASE WHEN a.account_type IN ('asset','expense')
                THEN l.debit-l.credit ELSE l.credit-l.debit END)
                OVER (PARTITION BY a.id ORDER BY j.entry_date,j.created_at,j.id,l.line_no ROWS UNBOUNDED PRECEDING) running_balance,
            coalesce((SELECT jsonb_object_agg(x.dimension_key,x.shares) FROM (
                SELECT ad.dimension_key,jsonb_agg(jsonb_build_object('code',aa.code,'name',aa.name,'percentage',ad.percentage)
                    ORDER BY aa.code) shares
                FROM rhv.journal_line_analytic_distribution ad
                JOIN rhv.finance_analytic_account aa ON aa.id=ad.analytic_account_id
                WHERE ad.journal_line_id=l.id GROUP BY ad.dimension_key
            ) x),'{}'::jsonb) analytic_distribution
        FROM rhv.journal_line l JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
        JOIN rhv.accounting_account a ON a.id=l.account_id
        LEFT JOIN opening o ON o.account_id=l.account_id
        LEFT JOIN rhv.supplier s ON l.partner_type='supplier' AND s.id=l.partner_id
        LEFT JOIN rhv.finance_customer c ON l.partner_type='customer' AND c.id=l.partner_id
        WHERE l.department_id=:department
          AND (CAST(:from_date AS date) IS NULL OR j.entry_date>=CAST(:from_date AS date))
          AND (CAST(:to_date AS date) IS NULL OR j.entry_date<=CAST(:to_date AS date))
    )
    SELECT * FROM activity WHERE CAST(:from_date AS date) IS NULL OR entry_date>=CAST(:from_date AS date)
    ORDER BY entry_date,account_code,entry_id,line_no LIMIT :limit OFFSET :offset"""), {
        "department": department_id, "from_date": date_from, "to_date": date_to, "limit": limit, "offset": offset,
    })
    balances = await session.execute(text("""SELECT a.id AS account_id,a.code AS account_code,a.name AS account_name,
        coalesce(sum(l.debit),0) total_debit,coalesce(sum(l.credit),0) total_credit
        FROM rhv.journal_line l JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
        JOIN rhv.accounting_account a ON a.id=l.account_id
        WHERE l.department_id=:department
          AND (CAST(:from_date AS date) IS NULL OR j.entry_date>=CAST(:from_date AS date))
          AND (CAST(:to_date AS date) IS NULL OR j.entry_date<=CAST(:to_date AS date))
        GROUP BY a.id,a.code,a.name ORDER BY a.code"""), {
        "department": department_id, "from_date": date_from, "to_date": date_to,
    })
    return {"department": dict(department), "date_from": date_from, "date_to": date_to,
            "items": [dict(row) for row in rows.mappings()],
            "account_totals": [dict(row) for row in balances.mappings()], "limit": limit, "offset": offset}


@router.get("/finance/reports/profit-loss", summary="Show income and expenses from posted journals")
async def profit_loss(user: SignedInUser, session: DbSession,
                      date_from: date, date_to: date):
    await require(session, user, "finance.read")
    if date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""SELECT a.id,a.code,a.name,a.account_type,
        CASE WHEN a.account_type='revenue' THEN coalesce(sum(CASE WHEN j.id IS NOT NULL THEN l.credit-l.debit ELSE 0 END),0)
             ELSE coalesce(sum(CASE WHEN j.id IS NOT NULL THEN l.debit-l.credit ELSE 0 END),0) END AS amount
        FROM rhv.accounting_account a LEFT JOIN rhv.journal_line l ON l.account_id=a.id
        LEFT JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted'
            AND j.entry_date BETWEEN :from_date AND :to_date
        WHERE a.account_type IN ('revenue','expense')
        GROUP BY a.id,a.code,a.name,a.account_type ORDER BY a.account_type,a.code"""),
        {"from_date": date_from, "to_date": date_to})
    items = [dict(row) for row in rows.mappings() if row["amount"] != 0]
    revenue = sum((row["amount"] for row in items if row["account_type"] == "revenue"), Decimal("0"))
    expenses = sum((row["amount"] for row in items if row["account_type"] == "expense"), Decimal("0"))
    return {"date_from": date_from, "date_to": date_to, "revenue": revenue,
            "expenses": expenses, "net_income": revenue-expenses, "items": items}


@router.get("/finance/reports/balance-sheet", summary="Show asset, liability and equity balances")
async def balance_sheet(user: SignedInUser, session: DbSession, as_of: date):
    await require(session, user, "finance.read")
    rows = await session.execute(text("""SELECT a.id,a.code,a.name,a.account_type,
        CASE WHEN a.account_type='asset' THEN coalesce(sum(CASE WHEN j.id IS NOT NULL THEN l.debit-l.credit ELSE 0 END),0)
             ELSE coalesce(sum(CASE WHEN j.id IS NOT NULL THEN l.credit-l.debit ELSE 0 END),0) END AS amount
        FROM rhv.accounting_account a LEFT JOIN rhv.journal_line l ON l.account_id=a.id
        LEFT JOIN rhv.journal_entry j ON j.id=l.journal_entry_id AND j.status='posted' AND j.entry_date<=:as_of
        WHERE a.account_type IN ('asset','liability','equity')
        GROUP BY a.id,a.code,a.name,a.account_type ORDER BY a.account_type,a.code"""), {"as_of": as_of})
    items = [dict(row) for row in rows.mappings() if row["amount"] != 0]
    income = (await session.execute(text("""SELECT coalesce(sum(CASE WHEN a.account_type='revenue'
            THEN l.credit-l.debit ELSE l.debit-l.credit END),0)
        FROM rhv.journal_line l JOIN rhv.accounting_account a ON a.id=l.account_id
        JOIN rhv.journal_entry j ON j.id=l.journal_entry_id
        WHERE j.status='posted' AND j.entry_date<=:as_of AND a.account_type IN ('revenue','expense')"""),
        {"as_of": as_of})).scalar_one()
    assets = sum((row["amount"] for row in items if row["account_type"] == "asset"), Decimal("0"))
    liabilities = sum((row["amount"] for row in items if row["account_type"] == "liability"), Decimal("0"))
    equity = sum((row["amount"] for row in items if row["account_type"] == "equity"), Decimal("0"))
    return {"as_of": as_of, "assets": assets, "liabilities": liabilities,
            "equity_accounts": equity, "current_earnings": income,
            "total_liabilities_and_equity": liabilities+equity+income,
            "balanced": assets == liabilities+equity+income, "items": items}


@router.get("/finance/reports/cash-flow", summary="Summarise posted cash movements by account classification")
async def cash_flow(user: SignedInUser, session: DbSession, date_from: date, date_to: date):
    await require(session, user, "finance.read")
    if date_from > date_to:
        raise HTTPException(status_code=422, detail="Start date must be on or before end date.")
    rows = await session.execute(text("""WITH cash_entries AS (
        SELECT j.id,j.reference,j.entry_date,j.description,
            sum(cl.debit) cash_in,sum(cl.credit) cash_out,count(DISTINCT ca.id) cash_account_count
        FROM rhv.journal_entry j JOIN rhv.journal_line cl ON cl.journal_entry_id=j.id
        JOIN rhv.accounting_account ca ON ca.id=cl.account_id AND ca.is_cash_account
        WHERE j.status='posted' AND j.entry_date BETWEEN :from_date AND :to_date
        GROUP BY j.id,j.reference,j.entry_date,j.description
        HAVING count(DISTINCT ca.id)=1
    ), counterpart_totals AS (
        SELECT c.id,c.reference,c.entry_date,c.description,c.cash_in,c.cash_out,
            a.cash_flow_class,
            sum(CASE WHEN c.cash_in>c.cash_out THEN l.credit ELSE l.debit END) counterpart_amount
        FROM cash_entries c JOIN rhv.journal_line l ON l.journal_entry_id=c.id
        JOIN rhv.accounting_account a ON a.id=l.account_id AND NOT a.is_cash_account
        WHERE a.cash_flow_class<>'non_cash'
        GROUP BY c.id,c.reference,c.entry_date,c.description,c.cash_in,c.cash_out,a.cash_flow_class
    ), allocations AS (
        SELECT *,counterpart_amount/nullif(sum(counterpart_amount) OVER(PARTITION BY id),0) AS share
        FROM counterpart_totals
    )
    SELECT cash_flow_class,
        coalesce(sum(greatest(cash_in-cash_out,0)*share),0) AS inflows,
        coalesce(sum(greatest(cash_out-cash_in,0)*share),0) AS outflows
    FROM allocations GROUP BY cash_flow_class ORDER BY cash_flow_class"""),
        {"from_date": date_from, "to_date": date_to})
    items = [dict(row) for row in rows.mappings()]
    total_in = sum((row["inflows"] for row in items), Decimal("0"))
    total_out = sum((row["outflows"] for row in items), Decimal("0"))
    return {"date_from": date_from, "date_to": date_to, "classification_basis": "Account cash-flow class",
            "items": items, "total_inflows": total_in, "total_outflows": total_out,
            "net_cash_movement": total_in-total_out}
