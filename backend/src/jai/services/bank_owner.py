"""Manage owner capital and reviewed classifications of posted bank entries."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank import BankSource
from jai.models.bank_links import BankBusinessLinkRevision
from jai.models.bank_owner import (
    BankClassificationRevision,
    BankClassificationVat,
    BankOwnerMovement,
    BankOwnerMovementRevision,
)
from jai.models.bank_posting import BankPostedEntry
from jai.schemas.bank_owner import (
    VAT_CLASSIFICATIONS,
    BankClassification,
    BankClassificationRevisionRead,
    BankDecisionConflictCode,
    BankDecisionConflictDetail,
    BankDecisionVersionRequest,
    BankEffect,
    BankEntryClassificationRead,
    BankEntryClassify,
    BankOwnerBankCandidateRead,
    BankOwnerHistoryLink,
    BankOwnerHistoryUnlink,
    BankOwnerMovementCreate,
    BankOwnerMovementDetail,
    BankOwnerMovementInput,
    BankOwnerMovementList,
    BankOwnerMovementRevise,
    BankReimbursementReference,
    BankVatDecision,
)
from jai.services import book_guard
from jai.services.bank_owner_history import BankDecisionNotFound as BankDecisionNotFound
from jai.services.bank_owner_history import (
    ClassificationAction,
    EntryFacts,
    MovementAction,
    active_reimbursement_returns,
    bank_effect,
    classification_detail,
    classification_history,
    current_decision,
    entry_facts,
    manual_candidates,
    manual_detail,
    manual_history,
    manual_link_dates,
    movement_list,
    owner_bank_entries,
    owner_classification,
    owner_direction,
    posted_entry,
)
from jai.services.bank_review_history import resolve_classified_deferral
from jai.services.money import quantize_to_minor_unit
from jai.services.reporting.book_close_snapshot import append_closed_vat_evidence
from jai.services.reporting.private_funding import guard_frozen_coverage

_OWNER_CLASSIFICATIONS = {"OWNER_CONTRIBUTION", "OWNER_DRAWING"}


class BankDecisionConflict(Exception):
    def __init__(self, detail: BankDecisionConflictDetail) -> None:
        self.detail = detail


def _conflict(
    code: BankDecisionConflictCode,
    version: int,
    *,
    movement_version: int | None = None,
    counterpart_version: int | None = None,
    movement_id: UUID | None = None,
) -> BankDecisionConflict:
    return BankDecisionConflict(BankDecisionConflictDetail(
        code=code,
        current_version=version,
        current_movement_version=movement_version,
        current_counterpart_version=counterpart_version,
        current_movement_id=movement_id,
    ))


async def _begin_read(session: AsyncSession, company_id: UUID) -> None:
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)


@dataclass(frozen=True)
class _DecisionWrite:
    session: AsyncSession
    company_id: UUID
    actor_id: UUID
    changed_at: datetime

    def record_movement(
        self,
        movement_id: UUID,
        version: int,
        values: BankOwnerMovementInput | BankOwnerMovementRevision,
        action: MovementAction,
        reason: str,
        *,
        entry_id: UUID | None = None,
        effect: BankEffect | None = None,
    ) -> BankOwnerMovementRevision:
        row = BankOwnerMovementRevision(
            company_id=self.company_id,
            movement_id=movement_id,
            version=version + 1,
            previous_version=version or None,
            movement_date=values.movement_date,
            direction=values.direction,
            amount=quantize_to_minor_unit(values.amount),
            explanation=values.explanation,
            evidence=values.evidence,
            is_void=action == "VOID",
            bank_entry_id=entry_id,
            bank_effect=effect,
            action=action,
            reason=reason,
            actor_id=self.actor_id,
            changed_at=self.changed_at,
        )
        self.session.add(row)
        return row

    async def record_classification(
        self,
        facts: EntryFacts,
        version: int,
        classification: BankClassification,
        reason: str,
        *,
        action: ClassificationAction = "CLASSIFY",
        manual_id: UUID | None = None,
        counterpart_id: UUID | None = None,
        reimbursement: BankReimbursementReference | None = None,
        vat: BankVatDecision | None = None,
        vat_evidence_only: bool = False,
    ) -> None:
        # All classification paths share the company write lock. Detach or correct
        # the active returns before changing the classification of their source.
        if classification != "PRIVATE_REIMBURSEMENT" and facts.entry.amount < 0 and version:
            if await active_reimbursement_returns(self.session, facts.entry.id):
                raise _conflict("BANK_REIMBURSEMENT_HAS_RETURNS", version)
        self.session.add(BankClassificationRevision(
            company_id=self.company_id,
            entry_id=facts.entry.id,
            version=version + 1,
            previous_version=version or None,
            classification=classification,
            manual_movement_id=manual_id,
            counterpart_entry_id=counterpart_id,
            reimbursement_entry_id=reimbursement.entry_id if reimbursement else None,
            reimbursement_version=reimbursement.version if reimbursement else None,
            recognized_date=(
                facts.entry.booking_date if classification in _OWNER_CLASSIFICATIONS else None
            ),
            opening_version=facts.opening.version if facts.opening is not None else None,
            action=action,
            reason=reason,
            actor_id=self.actor_id,
            changed_at=self.changed_at,
        ))

        if vat is not None:
            await self.session.flush()
            self.session.add(BankClassificationVat(
                company_id=self.company_id, entry_id=facts.entry.id, version=version + 1,
                tax_year=vat.tax_year, quarter=vat.quarter, reference=vat.reference,
            ))

        if classification != "UNCLASSIFIED" and not vat_evidence_only:
            await resolve_classified_deferral(
                self.session, self.company_id, self.actor_id, facts, version + 1, reason,
            )

    async def validate_unpaired_classification(
        self,
        facts: EntryFacts,
        current: BankClassificationRevisionRead,
        classification: BankClassification,
        reimbursement: BankReimbursementReference | None = None,
        *,
        vat_period_changed: bool = False,
    ) -> None:
        if current.manual_movement_id is not None:
            raise _conflict("BANK_MANUAL_HISTORY_LINK_CONFLICT", current.version)
        if classification == "INTERNAL_TRANSFER" or current.counterpart_entry_id is not None:
            raise _conflict("BANK_TRANSFER_MISMATCH", current.version)
        recognized = facts.entry.booking_date if classification in _OWNER_CLASSIFICATIONS else None
        if (
            classification != current.classification or recognized != current.recognized_date
            or reimbursement != current.reimbursement or vat_period_changed
        ):
            years = facts.effective_years()
            if current.recognized_date is not None:
                years.add(current.recognized_date.year)
            if (
                (classification in VAT_CLASSIFICATIONS or current.vat is not None)
                and facts.entry.booking_date is not None
            ):
                years.add(facts.entry.booking_date.year)
            await book_guard.guard_years(self.session, *years)
            await guard_frozen_coverage(self.session, bank_entry=facts.entry.id)
        if classification == "PRIVATE_REIMBURSEMENT" and facts.entry.amount >= 0:
            raise _conflict("BANK_CLASSIFICATION_MISMATCH", current.version)
        if classification == "REIMBURSEMENT_RETURN" and facts.entry.amount <= 0:
            raise _conflict("BANK_CLASSIFICATION_MISMATCH", current.version)

    async def finish_classification(self, entry_id: UUID) -> BankEntryClassificationRead:
        await self.session.flush()
        result = await classification_detail(self.session, entry_id)
        await self.session.commit()
        return result


async def begin_classification_write(
    session: AsyncSession, company_id: UUID, actor_id: UUID,
) -> _DecisionWrite:
    await book_guard.begin_write(session, company_id)
    return _DecisionWrite(session, company_id, actor_id, datetime.now(UTC))


async def lock_sources(session: AsyncSession, *entries: BankPostedEntry) -> None:
    # The same locks and order as posting and opening corrections. No writes
    # to the immutable bank entries are needed to establish this context.
    await session.execute(
        select(BankSource.id)
        .where(BankSource.id.in_({entry.source_id for entry in entries}))
        .order_by(BankSource.id)
        .with_for_update()
    )


async def _check_bank_candidates(
    session: AsyncSession, body: BankOwnerMovementInput, current_version: int = 0,
) -> None:
    entries = await owner_bank_entries(session, body.direction, body.amount)
    candidates = []
    if entries:
        posted = [entry for _, entry, _ in entries]
        # A new import can attach original evidence for additional date meanings.
        # Read the evidence under the same source locks as the forward check.
        await lock_sources(session, *posted)
        facts = await entry_facts(session, posted)
        for decision, entry, movement_date in entries:
            matches = [
                item for item in manual_link_dates(facts[entry.id])
                if item.date == body.movement_date
            ]
            if matches:
                candidates.append(BankOwnerBankCandidateRead(
                    entry_id=entry.id,
                    classification_version=decision.version,
                    movement_date=movement_date,
                    matched_dates=matches,
                    direction=body.direction,
                    amount=quantize_to_minor_unit(abs(entry.amount)),
                    linked_manual_movement_id=decision.manual_movement_id,
                ))
    if body.distinct_bank_versions != {
        candidate.entry_id: candidate.classification_version for candidate in candidates
    }:
        raise BankDecisionConflict(BankDecisionConflictDetail(
            code="BANK_OWNER_BANK_CANDIDATES_CONFLICT",
            current_version=current_version,
            current_movement_version=current_version or None,
            bank_candidates=candidates,
        ))


async def _checked_entry(
    session: AsyncSession, entry_id: UUID, expected_version: int,
) -> tuple[BankPostedEntry, BankClassificationRevisionRead]:
    row = await posted_entry(session, entry_id)
    current = current_decision(await classification_history(session, entry_id))
    if current.version != expected_version:
        raise _conflict("BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT", current.version)
    return row, current


def _check_manual_version(row: BankOwnerMovementRevision, expected: int, version: int) -> None:
    if row.version != expected:
        raise _conflict(
            "BANK_OWNER_MOVEMENT_VERSION_CONFLICT", version, movement_version=row.version,
        )
    if row.is_void:
        raise _conflict("BANK_OWNER_MOVEMENT_INACTIVE", version, movement_version=row.version)


async def list_movements(
    session: AsyncSession, company_id: UUID, year: int | None,
    include_voided: bool = False,
) -> BankOwnerMovementList:
    await _begin_read(session, company_id)
    movements = await movement_list(session, year, include_voided=include_voided)
    if year is None or not 2000 <= year <= 2100:
        return movements
    from jai.services.reporting.book_balance import (
        identify_book_year,
        project_annual_worksheet_on_snapshot,
    )
    from jai.services.reporting.book_close import read_prior_close_basis
    from jai.services.reporting.book_close_snapshot import read_active_closes

    close = (await read_active_closes(session, [year])).get(year)
    worksheet = close.snapshot.worksheet if close else await project_annual_worksheet_on_snapshot(
        session, identify_book_year(company_id, year), read_prior_close_basis,
    )
    sheet = worksheet.balance_sheet
    return movements.model_copy(update={
        "contributions": sheet.equity_check.owner_contributions,
        "contribution_currency": sheet.currency,
    })


async def create_movement(
    session: AsyncSession, company_id: UUID, actor_id: UUID, body: BankOwnerMovementCreate,
) -> BankOwnerMovementDetail:
    write = await begin_classification_write(session, company_id, actor_id)
    if body.client_submission_id is not None:
        movement_id = await session.scalar(
            select(BankOwnerMovement.id).where(
                BankOwnerMovement.client_submission_id == body.client_submission_id,
            )
        )
        if movement_id is not None:
            history = await manual_history(session, movement_id)
            # The first revision is immutable; a later edit or void never
            # changes which payload originally claimed this submission ID.
            created = history[0]
            if (
                created.movement_date != body.movement_date
                or created.direction != body.direction
                or created.amount != body.amount
                or created.explanation != body.explanation
                or created.evidence != body.evidence
            ):
                version = history[-1].version
                raise _conflict(
                    "BANK_OWNER_SUBMISSION_CONFLICT", version,
                    movement_version=version, movement_id=movement_id,
                )
            result = await manual_detail(session, history)
            await session.commit()
            return result

    await book_guard.guard_years(
        session, body.movement_date.year, new_history_year=body.movement_date.year,
    )
    await _check_bank_candidates(session, body)
    movement_id = uuid4()
    session.add(BankOwnerMovement(
        company_id=company_id, id=movement_id, client_submission_id=body.client_submission_id,
    ))
    await session.flush()
    row = write.record_movement(movement_id, 0, body, "CREATE", body.explanation)
    result = await manual_detail(session, [row])
    await session.commit()
    return result


async def read_movement(
    session: AsyncSession, company_id: UUID, movement_id: UUID,
) -> BankOwnerMovementDetail:
    await _begin_read(session, company_id)
    return await manual_detail(session, await manual_history(session, movement_id))


async def _change_manual(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    movement_id: UUID,
    body: BankDecisionVersionRequest,
    revision: BankOwnerMovementInput | None,
) -> BankOwnerMovementDetail:
    write = await begin_classification_write(session, company_id, actor_id)
    history = await manual_history(session, movement_id)
    current = history[-1]
    _check_manual_version(current, body.expected_version, current.version)
    if current.bank_entry_id is not None:
        raise _conflict(
            "BANK_MANUAL_HISTORY_LINK_CONFLICT", current.version, movement_version=current.version,
        )
    if revision is None or (
        revision.movement_date != current.movement_date
        or revision.direction != current.direction
        or revision.amount != current.amount
    ):
        new_year = revision.movement_date.year if revision else current.movement_date.year
        await book_guard.guard_years(
            session, current.movement_date.year, new_year,
            new_history_year=new_year if new_year < current.movement_date.year else None,
        )
        await guard_frozen_coverage(session, ("MANUAL", movement_id))
        if revision is not None:
            await _check_bank_candidates(session, revision, current.version)
    row = write.record_movement(
        movement_id, current.version, revision or current,
        "REVISE" if revision is not None else "VOID", body.reason,
    )
    result = await manual_detail(session, [*history, row])
    await session.commit()
    return result


async def revise_movement(
    session: AsyncSession, company_id: UUID, actor_id: UUID, movement_id: UUID,
    body: BankOwnerMovementRevise,
) -> BankOwnerMovementDetail:
    return await _change_manual(session, company_id, actor_id, movement_id, body, body)


async def void_movement(
    session: AsyncSession, company_id: UUID, actor_id: UUID, movement_id: UUID,
    body: BankDecisionVersionRequest,
) -> BankOwnerMovementDetail:
    return await _change_manual(session, company_id, actor_id, movement_id, body, None)


async def read_classification(
    session: AsyncSession, company_id: UUID, entry_id: UUID,
) -> BankEntryClassificationRead:
    await _begin_read(session, company_id)
    return await classification_detail(session, entry_id)


async def _change_transfer(
    write: _DecisionWrite,
    row: BankPostedEntry,
    current: BankClassificationRevisionRead,
    body: BankEntryClassify,
) -> None:
    session = write.session
    existing_id = current.counterpart_entry_id
    starting = existing_id is None
    counterpart_id = body.counterpart_entry_id if starting else existing_id
    if (
        counterpart_id is None
        or counterpart_id == row.id
        or (not starting and body.counterpart_entry_id not in {None, existing_id})
    ):
        raise _conflict("BANK_TRANSFER_MISMATCH", current.version)
    if not starting and body.classification != "UNCLASSIFIED":
        raise _conflict("BANK_TRANSFER_LINK_CONFLICT", current.version)
    counterpart = await posted_entry(session, counterpart_id)
    other = current_decision(await classification_history(session, counterpart.id))
    if body.expected_counterpart_version != other.version:
        raise _conflict(
            "BANK_ENTRY_CLASSIFICATION_VERSION_CONFLICT", current.version,
            counterpart_version=other.version,
        )
    if (
        (starting and other.classification != "UNCLASSIFIED")
        or (not starting and other.counterpart_entry_id != row.id)
    ):
        raise _conflict(
            "BANK_TRANSFER_LINK_CONFLICT", current.version, counterpart_version=other.version,
        )
    if (
        not row.amount
        or row.amount != -counterpart.amount
        or row.source_id == counterpart.source_id
    ):
        raise _conflict(
            "BANK_TRANSFER_MISMATCH", current.version, counterpart_version=other.version,
        )

    await lock_sources(session, row, counterpart)
    facts = await entry_facts(session, [row, counterpart])
    await book_guard.guard_years(
        session, *(facts[row.id].effective_years() | facts[counterpart.id].effective_years()),
    )
    await guard_frozen_coverage(session, bank_entry=row.id)
    await guard_frozen_coverage(session, bank_entry=counterpart.id)
    await write.record_classification(
        facts[row.id], current.version, body.classification, body.reason,
        counterpart_id=counterpart_id if starting else None,
    )
    await write.record_classification(
        facts[counterpart.id], other.version, body.classification, body.reason,
        counterpart_id=row.id if starting else None,
    )


def _check_booking_date(facts: EntryFacts, version: int) -> None:
    if facts.entry.booking_date is None:
        raise _conflict("BANK_BOOKING_DATE_REQUIRED", version)


async def _check_reimbursement(
    session: AsyncSession, original: EntryFacts, returned: EntryFacts,
    reference: BankReimbursementReference, version: int,
) -> None:
    current = current_decision(await classification_history(session, reference.entry_id))

    def conflict(code: BankDecisionConflictCode) -> BankDecisionConflict:
        return BankDecisionConflict(BankDecisionConflictDetail(
            code=code, current_version=version, reimbursement_version=current.version,
            reimbursement_entry_id=reference.entry_id,
        ))

    if current.version != reference.version:
        raise conflict("BANK_REIMBURSEMENT_VERSION_CONFLICT")
    booked, returned_on = original.entry.booking_date, returned.entry.booking_date
    if (
        current.classification != "PRIVATE_REIMBURSEMENT" or original.entry.amount >= 0
        or booked is None or returned_on is None or booked > returned_on
    ):
        raise conflict("BANK_REIMBURSEMENT_MISMATCH")
    existing = await active_reimbursement_returns(session, reference.entry_id)
    other_amounts = [entry.amount for entry, _ in existing if entry.id != returned.entry.id]
    if sum(other_amounts, returned.entry.amount) > abs(original.entry.amount):
        raise conflict("BANK_REIMBURSEMENT_RETURN_EXCESS")


async def _check_vat(
    session: AsyncSession, facts: EntryFacts, classification: BankClassification, version: int,
) -> None:
    _check_booking_date(facts, version)
    amount = facts.entry.amount
    if (classification == "VAT_PAYMENT" and amount >= 0
            or classification == "VAT_REFUND" and amount <= 0):
        raise _conflict("BANK_CLASSIFICATION_MISMATCH", version)
    latest_link = await session.scalar(
        select(BankBusinessLinkRevision.action)
        .where(BankBusinessLinkRevision.entry_id == facts.entry.id)
        .order_by(BankBusinessLinkRevision.version.desc()).limit(1)
    )
    if latest_link == "CONFIRM":
        raise _conflict("BANK_VAT_BUSINESS_LINK_CONFLICT", version)


async def classify(
    session: AsyncSession, company_id: UUID, actor_id: UUID, entry_id: UUID,
    body: BankEntryClassify,
) -> BankEntryClassificationRead:
    write = await begin_classification_write(session, company_id, actor_id)
    row, current = await _checked_entry(session, entry_id, body.expected_version)
    if current.manual_movement_id is not None:
        raise _conflict("BANK_MANUAL_HISTORY_LINK_CONFLICT", current.version)
    if body.classification == "INTERNAL_TRANSFER" or current.counterpart_entry_id is not None:
        await _change_transfer(write, row, current, body)
    else:
        if body.counterpart_entry_id is not None or body.expected_counterpart_version is not None:
            raise _conflict("BANK_TRANSFER_MISMATCH", current.version)
        reference = body.reimbursement
        original = await posted_entry(session, reference.entry_id) if reference else None
        rows = [row] if original is None or original.id == row.id else [row, original]
        await lock_sources(session, *rows)
        all_facts = await entry_facts(session, rows)
        facts = all_facts[entry_id]
        same_vat_period = (
            body.vat is not None and current.vat is not None
            and body.vat.tax_year == current.vat.tax_year
            and body.vat.quarter == current.vat.quarter
        )
        await write.validate_unpaired_classification(
            facts, current, body.classification, reference,
            vat_period_changed=body.vat is not None and not same_vat_period,
        )
        if reference is not None:
            await _check_reimbursement(
                session, all_facts[reference.entry_id], facts, reference, current.version,
            )
        if body.classification in _OWNER_CLASSIFICATIONS:
            _check_booking_date(facts, current.version)
            direction = owner_direction(row.amount)
            if direction is None or body.classification != owner_classification(direction):
                raise _conflict("BANK_CLASSIFICATION_MISMATCH", current.version)
            # Manual writes take the same company lock, so the confirmation
            # must cover the latest candidate versions before the bank write.
            candidates = await manual_candidates(session, facts.entry, manual_link_dates(facts))
            if body.distinct_manual_versions != {item.id: item.version for item in candidates}:
                raise _conflict("BANK_MANUAL_CANDIDATES_CONFLICT", current.version)
        if body.vat is not None:
            await _check_vat(session, facts, body.classification, current.version)
        vat_evidence_only = same_vat_period and body.classification == current.classification
        await write.record_classification(
            facts, current.version, body.classification, body.reason,
            reimbursement=reference, vat=body.vat,
            vat_evidence_only=vat_evidence_only,
        )
        if vat_evidence_only:
            await append_closed_vat_evidence(session, facts.entry, current.version + 1)
    return await write.finish_classification(entry_id)


async def link_manual(
    session: AsyncSession, company_id: UUID, actor_id: UUID, entry_id: UUID,
    body: BankOwnerHistoryLink,
) -> BankEntryClassificationRead:
    write = await begin_classification_write(session, company_id, actor_id)
    row, current = await _checked_entry(session, entry_id, body.expected_version)
    manual = (await manual_history(session, body.manual_movement_id))[-1]
    _check_manual_version(manual, body.expected_movement_version, current.version)
    if (
        current.manual_movement_id is not None
        or current.classification in VAT_CLASSIFICATIONS
        or manual.bank_entry_id is not None
        or current.counterpart_entry_id is not None
    ):
        raise _conflict(
            "BANK_MANUAL_HISTORY_LINK_CONFLICT", current.version, movement_version=manual.version,
        )

    await lock_sources(session, row)
    facts = (await entry_facts(session, [row]))[entry_id]
    await book_guard.guard_years(session, manual.movement_date.year, *facts.effective_years())
    await guard_frozen_coverage(session, ("MANUAL", manual.movement_id), bank_entry=entry_id)
    dates = manual_link_dates(facts)
    if not dates:
        raise _conflict("BANK_BOOKING_DATE_REQUIRED", current.version)
    direction = owner_direction(row.amount)
    if (
        direction is None
        or manual.direction != direction
        or manual.amount != abs(row.amount)
        or manual.movement_date not in {item.date for item in dates}
    ):
        raise _conflict(
            "BANK_MANUAL_HISTORY_MISMATCH", current.version, movement_version=manual.version,
        )
    effect = bank_effect(facts.entry.booking_date, facts.opening)
    assert effect != "UNKNOWN"  # Posting requires a confirmed opening for its source.
    write.record_movement(
        manual.movement_id, manual.version, manual, "LINK", body.reason,
        entry_id=entry_id, effect=effect,
    )
    await write.record_classification(
        facts, current.version, owner_classification(direction), body.reason,
        action="LINK_MANUAL", manual_id=manual.movement_id,
    )
    return await write.finish_classification(entry_id)


async def unlink_manual(
    session: AsyncSession, company_id: UUID, actor_id: UUID, entry_id: UUID,
    body: BankOwnerHistoryUnlink,
) -> BankEntryClassificationRead:
    write = await begin_classification_write(session, company_id, actor_id)
    row, current = await _checked_entry(session, entry_id, body.expected_version)
    if current.manual_movement_id is None:
        raise _conflict("BANK_MANUAL_HISTORY_LINK_CONFLICT", current.version)
    manual = (await manual_history(session, current.manual_movement_id))[-1]
    _check_manual_version(manual, body.expected_movement_version, current.version)
    assert manual.bank_entry_id == entry_id  # Both associations were committed atomically.
    await lock_sources(session, row)
    facts = (await entry_facts(session, [row]))[entry_id]
    await book_guard.guard_years(session, manual.movement_date.year, *facts.effective_years())
    await guard_frozen_coverage(session, ("MANUAL", manual.movement_id), bank_entry=entry_id)
    write.record_movement(manual.movement_id, manual.version, manual, "UNLINK", body.reason)
    await write.record_classification(
        facts, current.version, "UNCLASSIFIED", body.reason, action="UNLINK_MANUAL",
    )
    return await write.finish_classification(entry_id)
