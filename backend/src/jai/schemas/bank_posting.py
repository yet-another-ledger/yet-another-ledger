"""Contracts for reviewing and confirming an entire bank statement file."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from jai.schemas.bank import NonBlankText
from jai.schemas.bank_import import (
    BankEvidenceLocation,
    BankImportStatus,
    BankImportVersionRequest,
    BankReviewDiagnostic,
    BankStatementFormat,
)
from jai.schemas.book_guard import ClosedBookYearConflictDetail


class BankPostingKeepBoth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["KEEP_BOTH"]
    candidate_id: UUID
    reason: NonBlankText


class BankPostingLinkExisting(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["LINK_EXISTING"]
    candidate_id: UUID
    entry_id: UUID
    reason: NonBlankText


type BankPostingDecision = Annotated[
    BankPostingKeepBoth | BankPostingLinkExisting, Field(discriminator="action")
]


class BankPostingReviewRequest(BankImportVersionRequest):
    decisions: list[BankPostingDecision] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_unique_candidates(self) -> Self:
        if len({decision.candidate_id for decision in self.decisions}) != len(self.decisions):
            raise ValueError("Each candidate can be resolved once per request.")
        return self


class BankPostingEvidenceEffect(BaseModel):
    years: list[int]
    evidence_only: bool


class BankPostingRequest(BankPostingReviewRequest):
    evidence_reason: NonBlankText | None = Field(
        default=None, description="Why this original supplements the identified closed books.",
    )
    expected_evidence: BankPostingEvidenceEffect | None = Field(
        default=None, description="The closed-book effect shown in the confirmation plan.",
    )

    @model_validator(mode="after")
    def require_acknowledged_evidence_reason(self) -> Self:
        if (
            self.expected_evidence is not None
            and self.expected_evidence.years
            and self.evidence_reason is None
        ):
            raise ValueError("A reason is required to add evidence to closed books.")
        return self


class BankPostingObservation(BaseModel):
    import_id: UUID
    review_version: int
    statement_id: UUID
    candidate_id: UUID
    filename: str
    format: BankStatementFormat
    location: BankEvidenceLocation
    amount: Decimal | None
    booking_date: date | None
    value_date: date | None
    transaction_date: date | None
    balance_before: Decimal | None
    balance_after: Decimal | None
    description: str | None
    reference: str | None


class BankPostingIssue(BaseModel):
    code: Literal[
        "NO_GROUPS",
        "NOT_REVIEWABLE",
        "REVIEW_INCOMPLETE",
        "SOURCE_REQUIRED",
        "OPENING_REQUIRED",
        "CURRENCY_MISMATCH",
        "BALANCE_MISMATCH",
        "BALANCE_CHAIN_CONFLICT",
        "ACCOUNT_OPENING_DATE_CONFLICT",
        "ACCOUNT_CLOSURE_DATE_CONFLICT",
        "COVERAGE_GAP",
        "SUMMARY_ONLY",
        "BANK_IDENTITY_CONFLICT",
        "UNRESOLVED_DATE",
        "OVERLAP_REVIEW_REQUIRED",
        "INVALID_OVERLAP_DECISION",
    ]
    message: str
    candidate_id: UUID | None = None
    location: BankEvidenceLocation | None = None
    review_diagnostics: list[BankReviewDiagnostic] = Field(
        default_factory=list,
        description=(
            "Active preview occurrences that fully explain this posting issue. "
            "An empty list means the posting issue needs its own guidance."
        ),
    )
    expected_balance: Decimal | None = None
    reported_balance: Decimal | None = None
    account_opened_on: date | None = None
    account_closed_on: date | None = None


class BankPostingMatch(BaseModel):
    entry_id: UUID
    can_link: bool
    observations: list[BankPostingObservation]


class BankPostingOverlap(BaseModel):
    incoming: BankPostingObservation
    matches: list[BankPostingMatch]
    can_keep_both: bool


class BankPostingGroup(BaseModel):
    statement_id: UUID
    source_id: UUID | None
    account_identifier: str | None
    currency: str | None
    coverage_start: date | None
    coverage_end: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    booked_movement: Decimal | None
    state: Literal["VERIFIED", "REVIEW_REQUIRED", "BLOCKED"]
    entry_count: int
    new_entries: int
    linked_entries: int
    issues: list[BankPostingIssue]
    overlaps: list[BankPostingOverlap]


class BankPostingEvidenceMatch(BaseModel):
    observation: BankPostingObservation
    entry_id: UUID
    action: Literal["MATCH", "LINK_EXISTING"]
    reason: str | None
    evidence_years: list[int]


class BankPostingGroupResult(BaseModel):
    statement_id: UUID
    source_id: UUID
    coverage_start: date
    coverage_end: date
    opening_balance: Decimal
    closing_balance: Decimal
    new_entries: int
    linked_entries: int
    evidence_years: list[int] = Field(default_factory=list)
    evidence_matches: list[BankPostingEvidenceMatch] = Field(default_factory=list)


class BankPostingResult(BaseModel):
    confirmation_id: UUID
    import_id: UUID
    review_version: int
    confirmed_at: datetime
    new_entries: int
    linked_entries: int
    groups: list[BankPostingGroupResult]
    evidence_years: list[int] = Field(default_factory=list)


class BankPostingPlan(BaseModel):
    import_id: UUID
    review_version: int
    status: BankImportStatus
    state: Literal["READY", "REVIEW_REQUIRED", "BLOCKED", "CONFIRMED"]
    groups: list[BankPostingGroup]
    issues: list[BankPostingIssue]
    confirmation: BankPostingResult | None
    closed_year_conflict: ClosedBookYearConflictDetail | None = None
    evidence_years: list[int] = Field(default_factory=list)
    evidence_only: bool = Field(
        default=False, description="Confirming the whole file only adds evidence to closed books.",
    )


class BankPostingConflictDetail(BaseModel):
    code: Literal[
        "BANK_IMPORT_VERSION_CONFLICT",
        "BANK_IMPORT_IDENTITY_CONFLICT",
        "BANK_IMPORT_POSTING_BLOCKED",
        "BANK_IMPORT_OVERLAP_CONFLICT",
        "BANK_IMPORT_ALREADY_CONFIRMED",
        "BANK_IMPORT_EFFECT_CONFLICT",
    ]
    current_review_version: int
    plan: BankPostingPlan


class BankPostingConflictResponse(BaseModel):
    detail: BankPostingConflictDetail
