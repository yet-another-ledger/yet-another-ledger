"""Plan and atomically post all independently reconciled groups in a bank file."""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select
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
    BankPostingGroup,
    BankPostingGroupResult,
    BankPostingIssue,
    BankPostingPlan,
    BankPostingRequest,
    BankPostingResult,
)
from jai.services import bank, bank_camt, bank_import
from jai.services.bank_posting_chain import (
    Period,
    account_closed_on_issue,
    account_opened_on_issue,
    chain_issues,
    coverage_from_opening,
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
from jai.services.storage import Storage

type _ConflictCode = Literal[
    "BANK_IMPORT_VERSION_CONFLICT",
    "BANK_IMPORT_IDENTITY_CONFLICT",
    "BANK_IMPORT_POSTING_BLOCKED",
    "BANK_IMPORT_OVERLAP_CONFLICT",
    "BANK_IMPORT_ALREADY_CONFIRMED",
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

    def result(self) -> BankPostingGroupResult:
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
        display = _group_display(group, stored.closing_balance - stored.opening_balance, [])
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
    if len(raw) != file.size_bytes or hashlib.sha256(raw).hexdigest() != item.sha256:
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
        BankPostingIssue(code="REVIEW_INCOMPLETE", message=issue.message)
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
) -> tuple[BankPostingPlan, list[PreparedGroup]]:
    preview = await bank_import._read_preview(session, record)
    stored = record[3]
    if stored is not None:
        return _confirmed_plan(preview, BankPostingResult.model_validate(stored.result)), []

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
    if any(diagnostic.severity == "BLOCKING" for diagnostic in preview.diagnostics):
        issues.append(
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="Resolve the findings for this whole statement file.",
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
    accounts = await read_accounts(session, source_ids)
    choices = {decision.candidate_id: decision for decision in decisions}
    groups: dict[UUID, BankPostingGroup] = {}
    prepared = []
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
        display, valid = _plan_group(preview, group, source, account, raw, printed_rows, choices)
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
    return BankPostingPlan(
        import_id=preview.id,
        review_version=preview.review_version,
        status=preview.status,
        state=state,
        groups=[groups[group.id] for group in preview.statements],
        issues=issues,
        confirmation=None,
    ), prepared


async def confirmation_plan(
    session: AsyncSession,
    company_id: UUID,
    import_id: UUID,
    storage: Storage,
) -> BankPostingPlan:
    await set_rls_company(session, company_id)
    record = await bank_import._record(session, import_id)
    plan, _ = await _build_plan(session, record, storage, [])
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
    return [
        decision.model_dump(mode="json")
        for decision in sorted(body.decisions, key=lambda decision: decision.candidate_id)
    ]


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
        await set_rls_company(session, company_id)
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
        plan, prepared = await _build_plan(
            session, record, storage, [] if stale else body.decisions
        )
        if stale:
            raise BankPostingConflict("BANK_IMPORT_VERSION_CONFLICT", plan)
        if plan.confirmation is not None:
            raise BankPostingConflict("BANK_IMPORT_ALREADY_CONFIRMED", plan)
        _reject_plan(plan)

        # The complete set of reviewed periods and allocations is available here
        # under the account locks, before any posting rows are written.
        group_results = {group.period.statement_id: group.result() for group in prepared}
        result = BankPostingResult(
            confirmation_id=uuid4(),
            import_id=import_id,
            review_version=body.expected_review_version,
            confirmed_at=datetime.now(UTC),
            new_entries=sum(group.new_entries for group in group_results.values()),
            linked_entries=sum(group.linked_entries for group in group_results.values()),
            groups=[group_results[group.statement_id] for group in plan.groups],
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
        await _post_groups(session, company_id, import_id, result.review_version, prepared)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise
