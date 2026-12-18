"""Deterministic matching over retained bank fields and current settlement capacity."""

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from jai.schemas.bank import BankEntryRead
from jai.schemas.bank_links import (
    BankBusinessLinkAllocation,
    BankBusinessLinkKind,
    BankBusinessLinkTarget,
)
from jai.schemas.bank_review import BankEvidenceKind, BankReviewEvidenceField
from jai.services.bank_business_matching import BusinessMatchIndex, EntryMatchFacts
from jai.services.bank_link_allocations import AllocationIndex
from jai.services.bank_link_candidates import BusinessRecord, record_key
from jai.services.bank_link_candidates import _record as record_from_projection

DAY = date(2026, 2, 1)


def _record(kind: BankBusinessLinkKind, number, name, amount, *,
            parent=None, currency="EUR", private=False):
    key = uuid4()
    return BusinessRecord(
        BankBusinessLinkTarget(
            kind=kind, id=key, number=number, label=name, date=DAY,
            amount=Decimal(amount), currency=currency,
            comparable_amount=Decimal(amount) if currency == "EUR" else None,
        ),
        key if kind == "INVOICE" else parent.target.id if parent else None,
        number, parent.target.number if parent else None, private,
        kind == "INVOICE" and Decimal(amount) > 0,
        party_name=name,
    )


def _facts(amount, delta, *fields: tuple[BankEvidenceKind, str], tx=None, blocked=False):
    booking = DAY + timedelta(days=delta) if delta is not None else None
    return EntryMatchFacts(
        entry=BankEntryRead(id=uuid4(), source_id=uuid4(), amount=Decimal(amount),
                            booking_date=booking),
        fields=[BankReviewEvidenceField(kind=field, value=value,
                                       location={"kind": "ROW", "row": 1})
                for field, value in fields],
        transaction_day=DAY + timedelta(days=tx) if tx is not None else None,
        blocked=blocked, deferred=False, conflicting_decision=False,
    )


@pytest.mark.parametrize(("booking", "transaction", "status", "gap"), [
    (7, None, "high_confidence", 7),
    (8, None, "needs_review", 8),
    (8, 7, "high_confidence", 7),
    (None, 0, "needs_review", 0),
])
def test_payment_uses_nearest_original_day_and_keeps_invoice_context(
    booking, transaction, status, gap,
):
    invoice = _record("INVOICE", "INV-001", "Client", "120")
    payment = _record("PAYMENT", "PAY-001", "Client", "120", parent=invoice)
    facts = _facts("120", booking, ("description", "Paid (INV-001)."), tx=transaction)
    index = BusinessMatchIndex(AllocationIndex([invoice, payment], []))
    item = index.assess([facts])[facts.entry.id]
    assert item.match.status == status
    candidate = next(candidate for candidate in item.candidates if candidate.kind == "PAYMENT")
    assert candidate.related_settlement_id == invoice.target.id
    assert candidate.date_gap == gap
    assert candidate.bank_date_kind == ("TRANSACTION" if transaction is not None else "BOOKING")
    assert "linked_invoice_reference" in candidate.reasons
    if status == "high_confidence":
        assert item.match.suggested == candidate
    assert next(candidate for candidate in item.candidates if candidate.kind == "INVOICE"
                ).payment_invoice_id == invoice.target.id


@pytest.mark.parametrize(("kind", "is_debit", "amount"), [
    ("PAYMENT", False, "10.00"),
    ("REFUND", True, "-10.00"),
])
def test_related_invoice_number_is_cleaned_for_display_but_matched_as_recorded(
    kind: BankBusinessLinkKind, is_debit: bool, amount: str,
):
    original_number = "SYN\u202e-123"
    invoice_id = uuid4()
    settlement = record_from_projection(kind, (
        uuid4(), original_number, "Synthetic", DAY, Decimal("10.00"), "EUR",
        invoice_id, is_debit, None, original_number, False, False,
    ))
    index = BusinessMatchIndex(AllocationIndex([settlement], []))
    facts = _facts(amount, 0, ("reference", original_number))

    [candidate] = index.candidates(facts)

    assert candidate.related_settlement_id == invoice_id
    assert candidate.match_sources == ["REFERENCE"]
    assert "linked_invoice_reference" in candidate.reasons
    assert settlement.invoice_number == original_number
    assert candidate.number == candidate.related_settlement_number == "SYN-123"


def test_longest_complete_purchase_reference_and_exact_party():
    short = _record("PURCHASE", "SUP-001", "Stone GmbH", "-120")
    long = _record("PURCHASE", "SUP-001 02", "Other GmbH", "-120")
    index = BusinessMatchIndex(AllocationIndex([short, long], []))
    a = _facts("-120", 3, ("description", "Pay sup-001 02."), ("party", "  Other   GMBH "))
    items = index.assess([a])[a.entry.id]
    assert items.match.suggested.id == long.target.id
    assert not next(item for item in items.candidates if item.id == short.target.id).match_sources
    b = _facts("-120", 3, ("description", "Pay SUP-0010."), ("party", "Stone"))
    items = index.assess([b])[b.entry.id]
    assert items.match.status == "needs_review" and items.match.suggested is None
    assert all(not candidate.match_sources for candidate in items.candidates)
    c = _facts("-120", 3, ("reference", "SUP-001 02"), ("party", "Stone GmbH"))
    items = index.assess([c])[c.entry.id]
    assert items.match.status == "needs_review"
    assert "party_mismatch" in next(item for item in items.candidates
                                    if item.id == long.target.id).reasons


def test_currency_direction_and_net_difference_keep_individual_review():
    purchase = _record("PURCHASE", "P-120", "Supplier", "-120")
    foreign = _record("PURCHASE", "P-USD", "Supplier", "-118", currency="USD")
    refund = _record("REFUND", "REF-118", "Buyer", "-118")
    private = _record("PURCHASE", "P-PRIVATE", "Supplier", "-118", private=True)
    index = BusinessMatchIndex(AllocationIndex([purchase, foreign, refund, private], []))
    debit = _facts("-118", 0, ("reference", "P-120"))
    foreign_row = _facts("-118", 0, ("reference", "P-USD"))
    private_row = _facts("-118", 0, ("reference", "P-PRIVATE"))
    supplier_return = _facts("118", 0, ("reference", "REF-118"))
    items = index.assess([debit, foreign_row, supplier_return, private_row])
    assert items[supplier_return.entry.id].match.status == "no_match"
    assert items[supplier_return.entry.id].candidates == []
    assert index.candidates(supplier_return, {record_key(refund)}) == []
    candidate = items[debit.entry.id].candidates[0]
    assert candidate.id == purchase.target.id and candidate.difference == Decimal("2.00")
    candidate = items[foreign_row.entry.id].candidates[0]
    assert candidate.id == foreign.target.id and candidate.difference is None
    assert "currency_not_comparable" in candidate.reasons
    assert items[private_row.entry.id].match.status == "needs_review"
    assert "private_purchase" in items[private_row.entry.id].candidates[0].reasons


@pytest.mark.parametrize(("amount", "difference", "status"), [
    ("119.999", "0.001", "needs_review"),
    ("120.001", "-0.001", "needs_review"),
    ("120.000", "0.000", "high_confidence"),
])
def test_payment_difference_preserves_three_decimal_places(amount, difference, status):
    payment = _record("PAYMENT", "P-500", "Synthetic", amount)
    index = BusinessMatchIndex(AllocationIndex([payment], []))
    facts = _facts("120.00", 1, ("reference", "P-500"))

    match = index.assess([facts])[facts.entry.id].match
    assert match.status == status
    assert match.suggested is not None
    assert match.suggested.difference == Decimal(difference)
    assert ("exact_amount" in match.suggested.reasons) == (Decimal(difference) == 0)
    assert ("amount_difference" in match.suggested.reasons) == (Decimal(difference) != 0)


def test_same_party_and_other_entries_are_competition():
    first = _record("PURCHASE", "P-1", "Supplier BV", "-120")
    second = _record("PURCHASE", "P-2", "Supplier BV", "-120")
    index = BusinessMatchIndex(AllocationIndex([first, second], []))
    left = _facts("-120", 2, ("creditor", "SUPPLIER BV"))
    right = _facts("-120", 3, ("reference", "P-2"))
    assessments = index.assess([left, right])
    assert "competing_targets" in assessments[left.entry.id].match.reasons
    assert assessments[left.entry.id].match.competing_entry_ids == [right.entry.id]
    assert assessments[right.entry.id].match.competing_entry_ids == [left.entry.id]
    assert not any(item.match.status == "high_confidence" for item in assessments.values())


def test_prior_payment_portions_reduce_settlement_capacity_and_expose_old_overlap():
    invoice = _record("INVOICE", "I-1", "Client", "120")
    first = _record("PAYMENT", "P-1", "Client", "90", parent=invoice)
    second = _record("PAYMENT", "P-2", "Client", "60", parent=invoice)
    entry = uuid4()
    partial = BankBusinessLinkAllocation(target=first.target, allocated_amount=Decimal("65"))
    index = AllocationIndex([invoice, first, second], [(entry, partial)])
    assert index.available(first) == Decimal("25")
    assert index.available(second) == Decimal("55")
    assert index.available(invoice) == 0
    assert index.available(first, exclude=entry) == Decimal("90")
    assert not index.historical_overlap(first)
    historical = BankBusinessLinkAllocation(target=invoice.target, allocated_amount=Decimal("20"))
    index.add(uuid4(), historical, invoice)
    assert index.historical_overlap(first)
    assert index.available(second) == 0
