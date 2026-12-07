from datetime import date
from typing import Any
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field


class DepartmentCreate(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=2, max_length=160)


class DepartmentPatch(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=40)
    name: str | None = Field(default=None, min_length=2, max_length=160)
    is_active: bool | None = None


class LocationCreate(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=2, max_length=160)
    owner_department_id: UUID | None = None


class LocationPatch(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=40)
    name: str | None = Field(default=None, min_length=2, max_length=160)
    owner_department_id: UUID | None = None
    is_active: bool | None = None


class EmployeeCreate(BaseModel):
    employee_no: str = Field(min_length=1, max_length=40)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    department_id: UUID | None = None
    supervisor_employee_id: UUID | None = None
    employee_category: str | None = Field(default=None, max_length=80)
    hired_on: date | None = None


class EmployeePatch(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    department_id: UUID | None = None
    supervisor_employee_id: UUID | None = None
    employee_category: str | None = Field(default=None, max_length=80)
    hired_on: date | None = None
    ended_on: date | None = None
    is_active: bool | None = None


class SupervisorSet(BaseModel):
    supervisor_employee_id: UUID | None


class DepartmentManagerSet(BaseModel):
    manager_employee_id: UUID


class EmployeeImportCreate(BaseModel):
    source_name: str | None = Field(default=None, max_length=200)
    rows: list[dict[str, Any]] = Field(min_length=1, max_length=2000)
