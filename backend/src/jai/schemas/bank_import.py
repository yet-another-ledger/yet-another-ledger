"""Contract for the bank statement inbox and its review revisions."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from jai.schemas.bank import BankAmountInput, NonBlankText


def _require_amount_string(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", value) is None:
        raise ValueError("Enter the amount as a decimal string.")
    return value


def _require_date_string(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("Enter the date as YYYY-MM-DD.")
    return value


def _require_storable_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Text cannot contain null characters.")
    return value


type ReviewAmount = Annotated[
    BankAmountInput, BeforeValidator(_require_amount_string, json_schema_input_type=str)
]
type ReviewDate = Annotated[date, BeforeValidator(_require_date_string, json_schema_input_type=str)]
type ReviewText = Annotated[str, AfterValidator(_require_storable_text)]
type BankStatementFormat = Literal["CAMT", "CSV", "PDF"]
type BankImportStatus = Literal[
    "PENDING_EXTRACTION", "NEEDS_REVIEW", "READY", "CONFIRMED", "DISCARDED"
]
type BankReviewCompleteness = Literal["PENDING", "INCOMPLETE", "COMPLETE"]


class BankEvidenceLocation(BaseModel):
    kind: Literal["PAGE", "ROW", "XML"]
    page: int | None = Field(default=None, ge=1)
    row: int | None = Field(default=None, ge=1)
    xml_path: str | None = None

    @model_validator(mode="after")
    def require_matching_coordinates(self) -> Self:
        match self.kind:
            case "PAGE" if self.page is not None and self.xml_path is None:
                return self
            case "ROW" if self.row is not None and self.page is None and self.xml_path is None:
                return self
            case "XML" if self.xml_path and self.page is None and self.row is None:
                return self
        raise ValueError("The location must have coordinates for its format.")


class BankDateObservation(BaseModel):
    source_label: str
    raw_value: str
    meaning: Literal["BOOKING", "VALUE", "TRANSACTION", "UNKNOWN"]
    observed_date: date | None


class BankMissingReviewField(BaseModel):
    """A missing value the owner can substantiate from the available evidence."""

    statement_id: UUID
    field: Literal[
        "source_id",
        "coverage_start",
        "coverage_end",
        "opening_balance",
        "closing_balance",
        "amount",
    ]
    candidate_id: UUID | None = None

    @model_validator(mode="after")
    def require_matching_target(self) -> Self:
        if (self.field == "amount") != (self.candidate_id is not None):
            raise ValueError("An amount diagnostic must identify a candidate.")
        return self


class BankReviewDiagnostic(BaseModel):
    code: str
    severity: Literal["INFO", "WARNING", "BLOCKING"]
    message: str
    location: BankEvidenceLocation | None = None
    missing_field: BankMissingReviewField | None = None


class BankCandidateRead(BaseModel):
    id: UUID
    source_location: BankEvidenceLocation
    date_observations: list[BankDateObservation]
    booking_date: date | None
    value_date: date | None
    transaction_date: date | None
    amount: Decimal | None
    balance_before: Decimal | None
    balance_after: Decimal | None
    description: str | None
    reference: str | None


class BankStatementGroupRead(BaseModel):
    id: UUID
    source_id: UUID | None
    account_identifier: str | None
    currency: str | None
    coverage_start: date | None
    coverage_end: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    source_location: BankEvidenceLocation | None
    completeness: BankReviewCompleteness
    diagnostics: list[BankReviewDiagnostic]
    candidates: list[BankCandidateRead]
    extraction_complete: bool | None = Field(
        default=None,
        description="All original material was extracted, even if review values are missing.",
    )


class BankImportFileRead(BaseModel):
    id: UUID
    filename: str
    format: BankStatementFormat
    content_type: str
    size_bytes: int
    sha256: str


class BankImportSummaryRead(BaseModel):
    id: UUID
    file: BankImportFileRead
    source_id: UUID | None = Field(description="Optional source selected when uploading the file.")
    status: BankImportStatus
    review_version: int
    completeness: BankReviewCompleteness
    created_at: datetime


class BankImportPreviewRead(BankImportSummaryRead):
    diagnostics: list[BankReviewDiagnostic]
    statements: list[BankStatementGroupRead]


class BankImportListRead(BaseModel):
    items: list[BankImportSummaryRead]


class BankImportUploadRead(BaseModel):
    item: BankImportSummaryRead
    duplicate: bool


class BankCandidateRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    booking_date: ReviewDate | None = None
    value_date: ReviewDate | None = None
    transaction_date: ReviewDate | None = None
    amount: ReviewAmount | None = None
    balance_before: ReviewAmount | None = None
    balance_after: ReviewAmount | None = None
    description: ReviewText | None = None
    reference: ReviewText | None = None

    @model_validator(mode="after")
    def require_edit(self) -> Self:
        if self.model_fields_set == {"id"}:
            raise ValueError("Supply a candidate field to revise.")
        return self


class BankStatementGroupRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    source_id: UUID | None = None
    coverage_start: ReviewDate | None = None
    coverage_end: ReviewDate | None = None
    opening_balance: ReviewAmount | None = None
    closing_balance: ReviewAmount | None = None
    candidates: list[BankCandidateRevision] = Field(default_factory=list, min_length=1)

    @model_validator(mode="after")
    def require_unique_edits(self) -> Self:
        if self.model_fields_set == {"id"}:
            raise ValueError("Supply a statement field or candidate to revise.")
        if len({candidate.id for candidate in self.candidates}) != len(self.candidates):
            raise ValueError("Each candidate can be revised once per request.")
        return self


class BankImportVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_review_version: int = Field(ge=1, strict=True)


class BankImportRevisionRequest(BankImportVersionRequest):
    reason: NonBlankText
    statements: list[BankStatementGroupRevision] = Field(min_length=1)

    @model_validator(mode="after")
    def require_unique_statements(self) -> Self:
        if len({statement.id for statement in self.statements}) != len(self.statements):
            raise ValueError("Each statement can be revised once per request.")
        return self


class BankImportConflictDetail(BaseModel):
    code: Literal["BANK_IMPORT_VERSION_CONFLICT", "BANK_IMPORT_NOT_EDITABLE"]
    current_review_version: int
    status: BankImportStatus


class BankImportConflictResponse(BaseModel):
    detail: BankImportConflictDetail


class BankImportUploadError(BaseModel):
    detail: Literal["BANK_IMPORT_EMPTY_FILE", "BANK_IMPORT_FILE_TOO_LARGE", "BANK_IMPORT_FORMAT"]


class BankImportRevisionError(BaseModel):
    detail: Literal["BANK_IMPORT_COVERAGE_ORDER"]
