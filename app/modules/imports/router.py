import csv
import hashlib
import io
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import (CurrentUser, get_current_user, get_permission_location_scope,
    user_can_use_location, user_has_permission)
from app.core.pagination import Page
from app.core.services import create_document_number, record_correction, write_audit_log
from app.db.session import get_db_session
from app.modules.inventory.schemas import MovementCreate, MovementLineInput
from app.modules.inventory.service import create_movement, post_movement
from app.modules.finance.posting import (post_expense_entry, post_pharmacy_cost_split, post_revenue_entry,
    reverse_auto_journal)
from app.modules.organisation.schemas import EmployeeCreate
from app.modules.workflows.service import start_workflow_for_trigger

router = APIRouter()
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
SignedInUser = Annotated[CurrentUser, Depends(get_current_user)]

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_ROWS = 5000
FINANCE_CATEGORY_REVIEW = "Choose an account category for this new transaction description."
OPERATION_PERMISSIONS = {
    "hr.employees": ("employees.manage", "Upload employee records"),
    "store.stock_count": ("inventory.adjustments.manage", "Upload a stock count"),
    "finance.revenue": ("finance.manage", "Upload revenue records"),
    "finance.expenses": ("finance.manage", "Upload expense records"),
    "pharmacy.daily_dispensing": ("pharmacy.manage", "Upload daily dispensing records"),
}
TEMPLATES: dict[str, tuple[str, list[str], list[dict[str, str]]]] = {
    "hr.employees": (
        "Employee list", ["employee_no", "first_name", "last_name", "email", "phone",
                          "department_id", "supervisor_employee_id", "employee_category", "hired_on"],
        [{"employee_no": "EMP-001", "first_name": "Amina", "last_name": "Example",
          "email": "amina@example.org", "phone": "", "department_id": "", 
          "supervisor_employee_id": "", "employee_category": "Nursing", "hired_on": "2026-01-15"}],
    ),
    "store.stock_count": (
        "Store stock count", ["product_sku", "batch_no", "counted_qty"],
        [{"product_sku": "MED-001", "batch_no": "BATCH-001", "counted_qty": "24"}],
    ),
    "finance.revenue": (
        "Finance revenue", ["revenue_head", "service_type", "revenue_source", "amount", "date", "description"],
        [{"revenue_head": "A&E", "service_type": "outpatient", "revenue_source": "bank",
          "amount": "12500.00", "date": "2026-01-15", "description": "Daily clinic revenue"}],
    ),
    "finance.expenses": (
        "Finance expenses", ["description", "amount", "date"],
        [{"description": "Clinical supplies expense", "amount": "12500.00", "date": "2026-01-15"}],
    ),
    "pharmacy.daily_dispensing": (
        "Pharmacy daily dispensing", ["product_sku", "batch_no", "sold_qty", "ward_qty",
                                      "patient_pid", "ward_name", "sale_unit_price"],
        [{"product_sku": "MED-001", "batch_no": "BATCH-001", "sold_qty": "2",
          "ward_qty": "3", "patient_pid": "PID-001", "ward_name": "Medical Ward",
          "sale_unit_price": "250.00"}],
    ),
}
LOCATION_OPERATIONS = {"store.stock_count", "pharmacy.daily_dispensing"}


class FinanceImportCategoryChoice(BaseModel):
    category_key: str = Field(min_length=1, max_length=100)
    row_number: int | None = Field(default=None, ge=2)
    apply_to_all_unmapped: bool = False
    remember_for_future: bool = True


async def _can_access_operation(session: AsyncSession, user: CurrentUser, operation: str,
                                location_id: UUID | None = None) -> bool:
    permission = OPERATION_PERMISSIONS[operation][0]
    if operation in LOCATION_OPERATIONS:
        if location_id is not None:
            return await user_can_use_location(session, user.id, permission, location_id)
        scope = await get_permission_location_scope(session, user.id, permission)
        return scope is None or bool(scope)
    return await user_has_permission(session, user.id, permission)


def _header(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _parse_file(filename: str, content: bytes) -> list[dict[str, Any]]:
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    try:
        if suffix == "csv":
            text_content = content.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text_content))
            if not reader.fieldnames:
                raise ValueError("The file needs a header row with column names.")
            headers = [_header(name) for name in reader.fieldnames]
            if not all(headers) or len(set(headers)) != len(headers):
                raise ValueError("Column names must be present and unique.")
            rows = [{headers[i]: value for i, value in enumerate(row.values())}
                    for row in reader if any(value not in (None, "") for value in row.values())]
        elif suffix in {"xlsx", "xlsm"}:
            from openpyxl import load_workbook

            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            sheet = workbook.active
            values = sheet.iter_rows(values_only=True)
            first = next(values, None)
            if not first:
                raise ValueError("The spreadsheet is empty.")
            headers = [_header(name) for name in first]
            if not all(headers) or len(set(headers)) != len(headers):
                raise ValueError("Column names must be present and unique.")
            rows = []
            for values_row in values:
                if not any(value not in (None, "") for value in values_row):
                    continue
                row = {}
                for index, key in enumerate(headers):
                    value = values_row[index] if index < len(values_row) else None
                    if isinstance(value, datetime):
                        value = value.date().isoformat()
                    elif isinstance(value, date):
                        value = value.isoformat()
                    row[key] = value
                rows.append(row)
            workbook.close()
        else:
            raise ValueError("Choose an Excel (.xlsx) or CSV (.csv) file.")
    except (UnicodeDecodeError, csv.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"We could not read this file: {exc}") from exc
    except Exception as exc:
        # Keep spreadsheet parser internals out of user-facing errors.
        if suffix in {"xlsx", "xlsm"}:
            raise HTTPException(status_code=422, detail="We could not read this Excel file. Check that it opens correctly and try again.") from exc
        raise
    if not rows:
        raise HTTPException(status_code=422, detail="The file has a header but no data rows.")
    if len(rows) > MAX_ROWS:
        raise HTTPException(status_code=413, detail=f"Upload no more than {MAX_ROWS} rows at a time.")
    return rows


def _decimal(value: Any, *, allow_zero: bool = False) -> Decimal:
    number = Decimal(str(value).strip())
    if not number.is_finite() or number < 0 or (not allow_zero and number == 0):
        raise InvalidOperation
    return number


def _json(value: Any) -> str:
    return json.dumps(value, default=str)


def _description_key(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


async def _resolve_finance_import_category(session: AsyncSession, entry_kind: str,
                                           description: str, supplied: Any,
                                           errors: list[str]) -> str | None:
    category = str(supplied or "").strip().casefold()
    if category:
        exists = await session.scalar(text("""SELECT EXISTS(SELECT 1 FROM rhv.finance_category_account
            WHERE entry_kind=:kind AND lower(category_key)=:category AND is_active)"""),
            {"kind": entry_kind, "category": category})
        if not exists:
            errors.append(f"The category '{category}' is not mapped to an active {entry_kind} account.")
            return None
        return category

    category = await session.scalar(text("""SELECT r.category_key
        FROM rhv.finance_import_description_rule r
        JOIN rhv.finance_category_account c ON c.entry_kind=r.entry_kind
          AND lower(c.category_key)=lower(r.category_key) AND c.is_active
        WHERE r.entry_kind=:kind AND r.description_key=:description AND r.is_active"""),
        {"kind": entry_kind, "description": _description_key(description)})
    if category:
        return category
    errors.append(FINANCE_CATEGORY_REVIEW)
    return None


async def _validate_row(operation: str, raw: dict[str, Any], session: AsyncSession,
                        location_id: UUID | None) -> tuple[dict[str, Any] | None, list[str]]:
    errors: list[str] = []
    try:
        if operation == "hr.employees":
            employee_data = dict(raw)
            for field in ("email", "phone", "department_id", "supervisor_employee_id", "employee_category", "hired_on"):
                if employee_data.get(field) == "" or employee_data.get(field) is None:
                    employee_data[field] = None
            employee = EmployeeCreate.model_validate(employee_data)
            data = employee.model_dump(mode="json")
            matched = (await session.execute(text("SELECT id FROM rhv.employee WHERE employee_no=:number"),
                {"number": employee.employee_no.strip()})).scalar_one_or_none()
            email_conflict = await session.execute(text("""SELECT EXISTS(SELECT 1 FROM rhv.employee WHERE
                :email IS NOT NULL AND lower(email)=lower(:email) AND id IS DISTINCT FROM :matched)"""),
                {"email": str(employee.email) if employee.email else None, "matched": matched})
            if email_conflict.scalar_one():
                errors.append("This email address is already used by a different employee.")
            if employee.department_id and not (await session.execute(text(
                "SELECT 1 FROM rhv.department WHERE id=:id AND is_active"), {"id": employee.department_id})).first():
                errors.append("The department was not found or is inactive.")
            if employee.supervisor_employee_id and not (await session.execute(text(
                "SELECT 1 FROM rhv.employee WHERE id=:id AND is_active"), {"id": employee.supervisor_employee_id})).first():
                errors.append("The supervisor was not found or is inactive.")
            data["matched_employee_id"] = str(matched) if matched else None
            return data, errors

        if operation == "store.stock_count":
            if location_id is None:
                return None, ["Choose the storage location for this count."]
            sku = str(raw.get("product_sku") or "").strip()
            if not sku:
                return None, ["Enter a product SKU."]
            quantity = _decimal(raw.get("counted_qty"), allow_zero=True)
            product = (await session.execute(text("SELECT id,name FROM rhv.product WHERE sku=:sku AND is_active AND is_stockable"),
                {"sku": sku})).mappings().first()
            if not product:
                errors.append(f"Product SKU {sku} was not found or is not stockable.")
                return None, errors
            batch_no = str(raw.get("batch_no") or "").strip() or None
            batch_id = None
            if batch_no:
                batch_id = (await session.execute(text("SELECT id FROM rhv.stock_batch WHERE product_id=:product AND batch_no=:batch"),
                    {"product": product["id"], "batch": batch_no})).scalar_one_or_none()
                if batch_id is None:
                    errors.append(f"Batch {batch_no} was not found for {sku}.")
            return {"product_id": str(product["id"]), "product_name": product["name"],
                    "batch_id": str(batch_id) if batch_id else None, "batch_no": batch_no,
                    "counted_qty": str(quantity)}, errors

        if operation == "finance.revenue":
            description = str(raw.get("description") or "").strip()
            amount = _decimal(raw.get("amount"))
            recognized_on = date.fromisoformat(str(raw.get("date") or raw.get("recognized_on") or ""))
            department_id = str(raw.get("department_id") or "").strip() or None
            department_record = None
            revenue_head = str(raw.get("revenue_head") or raw.get("revenuehead") or "").strip()
            if raw.get("_department_revenue_format") and not revenue_head:
                errors.append("Enter the revenue head (department name or code).")
            if revenue_head:
                department = (await session.execute(text("""SELECT id,code,name FROM rhv.department
                    WHERE is_active AND (lower(code)=lower(:head) OR lower(name)=lower(:head)) ORDER BY id LIMIT 2"""),
                    {"head": revenue_head})).mappings().all()
                if len(department) != 1:
                    errors.append(f"Revenue head '{revenue_head}' did not match exactly one active department.")
                else:
                    department_record = department[0]
                    department_id = str(department_record["id"])
            if department_id:
                department_id = str(UUID(department_id))
                department_record = (await session.execute(text("SELECT id,code,name FROM rhv.department WHERE id=:id AND is_active"),
                    {"id": department_id})).mappings().first()
                if not department_record:
                    errors.append("The department was not found or is inactive.")
            service_key = _header(raw.get("service_type") or raw.get("patient_type") or "general") or "general"
            source_raw = _header(raw.get("revenue_source") or raw.get("source") or "")
            revenue_source = source_raw if source_raw in {"cash", "bank"} else "credit"
            if revenue_head and revenue_source == "credit":
                errors.append("Choose Cash or Bank as the revenue source.")
            mapped_account = None
            if department_id and department_record:
                mapped_account = (await session.execute(text("""SELECT m.account_id,m.reference_prefix,m.analytic_account_id,
                    a.code AS account_code,d.code AS department_code,d.name AS department_name
                    FROM rhv.finance_department_revenue_account m
                    JOIN rhv.accounting_account a ON a.id=m.account_id
                    JOIN rhv.department d ON d.id=m.department_id
                    WHERE m.department_id=:department AND m.service_key=:service AND m.is_active
                      AND a.is_active AND a.posting_allowed AND a.account_type='revenue'"""),
                    {"department": department_id, "service": service_key})).mappings().first()
                if revenue_head and not mapped_account:
                    errors.append(f"Finance has not mapped {department_record['name']} / {service_key} to a revenue account yet.")
            account_no = str(raw.get("account_no") or raw.get("acc_no") or "").strip()
            if account_no and mapped_account and account_no.casefold() not in {
                    mapped_account["account_code"].casefold(), (department_record["code"] if department_record else "").casefold()}:
                errors.append("The account number does not match the configured department revenue account.")
            analytic_account_id = mapped_account["analytic_account_id"] if mapped_account else None
            patient_type = _header(raw.get("patient_type") or "")
            if patient_type:
                analytic = (await session.execute(text("""SELECT id FROM rhv.finance_analytic_account
                    WHERE dimension_key='patient_type' AND is_active AND (lower(code)=:value OR lower(name)=:value)
                    LIMIT 1"""), {"value": patient_type})).scalar_one_or_none()
                if not analytic:
                    errors.append(f"Patient type '{patient_type}' is not configured in Finance setup.")
                else:
                    analytic_account_id = analytic
            if revenue_head:
                category = str(raw.get("category") or "general").strip().casefold() or "general"
                if not description and department_record:
                    description = f"{department_record['name']} {service_key.replace('_', ' ')} revenue"
            else:
                if department_id:
                    mapped_account = (await session.execute(text("""SELECT m.account_id,m.reference_prefix,m.analytic_account_id
                        FROM rhv.finance_department_revenue_account m JOIN rhv.accounting_account a ON a.id=m.account_id
                        JOIN rhv.department d ON d.id=m.department_id
                        WHERE m.department_id=:department AND m.service_key=:service AND m.is_active AND d.is_active
                          AND a.is_active AND a.posting_allowed AND a.account_type='revenue'"""),
                        {"department": department_id, "service": service_key})).mappings().first()
                    if mapped_account:
                        analytic_account_id = analytic_account_id or mapped_account["analytic_account_id"]
                if mapped_account:
                    category = str(raw.get("category") or "general").strip().casefold() or "general"
                else:
                    category = await _resolve_finance_import_category(session, "revenue", description, raw.get("category"), errors)
            return {"description": description or "Revenue", "amount": str(amount),
                    "recognized_on": recognized_on.isoformat(), "department_id": department_id,
                    "category": category, "service_key": service_key, "revenue_source": revenue_source,
                    "revenue_account_id": str(mapped_account["account_id"]) if mapped_account else None,
                    "reference_prefix": mapped_account["reference_prefix"] if mapped_account else None,
                    "analytic_account_id": str(analytic_account_id) if analytic_account_id else None}, errors

        if operation == "finance.expenses":
            description = str(raw.get("description") or "").strip()
            if not description:
                errors.append("Enter a description.")
            amount = _decimal(raw.get("amount"))
            incurred_on = date.fromisoformat(str(raw.get("date") or raw.get("incurred_on") or ""))
            department_id = str(raw.get("department_id") or "").strip() or None
            if department_id:
                department_id = str(UUID(department_id))
                if not (await session.execute(text("SELECT 1 FROM rhv.department WHERE id=:id AND is_active"),
                    {"id": department_id})).first():
                    errors.append("The department was not found or is inactive.")
            category = await _resolve_finance_import_category(session, "expense", description, raw.get("category"), errors)
            return {"description": description, "amount": str(amount),
                    "incurred_on": incurred_on.isoformat(), "department_id": department_id,
                    "category": category}, errors

        if operation == "pharmacy.daily_dispensing":
            if location_id is None:
                return None, ["Choose the pharmacy location for this upload."]
            sku = str(raw.get("product_sku") or "").strip()
            product = (await session.execute(text("SELECT id,name FROM rhv.product WHERE sku=:sku AND is_active AND is_stockable"),
                {"sku": sku})).mappings().first() if sku else None
            if not product:
                errors.append(f"Product SKU {sku or '(blank)'} was not found or is not stockable.")
                return None, errors
            batch_no = str(raw.get("batch_no") or "").strip() or None
            batch_id = None
            if batch_no:
                batch_id = (await session.execute(text("SELECT id FROM rhv.stock_batch WHERE product_id=:product AND batch_no=:batch"),
                    {"product": product["id"], "batch": batch_no})).scalar_one_or_none()
                if batch_id is None:
                    errors.append(f"Batch {batch_no} was not found for {sku}.")
            sold = _decimal(raw.get("sold_qty") or 0, allow_zero=True)
            ward = _decimal(raw.get("ward_qty") or 0, allow_zero=True)
            patient_pid = str(raw.get("patient_pid") or "").strip() or None
            ward_name = str(raw.get("ward_name") or "").strip() or None
            ward_location_id = None
            if ward > 0 and ward_name:
                matches = (await session.execute(text("""SELECT id,name FROM rhv.storage_location WHERE is_active
                    AND (lower(code)=lower(:ward) OR lower(name)=lower(:ward)) ORDER BY id LIMIT 2"""),
                    {"ward": ward_name})).mappings().all()
                if len(matches) == 1:
                    ward_location_id = str(matches[0]["id"])
                    ward_name = matches[0]["name"]
                elif not matches:
                    errors.append("The ward was not found. Use its active storage-location name or code.")
                else:
                    errors.append("This ward name is ambiguous. Use its unique storage-location code.")
            price_value = raw.get("sale_unit_price")
            price = _decimal(price_value) if price_value not in (None, "") else None
            if sold + ward <= 0:
                errors.append("Enter a sold quantity, a ward quantity, or both.")
            if sold > 0 and not patient_pid:
                errors.append("Enter the patient reference for sold items.")
            if sold > 0 and price is None:
                errors.append("Enter the unit selling price for sold items.")
            if ward > 0 and not ward_name:
                errors.append("Enter the destination ward for ward-supplied items.")
            return {"product_id": str(product["id"]), "product_name": product["name"], "sku": sku,
                    "batch_id": str(batch_id) if batch_id else None, "batch_no": batch_no,
                    "sold_qty": str(sold), "ward_qty": str(ward), "total_qty": str(sold + ward),
                    "patient_pid": patient_pid, "ward_name": ward_name, "ward_location_id": ward_location_id,
                    "sale_unit_price": str(price) if price is not None else None}, errors
    except (ValidationError, ValueError, InvalidOperation, TypeError) as exc:
        if isinstance(exc, ValidationError):
            return None, [err["msg"].replace("Value error, ", "") for err in exc.errors()]
        return None, ["Check that required values, dates and quantities are valid."]
    return None, ["This upload type is not supported."]


@router.get("/imports/templates", summary="See upload templates available to your account")
async def list_templates(user: SignedInUser, session: DbSession):
    result = []
    for key, (name, columns, _) in TEMPLATES.items():
        if await _can_access_operation(session, user, key):
            result.append({"operation_type": key, "name": name, "columns": columns,
                           "download": f"/imports/templates/{key}/download"})
    return {"items": result}


@router.get("/imports/templates/{operation_type}/download", summary="Download a simple upload template")
async def download_template(operation_type: str, user: SignedInUser, session: DbSession):
    template = TEMPLATES.get(operation_type)
    if template is None:
        raise HTTPException(status_code=404, detail="That upload template was not found.")
    if not await _can_access_operation(session, user, operation_type):
        raise HTTPException(status_code=403, detail="You are not allowed to use this upload template.")
    _, columns, _ = template
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=columns)
    writer.writeheader()
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{operation_type.replace(".", "-")}-template.csv"'})


@router.get("/imports/categories/{operation_type}", summary="List mapped categories for a Finance upload")
async def finance_import_categories(operation_type: str, user: SignedInUser, session: DbSession):
    if operation_type not in {"finance.revenue", "finance.expenses"}:
        raise HTTPException(status_code=404, detail="That Finance upload type was not found.")
    if not await _can_access_operation(session, user, operation_type):
        raise HTTPException(status_code=403, detail="You are not allowed to use this Finance upload.")
    entry_kind = "revenue" if operation_type == "finance.revenue" else "expense"
    rows = await session.execute(text("""SELECT c.category_key,a.code AS account_code,a.name AS account_name
        FROM rhv.finance_category_account c JOIN rhv.accounting_account a ON a.id=c.account_id
        WHERE c.entry_kind=:kind AND c.is_active AND a.is_active AND a.posting_allowed
        ORDER BY c.category_key"""), {"kind": entry_kind})
    return {"items": [{"category_key": row["category_key"], "label": row["category_key"].replace("_", " ").title(),
                       "account_code": row["account_code"], "account_name": row["account_name"]}
                      for row in rows.mappings()]}


@router.post("/imports", status_code=201, summary="Upload a file and review what it will do")
async def upload_import(user: SignedInUser, session: DbSession,
    operation_type: str = Form(), file: UploadFile = File(),
    location_id: UUID | None = Form(default=None), reporting_date: date | None = Form(default=None)):
    if operation_type not in TEMPLATES:
        raise HTTPException(status_code=422, detail="Choose one of the upload types shown for your account.")
    permission, _ = OPERATION_PERMISSIONS[operation_type]
    if not await _can_access_operation(session, user, operation_type, location_id):
        raise HTTPException(status_code=403, detail="You are not allowed to upload this type of data.")
    if operation_type in {"store.stock_count", "pharmacy.daily_dispensing"}:
        if location_id is None or not await user_can_use_location(session, user.id, permission, location_id):
            raise HTTPException(status_code=403, detail="Choose a location you are allowed to use.")
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="Choose a file smaller than 10 MB.")
    rows = _parse_file(file.filename or "", content)
    actual_columns = set(rows[0])
    if operation_type in {"finance.revenue", "finance.expenses"}:
        old_date_column = "recognized_on" if operation_type == "finance.revenue" else "incurred_on"
        new_revenue_format = operation_type == "finance.revenue" and "revenue_head" in actual_columns
        required = ({"revenue_head", "revenue_source", "amount"} if new_revenue_format
                    else {"description", "amount"})
        missing = required - actual_columns
        if not ({"date", old_date_column} & actual_columns):
            missing.add("date")
        if missing:
            raise HTTPException(status_code=422, detail=f"This template is missing columns: {', '.join(sorted(missing))}.")
        allowed = {"description", "amount", "date", old_date_column, "department_id", "category"}
        if operation_type == "finance.revenue":
            allowed |= {"revenue_head", "revenuehead", "service_type", "patient_type", "revenue_source", "source", "account_no", "acc_no"}
        extra = sorted(actual_columns - allowed)
    else:
        expected_columns = set(TEMPLATES[operation_type][1])
        missing = sorted(expected_columns - actual_columns)
        if missing:
            raise HTTPException(status_code=422, detail=f"This template is missing columns: {', '.join(missing)}.")
        extra = sorted(actual_columns - expected_columns)
    if extra:
        raise HTTPException(status_code=422, detail=f"These columns are not used by this template: {', '.join(extra)}.")
    if operation_type == "finance.revenue" and new_revenue_format:
        for row in rows:
            row["_department_revenue_format"] = True
    report_date = reporting_date or date.today()
    digest = hashlib.sha256(content).hexdigest()
    idem = hashlib.sha256(f"{user.id}:{operation_type}:{digest}:{location_id}:{report_date}".encode()).hexdigest()
    existing = (await session.execute(text("SELECT id,status,created_at,result FROM rhv.import_batch WHERE idempotency_key=:key"),
        {"key": idem})).mappings().first()
    if existing:
        return {"batch": dict(existing), "message": "This same file was already uploaded. Here is its existing review."}
    batch = (await session.execute(text("""INSERT INTO rhv.import_batch(operation_type,source_name,file_sha256,idempotency_key,
        location_id,reporting_date,created_by) VALUES (:operation,:name,:sha,:key,:location,:report_date,:actor)
        RETURNING id,operation_type,source_name,location_id,reporting_date,status,created_at"""),
        {"operation": operation_type, "name": (file.filename or "upload")[:255], "sha": digest,
         "key": idem, "location": location_id, "report_date": report_date, "actor": user.id})).mappings().one()
    valid_count = error_count = 0
    saved_rows: list[tuple[UUID, dict[str, Any] | None]] = []
    for index, raw in enumerate(rows, start=2):
        normalized, errors = await _validate_row(operation_type, raw, session, location_id)
        valid_count += not bool(errors)
        error_count += bool(errors)
        row_id = (await session.execute(text("""INSERT INTO rhv.import_row(batch_id,row_number,raw_data,normalized_data,validation_errors)
            VALUES (:batch,:row,CAST(:raw AS jsonb),CAST(:normalized AS jsonb),CAST(:errors AS jsonb)) RETURNING id"""),
            {"batch": batch["id"], "row": index, "raw": _json(raw),
             "normalized": _json(normalized) if normalized is not None else None, "errors": _json(errors)})).scalar_one()
        saved_rows.append((row_id, normalized if not errors else None))
    if operation_type in {"hr.employees", "store.stock_count"}:
        seen: set[tuple[str, str | None]] = set()
        seen_emails: set[str] = set()
        count_rows_by_product: dict[str, list[tuple[UUID, str | None]]] = {}
        for row_id, data in saved_rows:
            if data is None:
                continue
            key = ((data.get("employee_no", "").strip().lower(), None)
                   if operation_type == "hr.employees" else (data["product_id"], data["batch_id"]))
            if key in seen:
                error = "This employee appears more than once in the file." if operation_type == "hr.employees" else "This product and batch appear more than once; combine them into one row."
                await session.execute(text("UPDATE rhv.import_row SET validation_errors=CAST(:errors AS jsonb) WHERE id=:id"),
                    {"id": row_id, "errors": _json([error])})
                error_count += 1
                valid_count -= 1
            seen.add(key)
            if operation_type == "hr.employees":
                email = (data.get("email") or "").strip().lower()
                if email and email in seen_emails:
                    await session.execute(text("UPDATE rhv.import_row SET validation_errors=CAST(:errors AS jsonb) WHERE id=:id"),
                        {"id": row_id, "errors": _json(["This email address appears more than once in the file."])})
                    error_count += 1
                    valid_count -= 1
                if email:
                    seen_emails.add(email)
            else:
                count_rows_by_product.setdefault(data["product_id"], []).append((row_id, data["batch_id"]))
        if operation_type == "store.stock_count":
            for product_rows in count_rows_by_product.values():
                if len(product_rows) > 1 and any(batch_id is None for _, batch_id in product_rows):
                    for row_id, _ in product_rows:
                        await session.execute(text("UPDATE rhv.import_row SET validation_errors=CAST(:errors AS jsonb) WHERE id=:id"),
                            {"id": row_id, "errors": _json(["Do not mix a total product count with batch counts for the same product."])})
                        error_count += 1
                        valid_count -= 1
    if operation_type == "pharmacy.daily_dispensing":
        products: dict[str, list[tuple[UUID, Decimal, str]]] = {}
        batches: dict[tuple[str, str], list[tuple[UUID, Decimal, str]]] = {}
        for row_id, data in saved_rows:
            if data is not None:
                products.setdefault(data["product_id"], []).append(
                    (row_id, Decimal(data["total_qty"]), data["sku"]))
                if data["batch_id"]:
                    batches.setdefault((data["product_id"], data["batch_id"]), []).append(
                        (row_id, Decimal(data["total_qty"]), data["sku"]))
        for product_id, product_rows in products.items():
            available = (await session.execute(text("""SELECT coalesce(on_hand-reserved,0)
                FROM rhv.inventory_balance WHERE product_id=:product AND location_id=:location FOR UPDATE"""),
                {"product": UUID(product_id), "location": location_id})).scalar_one_or_none() or 0
            requested = sum((quantity for _, quantity, _ in product_rows), Decimal(0))
            if requested > available:
                for row_id, _, sku in product_rows:
                    errors = [f"The file requests {requested} units of {sku}, but only {available} are available at this location."]
                    await session.execute(text("UPDATE rhv.import_row SET validation_errors=CAST(:errors AS jsonb) WHERE id=:id"),
                        {"id": row_id, "errors": _json(errors)})
                error_count += len(product_rows)
                valid_count -= len(product_rows)
        for (product_id, batch_id), batch_rows in batches.items():
            available = (await session.execute(text("""SELECT coalesce(on_hand,0) FROM rhv.inventory_batch_balance
                WHERE product_id=:product AND location_id=:location AND batch_id=:batch"""),
                {"product": UUID(product_id), "location": location_id, "batch": UUID(batch_id)})).scalar_one_or_none() or 0
            requested = sum((quantity for _, quantity, _ in batch_rows), Decimal(0))
            if requested > available:
                for row_id, _, sku in batch_rows:
                    errors = [f"The file requests {requested} units of {sku} in this batch, but only {available} are available."]
                    await session.execute(text("UPDATE rhv.import_row SET validation_errors=CAST(:errors AS jsonb) WHERE id=:id"),
                        {"id": row_id, "errors": _json(errors)})
    final_counts = (await session.execute(text("""SELECT count(*) FILTER(WHERE jsonb_array_length(validation_errors)=0) valid_count,
        count(*) FILTER(WHERE jsonb_array_length(validation_errors)>0) error_count
        FROM rhv.import_row WHERE batch_id=:batch"""), {"batch": batch["id"]})).mappings().one()
    valid_count = final_counts["valid_count"]
    error_count = final_counts["error_count"]
    await write_audit_log(session, user.id, "import.previewed", "import_batch", batch["id"],
        {"operation_type": operation_type, "rows": len(rows), "valid_rows": valid_count, "error_rows": error_count})
    await session.commit()
    return {"batch": dict(batch), "row_count": len(rows), "valid_count": valid_count,
        "error_count": error_count, "next_action": "Fix the rows marked with errors and upload again" if error_count
        else "Review the preview, then confirm to process this upload"}


async def _visible_batch(batch_id: UUID, user: CurrentUser, session: AsyncSession):
    batch = (await session.execute(text("SELECT * FROM rhv.import_batch WHERE id=:id"), {"id": batch_id})).mappings().first()
    if batch is None:
        raise HTTPException(status_code=404, detail="Upload was not found.")
    permission = OPERATION_PERMISSIONS[batch["operation_type"]][0]
    if not await _can_access_operation(session, user, batch["operation_type"], batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to view this upload.")
    if batch["location_id"] and not await user_can_use_location(session, user.id, permission, batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to view uploads for this location.")
    return batch


@router.get("/imports/history", summary="Find your previous uploads")
async def import_history(user: SignedInUser, session: DbSession, operation_type: str | None = None,
                         limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    Page(limit, offset).validate()
    admin = await user_has_permission(session, user.id, "imports.reverse")
    rows = await session.execute(text("""SELECT id,operation_type,source_name,location_id,reporting_date,status,
        created_at,processed_at FROM rhv.import_batch WHERE (:admin OR created_by=:actor)
        AND (CAST(:operation AS text) IS NULL OR operation_type=CAST(:operation AS text))
        ORDER BY created_at DESC LIMIT :limit OFFSET :offset"""),
        {"actor": user.id, "admin": admin, "operation": operation_type, "limit": limit, "offset": offset})
    visible = []
    for row in rows.mappings():
        if await _can_access_operation(session, user, row["operation_type"], row["location_id"]):
            visible.append(dict(row))
    return {"items": visible, "limit": limit, "offset": offset}


@router.get("/imports/{batch_id}", summary="See upload status and the records it created")
async def import_detail(batch_id: UUID, user: SignedInUser, session: DbSession):
    batch = await _visible_batch(batch_id, user, session)
    counts = (await session.execute(text("""SELECT count(*) row_count,
        count(*) FILTER(WHERE jsonb_array_length(validation_errors)=0) valid_rows,
        count(*) FILTER(WHERE jsonb_array_length(validation_errors)>0) error_rows
        FROM rhv.import_row WHERE batch_id=:id"""), {"id": batch_id})).mappings().one()
    effects = await session.execute(text("""SELECT created_entity_type,count(*) record_count
        FROM rhv.import_row WHERE batch_id=:id AND created_entity_id IS NOT NULL GROUP BY created_entity_type"""),
        {"id": batch_id})
    return {"batch": dict(batch), **dict(counts), "created_records": [dict(row) for row in effects.mappings()]}


@router.get("/imports/{batch_id}/preview", summary="Review the rows in an upload")
async def import_preview(batch_id: UUID, user: SignedInUser, session: DbSession,
                         limit: int = Query(200, ge=1, le=500), offset: int = Query(0, ge=0)):
    await _visible_batch(batch_id, user, session)
    rows = await session.execute(text("""SELECT row_number,raw_data,normalized_data,validation_errors,
        created_entity_type,created_entity_id FROM rhv.import_row WHERE batch_id=:id
        ORDER BY row_number LIMIT :limit OFFSET :offset"""), {"id": batch_id, "limit": limit, "offset": offset})
    return {"items": [dict(row) for row in rows.mappings()], "limit": limit, "offset": offset}


@router.put("/imports/{batch_id}/finance-category", summary="Choose and remember a category for Finance upload rows")
async def set_finance_import_category(batch_id: UUID, payload: FinanceImportCategoryChoice,
                                      user: SignedInUser, session: DbSession):
    batch = (await session.execute(text("SELECT * FROM rhv.import_batch WHERE id=:id FOR UPDATE"),
                                   {"id": batch_id})).mappings().first()
    if batch is None:
        raise HTTPException(status_code=404, detail="Upload was not found.")
    if batch["operation_type"] not in {"finance.revenue", "finance.expenses"}:
        raise HTTPException(status_code=409, detail="Category choices apply only to Finance uploads.")
    if batch["status"] != "preview":
        raise HTTPException(status_code=409, detail="Categories can be changed only while reviewing this upload.")
    if not await _can_access_operation(session, user, batch["operation_type"], batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to review Finance uploads.")

    entry_kind = "revenue" if batch["operation_type"] == "finance.revenue" else "expense"
    category = (await session.execute(text("""SELECT category_key FROM rhv.finance_category_account
        WHERE entry_kind=:kind AND lower(category_key)=lower(:key) AND is_active"""),
        {"kind": entry_kind, "key": payload.category_key.strip()})).scalar_one_or_none()
    if category is None:
        raise HTTPException(status_code=422, detail="Choose an active Finance category from the list.")

    rows = (await session.execute(text("""SELECT id,row_number,raw_data,normalized_data,validation_errors
        FROM rhv.import_row WHERE batch_id=:batch ORDER BY row_number FOR UPDATE"""),
        {"batch": batch_id})).mappings().all()
    target = None
    if payload.apply_to_all_unmapped:
        target = [row for row in rows if FINANCE_CATEGORY_REVIEW in (row["validation_errors"] or [])]
    else:
        if payload.row_number is None:
            raise HTTPException(status_code=422, detail="Choose a row or apply the category to all unclassified rows.")
        selected = next((row for row in rows if row["row_number"] == payload.row_number), None)
        if selected is None:
            raise HTTPException(status_code=404, detail="Upload row was not found.")
        if FINANCE_CATEGORY_REVIEW not in (selected["validation_errors"] or []):
            raise HTTPException(status_code=409, detail="This row already has a category or another issue.")
        description_key = _description_key((selected["raw_data"] or {}).get("description"))
        target = [row for row in rows if FINANCE_CATEGORY_REVIEW in (row["validation_errors"] or [])
                  and _description_key((row["raw_data"] or {}).get("description")) == description_key]
    if not target:
        raise HTTPException(status_code=409, detail="There are no unclassified rows to update.")

    mapped_count = 0
    remembered: set[str] = set()
    for row in target:
        data = row["normalized_data"]
        if not isinstance(data, dict):
            continue
        errors = [error for error in (row["validation_errors"] or []) if error != FINANCE_CATEGORY_REVIEW]
        data["category"] = category
        await session.execute(text("""UPDATE rhv.import_row SET normalized_data=CAST(:data AS jsonb),
            validation_errors=CAST(:errors AS jsonb) WHERE id=:id"""),
            {"data": _json(data), "errors": _json(errors), "id": row["id"]})
        mapped_count += 1
        description_key = _description_key((row["raw_data"] or {}).get("description"))
        if payload.remember_for_future and description_key:
            remembered.add(description_key)

    for description_key in remembered:
        await session.execute(text("""INSERT INTO rhv.finance_import_description_rule
            (entry_kind,description_key,category_key,is_active,created_by)
            VALUES (:kind,:description,:category,true,:actor)
            ON CONFLICT(entry_kind,description_key) DO UPDATE SET category_key=EXCLUDED.category_key,
                is_active=true,created_by=EXCLUDED.created_by,updated_at=now()"""),
            {"kind": entry_kind, "description": description_key, "category": category, "actor": user.id})

    await write_audit_log(session, user.id, "finance_import.category_mapped", "import_batch", batch_id,
        {"entry_kind": entry_kind, "category_key": category, "rows_mapped": mapped_count,
         "remembered_descriptions": len(remembered)})
    await session.commit()
    remaining = await session.scalar(text("""SELECT count(*) FROM rhv.import_row
        WHERE batch_id=:batch AND validation_errors @> CAST(:error AS jsonb)"""),
        {"batch": batch_id, "error": _json([FINANCE_CATEGORY_REVIEW])})
    return {"batch_id": batch_id, "category_key": category, "rows_mapped": mapped_count,
            "remembered_descriptions": len(remembered), "unmapped_rows_remaining": remaining}


@router.get("/imports/{batch_id}/errors", summary="See problems that need correction")
async def import_errors(batch_id: UUID, user: SignedInUser, session: DbSession):
    await _visible_batch(batch_id, user, session)
    rows = await session.execute(text("""SELECT row_number,raw_data,validation_errors FROM rhv.import_row
        WHERE batch_id=:id AND jsonb_array_length(validation_errors)>0 ORDER BY row_number"""), {"id": batch_id})
    return {"items": [dict(row) for row in rows.mappings()]}


@router.get("/imports/{batch_id}/errors/download", summary="Download a CSV of rows that need correction")
async def download_errors(batch_id: UUID, user: SignedInUser, session: DbSession):
    await _visible_batch(batch_id, user, session)
    rows = await session.execute(text("""SELECT row_number,raw_data,validation_errors FROM rhv.import_row
        WHERE batch_id=:id AND jsonb_array_length(validation_errors)>0 ORDER BY row_number"""), {"id": batch_id})
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["row_number", "data", "errors"])
    for row in rows.mappings():
        writer.writerow([row["row_number"], json.dumps(row["raw_data"], ensure_ascii=False),
                         "; ".join(row["validation_errors"])])
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="import-{batch_id}-errors.csv"'})


async def _process_hr(batch_id: UUID, rows: list[Any], user: CurrentUser, session: AsyncSession):
    for row in rows:
        employee = EmployeeCreate.model_validate(row["normalized_data"])
        matched_id = row["normalized_data"].get("matched_employee_id")
        values = {"number": employee.employee_no.strip(), "first": employee.first_name.strip(), "last": employee.last_name.strip(),
             "email": str(employee.email) if employee.email else None, "phone": employee.phone,
             "department": employee.department_id, "supervisor": employee.supervisor_employee_id,
             "category": employee.employee_category, "hired": employee.hired_on}
        if matched_id:
            matched_uuid = UUID(matched_id)
            old = (await session.execute(text("""SELECT first_name,last_name,email,phone,department_id,
                supervisor_employee_id,employee_category,hired_on FROM rhv.employee WHERE id=:id FOR UPDATE"""),
                {"id": matched_uuid})).mappings().one()
            updated = (await session.execute(text("""UPDATE rhv.employee SET first_name=:first,last_name=:last,email=:email,
                phone=:phone,department_id=:department,supervisor_employee_id=:supervisor,employee_category=:category,
                hired_on=:hired,updated_at=now() WHERE id=:id RETURNING id,first_name,last_name,email,phone,
                department_id,supervisor_employee_id,employee_category,hired_on"""),
                {**values, "id": matched_uuid})).mappings().one()
            created = updated["id"]
            await record_correction(session, user.id, "employee", created, dict(old), dict(updated),
                                    "Updated from an authorised employee import")
        else:
            created = (await session.execute(text("""INSERT INTO rhv.employee(employee_no,first_name,last_name,email,phone,
                department_id,supervisor_employee_id,employee_category,hired_on)
                VALUES (:number,:first,:last,:email,:phone,:department,:supervisor,:category,:hired) RETURNING id"""),
                values)).scalar_one()
        await session.execute(text("UPDATE rhv.import_row SET created_entity_type='employee',created_entity_id=:entity WHERE id=:id"),
            {"entity": created, "id": row["id"]})
    return {"employees_created_or_updated": len(rows)}


async def _process_stock_count(batch: Any, rows: list[Any], user: CurrentUser, session: AsyncSession):
    count_no = await create_document_number(session, "CNT")
    count_id = (await session.execute(text("""INSERT INTO rhv.stock_count(count_no,location_id,counted_by,status,counted_at)
        VALUES (:number,:location,:actor,'submitted',now()) RETURNING id"""),
        {"number": count_no, "location": batch["location_id"], "actor": user.id})).scalar_one()
    for row in rows:
        data = row["normalized_data"]
        product_id = UUID(data["product_id"])
        batch_id = UUID(data["batch_id"]) if data["batch_id"] else None
        if batch_id:
            expected = (await session.execute(text("""SELECT coalesce(on_hand,0) FROM rhv.inventory_batch_balance
                WHERE product_id=:product AND location_id=:location AND batch_id=:batch"""),
                {"product": product_id, "location": batch["location_id"], "batch": batch_id})).scalar_one_or_none() or 0
        else:
            expected = (await session.execute(text("SELECT coalesce(on_hand,0) FROM rhv.inventory_balance WHERE product_id=:product AND location_id=:location"),
                {"product": product_id, "location": batch["location_id"]})).scalar_one_or_none() or 0
        await session.execute(text("""INSERT INTO rhv.stock_count_line(count_id,product_id,batch_id,expected_qty,counted_qty)
            VALUES (:count,:product,:batch,:expected,:counted)"""),
            {"count": count_id, "product": product_id, "batch": batch_id,
             "expected": expected, "counted": Decimal(data["counted_qty"])})
        await session.execute(text("UPDATE rhv.import_row SET created_entity_type='stock_count',created_entity_id=:entity WHERE id=:id"),
            {"entity": count_id, "id": row["id"]})
    variances = (await session.execute(text("""SELECT product_id,batch_id,variance FROM rhv.stock_count_line
        WHERE count_id=:id AND variance<>0 ORDER BY product_id,batch_id NULLS FIRST"""), {"id": count_id})).mappings().all()
    movement_id = None
    if variances:
        number = await create_document_number(session, "MOV")
        movement_id = (await session.execute(text("""INSERT INTO rhv.stock_movement(movement_no,movement_type,reference_type,
            reference_id,reason,idempotency_key) VALUES (:number,'adjustment','stock_count',:count,'Uploaded stock count variance',:key) RETURNING id"""),
            {"number": number, "count": count_id, "key": f"import:{batch['id']}"})).scalar_one()
        for line in variances:
            await session.execute(text("""INSERT INTO rhv.stock_movement_line(movement_id,product_id,location_id,batch_id,quantity,direction)
                VALUES (:movement,:product,:location,:batch,abs(:variance),CASE WHEN :variance>0 THEN 1 ELSE -1 END)"""),
                {"movement": movement_id, "product": line["product_id"], "location": batch["location_id"],
                 "batch": line["batch_id"], "variance": line["variance"]})
        await post_movement(session, user.id, movement_id, commit=False)
    await session.execute(text("UPDATE rhv.stock_count SET status='applied',applied_movement_id=:movement WHERE id=:id"),
        {"movement": movement_id, "id": count_id})
    return {"stock_count_id": count_id, "movement_id": movement_id, "status": "applied"}


async def _process_revenue(batch: Any, rows: list[Any], user: CurrentUser, session: AsyncSession):
    journal_ids = []
    for row in rows:
        data = row["normalized_data"]
        prefix = data.get("reference_prefix")
        reference = await create_document_number(session, prefix) if prefix else f"IMP-{str(batch['id'])[:8]}-{row['row_number']}"
        revenue_id = (await session.execute(text("""INSERT INTO rhv.revenue_entry(reference,description,department_id,amount,category,
            recognized_on,status,revenue_account_id,revenue_source,service_key,analytic_account_id)
            VALUES (:reference,:description,:department,:amount,:category,:day,'posted',:account,:source,:service,:analytic)
            RETURNING id"""),
            {"reference": reference, "description": data["description"],
             "department": UUID(data["department_id"]) if data["department_id"] else None,
             "amount": Decimal(data["amount"]), "category": data["category"],
             "day": date.fromisoformat(data["recognized_on"]),
             "account": UUID(data["revenue_account_id"]) if data.get("revenue_account_id") else None,
             "source": data.get("revenue_source", "credit"), "service": data.get("service_key", "general"),
             "analytic": UUID(data["analytic_account_id"]) if data.get("analytic_account_id") else None})).scalar_one()
        journal_id = await post_revenue_entry(session, user.id, revenue_id)
        journal_ids.append(str(journal_id))
        await session.execute(text("UPDATE rhv.import_row SET created_entity_type='revenue_entry',created_entity_id=:entity WHERE id=:id"),
            {"entity": revenue_id, "id": row["id"]})
        await write_audit_log(session, user.id, "revenue_entry.posted_from_import", "revenue_entry", revenue_id,
                              {"batch_id": str(batch["id"]), "journal_entry_id": str(journal_id)})
    return {"revenue_entries_created": len(rows), "journal_entries_posted": len(journal_ids),
            "status": "posted_from_approved_batch"}


async def _process_expenses(batch: Any, rows: list[Any], user: CurrentUser, session: AsyncSession):
    journal_ids = []
    for row in rows:
        data = row["normalized_data"]
        reference = f"IMP-{str(batch['id'])[:8]}-{row['row_number']}"
        expense_id = (await session.execute(text("""INSERT INTO rhv.expense_entry(reference,description,department_id,
            amount,category,incurred_on,status) VALUES (:reference,:description,:department,:amount,:category,:day,'approved') RETURNING id"""),
            {"reference": reference, "description": data["description"],
             "department": UUID(data["department_id"]) if data["department_id"] else None,
             "amount": Decimal(data["amount"]), "category": data["category"],
             "day": date.fromisoformat(data["incurred_on"])})).scalar_one()
        journal_id = await post_expense_entry(session, user.id, expense_id)
        if journal_id:
            journal_ids.append(str(journal_id))
        await session.execute(text("UPDATE rhv.import_row SET created_entity_type='expense_entry',created_entity_id=:entity WHERE id=:id"),
            {"entity": expense_id, "id": row["id"]})
        await write_audit_log(session, user.id, "expense_entry.approved_from_import", "expense_entry", expense_id,
                              {"batch_id": str(batch["id"]), "journal_entry_id": str(journal_id) if journal_id else None})
    return {"expenses_created": len(rows), "journal_entries_posted": len(journal_ids),
            "status": "approved_from_batch"}


async def _process_pharmacy(batch: Any, rows: list[Any], user: CurrentUser, session: AsyncSession):
    grouped: dict[tuple[str, str | None], Decimal] = {}
    for row in rows:
        data = row["normalized_data"]
        key = (data["product_id"], data["batch_id"])
        grouped[key] = grouped.get(key, Decimal(0)) + Decimal(data["total_qty"])
    lines = [MovementLineInput(product_id=UUID(product_id), location_id=batch["location_id"],
             batch_id=UUID(batch_id) if batch_id else None, quantity=quantity)
             for (product_id, batch_id), quantity in grouped.items()]
    issue_no = await create_document_number(session, "RX")
    issue_id = (await session.execute(text("""INSERT INTO rhv.pharmacy_issue(issue_no,location_id,issued_by,issued_at)
        VALUES (:number,:location,:actor,:issued_at) RETURNING id"""),
        {"number": issue_no, "location": batch["location_id"], "actor": user.id,
         "issued_at": datetime.combine(batch["reporting_date"], datetime.min.time())})).scalar_one()
    payload = MovementCreate(reason=f"Daily pharmacy upload {issue_no}", reference_type="pharmacy_issue",
        reference_id=issue_id, lines=lines)
    movement = await create_movement(session, user.id, "issue", f"pharmacy-import:{batch['id']}", payload, commit=False)
    await post_movement(session, user.id, movement["id"], commit=False)
    await session.execute(text("UPDATE rhv.pharmacy_issue SET movement_id=:movement WHERE id=:id"),
        {"movement": movement["id"], "id": issue_id})
    issue_line_ids: dict[tuple[str, str | None], UUID] = {}
    for (product_id, batch_id), quantity in grouped.items():
        movement_line_id = (await session.execute(text("""SELECT id FROM rhv.stock_movement_line WHERE movement_id=:movement
            AND product_id=:product AND location_id=:location AND batch_id IS NOT DISTINCT FROM :batch"""),
            {"movement": movement["id"], "product": UUID(product_id), "location": batch["location_id"],
             "batch": UUID(batch_id) if batch_id else None})).scalar_one()
        issue_line_ids[(product_id, batch_id)] = (await session.execute(text("""INSERT INTO rhv.pharmacy_issue_line
            (issue_id,product_id,batch_id,quantity,movement_line_id) VALUES (:issue,:product,:batch,:qty,:movement_line) RETURNING id"""),
            {"issue": issue_id, "product": UUID(product_id), "batch": UUID(batch_id) if batch_id else None, "qty": quantity,
             "movement_line": movement_line_id})).scalar_one()
    for row in rows:
        data = row["normalized_data"]
        sold = Decimal(data["sold_qty"])
        revenue_id = None
        if sold > 0:
            amount = (sold * Decimal(data["sale_unit_price"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            reference = f"PHARM-{str(batch['id'])[:8]}-{row['row_number']}"
            revenue_id = (await session.execute(text("""INSERT INTO rhv.revenue_entry(reference,description,amount,category,
                recognized_on,status) VALUES (:reference,:description,:amount,'pharmacy_sales',:day,'draft') RETURNING id"""),
                {"reference": reference, "description": f"Pharmacy sale: {data['product_name']} to patient {data['patient_pid']}",
                 "amount": amount, "day": batch["reporting_date"]})).scalar_one()
        detail_id = (await session.execute(text("""INSERT INTO rhv.pharmacy_dispense_detail(issue_line_id,sold_quantity,
            ward_quantity,patient_pid,ward_name,ward_location_id,sale_unit_price,revenue_entry_id,import_row_id)
            VALUES (:line,:sold,:ward,:patient,:ward_name,:ward_location,:price,:revenue,:import_row) RETURNING id"""),
            {"line": issue_line_ids[(data["product_id"], data["batch_id"])], "sold": sold,
             "ward": data["ward_qty"], "patient": data["patient_pid"], "ward_name": data["ward_name"],
             "ward_location": UUID(data["ward_location_id"]) if data["ward_location_id"] else None,
             "price": data["sale_unit_price"], "revenue": revenue_id, "import_row": row["id"]})).scalar_one()
        await session.execute(text("UPDATE rhv.import_row SET created_entity_type='pharmacy_dispense_detail',created_entity_id=:entity WHERE id=:id"),
            {"entity": detail_id, "id": row["id"]})
    await post_pharmacy_cost_split(session, user.id, issue_id)
    return {"pharmacy_issue_id": issue_id, "movement_id": movement["id"],
        "rows_processed": len(rows), "revenue_status": "drafts_for_finance_review"}


@router.post("/imports/{batch_id}/confirm", summary="Confirm a clean upload for processing")
async def confirm_import(batch_id: UUID, user: SignedInUser, session: DbSession):
    batch = (await session.execute(text("SELECT * FROM rhv.import_batch WHERE id=:id FOR UPDATE"), {"id": batch_id})).mappings().first()
    if batch is None:
        raise HTTPException(status_code=404, detail="Upload was not found.")
    permission, _ = OPERATION_PERMISSIONS[batch["operation_type"]]
    if not await _can_access_operation(session, user, batch["operation_type"], batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to confirm this upload.")
    if batch["location_id"] and not await user_can_use_location(session, user.id, permission, batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to process uploads for this location.")
    if batch["status"] in {"confirmed", "processed"}:
        return {"batch_id": batch_id, "status": batch["status"], "result": batch["result"],
                "message": "This upload has already been confirmed."}
    if batch["status"] != "preview":
        raise HTTPException(status_code=409, detail="Only an upload in preview can be confirmed.")
    rows = (await session.execute(text("""SELECT * FROM rhv.import_row WHERE batch_id=:id ORDER BY row_number FOR UPDATE"""),
        {"id": batch_id})).mappings().all()
    if not rows or any(row["validation_errors"] for row in rows):
        raise HTTPException(status_code=409, detail="Fix every row error and upload a corrected file before confirming.")
    policy = (await session.execute(text("SELECT setting_value FROM rhv.system_setting WHERE setting_key='import_approval_policy'"))).scalar_one_or_none() or {}
    needs_approval = bool(policy.get(batch["operation_type"], False))
    workflow_instance = await start_workflow_for_trigger(session,"import_batch.confirmed","import_batch",batch_id)
    if workflow_instance is not None:
        needs_approval = True
        status_value = "awaiting_approval"
    elif needs_approval:
        workflow = (await session.execute(text("""SELECT v.id AS version_id,s.id AS step_id
            FROM rhv.workflow_definition d JOIN rhv.v_latest_published_workflow_version v ON v.definition_id=d.id
            JOIN rhv.workflow_step s ON s.version_id=v.version_id WHERE d.code='operational_import'
            ORDER BY s.step_order LIMIT 1"""))).mappings().first()
        if workflow is None:
            raise HTTPException(status_code=409, detail="The configured import approval workflow has no published approval step.")
        workflow_instance = (await session.execute(text("""INSERT INTO rhv.workflow_instance(version_id,entity_type,entity_id,status)
            VALUES (:version,'import_batch',:batch,'active') RETURNING id"""),
            {"version": workflow["version_id"], "batch": batch_id})).scalar_one()
        await session.execute(text("""INSERT INTO rhv.workflow_task(instance_id,step_id,version_id,status)
            VALUES (:instance,:step,:version,'pending')"""),
            {"instance": workflow_instance, "step": workflow["step_id"], "version": workflow["version_id"]})
        status_value = "awaiting_approval"
    else:
        status_value = "confirmed"
    await session.execute(text("UPDATE rhv.import_batch SET status=:status,confirmed_at=now(),confirmed_by=:actor WHERE id=:id"),
        {"status": status_value, "actor": user.id, "id": batch_id})
    await write_audit_log(session, user.id, "import.confirmed", "import_batch", batch_id,
        {"operation_type": batch["operation_type"], "requires_manager_approval": needs_approval})
    await session.commit()
    return {"batch_id": batch_id, "status": status_value,"workflow_instance_id":workflow_instance,
            "message": "Upload confirmed and sent for manager approval." if needs_approval else "Upload confirmed. It is ready for final processing.",
            "next_action": "Wait for approval" if needs_approval else "Process this upload"}


@router.post("/imports/{batch_id}/process", summary="Apply a confirmed upload once")
async def process_import(batch_id: UUID, user: SignedInUser, session: DbSession):
    batch = (await session.execute(text("SELECT * FROM rhv.import_batch WHERE id=:id FOR UPDATE"), {"id": batch_id})).mappings().first()
    if batch is None:
        raise HTTPException(status_code=404, detail="Upload was not found.")
    permission, _ = OPERATION_PERMISSIONS[batch["operation_type"]]
    if not await _can_access_operation(session, user, batch["operation_type"], batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to process this upload.")
    if batch["location_id"] and not await user_can_use_location(session, user.id, permission, batch["location_id"]):
        raise HTTPException(status_code=403, detail="You are not allowed to process uploads for this location.")
    if batch["status"] == "processed":
        return {"batch_id": batch_id, "status": "processed", "result": batch["result"], "message": "This upload was already processed."}
    if batch["status"] == "awaiting_approval":
        raise HTTPException(status_code=409, detail="This upload is waiting for manager approval.")
    if batch["status"] != "confirmed" and batch["status"] != "approved":
        raise HTTPException(status_code=409, detail="Confirm this upload before processing it.")
    rows = (await session.execute(text("SELECT * FROM rhv.import_row WHERE batch_id=:id ORDER BY row_number FOR UPDATE"),
        {"id": batch_id})).mappings().all()
    if not rows or any(row["validation_errors"] for row in rows):
        raise HTTPException(status_code=409, detail="This upload has row errors and cannot be processed.")
    if batch["operation_type"] == "hr.employees":
        result = await _process_hr(batch_id, rows, user, session)
    elif batch["operation_type"] == "store.stock_count":
        result = await _process_stock_count(batch, rows, user, session)
    elif batch["operation_type"] == "finance.revenue":
        result = await _process_revenue(batch, rows, user, session)
    elif batch["operation_type"] == "finance.expenses":
        result = await _process_expenses(batch, rows, user, session)
    else:
        result = await _process_pharmacy(batch, rows, user, session)
    await session.execute(text("UPDATE rhv.import_batch SET status='processed',processed_at=now(),result=CAST(:result AS jsonb) WHERE id=:id"),
        {"id": batch_id, "result": _json(result)})
    await write_audit_log(session, user.id, "import.processed", "import_batch", batch_id,
        {"operation_type": batch["operation_type"], **result})
    await session.commit()
    next_action = ("All revenue or expense rows and their journals were posted from this approved batch; no row-by-row approval is needed."
                   if batch["operation_type"] in {"finance.revenue", "finance.expenses"}
                   else "Upload complete. Review the created records and any items awaiting finance review.")
    return {"batch_id": batch_id, "status": "processed", "result": result,
            "next_action": next_action}


class ImportReversal(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/imports/{batch_id}/reverse", summary="Reverse a processed upload without deleting its history")
async def reverse_import(batch_id: UUID, payload: ImportReversal, user: SignedInUser, session: DbSession):
    if not await user_has_permission(session, user.id, "imports.reverse"):
        raise HTTPException(status_code=403, detail="You are not allowed to reverse uploads.")
    batch = (await session.execute(text("SELECT * FROM rhv.import_batch WHERE id=:id FOR UPDATE"), {"id": batch_id})).mappings().first()
    if batch is None:
        raise HTTPException(status_code=404, detail="Upload was not found.")
    if batch["status"] == "reversed":
        return {"batch_id": batch_id, "status": "reversed", "message": "This upload was already reversed."}
    if batch["status"] != "processed":
        raise HTTPException(status_code=409, detail="Only a processed upload can be reversed.")
    rows = (await session.execute(text("SELECT created_entity_type,created_entity_id FROM rhv.import_row WHERE batch_id=:id AND created_entity_id IS NOT NULL"), {"id": batch_id})).mappings().all()
    result = batch["result"] or {}
    op = batch["operation_type"]
    if op == "store.stock_count":
        movement = result.get("movement_id")
        if movement:
            await session.execute(text("SELECT rhv.create_stock_reversal(CAST(:movement AS uuid),:actor,:reason)"),
                {"movement": movement, "actor": user.id, "reason": payload.reason.strip()})
    elif op == "pharmacy.daily_dispensing":
        movement = result.get("movement_id")
        entries = await session.execute(text("""SELECT DISTINCT d.revenue_entry_id FROM rhv.pharmacy_dispense_detail d
            JOIN rhv.import_row r ON r.id=d.import_row_id WHERE r.batch_id=:id AND d.revenue_entry_id IS NOT NULL"""), {"id": batch_id})
        for entry in entries.scalars():
            allocated = await session.execute(text("SELECT EXISTS(SELECT 1 FROM rhv.revenue_receipt_allocation WHERE revenue_entry_id=:id)"), {"id": entry})
            if allocated.scalar_one():
                raise HTTPException(status_code=409, detail="This upload has a revenue item already linked to a receipt; correct or reverse that receipt first.")
            await session.execute(text("UPDATE rhv.revenue_entry SET status='reversed' WHERE id=:id AND status='draft'"), {"id": entry})
            check = await session.execute(text("SELECT status FROM rhv.revenue_entry WHERE id=:id"), {"id": entry})
            if check.scalar_one_or_none() != "reversed":
                raise HTTPException(status_code=409, detail="A pharmacy revenue item is no longer a draft and cannot be reversed with this batch.")
        if movement:
            await session.execute(text("SELECT rhv.create_stock_reversal(CAST(:movement AS uuid),:actor,:reason)"),
                {"movement": movement, "actor": user.id, "reason": payload.reason.strip()})
    elif op in {"finance.revenue", "finance.expenses"}:
        table = "revenue_entry" if op == "finance.revenue" else "expense_entry"
        status = "posted" if op == "finance.revenue" else "approved"
        event = "revenue_entry.posted" if op == "finance.revenue" else "expense_entry.approved"
        for row in rows:
            if row["created_entity_id"]:
                if op == "finance.revenue":
                    allocated = await session.scalar(text("SELECT EXISTS(SELECT 1 FROM rhv.revenue_receipt_allocation WHERE revenue_entry_id=:id AND status='active')"),
                                                     {"id": row["created_entity_id"]})
                    if allocated:
                        raise HTTPException(status_code=409, detail="A revenue item in this upload is allocated to a receipt. Reverse or unallocate that receipt first.")
                update = await session.execute(text(f"UPDATE rhv.{table} SET status='reversed' WHERE id=:id AND status=:status RETURNING id"),
                    {"id": row["created_entity_id"], "status": status})
                if update.first() is None:
                    raise HTTPException(status_code=409, detail="A finance item has been changed since this upload and cannot be safely reversed with the batch.")
                reversal_journal = await reverse_auto_journal(session, user.id,
                    "revenue_entry" if op == "finance.revenue" else "expense_entry",
                    row["created_entity_id"], event, payload.reason.strip())
                if reversal_journal is None:
                    raise HTTPException(status_code=409, detail="A posted finance item has no matching automatic journal to reverse.")
    elif op == "hr.employees":
        raise HTTPException(status_code=409, detail="Employee imports need a reviewed employee correction; this batch cannot safely undo them automatically.")
    await session.execute(text("UPDATE rhv.import_batch SET status='reversed',reversed_at=now(),reversed_by=:actor,reversal_reason=:reason WHERE id=:id"),
        {"actor": user.id, "reason": payload.reason.strip(), "id": batch_id})
    await write_audit_log(session, user.id, "import.reversed", "import_batch", batch_id,
        {"operation_type": op, "reason": payload.reason.strip()})
    await session.commit()
    return {"batch_id": batch_id, "status": "reversed", "message": "The eligible effects were reversed and the original upload history was kept."}
