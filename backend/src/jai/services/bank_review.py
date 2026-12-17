"""Project posted movements and current decisions into the Ledger worklist."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank_posting import BankPostedEntry
from jai.models.bank_review import BankEntryReviewRevision
from jai.schemas.bank import BankEntryRead, BankOpeningRead
from jai.schemas.bank_import import BankCamtEntryRead
from jai.schemas.bank_links import BankBusinessLinkRevisionRead
from jai.schemas.bank_owner import BankClassificationRevisionRead
from jai.schemas.bank_review import (
    BankReviewCounts,
    BankReviewDetail,
    BankReviewDirection,
    BankReviewEvidenceField,
    BankReviewEvidenceMatch,
    BankReviewLinkStatus,
    BankReviewList,
    BankReviewReason,
    BankReviewRelatedEntry,
    BankReviewRiskGroup,
    BankReviewRow,
    BankReviewSearch,
    BankReviewUserAction,
    BankReviewView,
)
from jai.services import book_guard
from jai.services.bank import read_sources
from jai.services.bank_evidence_text import display_text
from jai.services.bank_owner_history import EntryFacts
from jai.services.bank_posting_chain import annual_booking_scope, booking_spans
from jai.services.bank_posting_history import entry_read, read_accounts
from jai.services.bank_posting_match import AccountEvidence, ExistingEntry
from jai.services.bank_review_evidence import (
    OriginalCamt,
    evidence_fields,
    evidence_reasons,
    review_observation,
    search_key,
)
from jai.services.bank_review_history import latest_reviews, review_history, valid_reversal
from jai.services.bank_review_risks import ReviewRiskIndex, manual_risk_group, manual_risk_index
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
            return row.document_follow_up or any(
                reason in row.reasons for reason in (
                    "bank_cutoff_unresolved", "booking_date_unknown",
                    "bank_evidence_batch", "bank_evidence_conflict",
                )
            ) or (row.classification == "UNCLASSIFIED" and bool(row.risk_groups))
        case "deferred":
            return row.deferred
        case "high_confidence":
            return False


@dataclass
class _RiskScope:
    accounts: dict[UUID, AccountEvidence]
    openings: dict[UUID, BankOpeningRead | None]
    entries: dict[UUID, BankEntryRead]
    camt: dict[UUID, list[BankCamtEntryRead | None]]
    fields: dict[UUID, list[list[BankReviewEvidenceField]]]
    bank_risks: ReviewRiskIndex
    manual_risks: dict[tuple[Decimal, date], list[UUID]]

    def groups(self, entry: BankEntryRead, evidence: ExistingEntry) -> list[BankReviewRiskGroup]:
        groups = self.bank_risks.groups(entry.id)
        manual = manual_risk_group(
            entry, self.openings[entry.source_id], evidence, self.manual_risks,
        )
        if manual is not None:
            groups.append(manual)
        return groups

    def related_entry(self, entry_id: UUID) -> BankReviewRelatedEntry:
        entry = self.entries[entry_id]
        evidence = self.accounts[entry.source_id].entries[entry_id]
        reference = next((
            field for fields in self.fields[entry_id] for field in fields
            if field.kind == "reference"
        ), None)
        first = evidence.observations[0] if evidence.observations else None
        location = first.observation.location if first is not None else None
        return BankReviewRelatedEntry(
            **entry.model_dump(exclude={"description"}),
            description=display_text(entry.description),
            reference=reference.value if reference is not None else None,
            location=reference.location if reference is not None else location,
        )


async def _load_risk_scope(session: AsyncSession, storage: Storage) -> _RiskScope:
    openings = {source.id: source.opening for source in await read_sources(session)}
    accounts = await read_accounts(session, set(openings))
    originals = OriginalCamt(storage)
    entries = {}
    camt = {}
    fields = {}
    for source_id, account in accounts.items():
        for entry_id, evidence in account.entries.items():
            entries[entry_id] = entry_read(source_id, entry_id, evidence)
            camt[entry_id] = [
                await originals.resolve(candidate) for candidate in evidence.observations
            ]
            fields[entry_id] = [
                evidence_fields(candidate, raw)
                for candidate, raw in zip(evidence.observations, camt[entry_id], strict=True)
            ]
    return _RiskScope(
        accounts, openings, entries, camt, fields, ReviewRiskIndex(entries, fields, {
            key for key, observations in camt.items()
            if any(raw is not None and raw.reversal for raw in observations)
        }),
        await manual_risk_index(session),
    )


async def read_worklist(
    session: AsyncSession,
    company_id: UUID,
    filters: BankReviewSearch,
    storage: Storage,
) -> BankReviewList:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    sources = await read_sources(session, filters.source_id)
    scope = await _load_risk_scope(session, storage)
    accounts = {source.id: scope.accounts[source.id] for source in sources}
    decisions, links = await read_entry_revisions(
        session,
        {entry_id for account in accounts.values() for entry_id in account.entries},
    )
    annual = None
    if filters.year is not None:
        annual = date(filters.year, 1, 1).toordinal(), date(filters.year + 1, 1, 1).toordinal()
    term = search_key(filters.text) if filters.text else None
    reviews = await latest_reviews(session)
    has_range = filters.booking_from is not None or filters.booking_to is not None
    rows = []
    unknown_excluded = 0

    for account in accounts.values():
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

            entry = scope.entries[entry_id]
            direction = _direction(entry.amount)
            amount = abs(entry.amount)
            if filters.direction and direction != filters.direction:
                continue
            if filters.amount_min is not None and amount < filters.amount_min:
                continue
            if filters.amount_max is not None and amount > filters.amount_max:
                continue
            camt = scope.camt[entry_id]
            fields = scope.fields[entry_id]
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
                matches, scope.groups(entry, evidence), reviews.get(entry_id),
                annual=annual is not None, definite=definite,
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
        deferred=sum(row.deferred for row in rows),
        classified=sum(_in_view(row, "classified", annual_view) for row in rows),
    )
    matching = [row for row in rows if _in_view(row, filters.view, annual_view)]
    matching.sort(key=_worklist_order)
    page = min(filters.page, max(1, (len(matching) + filters.page_size - 1) // filters.page_size))
    anchor_result_id = None
    anchor = scope.entries.get(filters.anchor_entry_id) if filters.anchor_entry_id else None
    if anchor is not None:
        index = bisect_left(matching, _worklist_order(anchor), key=_worklist_order)
        if index < len(matching):
            anchor_result_id = matching[index].id
            page = index // filters.page_size + 1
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
        anchor_result_id=anchor_result_id,
    )


def _worklist_order(entry: BankEntryRead) -> tuple[int, UUID]:
    return (-(entry.booking_date.toordinal() if entry.booking_date else 0), entry.id)


def _review_row(
    entry: BankEntryRead,
    decision: BankClassificationRevisionRead | None,
    link: BankBusinessLinkRevisionRead | None,
    reasons: list[BankReviewReason],
    matches: list[BankReviewEvidenceMatch],
    risks: list[BankReviewRiskGroup],
    review: BankEntryReviewRevision | None,
    *,
    annual: bool = False,
    definite: bool = True,
) -> BankReviewRow:
    classification = decision.classification if decision else "UNCLASSIFIED"
    link_status: BankReviewLinkStatus = (
        "linked" if link and link.action == "CONFIRM" else "unlinked"
    )
    severity: Literal["blocker", "notice"] | None = None
    reasons.extend(risk.reason for risk in risks)
    if review is not None and review.document_follow_up:
        reasons.append("document_follow_up")
        severity = "notice" if annual else None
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
        risk_groups=risks,
        review_version=review.version if review is not None else 0,
        deferred=review.deferred if review is not None else False,
        document_follow_up=review.document_follow_up if review is not None else False,
    )


async def read_detail(
    session: AsyncSession, company_id: UUID, entry_id: UUID, storage: Storage,
    *, year: int | None = None,
) -> BankReviewDetail | None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    posted = await session.get(BankPostedEntry, entry_id)
    if posted is None:
        return None
    scope = await _load_risk_scope(session, storage)
    evidence = scope.accounts[posted.source_id].entries[entry_id]
    entry = scope.entries[entry_id]
    decisions, links = await read_entry_revisions(session, {entry_id})
    reviews = await latest_reviews(session)
    history = await review_history(session, entry_id)
    camt = scope.camt[entry_id]
    fields = scope.fields[entry_id]
    risks = scope.groups(entry, evidence)
    days = booking_spans(scope.accounts[posted.source_id].periods)[entry_id]
    facts = EntryFacts(entry, scope.openings[posted.source_id], evidence, days)
    closed = book_guard.conflict(await book_guard.closed_years(session), facts.effective_years())
    definite = True
    in_year = False
    if year is not None:
        annual = date(year, 1, 1).toordinal(), date(year + 1, 1, 1).toordinal()
        in_year, definite = annual_booking_scope(evidence.periods, days, annual)
    row = _review_row(
        entry, decisions.get(entry_id), links.get(entry_id),
        evidence_reasons(evidence.observations, camt, fields), [], risks, reviews.get(entry_id),
        annual=in_year, definite=definite or not in_year,
    )
    related = {key for group in risks for key in group.related_entry_ids}
    if history.current is not None:
        related.update(history.current.document_related_entry_ids)
        if history.current.reversal_entry_id is not None:
            related.add(history.current.reversal_entry_id)
    reversal_candidates = [
        key for key in sorted(related) if valid_reversal(entry, scope.entries[key])
    ]
    actions: list[BankReviewUserAction] = []
    if closed is None:
        actions.append("resume" if row.deferred else "defer")
        if reversal_candidates:
            actions.append("record_reversal")
        if row.document_follow_up:
            actions.append("resolve_document")
        elif entry.amount > ZERO:
            actions.append("require_document")
    for revision in history.history:
        related.update(revision.document_related_entry_ids)
        if revision.reversal_entry_id is not None:
            related.add(revision.reversal_entry_id)
    return BankReviewDetail(
        **row.model_dump(),
        review=history,
        review_actions=actions,
        review_closed_year=closed,
        reversal_candidate_ids=reversal_candidates,
        related_entries=[scope.related_entry(key) for key in sorted(related)],
        observations=[
            review_observation(candidate, raw, values)
            for candidate, raw, values in zip(evidence.observations, camt, fields, strict=True)
        ],
    )
