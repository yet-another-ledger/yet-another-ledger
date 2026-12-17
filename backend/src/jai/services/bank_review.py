"""Project posted movements and current decisions into the Ledger worklist."""

from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank_review import (
    BankReviewCounts,
    BankReviewDirection,
    BankReviewLinkStatus,
    BankReviewList,
    BankReviewReason,
    BankReviewRow,
    BankReviewSearch,
    BankReviewView,
)
from jai.services.bank import read_sources
from jai.services.bank_posting_chain import annual_booking_scope, booking_spans
from jai.services.bank_posting_history import entry_read, read_accounts
from jai.services.bank_posting_match import ExistingEntry
from jai.services.reporting.book_close_bank import read_entry_revisions

ZERO = Decimal("0.00")


def _search_values(entry: ExistingEntry) -> Iterator[str]:
    for evidence in entry.observations:
        original = evidence.original
        for observation in (evidence.observation, original):
            if observation is not None:
                for value in (observation.description, observation.reference):
                    if value:
                        yield value.casefold()


def _direction(amount: Decimal) -> BankReviewDirection:
    if amount > ZERO:
        return "inflow"
    if amount < ZERO:
        return "outflow"
    return "zero"


def _in_view(row: BankReviewRow, view: BankReviewView, annual: bool) -> bool:
    match view:
        case "all":
            return True
        case "unclassified":
            if annual:
                return "classification_unresolved" in row.reasons
            return row.classification == "UNCLASSIFIED"
        case "classified":
            return row.classification != "UNCLASSIFIED"
        case "needs_review":
            return any(
                reason in row.reasons
                for reason in ("bank_cutoff_unresolved", "booking_date_unknown")
            )
        case "high_confidence" | "deferred":
            return False


async def read_worklist(
    session: AsyncSession,
    company_id: UUID,
    filters: BankReviewSearch,
) -> BankReviewList:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    sources = await read_sources(session, filters.source_id)
    accounts = await read_accounts(session, {source.id for source in sources})
    decisions, links = await read_entry_revisions(
        session,
        {entry_id for account in accounts.values() for entry_id in account.entries},
    )
    annual = None
    if filters.year is not None:
        annual = date(filters.year, 1, 1).toordinal(), date(filters.year + 1, 1, 1).toordinal()
    term = filters.text.casefold() if filters.text else None
    has_range = filters.booking_from is not None or filters.booking_to is not None
    rows = []
    unknown_excluded = 0

    for source_id, account in accounts.items():
        days = booking_spans(account.periods) if annual is not None else {}
        for entry_id, evidence in account.entries.items():
            definite = True
            if annual is not None:
                possible, definite = annual_booking_scope(evidence.periods, days[entry_id], annual)
                if not possible:
                    continue

            decision = decisions.get(entry_id)
            link = links.get(entry_id)
            classification = decision.classification if decision else "UNCLASSIFIED"
            link_status: BankReviewLinkStatus = (
                "linked" if link and link.action == "CONFIRM" else "unlinked"
            )
            if filters.classification and classification != filters.classification:
                continue
            if filters.link_status and link_status != filters.link_status:
                continue

            entry = entry_read(source_id, entry_id, evidence)
            direction = _direction(entry.amount)
            amount = abs(entry.amount)
            if filters.direction and direction != filters.direction:
                continue
            if filters.amount_min is not None and amount < filters.amount_min:
                continue
            if filters.amount_max is not None and amount > filters.amount_max:
                continue
            if term and not any(term in value for value in _search_values(evidence)):
                continue

            reasons: list[BankReviewReason] = []
            severity: Literal["blocker", "notice"] | None = None
            if entry.booking_date is None:
                reasons.append("booking_date_unknown")
            if entry.amount != ZERO:
                if not definite:
                    reasons.append("bank_cutoff_unresolved")
                    severity = "blocker"
                if classification == "UNCLASSIFIED":
                    reasons.append("classification_unresolved")
                    if annual is not None:
                        severity = "blocker"
                if (
                    classification in {"BUSINESS_PAYMENT", "PLATFORM_SETTLEMENT"}
                    and link_status == "unlinked"
                ):
                    reasons.append("optional_business_link_missing")
                    if annual is not None and severity is None:
                        severity = "notice"

            row = BankReviewRow(
                **entry.model_dump(),
                direction=direction,
                classification=classification,
                classification_version=decision.version if decision else 0,
                link_status=link_status,
                link_version=link.version if link else 0,
                reasons=reasons,
                close_severity=severity,
            )
            if has_range:
                if entry.booking_date is None:
                    unknown_excluded += _in_view(row, filters.view, annual is not None)
                    continue
                if (
                    filters.booking_from is not None and entry.booking_date < filters.booking_from
                ) or (filters.booking_to is not None and entry.booking_date > filters.booking_to):
                    continue
            rows.append(row)

    annual_view = annual is not None
    counts = BankReviewCounts(
        all=len(rows),
        unclassified=sum(_in_view(row, "unclassified", annual_view) for row in rows),
        high_confidence=0,
        needs_review=sum(_in_view(row, "needs_review", annual_view) for row in rows),
        deferred=0,
        classified=sum(_in_view(row, "classified", annual_view) for row in rows),
    )
    matching = [row for row in rows if _in_view(row, filters.view, annual_view)]
    matching.sort(
        key=lambda row: (-(row.booking_date.toordinal() if row.booking_date else 0), row.id)
    )
    page = min(filters.page, max(1, (len(matching) + filters.page_size - 1) // filters.page_size))
    start = (page - 1) * filters.page_size
    ledger_count = (await session.scalar(select(func.count()).select_from(BankPostedEntry))) or 0
    return BankReviewList(
        items=matching[start : start + filters.page_size],
        counts=counts,
        total=len(matching),
        signed_total=sum((row.amount for row in matching), ZERO),
        ledger_count=ledger_count,
        unknown_booking_dates_excluded=unknown_excluded,
        page=page,
        page_size=filters.page_size,
    )
