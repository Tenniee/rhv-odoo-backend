from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field


class ProductCreate(BaseModel):
    sku: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=2, max_length=200)
    description: str | None = None
    category_id: UUID | None = None
    base_unit_id: UUID
    is_stockable: bool = True
    batch_tracking: Literal["none", "batch", "expiry"] = "none"


class ProductPatch(BaseModel):
    sku: str | None = Field(default=None, max_length=80)
    name: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = None
    category_id: UUID | None = None
    base_unit_id: UUID | None = None
    is_stockable: bool | None = None
    batch_tracking: Literal["none", "batch", "expiry"] | None = None
    is_active: bool | None = None


class CategoryCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    parent_id: UUID | None = None


class CategoryPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    parent_id: UUID | None = None
    is_active: bool | None = None


class UnitCreate(BaseModel):
    code: str = Field(min_length=1, max_length=20)
    name: str = Field(min_length=2, max_length=80)
    dimension: str = Field(min_length=1, max_length=40)


class ConversionCreate(BaseModel):
    from_unit_id: UUID
    to_unit_id: UUID
    factor: Decimal = Field(gt=0)


class LocationPolicy(BaseModel):
    reorder_point: Decimal = Field(ge=0)
    reorder_quantity: Decimal | None = Field(default=None, ge=0)


class SupplierCreate(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=2, max_length=200)
    tax_id: str | None = None
    email: EmailStr | None = None
    phone: str | None = None
    address: str | None = None


class SupplierPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    tax_id: str | None = None
    email: EmailStr | None = None
    phone: str | None = None
    address: str | None = None
    is_active: bool | None = None


class SupplierQuote(BaseModel):
    supplier_product_ref: str | None = None
    quoted_unit_price: Decimal | None = Field(default=None, ge=0)
