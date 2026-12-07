from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class PharmacyIssueCreate(BaseModel):
    prescription_reference_id: UUID | None = None
    location_id: UUID


class DispenseLine(BaseModel):
    product_id: UUID
    batch_id: UUID | None = None
    quantity: Decimal = Field(gt=0)


class DispenseConfirm(BaseModel):
    lines: list[DispenseLine] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def no_duplicate_lines(self):
        keys = [(line.product_id, line.batch_id) for line in self.lines]
        if len(keys) != len(set(keys)):
            raise ValueError("Combine duplicate product and batch lines.")
        return self


class PharmacyReturnLine(BaseModel):
    issue_line_id: UUID
    quantity: Decimal = Field(gt=0)


class PharmacyReturnCreate(BaseModel):
    issue_id: UUID
    disposition: str
    lines: list[PharmacyReturnLine] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def valid_disposition_and_lines(self):
        if self.disposition not in {"restock", "quarantine", "discard"}:
            raise ValueError("Choose restock, quarantine or discard as the return disposition.")
        ids = [line.issue_line_id for line in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("Combine duplicate return lines.")
        return self


class PharmacyReversal(BaseModel):
    reason: str = Field(min_length=3, max_length=500)

    @model_validator(mode="after")
    def nonblank_reason(self):
        if not self.reason.strip():
            raise ValueError("Add a reason for this reversal.")
        return self
