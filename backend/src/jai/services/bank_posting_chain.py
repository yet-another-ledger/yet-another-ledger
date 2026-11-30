"""Check complete statement periods against independent account balance evidence."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from jai.schemas.bank import BankOpeningRead
from jai.schemas.bank_import import BankCandidateRead
from jai.schemas.bank_posting import BankPostingIssue, BankPostingObservation

type DaySpan = tuple[int, int]  # [opening day, day after closing]


@dataclass(frozen=True)
class Period:
    statement_id: UUID
    source_id: UUID
    coverage_start: date
    coverage_end: date
    opening: Decimal
    closing: Decimal
    rows: dict[UUID, BankPostingObservation]
    import_id: UUID | None = None
    file_id: UUID | None = None
    filename: str | None = None

    @property
    def span(self) -> DaySpan:
        return self.coverage_start.toordinal(), self.coverage_end.toordinal() + 1


def overlap(left: DaySpan, right: DaySpan) -> DaySpan | None:
    start, end = max(left[0], right[0]), min(left[1], right[1])
    return (start, end) if start < end else None


def _without(spans: list[DaySpan], other: DaySpan) -> list[DaySpan]:
    kept = []
    for start, stop in spans:
        if overlap((start, stop), other) is None:
            kept.append((start, stop))
            continue
        if start < other[0]:
            kept.append((start, other[0]))
        if stop > other[1]:
            kept.append((other[1], stop))
    return kept


def booking_spans(periods: list[Period]) -> dict[UUID, list[DaySpan]]:
    by_entry: dict[UUID, list[DaySpan]] = {}
    for period in periods:
        for entry_id, row in period.rows.items():
            span = period.span
            if row.booking_date is not None:
                day = row.booking_date.toordinal()
                dates = overlap(span, (day, day + 1))
                if dates is None:
                    by_entry[entry_id] = []
                    continue
                span = dates
            old = by_entry.get(entry_id)
            if old is None:
                by_entry[entry_id] = [span]
            else:
                # Only intersect positive observations first. Absence is applied below.
                by_entry[entry_id] = [
                    intersection
                    for earlier in old
                    if (intersection := overlap(span, earlier)) is not None
                ]
    for period in periods:
        for entry_id in by_entry.keys() - period.rows.keys():
            by_entry[entry_id] = _without(by_entry[entry_id], period.span)
    return by_entry


def balance_at(period: Period, day: int, days: dict[UUID, list[DaySpan]]) -> Decimal | None:
    start, stop = period.span
    if day == start:
        return period.opening
    if day == stop:
        return period.closing
    if not start < day < stop:
        return None
    balance = period.opening
    for entry_id, row in period.rows.items():
        options = days[entry_id]
        if not options or row.amount is None:
            return None
        if options[-1][1] <= day:
            balance += row.amount
        elif options[0][0] < day:
            return None
    return balance


def account_opened_on_issue(
    account_opened_on: date | None, coverage_start: date,
) -> BankPostingIssue | None:
    if account_opened_on is None or coverage_start >= account_opened_on:
        return None
    return BankPostingIssue(
        code="ACCOUNT_OPENING_DATE_CONFLICT",
        message=f"The statement claims coverage before the confirmed account opening date "
        f"({account_opened_on.isoformat()}).",
        account_opened_on=account_opened_on,
    )


def opening_issues(
    periods: list[Period],
    opening_date: date,
    opening_balance: Decimal,
    days: dict[UUID, list[DaySpan]],
) -> list[BankPostingIssue]:
    position = opening_date.toordinal()
    for period in periods:
        start, stop = period.span
        if not start <= position <= stop:
            continue
        observed = balance_at(period, position, days)
        if observed is None:
            return [
                BankPostingIssue(
                    code="UNRESOLVED_DATE",
                    message="Resolve the booking dates around the confirmed opening boundary.",
                )
            ]
        if observed != opening_balance:
            return [
                BankPostingIssue(
                    code="BALANCE_CHAIN_CONFLICT",
                    message="Statement evidence disagrees with the confirmed account opening.",
                    expected_balance=opening_balance,
                    reported_balance=observed,
                )
            ]
    return []


def chain_issues(
    current: Period,
    previous: list[Period],
    opening: BankOpeningRead,
) -> list[BankPostingIssue]:
    periods = [*previous, current]
    days = booking_spans(periods)
    for period in periods:
        for entry_id, row in period.rows.items():
            if not days[entry_id]:
                return [
                    BankPostingIssue(
                        code="BALANCE_CHAIN_CONFLICT",
                        message="The overlapping statements disagree on which bookings they cover.",
                        candidate_id=row.candidate_id if period is current else None,
                    )
                ]
            first, last = days[entry_id][0][0], days[entry_id][-1][1] - 1
            if date.fromordinal(first).year != date.fromordinal(last).year:
                return [
                    BankPostingIssue(
                        code="UNRESOLVED_DATE",
                        message="A booking needs evidence for which year it belongs to.",
                        candidate_id=row.candidate_id if period is current else None,
                    )
                ]

    issues = opening_issues(periods, opening.opening_date, opening.balance, days)
    if issues:
        return issues
    start, stop = current.span
    for old in previous:
        # The boundaries of both the overlapping and adjacent intervals must agree.
        common_start, common_stop = max(start, old.span[0]), min(stop, old.span[1])
        if common_start > common_stop:
            continue
        for position in {common_start, common_stop}:
            expected = balance_at(old, position, days)
            reported = balance_at(current, position, days)
            if expected is None or reported is None:
                return [
                    BankPostingIssue(
                        code="UNRESOLVED_DATE",
                        message="Resolve booking dates at the overlapping statement boundaries.",
                    )
                ]
            if expected != reported:
                return [
                    BankPostingIssue(
                        code="BALANCE_CHAIN_CONFLICT",
                        message="Overlapping or adjacent statement balances disagree.",
                        expected_balance=expected,
                        reported_balance=reported,
                    )
                ]
    return []


def coverage_from_opening(
    periods: list[Period],
    opening: BankOpeningRead,
) -> tuple[date, Decimal] | None:
    """Return the last verified closing along continuous coverage from the opening."""
    if not periods:
        return None
    opened = opening.opening_date.toordinal()
    stop = opened
    closing = opening.balance
    for period in sorted(periods, key=lambda period: period.span):
        start, after = period.span
        if start > stop:
            break
        if after > stop:
            stop = after
            closing = period.closing
    return (date.fromordinal(stop - 1), closing) if stop > opened else None


def coverage_gaps(
    periods: list[Period], opening_date: date | None
) -> list[tuple[date, date]]:
    if opening_date is None:
        return []
    stop = opening_date.toordinal()
    gaps = []
    for start, after in sorted(period.span for period in periods):
        if start > stop:
            gaps.append((date.fromordinal(stop), date.fromordinal(start - 1)))
        stop = max(stop, after)
    return gaps


_DATE_FIELDS: tuple[Literal["booking_date", "value_date", "transaction_date"], ...] = (
    "booking_date",
    "value_date",
    "transaction_date",
)


def dates_agree(
    left: BankPostingObservation | BankCandidateRead,
    right: BankPostingObservation | BankCandidateRead,
) -> bool:
    return all(
        a is None or b is None or a == b
        for field in _DATE_FIELDS
        for a, b in [(getattr(left, field), getattr(right, field))]
    )


def has_same_date(
    left: BankPostingObservation | BankCandidateRead,
    right: BankPostingObservation | BankCandidateRead,
) -> bool:
    return any(
        (day := getattr(left, field)) is not None and day == getattr(right, field)
        for field in _DATE_FIELDS
    )


def periods_by_source(periods: list[Period]) -> dict[UUID, list[Period]]:
    sources: dict[UUID, list[Period]] = defaultdict(list)
    for period in periods:
        sources[period.source_id].append(period)
    return sources
