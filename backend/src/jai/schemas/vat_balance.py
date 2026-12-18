"""Read-only annual VAT reconciliation contract."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from jai.schemas.battery import BatteryAnnualMissingInput
from jai.schemas.income_tax import (
    BookAmount,
    BookOpeningBasis,
    IncomeTaxEntryAmount,
    IncomeTaxReferenceText,
)

type Quarter = Literal[1, 2, 3, 4]
type VatCell = Literal["vat_payable", "vat_receivable"]
type IssueCode = Literal[
    "unsupported_basis", "legacy_close", "unknown_opening", "opening_mismatch",
    "before_opening_cutoff",
    "invalid_carry", "consumed_mismatch", "unknown_quarter", "duplicate_quarter",
    "calculation_difference", "filing_difference", "calculator_warning", "incomplete_1d",
    "missing_period", "missing_booking", "currency_mismatch", "unmatched_period",
    "direction_conflict", "overpayment", "duplicate_adjustment", "invalid_adjustment",
    "closed_difference", "manual_review", "duplicate_evidence",
]


class VatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VatPeriod(VatInput):
    tax_year: Annotated[int, Field(ge=2000, le=2100)]
    quarter: Quarter


class VatEvidence(VatInput):
    reference: IncomeTaxReferenceText
    explanation: IncomeTaxReferenceText


class VatQuarterAmount(VatInput):
    quarter: Quarter
    kind: Literal["estimate", "filed"]
    amount: IncomeTaxEntryAmount
    evidence: VatEvidence
    filed_amount: IncomeTaxEntryAmount | None = None
    filed_on: date | None = None
    payment_reference: IncomeTaxReferenceText | None = None
    difference_evidence: VatEvidence | None = None


class VatQuarterNotApplicable(VatInput):
    quarter: Quarter
    kind: Literal["not_applicable"]
    evidence: VatEvidence
    difference_evidence: VatEvidence | None = None


type VatQuarterInput = Annotated[
    VatQuarterAmount | VatQuarterNotApplicable, Field(discriminator="kind")
]


class VatOpeningItem(VatInput):
    period: VatPeriod
    amount: IncomeTaxEntryAmount
    evidence: VatEvidence
    consumed_bank_ids: list[UUID] = Field(default_factory=list, max_length=500)
    consumed_adjustment_references: list[IncomeTaxReferenceText] = Field(
        default_factory=list, max_length=500,
    )


class VatAdjustment(VatInput):
    period: VatPeriod
    effective_on: date
    amount: IncomeTaxEntryAmount
    evidence: VatEvidence
    offset_period: VatPeriod | None = None


class VatManualBalance(VatInput):
    payable: IncomeTaxEntryAmount = Field(ge=0)
    receivable: IncomeTaxEntryAmount = Field(ge=0)
    evidence: VatEvidence
    current_payable: IncomeTaxEntryAmount | None = Field(default=None, ge=0)
    current_receivable: IncomeTaxEntryAmount | None = Field(default=None, ge=0)
    current_evidence: VatEvidence | None = None


class VatBalancePreviewCommand(VatInput):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [
        {
            "expected_book_basis": "book-basis-from-get",
            "expected_vat_basis": "vat-basis-from-get",
            "quarters": [{
                "quarter": 4, "kind": "estimate", "amount": "126.00",
                "evidence": {
                    "reference": "SYNTH-Q4", "explanation": "Approved year-end VAT working paper",
                },
            }],
        },
        {"expected_book_basis": "book-basis-from-get", "expected_vat_basis": "vat-basis-from-get"},
    ]})

    expected_book_basis: str = Field(min_length=1, max_length=128)
    expected_vat_basis: str = Field(min_length=1, max_length=128)
    quarters: list[VatQuarterInput] = Field(default_factory=list, max_length=4)
    opening_items: list[VatOpeningItem] = Field(default_factory=list, max_length=100)
    adjustments: list[VatAdjustment] = Field(default_factory=list, max_length=100)
    manual_balance: VatManualBalance | None = None
    confirm_replacement: bool = False


class VatBalanceIssue(BaseModel):
    code: IssueCode
    blocking: bool
    period: VatPeriod | None = None
    entry_id: UUID | None = None
    adjustment_reference: str | None = None
    cell: VatCell | None = None
    views: list[Literal["cutoff", "current"]]


class VatBalanceQuarter(BaseModel):
    quarter: Quarter
    calculated: Decimal
    private_use: Decimal
    private_use_complete: bool
    private_use_missing_inputs: list[BatteryAnnualMissingInput]
    calculation_basis: str
    calculation_difference: Decimal | None
    filing_difference: Decimal | None
    decision: VatQuarterInput | None
    warnings: list[str]


class VatBalanceSettlement(BaseModel):
    entry_id: UUID
    classification: Literal["VAT_PAYMENT", "VAT_REFUND"]
    revision: int
    source_id: UUID
    source_currency: str
    booking_on: date | None
    period: VatPeriod | None
    amount: Decimal
    reference: str | None


class VatBalanceItem(BaseModel):
    period: VatPeriod
    amount: Decimal
    residual: Decimal | None
    opening_item: VatOpeningItem | None = None
    previous_cutoff: date | None = None
    source_close_id: UUID | None = None
    applied_bank_ids: list[UUID]
    applied_adjustment_references: list[str]


class VatBalanceView(BaseModel):
    through: date
    basis: str
    payable: Decimal | None
    receivable: Decimal | None
    kind: Literal["reconciled", "incomplete", "manual", "frozen"]
    items: list[VatBalanceItem]


class VatBalanceCell(BaseModel):
    row: VatCell
    opening: BookAmount
    existing: BookAmount
    proposed: Decimal | None
    difference: Decimal | None
    detail_reference: str
    periods: list[VatPeriod]


class VatBalancePreview(BaseModel):
    year: int
    currency: str
    book_basis: str
    vat_basis: str
    active_close_version: int | None
    opening_basis: BookOpeningBasis
    quarters: list[VatBalanceQuarter]
    settlements: list[VatBalanceSettlement]
    adjustments: list[VatAdjustment]
    manual_balance: VatManualBalance | None
    cutoff: VatBalanceView
    current: VatBalanceView
    cells: list[VatBalanceCell]
    issues: list[VatBalanceIssue]
    book_difference: Decimal | None
    proposed_book_difference: Decimal | None
    replacement_required: bool
    replacement_confirmed: bool


class VatBalanceConflictDetail(BaseModel):
    code: Literal["vat_balance_stale"] = "vat_balance_stale"
    book_basis: str
    vat_basis: str
    rows: list[VatCell]


class VatBalanceConflict(BaseModel):
    detail: VatBalanceConflictDetail
