"""Reports API routes (M10 steps 1 & 2).

Endpoints (all GET, owner-only, requires MFA):
  GET /api/v1/reports/profit-loss  – P/L report with time series.
  GET /api/v1/reports/vat-return   – BTW VAT return summary (NL ruleset).

Design:
- Thin controller: validate parameters, call services/reporting, return schema.
- ``from`` is a Python reserved word; accepted via ``Query(..., alias="from")``
  and exposed as ``from`` in OpenAPI (D-alias pattern).
- Auth pattern mirrors api/payments.py: ``current_mfa_user`` + ``_owner_only``
  + ``_require_company_id``.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.auth.deps import current_mfa_user
from jai.db import get_session, set_rls_company
from jai.models._enums import SettingLevel
from jai.models.company import Company
from jai.models.user import User
from jai.schemas.book_guard import ClosedBookYearConflictResponse
from jai.schemas.filing import (
    FilingError,
    FilingHistory,
    FilingPreview,
    FilingPreviewCommand,
    FilingRevisionDetail,
    FilingSaveCommand,
    FilingWorkspace,
)
from jai.schemas.income_tax import (
    AnnualIncomeTaxWorksheet,
    BookBalanceSheet,
    BookSupplementCommand,
    BookSupplementError,
    BookSupplementRevision,
    IncomeTaxAllocationCommand,
    IncomeTaxAllocationError,
    IncomeTaxAllocationRevision,
    IncomeTaxWorksheet,
)
from jai.schemas.private_funding import (
    FundingCommand,
    FundingDecisionConflict,
    FundingSourceNotFound,
    PrivateFundingPreview,
)
from jai.schemas.report import (
    DashboardSummary,
    ExpenseReport,
    IcpReport,
    ProfitLossReport,
    VatReturnReport,
)
from jai.schemas.setting import SETTING_KEY_VAT_RATE_TIERS, VatRateTiers
from jai.schemas.vat_balance import (
    VatBalanceConflict,
    VatBalancePreview,
    VatBalancePreviewCommand,
    VatBalanceSaveCommand,
)
from jai.services.book_guard import BookYearWriteConflict
from jai.services.reporting import (
    book_balance,
    book_close,
    filing,
    income_tax,
    private_funding,
    vat_balance,
    vat_balance_save,
)
from jai.services.reporting.btw import compute_vat_return
from jai.services.reporting.dashboard import compute_dashboard
from jai.services.reporting.expenses import compute_expense_report
from jai.services.reporting.icp import compute_icp
from jai.services.reporting.pl import compute_profit_loss
from jai.services.settings import get_setting

router = APIRouter(prefix="/api/v1", tags=["reports"])


# ---------------------------------------------------------------------------
# Auth helpers (mirror payments.py pattern)
# ---------------------------------------------------------------------------


def _owner_only(user: User) -> None:
    if user.role != "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Owner access required."
        )


def _require_company_id(user: User) -> uuid.UUID:
    if user.company_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User has no company associated.",
        )
    return user.company_id


# ---------------------------------------------------------------------------
# P/L report
# ---------------------------------------------------------------------------


@router.get(
    "/reports/profit-loss",
    response_model=ProfitLossReport,
    response_model_by_alias=True,
)
async def get_profit_loss(
    date_from: Annotated[date, Query(alias="from", description="Inclusive start date.")],
    date_to: Annotated[date, Query(alias="to", description="Inclusive end date.")],
    granularity: Literal["month", "quarter"] = Query(
        default="month",
        description="Time-series bucket size: 'month' or 'quarter'.",
    ),
    user: User = Depends(current_mfa_user),
    session: AsyncSession = Depends(get_session),
) -> ProfitLossReport:
    """Return a P/L (profit & loss) report for the given date range.

    Revenue is aggregated from invoices with status SENT or COMPLETED,
    using ``base_taxable_amount`` (net EUR, post-discount).

    Expenses are aggregated from confirmed (``is_draft=false``) expenses
    with straight-line depreciation prorated by ``business_percentage``.
    Each expense contributes an annual slice to the year of its purchase
    anniversary within the requested window.

    Returns a top-level summary plus a time-series breakdown by month
    or quarter.
    """
    _owner_only(user)
    company_id = _require_company_id(user)
    await set_rls_company(session, company_id)

    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'from' must not be after 'to'.",
        )

    return await compute_profit_loss(
        session,
        company_id=company_id,
        date_from=date_from,
        date_to=date_to,
        granularity=granularity,
    )


# ---------------------------------------------------------------------------
# VAT return report (M10 step 2)
# ---------------------------------------------------------------------------


@router.get(
    "/reports/vat-return",
    response_model=VatReturnReport,
    response_model_by_alias=True,
)
async def get_vat_return(
    year: int = Query(
        description="Calendar year of the VAT return period (e.g. 2026).",
        ge=2000,
        le=2100,
    ),
    quarter: int = Query(
        description="Quarter of the VAT return period (1–4).",
        ge=1,
        le=4,
    ),
    user: User = Depends(current_mfa_user),
    session: AsyncSession = Depends(get_session),
) -> VatReturnReport:
    """Return the BTW (VAT) quarterly return summary for the given year and quarter.

    Aggregates invoice VAT snapshots and expense VAT amounts into the standard
    Dutch BTW return boxes (1a/1b/1c/1d/1e/2a/3a/3b/3c/4a/4b/5b) using the
    NL ruleset.  Non-NL companies fall back to the NL ruleset with a warning.

    The rate tier thresholds (hoog/laag/zero) are read from the company-level
    ``reporting.vat_rate_tiers`` setting (defaults: hoog=21, laag=9, zero=0).

    Box 1d (private-use correction) is non-zero only when quarter == 4 and is
    based on the full calendar year's expenses.
    """
    _owner_only(user)
    company_id = _require_company_id(user)
    await set_rls_company(session, company_id)

    # Fetch the company record (needed for country_code).
    stmt_co = select(Company).where(Company.id == company_id)
    result_co = await session.execute(stmt_co)
    company = result_co.scalar_one_or_none()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Company profile not found.",
        )

    # Load VAT rate tier thresholds from the company-level setting (with defaults).
    tiers_setting = await get_setting(
        session,
        SETTING_KEY_VAT_RATE_TIERS,
        level=SettingLevel.COMPANY,
        scope_id=company_id,
        value_type=VatRateTiers,
    )
    tiers = tiers_setting if tiers_setting is not None else VatRateTiers()

    return await compute_vat_return(
        session,
        company=company,
        year=year,
        quarter=quarter,
        tiers=tiers,
    )


# ---------------------------------------------------------------------------
# ICP report (M10 step 3)
# ---------------------------------------------------------------------------


@router.get(
    "/reports/icp",
    response_model=IcpReport,
)
async def get_icp_report(
    year: int = Query(
        description="Calendar year of the ICP report period (e.g. 2026).",
        ge=2000,
        le=2100,
    ),
    quarter: int = Query(
        description="Quarter of the ICP report period (1–4).",
        ge=1,
        le=4,
    ),
    user: User = Depends(current_mfa_user),
    session: AsyncSession = Depends(get_session),
) -> IcpReport:
    """Return the ICP (Opgaaf ICP) quarterly report for the given year and quarter.

    Lists all EU-B2B reverse-charge invoices (``requires_icp=True``) grouped
    by customer.  The ``total_net`` must equal the BTW box 3b net amount for
    the same quarter (guide §3.2: '3b ≡ Opgaaf ICP').

    Warnings are generated for customers missing a VAT ID or billing
    country code – both are required for the official Opgaaf ICP filing.
    """
    _owner_only(user)
    company_id = _require_company_id(user)
    await set_rls_company(session, company_id)

    # Fetch the company record.
    stmt_co = select(Company).where(Company.id == company_id)
    result_co = await session.execute(stmt_co)
    company = result_co.scalar_one_or_none()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Company profile not found.",
        )

    return await compute_icp(
        session,
        company=company,
        year=year,
        quarter=quarter,
    )


# ---------------------------------------------------------------------------
# Expense report (M10 step 4)
# ---------------------------------------------------------------------------


@router.get(
    "/reports/expenses",
    response_model=ExpenseReport,
    response_model_by_alias=True,
)
async def get_expense_report(
    date_from: Annotated[date, Query(alias="from", description="Inclusive start date.")],
    date_to: Annotated[date, Query(alias="to", description="Inclusive end date.")],
    include_in_pl: bool | None = Query(default=None),
    user: User = Depends(current_mfa_user),
    session: AsyncSession = Depends(get_session),
) -> ExpenseReport:
    """Return an expense report aggregated by category for the given date range.

    Only confirmed expenses (``is_draft=false``) are included, filtered by
    ``expense_date`` within [from, to] (inclusive).

    Each ``by_category`` row reports the raw base-currency amounts (net, VAT,
    gross) and the deductible / non-deductible split of net.  Amounts are the
    original recorded amounts, *not* prorated by ``business_percentage`` or
    ``depreciation_years`` (that is P/L scope, not raw expense reporting).

    When a category has been deleted, its expenses are grouped by the preserved
    ``category_name`` snapshot; same-name snapshots are merged into one row.
    """
    _owner_only(user)
    company_id = _require_company_id(user)
    await set_rls_company(session, company_id)

    if date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'from' must not be after 'to'.",
        )

    return await compute_expense_report(
        session,
        company_id=company_id,
        date_from=date_from,
        date_to=date_to,
        include_in_pl=include_in_pl,
    )


# ---------------------------------------------------------------------------
# Dashboard summary (M10 step 5)
# ---------------------------------------------------------------------------


@router.get(
    "/reports/dashboard",
    response_model=DashboardSummary,
)
async def get_dashboard(
    year: int = Query(
        description="Calendar year for the dashboard (e.g. 2026).",
        ge=2000,
        le=2100,
    ),
    user: User = Depends(current_mfa_user),
    session: AsyncSession = Depends(get_session),
) -> DashboardSummary:
    """Return the dashboard summary for the given year.

    Aggregates:
    - KPI (YTD revenue / expense / profit, current-quarter VAT payable)
    - Monthly series (12 months Jan–Dec)
    - Top 5 expense categories by net amount

    All numbers are derived from the same underlying P/L, BTW, and expense
    report services so they are guaranteed consistent with those sub-reports.

    ``current_quarter_vat_payable`` uses:
    - The current quarter (today's quarter) when ``year`` == current year.
    - Q4 (year-end) when ``year`` is a prior year.
    """
    _owner_only(user)
    company_id = _require_company_id(user)

    # Fetch the company record (needed for country_code in VAT service).
    stmt_co = select(Company).where(Company.id == company_id)
    result_co = await session.execute(stmt_co)
    company = result_co.scalar_one_or_none()
    if company is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Company profile not found.",
        )

    # Load VAT rate tier thresholds (with defaults).
    tiers_setting = await get_setting(
        session,
        SETTING_KEY_VAT_RATE_TIERS,
        level=SettingLevel.COMPANY,
        scope_id=company_id,
        value_type=VatRateTiers,
    )
    tiers = tiers_setting if tiers_setting is not None else VatRateTiers()

    return await compute_dashboard(
        session,
        company=company,
        year=year,
        tiers=tiers,
    )


# Annual income-tax worksheet (M21).
IncomeTaxYear = Annotated[int, Path(ge=2000, le=2100)]
IncomeTaxVersion = Annotated[int, Path(ge=1, le=2_147_483_647)]
_INCOME_TAX_ALLOCATION_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": IncomeTaxAllocationError},
    409: {"model": IncomeTaxAllocationError | ClosedBookYearConflictResponse},
}


def book_prior_close_reader() -> book_balance.PriorCloseReader:
    return book_close.read_prior_close_basis


BookPriorCloseReader = Annotated[
    book_balance.PriorCloseReader, Depends(book_prior_close_reader)
]


async def _income_tax_actor(
    user: User = Depends(current_mfa_user),
    session: AsyncSession = Depends(get_session),
) -> tuple[uuid.UUID, uuid.UUID]:
    _owner_only(user)
    company_id, actor_id = _require_company_id(user), user.id
    # Release the authentication read before the worksheet chooses its snapshot isolation.
    await session.rollback()
    return company_id, actor_id


@router.get("/reports/income-tax/{year}")
async def get_income_tax_worksheet(
    year: IncomeTaxYear,
    prior_close_reader: BookPriorCloseReader,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> AnnualIncomeTaxWorksheet:
    """Read the annual accrued accounts and the available filing worksheet."""
    return await book_balance.read_annual_worksheet(
        session, actor[0], year, prior_close_reader=prior_close_reader,
    )


_BOOK_SUPPLEMENT_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": BookSupplementError},
    409: {"model": BookSupplementError | ClosedBookYearConflictResponse},
}


async def _book_supplements(
    session: AsyncSession,
    actor: tuple[uuid.UUID, uuid.UUID],
    year: int,
    command: BookSupplementCommand,
    prior_close_reader: book_balance.PriorCloseReader,
    *,
    save: bool,
) -> BookBalanceSheet:
    try:
        return await book_balance.review_supplements(
            session, *actor, year, command, save=save, prior_close_reader=prior_close_reader,
        )
    except book_balance.BookSupplementRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


@router.post(
    "/reports/income-tax/{year}/book-supplements/preview", responses=_BOOK_SUPPLEMENT_ERRORS,
)
async def preview_book_supplements(
    year: IncomeTaxYear,
    body: BookSupplementCommand,
    prior_close_reader: BookPriorCloseReader,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> BookBalanceSheet:
    """Preview evidenced book changes without saving them."""
    return await _book_supplements(session, actor, year, body, prior_close_reader, save=False)


@router.put("/reports/income-tax/{year}/book-supplements", responses=_BOOK_SUPPLEMENT_ERRORS)
async def save_book_supplements(
    year: IncomeTaxYear,
    body: BookSupplementCommand,
    prior_close_reader: BookPriorCloseReader,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> BookBalanceSheet:
    """Save a reasoned revision on the expected book basis."""
    return await _book_supplements(session, actor, year, body, prior_close_reader, save=True)


@router.get(
    "/reports/income-tax/{year}/book-supplements/{version}",
    responses={404: {"model": BookSupplementError}},
)
async def get_book_supplement_revision(
    year: IncomeTaxYear,
    version: IncomeTaxVersion,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> BookSupplementRevision:
    """Read an immutable book supplement revision."""
    try:
        return await book_balance.read_supplement_revision(session, actor[0], year, version)
    except book_balance.BookSupplementRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


async def _income_tax_allocation(
    session: AsyncSession,
    actor: tuple[uuid.UUID, uuid.UUID],
    year: int,
    body: IncomeTaxAllocationCommand,
    *,
    save: bool,
) -> IncomeTaxWorksheet:
    company_id, actor_id = actor
    try:
        return await income_tax.review_allocations(
            session, company_id, actor_id, year, body, save=save
        )
    except income_tax.IncomeTaxAllocationRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


@router.post(
    "/reports/income-tax/{year}/allocations/preview",
    responses=_INCOME_TAX_ALLOCATION_ERRORS,
)
async def preview_income_tax_allocations(
    year: IncomeTaxYear,
    body: IncomeTaxAllocationCommand,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> IncomeTaxWorksheet:
    """Preview an allocation without changing the audit history or current worksheet."""
    return await _income_tax_allocation(session, actor, year, body, save=False)


@router.put("/reports/income-tax/{year}/allocations", responses=_INCOME_TAX_ALLOCATION_ERRORS)
async def save_income_tax_allocations(
    year: IncomeTaxYear,
    body: IncomeTaxAllocationCommand,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> IncomeTaxWorksheet:
    """Save a reasoned allocation revision for the expected accounting basis."""
    return await _income_tax_allocation(session, actor, year, body, save=True)


@router.get(
    "/reports/income-tax/{year}/allocations/{version}",
    responses={404: {"model": IncomeTaxAllocationError}, 409: {"model": IncomeTaxAllocationError}},
)
async def get_income_tax_allocation_revision(
    year: IncomeTaxYear,
    version: IncomeTaxVersion,
    edition_version: Annotated[
        str | None, Query(min_length=1, max_length=64, description="Historical filing edition.")
    ] = None,
    country_code: Annotated[
        str | None, Query(pattern=r"^[A-Z]{2}$", description="Country of the historical edition.")
    ] = None,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> IncomeTaxAllocationRevision:
    """Read an immutable allocation revision, including a historical filing edition."""
    try:
        return await income_tax.read_allocation_revision(
            session, actor[0], year, version, edition_version, country_code
        )
    except income_tax.IncomeTaxAllocationRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


_FILING_REVIEW_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": FilingError},
    409: {"model": FilingError},
}


@router.get("/reports/income-tax/{year}/filing")
async def get_income_tax_filing(
    year: IncomeTaxYear,
    prior_close_reader: BookPriorCloseReader,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> FilingWorkspace:
    """Read the current filing basis, applicable revision, and accounting worksheet."""
    return await filing.read_workspace(session, actor[0], year, prior_close_reader)


@router.post(
    "/reports/income-tax/{year}/filing/preview", responses=_FILING_REVIEW_ERRORS,
)
async def preview_income_tax_filing(
    year: IncomeTaxYear,
    body: FilingPreviewCommand,
    prior_close_reader: BookPriorCloseReader,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> FilingPreview:
    """Preview the complete candidate and its diff without writing either history."""
    try:
        return await filing.preview(session, *actor, year, prior_close_reader, body)
    except filing.FilingRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


@router.put("/reports/income-tax/{year}/filing", responses=_FILING_REVIEW_ERRORS)
async def save_income_tax_filing(
    year: IncomeTaxYear,
    body: FilingSaveCommand,
    prior_close_reader: BookPriorCloseReader,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> FilingRevisionDetail:
    """Save one audited draft edit or an explicitly reasoned closed-book revision."""
    try:
        return await filing.save(session, *actor, year, prior_close_reader, body)
    except filing.FilingRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


@router.get("/reports/income-tax/{year}/filing/revisions")
async def get_income_tax_filing_history(
    year: IncomeTaxYear,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> FilingHistory:
    """List immutable draft edits and closed-book revisions, newest first."""
    return await filing.read_history(session, actor[0], year)


@router.get(
    "/reports/income-tax/{year}/filing/revisions/{version}",
    responses={404: {"model": FilingError}},
)
async def get_income_tax_filing_revision(
    year: IncomeTaxYear,
    version: IncomeTaxVersion,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> FilingRevisionDetail:
    """Read the edition, complete inputs, and worksheet at a saved revision."""
    try:
        return await filing.read_revision(session, actor[0], year, version)
    except filing.FilingRejected as exc:
        raise HTTPException(exc.http_status, detail=exc.detail.model_dump(mode="json")) from exc


@router.get("/reports/income-tax/{year}/private-funding")
async def get_private_funding(
    year: IncomeTaxYear,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> PrivateFundingPreview:
    return await private_funding.read(session, actor[0], year)


@router.put(
    "/reports/income-tax/{year}/private-funding/decisions",
    responses={409: {"model": FundingDecisionConflict}, 404: {"model": FundingSourceNotFound}},
)
async def decide_private_funding(
    year: IncomeTaxYear,
    command: FundingCommand,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> PrivateFundingPreview:
    try:
        return await private_funding.save(session, *actor, year, command)
    except (private_funding.FundingRejected, BookYearWriteConflict) as exc:
        raise HTTPException(409, detail=exc.detail.model_dump(mode="json")) from exc
    except private_funding.FundingMissing as exc:
        raise HTTPException(404, detail="FUNDING_SOURCE_NOT_FOUND") from exc


@router.get("/reports/income-tax/{year}/vat-balance")
async def get_vat_balance(
    year: IncomeTaxYear,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> VatBalancePreview:
    return await vat_balance.read(session, actor[0], year)


@router.post(
    "/reports/income-tax/{year}/vat-balance/preview",
    responses={409: {"model": VatBalanceConflict}},
)
async def preview_vat_balance(
    year: IncomeTaxYear,
    command: VatBalancePreviewCommand,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> VatBalancePreview:
    try:
        return await vat_balance.read(session, actor[0], year, command)
    except vat_balance.StaleVatBalance as exc:
        raise HTTPException(409, detail=exc.detail.model_dump(mode="json")) from exc


@router.put(
    "/reports/income-tax/{year}/vat-balance",
    responses={409: {"model": VatBalanceConflict | ClosedBookYearConflictResponse}},
)
async def save_vat_balance(
    year: IncomeTaxYear,
    command: VatBalanceSaveCommand,
    actor: tuple[uuid.UUID, uuid.UUID] = Depends(_income_tax_actor),
    session: AsyncSession = Depends(get_session),
) -> VatBalancePreview:
    try:
        return await vat_balance_save.save(session, *actor, year, command)
    except vat_balance.StaleVatBalance as exc:
        raise HTTPException(409, detail=exc.detail.model_dump(mode="json")) from exc
    except BookYearWriteConflict as exc:
        raise HTTPException(409, detail=exc.detail.model_dump(mode="json")) from exc
