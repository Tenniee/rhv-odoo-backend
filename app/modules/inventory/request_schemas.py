from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class StockRequestLineInput(BaseModel):
    product_id: UUID | None = None
    free_text_description: str | None = Field(default=None, max_length=300)
    unit_id: UUID
    requested_qty: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def needs_item(self):
        if self.product_id is None and not (self.free_text_description or "").strip():
            raise ValueError("Choose a product or describe the item.")
        return self


class StockRequestLinesReplace(BaseModel):
    lines: list[StockRequestLineInput] = Field(min_length=1, max_length=200)


class StockRequestPatch(BaseModel):
    department_id: UUID
    reason: str = Field(min_length=3, max_length=500)


class StockRequestDecision(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class StockRequestApproval(BaseModel):
    lines: list[tuple[UUID, Decimal]] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_positive_lines(self):
        ids = [line_id for line_id, _ in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("Each request line can only appear once.")
        if any(quantity < 0 for _, quantity in self.lines):
            raise ValueError("Approved quantities cannot be negative.")
        return self


class FulfilmentLine(BaseModel):
    request_line_id: UUID
    location_id: UUID
    batch_id: UUID | None = None
    quantity: Decimal = Field(gt=0)


class StockRequestFulfilment(BaseModel):
    lines: list[FulfilmentLine] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def one_entry_per_request_line(self):
        ids = [line.request_line_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("Use one fulfilment line per requested item.")
        return self
