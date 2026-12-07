from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class MovementLineInput(BaseModel):
    product_id: UUID
    location_id: UUID
    batch_id: UUID | None = None
    quantity: Decimal = Field(gt=0)
    unit_cost: Decimal | None = Field(default=None, ge=0)


class MovementCreate(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    reference_type: str | None = Field(default=None, max_length=80)
    reference_id: UUID | None = None
    lines: list[MovementLineInput] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def unique_lines(self):
        keys = [(line.product_id, line.location_id, line.batch_id) for line in self.lines]
        if len(keys) != len(set(keys)):
            raise ValueError("Combine duplicate product, location and batch lines.")
        return self


class BatchCreate(BaseModel):
    product_id: UUID
    batch_no: str = Field(min_length=1, max_length=100)
    expiry_date: date | None = None


class MovementReversal(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class StockCountLineInput(BaseModel):
    product_id: UUID
    batch_id: UUID | None = None
    counted_qty: Decimal = Field(ge=0)


class StockCountCreate(BaseModel):
    location_id: UUID


class StockCountLinesReplace(BaseModel):
    lines: list[StockCountLineInput] = Field(min_length=1, max_length=1000)


class StockAdjustmentLineInput(BaseModel):
    product_id: UUID
    batch_id: UUID | None = None
    quantity_delta: Decimal


class StockAdjustmentCreate(BaseModel):
    location_id: UUID
    reason: str = Field(min_length=3, max_length=500)
    lines: list[StockAdjustmentLineInput] = Field(min_length=1, max_length=1000)


class StockTransferLineInput(BaseModel):
    product_id: UUID
    batch_id: UUID | None = None
    quantity: Decimal = Field(gt=0)


class StockTransferCreate(BaseModel):
    source_location_id: UUID
    destination_location_id: UUID
    lines: list[StockTransferLineInput] = Field(min_length=1, max_length=1000)
