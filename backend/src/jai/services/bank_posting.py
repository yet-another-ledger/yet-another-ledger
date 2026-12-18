"""Plan and atomically post all independently reconciled groups in a bank file."""

import asyncio
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank import BankSource
from jai.models.bank_posting import (
    BankEntryIdentity,
    BankImportConfirmation,
    BankPostedEntry,
    BankPostedObservation,
    BankPostedStatement,
)
from jai.schemas.bank import BankSourceRead
from jai.schemas.bank_import import (
    BankCandidateRead,
    BankImportPreviewRead,
    BankStatementGroupRead,
)
from jai.schemas.bank_posting import (
    BankPostingConflictDetail,
    BankPostingDecision,
    BankPostingEvidenceEffect,
    BankPostingEvidenceMatch,
    BankPostingGroup,
    BankPostingGroupResult,
    BankPostingIssue,
    BankPostingPlan,
    BankPostingRequest,
    BankPostingResult,
    BankPostingReviewRequest,
)
from jai.schemas.book_year import BookCloseSubsequentEvidence
from jai.services import bank, bank_camt, bank_import, book_guard
from jai.services.bank_posting_chain import (
    Period,
    account_closed_on_issue,
    account_opened_on_issue,
    chain_issues,
    coverage_from_opening,
)
from jai.services.bank_posting_closed import (
    ClosedPostingReview,
    check_closed_posting,
    verify_closed_summary,
)
from jai.services.bank_posting_evidence import (
    Candidate,
    Identity,
    identities,
    matches_account,
    observation,
    reversal,
    source_candidate,
    validation_issues,
)
from jai.services.bank_posting_history import read_accounts
from jai.services.bank_posting_match import (
    AccountEvidence,
    Allocation,
    allocate,
    with_neighbor_evidence,
)
from jai.services.money import quantize_to_minor_unit
from jai.services.reporting.book_close_snapshot import (
    ActiveBookClose,
    append_close_evidence_on_snapshot,
    read_active_closes,
)
from jai.services.storage import Storage

type _ConflictCode = Literal[
    "BANK_IMPORT_VERSION_CONFLICT",
    "BANK_IMPORT_IDENTITY_CONFLICT",
    "BANK_IMPORT_POSTING_BLOCKED",
    "BANK_IMPORT_OVERLAP_CONFLICT",
    "BANK_IMPORT_ALREADY_CONFIRMED",
    "BANK_IMPORT_EFFECT_CONFLICT",
]


class BankPostingConflict(ValueError):
    def __init__(self, code: _ConflictCode, plan: BankPostingPlan) -> None:
        self.detail = BankPostingConflictDetail(
            code=code,
            current_review_version=plan.review_version,
            plan=plan,
        )


@dataclass(frozen=True)
class PreparedGroup:
    period: Period
    allocations: list[Allocation]
    new_identities: dict[Identity, UUID]

    def result(
        self, evidence_years: set[int], frozen_entry_years: dict[UUID, set[int]],
    ) -> BankPostingGroupResult:
        new = sum(allocation.creates_entry for allocation in self.allocations)
        period = self.period
        return BankPostingGroupResult(
            statement_id=period.statement_id,
            source_id=period.source_id,
            coverage_start=period.coverage_start,
            coverage_end=period.coverage_end,
            opening_balance=period.opening,
            closing_balance=period.closing,
            new_entries=new,
            linked_entries=len(self.allocations) - new,
            evidence_years=sorted(evidence_years),
            evidence_matches=[
                BankPostingEvidenceMatch(
                    observation=allocation.candidate.observation, entry_id=allocation.entry_id,
                    action=allocation.action, reason=allocation.reason,
                    evidence_years=sorted(years),
                )
                for allocation in self.allocations
                if allocation.action in ("MATCH", "LINK_EXISTING")
                and (years := evidence_years & frozen_entry_years.get(allocation.entry_id, set()))
            ],
        )


def _money(amount: Decimal | None) -> Decimal | None:
    return quantize_to_minor_unit(amount) if amount is not None else None


def _group_display(
    group: BankStatementGroupRead,
    movement: Decimal | None,
    issues: list[BankPostingIssue],
) -> BankPostingGroup:
    return BankPostingGroup(
        statement_id=group.id,
        source_id=group.source_id,
        account_identifier=group.account_identifier,
        currency=group.currency,
        coverage_start=group.coverage_start,
        coverage_end=group.coverage_end,
        opening_balance=_money(group.opening_balance),
        closing_balance=_money(group.closing_balance),
        booked_movement=_money(movement),
        state="BLOCKED" if issues else "VERIFIED",
        entry_count=len(group.candidates),
        new_entries=0,
        linked_entries=0,
        issues=issues,
        overlaps=[],
    )


def _confirmed_plan(
    preview: BankImportPreviewRead,
    result: BankPostingResult,
) -> BankPostingPlan:
    stored_groups = {group.statement_id: group for group in result.groups}
    groups = []
    for group in preview.statements:
        stored = stored_groups[group.id]
        movement = (
            stored.closing_balance - stored.opening_balance
            if preview.pdf is None or not preview.pdf.summary_only else None
        )
        display = _group_display(group, movement, [])
        display.new_entries, display.linked_entries = stored.new_entries, stored.linked_entries
        groups.append(display)
    return BankPostingPlan(
        import_id=preview.id,
        review_version=preview.review_version,
        status="CONFIRMED",
        state="CONFIRMED",
        groups=groups,
        issues=[],
        confirmation=result,
        evidence_years=result.evidence_years,
    )


async def _original_camt(
    record: bank_import._Record,
    storage: Storage,
) -> tuple[dict[str | None, BankStatementGroupRead], list[BankPostingIssue]]:
    item, file, _, _ = record
    try:
        raw = await asyncio.to_thread(bank_import._open_file, file, storage)
    except bank_import.BankImportNotFound:
        raw = b""
    if not bank_import.original_matches(raw, file.size_bytes, item.sha256):
        return {}, [
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="The retained original could not be verified.",
            )
        ]
    if file.format != "CAMT":
        return {}, []
    parsed = await asyncio.to_thread(bank_camt.extract, raw)
    issues = [
        BankPostingIssue(
            code="REVIEW_INCOMPLETE", message=issue.message, location=issue.location,
            review_diagnostics=[issue],
        )
        for issue in parsed.diagnostics
        if issue.severity == "BLOCKING"
    ]
    return {
        (statement.source_location.xml_path if statement.source_location else None): statement
        for statement in parsed.statements
    }, issues


def _observed_candidates(
    preview: BankImportPreviewRead,
    group: BankStatementGroupRead,
    raw_camt: BankStatementGroupRead | None,
    printed_rows: dict[UUID, BankCandidateRead],
) -> list[Candidate]:
    raw_rows = (
        {row.source_location.xml_path: row for row in raw_camt.candidates}
        if raw_camt is not None
        else {}
    )
    observations = []
    for row in group.candidates:
        raw = raw_rows.get(row.source_location.xml_path)
        evidence = observation(
            preview.id,
            preview.review_version,
            group.id,
            preview.file.filename,
            preview.file.format,
            row,
        )
        observations.append(
            Candidate(
                observation=evidence,
                identities=identities(raw) if raw is not None else frozenset(),
                reversal=reversal(raw) if raw is not None else None,
                original=source_candidate(group, row, raw or printed_rows.get(row.id)),
            )
        )
    return with_neighbor_evidence(observations)


def _plan_group(
    preview: BankImportPreviewRead,
    group: BankStatementGroupRead,
    source: BankSourceRead | None,
    account: AccountEvidence | None,
    raw_camt: BankStatementGroupRead | None,
    printed_rows: dict[UUID, BankCandidateRead],
    decisions: dict[UUID, BankPostingDecision],
) -> tuple[BankPostingGroup, PreparedGroup | None]:
    amounts = [row.amount for row in group.candidates if row.amount is not None]
    movement = sum(amounts, Decimal("0.00")) if len(amounts) == len(group.candidates) else None
    issues = validation_issues(group, preview, movement, raw_camt)
    if source is None:
        issues.append(
            BankPostingIssue(
                code="SOURCE_REQUIRED",
                message="Choose the source for this statement group.",
                review_diagnostics=[
                    issue for issue in group.diagnostics
                    if issue.missing_field is not None and issue.missing_field.field == "source_id"
                ],
            )
        )
    elif not matches_account(group, source.iban):
        issues.append(
            BankPostingIssue(
                code="BANK_IDENTITY_CONFLICT",
                message="The original statement identifies a different source account.",
            )
        )
    opening = source.opening if source is not None else None
    if source is not None and opening is None:
        issues.append(
            BankPostingIssue(
                code="OPENING_REQUIRED",
                message="Confirm this source's opening balance and date.",
            )
        )
    if opening is not None:
        if group.coverage_start is not None and (
            issue := account_opened_on_issue(opening.account_opened_on, group.coverage_start)
        ):
            issues.append(issue)
        if not (preview.pdf is not None and preview.pdf.summary_only):
            if issue := account_closed_on_issue(
                opening.account_closure, group.coverage_end,
                (row.booking_date for row in group.candidates),
            ):
                issues.append(issue)
    display = _group_display(group, movement, issues)
    if issues:
        return display, None

    assert source is not None and opening is not None and account is not None
    assert group.coverage_start is not None and group.coverage_end is not None
    assert display.opening_balance is not None and display.closing_balance is not None
    span = group.coverage_start.toordinal(), group.coverage_end.toordinal() + 1
    rows = _observed_candidates(preview, group, raw_camt, printed_rows)
    matches = allocate(rows, account, span, decisions)
    display.overlaps = matches.overlaps
    display.issues.extend(matches.issues)
    display.new_entries = sum(allocation.creates_entry for allocation in matches.allocations)
    display.linked_entries = len(matches.allocations) - display.new_entries
    if matches.issues:
        display.state = (
            "BLOCKED"
            if any(issue.code == "BANK_IDENTITY_CONFLICT" for issue in matches.issues)
            else "REVIEW_REQUIRED"
        )
        return display, None

    by_entry = {allocation.entry_id: allocation.candidate for allocation in matches.allocations}
    period = Period(
        statement_id=group.id,
        source_id=source.id,
        coverage_start=group.coverage_start,
        coverage_end=group.coverage_end,
        opening=display.opening_balance,
        closing=display.closing_balance,
        rows={entry_id: row.observation for entry_id, row in by_entry.items()},
    )
    display.issues.extend(chain_issues(period, account.periods, opening))
    if display.issues:
        display.state = "BLOCKED"
        return display, None

    new_identities = {
        identity: entry_id
        for entry_id, row in by_entry.items()
        for identity in row.identities
        if identity not in account.by_identity
    }
    account.add(period, by_entry)
    return display, PreparedGroup(period, matches.allocations, new_identities)


async def _build_plan(
    session: AsyncSession,
    record: bank_import._Record,
    storage: Storage,
    decisions: list[BankPostingDecision],
) -> tuple[BankPostingPlan, list[PreparedGroup], ClosedPostingReview, dict[int, ActiveBookClose]]:
    preview = await bank_import._read_preview(session, record)
    stored = record[3]
    if stored is not None:
        return (
            _confirmed_plan(preview, BankPostingResult.model_validate(stored.result)),
            [], ClosedPostingReview(), {},
        )

    issues: list[BankPostingIssue] = []
    if preview.status in {"PENDING_EXTRACTION", "DISCARDED"}:
        issues.append(
            BankPostingIssue(
                code="NOT_REVIEWABLE",
                message="This import does not have an active review for posting.",
            )
        )
    if not preview.statements:
        issues.append(
            BankPostingIssue(code="NO_GROUPS", message="There is no statement group to post.")
        )
    preview_blockers = [
        diagnostic for diagnostic in preview.diagnostics if diagnostic.severity == "BLOCKING"
    ]
    if preview_blockers:
        issues.append(
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="Resolve the findings for this whole statement file.",
                review_diagnostics=preview_blockers,
            )
        )
    raw_groups, original_issues = (
        await _original_camt(record, storage) if preview.statements else ({}, [])
    )
    issues.extend(original_issues)

    printed_rows = {
        candidate.id: candidate
        for statement in await bank_import._stored_statements(session, record, original_pdf=True)
        for candidate in statement.candidates
    } if preview.file.format == "PDF" else {}

    source_ids = {group.source_id for group in preview.statements if group.source_id is not None}
    sources = (
        {source.id: source for source in await bank.read_sources(session, source_ids=source_ids)}
        if source_ids
        else {}
    )
    closed = await book_guard.closed_years(session)
    closes = await read_active_closes(session, closed)
    old_accounts = await read_accounts(session, source_ids)
    accounts = deepcopy(old_accounts) if closes else old_accounts
    choices = {decision.candidate_id: decision for decision in decisions}
    groups: dict[UUID, BankPostingGroup] = {}
    prepared = []
    summaries: dict[int, Period] = {}
    summary_conflicts = set()
    booking_years = {}
    # Stage earlier periods first for a source. Return groups in original file order.
    for group in sorted(
        preview.statements,
        key=lambda group: (
            str(group.source_id),
            group.coverage_start or datetime.max.date(),
            group.coverage_end or datetime.max.date(),
            group.id,
        ),
    ):
        source_id = group.source_id
        source = sources.get(source_id) if source_id is not None else None
        account = accounts.get(source_id) if source_id is not None else None
        raw = raw_groups.get(group.source_location.xml_path if group.source_location else None)
        bank_rows = raw.candidates if raw is not None else ()
        booking_years[group.id] = {
            entry.booking_date.year for entry in (*group.candidates, *bank_rows)
            if entry.booking_date is not None
        }
        display, valid = _plan_group(preview, group, source, account, raw, printed_rows, choices)
        candidate_locations = {row.id: row.source_location for row in group.candidates}
        for issue in display.issues:
            if issue.location is None:
                issue.location = candidate_locations.get(issue.candidate_id) if (
                    issue.candidate_id is not None
                ) else group.source_location
        if (
            source is not None and group.coverage_start is not None
            and preview.pdf is not None and preview.pdf.summary_only
            and (close := closes.get(group.coverage_start.year)) is not None
        ):
            summary, contradicts = verify_closed_summary(preview.pdf, group, source, close)
            if summary is not None:
                summaries[close.identity.year] = summary
                display = _group_display(group, None, [])
            elif contradicts:
                summary_conflicts.add(close.identity.year)
        groups[group.id] = display
        if valid is not None:
            prepared.append(valid)

    applied = {
        allocation.candidate.observation.candidate_id
        for group in prepared
        for allocation in group.allocations
        if allocation.reason is not None
    }
    still_in_review = {
        overlap.incoming.candidate_id for group in groups.values() for overlap in group.overlaps
    }
    invalid = choices.keys() - applied - still_in_review
    for candidate_id in sorted(invalid):
        # A blocked group retains its original findings. Reject stale decisions
        # for rows which have become unique or disappeared from the plan.
        issues.append(
            BankPostingIssue(
                code="INVALID_OVERLAP_DECISION",
                message="An overlap decision no longer applies to the current evidence.",
                candidate_id=candidate_id,
            )
        )

    for prepared_group in prepared:
        source = sources[prepared_group.period.source_id]
        assert source.opening is not None
        verified = coverage_from_opening(accounts[source.id].periods, source.opening)
        end = prepared_group.period.coverage_end
        if end >= source.opening.opening_date and (verified is None or verified[0] < end):
            groups[prepared_group.period.statement_id].issues.append(
                BankPostingIssue(
                    code="COVERAGE_GAP",
                    message="This period reconciles. Earlier dates still lack continuous coverage.",
                )
            )

    state: Literal["READY", "BLOCKED", "REVIEW_REQUIRED"] = "READY"
    if any(issue.code != "INVALID_OVERLAP_DECISION" for issue in issues) or any(
        group.state == "BLOCKED" for group in groups.values()
    ):
        state = "BLOCKED"
    elif issues or any(group.state == "REVIEW_REQUIRED" for group in groups.values()):
        state = "REVIEW_REQUIRED"
    displayed_groups = [groups[group.id] for group in preview.statements]
    closed_review = check_closed_posting(
        closes, displayed_groups, {group.period.statement_id: group.period for group in prepared},
        booking_years, old_accounts, accounts,
    )
    for year, summary in summaries.items():
        closed_review.evidence_by_year.setdefault(year, set()).add(summary.statement_id)
        closed_review.evidence_only_statements.add(summary.statement_id)
        prepared.append(PreparedGroup(summary, [], {}))
    closed_review.conflicts.update(summary_conflicts)
    closed_conflict = book_guard.conflict(closed, closed_review.conflicts)
    if closed_conflict is not None:
        state = "BLOCKED"
    return BankPostingPlan(
        import_id=preview.id,
        review_version=preview.review_version,
        status=preview.status,
        state=state,
        groups=displayed_groups,
        issues=issues,
        confirmation=None,
        closed_year_conflict=closed_conflict,
        evidence_years=sorted(closed_review.evidence_by_year) if state == "READY" else [],
        evidence_only=(
            state == "READY" and bool(closed_review.evidence_only_statements)
            and closed_review.evidence_only_statements == groups.keys()
        ),
    ), prepared, closed_review, closes


async def confirmation_plan(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    storage: Storage,
    review: BankPostingReviewRequest | None = None,
) -> BankPostingPlan:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    record = await bank_import._record(session, import_id)
    stale = review is not None and record[2].version != review.expected_review_version
    plan, _, _, _ = await _build_plan(
        session, record, storage, review.decisions if review is not None and not stale else [],
    )
    if stale:
        raise BankPostingConflict("BANK_IMPORT_VERSION_CONFLICT", plan)
    return plan


async def _lock_sources(session: AsyncSession, record: bank_import._Record) -> None:
    groups = await bank_import._stored_statements(session, record)
    source_ids = {group.source_id for group in groups if group.source_id is not None}
    if not source_ids:
        return
    locked = await session.scalars(
        select(BankSource.id)
        .where(BankSource.id.in_(source_ids))
        .order_by(BankSource.id)
        .with_for_update()
    )
    if set(locked) != source_ids:
        raise bank_import.BankImportNotFound("Bank source not found.")


def _command_decisions(body: BankPostingRequest) -> list[dict[str, object]]:
    decisions: list[dict[str, object]] = [
        decision.model_dump(mode="json")
        for decision in sorted(body.decisions, key=lambda decision: decision.candidate_id)
    ]
    if body.evidence_reason is not None:
        decisions.append({"evidence_reason": body.evidence_reason})
    if body.expected_evidence is not None:
        decisions.append({"expected_evidence": body.expected_evidence.model_dump(mode="json")})
    return decisions


def _reject_plan(plan: BankPostingPlan) -> None:
    if any(
        issue.code == "BANK_IDENTITY_CONFLICT" for group in plan.groups for issue in group.issues
    ):
        raise BankPostingConflict("BANK_IMPORT_IDENTITY_CONFLICT", plan)
    if plan.state == "BLOCKED":
        raise BankPostingConflict("BANK_IMPORT_POSTING_BLOCKED", plan)
    if plan.state == "REVIEW_REQUIRED":
        raise BankPostingConflict("BANK_IMPORT_OVERLAP_CONFLICT", plan)


async def _post_groups(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    review_version: int,
    prepared: list[PreparedGroup],
) -> None:
    for group in prepared:
        period = group.period
        session.add(
            BankPostedStatement(
                company_id=company_id,
                import_id=import_id,
                statement_id=period.statement_id,
                review_version=review_version,
                source_id=period.source_id,
                coverage_start=period.coverage_start,
                coverage_end=period.coverage_end,
                opening_balance=period.opening,
                closing_balance=period.closing,
            )
        )
        for allocation in group.allocations:
            if allocation.creates_entry:
                session.add(
                    BankPostedEntry(
                        company_id=company_id,
                        source_id=period.source_id,
                        id=allocation.entry_id,
                        amount=allocation.candidate.observation.amount,
                    )
                )
    await session.flush()
    for group in prepared:
        period = group.period
        session.add_all(
            BankPostedObservation(
                company_id=company_id,
                import_id=import_id,
                statement_id=period.statement_id,
                source_id=period.source_id,
                candidate_id=allocation.candidate.observation.candidate_id,
                entry_id=allocation.entry_id,
                action=allocation.action,
                reason=allocation.reason,
                reversal=allocation.candidate.reversal,
            )
            for allocation in group.allocations
        )
        session.add_all(
            BankEntryIdentity(
                company_id=company_id,
                source_id=period.source_id,
                kind=kind,
                value=value,
                reversal=flag,
                entry_id=entry_id,
            )
            for (kind, value, flag), entry_id in group.new_identities.items()
        )
    await session.flush()


async def confirm(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    import_id: UUID,
    body: BankPostingRequest,
    storage: Storage,
) -> BankPostingResult:
    try:
        await book_guard.begin_write(session, company_id)
        # Keep the review-before-source ordering used by CSV mapping. Every
        # account shares one stable order, even when bank files list them differently.
        await bank_import._lock_parent(session, import_id)
        record = await bank_import._record(session, import_id)
        decisions = _command_decisions(body)
        if (stored := record[3]) is not None and (
            stored.review_version == body.expected_review_version and stored.decisions == decisions
        ):
            result = BankPostingResult.model_validate(stored.result)
            await session.commit()
            return result

        await _lock_sources(session, record)
        record = await bank_import._record(session, import_id)
        stale = record[2].version != body.expected_review_version
        plan, prepared, closed_review, closes = await _build_plan(
            session, record, storage, [] if stale else body.decisions
        )
        if stale:
            raise BankPostingConflict("BANK_IMPORT_VERSION_CONFLICT", plan)
        if plan.confirmation is not None:
            raise BankPostingConflict("BANK_IMPORT_ALREADY_CONFIRMED", plan)
        if plan.closed_year_conflict is not None:
            raise book_guard.BookYearWriteConflict(plan.closed_year_conflict)
        _reject_plan(plan)
        actual_effect = BankPostingEvidenceEffect(
            years=plan.evidence_years, evidence_only=plan.evidence_only,
        )
        if body.expected_evidence is not None and body.expected_evidence != actual_effect:
            raise BankPostingConflict("BANK_IMPORT_EFFECT_CONFLICT", plan)

        # The complete set of reviewed periods and allocations is available here
        # under the account locks, before any posting rows are written.
        statement_years: defaultdict[UUID, set[int]] = defaultdict(set)
        frozen_entry_years: defaultdict[UUID, set[int]] = defaultdict(set)
        for year, statements in closed_review.evidence_by_year.items():
            for statement_id in statements:
                statement_years[statement_id].add(year)
            for entry in closes[year].snapshot.at_close_evidence.bank_entries:
                if entry.accounting_year == year:
                    frozen_entry_years[entry.entry_id].add(year)
        group_results = {
            group.period.statement_id: group.result(
                statement_years[group.period.statement_id], frozen_entry_years,
            )
            for group in prepared
        }
        result = BankPostingResult(
            confirmation_id=uuid4(),
            import_id=import_id,
            review_version=body.expected_review_version,
            confirmed_at=book_guard.current_time(),
            new_entries=sum(group.new_entries for group in group_results.values()),
            linked_entries=sum(group.linked_entries for group in group_results.values()),
            groups=[group_results[group.statement_id] for group in plan.groups],
            evidence_years=plan.evidence_years,
        )
        session.add(
            BankImportConfirmation(
                company_id=company_id,
                import_id=import_id,
                id=result.confirmation_id,
                review_version=result.review_version,
                actor_id=actor_id,
                confirmed_at=result.confirmed_at,
                decisions=decisions,
                result=result.model_dump(mode="json"),
            )
        )
        await session.flush()
        await _post_groups(session, company_id, import_id, result.review_version, [
            group for group in prepared
            if group.period.statement_id not in closed_review.evidence_only_statements
        ])
        for year in result.evidence_years:
            close = closes[year]
            overlap_reasons = dict.fromkeys(
                allocation.reason
                for group in prepared
                if group.period.statement_id in closed_review.evidence_by_year[year]
                for allocation in group.allocations
                if allocation.action == "LINK_EXISTING" and allocation.reason is not None
            )
            reason = (
                body.evidence_reason or "\n".join(overlap_reasons) or record[2].reason
                or "Original corroborates recognized bank entries and coverage."
            )
            await append_close_evidence_on_snapshot(
                session, close.identity, close.version, BookCloseSubsequentEvidence(
                    id=uuid4(), kind="original", actor_id=actor_id, added_at=result.confirmed_at,
                    reference=record[1].filename, import_id=import_id,
                    import_revision=result.review_version,
                    reason=reason,
                ),
            )
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise
