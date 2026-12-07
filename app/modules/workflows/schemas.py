from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class WorkflowDecision(BaseModel):
    comment: str | None = Field(default=None, max_length=1000)


class WorkflowRejection(BaseModel):
    reason: str = Field(min_length=3, max_length=1000)


class WorkflowReassignment(BaseModel):
    to_user_id: UUID
    reason: str = Field(min_length=3, max_length=1000)


class WorkflowMigration(BaseModel):
    version_id: UUID


class WorkflowTriggerUpdate(BaseModel):
    trigger_key: str | None = Field(default=None, max_length=80)


class WorkflowDefinitionCreate(BaseModel):
    code: str = Field(min_length=2, max_length=80)
    name: str = Field(min_length=2, max_length=160)


class WorkflowStepInput(BaseModel):
    step_key: str = Field(min_length=1, max_length=80)
    step_order: int = Field(gt=0)
    approver_role_id: UUID | None = None
    required_permission_id: UUID | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class WorkflowStepsReplace(BaseModel):
    steps: list[WorkflowStepInput] = Field(min_length=1, max_length=50)


class WorkflowDraft(BaseModel):
    version_id: UUID
