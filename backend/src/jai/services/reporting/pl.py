"""P/L (profit & loss) reporting service (M10 step 1).

Public API
----------
``compute_profit_loss(session, company_id, date_from, date_to, granularity)``
    Aggregate revenues and expenses into a ``ProfitLossReport``.

Design decisions (see M10.md D1–D6, D-DEP, D-PCT)
---------------------------------------------------
D1  Pure-read: only SELECT queries, no writes.
D2  Accrual basis by document date (invoice_date / expense_date).
D3  Revenue: status ∈ {SENT, COMPLETED}; Cost: is_draft = false.
D4  All amounts from ``base_*`` columns (EUR, exchange_rate = 1 in v1).
D6  Sum already-persisted to-the-cent values; never re-round the aggregate.

Depreciation / business% (D-DEP, D-PCT)
----------------------------------------
For each qualifying expense the **annual depreciation slice** is:

    annual_slice = base_net_amount × (business_percentage / 100) ÷ depreciation_years

Each per-expense annual slice is quantised to the currency's minor unit
(EUR = 2 decimal places, ROUND_HALF_UP) immediately after calculation,
before accumulation into buckets.  This aligns with the M7.5 "to-the-cent"
direction (D6) and keeps ``expense_actual`` / ``profit`` at a consistent
2-decimal precision throughout the report.

Sub-bucket assignment rule (⚠️ ASSUMPTION – explicitly documented)
-------------------------------------------------------------------
The design document (M10.md) specifies "straight-line depreciation by year"
but does **not** specify how the annual slice is assigned to sub-annual
time buckets (months / quarters).

**Assumption adopted here (v1)**:
  The annual slice for year Y is attributed to the bucket that contains the
  "purchase anniversary date" = ``expense_date`` with the year component
  replaced by Y.  Special case: if ``expense_date`` is Feb 29 and year Y is
  not a leap year, the anniversary falls on Feb 28.

  Example:
    expense_date = 2024-03-15, depreciation_years = 3
    → Slices:
      - Year 2024: attributed to 2024-03-15  (Q1-2024 or March 2024)
      - Year 2025: attributed to 2025-03-15  (Q1-2025 or March 2025)
      - Year 2026: attributed to 2026-03-15  (Q1-2026 or March 2026)

  Consequence: the sum of all buckets that fall within [date_from, date_to]
  equals ``expense_actual`` in the top-level report (since only anniversary
  dates inside the window are included).

  Rationale: simple, deterministic, easy to test.  It mirrors the intuition
  that "the cost is recognised on the same day of the year as the purchase"
  and avoids arbitrary start-of-year / end-of-year attribution.

Granularity
-----------
- ``month``   → bucket key = (year, month); series label = "YYYY-MM-01"
- ``quarter`` → bucket key = (year, quarter); series label = quarter-start date
  e.g. Q1 → "YYYY-01-01", Q2 → "YYYY-04-01", Q3 → "YYYY-07-01", Q4 → "YYYY-10-01"
"""

from __future__ import annotations

import re
import uuid
from calendar import isleap
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models._enums import (
    ExpenseKind,
    InvoiceDocumentKind,
    InvoiceStatus,
    PlCostBasis,
    VatTreatmentEffect,
)
from jai.models.document import InvoiceCorrection
from jai.models.expense import Expense
from jai.models.external_sales import ExternalSale
from jai.models.fixed_asset import FixedAsset, FixedAssetAnnualUse
from jai.models.invoice import Invoice
from jai.models.mileage import MileageTrip
from jai.schemas.income_tax import IncomeTaxSourceKind
from jai.schemas.report import ExternalSaleReportReference, ProfitLossReport, ProfitLossSeriesItem
from jai.services.expense import compute_annual_pl_cost, compute_pl_cost_basis
from jai.services.money import quantize_to_minor_unit

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ZERO = Decimal("0")


def fixed_asset_recognition_cutoff(report_end: date) -> date:
    """Use only month ends reached by the reporting date and report boundary."""
    return min(report_end, date.today())


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _quarter_start_month(month: int) -> int:
    """Return the first month of the quarter that *month* belongs to."""
    return ((month - 1) // 3) * 3 + 1


def _bucket_key(d: date, granularity: Literal["month", "quarter"]) -> tuple[int, int]:
    """Return a sortable (year, sub-period) key for a date.

    For ``month``:   returns (year, month)     → e.g. (2025, 3)
    For ``quarter``: returns (year, quarter)   → e.g. (2025, 1)
    """
    if granularity == "month":
        return (d.year, d.month)
    else:
        return (d.year, (d.month - 1) // 3 + 1)


def _bucket_label(key: tuple[int, int], granularity: Literal["month", "quarter"]) -> str:
    """Convert a bucket key back to the bucket's start-date ISO string."""
    year, sub = key
    if granularity == "month":
        return f"{year:04d}-{sub:02d}-01"
    else:
        start_month = (sub - 1) * 3 + 1
        return f"{year:04d}-{start_month:02d}-01"


def _anniversary_date(expense_date: date, year: int) -> date:
    """Return the anniversary of *expense_date* in *year*.

    If expense_date is Feb 29 and *year* is not a leap year, returns Feb 28.
    """
    month = expense_date.month
    day = expense_date.day
    if month == 2 and day == 29 and not isleap(year):
        day = 28
    return date(year, month, day)


def _annual_slice(expense: Expense) -> Decimal:
    """Compute the annual depreciation slice for one expense, rounded to cents.

    annual_slice = base_net_amount × (business_percentage / 100) ÷ depreciation_years

    The result is immediately quantised to the currency's minor unit (EUR = 2 dp,
    ROUND_HALF_UP) so that every per-expense slice entering the accumulation
    buckets is already at "to-the-cent" precision (M7.5 / D6).
    """
    if ExpenseKind(expense.kind) == ExpenseKind.MILEAGE:
        net = Decimal(str(expense.base_net_amount))
    else:
        net = compute_pl_cost_basis(
            Decimal(str(expense.base_net_amount)),
            Decimal(str(expense.base_vat_amount)),
            VatTreatmentEffect(expense.vat_treatment_effect),
            expense.deductible,
            PlCostBasis(expense.pl_cost_basis),
            expense.vat_treatment_code,
            Decimal(str(expense.base_gross_amount)),
        )
    biz_pct = Decimal(str(expense.business_percentage))
    return compute_annual_pl_cost(
        net, biz_pct, int(expense.depreciation_years), expense.include_in_pl
    )


# ---------------------------------------------------------------------------
# Core aggregation
# ---------------------------------------------------------------------------


def _build_empty_buckets(
    date_from: date,
    date_to: date,
    granularity: Literal["month", "quarter"],
) -> dict[tuple[int, int], dict[str, Decimal]]:
    """Pre-populate bucket dict with zero values for every period in range.

    Ensures the series is contiguous (no gaps) even for periods with no data.
    """
    buckets: dict[tuple[int, int], dict[str, Decimal]] = {}
    # Walk month by month to enumerate all periods.
    year, month = date_from.year, date_from.month
    end_year, end_month = date_to.year, date_to.month
    while (year, month) <= (end_year, end_month):
        key = _bucket_key(date(year, month, 1), granularity)
        if key not in buckets:
            buckets[key] = {
                "revenue_net": _ZERO,
                "expense_actual": _ZERO,
                "mileage_expense_actual": _ZERO,
                "other_expense_actual": _ZERO,
                "fixed_asset_depreciation": _ZERO,
            }
        # Advance month
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return buckets


@dataclass(frozen=True, slots=True)
class ProfitLossContribution:
    """One sourced amount recognized by the established accrual report."""

    kind: IncomeTaxSourceKind
    document_id: uuid.UUID
    recognized_on: date
    amount: Decimal
    currency: str | None = None
    document_reference: str | None = None
    related_document_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    category_label: str | None = None
    provisional: bool = False
    external_source_name: str | None = None

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.document_id}:{self.recognized_on.isoformat()}"

    @property
    def is_revenue(self) -> bool:
        return self.kind in {"invoice", "invoice_credit", "external_sale"}


def _persisted_basis_currency(currency: str | None, exchange_rate: object) -> str | None:
    # Legacy base-money mirrors are denominated in the document currency at rate 1.
    # A different rate carries no separate persisted base-currency code.
    if (isinstance(currency, str) and exchange_rate == Decimal("1")
            and re.fullmatch(r"[A-Z]{3}", currency)):
        return currency
    return None


async def read_profit_loss_contributions(
    session: AsyncSession,
    company_id: uuid.UUID,
    date_from: date,
    date_to: date,
    *,
    recognition_through: date | None = None,
) -> list[ProfitLossContribution]:
    """Read the recognized inputs, already rounded at their existing recognition points."""
    await set_rls_company(session, company_id)
    contributions: list[ProfitLossContribution] = []

    revenue_statuses = [InvoiceStatus.SENT, InvoiceStatus.COMPLETED]
    invoice_query = select(Invoice).where(
        Invoice.company_id == company_id,
        # Advance never creates revenue. Final contributes the full edited project.
        Invoice.document_kind.in_([InvoiceDocumentKind.STANDARD, InvoiceDocumentKind.FINAL]),
        Invoice.status.in_(revenue_statuses),
        Invoice.invoice_date.between(date_from, date_to),
    )
    invoices = (await session.execute(invoice_query)).scalars().all()
    for invoice in invoices:
        contributions.append(ProfitLossContribution(
            "invoice", invoice.id, invoice.invoice_date,
            quantize_to_minor_unit(Decimal(str(invoice.base_taxable_amount))),
            currency=_persisted_basis_currency(invoice.currency, invoice.exchange_rate),
            document_reference=invoice.invoice_number,
        ))

    # The issue-time fact excludes pre-Final Advance Credits from revenue.
    credit_result = await session.execute(
        select(Invoice, InvoiceCorrection)
        .join(
            InvoiceCorrection,
            and_(
                InvoiceCorrection.credit_note_id == Invoice.id,
                InvoiceCorrection.company_id == Invoice.company_id,
            ),
        )
        .where(
            Invoice.company_id == company_id,
            Invoice.document_kind == InvoiceDocumentKind.CREDIT_NOTE,
            Invoice.status.in_(revenue_statuses),
            InvoiceCorrection.affects_revenue.is_(True),
            Invoice.invoice_date.between(date_from, date_to),
        )
    )
    for credit, correction in credit_result.all():
        contributions.append(ProfitLossContribution(
            "invoice_credit", credit.id, credit.invoice_date,
            -quantize_to_minor_unit(Decimal(str(correction.issued_base_net_amount))),
            currency=_persisted_basis_currency(credit.currency, credit.exchange_rate),
            document_reference=credit.invoice_number,
            related_document_id=correction.source_invoice_id,
        ))

    external_result = await session.scalars(
        select(ExternalSale)
        .where(
            ExternalSale.status == "POSTED",
            ExternalSale.include_in_pl.is_(True),
            ExternalSale.document_date.between(date_from, date_to),
        )
        .order_by(ExternalSale.document_date, ExternalSale.id)
    )
    for sale in external_result.all():
        if sale.document_date is None or sale.original_net_total is None:
            continue
        contributions.append(ProfitLossContribution(
            "external_sale", sale.id, sale.document_date,
            quantize_to_minor_unit(Decimal(str(sale.original_net_total))),
            currency="EUR",  # M16 accepts posted external sales in EUR only.
            document_reference=sale.original_number,
            external_source_name=sale.posted_source_name or "External source",
        ))

    # A confirmed expense can contribute on later purchase anniversaries.
    expense_query = select(Expense).where(
        Expense.company_id == company_id,
        Expense.is_draft.is_(False),
        Expense.include_in_pl.is_(True),
    )
    expenses = (await session.execute(expense_query)).scalars().all()
    fixed_assets = (await session.scalars(select(FixedAsset))).all()
    annual_rows = (await session.scalars(select(FixedAssetAnnualUse))).all()
    annual_by_asset: dict[uuid.UUID, list[FixedAssetAnnualUse]] = {}
    for annual in annual_rows:
        annual_by_asset.setdefault(annual.asset_id, []).append(annual)
    converted_source_ids = {asset.acquisition_expense_id for asset in fixed_assets}
    asset_currencies: dict[uuid.UUID, str | None] = {}
    if converted_source_ids:
        asset_expenses = await session.execute(
            select(Expense.id, Expense.currency, Expense.exchange_rate)
            .where(Expense.id.in_(converted_source_ids))
        )
        asset_currencies = {
            expense_id: _persisted_basis_currency(currency, rate)
            for expense_id, currency, rate in asset_expenses
        }

    mileage_ids = {
        expense.id for expense in expenses if ExpenseKind(expense.kind) == ExpenseKind.MILEAGE
    }
    trip_ids: dict[uuid.UUID, uuid.UUID] = {}
    if mileage_ids:
        trips = (await session.execute(
            select(MileageTrip.expense_id, MileageTrip.id).where(
                MileageTrip.company_id == company_id, MileageTrip.expense_id.in_(mileage_ids)
            )
        )).all()
        trip_ids = {expense_id: trip_id for expense_id, trip_id in trips}

    for expense in expenses:
        if expense.id in converted_source_ids:
            continue
        amount = _annual_slice(expense)
        kind: IncomeTaxSourceKind = (
            "mileage" if ExpenseKind(expense.kind) == ExpenseKind.MILEAGE else "expense"
        )
        for year in range(expense.expense_date.year, expense.expense_date.year + int(
            expense.depreciation_years
        )):
            anniversary = _anniversary_date(expense.expense_date, year)
            if date_from <= anniversary <= date_to:
                contributions.append(ProfitLossContribution(
                    kind, expense.id, anniversary, amount,
                    currency=_persisted_basis_currency(expense.currency, expense.exchange_rate),
                    document_reference=expense.reference,
                    related_document_id=trip_ids.get(expense.id),
                    category_id=expense.category_id,
                    category_label=expense.category_name,
                ))

    # Converted purchases contribute the register's completed monthly schedule.
    from jai.services.fixed_asset_preview import (
        apply_yearly_business_use,
        build_monthly_fixed_asset_schedule,
    )

    cutoff = (
        fixed_asset_recognition_cutoff(date_to)
        if recognition_through is None else min(date_to, recognition_through)
    )
    for asset in fixed_assets:
        if asset.in_service_date is None:
            continue
        annuals = sorted(annual_by_asset.get(asset.id, []), key=lambda item: item.year)
        schedule = build_monthly_fixed_asset_schedule(
            asset.acquisition_cost,
            asset.residual_value,
            asset.useful_life_years,
            asset.in_service_date,
            Decimal("100"),
        )
        provisional_years = apply_yearly_business_use(
            schedule, Decimal(str(asset.business_percentage)), annuals, asset.use_type
        )
        for row in schedule:
            if date_from <= row.period_end <= cutoff:
                contributions.append(ProfitLossContribution(
                    "fixed_asset_depreciation", asset.id, row.period_end, row.business_amount,
                    currency=asset_currencies.get(asset.acquisition_expense_id),
                    document_reference=asset.name,
                    related_document_id=asset.acquisition_expense_id,
                    provisional=row.period_end.year in provisional_years,
                ))
    return contributions


async def compute_profit_loss(
    session: AsyncSession,
    company_id: uuid.UUID,
    date_from: date,
    date_to: date,
    granularity: Literal["month", "quarter"],
) -> ProfitLossReport:
    """Compute the existing time-series view of the recognized contributions."""
    contributions = await read_profit_loss_contributions(session, company_id, date_from, date_to)
    buckets = _build_empty_buckets(date_from, date_to, granularity)
    external_sales: list[ExternalSaleReportReference] = []
    provisional_buckets: set[tuple[int, int]] = set()
    for contribution in contributions:
        key = _bucket_key(contribution.recognized_on, granularity)
        bucket = buckets[key]
        if contribution.is_revenue:
            bucket["revenue_net"] += contribution.amount
            if contribution.kind == "external_sale":
                external_sales.append(ExternalSaleReportReference(
                    external_sale_id=str(contribution.document_id),
                    source_name=contribution.external_source_name or "External source",
                    original_number=contribution.document_reference or "",
                    event_date=contribution.recognized_on,
                ))
            continue
        bucket["expense_actual"] += contribution.amount
        if contribution.kind == "mileage":
            bucket["mileage_expense_actual"] += contribution.amount
        else:
            bucket["other_expense_actual"] += contribution.amount
        if contribution.kind == "fixed_asset_depreciation":
            bucket["fixed_asset_depreciation"] += contribution.amount
            if contribution.provisional:
                provisional_buckets.add(key)

    # -------------------------------------------------------------------
    # 3. Build series (sorted by period) and compute top-level totals
    # -------------------------------------------------------------------
    series: list[ProfitLossSeriesItem] = []
    total_revenue = _ZERO
    total_expense = _ZERO

    for key in sorted(buckets.keys()):
        rev = buckets[key]["revenue_net"]
        exp_actual = buckets[key]["expense_actual"]
        mileage_expense = buckets[key]["mileage_expense_actual"]
        other_expense = buckets[key]["other_expense_actual"]
        fixed_asset_depreciation = buckets[key]["fixed_asset_depreciation"]
        profit_before_mileage = rev - other_expense
        profit_after_mileage = rev - exp_actual
        series.append(
            ProfitLossSeriesItem(
                period=_bucket_label(key, granularity),
                revenue_net=rev,
                expense_actual=exp_actual,
                mileage_expense_actual=mileage_expense,
                other_expense_actual=other_expense,
                fixed_asset_depreciation=fixed_asset_depreciation,
                fixed_asset_depreciation_provisional=key in provisional_buckets,
                profit_before_mileage=profit_before_mileage,
                profit_after_mileage=profit_after_mileage,
                profit=profit_after_mileage,
            )
        )
        total_revenue = total_revenue + rev
        total_expense = total_expense + exp_actual

    total_profit = total_revenue - total_expense
    total_mileage_expense = sum(
        (bucket["mileage_expense_actual"] for bucket in buckets.values()), _ZERO
    )
    total_other_expense = sum(
        (bucket["other_expense_actual"] for bucket in buckets.values()), _ZERO
    )
    total_profit_before_mileage = total_revenue - total_other_expense

    return ProfitLossReport(
        date_from=date_from,
        date_to=date_to,
        granularity=granularity,
        revenue_net=total_revenue,
        expense_actual=total_expense,
        mileage_expense_actual=total_mileage_expense,
        other_expense_actual=total_other_expense,
        profit_before_mileage=total_profit_before_mileage,
        profit_after_mileage=total_profit,
        profit=total_profit,
        series=series,
        by_category=None,
        external_sales=external_sales,
        fixed_asset_depreciation=sum(
            (bucket["fixed_asset_depreciation"] for bucket in buckets.values()), _ZERO
        ),
        fixed_asset_depreciation_provisional=any(key in provisional_buckets for key in buckets),
    )
