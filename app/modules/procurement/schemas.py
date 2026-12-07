from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator
from datetime import date


class PurchaseRequestLine(BaseModel):
    product_id: UUID | None = None
    description: str | None = Field(default=None, max_length=300)
    unit_id: UUID
    quantity: Decimal = Field(gt=0)
    estimated_unit_price: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def needs_description(self):
        if self.product_id is None and not (self.description or "").strip():
            raise ValueError("Choose a product or describe the item.")
        return self


class PurchaseRequestCreate(BaseModel):
    department_id: UUID | None = None
    lines: list[PurchaseRequestLine] = Field(min_length=1, max_length=200)


class Decision(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class OrderLineInput(BaseModel):
    purchase_request_line_id: UUID | None = None
    product_id: UUID | None = None
    description: str | None = Field(default=None, max_length=300)
    unit_id: UUID
    ordered_qty: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def needs_description(self):
        if self.product_id is None and not (self.description or "").strip():
            raise ValueError("Choose a product or describe the item.")
        return self


class PurchaseOrderCreate(BaseModel):
    supplier_id: UUID
    lines: list[OrderLineInput] = Field(min_length=1, max_length=200)


class GoodsReceiptLineInput(BaseModel):
    purchase_order_line_id: UUID
    product_id: UUID
    batch_id: UUID | None = None
    batch_no: str | None = Field(default=None, min_length=1, max_length=100)
    expiry_date: date | None = None
    received_qty: Decimal = Field(ge=0)
    accepted_qty: Decimal = Field(ge=0)
    rejected_qty: Decimal = Field(ge=0)
    unit_cost: Decimal | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def quantities_balance(self):
        if self.accepted_qty + self.rejected_qty > self.received_qty:
            raise ValueError("Accepted and rejected quantities cannot exceed the received quantity.")
        if self.received_qty == 0:
            raise ValueError("Enter a received quantity greater than zero.")
        if self.expiry_date is not None and self.batch_id is None and not (self.batch_no or "").strip():
            raise ValueError("Enter the batch number for this expiry date.")
        return self


class GoodsReceiptCreate(BaseModel):
    purchase_order_id: UUID
    destination_location_id: UUID
    lines: list[GoodsReceiptLineInput] = Field(min_length=1, max_length=200)


class SupplierQuotationLineInput(BaseModel):
    purchase_request_line_id: UUID | None = None
    product_id: UUID | None = None
    description: str | None = Field(default=None, max_length=300)
    unit_id: UUID
    quantity: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)
    tax_amount: Decimal = Field(default=Decimal("0"), ge=0)

    @model_validator(mode="after")
    def require_item(self):
        if self.product_id is None and not (self.description or "").strip():
            raise ValueError("Choose a product or describe the quoted item.")
        return self


class SupplierQuotationCreate(BaseModel):
    rfq_id: UUID | None = None
    supplier_id: UUID
    quotation_ref: str | None = Field(default=None, max_length=120)
    valid_until: date | None = None
    lines: list[SupplierQuotationLineInput] = Field(min_length=1, max_length=200)
