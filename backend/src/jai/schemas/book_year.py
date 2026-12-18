"""Contracts for pre-close checks and historical book versions."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from jai.schemas.bank import BankAccountClosure
from jai.schemas.bank_links import BankBusinessLinkRevisionRead
from jai.schemas.bank_owner import (
    BankClassification,
    BankClassificationObservation,
    BankClassificationRevisionRead,
    BankEffect,
    BankOwnerDirection,
    BankOwnerMovementRead,
)
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookEvidence,
    BookPosition,
    BookRowId,
    BookSupplementRevision,
    BookYearIdentity,
    IncomeTaxAllocationRevision,
    IncomeTaxAvailability,
    IncomeTaxEdition,
    IncomeTaxReferenceText,
    IncomeTaxSourceKind,
)
from jai.schemas.private_funding import BookOwnerFundingTotals
from jai.schemas.vat_balance import VatBalanceSavedBasis

type BookYearState = Literal["open", "closed"]
BookYearTransitionConflictCode = Literal[
    "version_conflict", "basis_conflict", "book_close_not_ready", "book_year_not_closed",
    "reopen_successor_first", "command_id_conflict",
]

type BookCloseIssueCode = Literal[
    "too_early", "already_closed", "opening_undocumented", "predecessor_not_closed",
    "bank_boundary_missing",
    "bank_coverage_gap", "bank_cutoff_unresolved", "bank_allocation_discrepancy",
    "book_amount_unknown", "book_input_needs_review", "opening_balance_difference",
    "closing_balance_difference", "equity_difference", "asset_use_missing",
    "accounting_basis_unavailable", "profit_loss_input_needs_review", "classification_unresolved",
    "import_conflicts_with_books", "import_needed_for_books", "pending_import",
    "optional_business_link_missing", "filing_edition_unavailable", "filing_inputs_pending",
    "private_funding_basis_missing", "private_funding_overlap", "vat_balance_reconfirmation",
]
type BookCloseSourceKind = Literal[
    "book_year", "book_row", "bank_source", "bank_import", "bank_entry", "fixed_asset",
    "income_tax_row", "filing", "private_funding", "vat_balance",
]
type BookCloseResolutionKind = Literal[
    "book_year", "worksheet", "book_amount", "bank_source", "bank_import",
    "bank_entry", "fixed_asset", "income_tax_row", "filing", "private_funding", "vat_balance",
]
type BookBankCoverageStatus = Literal[
    "verified", "documented", "not_yet_open", "closed", "unresolved"
]


class BookCloseSource(BaseModel):
    kind: BookCloseSourceKind
    id: str
    reference: str | None = None
    row_id: str | None = None
    position: BookPosition | None = None
    bank_source_id: UUID | None = None
    bank_import_id: UUID | None = None


class BookCloseResolution(BaseModel):
    kind: BookCloseResolutionKind
    year: int
    row_id: str | None = None
    position: BookPosition | None = None
    resource_id: UUID | None = None
    bank_source_id: UUID | None = None


class BookCloseIssue(BaseModel):
    code: BookCloseIssueCode
    severity: Literal["blocker", "notice"]
    year: int
    source: BookCloseSource
    resolution: BookCloseResolution
    amount: Decimal | None = None
    period_start: date | None = None
    period_end: date | None = None


type BookCloseGroupKind = Literal[
    "eligibility", "classification", "book_inputs", "balances", "coverage", "opening",
    "assets", "funding", "vat", "filing", "optional_links",
]


class BookCloseGroupScope(BaseModel):
    year: int
    starts_on: date
    ends_on: date
    bank_source_id: UUID | None = None


class BookCloseGroupSource(BaseModel):
    issue_indices: list[int] = Field(description="Indices into the unchanged preview issues array.")
    deferred: bool = False


class BookCloseIssueGroup(BaseModel):
    key: str
    kind: BookCloseGroupKind
    scope: BookCloseGroupScope
    count: int
    blocker_count: int
    notice_count: int
    sources: list[BookCloseGroupSource]


class BookCoveragePeriodFacts(BaseModel):
    start: date
    end: date
    status: Literal["verified", "documented", "closed", "unresolved"]


class BookCoveragePeriod(BookCoveragePeriodFacts):
    statement_id: UUID | None = None
    import_id: UUID | None = None
    review_version: int | None = None


class BookCoverageBoundaryFacts(BaseModel):
    status: BookBankCoverageStatus
    signed_balance: Decimal | None
    asset_amount: Decimal | None
    overdraft_amount: Decimal | None


class BookCoverageBoundary(BookCoverageBoundaryFacts):
    evidence: list[BookEvidence]


class BookCloseBankCoverage(BaseModel):
    source_id: UUID
    label: str
    iban: str | None = None
    opening_revision: int | None = None
    account_closure: BankAccountClosure | None = None
    opening: BookCoverageBoundary
    closing: BookCoverageBoundary
    periods: list[BookCoveragePeriod]


class BookYearPreview(BaseModel):
    book_year: BookYearIdentity
    state: BookYearState
    active_version: int | None
    latest_version: int
    basis_version: str
    earliest_close_at: datetime
    close_timezone: Literal["Europe/Amsterdam"] = "Europe/Amsterdam"
    ready: bool
    issues: list[BookCloseIssue]
    issue_groups: list[BookCloseIssueGroup] = Field(default_factory=list, examples=[[]])
    coverage: list[BookCloseBankCoverage]
    worksheet: AnnualIncomeTaxWorksheet


class BookReopenAudit(BaseModel):
    reason: str
    actor_id: UUID
    reopened_at: datetime


class BookCloseVersionSummary(BaseModel):
    id: UUID
    version: int
    closed_at: datetime
    actor_id: UUID
    basis_version: str
    country_code: str | None
    availability: IncomeTaxAvailability
    availability_key: str
    edition: IncomeTaxEdition | None
    reopened: BookReopenAudit | None = None


class BookCloseVersionHistory(BaseModel):
    book_year: BookYearIdentity
    state: BookYearState
    active_version: int | None
    latest_version: int
    versions: list[BookCloseVersionSummary]


class BookCloseCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command_id: UUID
    expected_version: Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
    expected_basis: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class BookReopenCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command_id: UUID
    expected_version: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
    reason: IncomeTaxReferenceText


class BookReopenResult(BaseModel):
    book_year: BookYearIdentity
    version: int
    reopened: BookReopenAudit


class BookYearTransitionConflictDetail(BaseModel):
    code: BookYearTransitionConflictCode
    year: int
    current_version: int
    active_version: int | None
    preview: BookYearPreview | None
    successor_year: int | None


class BookYearTransitionConflict(BaseModel):
    detail: BookYearTransitionConflictDetail


class BookYearAccessError(BaseModel):
    detail: str


class BookCloseAmountChange(BaseModel):
    section: Literal["native_profit_loss", "profit_loss", "balance_sheet", "totals"]
    row_id: str
    position: BookPosition | None
    previous_amount: Decimal | None
    amount: Decimal | None
    delta: Decimal | None
    label: str | None = Field(default=None, description="Filing row label captured at close.")


class BookCloseRowEvidence(BaseModel):
    row_id: BookRowId
    position: BookPosition
    evidence: list[BookEvidence]


class BookCloseAccrualSource(BaseModel):
    id: str
    kind: IncomeTaxSourceKind
    document_id: UUID
    document_reference: str | None
    related_document_id: UUID | None
    recognized_on: date
    amount: Decimal
    side: Literal["income", "expense"]
    currency: str | None
    provisional: bool


class BookCloseAccrualSourceChange(BaseModel):
    previous: BookCloseAccrualSource | None
    current: BookCloseAccrualSource | None


class BookCloseBankEntryFacts(BaseModel):
    source_id: UUID
    account_label: str | None
    amount: Decimal
    booking_on: date | None
    accounting_year: int | None
    classification: BankClassification | None
    classification_version: int | None
    classification_revision: BankClassificationRevisionRead | None


class BookCloseBankEntryChange(BaseModel):
    entry_id: UUID
    previous: BookCloseBankEntryFacts | None
    current: BookCloseBankEntryFacts | None


class BookCloseBankAccountFacts(BaseModel):
    label: str
    opening_revision: int | None
    closed_on: date | None
    opening: BookCoverageBoundaryFacts
    closing: BookCoverageBoundaryFacts
    periods: list[BookCoveragePeriodFacts]


class BookCloseBankAccountChange(BaseModel):
    source_id: UUID
    previous: BookCloseBankAccountFacts | None
    current: BookCloseBankAccountFacts | None


class BookCloseOwnerMovementFacts(BaseModel):
    version: int
    origin: Literal["MANUAL", "BANK"]
    status: Literal["ACTIVE", "VOID"]
    movement_date: date
    direction: BankOwnerDirection
    amount: Decimal
    bank_entry_id: UUID | None
    bank_effect: BankEffect | None


class BookCloseOwnerMovementChange(BaseModel):
    movement_id: UUID
    previous: BookCloseOwnerMovementFacts | None
    current: BookCloseOwnerMovementFacts | None


class BookCloseVersionComparison(BaseModel):
    previous_vat_basis: VatBalanceSavedBasis | None = None
    current_vat_basis: VatBalanceSavedBasis | None = None
    vat_basis_changed: bool = False
    vat_evidence_changed: bool = False
    book_year: BookYearIdentity
    previous: BookCloseVersionSummary
    current: BookCloseVersionSummary
    filing_rows_comparable: bool = Field(
        description="Both snapshots use the same published filing edition.",
    )
    changes: list[BookCloseAmountChange]
    source_changes: list[BookCloseAccrualSourceChange]
    bank_changes: list[BookCloseBankEntryChange] = Field(default_factory=list)
    account_changes: list[BookCloseBankAccountChange] = Field(default_factory=list)
    owner_movement_changes: list[BookCloseOwnerMovementChange] = Field(default_factory=list)
    previous_owner_funding: BookOwnerFundingTotals | None = None
    current_owner_funding: BookOwnerFundingTotals | None = None
    funding_sources_changed: bool = False


class BookCloseBankEntryEvidence(BaseModel):
    entry_id: UUID
    source_id: UUID
    amount: Decimal
    booking_on: date | None
    accounting_year: int | None
    classification: BankClassification | None
    classification_version: int | None
    link_version: int | None
    observations: list[BankClassificationObservation] = Field(default_factory=list)
    classification_revision: BankClassificationRevisionRead | None = None
    link_revision: BankBusinessLinkRevisionRead | None = None


class BookCloseFixedAssetEvidence(BaseModel):
    asset_id: UUID
    acquisition_expense_id: UUID
    register_version: int
    acquisition_on: date
    in_service_on: date | None
    acquisition_cost: Decimal
    residual_value: Decimal
    useful_life_years: int
    use_type: Literal["FULL_BUSINESS", "MIXED_USE"]
    default_business_percentage: Decimal
    annual_use_id: UUID | None
    annual_use_version: int | None
    estimated_business_percentage: Decimal | None
    actual_business_percentage: Decimal | None


class BookCloseExpenseAttachment(BaseModel):
    id: UUID
    expense_id: UUID
    filename: str | None
    mime_type: str
    byte_size: int
    actor_id: UUID | None
    added_at: datetime
    source: Literal["expense_upload", "receipt_inbox"]
    receipt_inbox_id: UUID | None


class BookCloseEvidence(BaseModel):
    book_rows: list[BookCloseRowEvidence]
    accrual_sources: list[BookCloseAccrualSource]
    bank_entries: list[BookCloseBankEntryEvidence]
    book_supplement_revisions: list[BookSupplementRevision]
    allocation_revisions: list[IncomeTaxAllocationRevision]
    owner_movements: list[BankOwnerMovementRead] = Field(default_factory=list)
    fixed_assets: list[BookCloseFixedAssetEvidence] = Field(default_factory=list)
    expense_attachments: list[BookCloseExpenseAttachment] = Field(default_factory=list)


class BookCloseSubsequentEvidence(BaseModel):
    id: UUID
    kind: Literal["original", "trace_link"]
    actor_id: UUID
    added_at: datetime
    reference: str
    reason: str
    import_id: UUID | None = None
    import_revision: int | None = None
    entry_id: UUID | None = None
    link_revision: int | None = None


class BookCloseSubsequentExpenseAttachment(BookCloseExpenseAttachment):
    kind: Literal["expense_attachment"]
    actor_id: UUID


class BookCloseSubsequentVatEvidence(BaseModel):
    kind: Literal["vat_classification"]
    id: UUID
    entry_id: UUID
    classification_version: int
    added_at: datetime
    actor_id: UUID
    reason: str | None
    reference: str | None


class BookCloseVersionDetail(BaseModel):
    vat_basis: VatBalanceSavedBasis | None = None
    subsequent_vat_basis_revisions: list[VatBalanceSavedBasis] = Field(default_factory=list)
    book_year: BookYearIdentity
    metadata: BookCloseVersionSummary
    worksheet: AnnualIncomeTaxWorksheet
    coverage: list[BookCloseBankCoverage]
    at_close_evidence: BookCloseEvidence
    subsequent_evidence: list[
        BookCloseSubsequentEvidence | BookCloseSubsequentExpenseAttachment
        | BookCloseSubsequentVatEvidence
    ]


class BookCloseVersionErrorDetail(BaseModel):
    code: Literal["book_close_version_not_found"]
    year: int
    version: int


class BookCloseVersionError(BaseModel):
    detail: BookCloseVersionErrorDetail


class BookCloseAttachmentErrorDetail(BaseModel):
    code: Literal["book_close_attachment_not_found"]
    year: int
    version: int
    attachment_id: UUID


class BookCloseAttachmentError(BaseModel):
    detail: BookCloseAttachmentErrorDetail
