"""Contracts for owner capital, bank classifications and historical evidence."""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from jai.schemas.bank import BankAmountInput, BankEntryRead, BankOpeningConfirm, NonBlankText
from jai.schemas.bank_import import BankEvidenceLocation
from jai.schemas.bank_posting import BankPostingObservation
from jai.services.bank_evidence_text import display_text

type BankOwnerDirection = Literal["CONTRIBUTION", "DRAWING"]
type BankClassification = Literal[
    "UNCLASSIFIED",
    "OWNER_CONTRIBUTION",
    "OWNER_DRAWING",
    "BUSINESS_PAYMENT",
    "PLATFORM_SETTLEMENT",
    "PRIVATE_REIMBURSEMENT",
    "REIMBURSEMENT_RETURN",
    "INTERNAL_TRANSFER",
    "VAT_PAYMENT",
    "VAT_REFUND",
]
type BankEffect = Literal["PRE_OPENING", "BOOKED", "UNKNOWN"]


class BankOwnerMovementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    movement_date: date
    direction: BankOwnerDirection
    amount: BankAmountInput = Field(gt=0, description="Positive EUR decimal string in whole cents.")
    explanation: NonBlankText
    evidence: NonBlankText | None = None
    distinct_bank_versions: dict[UUID, Annotated[int, Field(ge=1, strict=True)]] = Field(
        default_factory=dict,
        description=(
            "For a new or changed economic movement, confirm that all current matching bank "
            "entries represent separate movements, keyed by entry ID with its reviewed "
            "classification version."
        ),
    )

    @field_validator("movement_date", mode="before")
    @classmethod
    def require_movement_date_string(cls, value: object) -> str:
        return BankOpeningConfirm.require_date_string(value)

    @field_validator("amount", mode="before", json_schema_input_type=str)
    @classmethod
    def require_amount_string(cls, value: object) -> str:
        return BankOpeningConfirm.require_balance_string(value)


class BankOwnerMovementCreate(BankOwnerMovementInput):
    client_submission_id: UUID | None = Field(
        default=None, description="Stable ID for retries of one manual submission."
    )


class BankDecisionVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0, strict=True)
    reason: NonBlankText


class BankOwnerMovementRevise(BankOwnerMovementInput, BankDecisionVersionRequest):
    pass


class BankOwnerMovementRead(BaseModel):
    id: UUID
    version: int
    origin: Literal["MANUAL", "BANK"]
    status: Literal["ACTIVE", "VOID"]
    movement_date: date
    direction: BankOwnerDirection
    amount: Decimal
    explanation: str
    evidence: str | None
    bank_entry_id: UUID | None
    bank_effect: BankEffect | None


class BankOwnerMovementRevisionRead(BankOwnerMovementRead):
    action: Literal["CREATE", "REVISE", "VOID", "LINK", "UNLINK"]
    reason: str
    actor_id: UUID
    changed_at: datetime


class BankOwnerMovementDetail(BaseModel):
    current: BankOwnerMovementRead
    history: list[BankOwnerMovementRevisionRead]


class BankOwnerMovementList(BaseModel):
    year: int | None
    items: list[BankOwnerMovementRead]
    contributions: Decimal | None = Field(
        description="Annual book contributions, or posted movements when no book year is selected.",
    )
    contribution_currency: str = "EUR"
    drawings: Decimal


class BankReimbursementReference(BaseModel):
    """Immutable version of the outgoing reimbursement under review."""

    model_config = ConfigDict(extra="forbid")

    entry_id: UUID
    version: int = Field(ge=1, strict=True)


VAT_CLASSIFICATIONS = frozenset({"VAT_PAYMENT", "VAT_REFUND"})


class BankVatPeriod(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tax_year: int = Field(ge=2000, le=2100, strict=True)
    quarter: int = Field(ge=1, le=4, strict=True)


class BankVatDecision(BankVatPeriod):
    reference: NonBlankText | None = Field(default=None, max_length=400)


class BankEntryClassify(BankDecisionVersionRequest):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "expected_version": 0, "reason": "Owner returned the €9 excess",
        "classification": "REIMBURSEMENT_RETURN",
        "reimbursement": {"entry_id": "00000000-0000-4000-8000-000000000001", "version": 1},
    }, {
        "expected_version": 0, "reason": "Verified one transfer against the Q4 filing",
        "classification": "VAT_PAYMENT",
        "vat": {"tax_year": 2026, "quarter": 4, "reference": "Synthetic filing reference"},
    }]})

    classification: BankClassification
    counterpart_entry_id: UUID | None = None
    expected_counterpart_version: int | None = Field(default=None, ge=0, strict=True)
    reimbursement: BankReimbursementReference | None = Field(
        default=None, description="Optional original reimbursement for REIMBURSEMENT_RETURN.",
    )
    vat: BankVatDecision | None = Field(
        default=None, description="Required for an individual VAT payment or refund decision.",
    )
    distinct_manual_versions: dict[UUID, Annotated[int, Field(ge=1, strict=True)]] = Field(
        default_factory=dict,
        description=(
            "For an owner classification, confirm that all current matching manual movements "
            "are separate from the bank entry, keyed by movement ID with its reviewed version."
        ),
    )

    @model_validator(mode="after")
    def check_classification_details(self) -> "BankEntryClassify":
        if self.reimbursement is not None and self.classification != "REIMBURSEMENT_RETURN":
            raise ValueError("A reimbursement reference requires REIMBURSEMENT_RETURN.")
        is_vat = self.classification in VAT_CLASSIFICATIONS
        if is_vat != (self.vat is not None):
            raise ValueError("VAT details are required for VAT decisions only.")
        if is_vat and (
            self.counterpart_entry_id is not None
            or self.expected_counterpart_version is not None
            or self.distinct_manual_versions
        ):
            raise ValueError("VAT decisions cannot include transfer or owner details.")
        if self.vat is not None:
            if display_text(self.reason) is None:
                raise ValueError("The VAT reason must contain visible text.")
            if self.vat.reference is not None and display_text(self.vat.reference) is None:
                raise ValueError("The VAT reference must contain visible text when provided.")
        return self


class BankOwnerHistoryLink(BankDecisionVersionRequest):
    manual_movement_id: UUID
    expected_movement_version: int = Field(ge=1, strict=True)


class BankOwnerHistoryUnlink(BankDecisionVersionRequest):
    expected_movement_version: int = Field(ge=1, strict=True)


class BankClassificationRevisionRead(BaseModel):
    version: int
    classification: BankClassification
    action: Literal["CLASSIFY", "LINK_MANUAL", "UNLINK_MANUAL"] | None
    reason: str | None
    actor_id: UUID | None
    changed_at: datetime | None
    manual_movement_id: UUID | None
    counterpart_entry_id: UUID | None
    recognized_date: date | None
    opening_version: int | None
    reimbursement: BankReimbursementReference | None = None
    vat: BankVatDecision | None = None


class BankTransferCandidateRead(BaseModel):
    entry: BankEntryRead
    version: int


class BankOriginalObservation(BaseModel):
    location: BankEvidenceLocation
    amount: Decimal | None
    booking_date: date | None
    value_date: date | None
    transaction_date: date | None
    balance_before: Decimal | None
    balance_after: Decimal | None
    description: str | None
    reference: str | None


class BankClassificationObservation(BaseModel):
    original: BankOriginalObservation | None
    reviewed: BankPostingObservation


class BankOwnerHistoryDate(BaseModel):
    kind: Literal["BOOKING", "VALUE", "TRANSACTION"]
    date: date


class BankOwnerBankCandidateRead(BaseModel):
    entry_id: UUID
    classification_version: int
    movement_date: date = Field(description="Effective date of the existing owner movement.")
    matched_dates: list[BankOwnerHistoryDate] = Field(
        description="Bank date semantics that matched the proposed movement date."
    )
    direction: BankOwnerDirection
    amount: Decimal
    linked_manual_movement_id: UUID | None


class BankReimbursementCandidateRead(BaseModel):
    entry: BankEntryRead
    version: int


class BankEntryClassificationRead(BaseModel):
    entry: BankEntryRead
    bank_effect: BankEffect
    current: BankClassificationRevisionRead
    history: list[BankClassificationRevisionRead]
    observations: list[BankClassificationObservation]
    manual_link_dates: list[BankOwnerHistoryDate]
    manual_candidates: list[BankOwnerMovementRead] = Field(
        description="Current matching manual movements for an unlinked, unpaired bank entry."
    )
    transfer_candidates: list[BankTransferCandidateRead]
    linked_manual_movement: BankOwnerMovementRead | None
    transfer_counterpart: BankTransferCandidateRead | None
    reimbursement_candidates: list[BankReimbursementCandidateRead] = Field(
        default_factory=list, examples=[[]],
    )
    reimbursement_returns: list[BankReimbursementCandidateRead] = Field(
        default_factory=list, examples=[[]],
    )
    reimbursement_category: Literal["PRIVATE_REIMBURSEMENT", "REIMBURSEMENT_RETURN"] | None = None


type BankDecisionConflictCode = Literal[
    "BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT",
    "BANK_OWNER_MOVEMENT_VERSION_CONFLICT",
    "BANK_OWNER_MOVEMENT_INACTIVE",
    "BANK_OWNER_SUBMISSION_CONFLICT",
    "BANK_MANUAL_CANDIDATES_CONFLICT",
    "BANK_OWNER_BANK_CANDIDATES_CONFLICT",
    "BANK_MANUAL_HISTORY_MISMATCH",
    "BANK_MANUAL_HISTORY_LINK_CONFLICT",
    "BANK_TRANSFER_MISMATCH",
    "BANK_TRANSFER_LINK_CONFLICT",
    "BANK_CLASSIFICATION_MISMATCH",
    "BANK_BOOKING_DATE_REQUIRED",
    "BANK_REIMBURSEMENT_VERSION_CONFLICT",
    "BANK_REIMBURSEMENT_MISMATCH",
    "BANK_REIMBURSEMENT_RETURN_EXCESS",
    "BANK_REIMBURSEMENT_HAS_RETURNS",
    "BANK_VAT_BUSINESS_LINK_CONFLICT",
]


class BankDecisionConflictDetail(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "code": "BANK_REIMBURSEMENT_VERSION_CONFLICT", "current_version": 0,
        "reimbursement_entry_id": "00000000-0000-4000-8000-000000000001",
        "reimbursement_version": 2,
    }]})

    code: BankDecisionConflictCode
    current_version: int
    current_movement_version: int | None = None
    current_counterpart_version: int | None = None
    current_movement_id: UUID | None = None
    reimbursement_version: int | None = None
    reimbursement_entry_id: UUID | None = None
    bank_candidates: list[BankOwnerBankCandidateRead] | None = Field(
        default=None,
        description="Current bank candidates for BANK_OWNER_BANK_CANDIDATES_CONFLICT.",
    )


class BankDecisionConflictResponse(BaseModel):
    detail: BankDecisionConflictDetail
