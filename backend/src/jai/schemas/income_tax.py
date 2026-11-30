"""Owner-facing annual income-tax worksheet contracts."""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

type IncomeTaxAvailability = Literal[
    "supported", "missing_country", "unsupported_country", "unavailable_year"
]
type IncomeTaxAccountingBasis = Literal[
    "empty", "supported", "mixed_currency", "unsupported_currency", "unknown_currency"
]
type IncomeTaxRowSection = Literal[
    "profit_loss", "assets", "liabilities_equity", "equity_reconciliation", "fiscal"
]
type IncomeTaxRowSign = Literal["add", "deduct", "balance", "signed"]
type IncomeTaxInputMode = Literal[
    "allocation", "evidence_or_applicability", "derived_or_evidence", "derived"
]
type IncomeTaxInputStatus = Literal[
    "calculated", "needs_input", "confirmed_zero", "not_applicable"
]
type IncomeTaxSourceKind = Literal[
    "invoice", "invoice_credit", "external_sale", "expense", "mileage",
    "fixed_asset_depreciation"
]
type IncomeTaxSide = Literal["income", "expense"]
type IncomeTaxIssueCode = Literal[
    "unknown_source", "duplicate_source", "invalid_row", "duplicate_row",
    "invalid_split_amount", "unbalanced_split", "no_change", "invalid_supplement",
    "duplicate_supplement", "duplicate_evidence", "not_applicable_with_native_amount"
]
type IncomeTaxAllocationErrorCode = Literal[
    "invalid_allocation", "version_conflict", "basis_conflict", "edition_unavailable",
    "accounting_basis_unavailable", "allocation_version_not_found", "ambiguous_edition"
]


def _require_decimal_text(value: object) -> object:
    if isinstance(value, Decimal) and value.is_finite():
        value = format(value, "f")
    if not isinstance(value, str) or not re.fullmatch(
        r"-?(?:0|[1-9][0-9]{0,14})(?:\.[0-9]{1,2})?", value
    ):
        raise ValueError("Amount must be a decimal string with up to two fractional digits.")
    return value


def _require_reference_text(value: object) -> object:
    if isinstance(value, str) and "\x00" in value:
        raise ValueError("Text cannot contain a null character.")
    return value


type IncomeTaxEntryAmount = Annotated[
    Decimal, BeforeValidator(_require_decimal_text, json_schema_input_type=str)
]
type IncomeTaxReferenceText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000),
    BeforeValidator(_require_reference_text),
]
type IncomeTaxRowId = Annotated[str, StringConstraints(min_length=1, max_length=100)]


class IncomeTaxEdition(BaseModel):
    country_code: str
    year: int
    version: str


class IncomeTaxCitation(BaseModel):
    url: str
    section: str


class IncomeTaxRowDefinition(BaseModel):
    id: str
    section: IncomeTaxRowSection
    label: str
    label_kind: Literal["official", "worksheet_detail"]
    explanation_key: str
    applicability: Literal["always", "when_relevant", "requires_assessment"]
    citation: IncomeTaxCitation
    sign: IncomeTaxRowSign
    input_mode: IncomeTaxInputMode
    parent_total: str


class IncomeTaxAmountSupplement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["amount"]
    amount: IncomeTaxEntryAmount
    source_reference: IncomeTaxReferenceText


class IncomeTaxNotApplicableSupplement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["not_applicable"]
    source_reference: IncomeTaxReferenceText


type IncomeTaxSupplement = Annotated[
    IncomeTaxAmountSupplement | IncomeTaxNotApplicableSupplement, Field(discriminator="kind")
]


class IncomeTaxRow(IncomeTaxRowDefinition):
    system_amount: Decimal | None
    allocation_delta: Decimal | None
    supplemental_delta: Decimal | None
    amount: Decimal | None
    input_status: IncomeTaxInputStatus
    provisional: bool
    source_ids: list[str]
    can_edit_supplement: bool
    supplement: IncomeTaxSupplement | None
    supplement_needs_review: bool


class IncomeTaxSplit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: IncomeTaxRowId
    amount: IncomeTaxEntryAmount


class IncomeTaxSource(BaseModel):
    id: str
    kind: IncomeTaxSourceKind
    document_id: uuid.UUID
    document_reference: str | None
    related_document_id: uuid.UUID | None
    category_id: uuid.UUID | None
    category_label: str | None
    recognized_on: date
    side: IncomeTaxSide
    amount: Decimal
    currency: str | None
    provisional: bool
    automatic_row_id: str | None
    eligible_row_ids: list[str]
    allocation_mode: Literal["automatic", "manual", "unassigned"]
    can_restore_automatic: bool
    splits: list[IncomeTaxSplit]


class IncomeTaxProfitLoss(BaseModel):
    revenue: Decimal
    expenses: Decimal
    profit: Decimal
    unassigned_revenue: Decimal
    unassigned_expenses: Decimal
    fixed_asset_depreciation: Decimal
    fixed_asset_depreciation_provisional: bool
    supplemental_revenue: Decimal | None
    supplemental_expenses: Decimal | None
    supplemental_profit_delta: Decimal | None
    period_result: Decimal | None


class IncomeTaxWorksheet(BaseModel):
    country_code: str | None
    year: int
    availability: IncomeTaxAvailability
    availability_key: str
    available_years: list[int]
    edition: IncomeTaxEdition | None
    accounting_basis: IncomeTaxAccountingBasis
    currency: str | None
    basis_status: Literal["provisional", "finalized"]
    basis_version: str | None
    allocation_version: int | None
    profit_loss: IncomeTaxProfitLoss | None
    rows: list[IncomeTaxRow]
    sources: list[IncomeTaxSource]
    unassigned_source_ids: list[str]


class IncomeTaxAllocationEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: Annotated[str, StringConstraints(min_length=1, max_length=130)]
    splits: Annotated[list[IncomeTaxSplit], Field(min_length=1, max_length=50)] | None = Field(
        description="Complete allocation for this source. Null restores its automatic mapping."
    )


class IncomeTaxSupplementEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_id: IncomeTaxRowId
    decision: IncomeTaxSupplement | None = Field(
        description="A sourced P&L decision. Null removes the current decision."
    )


class IncomeTaxAllocationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: Annotated[int, Field(strict=True, ge=0)]
    expected_basis: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    reason: IncomeTaxReferenceText
    edits: Annotated[list[IncomeTaxAllocationEdit], Field(max_length=500)] = []
    supplement_edits: Annotated[list[IncomeTaxSupplementEdit], Field(max_length=50)] = []

    @model_validator(mode="after")
    def require_edit(self) -> IncomeTaxAllocationCommand:
        if not self.edits and not self.supplement_edits:
            raise ValueError("At least one source edit or supplement edit is required.")
        return self


class IncomeTaxAllocationIssue(BaseModel):
    code: IncomeTaxIssueCode
    source_id: str | None = None
    row_id: str | None = None


class IncomeTaxAllocationErrorDetail(BaseModel):
    code: IncomeTaxAllocationErrorCode
    current_version: int | None
    current_basis: str | None
    issues: list[IncomeTaxAllocationIssue]


class IncomeTaxAllocationError(BaseModel):
    detail: IncomeTaxAllocationErrorDetail


class IncomeTaxAllocationChange(BaseModel):
    source: IncomeTaxSource
    previous_splits: list[IncomeTaxSplit]
    previous_mode: Literal["automatic", "manual", "unassigned"]
    previous_can_restore_automatic: bool


class IncomeTaxSupplementChange(BaseModel):
    row_id: str
    previous_decision: IncomeTaxSupplement | None
    decision: IncomeTaxSupplement | None


class IncomeTaxAllocationRevision(BaseModel):
    edition: IncomeTaxEdition
    version: int
    previous_version: int
    basis_version: str
    reason: str
    actor_id: uuid.UUID
    saved_at: datetime
    changes: list[IncomeTaxAllocationChange]
    supplement_changes: list[IncomeTaxSupplementChange]
