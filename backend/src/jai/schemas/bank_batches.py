"""Selection, preview and commit contracts for posted bank classifications."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from jai.schemas.bank import NonBlankText
from jai.schemas.bank_links import (
    BankBusinessLinkConfirm,
    BankBusinessLinkRead,
    BankBusinessMatchReason,
)
from jai.schemas.bank_owner import BankClassification
from jai.schemas.bank_review import BankReviewReason, BankReviewSearch
from jai.schemas.book_guard import ClosedBookYearConflictDetail

BATCH_LIMIT = 500
type BatchCategory = Literal["BUSINESS_PAYMENT", "PLATFORM_SETTLEMENT"]
type BatchDigest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
type BatchPreviewDigest = Annotated[
    str, Field(pattern=r"^[a-f0-9]{64}(?:\.[A-Za-z0-9_=-]+)?$", max_length=100_000)
]
type BatchEntryIds = Annotated[list[UUID], Field(max_length=BATCH_LIMIT)]
type BatchExclusion = Literal[
    "already_classified", "zero_amount", "closed_year", "link_conflict",
    "individual_match_review", "decision_changed", "scope_changed", "selection_expired",
    "match_required", "target_unavailable", "allocation_conflict",
] | BankReviewReason | BankBusinessMatchReason


class BatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BankBatchEntrySelection(BatchInput):
    entry_id: UUID
    version: BatchDigest


class BankBatchExplicitSelection(BatchInput):
    kind: Literal["explicit"]
    entries: list[BankBatchEntrySelection] = Field(min_length=1, max_length=BATCH_LIMIT)

    @model_validator(mode="after")
    def unique_entries(self) -> Self:
        if len({item.entry_id for item in self.entries}) != len(self.entries):
            raise ValueError("Entry IDs must be unique.")
        return self


class BankBatchScopeSelection(BatchInput):
    kind: Literal["scope"]
    filters: BankReviewSearch
    scope_version: BatchDigest
    exclusions: BatchEntryIds = Field(default_factory=list)


class BankBatchSelectionRequest(BatchInput):
    model_config = ConfigDict(json_schema_extra={"examples": [{"selection": {
        "kind": "explicit", "entries": [{
            "entry_id": "00000000-0000-4000-8000-000000000001", "version": "a" * 64,
        }],
    }}]})

    selection: BankBatchExplicitSelection | BankBatchScopeSelection = Field(discriminator="kind")


class BankBatchSelection(BaseModel):
    token: str
    entry_ids: list[UUID]
    matching_count: int
    expires_at: datetime


class BankBatchPlan(BatchInput):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "action": "classify_only", "selection_token": "<token from selection>",
        "exclusions": [], "classification": "BUSINESS_PAYMENT",
        "purpose_verified": True, "reason": "Verified ordinary business payments",
    }]})

    action: Literal["classify_only"]
    selection_token: str = Field(min_length=1, max_length=100_000)
    exclusions: BatchEntryIds = Field(default_factory=list)
    classification: BatchCategory
    purpose_verified: Literal[True]
    reason: NonBlankText = Field(max_length=4000)

    @field_validator("purpose_verified", mode="before")
    @classmethod
    def require_explicit_confirmation(cls, value: object) -> object:
        if value is not True:
            raise ValueError("Purpose must be explicitly verified.")
        return value


class BankBatchMatchPlan(BatchInput):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "action": "confirm_matches", "selection_token": "<token from selection>",
        "reason": "Verified matching business payments",
    }]})

    action: Literal["confirm_matches"]
    selection_token: str = Field(min_length=1, max_length=100_000)
    exclusions: BatchEntryIds = Field(default_factory=list)
    reason: NonBlankText = Field(max_length=4000)


class BankBatchCorrectionPlan(BatchInput):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "action": "correct", "original_batch_id": "00000000-0000-4000-8000-000000000001",
        "exclusions": [], "reason": "Corrected the original decision",
    }]})

    action: Literal["correct"]
    original_batch_id: UUID
    exclusions: BatchEntryIds = Field(default_factory=list)
    reason: NonBlankText = Field(max_length=4000)


type BankBatchActionPlan = Annotated[
    BankBatchPlan | BankBatchMatchPlan | BankBatchCorrectionPlan, Field(discriminator="action")
]


class BankReviewedPlan(BankBusinessLinkConfirm):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "entry_id": "00000000-0000-4000-8000-000000000001",
        "entry_version": "a" * 64, "expected_version": 0,
        "action": "confirm_reviewed", "classification": "BUSINESS_PAYMENT",
        "purpose_verified": True, "reason": "Verified this entry against the selected record",
        "targets": [{"kind": "PURCHASE", "id": "00000000-0000-4000-8000-000000000002"}],
    }]})

    action: Literal["confirm_reviewed"]
    entry_id: UUID
    entry_version: BatchDigest
    classification: BatchCategory
    purpose_verified: Literal[True]
    reason: NonBlankText = Field(max_length=4000)

    @field_validator("purpose_verified", mode="before")
    @classmethod
    def require_explicit_confirmation(cls, value: object) -> object:
        return BankBatchPlan.require_explicit_confirmation(value)


class BankBatchCommit(BatchInput):
    command_id: UUID
    plan: BankBatchActionPlan
    digest: BatchPreviewDigest


class BankReviewedCommit(BatchInput):
    command_id: UUID
    plan: BankReviewedPlan
    digest: BatchPreviewDigest


class BankBatchItem(BaseModel):
    entry_id: UUID
    source_id: UUID
    booking_date: date | None
    description: str | None
    amount: Decimal
    before: BankClassification
    after: BankClassification
    before_classification_version: int
    after_classification_version: int
    link_version: int
    review_version: int
    preserved_link: BankBusinessLinkRead | None
    added_link: BankBusinessLinkRead | None = None
    removed_link: BankBusinessLinkRead | None = None
    after_link_version: int | None = None
    reasons: list[BatchExclusion] = Field(default_factory=list)


class BankBatchTotals(BaseModel):
    source_id: UUID
    incoming: Decimal
    outgoing: Decimal


class BankBatchPreview(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "items": [], "totals": [], "included": 0, "skipped": 0, "digest": None,
    }]})

    items: list[BankBatchItem]
    totals: list[BankBatchTotals]
    included: int
    skipped: int
    digest: BatchPreviewDigest | None


class BankBatchReceipt(BaseModel):
    id: UUID
    action: Literal["classify_only", "confirm_matches", "correct", "confirm_reviewed"]
    original_batch_id: UUID | None = None
    reason: str
    actor_id: UUID
    changed_at: datetime
    items: list[BankBatchItem]
    remaining_unclassified: int


class BankBatchSummary(BaseModel):
    id: UUID
    action: Literal["classify_only", "confirm_matches", "correct"]
    changed_at: datetime


class BankBatchHistory(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"items": [], "total": 0}]})

    items: list[BankBatchSummary]
    total: int


class BankBatchChange(BaseModel):
    entry_id: UUID
    reasons: list[BatchExclusion]


class BankBatchConflictDetail(BaseModel):
    code: Literal[
        "BANK_BATCH_SELECTION_STALE", "BANK_BATCH_SELECTION_INVALID", "BANK_BATCH_TOO_LARGE",
        "BANK_BATCH_PREVIEW_STALE", "BANK_BATCH_COMMAND_REUSED", "BANK_BATCH_NOT_CORRECTABLE",
    ]
    changes: list[BankBatchChange] = Field(default_factory=list)
    resolution: Literal["refresh_selection", "refresh_preview", "use_new_command"]


class BankBatchConflictResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": {
        "code": "BANK_BATCH_PREVIEW_STALE",
        "changes": [],
        "resolution": "refresh_preview",
    }}]})

    detail: BankBatchConflictDetail


class BankBatchClosedYearConflictDetail(ClosedBookYearConflictDetail):
    changes: list[BankBatchChange] = Field(min_length=1, max_length=BATCH_LIMIT)


class BankBatchClosedYearConflictResponse(BaseModel):
    detail: BankBatchClosedYearConflictDetail


class BankBatchNotFoundResponse(BaseModel):
    detail: Literal["BANK_ENTRY_NOT_FOUND", "BANK_SOURCE_NOT_FOUND", "BANK_BATCH_NOT_FOUND"]
