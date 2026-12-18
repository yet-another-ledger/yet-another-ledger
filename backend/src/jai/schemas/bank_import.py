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
type BankCamtDetailAmountKind = Literal[
    "DETAIL_AMOUNT",
    "INSTRUCTED_AMOUNT",
    "TRANSACTION_AMOUNT",
    "COUNTER_VALUE_AMOUNT",
    "ANNOUNCED_POSTING_AMOUNT",
    "PROPRIETARY_AMOUNT",
]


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
    source_location: BankEvidenceLocation | None = None


class BankCamtReference(BaseModel):
    kind: str
    value: str
    location: BankEvidenceLocation
    proprietary_type: str | None = Field(
        default=None, description="Bank-defined Tp for a Prtry reference."
    )


class BankCamtReportedAmountRead(BaseModel):
    source_location: BankEvidenceLocation
    amount: Decimal | None
    currency: str | None
    raw_value: str


class BankCamtDetailAmountRead(BankCamtReportedAmountRead):
    kind: BankCamtDetailAmountKind
    proprietary_type: str | None = None


class BankCamtRemittanceDocumentRead(BaseModel):
    number: str
    source_location: BankEvidenceLocation
    type_fields: list[BankCamtReference] = Field(
        description="Reported document type code or proprietary value, and issuer if supplied."
    )


class BankCamtTransactionDetail(BaseModel):
    source_location: BankEvidenceLocation
    amount: Decimal | None = Field(
        description="Reported unsigned detail amount, for evidence only."
    )
    currency: str | None
    amount_observations: list[BankCamtDetailAmountRead] = Field(
        default_factory=list,
        description="Parallel unsigned detail amounts in their own currencies.",
    )
    direction: Literal["CRDT", "DBIT"] | None
    remittance: list[str]
    remittance_fields: list[BankCamtReference] | None = None
    party_names: list[BankCamtReference] | None = None
    remittance_documents: list[BankCamtRemittanceDocumentRead] = Field(
        default_factory=list, description="Structured remittance document numbers in source order."
    )
    references: list[BankCamtReference]
    date_observations: list[BankDateObservation]


class BankCamtBatchRead(BaseModel):
    source_location: BankEvidenceLocation
    references: list[BankCamtReference]
    transaction_count: int | None
    raw_transaction_count: str | None = Field(
        description="Original NbOfTxs text, including an empty string for a present empty node."
    )
    transaction_count_location: BankEvidenceLocation | None = Field(
        default=None, description="Original NbOfTxs node when supplied."
    )
    amount: Decimal | None = Field(description="Reported unsigned batch amount, for evidence only.")
    currency: str | None
    direction: Literal["CRDT", "DBIT"] | None
    reported_amount: BankCamtReportedAmountRead | None = Field(
        default=None, description="Original unsigned batch total at Btch/TtlAmt."
    )


class BankCamtEntryDetailsRead(BaseModel):
    source_location: BankEvidenceLocation
    batch: BankCamtBatchRead | None
    transaction_details: list[BankCamtTransactionDetail]


class BankCamtExternalDetailsRead(BaseModel):
    source_location: BankEvidenceLocation
    message_fields: list[BankCamtReference] = Field(
        description="Original AddtlInfInd message name and identification when supplied."
    )


class BankCamtEntryRead(BaseModel):
    currency: str | None
    direction: Literal["CRDT", "DBIT"] | None = None
    reversal: bool | None = Field(default=None, description="Reported CAMT reversal indicator.")
    reported_amount: BankCamtReportedAmountRead | None = Field(
        default=None, description="Original Ntry/Amt, signed using the reported entry direction."
    )
    amount_observations: list[BankCamtDetailAmountRead] = Field(
        default_factory=list, description="Parallel unsigned amounts in Ntry/AmtDtls."
    )
    references: list[BankCamtReference]
    remittance: list[str]
    remittance_fields: list[BankCamtReference] | None = None
    external_details: BankCamtExternalDetailsRead | None = Field(
        default=None,
        description="Source evidence that transaction details are reported separately.",
    )
    transaction_details: list[BankCamtTransactionDetail] = Field(
        description="Flat detail view. The parent candidate is the single booked entry."
    )
    entry_details: list[BankCamtEntryDetailsRead] = Field(
        default_factory=list, description="Original NtryDtls blocks in source order."
    )


class BankCamtBoundaryRead(BaseModel):
    source_location: BankEvidenceLocation
    date_location: BankEvidenceLocation | None
    raw_date: str | None
    observed_date: date | None
    amount: Decimal | None
    currency: str | None


class BankCamtBalanceObservation(BankCamtBoundaryRead):
    code: str | None
    subtype: str | None
    proprietary_code: str | None = None
    proprietary_subtype: str | None = None
    direction: Literal["CRDT", "DBIT"] | None
    raw_amount: str | None
    date_observations: list[BankDateObservation]


class BankCamtStatementPageRead(BaseModel):
    source_location: BankEvidenceLocation
    statement_reference: str | None
    electronic_sequence_number: str | None
    pagination_location: BankEvidenceLocation | None
    page_number: int | None
    last_page: bool | None
    coverage_observations: list[BankDateObservation]


class BankCamtEntryCountScopeRead(BaseModel):
    source_location: BankEvidenceLocation
    code_fields: list[BankCamtReference]
    forecast_indicator: BankCamtReference | None
    summary_date_location: BankEvidenceLocation | None
    date_observations: list[BankDateObservation]


class BankCamtEntryCountRead(BaseModel):
    source_location: BankEvidenceLocation
    kind: Literal["TOTAL", "CRDT", "DBIT"]
    raw_value: str
    reported_count: int | None
    observed_count: int | None = Field(description="Null if the count cannot be established.")
    transaction_code_scope: BankCamtEntryCountScopeRead | None = None


class BankCamtStatementRead(BaseModel):
    version: Literal["camt.053.001.02", "camt.053.001.08"]
    statement_reference: str | None
    account_iban: str | None = None
    opening_boundary: BankCamtBoundaryRead | None
    closing_boundary: BankCamtBoundaryRead | None
    pages: list[BankCamtStatementPageRead] = Field(default_factory=list)
    balance_observations: list[BankCamtBalanceObservation] = Field(default_factory=list)
    entry_counts: list[BankCamtEntryCountRead] = Field(default_factory=list)
    balance_check: Literal["MATCHED", "MISMATCH", "UNVERIFIED"] = Field(
        description="Preview-only comparison of opening plus booked entries against closing."
    )
    booked_movement: Decimal | None = Field(
        description="Sum of the booked candidates in this group, when their amounts are known."
    )


class BankMissingReviewField(BaseModel):
    """A field the owner can substantiate from the available evidence."""

    statement_id: UUID
    field: Literal[
        "source_id",
        "coverage_start",
        "coverage_end",
        "opening_balance",
        "closing_balance",
        "amount",
        "booking_date",
    ]
    candidate_id: UUID | None = None

    @model_validator(mode="after")
    def require_matching_target(self) -> Self:
        if (self.field in {"amount", "booking_date"}) != (self.candidate_id is not None):
            raise ValueError("A row diagnostic must identify a candidate.")
        return self


class BankReviewDiagnostic(BaseModel):
    code: str
    severity: Literal["INFO", "WARNING", "BLOCKING"]
    message: str
    location: BankEvidenceLocation | None = None
    missing_field: BankMissingReviewField | None = None
    review_target: BankMissingReviewField | None = Field(
        default=None, description="A field to revisit even when it already has a value."
    )


type BankCsvDelimiter = Literal[",", ";", "\t", "|"]
type BankCsvDateFormat = Literal[
    "YYYY-MM-DD", "DD-MM-YYYY", "DD/MM/YYYY", "MM/DD/YYYY", "YYYY/MM/DD"
]
type BankCsvRowOrder = Literal["AUTO", "ASCENDING", "DESCENDING"]


class BankCsvColumns(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: NonBlankText
    currency: NonBlankText
    direction: NonBlankText | None = None
    booking_date: NonBlankText | None = None
    value_date: NonBlankText | None = None
    transaction_date: NonBlankText | None = None
    balance_before: NonBlankText | None = None
    balance_after: NonBlankText | None = None
    description: NonBlankText | None = None
    reference: NonBlankText | None = None
    party: NonBlankText | None = None
    remittance: NonBlankText | None = None
    account_identifier: NonBlankText | None = None

    @model_validator(mode="after")
    def require_unambiguous_fields(self) -> Self:
        dates = [self.booking_date, self.value_date, self.transaction_date]
        if not any(dates):
            raise ValueError("Map at least one date column and confirm its meaning.")
        if self.account_identifier is not None:
            account_label = re.sub(r"[^a-z]", "", self.account_identifier.casefold())
            if any(
                label in account_label
                for label in ("counterparty", "tegenrekening", "payer", "payee", "beneficiary")
            ):
                raise ValueError("Select a statement account column.")
        other = [
            value
            for name, value in self.model_dump(exclude_none=True).items()
            if name not in {"booking_date", "value_date", "transaction_date"}
        ]
        if len(set(other)) != len(other) or set(other).intersection(dates):
            raise ValueError("Map each non-date column to one meaning.")
        return self


class BankCsvMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    columns: BankCsvColumns
    delimiter: BankCsvDelimiter = ","
    decimal_separator: Literal[".", ","] = "."
    grouping_separator: Literal[".", ",", " "] | None = None
    date_format: BankCsvDateFormat = "YYYY-MM-DD"
    row_order: BankCsvRowOrder = "AUTO"
    amount_mode: Literal["SIGNED", "DIRECTION"] = "SIGNED"
    credit_values: list[NonBlankText] = Field(
        default_factory=lambda: ["CREDIT", "CRDT"], min_length=1, max_length=20
    )
    debit_values: list[NonBlankText] = Field(
        default_factory=lambda: ["DEBIT", "DBIT"], min_length=1, max_length=20
    )

    @model_validator(mode="after")
    def require_consistent_conventions(self) -> Self:
        if self.decimal_separator == self.grouping_separator:
            raise ValueError("Decimal and grouping separators must differ.")
        if self.amount_mode == "DIRECTION" and self.columns.direction is None:
            raise ValueError("Map a direction column for unsigned amounts.")
        if {value.casefold() for value in self.credit_values}.intersection(
            value.casefold() for value in self.debit_values
        ):
            raise ValueError("Credit and debit values must differ.")
        return self


class BankCsvCandidateRead(BaseModel):
    currency: str | None
    direction: Literal["CREDIT", "DEBIT"] | None
    fields: dict[str, str] = Field(description="Original cells by normalized header.")
    text_columns: dict[Literal["description", "reference", "party", "remittance"], str] = Field(
        default_factory=dict,
    )


class BankCsvStatementRead(BaseModel):
    mapping: BankCsvMapping
    mapping_confirmed: bool
    mapping_source_id: UUID | None
    mapping_version: int | None
    resolved_order: Literal["ASCENDING", "DESCENDING"] | None
    balance_check: Literal["MATCHED", "MISMATCH", "UNVERIFIED"] = Field(
        default="UNVERIFIED", description="Verification of reported running balances."
    )


class BankPdfCandidateRead(BaseModel):
    transaction_type: str | None
    money_in: str | None
    money_out: str | None
    balance_after: str | None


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
    camt: BankCamtEntryRead | None = None
    csv: BankCsvCandidateRead | None = None
    pdf: BankPdfCandidateRead | None = None


type BankPdfPageStatus = Literal[
    "TEXT_EXTRACTED", "SUMMARY_ONLY", "EMPTY", "PENDING", "FAILED", "SUGGESTED", "REVIEWED"
]
type BankPdfPageFailure = Literal[
    "FALLBACK_DISABLED",
    "PROVIDER_UNAVAILABLE",
    "TIMEOUT",
    "PROVIDER_ERROR",
    "INVALID_SUGGESTION",
    "PAGE_UNREADABLE",
]


class BankPdfPageAttemptRead(BaseModel):
    review_version: int = Field(ge=1)
    trigger: Literal["AUTOMATIC", "RETRY"]
    started_at: datetime
    finished_at: datetime | None


class BankPdfObservation(BaseModel):
    source_label: str
    raw_value: str
    source_location: BankEvidenceLocation


class BankPdfPageRead(BaseModel):
    page_number: int = Field(ge=1)
    source_location: BankEvidenceLocation
    status: BankPdfPageStatus
    failure: BankPdfPageFailure | None
    observations: list[BankPdfObservation]
    suggestions: list[BankCandidateRead]
    attempt: BankPdfPageAttemptRead | None


class BankPdfPreviewRead(BaseModel):
    total_pages: int = Field(ge=0)
    completed_pages: int = Field(ge=0, description="Original pages fully extracted or reviewed.")
    summary_only: bool
    pages: list[BankPdfPageRead]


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
    camt: BankCamtStatementRead | None = None
    csv: BankCsvStatementRead | None = None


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
    pdf: BankPdfPreviewRead | None = None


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


class BankCsvMappingRead(BaseModel):
    source_id: UUID
    version: int = Field(ge=0, description="Zero when no mapping has been approved.")
    mapping: BankCsvMapping | None
    approved_at: datetime | None


class BankCsvInspectionRead(BaseModel):
    review_version: int
    delimiter: BankCsvDelimiter
    headers: list[str]
    suggestion: BankCsvMapping | None
    ai_available: bool
    ai_headers: list[str] = Field(description="Validated column labels eligible for the model.")
    diagnostics: list[BankReviewDiagnostic]


class BankCsvSuggestionRequest(BankImportVersionRequest):
    delimiter: BankCsvDelimiter


class BankCsvSuggestionRead(BaseModel):
    status: Literal["SUGGESTED", "UNAVAILABLE", "FAILED"]
    mapping: BankCsvMapping | None


class BankCsvPreviewRequest(BankImportVersionRequest):
    mapping: BankCsvMapping
    source_id: UUID | None = Field(default=None, description="Omit to retain the reviewed source.")
    coverage_start: ReviewDate | None = Field(
        default=None, description="Omit to retain the reviewed coverage start."
    )
    coverage_end: ReviewDate | None = Field(
        default=None, description="Omit to retain the reviewed coverage end."
    )


class BankCsvConfirmationRequest(BankCsvPreviewRequest):
    save_for_source: bool = False
    expected_mapping_version: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def require_version_for_save(self) -> Self:
        if self.save_for_source and self.expected_mapping_version is None:
            raise ValueError("Supply the expected source mapping version.")
        if (
            self.expected_mapping_version is not None
            and "source_id" in self.model_fields_set
            and self.source_id is None
        ):
            raise ValueError("Select a source when checking its mapping version.")
        return self


class BankCsvConfirmationRead(BaseModel):
    preview: BankImportPreviewRead
    saved_mapping: BankCsvMappingRead | None


class BankImportRevisionRequest(BankImportVersionRequest):
    reason: NonBlankText
    statements: list[BankStatementGroupRevision] = Field(default_factory=list)
    accept_pdf_pages: list[Annotated[int, Field(ge=1, strict=True)]] = Field(default_factory=list)

    @model_validator(mode="after")
    def require_unique_statements(self) -> Self:
        if len({statement.id for statement in self.statements}) != len(self.statements):
            raise ValueError("Each statement can be revised once per request.")
        if len(set(self.accept_pdf_pages)) != len(self.accept_pdf_pages):
            raise ValueError("Each page can be accepted once per request.")
        if not self.statements and not self.accept_pdf_pages:
            raise ValueError("Supply a statement or page to review.")
        return self


class BankImportConflictDetail(BaseModel):
    code: Literal["BANK_IMPORT_VERSION_CONFLICT", "BANK_IMPORT_NOT_EDITABLE"]
    current_review_version: int
    status: BankImportStatus


class BankImportConflictResponse(BaseModel):
    detail: BankImportConflictDetail


class BankCsvMappingConflictDetail(BaseModel):
    code: Literal["BANK_CSV_MAPPING_VERSION_CONFLICT"] = "BANK_CSV_MAPPING_VERSION_CONFLICT"
    current_mapping_version: int


class BankCsvConflictResponse(BaseModel):
    detail: BankImportConflictDetail | BankCsvMappingConflictDetail


class BankCsvErrorDetail(BaseModel):
    code: Literal["BANK_CSV_FORMAT", "BANK_IMPORT_COVERAGE_ORDER", "BANK_CSV_MAPPING_INVALID"]
    diagnostics: list[BankReviewDiagnostic] = Field(default_factory=list)


class BankCsvErrorResponse(BaseModel):
    detail: BankCsvErrorDetail


class BankImportUploadError(BaseModel):
    detail: Literal["BANK_IMPORT_EMPTY_FILE", "BANK_IMPORT_FILE_TOO_LARGE", "BANK_IMPORT_FORMAT"]


class BankImportRevisionError(BaseModel):
    detail: Literal[
        "BANK_IMPORT_COVERAGE_ORDER",
        "BANK_CAMT_SOURCE_MISMATCH",
        "BANK_CSV_SOURCE_MISMATCH",
        "BANK_PDF_PAGE_NOT_SUGGESTED",
        "BANK_PDF_SOURCE_MISMATCH",
    ]


class BankPdfRetryError(BaseModel):
    detail: Literal["BANK_PDF_PAGE_NOT_FOUND", "BANK_PDF_PAGE_NOT_RETRYABLE"]
