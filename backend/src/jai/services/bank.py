"""Resolve company bank identities and project the confirmed ledger baseline."""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy import and_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank import BankOpening, BankOpeningRevision, BankSource
from jai.schemas.bank import (
    BankAccountClosure,
    BankClosureIssue,
    BankEntryRead,
    BankLedgerBalanceRead,
    BankLedgerCoverageGapRead,
    BankLedgerRead,
    BankOpeningConfirm,
    BankOpeningRead,
    BankSourceCreate,
    BankSourceListRead,
    BankSourceRead,
)
from jai.services import book_guard
from jai.services.bank_posting_chain import (
    account_opened_on_issue,
    booking_spans,
    closure_evidence_issue,
    coverage_from_opening,
    coverage_gaps,
    opening_issues,
)
from jai.services.bank_posting_history import entry_read, read_accounts
from jai.services.money import quantize_to_minor_unit


class BankSourceNotFound(LookupError):
    pass


class BankSourceReplacementConflict(Exception):
    pass


class BankOpeningVersionConflict(Exception):
    def __init__(self, current_version: int) -> None:
        self.current_version = current_version


class BankOpeningEvidenceConflict(Exception):
    def __init__(self, current_version: int, closure_issue: BankClosureIssue | None = None) -> None:
        self.current_version = current_version
        self.closure_issue = closure_issue


def _opening_read(
    initial: BankOpening | None, revision: BankOpeningRevision | None
) -> BankOpeningRead | None:
    opening = revision if revision is not None else initial
    if opening is None:
        return None
    closure = None
    if opening.account_closed_on is not None and opening.account_closure_reference is not None:
        closure = BankAccountClosure(
            closed_on=opening.account_closed_on, source_reference=opening.account_closure_reference,
        )
    return BankOpeningRead(
        version=revision.version if revision is not None else 1,
        opening_date=opening.opening_date,
        account_opened_on=opening.account_opened_on,
        account_closure=closure,
        balance=quantize_to_minor_unit(opening.balance),
        confirmed_at=opening.confirmed_at,
    )


async def read_sources(
    session: AsyncSession, source_id: UUID | None = None, *, source_ids: set[UUID] | None = None,
) -> list[BankSourceRead]:
    latest_revision = (
        select(BankOpeningRevision.version)
        .where(
            BankOpeningRevision.company_id == BankOpening.company_id,
            BankOpeningRevision.source_id == BankOpening.source_id,
        )
        .order_by(BankOpeningRevision.version.desc())
        .limit(1)
        .correlate(BankOpening)
        .scalar_subquery()
    )
    query = (
        select(BankSource, BankOpening, BankOpeningRevision)
        .outerjoin(
            BankOpening,
            and_(
                BankOpening.company_id == BankSource.company_id,
                BankOpening.source_id == BankSource.id,
            ),
        )
        .outerjoin(
            BankOpeningRevision,
            and_(
                BankOpeningRevision.company_id == BankOpening.company_id,
                BankOpeningRevision.source_id == BankOpening.source_id,
                BankOpeningRevision.version == latest_revision,
            ),
        )
        .order_by(BankSource.created_at, BankSource.id)
    )
    if source_id is not None:
        query = query.where(BankSource.id == source_id)
    if source_ids is not None:
        query = query.where(BankSource.id.in_(source_ids))
    rows = (await session.execute(query)).all()
    if source_id is not None and not rows:
        raise BankSourceNotFound
    return [
        BankSourceRead(
            id=source.id,
            label=source.label,
            iban=source.iban,
            currency="EUR",
            replaces_source_id=source.replaces_source_id,
            opening=_opening_read(initial, revision),
        )
        for source, initial, revision in rows
    ]


async def list_sources(session: AsyncSession, company_id: UUID) -> BankSourceListRead:
    await set_rls_company(session, company_id)
    return BankSourceListRead(items=await read_sources(session))


async def register_source(
    session: AsyncSession, company_id: UUID, actor_id: UUID, body: BankSourceCreate
) -> BankSourceRead:
    await book_guard.begin_write(session, company_id)
    if body.replaces_source_id is not None:
        predecessor_id = await session.scalar(
            select(BankSource.id).where(BankSource.id == body.replaces_source_id)
        )
        if predecessor_id is None:
            raise BankSourceNotFound

    source_id = await session.scalar(
        insert(BankSource)
        .values(
            company_id=company_id,
            label=body.label,
            iban=body.iban,
            currency=body.currency,
            replaces_source_id=body.replaces_source_id,
            created_by=actor_id,
        )
        .on_conflict_do_nothing(constraint="uq_bank_source_iban")
        .returning(BankSource.id)
    )
    if source_id is None:
        # ON CONFLICT waits for a concurrent registration. Read it in a new
        # statement so PostgreSQL can see the committed row under READ COMMITTED.
        source_id = (
            await session.execute(select(BankSource.id).where(BankSource.iban == body.iban))
        ).scalar_one()

    source = (await read_sources(session, source_id))[0]
    if body.replaces_source_id is not None and source.replaces_source_id != body.replaces_source_id:
        raise BankSourceReplacementConflict

    await session.commit()
    return source


def _opening_facts(opening: BankOpeningRead) -> tuple[object, ...]:
    return (
        opening.opening_date, opening.balance, opening.account_opened_on,
        opening.account_closure.closed_on if opening.account_closure is not None else None,
    )


async def confirm_opening(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    source_id: UUID,
    body: BankOpeningConfirm,
) -> BankSourceRead:
    await book_guard.begin_write(session, company_id)
    locked_id = await session.scalar(
        select(BankSource.id).where(BankSource.id == source_id).with_for_update()
    )
    if locked_id is None:
        raise BankSourceNotFound

    # Read in a separate statement after acquiring the source lock. A transaction
    # that waited for a competing confirmation then sees the winner's new version.
    source = (await read_sources(session, source_id))[0]
    current_version = source.opening.version if source.opening is not None else 0
    if body.expected_version != current_version:
        raise BankOpeningVersionConflict(current_version)

    new_version = current_version + 1
    balance = quantize_to_minor_unit(body.balance)
    if balance.is_zero():
        balance = abs(balance)
    account_opened_on = body.account_opened_on
    closure: BankAccountClosure | None = body.account_closure
    if source.opening is not None and "account_opened_on" not in body.model_fields_set:
        account_opened_on = source.opening.account_opened_on
    if source.opening is not None and "account_closure" not in body.model_fields_set:
        closure = source.opening.account_closure
    if account_opened_on is not None and account_opened_on > body.opening_date:
        raise BankOpeningEvidenceConflict(current_version)
    confirmed_at = datetime.now(UTC)
    opening = BankOpeningRead(
        version=new_version,
        opening_date=body.opening_date,
        account_opened_on=account_opened_on,
        account_closure=closure,
        balance=balance,
        confirmed_at=confirmed_at,
    )
    if source.opening is None or _opening_facts(source.opening) != _opening_facts(opening):
        # Reporting depends on the bank reads. Import its projection at the write boundary.
        from jai.services.reporting.book_close import guard_bank_opening

        candidate = source.model_copy(update={"opening": opening})
        await guard_bank_opening(session, company_id, candidate)
    if current_version or account_opened_on is not None or closure is not None:
        history = (await read_accounts(session, {source_id}))[source_id].periods
        if issue := closure_evidence_issue(history, opening):
            raise BankOpeningEvidenceConflict(current_version, issue)
        if opening_issues(history, body.opening_date, balance, booking_spans(history)) or any(
            account_opened_on_issue(account_opened_on, period.coverage_start) for period in history
        ):
            raise BankOpeningEvidenceConflict(current_version)
    if current_version == 0:
        session.add(
            BankOpening(
                company_id=company_id,
                source_id=source_id,
                opening_date=body.opening_date,
                account_opened_on=account_opened_on,
                account_closed_on=closure.closed_on if closure is not None else None,
                account_closure_reference=closure.source_reference if closure is not None else None,
                balance=balance,
                reason=body.reason,
                confirmed_by=actor_id,
                confirmed_at=confirmed_at,
            )
        )
    else:
        session.add(
            BankOpeningRevision(
                company_id=company_id,
                source_id=source_id,
                version=new_version,
                opening_date=body.opening_date,
                account_opened_on=account_opened_on,
                account_closed_on=closure.closed_on if closure is not None else None,
                account_closure_reference=closure.source_reference if closure is not None else None,
                balance=balance,
                reason=body.reason,
                confirmed_by=actor_id,
                confirmed_at=confirmed_at,
            )
        )

    await session.commit()
    source.opening = opening
    return source


async def read_ledger(
    session: AsyncSession, company_id: UUID, source_id: UUID | None,
    *, include_entries: bool = True,
) -> BankLedgerRead:
    # Anchor openings, posted groups and entries to one database snapshot,
    # including when a new source is registered while the ledger is read.
    await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await set_rls_company(session, company_id)
    sources = await read_sources(session, source_id)
    accounts = await read_accounts(session, {source.id for source in sources})
    balances = []
    entries: list[BankEntryRead] = []
    for source in sources:
        opening = source.opening
        account = accounts[source.id]
        verified = coverage_from_opening(account.periods, opening) if opening is not None else None
        opening_date = opening.opening_date if opening else None
        if include_entries:
            entries.extend(
                entry_read(source.id, entry_id, entry)
                for entry_id, entry in account.entries.items()
            )
        balances.append(
            BankLedgerBalanceRead(
                source_id=source.id,
                currency=source.currency,
                balance=verified[1] if verified else (opening.balance if opening else None),
                balance_as_of=verified[0] if verified else opening_date,
                verification_state=(
                    "VERIFIED" if verified else (
                        "OPENING_CONFIRMED" if opening else "MISSING_OPENING"
                    )
                ),
                coverage_start=opening_date if verified else None,
                coverage_end=verified[0] if verified else None,
                coverage_gaps=[
                    BankLedgerCoverageGapRead(start=start, end=end)
                    for start, end in coverage_gaps(account.periods, opening_date)
                ],
            )
        )
    entries.sort(key=lambda entry: (entry.booking_date or date.max, entry.source_id, entry.id))
    return BankLedgerRead(entries=entries, balances=balances, sources=sources)
