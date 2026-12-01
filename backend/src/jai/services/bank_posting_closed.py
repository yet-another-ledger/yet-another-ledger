"""Determine whether an entire statement affects any recognized closed book fact."""

from dataclasses import dataclass, field
from datetime import date
from uuid import UUID

from jai.schemas.bank import BankSourceRead
from jai.schemas.bank_import import BankPdfPreviewRead, BankStatementGroupRead
from jai.schemas.bank_posting import BankPostingGroup
from jai.schemas.book_year import BookCloseBankCoverage
from jai.services import bank_pdf
from jai.services.bank_posting_chain import DaySpan, Period, balance_at, booking_spans, overlap
from jai.services.bank_posting_history import entry_read
from jai.services.bank_posting_match import AccountEvidence
from jai.services.reporting.book_close_snapshot import ActiveBookClose

_FINANCIAL_ISSUES = {
    "BANK_IDENTITY_CONFLICT", "BALANCE_CHAIN_CONFLICT", "BALANCE_MISMATCH", "UNRESOLVED_DATE",
    "ACCOUNT_CLOSURE_DATE_CONFLICT", "ACCOUNT_OPENING_DATE_CONFLICT",
}


@dataclass
class ClosedPostingReview:
    conflicts: set[int] = field(default_factory=set)
    evidence_by_year: dict[int, set[UUID]] = field(default_factory=dict)
    evidence_only_statements: set[UUID] = field(default_factory=set)


def verify_closed_summary(
    pdf: BankPdfPreviewRead, group: BankStatementGroupRead, source: BankSourceRead,
    close: ActiveBookClose,
) -> tuple[Period | None, bool]:
    """Accept an independently reported total for the same frozen account and year."""
    year = close.identity.year
    raw = bank_pdf.reported_statement(pdf.pages, [])
    start, end = date(year, 1, 1), date(year, 12, 31)
    if (
        group.completeness != "COMPLETE" or group.candidates
        or bank_pdf.reported_iban(raw.account_identifier) != source.iban
        or raw.currency != "EUR" or (raw.coverage_start, raw.coverage_end) != (start, end)
        or raw.opening_balance is None or raw.closing_balance is None
        or (group.opening_balance, group.closing_balance)
        != (raw.opening_balance, raw.closing_balance)
    ):
        return None, False
    coverage = next(
        (fact for fact in close.snapshot.coverage if fact.source_id == source.id), None,
    )
    if coverage is None:
        return None, False
    amounts = [
        entry.amount for entry in close.snapshot.at_close_evidence.bank_entries
        if entry.source_id == source.id and entry.accounting_year == year
    ]
    if (
        (raw.opening_balance, raw.closing_balance)
        != (coverage.opening.signed_balance, coverage.closing.signed_balance)
        or not bank_pdf.summary_totals_reconcile(pdf, amounts)
    ):
        return None, True
    return (
        Period(group.id, source.id, start, end, raw.opening_balance, raw.closing_balance, {}),
        False,
    )


def _verified_through(coverage: BookCloseBankCoverage, span: DaySpan) -> bool:
    cursor, stop = span
    for period in sorted(coverage.periods, key=lambda item: (item.start, item.end)):
        if period.status not in {"verified", "documented"}:
            continue
        if period.start.toordinal() > cursor:
            break
        cursor = max(cursor, period.end.toordinal() + 1)
        if cursor >= stop:
            return True
    return False


def _cutoff_conflicts(
    period: Period, coverage: BookCloseBankCoverage, annual: DaySpan,
    current: dict[UUID, list[DaySpan]],
) -> bool:
    for on, expected in zip(annual, (coverage.opening, coverage.closing), strict=True):
        actual = balance_at(period, on, current)
        if (
            expected.status not in {"not_yet_open", "closed"}
            and expected.signed_balance is not None
            and actual is not None
            and expected.signed_balance != actual
        ):
            return True
    return False


def _clip(days: list[DaySpan], annual: DaySpan) -> list[DaySpan]:
    return [part for span in days if (part := overlap(span, annual)) is not None]


def _same_facts(
    close: ActiveBookClose, period: Period, current: AccountEvidence,
    annual: DaySpan, old_days: dict[UUID, list[DaySpan]], current_days: dict[UUID, list[DaySpan]],
) -> bool:
    anchors = {entry.entry_id: entry for entry in close.snapshot.at_close_evidence.bank_entries}
    for entry_id, days in current_days.items():
        prior = _clip(old_days.get(entry_id, []), annual)
        recognized = _clip(days, annual)
        if prior != recognized:
            return False
        if not recognized or entry_id not in period.rows:
            continue
        anchor = anchors.get(entry_id)
        entry = entry_read(period.source_id, entry_id, current.entries[entry_id])
        if anchor is None or (
            entry.source_id, entry.amount, entry.booking_date
        ) != (anchor.source_id, anchor.amount, anchor.booking_on):
            return False
    return True


def check_closed_posting(
    closes: dict[int, ActiveBookClose],
    groups: list[BankPostingGroup],
    periods: dict[UUID, Period],
    booking_years: dict[UUID, set[int]],
    old: dict[UUID, AccountEvidence],
    current: dict[UUID, AccountEvidence],
) -> ClosedPostingReview:
    verdict = ClosedPostingReview()
    if not closes:
        return verdict
    old_days = {key: booking_spans(account.periods) for key, account in old.items()}
    current_days = {key: booking_spans(account.periods) for key, account in current.items()}
    for group in groups:
        source_id = group.source_id
        start, end = group.coverage_start, group.coverage_end
        if source_id is None or start is None or end is None or end < start:
            continue
        period = periods.get(group.statement_id)
        span = start.toordinal(), end.toordinal() + 1
        for year, close in closes.items():
            annual = date(year, 1, 1).toordinal(), date(year + 1, 1, 1).toordinal()
            covered = overlap(span, annual)
            coverage = next(
                (item for item in close.snapshot.coverage if item.source_id == source_id), None,
            )
            if period is None:
                # Even a contradictory group prevents confirmation of the
                # rest of the file. Ordinary missing inputs retain review errors.
                if (covered or year in booking_years[group.statement_id]) and any(
                    issue.code in _FINANCIAL_ISSUES for issue in group.issues
                ):
                    verdict.conflicts.add(year)
                elif coverage is not None and (
                    span[0] == annual[1] and coverage.closing.status in {"verified", "documented"}
                    and group.opening_balance is not None
                    and coverage.closing.signed_balance != group.opening_balance
                    or span[1] == annual[0]
                    and coverage.opening.status in {"verified", "documented"}
                    and group.closing_balance is not None
                    and coverage.opening.signed_balance != group.closing_balance
                ):
                    verdict.conflicts.add(year)
                continue
            if coverage is not None and _cutoff_conflicts(
                period, coverage, annual, current_days[source_id],
            ):
                verdict.conflicts.add(year)
            if (
                start.year < year
                and close.snapshot.worksheet.balance_sheet.opening_basis.kind == "documented"
            ):
                verdict.conflicts.add(year)
            if not _same_facts(
                close, period, current[source_id], annual,
                old_days[source_id], current_days[source_id],
            ):
                verdict.conflicts.add(year)
            if covered:
                if coverage is None or not _verified_through(coverage, covered):
                    verdict.conflicts.add(year)
                else:
                    verdict.evidence_by_year.setdefault(year, set()).add(group.statement_id)
        if period is not None and all(year in closes for year in range(start.year, end.year + 1)):
            verdict.evidence_only_statements.add(group.statement_id)
    if verdict.conflicts:
        verdict.evidence_by_year.clear()
        verdict.evidence_only_statements.clear()
    return verdict
