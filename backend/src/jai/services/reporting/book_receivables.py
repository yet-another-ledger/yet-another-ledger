"""Reconstruct native customer balances from dated document and settlement facts."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import noload

from jai.models._enums import (
    DocumentChainEventType,
    InvoiceDocumentKind,
    InvoiceStatus,
    PaymentDirection,
)
from jai.models.document import (
    DocumentChainEvent,
    FinalAdvanceApplication,
    InvoiceCorrection,
    InvoiceRevision,
)
from jai.models.invoice import Invoice
from jai.models.payment import Payment
from jai.models.quote import Quote
from jai.schemas.income_tax import BookEvidence, BookPosition
from jai.services.document_chain import PAYMENT_SETTLEMENT_CHANGE_TYPES, has_dated_payment_change
from jai.services.reporting.book_balance_sources import (
    ZERO,
    BookCell,
    NativeAmount,
    evidence,
)
from jai.services.reporting.pl import _persisted_basis_currency

_AMSTERDAM = ZoneInfo("Europe/Amsterdam")
_ISSUED = {InvoiceStatus.SENT, InvoiceStatus.COMPLETED}
_REFUND_CHANGES = {
    DocumentChainEventType.REFUND_UPDATED,
    DocumentChainEventType.REFUND_DELETED,
}
_CASH_DELETIONS = {
    DocumentChainEventType.QUOTE_PAYMENT_DELETED,
    DocumentChainEventType.INVOICE_PAYMENT_DELETED,
    DocumentChainEventType.REFUND_DELETED,
}


@dataclass(slots=True)
class _Document:
    effective_on: date
    reference: str | None
    amount: Decimal
    currency: str | None
    revision_id: UUID | None


@dataclass(slots=True)
class _OpaqueSettlement:
    account: UUID
    direction: PaymentDirection
    proof: BookEvidence
    amount_limit: Decimal | None = None


@dataclass(slots=True)
class _CustomerBalance:
    amount: Decimal = ZERO
    evidence: list[BookEvidence] = field(default_factory=list)
    opaque: list[_OpaqueSettlement] = field(default_factory=list)

    def add(self, proof: BookEvidence) -> None:
        if proof.amount is not None:
            self.amount += proof.amount
        self.evidence.append(proof)

    def opaque_rows(self) -> tuple[bool, bool]:
        minimum: Decimal | None = self.amount
        maximum: Decimal | None = self.amount
        for settlement in self.opaque:
            limit = settlement.amount_limit
            if settlement.direction == PaymentDirection.INCOMING and minimum is not None:
                minimum = minimum - limit if limit is not None else None
            if settlement.direction == PaymentDirection.REFUND and maximum is not None:
                maximum = maximum + limit if limit is not None else None
        return maximum is None or maximum > ZERO, minimum is None or minimum < ZERO


def _document(invoice: Invoice, revision_id: UUID | None) -> _Document:
    # SI2 writes the approved revision to the invoice and the audit snapshot
    # in the same transaction. P&L uses this same current economic basis.
    return _Document(
        invoice.invoice_date,
        invoice.invoice_number,
        Decimal(str(invoice.base_total_incl_vat)),
        _persisted_basis_currency(invoice.currency, invoice.exchange_rate),
        revision_id,
    )


@dataclass(slots=True)
class _CustomerFacts:
    invoices: dict[UUID, Invoice]
    revisions: dict[UUID, UUID]
    credits: dict[UUID, InvoiceCorrection]
    applications: list[FinalAdvanceApplication]
    payments: list[Payment]
    changes: list[DocumentChainEvent]
    refund_tombstones: set[UUID]
    converted: dict[UUID, UUID]
    quotes: dict[UUID, Quote]


def _opaque_legacy_settlements(
    facts: _CustomerFacts,
    cutoff: date,
    currency: str,
) -> dict[UUID, _OpaqueSettlement]:
    changed: dict[UUID, _OpaqueSettlement] = {}
    seen: set[UUID] = set()
    for event in facts.changes:
        if event.occurred_at.astimezone(_AMSTERDAM).date() <= cutoff:
            continue
        raw_id = event.metadata_json.get("payment_id")
        if not isinstance(raw_id, str):
            continue
        try:
            payment_id = UUID(raw_id)
        except ValueError:
            continue
        if payment_id in seen:
            continue
        seen.add(payment_id)
        # Changes are read newest first. A dated update or deletion resolves
        # uncertainty from older mutations for the same cash record.
        if has_dated_payment_change(event):
            continue
        document = facts.invoices.get(event.invoice_id) if event.invoice_id is not None else None
        quote = facts.quotes.get(event.quote_id) if event.quote_id is not None else None
        direction = PaymentDirection.INCOMING
        account = event.invoice_id or (
            facts.converted.get(event.quote_id, event.quote_id)
            if event.quote_id is not None else payment_id
        )
        # Refunds have a lower legal bound (the issued credit date), but an
        # incoming payment can precede its invoice or its quote's conversion.
        if event.event_type in _REFUND_CHANGES:
            if document is not None and document.invoice_date > cutoff:
                continue
            if (
                event.event_type == DocumentChainEventType.REFUND_DELETED
                and payment_id in facts.refund_tombstones
            ):
                # The retained refund has the effective date and amount it
                # had when deleted, even if its event predates dated facts.
                continue
            direction = PaymentDirection.REFUND
            correction = facts.credits.get(account)
            if correction is not None:
                account = correction.source_invoice_id
        # An old delete retained the cash amount but omitted its date. Where
        # the event's document establishes the base currency, that amount can
        # bound which line the missing payment might change.
        amount_limit = None
        basis = document if document is not None else quote
        if (
            event.event_type in _CASH_DELETIONS
            and basis is not None
            and _persisted_basis_currency(basis.currency, basis.exchange_rate) == currency
        ):
            try:
                raw_amount = Decimal(str(event.metadata_json.get("amount")))
                if raw_amount.is_finite() and raw_amount > ZERO:
                    amount_limit = raw_amount
            except InvalidOperation:
                pass
        changed[payment_id] = _OpaqueSettlement(
            account,
            direction,
            evidence(
                "history_unavailable",
                payment_id,
                document.invoice_number
                if document is not None
                else (quote.quote_number if quote is not None else None),
                cutoff,
                None,
                related_invoice_id=document.id if document is not None else None,
                related_quote_id=quote.id if quote is not None else None,
            ),
            amount_limit,
        )
    return changed


def _cutoff(
    facts: _CustomerFacts,
    cutoff: date,
    currency: str,
) -> tuple[NativeAmount, NativeAmount]:
    balances: defaultdict[UUID, _CustomerBalance] = defaultdict(_CustomerBalance)
    unknown: list[BookEvidence] = []
    included: dict[UUID, _Document] = {}
    for invoice_id, invoice in facts.invoices.items():
        if invoice.status not in _ISSUED:
            if invoice.issued_at is not None and invoice.invoice_date <= cutoff:
                unknown.append(
                    evidence(
                        "history_unavailable",
                        invoice.id,
                        invoice.invoice_number,
                        cutoff,
                        None,
                        related_invoice_id=invoice.id,
                    )
                )
            continue
        document = _document(invoice, facts.revisions.get(invoice_id))
        if document.effective_on > cutoff:
            continue
        if document.currency != currency:
            unknown.append(
                evidence(
                    "history_unavailable",
                    invoice.id,
                    document.reference,
                    document.effective_on,
                    None,
                    related_invoice_id=invoice.id,
                )
            )
            continue
        included[invoice_id] = document

    for invoice_id, document in included.items():
        invoice = facts.invoices[invoice_id]
        if invoice.document_kind == InvoiceDocumentKind.CREDIT_NOTE:
            correction = facts.credits.get(invoice_id)
            if (
                correction is None
                or correction.issued_base_gross_amount is None
                or correction.source_invoice_id not in included
            ):
                unknown.append(
                    evidence(
                        "history_unavailable",
                        invoice.id,
                        document.reference,
                        document.effective_on,
                        None,
                        related_invoice_id=invoice.id,
                    )
                )
                continue
            balances[correction.source_invoice_id].add(
                evidence(
                    "invoice_credit",
                    invoice.id,
                    document.reference,
                    document.effective_on,
                    -abs(correction.issued_base_gross_amount),
                    related_invoice_id=invoice.id,
                )
            )
        else:
            balances[invoice_id].add(
                evidence(
                    "invoice_issuance",
                    invoice.id,
                    document.reference,
                    document.effective_on,
                    document.amount,
                    related_invoice_id=invoice.id,
                )
            )
            if document.revision_id is not None:
                # Preserve which recoverable immutable business revision establishes the amount.
                balances[invoice_id].add(
                    evidence(
                        "invoice_issuance",
                        document.revision_id,
                        document.reference,
                        document.effective_on,
                        None,
                        related_invoice_id=invoice.id,
                    )
                )

    for application in facts.applications:
        final = included.get(application.final_invoice_id)
        if final is None:
            continue
        if application.advance_invoice_id not in included:
            unknown.append(
                evidence(
                    "history_unavailable",
                    application.id,
                    application.advance_invoice_number,
                    final.effective_on,
                    None,
                    related_invoice_id=application.final_invoice_id,
                )
            )
            continue
        balances[application.final_invoice_id].add(
            evidence(
                "application",
                application.id,
                application.advance_invoice_number,
                final.effective_on,
                -application.base_gross_amount,
                related_invoice_id=application.final_invoice_id,
            )
        )

    changed = _opaque_legacy_settlements(facts, cutoff, currency)
    for missing in changed.values():
        balances[missing.account].opaque.append(missing)
    for payment in facts.payments:
        if payment.payment_date > cutoff or payment.id in changed:
            continue
        payment_amount = Decimal(str(payment.base_amount))
        if _persisted_basis_currency(payment.currency, payment.exchange_rate) != currency:
            unknown.append(
                evidence(
                    "history_unavailable",
                    payment.id,
                    payment.reference,
                    payment.payment_date,
                    None,
                )
            )
            continue
        if payment.direction == PaymentDirection.REFUND:
            credit = facts.credits.get(payment.credit_note_id) if payment.credit_note_id else None
            if credit is None or payment.credit_note_id not in included:
                unknown.append(
                    evidence(
                        "history_unavailable",
                        payment.id,
                        payment.reference,
                        payment.payment_date,
                        None,
                        related_invoice_id=payment.credit_note_id,
                    )
                )
                continue
            balances[credit.source_invoice_id].add(
                evidence(
                    "refund",
                    payment.id,
                    payment.reference,
                    payment.payment_date,
                    payment_amount,
                    related_invoice_id=payment.credit_note_id,
                )
            )
            continue
        target = payment.invoice_id
        if payment.quote_id is not None:
            target = target or facts.converted.get(payment.quote_id)
            # Quote conversion transfers a link to a DRAFT. Until the resulting
            # charge is effective, the original quote remains the cash basis.
            if target not in included:
                target = None
        quote = facts.quotes.get(payment.quote_id) if payment.quote_id is not None else None
        # A receipt before its charge is a customer advance.
        account = target or payment.quote_id or payment.id
        balances[account].add(
            evidence(
                "payment",
                payment.id,
                payment.reference,
                payment.payment_date,
                -payment_amount,
                related_invoice_id=target,
                related_quote_id=quote.id if quote is not None else None,
            )
        )

    debtors = NativeAmount(ZERO, list(unknown), incomplete=bool(unknown))
    customer_debt = NativeAmount(ZERO, list(unknown), incomplete=bool(unknown))
    for item in balances.values():
        if item.opaque:
            # Unresolved receipts only decrease the account and unresolved
            # refunds only increase it. Other customer accounts remain exact.
            debtor_opaque, debt_opaque = item.opaque_rows()
            for native, opaque in ((debtors, debtor_opaque), (customer_debt, debt_opaque)):
                if opaque:
                    native.incomplete = True
                    native.evidence.extend(event.proof for event in item.opaque)
        if item.amount < ZERO:
            customer_debt.amount = (customer_debt.amount or ZERO) - item.amount
            # Cash and charges use the liability line's sign in its details.
            customer_debt.evidence.extend(
                proof.model_copy(update={"amount": -proof.amount})
                if proof.amount is not None else proof
                for proof in item.evidence
            )
        else:
            debtors.amount = (debtors.amount or ZERO) + item.amount
            debtors.evidence.extend(item.evidence)
    for native in (debtors, customer_debt):
        native.evidence.sort(
            key=lambda proof: (
                proof.effective_on or date.min,
                proof.kind,
                proof.source_id,
            )
        )
    return debtors, customer_debt


async def read_customer_balances(
    session: AsyncSession,
    company_id: UUID,
    year: int,
    currency: str,
) -> dict[BookCell, NativeAmount]:
    # Quote retains the established explicit owner filter because it predates RLS.
    quotes = {
        row.id: row
        for row in await session.scalars(
            select(Quote).where(Quote.company_id == company_id).options(noload("*"))
        )
    }
    # The legacy invoice table also retains its existing ownership filter.
    invoices = {
        row.id: row
        for row in await session.scalars(
            select(Invoice)
            .where(Invoice.company_id == company_id)
            .options(noload("*"))
            .order_by(Invoice.id)
        )
    }
    revisions = dict(
        (await session.execute(
            select(InvoiceRevision.invoice_id, InvoiceRevision.id)
            .distinct(InvoiceRevision.invoice_id)
            .order_by(InvoiceRevision.invoice_id, InvoiceRevision.revision_order.desc())
        )).tuples().all()
    )
    refund_tombstones = set(
        await session.scalars(
            select(Payment.id).where(
                Payment.direction == PaymentDirection.REFUND, Payment.deleted_at.is_not(None)
            )
        )
    )
    closing = date(year, 12, 31)
    facts = _CustomerFacts(
        invoices=invoices,
        revisions=revisions,
        credits={
            row.credit_note_id: row
            for row in await session.scalars(select(InvoiceCorrection).options(noload("*")))
        },
        applications=list(
            await session.scalars(select(FinalAdvanceApplication).options(noload("*")))
        ),
        payments=list(
            await session.scalars(
                select(Payment)
                .where(
                    Payment.payment_date <= closing,
                    Payment.deleted_at.is_(None),
                )
                .options(noload("*"))
                .order_by(Payment.payment_date, Payment.id)
            )
        ),
        changes=list(
            await session.scalars(
                select(DocumentChainEvent)
                .where(
                    DocumentChainEvent.event_type.in_(PAYMENT_SETTLEMENT_CHANGE_TYPES),
                    DocumentChainEvent.occurred_at >= datetime(year, 1, 1, tzinfo=_AMSTERDAM),
                )
                .order_by(DocumentChainEvent.event_order.desc())
            )
        ),
        refund_tombstones=refund_tombstones,
        converted={
            quote.id: quote.converted_invoice_id
            for quote in quotes.values()
            if quote.converted_invoice_id is not None
        },
        quotes=quotes,
    )
    cutoffs: dict[BookPosition, date] = {
        "opening": date(year, 1, 1) - timedelta(days=1),
        "closing": closing,
    }
    result: dict[BookCell, NativeAmount] = {}
    for position, cutoff in cutoffs.items():
        debtors, customer_debt = _cutoff(facts, cutoff, currency)
        result["trade_debtors", position] = debtors
        result["other_current_debt", position] = customer_debt
    return result
