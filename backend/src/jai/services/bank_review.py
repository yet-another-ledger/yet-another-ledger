"""Project posted movements and current decisions into the Ledger worklist."""

from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank import BankEntryRead
from jai.schemas.bank_links import BankBusinessLinkRevisionRead
from jai.schemas.bank_owner import BankClassificationRevisionRead
from jai.schemas.bank_review import (
    BankReviewCounts,
    BankReviewDetail,
    BankReviewDirection,
    BankReviewEvidenceMatch,
    BankReviewLinkStatus,
    BankReviewList,
    BankReviewReason,
    BankReviewRow,
    BankReviewSearch,
    BankReviewView,
)
from jai.services.bank import read_sources
from jai.services.bank_evidence_text import display_text
from jai.services.bank_posting_chain import annual_booking_scope, booking_spans
from jai.services.bank_posting_history import entry_read, read_accounts
from jai.services.bank_review_evidence import (
    OriginalCamt,
    evidence_fields,
    evidence_reasons,
    review_observation,
    search_key,
)
from jai.services.reporting.book_close_bank import read_entry_revisions
from jai.services.storage import Storage

ZERO = Decimal("0.00")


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
                for reason in (
                    "bank_cutoff_unresolved", "booking_date_unknown",
                    "bank_evidence_batch", "bank_evidence_conflict",
                )
            )
        case "high_confidence" | "deferred":
            return False


async def read_worklist(
    session: AsyncSession,
    company_id: UUID,
    filters: BankReviewSearch,
    storage: Storage,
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
    term = search_key(filters.text) if filters.text else None
    originals = OriginalCamt(storage)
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
            camt = [await originals.resolve(candidate) for candidate in evidence.observations]
            fields = [
                evidence_fields(candidate, raw)
                for candidate, raw in zip(evidence.observations, camt, strict=True)
            ]
            matches = []
            if term:
                for candidate, source_fields in zip(evidence.observations, fields, strict=True):
                    matched = [field for field in source_fields if term in search_key(field.value)]
                    if matched:
                        matches.append(BankReviewEvidenceMatch(
                            import_id=candidate.observation.import_id,
                            candidate_id=candidate.observation.candidate_id,
                            fields=matched,
                        ))
                if not matches:
                    continue

            row = _review_row(
                entry, decision, link, evidence_reasons(evidence.observations, camt, fields),
                matches, annual=annual is not None, definite=definite,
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


def _review_row(
    entry: BankEntryRead,
    decision: BankClassificationRevisionRead | None,
    link: BankBusinessLinkRevisionRead | None,
    reasons: list[BankReviewReason],
    matches: list[BankReviewEvidenceMatch],
    *,
    annual: bool = False,
    definite: bool = True,
) -> BankReviewRow:
    classification = decision.classification if decision else "UNCLASSIFIED"
    link_status: BankReviewLinkStatus = (
        "linked" if link and link.action == "CONFIRM" else "unlinked"
    )
    severity: Literal["blocker", "notice"] | None = None
    if entry.booking_date is None:
        reasons.append("booking_date_unknown")
    if entry.amount != ZERO:
        if not definite:
            reasons.append("bank_cutoff_unresolved")
            severity = "blocker"
        if classification == "UNCLASSIFIED":
            reasons.append("classification_unresolved")
            if annual:
                severity = "blocker"
        if (
            classification in {"BUSINESS_PAYMENT", "PLATFORM_SETTLEMENT"}
            and link_status == "unlinked"
        ):
            reasons.append("optional_business_link_missing")
            if annual and severity is None:
                severity = "notice"

    return BankReviewRow(
        **entry.model_dump(exclude={"description"}),
        description=display_text(entry.description),
        direction=_direction(entry.amount),
        classification=classification,
        classification_version=decision.version if decision else 0,
        link_status=link_status,
        link_version=link.version if link else 0,
        reasons=reasons,
        close_severity=severity,
        evidence_matches=matches,
    )


async def read_detail(
    session: AsyncSession, company_id: UUID, entry_id: UUID, storage: Storage,
) -> BankReviewDetail | None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    posted = await session.get(BankPostedEntry, entry_id)
    if posted is None:
        return None
    accounts = await read_accounts(session, {posted.source_id})
    entry = accounts[posted.source_id].entries[entry_id]
    decisions, links = await read_entry_revisions(session, {entry_id})
    originals = OriginalCamt(storage)
    camt = [await originals.resolve(candidate) for candidate in entry.observations]
    fields = [
        evidence_fields(candidate, raw)
        for candidate, raw in zip(entry.observations, camt, strict=True)
    ]
    row = _review_row(
        entry_read(posted.source_id, entry_id, entry),
        decisions.get(entry_id), links.get(entry_id),
        evidence_reasons(entry.observations, camt, fields), [],
    )
    return BankReviewDetail(
        **row.model_dump(),
        observations=[
            review_observation(candidate, raw, values)
            for candidate, raw, values in zip(entry.observations, camt, fields, strict=True)
        ],
    )
