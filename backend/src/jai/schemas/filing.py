"""Tax-only revision overlay and the worksheet on its captured book and rule basis."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookYearIdentity,
    IncomeTaxEdition,
    IncomeTaxEntryAmount,
    IncomeTaxReferenceText,
    IncomeTaxRowDefinition,
    IncomeTaxRowId,
)

type FilingDigest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
type FilingMode = Literal["draft", "revise"]
type FilingState = Literal[
    "unavailable", "draft", "revision_required", "revised", "pending_basis_review"
]


class FilingBookVersion(BaseModel):
    id: UUID
    version: int


class FilingBasis(BaseModel):
    book_year: BookYearIdentity
    work_state: Literal["open", "closed"]
    book_version: FilingBookVersion | None
    edition: IncomeTaxEdition | None
    basis_version: FilingDigest


class FilingAmountDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["amount"]
    amount: IncomeTaxEntryAmount
    applicability_basis: IncomeTaxReferenceText
    source_reference: IncomeTaxReferenceText
    applicability_source_reference: IncomeTaxReferenceText | None = None
    note: IncomeTaxReferenceText | None = None


class FilingApplicableDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["applicable"]
    applicability_basis: IncomeTaxReferenceText
    source_reference: IncomeTaxReferenceText
    note: IncomeTaxReferenceText | None = None


class FilingNotApplicableDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["not_applicable"]
    applicability_basis: IncomeTaxReferenceText
    source_reference: IncomeTaxReferenceText
    note: IncomeTaxReferenceText | None = None


type FilingDecision = Annotated[
    FilingAmountDecision | FilingApplicableDecision | FilingNotApplicableDecision,
    Field(discriminator="kind"),
]


class FilingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: IncomeTaxRowId
    decision: FilingDecision


class FilingEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: IncomeTaxRowId
    decision: FilingDecision | None = Field(description="Null clears the decision to unknown.")


class FilingPreviewCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: FilingMode
    expected_version: Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
    expected_basis: FilingDigest
    edits: Annotated[list[FilingEdit], Field(max_length=100)]


class FilingSaveCommand(FilingPreviewCommand):
    preview_token: FilingDigest
    reason: IncomeTaxReferenceText


class FilingChange(BaseModel):
    row_id: str
    before: FilingDecision | None
    after: FilingDecision | None


class FilingRow(IncomeTaxRowDefinition):
    status: Literal["unknown", "confirmed_zero", "not_applicable", "entered", "calculated"]
    amount: Decimal | None
    known_amount: Decimal
    signed_effect: Decimal | None
    can_edit: bool
    decision: FilingDecision | None
    source_references: list[str]


class FilingTotals(BaseModel):
    book_profit: Decimal | None
    known_adjustments: Decimal
    indicative_fiscal_profit: Decimal | None
    complete_fiscal_profit: Decimal | None
    unknown_row_ids: list[str]


class FilingCheck(BaseModel):
    code: Literal["opening_balance", "closing_balance", "equity_reconciliation", "fiscal_inputs"]
    status: Literal["balanced", "difference", "incomplete", "complete"]
    difference: Decimal | None
    row_ids: list[str]


class FilingProjection(BaseModel):
    rows: list[FilingRow]
    totals: FilingTotals
    checks: list[FilingCheck]


class FilingRevisionSummary(BaseModel):
    version: int
    previous_version: int
    mode: FilingMode
    basis: FilingBasis
    previous_basis: FilingBasis | None
    actor_id: UUID
    saved_at: datetime
    reason: str


class FilingRevisionDetail(FilingRevisionSummary):
    previous_closed_revision: FilingRevisionSummary | None = Field(
        description="Previous closed-book filing revision when the direct predecessor is a draft.",
    )
    before_inputs: list[FilingInput]
    after_inputs: list[FilingInput]
    changes: list[FilingChange]
    worksheet: AnnualIncomeTaxWorksheet
    projection: FilingProjection


class FilingWorkspace(BaseModel):
    basis: FilingBasis
    state: FilingState
    current_version: int
    applied_version: int | None
    reference_revision: FilingRevisionSummary | None
    previous_closed_revision: FilingRevisionSummary | None = Field(
        description="Prior closed-book filing revision when the pending reference is a draft.",
    )
    worksheet: AnnualIncomeTaxWorksheet
    projection: FilingProjection


class FilingPreview(BaseModel):
    basis: FilingBasis
    mode: FilingMode
    expected_version: int
    previous_basis: FilingBasis | None
    previous_closed_revision: FilingRevisionSummary | None = Field(
        description="Previous closed-book filing revision when the direct predecessor is a draft.",
    )
    changes: list[FilingChange]
    candidate_inputs: list[FilingInput]
    projection: FilingProjection
    preview_token: FilingDigest


class FilingHistory(BaseModel):
    book_year: BookYearIdentity
    current_version: int
    versions: list[FilingRevisionSummary]


class FilingIssue(BaseModel):
    code: Literal[
        "invalid_row", "duplicate_row", "invalid_applicability", "invalid_sign", "no_change"
    ]
    row_id: str | None


type FilingErrorCode = Literal[
    "invalid_filing", "version_conflict", "basis_conflict", "preview_conflict",
    "mode_conflict", "edition_unavailable", "accounting_basis_unavailable", "revision_not_found"
]


class FilingErrorDetail(BaseModel):
    code: FilingErrorCode
    current_version: int
    current_basis: FilingBasis | None
    issues: list[FilingIssue]


class FilingError(BaseModel):
    detail: FilingErrorDetail
