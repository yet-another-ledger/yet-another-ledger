"""Use current bank link revisions to enforce shared trace-link capacity."""

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from uuid import UUID

from sqlalchemy import any_, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as SQLUUID
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.bank_links import BankBusinessLinkRevision
from jai.models.payment import Payment
from jai.schemas.bank_links import BankBusinessLinkAllocation, BankBusinessLinkRead
from jai.services.bank_link_candidates import BusinessKey, BusinessRecord, record_key

ZERO = Decimal(0)
type ActiveAllocation = tuple[UUID, BankBusinessLinkAllocation]


def signed_link_difference(bank_amount: Decimal, business_amount: Decimal) -> Decimal:
    """Compare booked bank cash with the signed comparable business total at full precision."""
    return bank_amount - business_amount


async def active_allocations(session: AsyncSession) -> list[ActiveAllocation]:
    link = BankBusinessLinkRevision
    current = (
        select(link.entry_id, link.action, link.link)
        .distinct(link.company_id, link.entry_id)
        .order_by(link.company_id, link.entry_id, link.version.desc())
        .subquery()
    )
    return [
        (entry_id, part)
        for entry_id, snapshot in (await session.execute(
            select(current.c.entry_id, current.c.link).where(current.c.action == "CONFIRM"),
        )).tuples()
        for part in BankBusinessLinkRead.model_validate(snapshot).targets
    ]


async def historical_settlement_ids(
    session: AsyncSession, records: list[BusinessRecord], active: list[ActiveAllocation],
) -> dict[UUID, UUID]:
    # Deleted payments are ineligible candidates but their RLS-visible records
    # still identify the settlement used by an active historical trace link.
    live_payments = {record.target.id for record in records
                     if record.target.kind in {"PAYMENT", "REFUND"}}
    missing = {part.target.id for _, part in active
               if part.target.kind in {"PAYMENT", "REFUND"}} - live_payments
    if not missing:
        return {}
    rows = (await session.execute(select(
        Payment.id, func.coalesce(Payment.invoice_id, Payment.credit_note_id),
    ).where(Payment.id == any_(literal(list(missing), ARRAY(SQLUUID)))))).tuples()
    return {payment_id: settlement for payment_id, settlement in rows if settlement is not None}


def _portion(part: BankBusinessLinkAllocation) -> Decimal | None:
    if part.allocated_amount is not None:
        return part.allocated_amount
    if part.target.comparable_amount is not None:
        return abs(part.target.comparable_amount)
    return None


class AllocationIndex:
    def __init__(
        self, records: Iterable[BusinessRecord], active: Iterable[ActiveAllocation],
        historical: dict[UUID, UUID] | None = None,
    ) -> None:
        self.records = {record_key(record): record for record in records}
        self.by_target: dict[BusinessKey, list[ActiveAllocation]] = defaultdict(list)
        self.by_settlement: dict[UUID, list[ActiveAllocation]] = defaultdict(list)
        for entry_id, part in active:
            key = part.target.kind, part.target.id
            self.by_target[key].append((entry_id, part))
            parent = part.target.id if part.target.kind == "INVOICE" else (historical or {}).get(
                part.target.id,
            )
            if (record := self.records.get(key)) is not None:
                parent = record.invoice_id
            if parent is not None:
                self.by_settlement[parent].append((entry_id, part))

    @staticmethod
    def _used(parts: list[ActiveAllocation], exclude: UUID | None) -> Decimal | None:
        amounts = [_portion(part) for entry, part in parts if entry != exclude]
        if None in amounts:
            return None
        return sum((amount for amount in amounts if amount is not None), ZERO)

    def usage(self, record: BusinessRecord) -> list[ActiveAllocation]:
        if record.invoice_id is not None:
            return self.by_settlement[record.invoice_id]
        return self.by_target[record_key(record)]

    def overlaps(self, record: BusinessRecord, kind: str) -> bool:
        return record.invoice_id is not None and (record.target.kind == "INVOICE") != (
            kind == "INVOICE"
        )

    def available(self, record: BusinessRecord, exclude: UUID | None = None) -> Decimal | None:
        target = record.target
        amount = target.comparable_amount
        if amount is None:
            return None
        allocated = self._used(self.by_target[record_key(record)], exclude)
        if allocated is None:
            return ZERO
        balance = abs(amount) - allocated
        if record.invoice_id is not None:
            parent = self.records.get(("INVOICE", record.invoice_id))
            parts = self.by_settlement[record.invoice_id]
            if any(entry != exclude and self.overlaps(record, part.target.kind)
                   for entry, part in parts):
                return ZERO
            if parent is not None and parent.target.comparable_amount is not None:
                used = self._used(parts, exclude)
                if used is None:
                    return ZERO
                balance = min(balance, abs(parent.target.comparable_amount) - used)
        return max(ZERO, balance)

    def historical_overlap(self, record: BusinessRecord) -> bool:
        parts = self.usage(record)
        if record.invoice_id is not None and len({part.target.kind == "INVOICE"
                                                 for _, part in parts}) > 1:
            return True
        target_parts = self.by_target[record_key(record)]
        if self._exceeds(target_parts, record.target.comparable_amount):
            return True
        parent = self.records.get(("INVOICE", record.invoice_id)) if record.invoice_id else None
        return parent is not None and self._exceeds(parts, parent.target.comparable_amount)

    def _exceeds(self, parts: list[ActiveAllocation], capacity: Decimal | None) -> bool:
        used = self._used(parts, None)
        if used is None:
            return len(parts) > 1
        return capacity is not None and used > abs(capacity)

    def add(self, entry_id: UUID, part: BankBusinessLinkAllocation, record: BusinessRecord) -> None:
        self.by_target[record_key(record)].append((entry_id, part))
        if record.invoice_id is not None:
            self.by_settlement[record.invoice_id].append((entry_id, part))
