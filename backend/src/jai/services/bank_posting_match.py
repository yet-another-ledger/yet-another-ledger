"""Account-scoped, one-to-one matching of independently observed bank entries."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from jai.schemas.bank_import import BankCandidateRead
from jai.schemas.bank_posting import (
    BankPostingDecision,
    BankPostingIssue,
    BankPostingMatch,
    BankPostingOverlap,
)
from jai.services.bank_posting_chain import DaySpan, Period, dates_agree, has_same_date, overlap
from jai.services.bank_posting_evidence import Candidate, Identity, meaningful_reference


@dataclass
class ExistingEntry:
    observations: list[Candidate] = field(default_factory=list)
    periods: list[DaySpan] = field(default_factory=list)
    identities: set[Identity] = field(default_factory=set)

    def add(self, candidate: Candidate, span: DaySpan) -> None:
        self.observations.append(candidate)
        self.periods.append(span)
        self.identities.update(candidate.identities)


@dataclass
class AccountEvidence:
    periods: list[Period] = field(default_factory=list)
    entries: dict[UUID, ExistingEntry] = field(default_factory=dict)
    by_identity: dict[Identity, UUID] = field(default_factory=dict)
    by_amount: dict[Decimal, set[UUID]] = field(default_factory=lambda: defaultdict(set))

    def add(self, period: Period, candidates: dict[UUID, Candidate]) -> None:
        self.periods.append(period)
        for entry_id, candidate in candidates.items():
            self.entries.setdefault(entry_id, ExistingEntry()).add(candidate, period.span)
            self.by_identity.update(dict.fromkeys(candidate.identities, entry_id))
            assert candidate.observation.amount is not None
            self.by_amount[candidate.observation.amount].add(entry_id)


@dataclass(frozen=True)
class Allocation:
    entry_id: UUID
    candidate: Candidate
    action: Literal["CREATE", "MATCH", "KEEP_BOTH", "LINK_EXISTING"]
    reason: str | None = None

    @property
    def creates_entry(self) -> bool:
        return self.action in {"CREATE", "KEEP_BOTH"}


@dataclass
class Matches:
    allocations: list[Allocation] = field(default_factory=list)
    issues: list[BankPostingIssue] = field(default_factory=list)
    overlaps: list[BankPostingOverlap] = field(default_factory=list)


def _balances(candidate: Candidate) -> tuple[Decimal | None, Decimal | None]:
    row = candidate.original
    if row is None:
        return None, None
    before, after = row.balance_before, row.balance_after
    if row.amount is not None:
        if before is None and after is not None:
            before = after - row.amount
        if before is not None and after is None:
            after = before + row.amount
    return before, after


def _balance_pairs(left: Candidate, right: Candidate) -> list[tuple[Decimal, Decimal]]:
    return [
        (a, b)
        for a, b in zip(_balances(left), _balances(right), strict=True)
        if a is not None and b is not None
    ]


def with_neighbor_evidence(rows: list[Candidate]) -> list[Candidate]:
    enriched = []
    for index, row in enumerate(rows):
        before, after = _balances(row)
        neighbors: list[tuple[Literal["BEFORE", "AFTER"], BankCandidateRead]] = []
        for adjacent in (index - 1, index + 1):
            if not 0 <= adjacent < len(rows):
                continue
            other = rows[adjacent]
            if other.original is None:
                continue
            other_before, other_after = _balances(other)
            if before is not None and before == other_after:
                neighbors.append(("BEFORE", other.original))
            if after is not None and after == other_before:
                neighbors.append(("AFTER", other.original))
        enriched.append(replace(row, neighbors=tuple(neighbors)))
    return enriched


def _text_agrees(first: str | None, second: str | None) -> bool:
    left, right = [
        " ".join(re.findall(r"[^\W_]+", (text or "").casefold())) for text in (first, second)
    ]
    if not left or not right:
        return False
    if left == right:
        return True
    short, long = sorted((left, right), key=len)
    return " " in short and f" {short} " in f" {long} "


def _has_corroboration(incoming: Candidate, old: Candidate) -> bool:
    left, right = incoming.original, old.original
    return left is not None and right is not None and (
        _text_agrees(left.description, right.description)
        or (meaningful_reference(left.reference) and left.reference == right.reference)
    )


def _identities_agree(incoming: Candidate, existing: ExistingEntry) -> bool:
    return all(
        kind != other_kind or (value == other_value and flag == other_flag)
        for kind, value, flag in incoming.identities
        for other_kind, other_value, other_flag in existing.identities
    )


def _compatible(incoming: Candidate, existing: ExistingEntry, span: DaySpan) -> bool:
    if not all(overlap(span, old_span) for old_span in existing.periods):
        return False
    if not _identities_agree(incoming, existing):
        return False
    left = incoming.observation
    for old, old_span in zip(existing.observations, existing.periods, strict=True):
        right = old.observation
        if left.amount != right.amount or not dates_agree(left, right):
            return False
        if (
            incoming.reversal is not None
            and old.reversal is not None
            and (incoming.reversal != old.reversal)
        ):
            return False
        if any(a != b for a, b in _balance_pairs(incoming, old)):
            return False
        if not _within(left.booking_date, old_span) or not _within(right.booking_date, span):
            return False
    return True


def _plausible(incoming: Candidate, existing: ExistingEntry, span: DaySpan) -> bool:
    return any(
        overlap(span, other)
        and _within(incoming.observation.booking_date, other)
        and _within(old.observation.booking_date, span)
        and (
            has_same_date(incoming.observation, old.observation)
            or _has_corroboration(incoming, old)
            or any(a == b for a, b in _balance_pairs(incoming, old))
        )
        for old, other in zip(existing.observations, existing.periods, strict=True)
    )


def _within(day: date | None, span: DaySpan) -> bool:
    return day is None or span[0] <= day.toordinal() < span[1]


def _strong(incoming: Candidate, existing: ExistingEntry) -> bool:
    # File-level boundaries and overlap census corroborate matches when a format
    # has no individual running balance. Description or reference provides the
    # independent row-level corroboration besides signed amount and date.
    original = incoming.original
    if original is None or not _identities_agree(incoming, existing):
        return False
    if any(
        old.original is not None and (
            not dates_agree(original, old.original)
            or any(a != b for a, b in _balance_pairs(incoming, old))
        )
        for old in existing.observations
    ):
        return False
    return any(
        old.original is not None and has_same_date(original, old.original)
        for old in existing.observations
    ) and any(
        _has_corroboration(incoming, old) or _same_running_neighbor(incoming, old)
        for old in existing.observations
    )


def _same_running_neighbor(incoming: Candidate, old: Candidate) -> bool:
    return bool(_balance_pairs(incoming, old)) and any(
        side == other_side and row.amount is not None
        and row.amount == other.amount and has_same_date(row, other)
        for side, row in incoming.neighbors
        for other_side, other in old.neighbors
    )


def _match_read(entry_id: UUID, existing: ExistingEntry, *, allowed: bool) -> BankPostingMatch:
    return BankPostingMatch(
        entry_id=entry_id,
        can_link=allowed,
        observations=[candidate.observation for candidate in existing.observations],
    )


def _hard_conflict(
    results: Matches,
    incoming: Candidate,
    competing: list[BankPostingMatch],
) -> None:
    results.issues.append(
        BankPostingIssue(
            code="BANK_IDENTITY_CONFLICT",
            message="The same bank identity carries contradictory original booking evidence.",
            candidate_id=incoming.observation.candidate_id,
        )
    )
    results.overlaps.append(
        BankPostingOverlap(
            incoming=incoming.observation,
            matches=competing,
            can_keep_both=False,
        )
    )


def _direct(
    candidates: list[Candidate],
    account: AccountEvidence,
    span: DaySpan,
    results: Matches,
) -> list[Candidate]:
    by_key: dict[Identity, list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        for key in candidate.identities:
            by_key[key].append(candidate)
    unknown = []
    claimed: dict[UUID, Candidate] = {}
    for candidate in candidates:
        candidate_id = candidate.observation.candidate_id
        duplicate = {
            other.observation.candidate_id: other
            for key in candidate.identities
            for other in by_key[key]
            if other.observation.candidate_id != candidate_id
        }
        targets = {
            account.by_identity[key] for key in candidate.identities if key in account.by_identity
        }
        if duplicate:
            evidence = [
                BankPostingMatch(
                    entry_id=other_id, can_link=False, observations=[other.observation]
                )
                for other_id, other in sorted(duplicate.items())
            ]
            evidence.extend(
                _match_read(entry_id, account.entries[entry_id], allowed=False)
                for entry_id in sorted(targets)
            )
            _hard_conflict(results, candidate, evidence)
        elif len(targets) == 1:
            entry_id = next(iter(targets))
            existing = account.entries[entry_id]
            if entry_id in claimed or not _compatible(candidate, existing, span):
                competing = _match_read(entry_id, existing, allowed=False)
                if entry_id in claimed:
                    competing.observations.append(claimed[entry_id].observation)
                _hard_conflict(results, candidate, [competing])
            else:
                results.allocations.append(Allocation(entry_id, candidate, "MATCH"))
                claimed[entry_id] = candidate
        elif targets:
            _hard_conflict(
                results,
                candidate,
                [
                    _match_read(entry_id, account.entries[entry_id], allowed=False)
                    for entry_id in sorted(targets)
                ],
            )
        else:
            unknown.append(candidate)
    return unknown


def _manual(
    results: Matches,
    incoming: Candidate,
    options: list[BankPostingMatch],
    decision: BankPostingDecision | None,
) -> Allocation | None:
    candidate_id = incoming.observation.candidate_id
    if decision is not None:
        if decision.action == "KEEP_BOTH":
            return Allocation(candidate_id, incoming, "KEEP_BOTH", decision.reason)
        if any(decision.entry_id == option.entry_id and option.can_link for option in options):
            return Allocation(decision.entry_id, incoming, "LINK_EXISTING", decision.reason)
    results.issues.append(
        BankPostingIssue(
            code="OVERLAP_REVIEW_REQUIRED" if decision is None else "INVALID_OVERLAP_DECISION",
            message="Review the competing observations for this booking.",
            candidate_id=candidate_id,
        )
    )
    results.overlaps.append(
        BankPostingOverlap(
            incoming=incoming.observation,
            matches=options,
            can_keep_both=True,
        )
    )
    return None


def allocate(
    candidates: list[Candidate],
    account: AccountEvidence,
    span: DaySpan,
    decisions: dict[UUID, BankPostingDecision],
) -> Matches:
    results = Matches()
    incoming = _direct(candidates, account, span, results)
    used = {allocation.entry_id for allocation in results.allocations}
    options: dict[UUID, list[BankPostingMatch]] = {}
    strong: dict[UUID, list[UUID]] = {}
    for row in incoming:
        candidate_id = row.observation.candidate_id
        assert row.observation.amount is not None
        row_options = []
        row_strong = []
        for entry_id in sorted(account.by_amount.get(row.observation.amount, ())):
            entry = account.entries[entry_id]
            if not _plausible(row, entry, span):
                continue
            compatible = entry_id not in used and _compatible(row, entry, span)
            row_options.append(_match_read(entry_id, entry, allowed=compatible))
            if entry_id not in used and _strong(row, entry):
                row_strong.append(entry_id)
        options[candidate_id] = row_options
        strong[candidate_id] = row_strong

    incoming_count = Counter(entry for targets in strong.values() for entry in targets)
    manually_resolved = []
    for row in incoming:
        candidate_id = row.observation.candidate_id
        targets = strong[candidate_id]
        if len(targets) == 1 and incoming_count[targets[0]] == 1 and any(
            option.entry_id == targets[0] and option.can_link for option in options[candidate_id]
        ):
            results.allocations.append(Allocation(targets[0], row, "MATCH"))
            used.add(targets[0])
        elif options[candidate_id]:
            manually_resolved.append(row)
        else:
            results.allocations.append(Allocation(candidate_id, row, "CREATE"))

    # Explicit links may not reserve an entry already used by an automatically
    # established link or by another row of this same complete statement.
    for row in manually_resolved:
        candidate_id = row.observation.candidate_id
        allowed = [
            option.model_copy(update={"can_link": option.can_link and option.entry_id not in used})
            for option in options[candidate_id]
        ]
        allocation = _manual(results, row, allowed, decisions.get(candidate_id))
        if allocation is not None:
            used.add(allocation.entry_id)
            results.allocations.append(allocation)

    # Append evidence in original candidate order for deterministic display.
    positions = {row.observation.candidate_id: index for index, row in enumerate(candidates)}
    results.allocations.sort(
        key=lambda allocation: positions[allocation.candidate.observation.candidate_id]
    )
    return results
