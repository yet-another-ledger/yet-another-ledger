"""Bank evidence and material issues for the year-end readiness evaluator."""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.bank_links import BankBusinessLinkRevision
from jai.schemas.bank import BankSourceRead
from jai.schemas.bank_import import BankImportPreviewRead, BankStatementGroupRead
from jai.schemas.bank_links import BankBusinessLinkRead, BankBusinessLinkRevisionRead
from jai.schemas.bank_owner import BankClassification, BankClassificationRevisionRead
from jai.schemas.book_year import (
    BookBankCoverageStatus,
    BookCloseBankCoverage,
    BookCloseBankEntryEvidence,
    BookCloseIssue,
    BookCloseIssueCode,
    BookCloseResolution,
    BookCloseSource,
    BookCoverageBoundary,
    BookCoveragePeriod,
)
from jai.schemas.income_tax import BookAmount, BookBalanceSheet
from jai.services.bank_import import read_pending_reviews
from jai.services.bank_owner_history import (
    _current_classification,
    classification_observation,
    classification_revision_read,
)
from jai.services.bank_posting_chain import (
    DaySpan,
    Period,
    account_closed_on_issue,
    balance_at,
    booking_spans,
    overlap,
    shared_boundary_balances,
)
from jai.services.bank_posting_evidence import (
    identities,
    observation,
    reported_account_iban,
    reviewed_bookings_reconcile,
)
from jai.services.bank_posting_history import entry_read
from jai.services.bank_posting_match import AccountEvidence, ExistingEntry
from jai.services.reporting.book_balance_sources import ZERO, BookBankFacts


@dataclass(slots=True)
class BookBankReview:
    coverage: list[BookCloseBankCoverage]
    entries: list[BookCloseBankEntryEvidence]
    issues: list[BookCloseIssue]


def _allocated_balance(cell: BookAmount, source_id: UUID) -> Decimal | None:
    supplement = cell.supplement
    if (
        supplement is None or supplement.kind != "amount"
        or supplement.mode != "documented_balance" or cell.supplement_status == "needs_review"
        or any(item.source_id == source_id for item in cell.bank_discrepancies)
    ):
        return None
    return next(
        (allocation.amount for allocation in supplement.bank_allocations
         if allocation.source_id == source_id), None,
    )


def _boundary(
    cell: BookAmount, source_id: UUID, on: date,
) -> BookCoverageBoundary:
    proofs = [proof for proof in cell.evidence if proof.bank_source_id == source_id]
    account = next(
        (account for account in cell.bank_accounts if account.source_id == source_id), None,
    )
    if any(proof.kind == "prior_close" for proof in cell.evidence):
        proofs = [proof for proof in cell.evidence if proof.kind == "prior_close"] + proofs
    status: BookBankCoverageStatus
    signed: Decimal | None = None
    raw = account.native_amount if account is not None else None
    documented = _allocated_balance(cell, source_id)
    if any(item.source_id == source_id for item in cell.bank_discrepancies):
        status, signed = "unresolved", raw
    elif raw == ZERO and any(
        proof.kind == "bank_account_closed" and proof.amount == ZERO
        and proof.effective_on is not None and proof.effective_on < on
        for proof in proofs
    ):
        status, signed = "closed", raw
    elif account is not None and account.status == "verified":
        status, signed = "verified", raw
    elif documented is not None:
        status, signed = "documented", documented
    elif any(proof.kind == "bank_account_not_yet_open" for proof in proofs):
        status, signed = "not_yet_open", ZERO
    else:
        status = "unresolved"
    resolved = signed if status != "unresolved" else None
    return BookCoverageBoundary(
        status=status, signed_balance=signed,
        asset_amount=max(resolved, ZERO) if resolved is not None else None,
        overdraft_amount=max(-resolved, ZERO) if resolved is not None else None,
        evidence=proofs,
    )


def _coverage_periods(
    account: AccountEvidence,
    start: date,
    end: date,
) -> list[BookCoveragePeriod]:
    if start > end:
        return []
    verified = sorted(
        (
            BookCoveragePeriod(
                start=max(period.coverage_start, start), end=min(period.coverage_end, end),
                status="verified", statement_id=period.statement_id, import_id=period.import_id,
                review_version=period.review_version,
            )
            for period in account.periods
            if period.coverage_start <= end and period.coverage_end >= start
        ),
        key=lambda period: (
            period.start, period.end, str(period.import_id), str(period.statement_id),
        ),
    )
    timeline = []
    cursor = start
    for period in verified:
        if cursor < period.start:
            timeline.append(BookCoveragePeriod(
                start=cursor, end=period.start - timedelta(days=1),
                status="unresolved",
            ))
        timeline.append(period)
        cursor = max(cursor, period.end + timedelta(days=1))
    if cursor <= end:
        timeline.append(BookCoveragePeriod(
            start=cursor, end=end, status="unresolved",
        ))
    return timeline


def _coverage(
    bank: BookBankFacts, sheet: BookBalanceSheet,
) -> tuple[list[BookCloseBankCoverage], dict[UUID, Decimal]]:
    row = next(row for row in sheet.rows if row.id == "bank")
    assert row.opening is not None and row.closing is not None
    results = []
    carry_differences = {}
    native = bank.boundaries["bank", "opening"]
    for source in bank.sources:
        open_proof = _boundary(row.opening, source.id, sheet.opening_on)
        close_proof = _boundary(row.closing, source.id, sheet.closing_on)
        opening = source.opening
        account = bank.accounts[source.id]
        actual_opening = opening.account_opened_on if opening is not None else None
        if actual_opening and any(
            group.coverage_start < actual_opening for group in account.periods
        ):
            actual_opening = None
        current_proofs = [proof for proof in native.evidence if proof.bank_source_id == source.id]
        current_balance = next(
            (proof.amount for proof in current_proofs
             if proof.kind in {"bank_account", "bank_account_closed"}), None,
        )
        current_closure = next(
            (proof for proof in current_proofs
             if proof.kind == "bank_account_closed" and proof.amount == ZERO), None,
        )
        inherited_source = (
            any(proof.bank_source_id == source.id for proof in open_proof.evidence)
            or any(item.source_id == source.id for item in row.opening.bank_accounts)
        )
        if (
            sheet.opening_basis.kind == "prior_close" and open_proof.status == "unresolved"
            and not inherited_source and actual_opening is not None
        ):
            # A new source can explain its own zero without changing the prior close.
            if actual_opening == sheet.opening_on and current_balance == ZERO:
                open_proof = BookCoverageBoundary(
                    status="verified", signed_balance=ZERO, asset_amount=ZERO,
                    overdraft_amount=ZERO, evidence=current_proofs,
                )
            elif actual_opening > sheet.opening_on and any(
                proof.kind == "bank_account_not_yet_open" for proof in current_proofs
            ):
                open_proof = BookCoverageBoundary(
                    status="not_yet_open", signed_balance=ZERO, asset_amount=ZERO,
                    overdraft_amount=ZERO, evidence=current_proofs,
                )
        if sheet.opening_basis.kind == "prior_close" and open_proof.signed_balance is not None:
            if current_balance is not None and current_balance != open_proof.signed_balance:
                carry_differences[source.id] = current_balance - open_proof.signed_balance
                open_proof = BookCoverageBoundary(
                    status="unresolved", signed_balance=current_balance, asset_amount=None,
                    overdraft_amount=None, evidence=[*open_proof.evidence, *current_proofs],
                )
        if (
            sheet.opening_basis.kind == "prior_close" and current_closure is not None
            and open_proof.status != "closed"
            and (open_proof.signed_balance == ZERO or not inherited_source)
        ):
            open_proof = BookCoverageBoundary(
                status="closed", signed_balance=ZERO, asset_amount=ZERO, overdraft_amount=ZERO,
                evidence=[*open_proof.evidence, current_closure]
                if current_closure not in open_proof.evidence else open_proof.evidence,
            )
        start = max(sheet.opening_on, actual_opening or sheet.opening_on)
        # A dated balance supplement can establish the cutoff amount. Only
        # accepted statement periods establish coverage of the account activity.
        closure = opening.account_closure if opening is not None else None
        if closure is not None and closure.closed_on > sheet.closing_on:
            closure = None
        end = closure.closed_on if closure is not None else sheet.closing_on
        periods = _coverage_periods(account, start, end)
        if end < sheet.closing_on:
            periods.append(BookCoveragePeriod(
                start=max(start, end + timedelta(days=1)), end=sheet.closing_on, status="closed",
            ))
        results.append(BookCloseBankCoverage(
            source_id=source.id, label=source.label, iban=source.iban,
            opening_revision=opening.version if opening else None,
            account_closure=closure,
            opening=open_proof, closing=close_proof, periods=periods,
        ))
    return results, carry_differences

def _bank_source_issue(
    year: int,
    code: BookCloseIssueCode,
    coverage: BookCloseBankCoverage,
    *,
    position: Literal["opening", "closing"] | None = None,
    amount: Decimal | None = None,
    period: BookCoveragePeriod | None = None,
) -> BookCloseIssue:
    return BookCloseIssue(
        code=code, severity="blocker", year=year, amount=amount,
        source=BookCloseSource(
            kind="bank_source", id=str(coverage.source_id), reference=coverage.label,
            row_id="bank", position=position, bank_source_id=coverage.source_id,
        ),
        resolution=BookCloseResolution(
            kind="book_amount" if position is not None else "bank_source",
            year=year, row_id="bank", resource_id=coverage.source_id,
            position=position, bank_source_id=coverage.source_id,
        ),
        period_start=period.start if period else None, period_end=period.end if period else None,
    )


def _coverage_issues(
    sheet: BookBalanceSheet,
    coverage: list[BookCloseBankCoverage],
    carry_differences: dict[UUID, Decimal],
) -> Iterator[BookCloseIssue]:
    year = sheet.book_year.year
    row = next(row for row in sheet.rows if row.id == "bank")
    for item in coverage:
        boundaries: tuple[
            tuple[Literal["opening", "closing"], BookCoverageBoundary, BookAmount | None], ...
        ] = (("opening", item.opening, row.opening), ("closing", item.closing, row.closing))
        for position, boundary, cell in boundaries:
            assert cell is not None
            discrepancies = [
                record for record in cell.bank_discrepancies if record.source_id == item.source_id
            ]
            if discrepancies:
                for discrepancy in discrepancies:
                    yield _bank_source_issue(
                        year, "bank_allocation_discrepancy", item,
                        position=position, amount=discrepancy.difference,
                    )
            elif position == "opening" and item.source_id in carry_differences:
                yield _bank_source_issue(
                    year, "bank_allocation_discrepancy", item, position=position,
                    amount=carry_differences[item.source_id],
                )
            elif boundary.status == "unresolved":
                yield _bank_source_issue(year, "bank_boundary_missing", item, position=position)
        for period in item.periods:
            if period.status == "unresolved":
                yield _bank_source_issue(year, "bank_coverage_gap", item, period=period)


async def _entry_revisions(
    session: AsyncSession, entry_ids: set[UUID],
) -> tuple[dict[UUID, BankClassificationRevisionRead], dict[UUID, BankBusinessLinkRevisionRead]]:
    if not entry_ids:
        return {}, {}
    current = _current_classification(entry_ids)
    classifications = {
        record.entry_id: classification_revision_read(record)
        for record in await session.scalars(select(current))
    }
    link = BankBusinessLinkRevision
    links = {
        record.entry_id: BankBusinessLinkRevisionRead(
            version=record.version, action=cast(Literal["CONFIRM", "REMOVE"], record.action),
            reason=record.reason, actor_id=record.actor_id, changed_at=record.changed_at,
            link=BankBusinessLinkRead.model_validate(record.link),
        )
        for record in await session.scalars(
            select(link).where(link.entry_id.in_(entry_ids))
            .distinct(link.company_id, link.entry_id)
            .order_by(link.company_id, link.entry_id, link.version.desc())
        )
    }
    return classifications, links


def _entry_is_in_scope(entry: ExistingEntry, year_span: DaySpan) -> bool:
    return any(overlap(period, year_span) is not None for period in entry.periods)


def _entry_issue(
    year: int, code: BookCloseIssueCode, severity: Literal["blocker", "notice"],
    entry: BookCloseBankEntryEvidence, reference: str | None,
) -> BookCloseIssue:
    import_id = entry.observations[0].reviewed.import_id if entry.observations else None
    return BookCloseIssue(
        code=code, severity=severity, year=year, amount=entry.amount,
        source=BookCloseSource(
            kind="bank_entry", id=str(entry.entry_id), reference=reference,
            bank_source_id=entry.source_id, bank_import_id=import_id,
        ),
        resolution=BookCloseResolution(
            kind="bank_entry", year=year, resource_id=entry.entry_id,
            bank_source_id=entry.source_id,
        ),
    )


async def _read_entries(
    session: AsyncSession,
    bank: BookBankFacts,
    year: int,
    annual_owner_entry_ids: set[UUID],
) -> tuple[list[BookCloseBankEntryEvidence], list[BookCloseIssue]]:
    year_span = date(year, 1, 1).toordinal(), date(year + 1, 1, 1).toordinal()
    ids = annual_owner_entry_ids | {
        entry_id for account in bank.accounts.values()
        for entry_id, entry in account.entries.items()
        if _entry_is_in_scope(entry, year_span)
    }
    classifications, links = await _entry_revisions(session, ids)
    entries, issues = [], []
    for source_id, account in bank.accounts.items():
        days = booking_spans(account.periods)
        for entry_id, observations in sorted(account.entries.items()):
            if entry_id not in ids:
                continue
            options = days[entry_id]
            actual = entry_read(source_id, entry_id, observations)
            # If a bank only reports a dated annual period, its entries need no
            # individual booking dates to establish their calendar year.
            can_be_in_year = (
                any(overlap(span, year_span) for span in options)
                or not options and _entry_is_in_scope(observations, year_span)
            )
            if not can_be_in_year and entry_id not in annual_owner_entry_ids:
                continue
            in_year = bool(options) and all(
                year_span[0] <= start and stop <= year_span[1] for start, stop in options
            )
            decision = classifications.get(entry_id)
            link = links.get(entry_id)
            classification: BankClassification = "UNCLASSIFIED"
            if decision is not None:
                classification = decision.classification
            proof = BookCloseBankEntryEvidence(
                entry_id=entry_id, source_id=source_id, amount=actual.amount,
                booking_on=actual.booking_date, accounting_year=year if in_year else None,
                classification=classification, classification_version=decision.version
                if decision else None, link_version=link.version if link else None,
                observations=[
                    classification_observation(observation)
                    for observation in observations.observations
                ],
                classification_revision=decision, link_revision=link,
            )
            entries.append(proof)
            if actual.amount == ZERO or not can_be_in_year:
                continue
            if not in_year:
                issues.append(_entry_issue(
                    year, "bank_cutoff_unresolved", "blocker", proof, actual.description,
                ))
            if classification == "UNCLASSIFIED":
                issues.append(_entry_issue(
                    year, "classification_unresolved", "blocker", proof, actual.description,
                ))
            elif classification in {"BUSINESS_PAYMENT", "PLATFORM_SETTLEMENT"} and (
                link is None or link.action != "CONFIRM"
            ):
                issues.append(_entry_issue(
                    year, "optional_business_link_missing", "notice", proof, actual.description,
                ))
    return entries, issues


def _group_source(
    group: BankStatementGroupRead,
    sources: dict[UUID, BankSourceRead],
) -> UUID | None:
    reported = reported_account_iban(group)
    if reported is not None:
        return next((source.id for source in sources.values() if source.iban == reported), None)
    return group.source_id if group.source_id in sources else None


def _group_booking_span(group: BankStatementGroupRead, annual_span: DaySpan) -> DaySpan | None:
    days = [
        candidate.booking_date.toordinal()
        for candidate in group.candidates if candidate.booking_date is not None
        and annual_span[0] <= candidate.booking_date.toordinal() < annual_span[1]
    ]
    return (min(days), max(days) + 1) if days else None


def _group_span(group: BankStatementGroupRead, annual_span: DaySpan) -> DaySpan | None:
    if group.coverage_start is not None and group.coverage_end is not None:
        span = group.coverage_start.toordinal(), group.coverage_end.toordinal() + 1
        overlapping = overlap(span, annual_span)
        if overlapping is not None:
            return overlapping
        # A statement ending just before or starting just after the year can
        # corroborate or contradict its boundary without covering a day in it.
        if span[1] == annual_span[0]:
            return span[1], span[1]
        if span[0] == annual_span[1]:
            return span[0], span[0]
        return None
    return _group_booking_span(group, annual_span)


def _identity_conflict_span(
    group: BankStatementGroupRead,
    source_id: UUID,
    account: AccountEvidence,
    days: dict[UUID, list[DaySpan]],
    annual_span: DaySpan,
) -> DaySpan | None:
    affected: list[DaySpan] = []
    reported_period = None
    if group.coverage_start is not None and group.coverage_end is not None:
        reported_period = group.coverage_start.toordinal(), group.coverage_end.toordinal() + 1
    for candidate in group.candidates:
        entry_ids = {
            account.by_identity[key] for key in identities(candidate) if key in account.by_identity
        }
        for entry_id in entry_ids:
            posted = entry_read(source_id, entry_id, account.entries[entry_id])
            if not any(
                incoming is not None and accepted is not None and incoming != accepted
                for incoming, accepted in (
                    (candidate.amount, posted.amount),
                    (candidate.booking_date, posted.booking_date),
                    (candidate.value_date, posted.value_date),
                    (candidate.transaction_date, posted.transaction_date),
                )
            ):
                continue
            accepted_days = days[entry_id]
            proposed_days = []
            if candidate.booking_date is not None:
                day = candidate.booking_date.toordinal()
                proposed_days = [(day, day + 1)]
            elif reported_period is not None and not any(
                overlap(known, reported_period) for known in accepted_days
            ):
                # With no proposed day, only coverage excluding the accepted
                # booking adds a separate possible period for the correction.
                proposed_days = [reported_period]
            affected.extend(
                common for booking in (*accepted_days, *proposed_days)
                if (common := overlap(booking, annual_span)) is not None
            )
    if not affected:
        return None
    return min(start for start, _ in affected), max(stop for _, stop in affected)


def _bank_conflict_span(
    pending: BankImportPreviewRead,
    group: BankStatementGroupRead,
    source: BankSourceRead,
    account: AccountEvidence,
    coverage: BookCloseBankCoverage,
    span: DaySpan | None,
    annual_span: DaySpan,
) -> DaySpan | None:
    days = booking_spans(account.periods)
    identity_conflict = _identity_conflict_span(group, source.id, account, days, annual_span)
    if identity_conflict is not None:
        return identity_conflict
    opening = source.opening
    closure = opening.account_closure if opening is not None else None
    if closure is not None and not (pending.pdf is not None and pending.pdf.summary_only):
        booking_dates = [row.booking_date for row in group.candidates]
        if account_closed_on_issue(closure, group.coverage_end, booking_dates) is not None:
            closed_start = closure.closed_on.toordinal() + 1
            if span is not None and closed_start < span[1]:
                return max(closed_start, span[0]), span[1]
            in_year = [
                day.toordinal() for day in booking_dates
                if day is not None and day > closure.closed_on
                and annual_span[0] <= day.toordinal() < annual_span[1]
            ]
            if in_year:
                return min(in_year), max(in_year) + 1
    if span is None:
        return None
    actual_opening = opening.account_opened_on if opening is not None else None
    if (
        span == (annual_span[1], annual_span[1]) and coverage.closing.status == "not_yet_open"
        and actual_opening is not None and actual_opening.toordinal() >= annual_span[1]
    ):
        # A next-year statement shares only a date with this closing boundary.
        # Only an explicit booking in this year would dispute the account's absence.
        return _group_booking_span(group, annual_span)
    if (
        group.coverage_start is not None and actual_opening is not None
        and group.coverage_start < actual_opening
    ):
        return span
    for boundary, amount, closing in (
        (group.coverage_start, group.opening_balance, False),
        (group.coverage_end, group.closing_balance, True),
    ):
        if boundary is None or amount is None:
            continue
        ordinal = boundary.toordinal() + int(closing)
        if not span[0] <= ordinal <= span[1]:
            continue
        established = {
            value for period in account.periods
            if (value := balance_at(period, ordinal, days)) is not None
        }
        if opening is not None and ordinal == opening.opening_date.toordinal():
            established.add(opening.balance)
        for day, book in zip(annual_span, (coverage.opening, coverage.closing), strict=True):
            if ordinal == day and book.status != "unresolved" and book.signed_balance is not None:
                established.add(book.signed_balance)
        if established and any(amount != accepted for accepted in established):
            return span
    if _contradicts_accepted_period(pending, group, source.id, account, days, span):
        return span
    return None


def _bookings_in_span(
    period: Period, days: dict[UUID, list[DaySpan]], span: DaySpan,
) -> Counter[tuple[int, Decimal]] | None:
    bookings: Counter[tuple[int, Decimal]] = Counter()
    for entry_id, row in period.rows.items():
        if row.amount == ZERO:
            continue
        options = days[entry_id]
        if not options:
            return None
        if not any(overlap(option, span) for option in options):
            continue
        first, stop = options[0][0], options[-1][1]
        if stop - first != 1 or row.amount is None:
            return None
        bookings[first, row.amount] += 1
    return bookings


def _contradicts_accepted_period(
    pending: BankImportPreviewRead,
    group: BankStatementGroupRead,
    source_id: UUID,
    account: AccountEvidence,
    accepted_days: dict[UUID, list[DaySpan]],
    span: DaySpan,
) -> bool:
    if (
        group.coverage_start is None or group.coverage_end is None
        or group.opening_balance is None or group.closing_balance is None
        or not account.periods or any(row.amount is None for row in group.candidates)
    ):
        return False
    movement = sum((row.amount for row in group.candidates if row.amount is not None), ZERO)
    if not reviewed_bookings_reconcile(group, pending, movement):
        return False
    incoming = Period(
        statement_id=group.id, source_id=source_id, coverage_start=group.coverage_start,
        coverage_end=group.coverage_end,
        opening=group.opening_balance, closing=group.closing_balance,
        rows={
            row.id: observation(
                pending.id, pending.review_version, group.id, pending.file.filename,
                pending.file.format, row,
            )
            for row in group.candidates
        },
    )
    incoming_days = booking_spans([incoming])
    for accepted in account.periods:
        if any(
            expected is not None and reported is not None and expected != reported
            for expected, reported in shared_boundary_balances(
                incoming, accepted, incoming_days, accepted_days, span,
            )
        ):
            return True
        if (common := overlap(accepted.span, span)) is None:
            continue
        # Compare the census only once both sides establish booking days in the
        # common period. Unknown date or match metadata by itself isn't a conflict.
        expected_bookings = _bookings_in_span(accepted, accepted_days, common)
        reported_bookings = _bookings_in_span(incoming, incoming_days, common)
        if (
            expected_bookings is not None and reported_bookings is not None
            and expected_bookings != reported_bookings
        ):
            return True
    return False


def _needed_for_coverage(
    group: BankStatementGroupRead, span: DaySpan, coverage: BookCloseBankCoverage,
    annual_span: DaySpan,
) -> bool:
    if group.coverage_start is None or group.coverage_end is None:
        return False
    if any(
        period.status == "unresolved"
        and overlap(span, (period.start.toordinal(), period.end.toordinal() + 1))
        for period in coverage.periods
    ):
        return True
    start, stop = group.coverage_start.toordinal(), group.coverage_end.toordinal() + 1
    return (
        coverage.opening.status == "unresolved" and start <= annual_span[0] <= stop
        or coverage.closing.status == "unresolved" and start <= annual_span[1] <= stop
    )


def _pending_issues(
    pending: BankImportPreviewRead,
    year: int,
    bank: BookBankFacts,
    coverage: dict[UUID, BookCloseBankCoverage],
    unresolved: list[BookCloseBankEntryEvidence],
) -> list[BookCloseIssue]:
    year_span = date(year, 1, 1).toordinal(), date(year + 1, 1, 1).toordinal()
    sources = {source.id: source for source in bank.sources}
    code: BookCloseIssueCode = "pending_import"
    affected_source = pending.source_id if not pending.statements else None
    period_start = period_end = None
    cutoff_issues: list[BookCloseIssue] = []
    for group in pending.statements:
        source_id = _group_source(group, sources)
        if source_id is None:
            continue
        source = sources[source_id]
        if len(pending.statements) == 1:
            affected_source = source_id
        # A CAMT group can carry the EUR account code and still report foreign money.
        if group.currency != source.currency or any(
            issue.code == "BANK_CAMT_UNSUPPORTED_CURRENCY" for issue in group.diagnostics
        ):
            continue
        account = bank.accounts[source_id]
        group_span = _group_span(group, year_span)
        conflict_span = _bank_conflict_span(
            pending, group, source, account, coverage[source_id], group_span, year_span,
        )
        if conflict_span is not None:
            code = "import_conflicts_with_books"
            affected_span = conflict_span
        elif group_span is None:
            continue
        elif _needed_for_coverage(group, group_span, coverage[source_id], year_span) or any(
            proof.source_id == source_id and proof.entry_id == account.by_identity.get(identity)
            for candidate in group.candidates if candidate.booking_date is not None
            for identity in identities(candidate) for proof in unresolved
        ):
            code = "import_needed_for_books"
            affected_span = group_span
        else:
            continue
        affected_source = source_id
        period_start = date.fromordinal(affected_span[0])
        period_end = date.fromordinal(max(affected_span[0], affected_span[1] - 1))
        if (
            group.coverage_start is not None and group.coverage_end is not None
            and group.coverage_start.year != group.coverage_end.year
            and group_span is not None and group_span[0] < group_span[1]
        ):
            cutoff_issues.extend(
                BookCloseIssue(
                    code="bank_cutoff_unresolved", severity="blocker", year=year,
                    amount=candidate.amount, period_start=group.coverage_start,
                    period_end=group.coverage_end,
                    source=BookCloseSource(
                        kind="bank_import", id=str(candidate.id), reference=candidate.description,
                        bank_source_id=source_id, bank_import_id=pending.id,
                    ),
                    resolution=BookCloseResolution(
                        kind="bank_import", year=year, resource_id=pending.id,
                        bank_source_id=source_id,
                    ),
                )
                for candidate in group.candidates
                if candidate.booking_date is None and candidate.amount not in {None, ZERO}
            )
        if code == "import_conflicts_with_books":
            break
    return [BookCloseIssue(
        code=code, severity="notice" if code == "pending_import" else "blocker", year=year,
        source=BookCloseSource(
            kind="bank_import", id=str(pending.id), reference=pending.file.filename,
            bank_source_id=affected_source, bank_import_id=pending.id,
        ),
        resolution=BookCloseResolution(
            kind="bank_import", year=year, resource_id=pending.id,
            bank_source_id=affected_source,
        ),
        period_start=period_start, period_end=period_end,
    ), *cutoff_issues]

async def evaluate_bank(
    session: AsyncSession,
    bank: BookBankFacts,
    sheet: BookBalanceSheet,
    annual_owner_entry_ids: set[UUID],
) -> BookBankReview:
    year = sheet.book_year.year
    coverage, carry_differences = _coverage(bank, sheet)
    entries, entry_issues = await _read_entries(session, bank, year, annual_owner_entry_ids)
    unresolved_ids = {
        issue.source.id for issue in entry_issues if issue.code == "bank_cutoff_unresolved"
    }
    unresolved = [entry for entry in entries if str(entry.entry_id) in unresolved_ids]
    by_source = {item.source_id: item for item in coverage}
    pending_issues = [
        issue for item in await read_pending_reviews(session)
        for issue in _pending_issues(item, year, bank, by_source, unresolved)
    ]
    return BookBankReview(
        coverage, entries,
        [*_coverage_issues(sheet, coverage, carry_differences), *entry_issues, *pending_issues],
    )
