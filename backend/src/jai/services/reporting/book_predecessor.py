"""Accounting evidence that establishes the preceding calendar book."""

from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.expression import Exists

from jai.models._enums import InvoiceStatus, VatTreatmentEffect
from jai.models.bank_owner import BankOwnerMovementRevision
from jai.models.bank_posting import BankPostedStatement
from jai.models.book_year import BookSupplementDecisionRecord, BookYear
from jai.models.expense import Expense
from jai.models.external_sales import ExternalSale
from jai.models.fixed_asset import FixedAsset
from jai.models.income_tax import IncomeTaxAllocationRevisionRecord, IncomeTaxSupplementRecord
from jai.models.invoice import Invoice
from jai.schemas.income_tax import BookYearIdentity
from jai.services.reporting.book_balance_sources import BookCell, NativeAmount
from jai.services.reporting.pl import fixed_asset_recognition_cutoff


def allocation_revision_exists(year: int) -> Exists:
    return select(IncomeTaxAllocationRevisionRecord.version).where(
        IncomeTaxAllocationRevisionRecord.tax_year == year,
    ).exists()


async def has_prior_bookkeeping(
    session: AsyncSession,
    previous: BookYearIdentity,
    customers: dict[BookCell, NativeAmount],
) -> bool:
    """Find activity or established book history without creating another book year."""
    end = date(previous.year, 12, 31)
    for (_, position), native in customers.items():
        if position != "opening":
            continue
        if native.has_known_nonzero_balance:
            return True
        if any(
            proof.kind != "history_unavailable"
            and proof.effective_on is not None
            and proof.effective_on <= end
            for proof in native.evidence
        ):
            return True
    # Issuance remains a dated fact even if its base currency prevents a balance.
    issued_invoice = select(Invoice.id).where(
        Invoice.company_id == previous.company_id,  # The legacy invoice table predates RLS.
        Invoice.status.in_((InvoiceStatus.SENT, InvoiceStatus.COMPLETED)),
        Invoice.invoice_date <= end,
    )
    posted_sale = select(ExternalSale.id).where(
        ExternalSale.status == "POSTED",
        ExternalSale.document_date <= end,
    )
    posted_statement = select(BankPostedStatement.statement_id).where(
        BankPostedStatement.coverage_start <= end,
    )
    movement = BankOwnerMovementRevision
    later_movement = aliased(movement)
    superseding_movement = select(later_movement.version).where(
        later_movement.company_id == movement.company_id,
        later_movement.movement_id == movement.movement_id,
        later_movement.version > movement.version,
    )
    owner_movement = select(movement.movement_id).where(
        movement.movement_date <= end,
        movement.is_void.is_(False),
        ~superseding_movement.exists(),
    )
    # Conversion retains the register's dated acquisition. A closing-day asset
    # awaiting use can establish a first opening, unless acquisition VAT is due.
    recognized_through = fixed_asset_recognition_cutoff(end)
    registered_purchase = select(FixedAsset.id).where(
        FixedAsset.acquisition_date <= recognized_through,
        or_(FixedAsset.acquisition_date < end, FixedAsset.in_service_date <= recognized_through),
    )
    prior_purchase = select(Expense.id).where(
        Expense.company_id == previous.company_id,  # The legacy expense table predates RLS.
        Expense.is_draft.is_(False),
        Expense.expense_date <= end,
        or_(
            ~Expense.id.in_(select(FixedAsset.acquisition_expense_id)),
            Expense.deductible.is_(True) & (Expense.base_vat_amount != 0),
            (Expense.vat_treatment_effect == VatTreatmentEffect.ZERO_REVERSE)
            & (Expense.vat_rate_percent != 0)
            & (Expense.base_net_amount != 0),
        ),
    )
    # A sourced decision establishes earlier books even when the cell total is unknown.
    # A newer removal or applicability decision supersedes it in the same cell.
    decision = BookSupplementDecisionRecord
    later = aliased(decision)
    superseding_decision = select(later.version).where(
        later.company_id == decision.company_id,
        later.book_year_id == decision.book_year_id,
        later.position == decision.position,
        later.row_id == decision.row_id,
        later.version > decision.version,
    )
    earlier_book_decision = (
        select(decision.version)
        .join(
            BookYear,
            (decision.company_id == BookYear.company_id) & (decision.book_year_id == BookYear.id),
        )
        .where(
            BookYear.year < previous.year,
            decision.kind == "amount",
            decision.amount.is_not(None),
            decision.source_reference.is_not(None),
            ~superseding_decision.exists(),
        )
    )
    # The allocation workflow stores book P&L supplements separately from source splits.
    # The edition identifies each historical chain, independently of today's filing edition.
    supplement = IncomeTaxSupplementRecord
    later_supplement = aliased(supplement)
    superseding_supplement = select(later_supplement.version).where(
        later_supplement.company_id == supplement.company_id,
        later_supplement.tax_year == supplement.tax_year,
        later_supplement.country_code == supplement.country_code,
        later_supplement.edition_version == supplement.edition_version,
        later_supplement.row_id == supplement.row_id,
        later_supplement.version > supplement.version,
    )
    earlier_book_profit = select(supplement.version).where(
        supplement.tax_year < previous.year,
        supplement.kind == "amount",
        supplement.amount.is_not(None),
        supplement.source_reference.is_not(None),
        ~superseding_supplement.exists(),
    )
    return bool(await session.scalar(select(or_(
        issued_invoice.exists(),
        posted_sale.exists(),
        posted_statement.exists(),
        owner_movement.exists(),
        registered_purchase.exists(),
        prior_purchase.exists(),
        allocation_revision_exists(previous.year),
        earlier_book_decision.exists(),
        earlier_book_profit.exists(),
    ))))
