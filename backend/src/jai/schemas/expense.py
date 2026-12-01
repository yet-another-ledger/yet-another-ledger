"""Pydantic schemas for expense (M8 steps 1 + 2).

ExpenseInput               – request body (raw user input only; no gross/base_*/snapshots).
ExpenseRead                – full expense as returned by read endpoints.
ExpenseListItem            – minimal overview row for the expenses list.
ExpenseListResponse        – paginated expenses list.
ExpenseAttachmentRead      – single attachment record (no storage_key / disk path exposed).
ExpenseAttachmentListResponse – list of attachments for one expense.
ExpenseCalculateRequest    – request body for POST /expenses/calculate (preview endpoint).
ExpenseCalculateResult     – result of the VAT preview calculation (not persisted).

Schema layer never computes amounts (red-line 1).  All monetary fields are
``Decimal``.  Text fields use plain ``str`` (red-line 10).
``storage_key`` and disk paths are intentionally absent from all read schemas.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator  # noqa: F401

from jai.models._enums import ExpenseKind, PaidBy, PlCostBasis


class ExpenseRecordedConflictRead(BaseModel):
    code: str
    detail: str


class ExpenseWriteConflictRead(BaseModel):
    detail: ExpenseRecordedConflictRead


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


class ExpenseFixedAssetInput(BaseModel):
    """Optional fixed-asset terms collected alongside a new purchase."""

    asset_name: str = Field(min_length=1, max_length=200)
    in_service_date: date | None = None
    useful_life_years: int = Field(default=5, ge=1, le=100)
    residual_value: Decimal = Field(default=Decimal("0"), ge=0, max_digits=18, decimal_places=2)
    business_percentage: Decimal | None = Field(default=Decimal("100"), ge=0, le=100)
    use_type: Literal["FULL_BUSINESS", "MIXED_USE"] = "FULL_BUSINESS"

    @field_validator("asset_name")
    @classmethod
    def _trim_asset_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Asset name is required.")
        return value

    @field_validator("residual_value")
    @classmethod
    def _residual_value_minor_unit(cls, value: Decimal) -> Decimal:
        if value != value.quantize(Decimal("0.01")):
            raise ValueError("Residual value must be entered to the nearest cent.")
        return value

    @model_validator(mode="after")
    def _use_percentage(self) -> ExpenseFixedAssetInput:
        if self.use_type == "MIXED_USE" and (
            self.business_percentage is None or "business_percentage" not in self.model_fields_set
        ):
            raise ValueError("An estimated business percentage is required for mixed use.")
        if self.use_type == "FULL_BUSINESS" and self.business_percentage not in (
            None,
            Decimal("100"),
        ):
            raise ValueError("Full-business use requires a 100% business percentage.")
        return self


class ExpenseBaseInput(BaseModel):
    """Request body for POST/PUT /api/v1/expenses.

    Only collects raw user input – net/vat amounts, date, category, treatment,
    rate, supplier, reference, note, deductible.  All computed fields
    (gross, base_*, snapshots, currency, exchange_rate, is_draft) are derived
    by the service layer (red-line 1).
    """

    expense_date: date
    category_id: uuid.UUID
    supplier_name: str | None = None
    vat_treatment_id: uuid.UUID
    vat_rate_id: uuid.UUID
    net_amount: Decimal = Field(ge=0, description="Net (excl. VAT) amount ≥ 0.")
    vat_amount: Decimal = Field(ge=0, description="VAT amount ≥ 0.")
    deductible: bool | None = Field(
        default=None,
        description=(
            "Whether this expense is VAT-deductible. "
            "Defaults to category.default_deductible, then True."
        ),
    )
    reference: str | None = None
    note: str | None = None

    # -- Bookkeeping fields (M8.5, D1–D4) ------------------------------------
    paid_by: PaidBy = PaidBy.BUSINESS
    business_percentage: Decimal = Field(
        default=Decimal("100"),
        ge=0,
        le=100,
        description="Business-use percentage 0–100.",
    )
    depreciation_years: int = Field(
        default=1,
        ge=1,
        description="Depreciation years; 1 = fully expensed this year.",
    )
    include_in_pl: bool = True
    pl_cost_basis: PlCostBasis = PlCostBasis.NET
    # Legacy purchase clients may send fields the server derives (for example
    # is_draft). Preserve the original ignore behavior while each new
    # registration field is explicitly guarded at incompatible entry points.
    model_config = ConfigDict(extra="ignore")

    @field_validator("net_amount", "vat_amount")
    @classmethod
    def _non_negative(cls, v: Decimal) -> Decimal:
        if v < 0:
            raise ValueError("Amount must be ≥ 0.")
        return v


class ExpenseInput(ExpenseBaseInput):
    """Create expense contract, including optional replay-protected asset terms."""

    fixed_asset: ExpenseFixedAssetInput | None = None
    client_submission_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _asset_submission_requires_id(self) -> ExpenseInput:
        if self.fixed_asset is not None and self.client_submission_id is None:
            raise ValueError("A client submission ID is required when registering an asset.")
        return self


class ReceiptInboxExpenseInput(ExpenseBaseInput):
    """Inbox confirmation retains file-revision protection, not create replay IDs."""

    fixed_asset: ExpenseFixedAssetInput | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_create_replay_id(cls, value: object) -> object:
        if isinstance(value, dict) and "client_submission_id" in value:
            raise ValueError("client_submission_id is not supported for receipt confirmation.")
        return value


class ExpenseUpdateInput(ExpenseBaseInput):
    """Update contract excludes creation-only asset registration fields."""

    @model_validator(mode="before")
    @classmethod
    def _reject_creation_fields(cls, value: object) -> object:
        if isinstance(value, dict):
            unsupported = {"fixed_asset", "client_submission_id"}.intersection(value)
            if unsupported:
                fields = ", ".join(sorted(unsupported))
                raise ValueError(f"Creation-only fields are not supported: {fields}.")
        return value

# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


class ExpenseRead(BaseModel):
    """Full expense record as returned by read endpoints."""

    id: uuid.UUID
    kind: ExpenseKind
    expense_date: date

    # Category (FK SET NULL + snapshot)
    category_id: uuid.UUID | None = None
    category_name: str | None = None

    supplier_name: str | None = None

    # VAT treatment (FK RESTRICT + snapshot)
    vat_treatment_id: uuid.UUID | None = None
    vat_treatment_code: str
    vat_treatment_label: str
    vat_treatment_effect: str

    # VAT rate (FK RESTRICT + snapshot)
    vat_rate_id: uuid.UUID | None = None
    vat_rate_percent: Decimal
    vat_rate_label: str

    # Amounts
    net_amount: Decimal
    vat_amount: Decimal
    gross_amount: Decimal

    # Deductibility
    deductible: bool

    # Currency (D10)
    currency: str
    exchange_rate: Decimal
    base_net_amount: Decimal
    base_vat_amount: Decimal
    base_gross_amount: Decimal

    # Optional fields
    reference: str | None = None
    note: str | None = None

    # Bookkeeping fields (M8.5)
    paid_by: PaidBy
    business_percentage: Decimal
    depreciation_years: int
    include_in_pl: bool
    pl_cost_basis: PlCostBasis

    # Draft flag (D3)
    is_draft: bool

    # Recurring expense backlink (step 3: FK → recurring_expense.id, SET NULL on delete)
    recurring_expense_id: uuid.UUID | None = None
    linked_fixed_asset_id: uuid.UUID | None = None

    # Attachment count (populated by service; step 2 will use real counts)
    attachment_count: int = 0

    # Timestamps
    created_at: datetime
    updated_at: datetime


# ---------------------------------------------------------------------------
# List item
# ---------------------------------------------------------------------------


class ExpenseListItem(BaseModel):
    """Minimal overview row for GET /api/v1/expenses."""

    id: uuid.UUID
    kind: ExpenseKind
    expense_date: date
    category_name: str | None = None
    supplier_name: str | None = None
    net_amount: Decimal
    vat_amount: Decimal
    gross_amount: Decimal
    deductible: bool
    is_draft: bool
    attachment_count: int = 0

    # Bookkeeping fields (M8.5 – visible in list like an Excel row, D1/D9)
    paid_by: PaidBy
    business_percentage: Decimal
    depreciation_years: int
    include_in_pl: bool
    pl_cost_basis: PlCostBasis


# ---------------------------------------------------------------------------
# List response
# ---------------------------------------------------------------------------


class ExpenseListResponse(BaseModel):
    """Paginated expenses list."""

    items: list[ExpenseListItem]
    total: int


# ---------------------------------------------------------------------------
# Attachment read schemas (step 2)
# ---------------------------------------------------------------------------


class ExpenseAttachmentRead(BaseModel):
    """Single attachment as returned by the API.

    ``storage_key`` and disk paths are intentionally absent (red-line 7 /
    M8 D2): clients must not know where files are stored on disk.
    """

    id: uuid.UUID
    expense_id: uuid.UUID
    filename: str | None = None
    mime_type: str
    byte_size: int
    created_at: datetime


class ExpenseAttachmentListResponse(BaseModel):
    """List of attachments for a single expense."""

    items: list[ExpenseAttachmentRead]


# ---------------------------------------------------------------------------
# AI pre-fill response (step 4)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Calculate preview schemas (VAT auto-compute, not persisted)
# ---------------------------------------------------------------------------


class ExpenseCalculateRequest(BaseModel):
    """Request body for POST /expenses/calculate.

    The preview endpoint derives VAT and gross from ``net_amount`` and the
    selected ``vat_rate_id``.  It does **not** persist any data.

    Both ``net_amount`` and ``vat_rate_id`` are required.  The VAT rate must
    belong to the caller's company (scoped server-side).
    """

    net_amount: Decimal = Field(ge=0, description="Net (excl. VAT) amount ≥ 0.")
    vat_rate_id: uuid.UUID


class ExpenseCalculateResult(BaseModel):
    """Result of a VAT preview calculation.

    Returned by POST /expenses/calculate; never persisted.  All amounts are
    quantised to the currency's minor unit (EUR = 2 dp) by the service.
    """

    net_amount: Decimal
    vat_amount: Decimal
    gross_amount: Decimal
    vat_rate_percent: Decimal


class ExpenseCostPreviewRequest(BaseModel):
    """Raw inputs needed for a backend-authoritative annual P/L preview."""

    net_amount: Decimal = Field(ge=0)
    vat_amount: Decimal = Field(ge=0)
    vat_treatment_id: uuid.UUID
    category_id: uuid.UUID | None = None
    deductible: bool | None = None
    pl_cost_basis: PlCostBasis = PlCostBasis.AUTO
    include_in_pl: bool = True
    business_percentage: Decimal = Field(ge=0, le=100)
    depreciation_years: int = Field(ge=1)


class ExpenseCostPreviewResult(BaseModel):
    """Saved expense cost inputs; linked purchases also include effective asset P&L cost."""

    cost_basis_amount: Decimal
    annual_cost: Decimal
    included_in_pl: bool
    linked_fixed_asset_id: uuid.UUID | None = None
    effective_annual_cost: Decimal | None = None


class FixedAssetPreviewRequest(BaseModel):
    """Proposed fixed-asset terms; the preview is strictly read-only."""

    asset_name: str = Field(min_length=1, max_length=200)
    in_service_date: date | None = None
    useful_life_years: int = Field(ge=1, le=100)
    residual_value: Decimal = Field(ge=0, max_digits=18, decimal_places=2)
    business_percentage: Decimal = Field(ge=0, le=100)
    use_type: Literal["FULL_BUSINESS", "MIXED_USE"]

    @field_validator("residual_value")
    @classmethod
    def _residual_value_minor_unit(cls, value: Decimal) -> Decimal:
        if value != value.quantize(Decimal("0.01")):
            raise ValueError("Residual value must be entered to the nearest cent.")
        return value


class FixedAssetMonthlyDepreciation(BaseModel):
    period_end: date
    amount: Decimal
    business_amount: Decimal
    private_use_reduction: Decimal
    opening_book_value: Decimal
    cumulative_amount: Decimal
    closing_book_value: Decimal


class FixedAssetYearDelta(BaseModel):
    year: int
    provisional: bool = False
    legacy_expense_amount: Decimal
    planned_legacy_expense_amount: Decimal
    asset_depreciation: Decimal
    business_use_reduction: Decimal
    fixed_asset_depreciation: Decimal
    realized_asset_depreciation: Decimal
    planned_fixed_asset_depreciation: Decimal
    planned_difference: Decimal
    planned_business_use_reduction: Decimal
    difference: Decimal
    opening_book_value: Decimal
    planned_opening_book_value: Decimal
    cumulative_depreciation: Decimal
    closing_book_value: Decimal
    planned_closing_book_value: Decimal


class FixedAssetPeriodDelta(BaseModel):
    """M10-range legacy baseline versus completed-month asset contribution."""

    period_end: date
    legacy_attribution_date: date | None
    fixed_asset_attribution_date: date | None
    legacy_expense_amount: Decimal
    planned_legacy_expense_amount: Decimal
    fixed_asset_depreciation: Decimal
    planned_fixed_asset_depreciation: Decimal
    difference: Decimal
    planned_difference: Decimal
    completed_period: bool


class FixedAssetPreviewResult(BaseModel):
    expense_id: uuid.UUID
    source_updated_at: datetime | None = None
    preview_token: str
    expense_date: date
    acquisition_cost: Decimal
    residual_value: Decimal
    depreciable_amount: Decimal
    annual_baseline: Decimal
    legacy_annual_cost: Decimal
    pending_in_service: bool
    prior_years_affected: list[int]
    conversion_blocked: bool
    conversion_block_reason: str | None
    reporting_as_of: date
    preview_period_start: date
    preview_period_end: date
    legacy_preview_truncated: bool
    period_deltas: list[FixedAssetPeriodDelta]
    monthly_schedule: list[FixedAssetMonthlyDepreciation]
    yearly_deltas: list[FixedAssetYearDelta]


class FixedAssetConfirmRequest(FixedAssetPreviewRequest):
    """Terms previously previewed by the server, bound by its signed token."""

    preview_token: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class FixedAssetRead(BaseModel):
    id: uuid.UUID
    acquisition_expense_id: uuid.UUID
    battery_asset_id: uuid.UUID | None = None
    name: str
    acquisition_date: date
    in_service_date: date | None
    acquisition_cost: Decimal
    residual_value: Decimal
    useful_life_years: int
    business_percentage: Decimal
    use_type: Literal["FULL_BUSINESS", "MIXED_USE"]
    version: int
    pending_in_service: bool
    yearly_deltas: list[FixedAssetYearDelta]


# ---------------------------------------------------------------------------
# AI pre-fill response (step 4)
# ---------------------------------------------------------------------------


class ExpenseAIPrefill(BaseModel):
    """Fields pre-filled by the AI receipt extraction pipeline (D5).

    All fields are optional – the model may not be able to extract every
    value, and the caller should treat missing fields as "needs manual input".
    This schema intentionally contains **no credentials** and is **not
    persisted** – it is returned directly to the frontend so the user can
    review and confirm before saving a proper expense record.

    ``suggested_category_name`` is the raw text returned by the model.
    ``suggested_category_id`` is populated by the service when the name can be
    matched (case-insensitive, best-effort) against the company's expense
    categories.

    VAT treatment is a reviewable, dictionary-resolved suggestion. It is never
    an authoritative booking choice.
    """

    expense_date: date | None = None
    supplier_name: str | None = None
    net_amount: Decimal | None = None
    vat_amount: Decimal | None = None
    vat_rate_percent: Decimal | None = None
    suggested_category_name: str | None = None
    suggested_category_id: uuid.UUID | None = None
    raw_model_note: str | None = None
    confidence: str | None = None
    summary: str | None = None
    suggested_vat_treatment: ExpenseVatTreatmentSuggestion | None = None
    suggested_product_name: str | None = Field(default=None, max_length=200)
    suggested_product_brand: str | None = Field(default=None, max_length=100)
    suggested_product_model: str | None = Field(default=None, max_length=100)


class ExpenseVatTreatmentSuggestion(BaseModel):
    """Company dictionary reference and short evidence statement."""

    id: uuid.UUID
    code: str
    reason: str = Field(min_length=1, max_length=240)

    @field_validator("reason", mode="before")
    @classmethod
    def _trim_reason(cls, value: object) -> object:
        # Normalize before Field's max_length check so the API contract applies
        # to the trimmed evidence text, including when reading nested JSONB.
        if not isinstance(value, str):
            return value
        value = value.strip()
        if not value or len(value) > 240 or not _is_jsonb_safe_text(value):
            raise ValueError("Reason must contain 1–240 non-whitespace characters.")
        return value


def _is_jsonb_safe_text(value: str) -> bool:
    """Reject text PostgreSQL JSONB/UTF-8 cannot store without losing fields."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return True
