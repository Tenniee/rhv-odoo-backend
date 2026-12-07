from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class PaymentCreate(BaseModel):
    supplier_id: UUID
    payment_reference: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    paid_at: datetime


class PaymentAllocationCreate(BaseModel):
    bill_id: UUID
    amount: Decimal = Field(gt=0)


class PaymentReversal(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class SupplierBillLineInput(BaseModel):
    purchase_order_line_id: UUID | None = None
    goods_receipt_line_id: UUID | None = None
    product_id: UUID | None = None
    description: str = Field(min_length=1, max_length=300)
    quantity: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0)


class SupplierBillCreate(BaseModel):
    supplier_id: UUID
    bill_no: str = Field(min_length=1, max_length=120)
    supplier_reference: str = Field(min_length=1, max_length=120)
    bill_date: date
    due_date: date | None = None
    finance_period_id: UUID | None = None
    lines: list[SupplierBillLineInput] = Field(min_length=1, max_length=500)


class SupplierBillPatch(BaseModel):
    bill_date: date | None = None
    due_date: date | None = None
    reason: str = Field(min_length=3, max_length=500)


class FinancePeriodCreate(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    starts_on: date
    ends_on: date

    @model_validator(mode="after")
    def valid_dates(self):
        if self.ends_on < self.starts_on:
            raise ValueError("The period end date must be on or after the start date.")
        return self


class SupplierCreditCreate(BaseModel):
    supplier_id: UUID
    credit_reference: str = Field(min_length=1, max_length=120)
    original_amount: Decimal = Field(gt=0)


class CreditAllocationCreate(BaseModel):
    bill_id: UUID
    amount: Decimal = Field(gt=0)


class CreditRefundCreate(BaseModel):
    external_reference: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    reason: str = Field(min_length=3, max_length=500)


class RevenueCreate(BaseModel):
    reference: str | None = Field(default=None, max_length=120)
    description: str = Field(min_length=1, max_length=300)
    department_id: UUID | None = None
    amount: Decimal = Field(gt=0)
    category: str = Field(default="general", min_length=1, max_length=100)
    recognized_on: date
    finance_period_id: UUID | None = None
    revenue_source: Literal["cash", "bank", "credit"] = "credit"
    service_key: str = Field(default="general", min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    analytic_account_id: UUID | None = None


class CashReceiptCreate(BaseModel):
    receipt_reference: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0)
    received_at: datetime
    customer_id: UUID | None = None
    payment_source: Literal["cash", "bank"] = "bank"


class RevenueReceiptAllocationCreate(BaseModel):
    revenue_entry_id: UUID
    amount: Decimal = Field(gt=0)


class ExpenseCreate(BaseModel):
    reference: str | None = Field(default=None, max_length=120)
    department_id: UUID | None = None
    supplier_bill_id: UUID | None = None
    description: str = Field(min_length=1, max_length=300)
    amount: Decimal = Field(gt=0)
    category: str = Field(default="general", min_length=1, max_length=100)
    incurred_on: date
    finance_period_id: UUID | None = None


class BudgetLineInput(BaseModel):
    category: str = Field(min_length=1, max_length=120)
    original_amount: Decimal = Field(ge=0)
    revised_amount: Decimal = Field(ge=0)


class BudgetCreate(BaseModel):
    department_id: UUID
    finance_period_id: UUID
    name: str = Field(min_length=2, max_length=160)
    lines: list[BudgetLineInput] = Field(min_length=1, max_length=100)


class BudgetPatch(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    lines: list[BudgetLineInput] = Field(min_length=1, max_length=100)
