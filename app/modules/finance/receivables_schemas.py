from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class CustomerCreate(BaseModel):
    customer_code: str = Field(min_length=1, max_length=80)
    display_name: str = Field(min_length=1, max_length=200)
    customer_type: Literal["patient", "insurer", "organisation", "department", "other"]
    tax_id: str | None = Field(default=None, max_length=80)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=80)
    billing_address: str | None = Field(default=None, max_length=500)
    payment_terms_days: int = Field(default=0, ge=0, le=365)


class CustomerPatch(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    tax_id: str | None = Field(default=None, max_length=80)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=80)
    billing_address: str | None = Field(default=None, max_length=500)
    payment_terms_days: int | None = Field(default=None, ge=0, le=365)
    is_active: bool | None = None


class InvoiceLineInput(BaseModel):
    product_id: UUID | None = None
    description: str = Field(min_length=1, max_length=300)
    category: str = Field(default="patient_services", min_length=1, max_length=100)
    quantity: Decimal = Field(gt=0, max_digits=20, decimal_places=6)
    unit_price: Decimal = Field(ge=0, max_digits=20, decimal_places=2)
    tax_rate_id: UUID | None = None


class InvoiceCreate(BaseModel):
    invoice_no: str = Field(min_length=1, max_length=120)
    customer_id: UUID
    invoice_date: date
    due_date: date
    finance_period_id: UUID
    description: str = Field(min_length=1, max_length=300)
    department_id: UUID | None = None
    source_type: str | None = Field(default=None, max_length=80)
    source_id: UUID | None = None
    lines: list[InvoiceLineInput] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def dates_in_order(self):
        if self.due_date < self.invoice_date:
            raise ValueError("Due date must be on or after the invoice date.")
        return self


class CreditNoteCreate(BaseModel):
    credit_note_no: str = Field(min_length=1, max_length=120)
    customer_id: UUID
    invoice_id: UUID
    credit_date: date
    finance_period_id: UUID
    reason: str = Field(min_length=3, max_length=500)
    net_amount: Decimal = Field(gt=0, max_digits=20, decimal_places=2)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0, max_digits=20, decimal_places=2)


class InvoiceAllocationCreate(BaseModel):
    invoice_id: UUID
    amount: Decimal = Field(gt=0, max_digits=20, decimal_places=2)


class TaxRateCreate(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    rate_percent: Decimal = Field(ge=0, le=100, max_digits=9, decimal_places=4)
    tax_type: Literal["sales", "purchase", "both"]
    account_id: UUID | None = None
    effective_from: date = Field(default_factory=date.today)
    effective_to: date | None = None
