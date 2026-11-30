"""Contracts for company bank sources, confirmed openings and ledger reads."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from jai.schemas.iban import normalize_iban

_MAX_BANK_BALANCE = Decimal("999999999999999.99")


def _validate_bank_amount(value: Decimal) -> Decimal:
    if value.copy_abs() > _MAX_BANK_BALANCE:
        raise ValueError("The balance exceeds the supported EUR range.")

    # Check the original coefficient so the active Decimal context cannot
    # round away a nonzero digit below the cent position.
    _, digits, exponent = value.as_tuple()
    if isinstance(exponent, int) and exponent < -2 and any(digits[exponent + 2 :]):
        raise ValueError("The balance must be a whole number of cents.")
    return value


type BankAmountInput = Annotated[Decimal, AfterValidator(_validate_bank_amount)]


def _reject_null_character(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Text cannot contain null characters.")
    return value


type NonBlankText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
    AfterValidator(_reject_null_character),
]


class BankSourceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: NonBlankText
    iban: Annotated[str, AfterValidator(normalize_iban)] = Field(
        description="IBAN with valid checksum. Spaces and case are ignored."
    )
    currency: Literal["EUR"] = "EUR"
    replaces_source_id: UUID | None = None


class BankAccountClosure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    closed_on: date = Field(description="The last active bank account day, inclusive.")
    source_reference: NonBlankText = Field(description="Reference to the bank's closure evidence.")


class BankAccountClosureInput(BankAccountClosure):
    @field_validator("closed_on", mode="before")
    @classmethod
    def require_date_string(cls, value: object) -> str:
        if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
            raise ValueError("Enter the last active date as YYYY-MM-DD.")
        return value


class BankOpeningConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0, strict=True, description="Use 0 for the first opening.")
    opening_date: date
    account_opened_on: date | None = Field(
        default=None,
        description="Evidenced date the bank account was first opened. On correction, omit to "
        "preserve the previous date or send null to clear it.",
    )
    account_closure: BankAccountClosureInput | None = Field(
        default=None,
        description="Bank evidence of account termination, requiring contiguous posted statements "
        "through the last active day and a verified terminal balance of exactly zero. On "
        "correction, omit to preserve the evidence or send null to clear it with a reason.",
    )
    balance: BankAmountInput = Field(
        description="EUR balance as a decimal string with up to 15 whole digits "
        "and two decimal places."
    )
    reason: NonBlankText | None = Field(default=None, description="Required for corrections.")

    @field_validator("opening_date", mode="before")
    @classmethod
    def require_date_string(cls, value: object) -> str:
        if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
            raise ValueError("Enter the opening date as YYYY-MM-DD.")
        return value

    @field_validator("account_opened_on", mode="before")
    @classmethod
    def require_account_date_string(cls, value: object) -> str | None:
        return None if value is None else cls.require_date_string(value)

    @field_validator("balance", mode="before", json_schema_input_type=str)
    @classmethod
    def require_balance_string(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("Enter the balance as a decimal string.")
        return value

    @model_validator(mode="after")
    def require_revision_reason(self) -> Self:
        if self.expected_version > 0 and self.reason is None:
            raise ValueError("A reason is required to correct a confirmed opening.")
        if self.account_opened_on is not None and self.account_opened_on > self.opening_date:
            raise ValueError("The account opening date cannot follow the book baseline.")
        return self


class BankOpeningRead(BaseModel):
    version: int
    opening_date: date
    account_opened_on: date | None = None
    account_closure: BankAccountClosure | None = None
    balance: Decimal
    confirmed_at: datetime


class BankSourceRead(BaseModel):
    id: UUID
    label: str
    iban: str
    currency: Literal["EUR"]
    replaces_source_id: UUID | None
    opening: BankOpeningRead | None


class BankSourceListRead(BaseModel):
    items: list[BankSourceRead]


class BankLedgerCoverageGapRead(BaseModel):
    start: date = Field(description="First missing calendar day, inclusive.")
    end: date = Field(description="Last missing calendar day, inclusive.")


class BankLedgerBalanceRead(BaseModel):
    source_id: UUID
    currency: Literal["EUR"]
    balance: Decimal | None
    balance_as_of: date | None
    verification_state: Literal["MISSING_OPENING", "OPENING_CONFIRMED", "VERIFIED"]
    coverage_start: date | None
    coverage_end: date | None
    coverage_gaps: list[BankLedgerCoverageGapRead] = Field(
        default_factory=list,
        description="Missing intervals from the confirmed opening through later posted periods.",
    )


class BankEntryRead(BaseModel):
    id: UUID
    source_id: UUID
    booking_date: date | None
    amount: Decimal
    value_date: date | None = None
    transaction_date: date | None = None
    description: str | None = None
    evidence_count: int = Field(default=0, ge=0)


class BankLedgerRead(BaseModel):
    entries: list[BankEntryRead]
    balances: list[BankLedgerBalanceRead]
    sources: list[BankSourceRead] = Field(
        description="Accounts and current opening versions from the same read as balances."
    )


type BankClosureIssue = Literal[
    "date_before_opening", "coverage_gap", "nonzero_terminal_balance", "statement_after_closure",
]


class BankOpeningConflictDetail(BaseModel):
    code: Literal[
        "BANK_OPENING_VERSION_CONFLICT", "BANK_OPENING_EVIDENCE_CONFLICT",
        "BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT",
    ]
    current_version: int
    closure_issue: BankClosureIssue | None = None


class BankOpeningConflictResponse(BaseModel):
    detail: BankOpeningConflictDetail


class BankSourceConflictDetail(BaseModel):
    code: Literal["BANK_SOURCE_REPLACEMENT_CONFLICT"]


class BankSourceConflictResponse(BaseModel):
    detail: BankSourceConflictDetail
