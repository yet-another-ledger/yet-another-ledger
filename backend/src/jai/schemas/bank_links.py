"""Trace-only links from a posted bank entry to existing business records."""

from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from jai.schemas.bank import BankAmountInput, BankOpeningConfirm, NonBlankText

type BankBusinessLinkKind = Literal["INVOICE", "PAYMENT", "REFUND", "PURCHASE"]
type BankBusinessLinkMatchSource = Literal["REFERENCE", "DESCRIPTION", "REMITTANCE"]
type BankBusinessMatchReason = Literal[
    "complete_reference", "linked_invoice_reference", "exact_party", "exact_amount",
    "within_seven_days", "outside_seven_days", "party_mismatch", "reference_conflict",
    "ambiguous_reference", "missing_date", "amount_difference", "currency_not_comparable",
    "private_purchase", "individual_target", "target_in_use", "historical_overlap",
    "competing_targets", "competing_entries", "conflicting_decision", "deferred",
]


class BankBusinessLinkTarget(BaseModel):
    kind: BankBusinessLinkKind
    id: UUID
    number: str | None
    label: str | None
    date: date
    amount: Decimal = Field(description="Signed amount in the business record's currency.")
    currency: str
    comparable_amount: Decimal | None = Field(
        description="Signed amount in EUR when directly comparable to the bank entry."
    )


class BankBusinessLinkCandidate(BankBusinessLinkTarget):
    match_sources: list[BankBusinessLinkMatchSource]
    reasons: list[BankBusinessMatchReason] = Field(default_factory=list)
    related_settlement_id: UUID | None = None
    related_settlement_number: str | None = None
    payment_invoice_id: UUID | None = None
    available_amount: Decimal | None = None
    difference: Decimal | None = None
    bank_date: date | None = None
    bank_date_kind: Literal["BOOKING", "TRANSACTION"] | None = None
    date_gap: int | None = None


class BankBusinessMatch(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {
            "rule_version": "v1", "status": "high_confidence",
            "suggested": {
                "kind": "PURCHASE", "id": "00000000-0000-4000-8000-000000000001",
                "number": "SYN-001", "label": "Synthetic supplier", "date": "2026-03-02",
                "amount": "-120.00", "currency": "EUR", "comparable_amount": "-120.00",
                "match_sources": ["REFERENCE"], "available_amount": "120.00",
                "difference": "0.00", "bank_date": "2026-03-05", "bank_date_kind": "BOOKING",
                "date_gap": 3,
                "reasons": ["complete_reference", "exact_amount", "within_seven_days"],
            },
            "reasons": [], "competing_entry_ids": [],
        },
        {
            "rule_version": "v1", "status": "no_match", "suggested": None,
            "reasons": [], "competing_entry_ids": [],
        },
    ]})

    rule_version: Literal["v1"] = "v1"
    status: Literal["high_confidence", "needs_review", "no_match"]
    suggested: BankBusinessLinkCandidate | None = None
    reasons: list[BankBusinessMatchReason] = Field(default_factory=list)
    competing_entry_ids: list[UUID] = Field(default_factory=list)


class BankBusinessLinkTargetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: BankBusinessLinkKind
    id: UUID
    allocated_amount: BankAmountInput | None = Field(
        default=None,
        gt=0,
        description="Optional positive EUR portion. The server applies the target's sign.",
    )

    @field_validator("allocated_amount", mode="before", json_schema_input_type=str | None)
    @classmethod
    def require_amount_string(cls, value: object) -> str | None:
        if value is None:
            return None
        return BankOpeningConfirm.require_balance_string(value)


class BankBusinessLinkCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0, strict=True)
    reason: NonBlankText


class BankBusinessLinkConfirm(BankBusinessLinkCommand):
    targets: list[BankBusinessLinkTargetInput] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def require_distinct_targets(self) -> Self:
        if len({(target.kind, target.id) for target in self.targets}) != len(self.targets):
            raise ValueError("Each business target may only appear once per confirmation.")
        return self


class BankBusinessLinkAllocation(BaseModel):
    target: BankBusinessLinkTarget
    allocated_amount: Decimal | None


class BankBusinessLinkRead(BaseModel):
    targets: list[BankBusinessLinkAllocation]
    bank_amount: Decimal
    business_amount: Decimal | None = Field(description="Signed, comparable group total in EUR.")
    difference: Decimal | None = Field(description="Bank amount less the signed business amount.")


class BankBusinessLinkRevisionRead(BaseModel):
    version: int
    action: Literal["CONFIRM", "REMOVE"]
    reason: str
    actor_id: UUID
    changed_at: datetime
    link: BankBusinessLinkRead


class BankBusinessLinksRead(BaseModel):
    entry_id: UUID
    bank_amount: Decimal
    currency: Literal["EUR"]
    version: int
    candidates: list[BankBusinessLinkCandidate]
    match: BankBusinessMatch | None = None
    confirmed: BankBusinessLinkRead | None
    history: list[BankBusinessLinkRevisionRead]


type BankBusinessLinkConflictCode = Literal[
    "BANK_BUSINESS_LINK_VERSION_CONFLICT",
    "BANK_BUSINESS_LINK_ALREADY_CONFIRMED",
    "BANK_BUSINESS_LINK_NOT_CONFIRMED",
    "BANK_BUSINESS_LINK_DIRECTION_MISMATCH",
    "BANK_BUSINESS_LINK_INVALID_ALLOCATION",
    "BANK_BUSINESS_LINK_OVERLAPPING_TARGETS",
    "BANK_BUSINESS_LINK_CAPACITY_EXCEEDED",
    "BANK_BUSINESS_LINK_VAT_CONFLICT",
]


class BankBusinessLinkConflictDetail(BaseModel):
    code: BankBusinessLinkConflictCode
    current_version: int


class BankBusinessLinkConflictResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": {
        "code": "BANK_BUSINESS_LINK_CAPACITY_EXCEEDED", "current_version": 0,
    }}]})

    detail: BankBusinessLinkConflictDetail


type BankBusinessLinkNotFoundCode = Literal[
    "BANK_BUSINESS_LINK_ENTRY_NOT_FOUND", "BANK_BUSINESS_LINK_TARGET_NOT_FOUND"
]


class BankBusinessLinkNotFoundResponse(BaseModel):
    detail: BankBusinessLinkNotFoundCode
