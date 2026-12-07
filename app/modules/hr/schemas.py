from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field


class LeaveEntitlementCreate(BaseModel):
    employee_id: UUID
    policy_id: UUID
    entitlement_year: int = Field(ge=2000, le=2200)
    starts_on: date
    ends_on: date
    granted_amount: Decimal = Field(ge=0)


class LeavePeriodInput(BaseModel):
    starts_on: date
    ends_on: date
    amount: Decimal = Field(gt=0)


class LeaveRequestCreate(BaseModel):
    entitlement_id: UUID
    requested_amount: Decimal = Field(gt=0)
    periods: list[LeavePeriodInput] = Field(min_length=1, max_length=50)


class LeaveDecision(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class LeaveAdjustmentCreate(BaseModel):
    entitlement_id: UUID
    amount: Decimal
    reason: str = Field(min_length=3, max_length=500)


class HrEmployeePatch(BaseModel):
    employee_category: str | None = Field(default=None, max_length=80)
    hired_on: date | None = None
    ended_on: date | None = None
    is_active: bool | None = None
    reason: str | None = Field(default=None, max_length=500)
