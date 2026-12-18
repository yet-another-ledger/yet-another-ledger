"""Store VAT evidence and the two annual balance decisions atomically."""

from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from jai.schemas.income_tax import (
    BookAmountSupplement,
    BookBalanceSheet,
    BookOpeningBasis,
    BookSupplementCommand,
    BookSupplementEdit,
    BookSupplementRevisionReference,
    BookYearIdentity,
)
from jai.schemas.vat_balance import (
    VatAdjustment,
    VatBalanceConflictDetail,
    VatBalancePreview,
    VatBalanceQuarter,
    VatBalanceRevision,
    VatBalanceSaveCommand,
    VatBalanceSavedBasis,
    VatBalanceSettlement,
    VatBalanceView,
    VatCell,
    VatOpeningItem,
    VatQuarterAmount,
    VatQuarterInput,
)
from jai.services import book_guard
from jai.services.reporting import book_balance, book_close, vat_balance
from jai.services.reporting.book_balance_sources import money, reference_key
from jai.services.reporting.book_close_snapshot import FrozenBooks, read_version_record
from jai.services.reporting.private_funding_sources import digest
from jai.services.reporting.vat_balance import CELLS, PeriodKey, StaleVatBalance


def _obligation(decision: VatQuarterInput | None) -> Decimal | Literal["not_applicable"] | None:
    if isinstance(decision, VatQuarterAmount):
        return money(decision.amount)
    return "not_applicable" if decision is not None else None


def financial_basis(
    sheet: BookBalanceSheet,
    cutoff: VatBalanceView,
    quarters: list[VatBalanceQuarter],
    settlements: list[VatBalanceSettlement],
    adjustments: list[VatAdjustment],
    opening_items: list[VatOpeningItem],
) -> str:
    """Only inputs relevant to the December result, separate from their audit evidence."""
    periods = [
        (
            quarter.quarter,
            quarter.calculation_basis,
            _obligation(quarter.decision),
        )
        for quarter in quarters
    ]
    opening = [
        (
            item.period.tax_year,
            item.period.quarter,
            money(item.amount),
            sorted(map(str, item.consumed_bank_ids)),
            sorted(map(reference_key, item.consumed_adjustment_references)),
        )
        for item in sorted(opening_items, key=lambda row: vat_balance._key(row.period))
    ]
    bank = [
        entry.model_dump(mode="json", exclude={"reference", "revision"})
        for entry in settlements
        if entry.booking_on is None or entry.booking_on <= cutoff.through
    ]
    changes = [
        (
            vat_balance._key(adj.period),
            adj.effective_on.isoformat(),
            money(adj.amount),
            vat_balance._key(adj.offset_period) if adj.offset_period else None,
        )
        for adj in adjustments
    ]
    return digest(
        cutoff.through,
        sheet.opening_basis.model_dump(mode="json", exclude={"explanation_key", "provisional"}),
        cutoff.kind,
        cutoff.payable,
        cutoff.receivable,
        periods,
        opening,
        bank,
        changes,
    )


async def latest(
    session: AsyncSession,
    identity: BookYearIdentity,
) -> VatBalanceSavedBasis | None:
    payload = await session.scalar(
        text("""
        SELECT payload FROM annual_vat_basis WHERE book_year_id = :year
        ORDER BY version DESC LIMIT 1
    """),
        {"year": identity.id},
    )
    return VatBalanceSavedBasis.model_validate(payload) if payload is not None else None


def effective_basis(
    accepted: VatBalanceSavedBasis | None, frozen: VatBalanceSavedBasis | None,
    close_version: int | None,
) -> VatBalanceSavedBasis | None:
    if close_version is None or (
        accepted is not None and (
            accepted.revision.close_version == close_version
            or frozen is not None and accepted.revision.version == frozen.revision.version
        )
    ):
        return accepted
    return frozen


async def subsequent(
    session: AsyncSession, identity: BookYearIdentity, version: int,
    frozen_basis: VatBalanceSavedBasis | None,
) -> list[VatBalanceSavedBasis]:
    evidence = []
    if frozen_basis is not None:
        accepted = await session.scalar(text("""
            SELECT payload FROM annual_vat_basis
            WHERE book_year_id = :year AND version = :revision
        """), {"year": identity.id, "revision": frozen_basis.revision.version})
        if accepted is not None:
            saved = VatBalanceSavedBasis.model_validate(accepted)
            if for_cutoff(saved) != saved:
                evidence.append(saved)
    rows = await session.scalars(text("""
        SELECT payload FROM annual_vat_basis
        WHERE book_year_id = :year AND close_version = :version
        ORDER BY version
    """), {"year": identity.id, "version": version})
    evidence.extend(VatBalanceSavedBasis.model_validate(payload) for payload in rows)
    return evidence


async def cell_revisions(
    session: AsyncSession,
    identity: BookYearIdentity,
) -> dict[VatCell, BookSupplementRevisionReference | None]:
    decisions = await book_balance._latest_decisions(session, identity)
    return {
        cell: decision.revision if (decision := decisions.get((cell, "closing"))) else None
        for cell in CELLS
    }


async def opening_from_snapshot(
    session: AsyncSession,
    opening: BookOpeningBasis,
) -> dict[PeriodKey, VatOpeningItem]:
    predecessor, version = opening.previous_book_year, opening.close_version
    if predecessor is None or version is None or opening.kind != "prior_close":
        return {}
    record = await read_version_record(session, predecessor, version)
    frozen = FrozenBooks.model_validate(record.payload).vat_basis
    if frozen is None or frozen.cutoff.kind != "reconciled":
        return {}
    decisions = {q.quarter: q.decision for q in frozen.quarters}
    result = {}
    for item in frozen.cutoff.items:
        if item.residual is None:
            continue
        previous = item.opening_item
        decision = decisions.get(item.period.quarter)
        evidence = previous.evidence if previous else (decision.evidence if decision else None)
        if evidence is None:
            continue
        result[vat_balance._key(item.period)] = VatOpeningItem(
            period=item.period,
            amount=money(item.residual),
            evidence=evidence,
            consumed_bank_ids=list(
                dict.fromkeys(
                    [
                        *(previous.consumed_bank_ids if previous else []),
                        *item.applied_bank_ids,
                    ]
                )
            ),
            consumed_adjustment_references=list(
                dict.fromkeys(
                    [
                        *(previous.consumed_adjustment_references if previous else []),
                        *item.applied_adjustment_references,
                    ]
                )
            ),
        )
    return result


async def later_adjustments(
    session: AsyncSession, opening: BookOpeningBasis,
) -> tuple[list[VatAdjustment], list[VatAdjustment]]:
    predecessor, version = opening.previous_book_year, opening.close_version
    if predecessor is None or version is None or opening.kind != "prior_close":
        return [], []
    record = await read_version_record(session, predecessor, version)
    snapshot = FrozenBooks.model_validate(record.payload)
    frozen = snapshot.vat_basis
    if frozen is None:
        return [], []
    accepted = effective_basis(await latest(session, predecessor), frozen, version)
    assert accepted is not None
    inherited, inherited_filing = await later_adjustments(
        session, snapshot.worksheet.balance_sheet.opening_basis,
    )
    later = [
        item for item in [*accepted.adjustments, *inherited]
        if item.effective_on > frozen.cutoff.through
    ]
    filing = [
        item for item in accepted.filing_adjustments
        if item.period.tax_year == predecessor.year and item.effective_on > frozen.cutoff.through
    ]
    filing.extend(item for item in inherited_filing if item.effective_on > frozen.cutoff.through)
    return later, filing


async def successor_adjustments(
    session: AsyncSession, year: int, through: date, periods: set[PeriodKey],
) -> list[VatAdjustment]:
    """Read each successor's effective own revision under the current RLS context."""
    if not periods or through.year <= year:
        return []
    rows = (await session.execute(text("""
        SELECT y.year, y.active_close_version, basis.payload,
               closed.payload -> 'vat_basis' AS frozen_basis
        FROM book_year AS y
        JOIN LATERAL (
            SELECT payload FROM annual_vat_basis
            WHERE book_year_id = y.id ORDER BY version DESC LIMIT 1
        ) AS basis ON true
        LEFT JOIN book_close_version AS closed ON closed.company_id = y.company_id
            AND closed.book_year_id = y.id
            AND closed.version = y.active_close_version
        WHERE y.year > :year AND y.year <= :through_year ORDER BY y.year
    """), {"year": year, "through_year": through.year})).all()
    adjustments: list[VatAdjustment] = []
    for row in rows:
        accepted = VatBalanceSavedBasis.model_validate(row.payload)
        frozen = (
            VatBalanceSavedBasis.model_validate(row.frozen_basis) if row.frozen_basis else None
        )
        effective = effective_basis(accepted, frozen, row.active_close_version)
        if effective is None:
            continue
        adjustments.extend(
            item for item in effective.adjustments
            if date(row.year, 1, 1) <= item.effective_on <= through
            and periods.intersection(map(vat_balance._key, vat_balance._adjustment_periods(item)))
        )
    return adjustments


def _conflict(
    preview: VatBalancePreview,
    code: str,
    rows: list[VatCell] | None = None,
) -> StaleVatBalance:
    return StaleVatBalance(
        VatBalanceConflictDetail.model_validate(
            {
                "code": code,
                "book_basis": preview.book_basis,
                "vat_basis": preview.vat_basis,
                "rows": rows or list(CELLS),
            }
        )
    )


async def _write_cells(
    session: AsyncSession,
    identity: BookYearIdentity,
    actor_id: UUID,
    preview: VatBalancePreview,
    reason: str,
    default_reason: bool,
) -> tuple[int, dict[VatCell, BookSupplementRevisionReference | None]]:
    edits = []
    for cell in preview.cells:
        assert cell.proposed is not None
        if cell.proposed != cell.existing.amount:
            edits.append(
                BookSupplementEdit(
                    row_id=cell.row,
                    position="closing",
                    decision=BookAmountSupplement(
                        kind="amount",
                        amount=cell.proposed,
                        mode="documented_balance",
                        basis="Annual VAT reconciliation",
                        source_reference=cell.detail_reference,
                    ),
                )
            )
    facts = await book_balance._load(session, identity, book_close.read_prior_close_basis)
    current = book_balance._project(facts)
    # A proposed zero is an evidenced decision even when the previous cell was unknown.
    if edits:
        try:
            changes, proposed = book_balance._validate(
                facts,
                BookSupplementCommand(
                    expected_version=facts.version,
                    expected_basis=current.basis_version,
                    reason=reason,
                    edits=edits,
                ),
                current,
                vat_reconciliation_basis=True,
            )
        except book_balance.BookSupplementRejected as exc:
            code = (
                "vat_balance_duplicate_evidence"
                if any(issue.code == "duplicate_evidence" for issue in exc.detail.issues)
                else "vat_balance_invalid"
            )
            raise _conflict(preview, code) from exc
        await book_guard.guard_years(
            session,
            new_history_year=identity.year
            if any(
                not isinstance(change.previous_decision, BookAmountSupplement) for change in changes
            )
            else None,
            new_predecessor_year=identity.year if facts.version == 0 else None,
        )
        if not await book_balance._record(
            session,
            facts,
            current,
            proposed,
            changes,
            reason,
            actor_id,
            default_vat_reconciliation_reason=default_reason,
        ):
            raise _conflict(preview, "vat_balance_stale")
    elif not facts.year_exists:
        await book_guard.guard_years(session, new_predecessor_year=identity.year)
        await book_balance.ensure_book_year(session, identity, current.currency)
    return facts.version, {
        cell: decision.revision
        if (decision := facts.effective_decision((cell, "closing")))
        else None
        for cell in CELLS
    }


def _same_evidence(previous: VatBalanceSavedBasis, candidate: VatBalanceSavedBasis) -> bool:
    return (
        previous.financial_basis == candidate.financial_basis
        and previous.revision.cell_revisions == candidate.revision.cell_revisions
        and previous.revision.close_version == candidate.revision.close_version
        and previous.quarters == candidate.quarters
        and previous.adjustments == candidate.adjustments
        and previous.inherited_adjustments == candidate.inherited_adjustments
        and previous.filing_adjustments == candidate.filing_adjustments
        and previous.opening_items == candidate.opening_items
        and previous.manual_balance == candidate.manual_balance
        and previous.settlements == candidate.settlements
        and previous.revision.reason == candidate.revision.reason
        and previous.revision.default_reason == candidate.revision.default_reason
    )


async def _store(
    session: AsyncSession,
    identity: BookYearIdentity,
    basis: VatBalanceSavedBasis,
    opening: BookOpeningBasis,
) -> None:
    revision = basis.revision
    key = {"company": identity.company_id, "year": identity.id, "version": revision.version}
    await session.execute(
        text("""
        INSERT INTO annual_vat_basis
            (company_id, book_year_id, version, previous_version, book_version, close_version,
             actor_id, saved_at, reason, payload)
        VALUES (:company, :year, :version, :previous, :book, :close,
                :actor, :saved_at, :reason, CAST(:payload AS jsonb))
    """),
        key
        | {
            "previous": revision.previous_version,
            "book": revision.book_revision or None,
            "close": revision.close_version,
            "actor": revision.actor_id,
            "saved_at": revision.saved_at,
            "reason": revision.reason,
            "payload": basis.model_dump_json(),
        },
    )
    await session.execute(
        text("""
        INSERT INTO annual_vat_cell
            (company_id, book_year_id, version, row_id, detail_id, supplement_version, amount)
        VALUES (:company, :year, :version, :row, :detail, :supplement, :amount)
    """),
        [
            key
            | {
                "row": cell.row,
                "detail": UUID(cell.detail_reference),
                "amount": cell.proposed,
                "supplement": reference.version
                if (reference := revision.cell_revisions[cell.row])
                else None,
            }
            for cell in basis.cells
        ],
    )
    if basis.quarters:
        await session.execute(
            text("""
            INSERT INTO annual_vat_period (company_id, book_year_id, version, quarter, payload)
            VALUES (:company, :year, :version, :quarter, CAST(:payload AS jsonb))
        """),
            [key | {"quarter": q.quarter, "payload": q.model_dump_json()} for q in basis.quarters],
        )
    if basis.opening_items:
        await session.execute(
            text("""
            INSERT INTO annual_vat_opening
                (company_id, book_year_id, version, tax_year, quarter, payload,
                 source_book_year_id, source_close_version)
            VALUES (:company, :year, :version, :tax_year, :quarter, CAST(:payload AS jsonb),
                    :source_year, :source_close)
        """),
            [
                key
                | {
                    "tax_year": item.period.tax_year,
                    "quarter": item.period.quarter,
                    "payload": item.model_dump_json(),
                    "source_close": opening.close_version,
                    "source_year": (
                        opening.previous_book_year.id
                        if opening.close_version and opening.previous_book_year
                        else None
                    ),
                }
                for item in basis.opening_items
            ],
        )
    recorded_settlements = [entry for entry in basis.settlements if entry.period is not None]
    if recorded_settlements:
        await session.execute(
            text("""
            INSERT INTO annual_vat_settlement
                (company_id, book_year_id, version, entry_id, classification_version)
            VALUES (:company, :year, :version, :entry, :classification)
        """),
            [
                key | {"entry": entry.entry_id, "classification": entry.revision}
                for entry in recorded_settlements
            ],
        )


async def save(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    year: int,
    command: VatBalanceSaveCommand,
    *,
    now: datetime | None = None,
) -> VatBalancePreview:
    async with session.begin():
        await book_guard.begin_write(session, company_id)
        identity = book_balance.identify_book_year(company_id, year)
        command_digest = digest(year, command.model_dump(mode="json"))
        receipt = (
            await session.execute(
                text("""
            SELECT cmd.command_digest, basis.payload
            FROM annual_vat_command AS cmd JOIN annual_vat_basis AS basis USING
                (company_id, book_year_id, version)
            WHERE cmd.command_id = :command
        """),
                {"command": command.command_id},
            )
        ).one_or_none()
        if receipt is not None:
            current = await vat_balance.project_on_snapshot(session, company_id, year, now=now)
            if receipt.command_digest != command_digest:
                raise _conflict(current, "vat_balance_command_conflict")
            accepted = VatBalanceSavedBasis.model_validate(receipt.payload)
            return current.model_copy(update={"saved_revision": accepted.revision})

        preview = await vat_balance.project_on_snapshot(session, company_id, year, command, now=now)
        if command.expected_cutoff_basis != preview.cutoff.basis:
            raise _conflict(preview, "vat_balance_stale")
        if not preview.can_save:
            limits = [issue for issue in preview.issues if issue.code == "amount_out_of_range"]
            if limits:
                raise _conflict(
                    preview, "vat_balance_invalid",
                    [issue.cell for issue in limits if issue.cell is not None],
                )
            code = "vat_balance_closed" if preview.active_close_version else "vat_balance_invalid"
            raise _conflict(preview, code)
        if preview.replacement_required and not preview.replacement_confirmed:
            raise _conflict(
                preview,
                "vat_balance_replacement_required",
                [
                    cell.row
                    for cell in preview.cells
                    if cell.difference or cell.existing.status == "not_applicable"
                ],
            )
        previous = await latest(session, identity)
        default_reason = command.reason is None and command.manual_balance is None
        reason = command.reason or (
            command.manual_balance.evidence.explanation
            if command.manual_balance
            else "Confirmed annual VAT reconciliation"
        )
        accepted_cutoff = preview.cutoff
        if preview.active_close_version is not None:
            frozen = await read_version_record(session, identity, preview.active_close_version)
            original = FrozenBooks.model_validate(frozen.payload).vat_basis
            assert original is not None
            accepted_cutoff = original.cutoff
            book_version, cells = original.revision.book_revision, original.revision.cell_revisions
        else:
            await book_guard.guard_years(session, year)
            book_version, cells = await _write_cells(
                session, identity, actor_id, preview, reason, default_reason,
            )
        revision = VatBalanceRevision(
            version=previous.revision.version + 1 if previous else 1,
            previous_version=previous.revision.version if previous else None,
            book_revision=book_version,
            close_version=preview.active_close_version,
            actor_id=actor_id,
            saved_at=now or datetime.now(UTC),
            reason=reason,
            default_reason=default_reason,
            cell_revisions=cells,
        )
        basis = VatBalanceSavedBasis(
            revision=revision,
            cutoff=accepted_cutoff,
            quarters=preview.quarters,
            financial_basis=preview.cutoff_financial_basis,
            opening_items=preview.opening_items,
            settlements=preview.settlements,
            adjustments=[
                item for item in command.adjustments
                if not vat_balance.duplicates_filing_variance(item, preview.filing_adjustments)
            ],
            inherited_adjustments=preview.inherited_adjustments,
            filing_adjustments=preview.filing_adjustments,
            manual_balance=preview.manual_balance,
            cells=preview.cells,
        )
        if previous is not None and _same_evidence(previous, basis):
            basis = previous
        else:
            if preview.active_close_version is not None and previous is not None:
                def future_facts(
                    record: VatBalanceSavedBasis,
                ) -> Counter[tuple[int, int, date, Decimal, int | None, int | None]]:
                    return Counter(
                        (item.period.tax_year, item.period.quarter, item.effective_on, item.amount,
                         item.offset_period.tax_year if item.offset_period else None,
                         item.offset_period.quarter if item.offset_period else None)
                        for item in [
                            *record.adjustments,
                            *(adj for adj in record.filing_adjustments
                              if adj.period.tax_year == year),
                        ]
                        if item.effective_on > record.cutoff.through
                    )

                before, after = future_facts(previous), future_facts(basis)
                touched_years = {
                    fact[2].year for fact in before.keys() | after.keys()
                    if before[fact] != after[fact]
                }
                await book_guard.guard_years(session, *touched_years)
            await _store(session, identity, basis, preview.opening_basis)
        await session.execute(
            text("""
            INSERT INTO annual_vat_command
                (company_id, command_id, book_year_id, version, command_digest)
            VALUES (:company, :command, :year, :version, :digest)
        """),
            {
                "company": company_id,
                "command": command.command_id,
                "year": identity.id,
                "version": basis.revision.version,
                "digest": command_digest,
            },
        )
        return await vat_balance.project_on_snapshot(session, company_id, year, now=now)


def for_cutoff(basis: VatBalanceSavedBasis) -> VatBalanceSavedBasis:
    cutoff = basis.cutoff.through
    manual = basis.manual_balance
    return basis.model_copy(
        update={
            "settlements": [
                item
                for item in basis.settlements
                if item.booking_on is None or item.booking_on <= cutoff
            ],
            "adjustments": [item for item in basis.adjustments if item.effective_on <= cutoff],
            "inherited_adjustments": [
                item for item in basis.inherited_adjustments if item.effective_on <= cutoff
            ],
            "filing_adjustments": [
                item for item in basis.filing_adjustments if item.effective_on <= cutoff
            ],
            "manual_balance": manual.model_copy(
                update={
                    "current_payable": None,
                    "current_receivable": None,
                    "current_evidence": None,
                }
            )
            if manual
            else None,
            "quarters": [
                q.model_copy(
                    update={
                        "decision": q.decision.model_copy(
                            update={
                                "filed_on": None,
                                "filed_amount": None,
                                "payment_reference": None,
                                "kind": "estimate",
                            }
                        ),
                        "filing_difference": None,
                    }
                )
                if isinstance(q.decision, VatQuarterAmount)
                and q.decision.filed_on
                and q.decision.filed_on > cutoff
                else q
                for q in basis.quarters
            ],
        }
    )
