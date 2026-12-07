from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


AccountType = Literal["asset", "liability", "equity", "revenue", "expense"]
CashFlowClass = Literal["operating", "investing", "financing", "non_cash"]


class AccountCreate(BaseModel):
    code: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=160)
    account_type: AccountType
    description: str | None = Field(default=None, max_length=500)
    account_group: str = Field(default="Unclassified", min_length=1, max_length=100)
    parent_account_id: UUID | None = None
    allows_reconciliation: bool = False
    is_cash_account: bool = False
    posting_allowed: bool = True
    cash_flow_class: CashFlowClass = "operating"


class AccountPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None
    account_group: str | None = Field(default=None, min_length=1, max_length=100)
    allows_reconciliation: bool | None = None
    is_cash_account: bool | None = None
    cash_flow_class: CashFlowClass | None = None


class AnalyticDistributionItem(BaseModel):
    analytic_account_id: UUID
    percentage: Decimal = Field(gt=0, le=100, max_digits=7, decimal_places=4)


class JournalLineInput(BaseModel):
    account_id: UUID
    description: str = Field(min_length=1, max_length=300)
    debit: Decimal = Field(default=Decimal("0"), ge=0, max_digits=20, decimal_places=2)
    credit: Decimal = Field(default=Decimal("0"), ge=0, max_digits=20, decimal_places=2)
    department_id: UUID | None = None
    partner_type: Literal["supplier", "customer"] | None = None
    partner_id: UUID | None = None
    analytic_distribution: dict[str, list[AnalyticDistributionItem]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def one_side_only(self):
        if (self.debit > 0) == (self.credit > 0):
            raise ValueError("Enter an amount as either debit or credit, not both.")
        if (self.partner_type is None) != (self.partner_id is None):
            raise ValueError("Choose both a partner type and partner, or leave both blank.")
        for dimension, shares in self.analytic_distribution.items():
            if not dimension or not shares or sum((item.percentage for item in shares), Decimal("0")) != Decimal("100"):
                raise ValueError("Each analytic distribution must add up to exactly 100 percent.")
        return self


class JournalCreate(BaseModel):
    reference: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=500)
    entry_date: date
    finance_period_id: UUID
    source_type: str | None = Field(default=None, max_length=80)
    source_id: UUID | None = None
    idempotency_key: str | None = Field(default=None, max_length=200)
    lines: list[JournalLineInput] = Field(min_length=2, max_length=200)

    @model_validator(mode="after")
    def balanced(self):
        debit = sum((line.debit for line in self.lines), Decimal("0"))
        credit = sum((line.credit for line in self.lines), Decimal("0"))
        if debit <= 0 or debit != credit:
            raise ValueError("Journal debits and credits must be equal and greater than zero.")
        return self


class JournalPatch(BaseModel):
    reference: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=500)
    entry_date: date
    finance_period_id: UUID
    lines: list[JournalLineInput] = Field(min_length=2, max_length=200)

    @model_validator(mode="after")
    def balanced(self):
        debit = sum((line.debit for line in self.lines), Decimal("0"))
        credit = sum((line.credit for line in self.lines), Decimal("0"))
        if debit <= 0 or debit != credit:
            raise ValueError("Journal debits and credits must be equal and greater than zero.")
        return self


class JournalReversal(BaseModel):
    reference: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=3, max_length=500)
    entry_date: date
    finance_period_id: UUID


class AccountRoleUpdate(BaseModel):
    account_id: UUID


class CategoryAccountUpdate(BaseModel):
    entry_kind: Literal["revenue", "expense"]
    category_key: str = Field(min_length=1, max_length=100)
    account_id: UUID


class FinanceImportDescriptionRulePatch(BaseModel):
    category_key: str = Field(min_length=1, max_length=100)


class DepartmentRevenueAccountUpsert(BaseModel):
    department_id: UUID
    service_key: str = Field(default="general", min_length=1, max_length=80, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    account_id: UUID
    reference_prefix: str = Field(min_length=1, max_length=20, pattern=r"^[A-Z0-9][A-Z0-9-]*$")
    analytic_account_id: UUID | None = None


class AnalyticAccountCreate(BaseModel):
    dimension_key: str = Field(min_length=1, max_length=60, pattern=r"^[a-z][a-z0-9_]*$")
    code: str = Field(min_length=1, max_length=60)
    name: str = Field(min_length=1, max_length=160)


class ProductCategoryAccountUpdate(BaseModel):
    revenue_account_id: UUID | None = None
    expense_account_id: UUID | None = None
    inventory_account_id: UUID | None = None

    @model_validator(mode="after")
    def at_least_one_account(self):
        if not any((self.revenue_account_id, self.expense_account_id, self.inventory_account_id)):
            raise ValueError("Choose at least one account mapping.")
        return self


class AccountingExceptionResolve(BaseModel):
    journal_entry_id: UUID
    resolution_note: str = Field(min_length=3, max_length=500)
