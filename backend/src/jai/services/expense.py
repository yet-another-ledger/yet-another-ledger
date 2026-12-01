"""Expense service – CRUD, list, and attachment management (M8 steps 1 + 2).

Public API
----------
- ``create_expense``        – validate guards, compute amounts/snapshots, persist.
- ``list_expenses``         – filtered/paginated/sorted list for the company.
- ``get_expense``           – fetch by id + company_id (404 guard).
- ``update_expense``        – recompute amounts/snapshots and write back.
- ``delete_expense``        – delete the expense; service deletes attachment disk
                              files after DB commit (D12); DB CASCADE removes rows.
- ``add_attachment``        – validate + save receipt file to storage + persist metadata.
- ``list_attachments``      – return all attachments for an expense (company-scoped).
- ``get_attachment_content``– load attachment content from storage for inline serving.
- ``delete_attachment``     – delete attachment DB row + disk file.

Red-line compliance
-------------------
1. All money logic (gross = net + vat, quantize_to_minor_unit) is here in
   the service.  Schema layer never computes amounts.
2. company_id is always injected by the service; front-end never provides it.
3. No manual cascade deletes – DB ON DELETE CASCADE handles sub-tables.
   Disk-file cleanup for attachments is explicit here (D12).
5. vat_treatment.side == PURCHASE guard – sales-side treatments are rejected.
7. Receipt storage uses only controlled filenames (UUID + whitelisted ext);
   client filename is stored for display only, never used in disk paths.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models._enums import ExpenseKind, PaidBy, PlCostBasis, VatTreatmentEffect, VatTreatmentSide
from jai.models.battery import BatteryAnnualUse, BatteryAsset
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.models.company import Company
from jai.models.dictionary import ExpenseCategory
from jai.models.expense import Expense, ExpenseSubmission
from jai.models.expense_attachment import ExpenseAttachment
from jai.models.recurring_expense import RecurringExpense
from jai.models.vat import VatRate, VatTreatment
from jai.schemas.expense import (
    ExpenseAttachmentListResponse,
    ExpenseAttachmentRead,
    ExpenseBaseInput,
    ExpenseCalculateRequest,
    ExpenseCalculateResult,
    ExpenseCostPreviewRequest,
    ExpenseCostPreviewResult,
    ExpenseInput,
    ExpenseListItem,
    ExpenseListResponse,
    ExpenseRead,
    ExpenseUpdateInput,
)
from jai.services.book_guard import (
    begin_write,
    closed_years,
    current_time,
    guard_years,
    require_open,
)
from jai.services.mileage import _lock_mileage_company
from jai.services.money import quantize_to_minor_unit
from jai.services.reporting.book_close_expense import (
    append_expense_attachment,
    unarchived_attachment_keys,
)
from jai.services.storage import (
    MIME_TO_EXT,
    Storage,
    validate_receipt,
)

logger = logging.getLogger(__name__)


class ExpenseConflict(ValueError):
    """A protected or stale Expense write conflicts with retained accounting state."""

    code = "BATTERY_EXPENSE_PROTECTED"


# ---------------------------------------------------------------------------
# Pure computation helpers (independently unit-testable, no DB)
# ---------------------------------------------------------------------------


def compute_expense_amounts(
    net: Decimal,
    vat: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Compute (net, vat, gross) quantised to the currency minor unit.

    Both ``net`` and ``vat`` are authority inputs (D8: no validation that
    vat == net × rate).  Each is quantised independently to 2 dp (EUR cents),
    then gross = net + vat is quantised once more.

    Returns
    -------
    (net_q, vat_q, gross_q)
        All three quantised to 2 decimal places (ROUND_HALF_UP).

    Examples
    --------
    >>> from decimal import Decimal
    >>> compute_expense_amounts(Decimal("100"), Decimal("21"))
    (Decimal('100.00'), Decimal('21.00'), Decimal('121.00'))
    >>> # net×rate ≠ vat is accepted (D8)
    >>> compute_expense_amounts(Decimal("99.99"), Decimal("20.99"))
    (Decimal('99.99'), Decimal('20.99'), Decimal('120.98'))
    """
    net_q = quantize_to_minor_unit(net)
    vat_q = quantize_to_minor_unit(vat)
    gross_q = quantize_to_minor_unit(net_q + vat_q)
    return net_q, vat_q, gross_q


def compute_expense_vat_from_rate(
    net: Decimal,
    vat_rate_percent: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Derive (net_q, vat_q, gross_q) from net × rate%, quantised to minor unit.

    Mirrors ``compute_expense_amounts``' rounding strategy: quantise *net*
    first, derive VAT from the quantised net, then gross = net_q + vat_q
    quantised once more.

    This is a **pure function** (no DB access) designed to be independently
    unit-testable.  The companion service function
    ``calculate_expense_preview`` loads the rate from the DB and calls this.

    Parameters
    ----------
    net:
        Raw net amount (excl. VAT).  Will be quantised to 2 dp as the first
        step.
    vat_rate_percent:
        The VAT rate as a percentage value, e.g. ``Decimal("21")`` for 21%.

    Returns
    -------
    (net_q, vat_q, gross_q)
        All three quantised to 2 decimal places (ROUND_HALF_UP).

    Examples
    --------
    >>> from decimal import Decimal
    >>> compute_expense_vat_from_rate(Decimal("100"), Decimal("21"))
    (Decimal('100.00'), Decimal('21.00'), Decimal('121.00'))
    >>> compute_expense_vat_from_rate(Decimal("0"), Decimal("21"))
    (Decimal('0.00'), Decimal('0.00'), Decimal('0.00'))
    """
    net_q = quantize_to_minor_unit(net)
    vat_q = quantize_to_minor_unit(net_q * vat_rate_percent / Decimal("100"))
    gross_q = quantize_to_minor_unit(net_q + vat_q)
    return net_q, vat_q, gross_q


def compute_pl_cost_basis(
    net: Decimal,
    vat: Decimal,
    effect: VatTreatmentEffect,
    deductible: bool,
    basis: PlCostBasis,
    treatment_code: str = "",
    gross: Decimal | None = None,
) -> Decimal:
    """Select the expense basis without counting self-assessed VAT twice."""
    if basis == PlCostBasis.NET:
        return net
    if basis == PlCostBasis.GROSS:
        if gross is not None:
            return gross
        return compute_expense_amounts(net, vat)[2]
    irrecoverable = treatment_code == "EU_B2C_PURCH" or (
        effect == VatTreatmentEffect.APPLY_RATE and not deductible
    )
    if basis == PlCostBasis.AUTO and irrecoverable:
        if gross is not None:
            # Persisted net and VAT are the source snapshots; summing here
            # avoids introducing another pre-allocation rounding boundary.
            return net + vat
        net_q, vat_q, _ = compute_expense_amounts(net, vat)
        return net_q + vat_q
    return net


def compute_annual_pl_cost(
    cost_basis: Decimal,
    business_percentage: Decimal,
    depreciation_years: int,
    include_in_pl: bool,
) -> Decimal:
    """Apply the existing business-use/depreciation rules to one expense."""
    if not include_in_pl:
        return Decimal("0.00")
    amount = cost_basis * business_percentage / Decimal("100") / Decimal(depreciation_years)
    return quantize_to_minor_unit(amount)


def expense_pl_years(expense: Expense) -> range:
    """Calendar years with a recognized legacy expense anniversary."""
    year = expense.expense_date.year
    duration = int(expense.depreciation_years) if expense.include_in_pl else 0
    return range(year, min(year + duration, date.max.year + 1))


def expense_pl_slice(expense: Expense) -> Decimal:
    """Apply the persisted cost basis and report rounding at each anniversary."""
    net = Decimal(str(expense.base_net_amount))
    if ExpenseKind(expense.kind) != ExpenseKind.MILEAGE:
        net = compute_pl_cost_basis(
            net,
            Decimal(str(expense.base_vat_amount)),
            VatTreatmentEffect(expense.vat_treatment_effect),
            expense.deductible,
            PlCostBasis(expense.pl_cost_basis),
            expense.vat_treatment_code,
            Decimal(str(expense.base_gross_amount)),
        )
    return compute_annual_pl_cost(
        net, Decimal(str(expense.business_percentage)), int(expense.depreciation_years),
        expense.include_in_pl,
    )


def _expense_book_facts(
    expense: Expense, *, fixed_asset_registered: bool,
) -> dict[int, tuple[object, ...]]:
    if expense.is_draft:
        return {}
    source_year = expense.expense_date.year
    category = (expense.category_id, expense.category_name)
    currency = (expense.currency, expense.exchange_rate)
    facts: dict[int, tuple[object, ...]] = {}
    if not fixed_asset_registered and expense.include_in_pl:
        annual = expense_pl_slice(expense)
        anniversary = (expense.expense_date.month, expense.expense_date.day)
        facts.update(
            (year, (annual, anniversary, category, currency)) for year in expense_pl_years(expense)
        )
    facts[source_year] = (
        facts.get(source_year), expense.expense_date, category, currency, expense.paid_by,
        expense.vat_treatment_id, expense.vat_treatment_code, expense.vat_treatment_effect,
        expense.vat_rate_id, expense.vat_rate_percent, expense.base_net_amount,
        expense.base_vat_amount, expense.base_gross_amount, expense.deductible,
        expense.business_percentage,
    )
    return facts


def resolve_deductible(
    explicit: bool | None,
    category_default: bool | None,
) -> bool:
    """Resolve the effective deductible flag (D9).

    Priority:
    1. Explicit user input (if not None).
    2. ``category.default_deductible`` (if not None).
    3. Default → ``True``.

    Parameters
    ----------
    explicit:
        The value supplied in ``ExpenseInput.deductible`` (or None if omitted).
    category_default:
        The value of ``ExpenseCategory.default_deductible`` for the chosen
        category (or None if the category has no default set).

    Returns
    -------
    bool
        The effective deductible flag.
    """
    if explicit is not None:
        return explicit
    if category_default is not None:
        return category_default
    return True


# ---------------------------------------------------------------------------
# Internal DB helpers
# ---------------------------------------------------------------------------


async def _load_company(
    session: AsyncSession,
    company_id: uuid.UUID,
) -> Company:
    """Load company by id.  Raises ``LookupError`` if not found."""
    stmt = select(Company).where(Company.id == company_id)
    result = await session.execute(stmt)
    company = result.scalar_one_or_none()
    if company is None:
        raise LookupError("Company not found.")
    return company


async def _load_category(
    session: AsyncSession,
    category_id: uuid.UUID,
    company_id: uuid.UUID,
) -> ExpenseCategory:
    """Load expense category scoped to company.  Raises ``LookupError`` on miss."""
    stmt = select(ExpenseCategory).where(
        ExpenseCategory.id == category_id,
        ExpenseCategory.company_id == company_id,
    )
    result = await session.execute(stmt)
    cat = result.scalar_one_or_none()
    if cat is None:
        raise LookupError("Expense category not found or does not belong to this company.")
    return cat


async def _load_vat_treatment(
    session: AsyncSession,
    treatment_id: uuid.UUID,
    company_id: uuid.UUID,
) -> VatTreatment:
    """Load VAT treatment scoped to company.  Raises on miss or SALES side."""
    stmt = select(VatTreatment).where(
        VatTreatment.id == treatment_id,
        VatTreatment.company_id == company_id,
    )
    result = await session.execute(stmt)
    treatment = result.scalar_one_or_none()
    if treatment is None:
        raise LookupError("VAT treatment not found or does not belong to this company.")
    if VatTreatmentSide(treatment.side) != VatTreatmentSide.PURCHASE:
        raise ValueError(
            "VAT treatment is for the SALES side and cannot be used for an expense. "
            "Please select a PURCHASE-side treatment."
        )
    return treatment


async def _load_vat_rate(
    session: AsyncSession,
    rate_id: uuid.UUID,
    company_id: uuid.UUID,
) -> VatRate:
    """Load VAT rate scoped to company.  Raises ``LookupError`` on miss."""
    stmt = select(VatRate).where(
        VatRate.id == rate_id,
        VatRate.company_id == company_id,
    )
    result = await session.execute(stmt)
    rate = result.scalar_one_or_none()
    if rate is None:
        raise LookupError("VAT rate not found or does not belong to this company.")
    return rate


async def _load_expense(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> Expense:
    """Load an expense scoped to the company (red-line 2).

    Raises ``LookupError`` (→ HTTP 404) if the expense does not exist or
    belongs to a different company.
    """
    stmt = select(Expense).where(
        Expense.id == expense_id,
        Expense.company_id == company_id,
    )
    if for_update:
        # Registration and generic writes serialize on the acquisition itself.
        # Refresh any identity-map copy after waiting for a concurrent writer.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    result = await session.execute(stmt)
    exp = result.scalar_one_or_none()
    if exp is None:
        raise LookupError("Expense not found.")
    return exp


async def _registered_battery_expense(
    session: AsyncSession, expense: Expense, company_id: uuid.UUID
) -> bool:
    """Check the normalized asset association before a generic Expense write."""
    await set_rls_company(session, company_id)
    return (
        await session.scalar(
            select(BatteryAsset.id).where(BatteryAsset.acquisition_expense_id == expense.id)
        )
        is not None
    )


def _expense_to_read(
    exp: Expense, attachment_count: int = 0, linked_fixed_asset_id: uuid.UUID | None = None
) -> ExpenseRead:
    """Convert an ORM Expense to ExpenseRead schema."""
    return ExpenseRead(
        id=exp.id,
        kind=ExpenseKind(exp.kind),
        expense_date=exp.expense_date,
        category_id=exp.category_id,
        category_name=exp.category_name,
        supplier_name=exp.supplier_name,
        vat_treatment_id=exp.vat_treatment_id,
        vat_treatment_code=exp.vat_treatment_code,
        vat_treatment_label=exp.vat_treatment_label,
        vat_treatment_effect=exp.vat_treatment_effect,
        vat_rate_id=exp.vat_rate_id,
        vat_rate_percent=Decimal(str(exp.vat_rate_percent)),
        vat_rate_label=exp.vat_rate_label,
        net_amount=Decimal(str(exp.net_amount)),
        vat_amount=Decimal(str(exp.vat_amount)),
        gross_amount=Decimal(str(exp.gross_amount)),
        deductible=exp.deductible,
        currency=exp.currency,
        exchange_rate=Decimal(str(exp.exchange_rate)),
        base_net_amount=Decimal(str(exp.base_net_amount)),
        base_vat_amount=Decimal(str(exp.base_vat_amount)),
        base_gross_amount=Decimal(str(exp.base_gross_amount)),
        reference=exp.reference,
        note=exp.note,
        paid_by=PaidBy(exp.paid_by),
        business_percentage=Decimal(str(exp.business_percentage)),
        depreciation_years=int(exp.depreciation_years),
        include_in_pl=exp.include_in_pl,
        pl_cost_basis=PlCostBasis(exp.pl_cost_basis),
        is_draft=exp.is_draft,
        recurring_expense_id=getattr(exp, "recurring_expense_id", None),
        linked_fixed_asset_id=linked_fixed_asset_id,
        attachment_count=attachment_count,
        created_at=exp.created_at,
        updated_at=exp.updated_at,
    )


async def _apply_body(
    session: AsyncSession,
    exp: Expense,
    body: ExpenseBaseInput,
    company_id: uuid.UUID,
    *,
    preserve_treatment_snapshot: bool = False,
    preserve_rate_snapshot: bool = False,
) -> None:
    """Apply ExpenseInput fields to an Expense ORM object.

    Resolves all FK lookups, snapshots, amounts, and deductible default.
    Mutates ``exp`` in-place.  Does NOT flush or commit.
    """
    # -- Load company for base_currency (D10) ---------------------------------
    company = await _load_company(session, company_id)

    # -- Validate + snapshot category (D12) -----------------------------------
    category = await _load_category(session, body.category_id, company_id)

    # -- Validate + snapshot VAT treatment (D7, PURCHASE guard) ---------------
    treatment = (
        None
        if preserve_treatment_snapshot
        else await _load_vat_treatment(session, body.vat_treatment_id, company_id)
    )

    # -- Validate + snapshot VAT rate (D7) ------------------------------------
    if preserve_rate_snapshot:
        rate = None
    else:
        rate = await _load_vat_rate(session, body.vat_rate_id, company_id)

    # -- Compute amounts (D11: quantize_to_minor_unit) -------------------------
    net_q, vat_q, gross_q = compute_expense_amounts(body.net_amount, body.vat_amount)

    # -- Resolve deductible default (D9) ----------------------------------------
    effective_deductible = resolve_deductible(body.deductible, category.default_deductible)

    # -- Apply all fields to ORM object ----------------------------------------
    exp.company_id = company_id
    exp.expense_date = body.expense_date

    exp.category_id = category.id
    exp.category_name = category.name

    exp.supplier_name = body.supplier_name

    if treatment is not None:
        exp.vat_treatment_id = treatment.id
        exp.vat_treatment_code = str(treatment.code)
        exp.vat_treatment_label = str(treatment.label)
        exp.vat_treatment_effect = str(treatment.effect)

    if rate is not None:
        exp.vat_rate_id = rate.id
        exp.vat_rate_percent = rate.percent
        exp.vat_rate_label = str(rate.label)

    exp.net_amount = net_q
    exp.vat_amount = vat_q
    exp.gross_amount = gross_q
    exp.deductible = effective_deductible

    # D10: single base currency – currency = company.base_currency, exchange_rate = 1
    exp.currency = company.base_currency
    exp.exchange_rate = Decimal("1")
    exp.base_net_amount = net_q
    exp.base_vat_amount = vat_q
    exp.base_gross_amount = gross_q

    exp.reference = body.reference
    exp.note = body.note

    # -- Bookkeeping fields (M8.5: pure storage, no calculation, D1–D4) -------
    exp.paid_by = body.paid_by.value
    exp.business_percentage = body.business_percentage
    exp.depreciation_years = body.depreciation_years
    if "include_in_pl" in body.model_fields_set or exp.id is None:
        exp.include_in_pl = body.include_in_pl
    if "pl_cost_basis" in body.model_fields_set or exp.id is None:
        exp.pl_cost_basis = body.pl_cost_basis.value


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------


async def create_expense(
    session: AsyncSession,
    company_id: uuid.UUID,
    body: ExpenseInput,
    creator_id: uuid.UUID | None,
) -> ExpenseRead:
    """Create a new expense record.

    Guards:
    - D12: category must belong to this company.
    - D7 + PURCHASE guard: treatment must belong to this company and be
      side == PURCHASE (sales-side treatment → 422).
    - D7: rate must belong to this company.
    - D10: currency = company.base_currency, exchange_rate = 1.
    - D11: net/vat quantised to minor unit; gross = net + vat.
    - D9: deductible defaults via category.default_deductible → True.
    """
    if body.client_submission_id is not None:
        return await _create_expense_idempotent(session, company_id, body, creator_id)
    try:
        exp = await create_expense_record(session, company_id, body, creator_id)
        linked_id = None
        if body.fixed_asset is not None:
            from jai.services.fixed_asset import register_fixed_asset_for_new_expense

            asset = await register_fixed_asset_for_new_expense(
                session, exp, company_id, body.fixed_asset, creator_id
            )
            linked_id = asset.id
        await session.commit()
        await session.refresh(exp)
        return _expense_to_read(exp, attachment_count=0, linked_fixed_asset_id=linked_id)
    except BaseException:
        await session.rollback()
        raise


def _submission_hash(body: ExpenseInput) -> str:
    def canonical(value: object) -> object:
        if isinstance(value, Decimal):
            if value.is_zero():
                return "0"
            return str(value.normalize())
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        if isinstance(value, list):
            return [canonical(item) for item in value]
        return value

    payload = canonical(body.model_dump(mode="python", exclude={"client_submission_id"}))
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


async def _replay_expense_submission(
    session: AsyncSession,
    company_id: uuid.UUID,
    submission_id: uuid.UUID,
    payload_hash: str,
) -> ExpenseRead | None:
    from jai.models.fixed_asset import FixedAsset

    submission = await session.scalar(
        select(ExpenseSubmission).where(
            ExpenseSubmission.company_id == company_id,
            ExpenseSubmission.client_submission_id == submission_id,
        )
    )
    if submission is None:
        return None
    if submission.payload_hash != payload_hash:
        raise ExpenseConflict("Client submission ID was already used with different data.")
    expense = await _load_expense(session, submission.expense_id, company_id)
    asset_id = await session.scalar(
        select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == expense.id)
    )
    return _expense_to_read(expense, 0, asset_id)


async def _create_expense_idempotent(
    session: AsyncSession,
    company_id: uuid.UUID,
    body: ExpenseInput,
    creator_id: uuid.UUID | None,
) -> ExpenseRead:
    from jai.models.fixed_asset import FixedAsset

    await begin_write(session, company_id)
    submission_id = body.client_submission_id
    assert submission_id is not None
    payload_hash = _submission_hash(body)
    try:
        replay = await _replay_expense_submission(session, company_id, submission_id, payload_hash)
        if replay is not None:
            await session.rollback()
            return replay
        expense = await create_expense_record(session, company_id, body, creator_id)
        if body.fixed_asset is not None:
            from jai.services.fixed_asset import register_fixed_asset_for_new_expense

            await register_fixed_asset_for_new_expense(
                session, expense, company_id, body.fixed_asset, creator_id
            )
        session.add(
            ExpenseSubmission(
                company_id=company_id,
                client_submission_id=submission_id,
                payload_hash=payload_hash,
                expense_id=expense.id,
            )
        )
        await session.flush()
        # Read the database-quantized values before building the first response.
        # Replays load this persisted row, so both success paths must serialize
        # the same state (not the unrounded in-memory input).
        await session.refresh(expense)
        linked_id = await session.scalar(
            select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == expense.id)
        )
        result = _expense_to_read(expense, 0, linked_id)
        await session.commit()
        return result
    except IntegrityError:
        await session.rollback()
        await set_rls_company(session, company_id)
        replay = await _replay_expense_submission(session, company_id, submission_id, payload_hash)
        if replay is not None:
            await session.rollback()
            return replay
        raise
    except BaseException:
        await session.rollback()
        raise


async def create_expense_record(
    session: AsyncSession,
    company_id: uuid.UUID,
    body: ExpenseBaseInput,
    creator_id: uuid.UUID | None,
) -> Expense:
    """Build and flush a confirmed PURCHASE Expense without committing.

    Callers that coordinate the Expense with other rows can use this primitive
    to keep the entire operation inside their transaction.
    """
    await begin_write(session, company_id)
    exp = Expense()
    exp.kind = ExpenseKind.PURCHASE
    exp.is_draft = False
    exp.creator_id = creator_id
    await _apply_body(session, exp, body, company_id)
    fixed_asset = getattr(body, "fixed_asset", None)
    if fixed_asset is None:
        await guard_years(
            session, body.expense_date.year, *expense_pl_years(exp),
            new_history_year=body.expense_date.year,
        )
    else:
        closed = await closed_years(session)
        require_open(closed, {year for year in closed if year >= body.expense_date.year})
    session.add(exp)
    await session.flush()
    return exp


async def _count_attachments(
    session: AsyncSession,
    expense_id: uuid.UUID,
) -> int:
    """Return the number of attachments for a given expense."""
    stmt = select(func.count(ExpenseAttachment.id)).where(
        ExpenseAttachment.expense_id == expense_id
    )
    result = await session.execute(stmt)
    return result.scalar_one()


async def get_expense(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
) -> ExpenseRead:
    """Fetch a single expense by id scoped to company.

    Raises ``LookupError`` (→ HTTP 404) if not found or cross-company.
    """
    await set_rls_company(session, company_id)
    exp = await _load_expense(session, expense_id, company_id)
    count = await _count_attachments(session, expense_id)
    from jai.models.fixed_asset import FixedAsset

    asset_id = await session.scalar(
        select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == expense_id)
    )
    return _expense_to_read(exp, count, asset_id)


async def update_expense(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
    body: ExpenseUpdateInput,
) -> ExpenseRead:
    """Edit an expense.  Same guards as create_expense.

    PUT semantics include confirmation: any PUT call sets ``is_draft = False``.
    Drafts produced by recurring-expense generation are confirmed by the first
    PUT (step-1 contract).  Already-confirmed expenses remain ``is_draft=False``.
    ``ExpenseInput`` never carries ``is_draft`` (red-line 1; it is derived here).
    """
    await begin_write(session, company_id)
    exp = await _load_expense(session, expense_id, company_id, for_update=True)
    battery_registered = await _registered_battery_expense(session, exp, company_id)
    from jai.models.fixed_asset import FixedAsset

    fixed_asset_registered = (
        await session.scalar(
            select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == expense_id)
        )
        is not None
    )
    if fixed_asset_registered and (
        body.expense_date != exp.expense_date
        or body.net_amount != Decimal(str(exp.net_amount))
        or body.vat_amount != Decimal(str(exp.vat_amount))
        or body.vat_treatment_id != exp.vat_treatment_id
        or body.vat_rate_id != exp.vat_rate_id
        or (body.deductible is not None and body.deductible != exp.deductible)
        or body.business_percentage != Decimal(str(exp.business_percentage))
        or body.depreciation_years != exp.depreciation_years
        or (
            "include_in_pl" in body.model_fields_set
            and body.include_in_pl != exp.include_in_pl
        )
        or (
            "pl_cost_basis" in body.model_fields_set
            and body.pl_cost_basis.value != exp.pl_cost_basis
        )
    ):
        raise ExpenseConflict("Fixed asset acquisition financial fields are protected.")
    frozen_fields: dict[str, object] = {}
    if battery_registered:
        if (
            body.expense_date != exp.expense_date
            or body.net_amount != Decimal(str(exp.net_amount))
            or body.vat_amount != Decimal(str(exp.vat_amount))
            or body.vat_treatment_id != exp.vat_treatment_id
            or body.vat_rate_id != exp.vat_rate_id
            or (body.deductible is not None and body.deductible != exp.deductible)
        ):
            raise ExpenseConflict("Registered battery acquisition financial fields are protected.")
        frozen_names = (
            "expense_date",
            "vat_treatment_id",
            "vat_treatment_code",
            "vat_treatment_label",
            "vat_treatment_effect",
            "vat_rate_id",
            "vat_rate_percent",
            "vat_rate_label",
            "net_amount",
            "vat_amount",
            "gross_amount",
            "deductible",
            "currency",
            "exchange_rate",
            "base_net_amount",
            "base_vat_amount",
            "base_gross_amount",
        )
        frozen_fields = {name: getattr(exp, name) for name in frozen_names}
    if ExpenseKind(exp.kind) == ExpenseKind.MILEAGE:
        # Generated mileage projections are changed only through the trip endpoint,
        # which recomputes all money and snapshot fields atomically.
        from jai.services.mileage import MileageExpenseUpdateError

        raise MileageExpenseUpdateError(
            "Mileage expenses can only be updated through the mileage expense endpoint."
        )
    before = _expense_book_facts(exp, fixed_asset_registered=fixed_asset_registered)
    original_date = exp.expense_date
    closed = await closed_years(session)
    preserve_saved_facts = bool(before.keys() & closed.keys())
    reference_affected: set[int] = set()
    if before and not fixed_asset_registered and body.reference != exp.reference:
        reference_years = closed.keys() & set(expense_pl_years(exp))
        if reference_years:
            from jai.services.reporting.income_tax import expense_reference_affected_years

            reference_affected = await expense_reference_affected_years(
                session, company_id, exp.id, exp.reference, body.reference, reference_years,
            )
    if preserve_saved_facts and not fixed_asset_registered:
        if body.category_id == exp.category_id:
            frozen_fields["category_name"] = exp.category_name
            if body.deductible is None:
                frozen_fields["deductible"] = exp.deductible
        if body.expense_date == original_date:
            frozen_fields.update(currency=exp.currency, exchange_rate=exp.exchange_rate)
    fixed_asset_frozen: dict[str, object] = {}
    if fixed_asset_registered:
        fixed_names = (
            "expense_date",
            "vat_treatment_id",
            "vat_treatment_code",
            "vat_treatment_label",
            "vat_treatment_effect",
            "vat_rate_id",
            "vat_rate_percent",
            "vat_rate_label",
            "net_amount",
            "vat_amount",
            "gross_amount",
            "deductible",
            "currency",
            "exchange_rate",
            "base_net_amount",
            "base_vat_amount",
            "base_gross_amount",
            "business_percentage",
            "depreciation_years",
            "include_in_pl",
            "pl_cost_basis",
        )
        fixed_asset_frozen = {name: getattr(exp, name) for name in fixed_names}
    if preserve_saved_facts and fixed_asset_registered and body.category_id == exp.category_id:
        fixed_asset_frozen["category_name"] = exp.category_name
    try:
        await _apply_body(
            session, exp, body, company_id,
            preserve_treatment_snapshot=(
                battery_registered or fixed_asset_registered
                or (preserve_saved_facts and body.vat_treatment_id == exp.vat_treatment_id)
            ),
            preserve_rate_snapshot=(
                battery_registered or fixed_asset_registered
                or (preserve_saved_facts and body.vat_rate_id == exp.vat_rate_id)
            ),
        )
        # PUT also confirms a recurring draft.
        exp.is_draft = False
        for name, value in frozen_fields.items():
            setattr(exp, name, value)
        if battery_registered:
            exp.include_in_pl = False
        for name, value in fixed_asset_frozen.items():
            setattr(exp, name, value)
        after = _expense_book_facts(exp, fixed_asset_registered=fixed_asset_registered)
        with session.no_autoflush:
            await guard_years(
                session,
                *(year for year in before.keys() | after.keys()
                  if before.get(year) != after.get(year)),
                *reference_affected,
                new_history_year=(
                    exp.expense_date.year
                    if not before or exp.expense_date < original_date else None
                ),
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await session.refresh(exp)
    count = await _count_attachments(session, expense_id)
    await set_rls_company(session, company_id)
    linked_asset_id = await session.scalar(
        select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == expense_id)
    )
    return _expense_to_read(exp, count, linked_asset_id)


async def delete_expense(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
    storage: Storage | None = None,
) -> None:
    """Delete an expense.

    Collect attachment keys while the acquisition row is locked, remove the DB
    ownership through ORM/DB cascades, and commit before best-effort file cleanup.
    A protected or rolled-back delete must retain the original bytes.
    """
    # Expense DELETE is also the supported root-delete path for Mileage. Take
    # the same company protocol before discovering the kind, so its DB cascade
    # cannot race a rate-recalculation transaction.
    await _lock_mileage_company(session, company_id)
    exp = await _load_expense(session, expense_id, company_id, for_update=True)
    if not exp.is_draft:
        await guard_years(session, exp.expense_date.year, *expense_pl_years(exp))
    if await _registered_battery_expense(session, exp, company_id):
        raise ExpenseConflict("Registered battery acquisition cannot be deleted.")
    from jai.models.fixed_asset import FixedAsset

    fixed_asset_registered = (
        await session.scalar(
            select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == expense_id)
        )
        is not None
    )
    if fixed_asset_registered:
        raise ExpenseConflict("Fixed asset acquisition cannot be deleted.")

    # Snapshot unarchived keys before the DB cascade removes live metadata.
    keys: list[str] = []
    if storage is not None:
        att_stmt = select(ExpenseAttachment.storage_key).where(
            ExpenseAttachment.expense_id == expense_id,
            ExpenseAttachment.company_id == company_id,
        )
        att_result = await session.execute(att_stmt)
        keys = await unarchived_attachment_keys(session, list(att_result.scalars()))

    await session.delete(exp)
    await session.commit()

    if storage is not None:
        for key in keys:
            try:
                storage.delete(key)
            except Exception:
                logger.exception(
                    "delete_expense: failed to delete disk file for key %r "
                    "(expense_id=%s); DB delete already committed",
                    key,
                    expense_id,
                )


async def list_expenses(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    q: str | None = None,
    category_id: uuid.UUID | None = None,
    vat_treatment_id: uuid.UUID | None = None,
    deductible: bool | None = None,
    is_draft: bool | None = None,
    kind: ExpenseKind | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    limit: int = 50,
    offset: int = 0,
    sort_by: str = "expense_date",
) -> ExpenseListResponse:
    """Return a paginated expenses list for the company.

    Mirrors the filter/pagination/sort contract of ``services.payment.list_payments``.

    Filters
    -------
    q
        ilike search against ``supplier_name``, ``reference``, and ``category_name``.
    category_id
        Exact match on ``expense.category_id``.
    vat_treatment_id
        Exact match on ``expense.vat_treatment_id``.
    deductible
        Exact match on ``expense.deductible``.
    is_draft
        Exact match on ``expense.is_draft``.
    date_from / date_to
        Inclusive range on ``expense_date``.

    Sort
    ----
    sort_by in {"expense_date", "created_at"}; default "expense_date".
    Primary sort DESC (newest first).

    All results are scoped to company_id (red-line 2).
    """
    base = select(Expense).where(Expense.company_id == company_id)

    # -- Filters ---------------------------------------------------------------
    if q:
        like = f"%{q}%"
        base = base.where(
            or_(
                Expense.supplier_name.ilike(like),
                Expense.reference.ilike(like),
                Expense.category_name.ilike(like),
            )
        )
    if category_id is not None:
        base = base.where(Expense.category_id == category_id)
    if vat_treatment_id is not None:
        base = base.where(Expense.vat_treatment_id == vat_treatment_id)
    if deductible is not None:
        base = base.where(Expense.deductible == deductible)
    if is_draft is not None:
        base = base.where(Expense.is_draft == is_draft)
    if kind is not None:
        base = base.where(Expense.kind == kind)
    if date_from is not None:
        base = base.where(Expense.expense_date >= date_from)
    if date_to is not None:
        base = base.where(Expense.expense_date <= date_to)

    # -- Count (total, unaffected by pagination) --------------------------------
    count_stmt = select(func.count()).select_from(base.subquery())
    count_result = await session.execute(count_stmt)
    total = count_result.scalar_one()

    # -- Sort ------------------------------------------------------------------
    sort_primary: object
    sort_secondary: object
    if sort_by == "created_at":
        sort_primary = Expense.created_at.desc()
        sort_secondary = Expense.expense_date.desc()
    else:
        # Default: expense_date (newest first); stable secondary: created_at
        sort_primary = Expense.expense_date.desc()
        sort_secondary = Expense.created_at.desc()

    data_stmt = base.order_by(sort_primary, sort_secondary).limit(limit).offset(offset)
    data_result = await session.execute(data_stmt)
    expenses = list(data_result.scalars().all())

    # -- Fetch attachment counts for all returned expense IDs ------------------
    expense_ids = [exp.id for exp in expenses]
    attachment_counts: dict[uuid.UUID, int] = {}
    if expense_ids:
        count_att_stmt = (
            select(ExpenseAttachment.expense_id, func.count(ExpenseAttachment.id))
            .where(ExpenseAttachment.expense_id.in_(expense_ids))
            .group_by(ExpenseAttachment.expense_id)
        )
        count_att_result = await session.execute(count_att_stmt)
        attachment_counts = {row[0]: row[1] for row in count_att_result.all()}

    items: list[ExpenseListItem] = [
        ExpenseListItem(
            id=exp.id,
            kind=ExpenseKind(exp.kind),
            expense_date=exp.expense_date,
            category_name=exp.category_name,
            supplier_name=exp.supplier_name,
            net_amount=Decimal(str(exp.net_amount)),
            vat_amount=Decimal(str(exp.vat_amount)),
            gross_amount=Decimal(str(exp.gross_amount)),
            deductible=exp.deductible,
            is_draft=exp.is_draft,
            attachment_count=attachment_counts.get(exp.id, 0),
            paid_by=PaidBy(exp.paid_by),
            business_percentage=Decimal(str(exp.business_percentage)),
            depreciation_years=int(exp.depreciation_years),
            include_in_pl=exp.include_in_pl,
            pl_cost_basis=PlCostBasis(exp.pl_cost_basis),
        )
        for exp in expenses
    ]

    return ExpenseListResponse(items=items, total=total)


async def calculate_expense_preview(
    session: AsyncSession,
    company_id: uuid.UUID,
    request: ExpenseCalculateRequest,
) -> ExpenseCalculateResult:
    """Return a VAT preview (net, vat, gross) without persisting anything.

    Loads the VAT rate from the DB (company-scoped), then delegates to the
    pure function ``compute_expense_vat_from_rate``.

    Parameters
    ----------
    session:
        Async SQLAlchemy session.
    company_id:
        The caller's company id (red-line 2: rate must belong to this company).
    request:
        ``ExpenseCalculateRequest`` carrying ``net_amount`` and ``vat_rate_id``.

    Returns
    -------
    ExpenseCalculateResult
        Quantised (net, vat, gross) plus the rate percent for display.

    Raises
    ------
    LookupError
        If ``vat_rate_id`` does not exist or belongs to a different company
        (caller maps this to HTTP 404).
    """
    rate = await _load_vat_rate(session, request.vat_rate_id, company_id)
    percent = Decimal(str(rate.percent))
    net_q, vat_q, gross_q = compute_expense_vat_from_rate(request.net_amount, percent)
    return ExpenseCalculateResult(
        net_amount=net_q,
        vat_amount=vat_q,
        gross_amount=gross_q,
        vat_rate_percent=percent,
    )


async def calculate_expense_cost_preview(
    session: AsyncSession,
    company_id: uuid.UUID,
    request: ExpenseCostPreviewRequest,
) -> ExpenseCostPreviewResult:
    """Return the annual P/L cost implied by raw values, without persistence."""
    treatment = await _load_vat_treatment(session, request.vat_treatment_id, company_id)
    category = (
        await _load_category(session, request.category_id, company_id)
        if request.category_id is not None
        else None
    )
    deductible = resolve_deductible(
        request.deductible, category.default_deductible if category is not None else None
    )
    # This is a proposed write: normalize exactly where _apply_body does.
    # Stored-history previews below deliberately do not add this rounding boundary.
    net, vat, gross = compute_expense_amounts(request.net_amount, request.vat_amount)
    basis = compute_pl_cost_basis(
        net,
        vat,
        VatTreatmentEffect(treatment.effect),
        deductible,
        request.pl_cost_basis,
        str(treatment.code),
        gross,
    )
    annual = compute_annual_pl_cost(
        basis,
        # The proposed write also passes through NUMERIC(6,3) storage. Mirror
        # that positive-value rounding here without touching stored history.
        request.business_percentage.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
        request.depreciation_years,
        request.include_in_pl,
    )
    return ExpenseCostPreviewResult(
        cost_basis_amount=basis,
        annual_cost=annual,
        included_in_pl=request.include_in_pl,
    )


def compute_stored_cost_preview(snapshot: Expense | RecurringExpense) -> ExpenseCostPreviewResult:
    """Use persisted amounts/tax semantics, just as P/L and template generation do."""
    if isinstance(snapshot, Expense):
        net = Decimal(str(snapshot.base_net_amount))
        vat = Decimal(str(snapshot.base_vat_amount))
        gross = Decimal(str(snapshot.base_gross_amount))
    else:
        net = Decimal(str(snapshot.net_amount))
        vat = Decimal(str(snapshot.vat_amount))
        gross = Decimal(str(snapshot.gross_amount))
    if isinstance(snapshot, Expense) and ExpenseKind(snapshot.kind) == ExpenseKind.MILEAGE:
        basis = net
    else:
        basis = compute_pl_cost_basis(
            net,
            vat,
            VatTreatmentEffect(snapshot.vat_treatment_effect),
            snapshot.deductible,
            PlCostBasis(snapshot.pl_cost_basis),
            snapshot.vat_treatment_code,
            gross,
        )
    return ExpenseCostPreviewResult(
        cost_basis_amount=basis,
        annual_cost=compute_annual_pl_cost(
            basis,
            Decimal(str(snapshot.business_percentage)),
            snapshot.depreciation_years,
            snapshot.include_in_pl,
        ),
        included_in_pl=snapshot.include_in_pl,
    )


async def get_expense_cost_preview(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
) -> ExpenseCostPreviewResult:
    """Read saved cost inputs and any linked asset's effective current-year cost."""
    await set_rls_company(session, company_id)
    expense = await _load_expense(session, expense_id, company_id)
    result = compute_stored_cost_preview(expense)
    from jai.models.fixed_asset import FixedAsset

    linked_asset = await session.scalar(
        select(FixedAsset).where(FixedAsset.acquisition_expense_id == expense.id)
    )
    if linked_asset is not None:
        if linked_asset.in_service_date is not None:
            from jai.models.fixed_asset import FixedAssetAnnualUse
            from jai.services.fixed_asset_preview import (
                apply_yearly_business_use,
                build_monthly_fixed_asset_schedule,
            )

            effective = build_monthly_fixed_asset_schedule(
                linked_asset.acquisition_cost,
                linked_asset.residual_value,
                linked_asset.useful_life_years,
                linked_asset.in_service_date,
                Decimal("100"),
            )
            annuals = list((await session.scalars(select(FixedAssetAnnualUse).where(
                FixedAssetAnnualUse.asset_id == linked_asset.id
            ))).all())
            apply_yearly_business_use(
                effective,
                Decimal(str(linked_asset.business_percentage)),
                annuals,
                linked_asset.use_type,
            )
            as_of = date.today()
            result.effective_annual_cost = sum(
                (
                    row.business_amount
                    for row in effective
                    if row.period_end.year == as_of.year and row.period_end <= as_of
                ),
                Decimal("0"),
            )
        else:
            result.effective_annual_cost = Decimal("0")
        result.linked_fixed_asset_id = linked_asset.id
    return result


# ---------------------------------------------------------------------------
# Attachment service functions (step 2)
# ---------------------------------------------------------------------------


async def _load_attachment(
    session: AsyncSession,
    attachment_id: uuid.UUID,
    company_id: uuid.UUID,
) -> ExpenseAttachment:
    """Load an attachment scoped to the company.

    Raises ``LookupError`` (→ HTTP 404) if the attachment does not exist or
    belongs to a different company.
    """
    stmt = select(ExpenseAttachment).where(
        ExpenseAttachment.id == attachment_id,
        ExpenseAttachment.company_id == company_id,
    )
    result = await session.execute(stmt)
    att = result.scalar_one_or_none()
    if att is None:
        raise LookupError("Attachment not found.")
    return att


def _attachment_to_read(att: ExpenseAttachment) -> ExpenseAttachmentRead:
    """Convert ORM ExpenseAttachment to the read schema.

    ``storage_key`` is intentionally excluded from the schema (red-line 7 / D2).
    """
    if att.expense_id is None:
        raise ValueError("Pending inbox attachments are not Expense attachments.")
    return ExpenseAttachmentRead(
        id=att.id,
        expense_id=att.expense_id,
        filename=att.filename,
        mime_type=att.mime_type,
        byte_size=att.byte_size,
        created_at=att.created_at,
    )


async def add_attachment(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
    content: bytes,
    mime_type: str,
    filename: str | None,
    creator_id: uuid.UUID | None,
    storage: Storage,
    max_receipt_bytes: int,
) -> ExpenseAttachmentRead:
    """Validate + save a receipt file and persist its metadata.

    Guards (red-line 7 / M8 D2):
    - MIME type must be in the receipt whitelist.
    - File size must not exceed ``max_receipt_bytes``.
    - Magic bytes must match the declared MIME type.
    - The storage key is constructed from UUIDs + whitelisted extension;
      the client-supplied ``filename`` is stored for display only.

    Raises
    ------
    LookupError
        If ``expense_id`` does not exist or belongs to a different company.
    ReceiptValidationError
        If the file fails MIME / size / magic-byte validation.
    """
    # Order an evidence append with close and expense deletion.
    await begin_write(session, company_id)
    expense = await _load_expense(session, expense_id, company_id)

    # Strip MIME type parameters (e.g. "image/png; charset=binary" → "image/png")
    clean_mime = mime_type.split(";")[0].strip().lower()

    # Validate content (raises ReceiptValidationError on failure)
    validate_receipt(content, clean_mime, max_receipt_bytes)

    # Build a controlled storage key from UUIDs + whitelisted extension (red-line 7)
    attachment_id = uuid.uuid4()
    ext = MIME_TO_EXT[clean_mime]
    relative_key = f"{company_id}/{expense_id}/{attachment_id}.{ext}"
    storage_key = f"receipts/{relative_key}"
    try:
        storage_key = storage.save("receipts", relative_key, content, clean_mime)
        att = ExpenseAttachment(
            id=attachment_id, company_id=company_id, expense_id=expense_id,
            storage_key=storage_key, filename=filename, mime_type=clean_mime,
            byte_size=len(content), creator_id=creator_id, created_at=current_time(),
        )
        session.add(att)
        if not expense.is_draft:
            await append_expense_attachment(session, att)
        result = _attachment_to_read(att)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        try:
            storage.delete(storage_key)
        except Exception:
            logger.exception("Failed to clean up uncommitted attachment %s", attachment_id)
        raise


async def list_attachments(
    session: AsyncSession,
    expense_id: uuid.UUID,
    company_id: uuid.UUID,
) -> ExpenseAttachmentListResponse:
    """Return all attachments for an expense (company-scoped).

    Raises
    ------
    LookupError
        If ``expense_id`` does not exist or belongs to a different company.
    """
    # Guard: expense must belong to this company
    _ = await _load_expense(session, expense_id, company_id)

    stmt = (
        select(ExpenseAttachment)
        .where(
            ExpenseAttachment.expense_id == expense_id,
            ExpenseAttachment.company_id == company_id,
        )
        .order_by(ExpenseAttachment.created_at.asc())
    )
    result = await session.execute(stmt)
    attachments = list(result.scalars().all())
    return ExpenseAttachmentListResponse(items=[_attachment_to_read(a) for a in attachments])


async def get_attachment_content(
    session: AsyncSession,
    attachment_id: uuid.UUID,
    company_id: uuid.UUID,
    storage: Storage,
) -> tuple[bytes, str]:
    """Return (content_bytes, mime_type) for an attachment.

    The caller is expected to stream the bytes with ``Content-Disposition: inline``
    and ``Content-Type`` set to the returned MIME type.

    Raises
    ------
    LookupError
        If the attachment does not exist or belongs to a different company.
    FileNotFoundError
        If the disk file is missing (storage inconsistency).
    """
    await set_rls_company(session, company_id)
    att = await _load_attachment(session, attachment_id, company_id)
    content = storage.open(att.storage_key)
    return content, att.mime_type


async def delete_attachment(
    session: AsyncSession,
    attachment_id: uuid.UUID,
    company_id: uuid.UUID,
    storage: Storage,
) -> None:
    """Protect closed expense evidence and commit before cleaning up its file."""
    await begin_write(session, company_id)
    att = await _load_attachment(session, attachment_id, company_id)
    if att.expense_id is None:
        raise LookupError("Pending inbox attachments can only be removed through the inbox.")
    exp = await _load_expense(session, att.expense_id, company_id, for_update=True)
    from jai.models.fixed_asset import FixedAsset

    registered = await session.scalar(
        select(FixedAsset.id).where(FixedAsset.acquisition_expense_id == exp.id)
    )
    if not exp.is_draft:
        affected = {exp.expense_date.year}
        affected.update(await session.scalars(
            select(BatteryAnnualUse.year)
            .join(BatteryAsset, (BatteryAsset.company_id == BatteryAnnualUse.company_id)
                  & (BatteryAsset.id == BatteryAnnualUse.asset_id))
            .where(
                BatteryAsset.acquisition_expense_id == exp.id,
                BatteryAnnualUse.confirmed.is_(True),
                BatteryAnnualUse.calculation_base.is_not(None),
                BatteryAnnualUse.calculation_vat.is_not(None),
                BatteryAnnualUse.asset_version_used == BatteryAsset.version,
            ),
        ))
        if registered is None:
            affected.update(expense_pl_years(exp))
        else:
            # The register's acquisition and carryforward can be evidence in a
            # later close even when the acquisition year itself has no close.
            close = BookCloseVersionRecord
            affected.update(await session.scalars(
                select(BookYear.year)
                .join(close, (close.company_id == BookYear.company_id)
                      & (close.book_year_id == BookYear.id)
                      & (close.version == BookYear.active_close_version))
                .where(close.payload["at_close_evidence"]["fixed_assets"].contains([
                    {"acquisition_expense_id": str(exp.id)},
                ])),
            ))
        await guard_years(session, *affected)
    if registered is not None:
        raise ExpenseConflict("Fixed asset acquisition receipts must be retained.")
    keys = await unarchived_attachment_keys(session, [att.storage_key])

    await session.delete(att)
    await session.commit()

    for key in keys:
        try:
            storage.delete(key)
        except Exception:
            logger.exception(
                "delete_attachment: failed to delete disk file for key %r "
                "(attachment_id=%s); DB delete already committed",
                key,
                attachment_id,
            )
