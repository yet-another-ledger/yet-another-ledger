"""Private funding preview and audited exception decisions."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from pydantic.config import JsonDict

from jai.schemas.book_guard import ClosedBookYearConflictDetail

type FundingTargetKind = Literal["BANK", "MANUAL", "SUPPLEMENT", "BANK_PAYMENT"]
type FundingAction = Literal["already_recorded", "separate_events"]
type FundingVersion = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class FundingSource(BaseModel):
    expense_id: UUID
    trip_id: UUID | None
    asset_id: UUID | None
    recurring_expense_id: UUID | None
    date: date
    reference: str | None
    currency: str
    original_gross: Decimal
    exchange_rate: Decimal
    base_currency: str | None
    locked_base_gross: Decimal
    amount: Decimal | None
    version: FundingVersion


class FundingTarget(BaseModel):
    id: UUID
    kind: FundingTargetKind
    year: int | None
    date: date | None
    bank_entry_id: UUID | None
    amount: Decimal
    reference: str | None
    version: FundingVersion


class FundingResolution(BaseModel):
    version: int
    action: FundingAction
    covered_amount: Decimal | None
    reason: str
    actor_id: UUID
    changed_at: datetime


type FundingOverlapCode = Literal[
    "SHARED_EVIDENCE", "AMOUNT_AND_DATE", "AGGREGATE_SUPPLEMENT",
    "REIMBURSEMENT_LINK", "BANK_PAYMENT_LINK", "POSSIBLE_REIMBURSEMENT",
]


class FundingOverlap(BaseModel):
    target: FundingTarget
    code: FundingOverlapCode
    allowed_actions: list[FundingAction]
    maximum_coverage: Decimal | None
    state: Literal["unresolved", "resolved", "stale"]
    decision: FundingResolution | None


class FundingItem(BaseModel):
    source: FundingSource
    covered_amount: Decimal
    net_amount: Decimal | None
    overlaps: list[FundingOverlap]


class FundingSubtotal(BaseModel):
    gross: Decimal
    covered: Decimal
    net: Decimal
    unresolved_sources: int


_EMPTY_SUBTOTAL: JsonDict = {
    "gross": "0.00", "covered": "0.00", "net": "0.00", "unresolved_sources": 0,
}
_EXAMPLE_ID = "00000000-0000-4000-8000-000000000001"
_EXAMPLE_TARGET = "00000000-0000-4000-8000-000000000002"


class BookOwnerFundingTotals(BaseModel):
    base_currency: str
    bank_contributions: Decimal
    manual_contributions: Decimal
    purchases: FundingSubtotal
    mileage: FundingSubtotal


class LaterFundingConflict(BaseModel):
    expense_id: UUID
    bank_entry_id: UUID | None
    booking_on: date | None
    expense_reference: str | None
    code: FundingOverlapCode
    source_year: int | None = None
    target: FundingTarget | None = None


class FrozenFundingOverlap(BaseModel):
    expense_id: UUID
    expense_reference: str | None
    source_year: int
    target: FundingTarget
    code: FundingOverlapCode


class PrivateFundingPreview(BookOwnerFundingTotals):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "year": 2026, "closed": False, "base_currency": "EUR", "basis": "a" * 64,
        "bank_contributions": "0.00", "manual_contributions": "0.00",
        "purchases": _EMPTY_SUBTOTAL, "mileage": _EMPTY_SUBTOTAL, "items": [],
    }]})

    year: int
    closed: bool
    basis: FundingVersion
    legacy_snapshot: bool = False
    items: list[FundingItem]
    later_conflicts: list[LaterFundingConflict] = Field(
        default_factory=list,
        description="Live notices on a closed funding review. Excluded from the frozen basis.",
    )
    frozen_overlaps: list[FrozenFundingOverlap] = Field(
        default_factory=list,
        description="Unresolved overlaps between this year's contributions and active closes.",
    )


class _FundingCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expense_id: UUID
    target_id: UUID
    target_kind: FundingTargetKind
    expected_basis: FundingVersion
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class FundingAlreadyRecorded(_FundingCommand):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "expense_id": _EXAMPLE_ID, "target_id": _EXAMPLE_TARGET, "target_kind": "MANUAL",
        "expected_basis": "a" * 64, "reason": "The manual entry records this purchase.",
        "action": "already_recorded", "covered_amount": "121.00",
    }]})

    action: Literal["already_recorded"]
    covered_amount: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=3)]


class FundingSeparateEvents(_FundingCommand):
    action: Literal["separate_events"]


type FundingCommand = Annotated[
    FundingAlreadyRecorded | FundingSeparateEvents, Field(discriminator="action")
]


type FundingConflictCode = Literal[
    "FUNDING_STALE", "FUNDING_ACTION_UNAVAILABLE", "FUNDING_CAPACITY",
]


class FundingDecisionConflictDetail(BaseModel):
    code: FundingConflictCode
    expense_id: UUID
    target_id: UUID


class FundingDecisionConflict(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "detail": {
            "code": "FUNDING_STALE", "expense_id": _EXAMPLE_ID, "target_id": _EXAMPLE_TARGET,
        },
    }]})

    detail: FundingDecisionConflictDetail | ClosedBookYearConflictDetail


class FundingSourceNotFound(BaseModel):
    detail: Literal["FUNDING_SOURCE_NOT_FOUND"]
