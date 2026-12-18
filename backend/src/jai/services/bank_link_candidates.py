"""Read eligible business records and recognize complete issued invoice references."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import Select, and_, case, func, literal, null, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from jai.models._enums import (
    ExpenseKind,
    InvoiceDocumentKind,
    InvoiceStatus,
    PaidBy,
    PaymentDirection,
)
from jai.models.bank_posting import BankPostedEntry
from jai.models.customer import Customer
from jai.models.document import InvoicePartySnapshot
from jai.models.expense import Expense
from jai.models.invoice import Invoice
from jai.models.payment import Payment
from jai.models.quote import Quote
from jai.schemas.bank_links import (
    BankBusinessLinkCandidate,
    BankBusinessLinkKind,
    BankBusinessLinkMatchSource,
    BankBusinessLinkTarget,
    BankBusinessLinkTargetInput,
)
from jai.services.bank_evidence_text import display_text
from jai.services.bank_posting_evidence import meaningful_reference
from jai.services.bank_posting_history import read_accounts

_KINDS: tuple[BankBusinessLinkKind, ...] = ("INVOICE", "PAYMENT", "REFUND", "PURCHASE")
_MANUAL_LIMIT = 50
_NUMBER_JOINERS = "-./+"

type BusinessKey = tuple[BankBusinessLinkKind, UUID]


def _invoice_number_spans(text: str, number: str) -> Iterator[tuple[int, int]]:
    """Find complete occurrences while preserving the original text offsets."""
    pattern = re.compile(f"(?=({re.escape(number)}))", re.IGNORECASE)
    normalized = number.lower()
    for match in pattern.finditer(text):
        start, end = match.span(1)
        if match[1].lower() != normalized:
            continue
        left = text[:start].rstrip(_NUMBER_JOINERS)[-1:]
        right = text[end:].lstrip(_NUMBER_JOINERS)[:1]
        if not (left.isalnum() or left == "_" or right.isalnum() or right == "_"):
            yield start, end


async def _evidence(
    session: AsyncSession, entry: BankPostedEntry,
) -> dict[BankBusinessLinkMatchSource, set[str]]:
    accounts = await read_accounts(session, {entry.source_id})
    posted = accounts[entry.source_id].entries.get(entry.id)
    evidence: dict[BankBusinessLinkMatchSource, set[str]] = {
        "REFERENCE": set(), "DESCRIPTION": set(),
    }
    if posted is None:
        return evidence
    references, descriptions = evidence["REFERENCE"], evidence["DESCRIPTION"]
    for item in posted.observations:
        for row in (item.observation, item.original):
            if row is not None:
                if row.reference is not None:
                    references.add(row.reference)
                if row.description:
                    descriptions.add(row.description)
        camt = item.original.camt if item.original is not None else None
        if camt is not None:
            references.update(ref.value for ref in camt.references)
            descriptions.update(camt.remittance)
            for detail in camt.transaction_details:
                references.update(ref.value for ref in detail.references)
                references.update(doc.number for doc in detail.remittance_documents)
                descriptions.update(detail.remittance)
    evidence["REFERENCE"] = {ref for ref in references if meaningful_reference(ref.strip())}
    evidence["DESCRIPTION"] = {value for value in descriptions if "\x00" not in value}
    return evidence


type _Projection = tuple[
    UUID, str | None, str | None, date, object, str, UUID | None, bool,
    str | None, str | None, bool, bool,
]


@dataclass(frozen=True)
class BusinessRecord:
    target: BankBusinessLinkTarget
    invoice_id: UUID | None
    own_reference: str | None = None
    invoice_number: str | None = None
    private_purchase: bool = False
    payment_available: bool = False
    party_name: str | None = None


def _record(kind: BankBusinessLinkKind, row: _Projection) -> BusinessRecord:
    (
        target_id, number, label, record_date, amount, currency, invoice_id, is_debit,
        own_reference, invoice_number, private_purchase, payment_available,
    ) = row
    native_amount = Decimal(str(amount))
    signed_amount = -native_amount if is_debit else native_amount
    # The older records do not store a separate currency for their base
    # amounts. The currently configured base may differ from the historical one.
    comparable = signed_amount if currency == "EUR" else None
    return BusinessRecord(BankBusinessLinkTarget(
        kind=kind, id=target_id, number=display_text(number),
        label=display_text(label), date=record_date,
        amount=signed_amount, currency=currency, comparable_amount=comparable,
    ), invoice_id, meaningful_number(own_reference), meaningful_number(invoice_number),
        private_purchase, payment_available, label)


def meaningful_number(value: str | None) -> str | None:
    if value and meaningful_reference(value.strip()):
        return value.strip()
    return None


def _invoice_query(company_id: UUID) -> Select[_Projection]:
    # The older document/customer roots still use a company predicate at the
    # existing service boundary. The bank tables and payments are RLS guarded.
    buyer = func.coalesce(
        InvoicePartySnapshot.buyer_company_name, InvoicePartySnapshot.buyer_contact_name,
        InvoicePartySnapshot.buyer_name, Customer.company_name, Customer.name,
    )
    # A Final charges the issued residual after advance applications.
    amount = case(
        (Invoice.document_kind == InvoiceDocumentKind.FINAL, Invoice.payable_before_payments),
        else_=Invoice.total_incl_vat,
    )
    query = select(
        Invoice.id, Invoice.invoice_number, buyer, Invoice.invoice_date, amount,
        Invoice.currency, Invoice.id, Invoice.document_kind == InvoiceDocumentKind.CREDIT_NOTE,
        Invoice.invoice_number, Invoice.invoice_number, literal(False),
        Invoice.document_kind != InvoiceDocumentKind.CREDIT_NOTE,
    ).select_from(Invoice).outerjoin(
        InvoicePartySnapshot,
        and_(InvoicePartySnapshot.invoice_id == Invoice.id,
             InvoicePartySnapshot.company_id == Invoice.company_id),
    ).outerjoin(
        Customer,
        and_(Customer.id == Invoice.customer_id, Customer.company_id == Invoice.company_id),
    ).where(
        Invoice.company_id == company_id,
        Invoice.invoice_number.is_not(None),
        Invoice.status.in_((InvoiceStatus.SENT, InvoiceStatus.COMPLETED)),
    )
    return cast(Select[_Projection], query)


def _payment_query(kind: BankBusinessLinkKind) -> Select[_Projection]:
    direction = PaymentDirection.REFUND if kind == "REFUND" else PaymentDirection.INCOMING
    number = func.coalesce(Payment.reference, Invoice.invoice_number, Quote.quote_number)
    buyer = func.coalesce(
        InvoicePartySnapshot.buyer_company_name, InvoicePartySnapshot.buyer_contact_name,
        InvoicePartySnapshot.buyer_name, Customer.company_name, Customer.name,
    )
    query = select(
        Payment.id, number, buyer, Payment.payment_date, Payment.amount, Payment.currency,
        Invoice.id, Payment.direction == PaymentDirection.REFUND,
        Payment.reference, Invoice.invoice_number, literal(False), literal(False),
    ).select_from(Payment).outerjoin(
        Invoice,
        and_(Invoice.id == func.coalesce(Payment.invoice_id, Payment.credit_note_id),
             Invoice.company_id == Payment.company_id),
    ).outerjoin(
        InvoicePartySnapshot,
        and_(InvoicePartySnapshot.invoice_id == Invoice.id,
             InvoicePartySnapshot.company_id == Payment.company_id),
    ).outerjoin(
        Quote, and_(Quote.id == Payment.quote_id, Quote.company_id == Payment.company_id),
    ).outerjoin(
        Customer,
        and_(Customer.id == func.coalesce(Invoice.customer_id, Quote.customer_id),
             Customer.company_id == Payment.company_id),
    ).where(
        Payment.direction == direction, Payment.deleted_at.is_(None),
        or_(Invoice.id.is_(None), Invoice.status.in_((InvoiceStatus.SENT,
                                                    InvoiceStatus.COMPLETED))),
    )
    # SQLAlchemy cannot infer the nullable values from the outer joins.
    return cast(Select[_Projection], query)


def _purchase_query(company_id: UUID) -> Select[_Projection]:
    query = select(
        Expense.id, Expense.reference, Expense.supplier_name, Expense.expense_date,
        Expense.gross_amount, Expense.currency, null(), literal(True),
        Expense.reference, null(), Expense.paid_by == PaidBy.PRIVATE, literal(False),
    ).where(
        Expense.company_id == company_id,
        Expense.kind == ExpenseKind.PURCHASE,
        Expense.is_draft.is_(False),
    )
    return cast(Select[_Projection], query)


def _match_sources(
    evidence: dict[BankBusinessLinkMatchSource, set[str]], invoice_ids: Mapping[str, UUID],
) -> dict[UUID, list[BankBusinessLinkMatchSource]]:
    matches: dict[UUID, list[BankBusinessLinkMatchSource]] = {}
    for source, values in evidence.items():
        found: set[UUID] = set()
        for value in values:
            spans: dict[tuple[int, int], list[UUID]] = {}
            for number, invoice_id in invoice_ids.items():
                for span in _invoice_number_spans(value, number):
                    spans.setdefault(span, []).append(invoice_id)
            # Keep the longest occurrence even when its casing is ambiguous.
            # A shorter number can still match at its own position or field.
            furthest_end = 0
            for start, end in sorted(spans, key=lambda span: (span[0], -span[1])):
                if end <= furthest_end:
                    continue
                furthest_end = end
                exact = invoice_ids.get(value[start:end])
                if exact is not None:
                    found.add(exact)
                elif len(spans[start, end]) == 1:
                    found.add(spans[start, end][0])
        for invoice_id in found:
            matches.setdefault(invoice_id, []).append(source)
    return matches


async def _invoice_records_in_evidence(
    session: AsyncSession, company_id: UUID, evidence: dict[BankBusinessLinkMatchSource, set[str]],
) -> list[BusinessRecord]:
    combined = "\n".join(text for values in evidence.values() for text in sorted(values))
    if not combined:
        return []
    # Bound the result set in SQL before checking complete token boundaries
    # in each original field, including custom numbers containing spaces.
    query = _invoice_query(company_id).where(
        func.strpos(func.lower(combined), func.lower(Invoice.invoice_number)) > 0,
    ).order_by(Invoice.invoice_date.desc(), Invoice.id)
    rows = (await session.execute(query)).tuples()
    return [_record("INVOICE", row) for row in rows]


async def _manual_records(
    session: AsyncSession, company_id: UUID, kind: BankBusinessLinkKind, search: str,
    *, ranked: bool = False,
) -> list[BusinessRecord]:
    # Search the individual columns, even when the displayed payment number
    # prefers its own reference to the linked invoice or quote number.
    columns: tuple[InstrumentedAttribute[str] | InstrumentedAttribute[str | None], ...]
    if kind == "INVOICE":
        query = _invoice_query(company_id)
        columns = (Invoice.invoice_number, Invoice.reference_number, Customer.name,
                   Customer.company_name, InvoicePartySnapshot.buyer_name,
                   InvoicePartySnapshot.buyer_company_name)
        order = (Invoice.invoice_date, Invoice.id)
    elif kind == "PURCHASE":
        query = _purchase_query(company_id)
        columns = (Expense.reference, Expense.supplier_name, Expense.note)
        order = (Expense.expense_date, Expense.id)
    else:
        query = _payment_query(kind)
        columns = (Payment.reference, Invoice.invoice_number, Quote.quote_number, Customer.name,
                   Customer.company_name, InvoicePartySnapshot.buyer_name,
                   InvoicePartySnapshot.buyer_company_name)
        order = (Payment.payment_date, Payment.id)
    if search:
        predicates = [column.icontains(search, autoescape=True) for column in columns]
        try:
            predicates.append(order[1] == UUID(search))
        except ValueError:
            pass
        query = query.where(or_(*predicates))
    query = query.order_by(order[0].desc(), order[1])
    if not ranked:
        query = query.limit(_MANUAL_LIMIT)
    rows = (await session.execute(query)).tuples()
    return [_record(kind, row) for row in rows]


async def list_candidates(
    session: AsyncSession, company_id: UUID, entry: BankPostedEntry,
    kind: BankBusinessLinkKind | None, search: str | None,
) -> list[BankBusinessLinkCandidate]:
    manual = kind is not None or search is not None
    if search is not None and (not search.strip() or "\x00" in search):
        return []
    evidence = await _evidence(session, entry) if kind in {None, "INVOICE"} else {}
    if not manual and not any(evidence.values()):
        return []
    invoice_records = await _invoice_records_in_evidence(session, company_id, evidence)
    # Use all invoice numbers found in evidence, even when a manual search
    # displays only a subset of those invoice records.
    sources_by_invoice = _match_sources(evidence, {
        row.invoice_number: row.target.id for row in invoice_records if row.invoice_number
    })
    if manual:
        records = []
        for current in (kind,) if kind is not None else _KINDS:
            records.extend(await _manual_records(
                session, company_id, current, (search or "").strip(),
            ))
        records.sort(key=lambda row: (-row.target.date.toordinal(), row.target.kind, row.target.id))
        records = records[:_MANUAL_LIMIT]
    else:
        records = invoice_records
    candidates = []
    for record in records:
        target = record.target
        matches = sources_by_invoice.get(target.id, []) if target.kind == "INVOICE" else []
        if manual or matches:
            candidates.append(BankBusinessLinkCandidate(
                **target.model_dump(), match_sources=matches,
            ))
    return candidates


async def lock_records(
    session: AsyncSession, company_id: UUID, targets: list[BankBusinessLinkTargetInput],
) -> dict[tuple[BankBusinessLinkKind, UUID], BusinessRecord]:
    locked = {}
    # During confirmation, take shared row locks in a stable order so the
    # persisted audit snapshot describes the exact amounts that were linked.
    for kinds, model in ((("INVOICE",), Invoice), (("PAYMENT", "REFUND"), Payment),
                         (("PURCHASE",), Expense)):
        ids = {target.id for target in targets if target.kind in kinds}
        if ids:
            lock_query = select(model.id).where(model.id.in_(ids)).order_by(model.id)
            if model is not Payment:
                lock_query = lock_query.where(model.company_id == company_id)
            await session.execute(lock_query.with_for_update(read=True))
    for kind in _KINDS:
        ids = {target.id for target in targets if target.kind == kind}
        if not ids:
            continue
        if kind == "INVOICE":
            query = _invoice_query(company_id).where(Invoice.id.in_(ids))
        elif kind == "PURCHASE":
            query = _purchase_query(company_id).where(Expense.id.in_(ids))
        else:
            query = _payment_query(kind).where(Payment.id.in_(ids))
        rows = (await session.execute(query)).tuples()
        for row in rows:
            record = _record(kind, row)
            locked[kind, record.target.id] = record
    return locked


async def read_match_records(session: AsyncSession, company_id: UUID) -> list[BusinessRecord]:
    queries = (
        ("INVOICE", _invoice_query(company_id)),
        ("PAYMENT", _payment_query("PAYMENT")),
        ("REFUND", _payment_query("REFUND")),
        ("PURCHASE", _purchase_query(company_id)),
    )
    records: list[BusinessRecord] = []
    for kind, query in queries:
        records.extend(_record(cast(BankBusinessLinkKind, kind), row)
                       for row in (await session.execute(query)).tuples())
    return records


async def find_manual_keys(
    session: AsyncSession, company_id: UUID, kind: BankBusinessLinkKind | None, search: str,
) -> set[BusinessKey]:
    if "\x00" in search:
        return set()
    kinds = (kind,) if kind is not None else _KINDS
    return {
        record_key(record) for current in kinds
        for record in await _manual_records(session, company_id, current, search, ranked=True)
    }


def record_key(record: BusinessRecord) -> BusinessKey:
    return record.target.kind, record.target.id
