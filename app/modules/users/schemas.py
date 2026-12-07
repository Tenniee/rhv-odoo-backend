from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr


class AdminPasswordReset(BaseModel):
    new_password: SecretStr = Field(min_length=12, max_length=256)


class UserCreate(BaseModel):
    employee_id: UUID | None = None
    username: str = Field(min_length=3, max_length=120)
    email: EmailStr | None = None
    password: SecretStr = Field(min_length=12, max_length=256)


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: UUID | None = None
    username: str | None = Field(default=None, min_length=3, max_length=120)
    email: EmailStr | None = None
    is_active: bool | None = None


class RoleCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)


class RoleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None


class RolePermissions(BaseModel):
    permission_ids: list[UUID]


class UserRoleAssignment(BaseModel):
    role_id: UUID
    department_id: UUID | None = None
    location_id: UUID | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None


class UserRolesReplace(BaseModel):
    assignments: list[UserRoleAssignment]


class DelegationCreate(BaseModel):
    delegate_user_id: UUID
    permission_id: UUID | None = None
    department_id: UUID | None = None
    location_id: UUID | None = None
    valid_from: datetime
    valid_to: datetime
    reason: str = Field(min_length=3, max_length=500)
    all_products: bool = True
    product_ids: list[UUID] = Field(default_factory=list, max_length=500)

