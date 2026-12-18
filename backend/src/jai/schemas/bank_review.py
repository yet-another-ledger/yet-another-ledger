"""Bank review queue, evidence search and review revision contracts."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from jai.schemas.bank import BankAmountInput, BankEntryRead, BankOpeningConfirm
from jai.schemas.bank_import import BankDateObservation, BankEvidenceLocation
from jai.schemas.bank_links import (
    BankBusinessLinkCandidate,
    BankBusinessLinkKind,
    BankBusinessMatch,
)
from jai.schemas.bank_owner import (
    BankClassification,
    BankClassificationObservation,
    BankDecisionVersionRequest,
    BankVatPeriod,
)
from jai.schemas.book_guard import ClosedBookYearConflictDetail

type BankReviewView = Literal[
    "all",
    "unclassified",
    "high_confidence",
    "no_match",
    "needs_review",
    "deferred",
    "classified",
]
type BankReviewDirection = Literal["inflow", "outflow", "zero"]
type BankReviewLinkStatus = Literal["linked", "unlinked"]
type BankReviewReason = Literal[
    "booking_date_unknown",
    "bank_cutoff_unresolved",
    "classification_unresolved",
    "optional_business_link_missing",
    "bank_evidence_batch",
    "bank_evidence_conflict",
    "duplicate_charge",
    "opposing_supplier_movement",
    "possible_own_transfer",
    "possible_counter_entry",
    "manual_owner_candidate",
    "tax_indicator",
    "private_indicator",
    "platform_indicator",
    "reversal_indicator",
    "confirmed_reversal",
    "document_follow_up",
]
type BankReviewText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]


class BankReviewFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: UUID | None = None
    year: int | None = Field(default=None, ge=2000, le=2100)
    view: BankReviewView = "all"
    classification: BankClassification | None = None
    vat_tax_year: int | None = Field(default=None, ge=2000, le=2100)
    vat_quarter: int | None = Field(default=None, ge=1, le=4)
    link_status: BankReviewLinkStatus | None = None
    direction: BankReviewDirection | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=25, ge=1, le=100)


class BankReviewSearch(BankReviewFilters):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "year": 2026,
                    "view": "unclassified",
                    "text": "synthetic reference",
                    "amount_min": "0.00",
                }
            ],
        }
    )

    booking_from: date | None = None
    booking_to: date | None = None
    amount_min: BankAmountInput | None = Field(default=None, ge=0)
    amount_max: BankAmountInput | None = Field(default=None, ge=0)
    text: BankReviewText | None = None
    anchor_entry_id: UUID | None = Field(
        default=None,
        description="Locate this entry or its first matching successor in worklist order.",
    )

    @model_validator(mode="after")
    def ordered_ranges(self) -> Self:
        if (
            self.booking_from is not None
            and self.booking_to is not None
            and self.booking_from > self.booking_to
        ):
            raise ValueError("Booking range must be in ascending order.")
        if (
            self.amount_min is not None
            and self.amount_max is not None
            and self.amount_min > self.amount_max
        ):
            raise ValueError("Amount range must be in ascending order.")
        return self


class BankReviewSourceNotFound(BaseModel):
    detail: Literal["BANK_SOURCE_NOT_FOUND"]


class BankReviewEntryNotFound(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": "BANK_ENTRY_NOT_FOUND"}]})

    detail: Literal["BANK_ENTRY_NOT_FOUND"]


type BankEvidenceKind = Literal[
    "description", "reference", "remittance", "party", "debtor", "creditor"
]


class BankReviewEvidenceField(BaseModel):
    kind: BankEvidenceKind
    value: str
    location: BankEvidenceLocation
    source_label: str | None = None
    reviewed: bool = False


class BankReviewEvidenceMatch(BaseModel):
    import_id: UUID
    candidate_id: UUID
    fields: list[BankReviewEvidenceField]


type BankReviewUserAction = Literal[
    "defer", "resume", "record_reversal", "require_document", "resolve_document"
]
type BankReviewAction = BankReviewUserAction | Literal["classified"]


class BankReviewDefer(BankDecisionVersionRequest):
    model_config = ConfigDict(json_schema_extra={
        "examples": [{"action": "defer", "expected_version": 0, "reason": "Awaiting statement",
                      "review_date": "2026-03-15"}],
    })

    action: Literal["defer"]
    review_date: date | None = None

    @field_validator("review_date", mode="before")
    @classmethod
    def require_date_string(cls, value: object) -> str | None:
        return None if value is None else BankOpeningConfirm.require_date_string(value)


class BankReviewResume(BankDecisionVersionRequest):
    action: Literal["resume"]


class BankReviewReversal(BankDecisionVersionRequest):
    action: Literal["record_reversal"]
    original_entry_id: UUID


class BankReviewRequireDocument(BankDecisionVersionRequest):
    action: Literal["require_document"]
    related_entry_ids: list[UUID] = Field(default_factory=list, max_length=50)

    @field_validator("related_entry_ids")
    @classmethod
    def unique_entries(cls, values: list[UUID]) -> list[UUID]:
        if len(set(values)) != len(values):
            raise ValueError("Related bank entries must be distinct.")
        return values


class BankReviewResolveDocument(BankDecisionVersionRequest):
    action: Literal["resolve_document"]


type BankReviewCommand = Annotated[
    BankReviewDefer | BankReviewResume | BankReviewReversal |
    BankReviewRequireDocument | BankReviewResolveDocument,
    Field(discriminator="action"),
]


class BankReviewRevision(BaseModel):
    version: int
    previous_version: int | None
    action: BankReviewAction
    reason: str
    actor_id: UUID
    changed_at: datetime
    classification_version: int
    deferred: bool
    review_date: date | None
    document_follow_up: bool
    reversal_entry_id: UUID | None
    reversal_explanation: str | None
    document_related_entry_ids: list[UUID]


class BankReviewHistory(BaseModel):
    current: BankReviewRevision | None = None
    history: list[BankReviewRevision] = Field(default_factory=list)


class BankReviewConflictDetail(BaseModel):
    code: Literal["BANK_REVIEW_STALE", "BANK_REVIEW_ACTION_CONFLICT"]
    current_version: int
    entry_id: UUID


class BankReviewConflictResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": {
        "code": "BANK_REVIEW_STALE", "current_version": 2,
        "entry_id": "00000000-0000-4000-8000-000000000001",
    }}]})

    detail: BankReviewConflictDetail


class BankReviewRiskGroup(BaseModel):
    reason: BankReviewReason
    related_entry_ids: list[UUID] = Field(default_factory=list)
    related_movement_ids: list[UUID] = Field(default_factory=list)
    signed_total: Decimal | None = None


class BankReviewRow(BankEntryRead):
    match: BankBusinessMatch | None = None
    batch_classifiable: bool = False
    batch_version: str | None = None
    direction: BankReviewDirection
    classification: BankClassification
    classification_version: int
    vat_period: BankVatPeriod | None = None
    link_status: BankReviewLinkStatus
    link_version: int
    reasons: list[BankReviewReason]
    review_version: int = 0
    deferred: bool = False
    document_follow_up: bool = False
    risk_groups: list[BankReviewRiskGroup] = Field(default_factory=list)
    close_severity: Literal["blocker", "notice"] | None = None
    evidence_matches: list[BankReviewEvidenceMatch] = Field(default_factory=list)


class BankReviewObservation(BankClassificationObservation):
    fields: list[BankReviewEvidenceField] = Field(default_factory=list)
    dates: list[BankDateObservation] = Field(default_factory=list)


class BankReviewRelatedEntry(BankEntryRead):
    reference: str | None = None
    location: BankEvidenceLocation | None = None


class BankReviewDetail(BankReviewRow):
    model_config = ConfigDict(
        json_schema_extra={"examples": [{
            "id": "00000000-0000-4000-8000-000000000001",
            "source_id": "00000000-0000-4000-8000-000000000002",
            "amount": "20.00",
            "booking_date": "2026-01-02",
            "value_date": None,
            "transaction_date": None,
            "direction": "inflow",
            "classification": "UNCLASSIFIED",
            "classification_version": 0,
            "link_status": "unlinked",
            "link_version": 0,
            "reasons": ["classification_unresolved"],
            "observations": [],
            "evidence_matches": [],
        }]},
    )

    review: BankReviewHistory = Field(default_factory=BankReviewHistory)
    review_actions: list[BankReviewUserAction] = Field(default_factory=list)
    review_closed_year: ClosedBookYearConflictDetail | None = None
    reversal_candidate_ids: list[UUID] = Field(default_factory=list)
    related_entries: list[BankReviewRelatedEntry] = Field(default_factory=list)
    candidates: list[BankBusinessLinkCandidate] = Field(default_factory=list)
    observations: list[BankReviewObservation] = Field(default_factory=list)


class BankReviewCounts(BaseModel):
    all: int
    unclassified: int
    high_confidence: int
    no_match: int = 0
    needs_review: int
    deferred: int
    classified: int


class BankReviewList(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "items": [],
                    "counts": {
                        "all": 0,
                        "unclassified": 0,
                        "high_confidence": 0,
                        "no_match": 0,
                        "needs_review": 0,
                        "deferred": 0,
                        "classified": 0,
                    },
                    "total": 0,
                    "signed_total": "0.00",
                    "ledger_count": 0,
                    "unknown_booking_dates_excluded": 0,
                    "page": 1,
                    "page_size": 25,
                }
            ],
        }
    )

    items: list[BankReviewRow]
    batch_scope_version: str | None = None
    batch_eligible_count: int = 0
    counts: BankReviewCounts
    total: int
    signed_total: Decimal
    ledger_count: int
    unknown_booking_dates_excluded: int
    page: int
    page_size: int
    anchor_result_id: UUID | None = Field(
        default=None,
        description="Located entry on the returned page, if the requested anchor resolves.",
    )


class BankReviewLinkSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "examples": [{"kind": "PURCHASE", "text": "Synthetic supplier"}, {}],
    })

    kind: BankBusinessLinkKind | None = None
    text: BankReviewText | None = None
