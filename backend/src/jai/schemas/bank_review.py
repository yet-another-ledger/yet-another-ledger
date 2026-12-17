"""Read-only bank worklist and private search contracts."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from jai.schemas.bank import BankAmountInput, BankEntryRead
from jai.schemas.bank_import import BankDateObservation, BankEvidenceLocation
from jai.schemas.bank_links import BankBusinessLinkKind
from jai.schemas.bank_owner import BankClassification, BankClassificationObservation

type BankReviewView = Literal[
    "all",
    "unclassified",
    "high_confidence",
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


class BankReviewRow(BankEntryRead):
    direction: BankReviewDirection
    classification: BankClassification
    classification_version: int
    link_status: BankReviewLinkStatus
    link_version: int
    reasons: list[BankReviewReason]
    close_severity: Literal["blocker", "notice"] | None = None
    evidence_matches: list[BankReviewEvidenceMatch] = Field(default_factory=list)


class BankReviewObservation(BankClassificationObservation):
    fields: list[BankReviewEvidenceField] = Field(default_factory=list)
    dates: list[BankDateObservation] = Field(default_factory=list)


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

    observations: list[BankReviewObservation] = Field(default_factory=list)


class BankReviewCounts(BaseModel):
    all: int
    unclassified: int
    high_confidence: int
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
    counts: BankReviewCounts
    total: int
    signed_total: Decimal
    ledger_count: int
    unknown_booking_dates_excluded: int
    page: int
    page_size: int


class BankReviewLinkSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: BankBusinessLinkKind | None = None
    text: BankReviewText | None = None
