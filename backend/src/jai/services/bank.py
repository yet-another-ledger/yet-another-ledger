"""Resolve company bank identities and project the confirmed ledger baseline."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from jai.db import set_rls_company
from jai.models.bank import BankOpening, BankOpeningRevision, BankSource
from jai.schemas.bank import (
    BankLedgerBalanceRead,
    BankLedgerRead,
    BankOpeningConfirm,
    BankOpeningRead,
    BankSourceCreate,
    BankSourceListRead,
    BankSourceRead,
)
from jai.services.money import quantize_to_minor_unit


class BankSourceNotFound(LookupError):
    pass


class BankSourceReplacementConflict(Exception):
    pass


class BankOpeningVersionConflict(Exception):
    def __init__(self, current_version: int) -> None:
        self.current_version = current_version


def _opening_read(
    initial: BankOpening | None, revision: BankOpeningRevision | None
) -> BankOpeningRead | None:
    opening = revision if revision is not None else initial
    if opening is None:
        return None
    return BankOpeningRead(
        version=revision.version if revision is not None else 1,
        opening_date=opening.opening_date,
        balance=quantize_to_minor_unit(opening.balance),
        confirmed_at=opening.confirmed_at,
    )


async def _read_sources(
    session: AsyncSession, source_id: UUID | None = None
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
    return BankSourceListRead(items=await _read_sources(session))


async def register_source(
    session: AsyncSession, company_id: UUID, actor_id: UUID, body: BankSourceCreate
) -> BankSourceRead:
    await set_rls_company(session, company_id)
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

    source = (await _read_sources(session, source_id))[0]
    if body.replaces_source_id is not None and source.replaces_source_id != body.replaces_source_id:
        raise BankSourceReplacementConflict

    await session.commit()
    return source


async def confirm_opening(
    session: AsyncSession,
    company_id: UUID,
    actor_id: UUID,
    source_id: UUID,
    body: BankOpeningConfirm,
) -> BankSourceRead:
    await set_rls_company(session, company_id)
    locked_id = await session.scalar(
        select(BankSource.id).where(BankSource.id == source_id).with_for_update()
    )
    if locked_id is None:
        raise BankSourceNotFound

    # Read in a separate statement after acquiring the source lock. A transaction
    # that waited for a competing confirmation then sees the winner's new version.
    source = (await _read_sources(session, source_id))[0]
    current_version = source.opening.version if source.opening is not None else 0
    if body.expected_version != current_version:
        raise BankOpeningVersionConflict(current_version)

    new_version = current_version + 1
    balance = quantize_to_minor_unit(body.balance)
    if balance.is_zero():
        balance = abs(balance)
    confirmed_at = datetime.now(UTC)
    if current_version == 0:
        session.add(
            BankOpening(
                company_id=company_id,
                source_id=source_id,
                opening_date=body.opening_date,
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
                balance=balance,
                reason=body.reason,
                confirmed_by=actor_id,
                confirmed_at=confirmed_at,
            )
        )

    await session.commit()
    source.opening = BankOpeningRead(
        version=new_version,
        opening_date=body.opening_date,
        balance=balance,
        confirmed_at=confirmed_at,
    )
    return source


async def read_ledger(
    session: AsyncSession, company_id: UUID, source_id: UUID | None
) -> BankLedgerRead:
    await set_rls_company(session, company_id)
    sources = await _read_sources(session, source_id)
    balances = []
    for source in sources:
        opening = source.opening
        balances.append(
            BankLedgerBalanceRead(
                source_id=source.id,
                currency=source.currency,
                balance=opening.balance if opening is not None else None,
                balance_as_of=opening.opening_date if opening is not None else None,
                verification_state="OPENING_CONFIRMED"
                if opening is not None
                else "MISSING_OPENING",
                coverage_start=None,
                coverage_end=None,
            )
        )
    # Statement confirmation supplies entries and coverage in a later step.
    return BankLedgerRead(entries=[], balances=balances, sources=sources)
