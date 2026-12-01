"""Money and date proofs used to reconcile bank posting periods."""

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

from jai.schemas.bank import BankOpeningRead
from jai.schemas.bank_import import BankEvidenceLocation
from jai.schemas.bank_posting import BankPostingObservation, BankPostingResult
from jai.services.bank_posting_chain import Period, chain_issues, coverage_from_opening


def _observed(amount: str, booking_date: date | None) -> BankPostingObservation:
    return BankPostingObservation(
        import_id=uuid4(),
        review_version=1,
        statement_id=uuid4(),
        candidate_id=uuid4(),
        filename="synthetic.pdf",
        format="PDF",
        location=BankEvidenceLocation(kind="PAGE", page=1, row=3),
        amount=Decimal(amount),
        booking_date=booking_date,
        value_date=None,
        transaction_date=date(2025, 12, 31),
        balance_before=None,
        balance_after=None,
        description="Synthetic transfer",
        reference=None,
    )


def test_historical_confirmation_has_empty_evidence_detail() -> None:
    result = BankPostingResult.model_validate({
        "confirmation_id": str(uuid4()), "import_id": str(uuid4()),
        "review_version": 1, "confirmed_at": "2027-01-03T11:00:00Z",
        "new_entries": 0, "linked_entries": 1, "evidence_years": [2026],
        "groups": [{
            "statement_id": str(uuid4()), "source_id": str(uuid4()),
            "coverage_start": "2026-01-01", "coverage_end": "2026-01-31",
            "opening_balance": "1.00", "closing_balance": "2.00",
            "new_entries": 0, "linked_entries": 1,
        }],
    })
    group, = result.groups
    assert group.evidence_years == group.evidence_matches == []
    assert result.evidence_years == [2026] and result.linked_entries == 1


def test_precise_overlapping_balances_use_booking_amounts_to_the_cent() -> None:
    source_id, row_id = uuid4(), uuid4()
    start, booking, end = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 31)
    opening = BankOpeningRead(
        version=1,
        opening_date=start,
        balance=Decimal("900719925474099.01"),
        confirmed_at=datetime.now(UTC),
    )
    row = _observed("-0.02", booking)
    later = Period(
        uuid4(),
        source_id,
        booking,
        end,
        opening.balance,
        Decimal("900719925474098.99"),
        {row_id: row},
    )
    annual = Period(
        uuid4(),
        source_id,
        start,
        date(2026, 12, 31),
        opening.balance,
        Decimal("900719925474098.99"),
        {row_id: row},
    )
    assert chain_issues(annual, [later], opening) == []
    assert coverage_from_opening([later, annual], opening) == (
        date(2026, 12, 31),
        Decimal("900719925474098.99"),
    )

    wrong_later = Period(
        later.statement_id,
        source_id,
        booking,
        end,
        Decimal("900719925474099.00"),
        Decimal("900719925474098.98"),
        {row_id: row},
    )
    (issue,) = chain_issues(annual, [wrong_later], opening)
    assert issue.code == "BALANCE_CHAIN_CONFLICT"
    assert abs(issue.expected_balance - issue.reported_balance) == Decimal("0.01")


def test_unknown_booking_in_cross_year_pdf_needs_cutoff_evidence() -> None:
    source_id, row_id = uuid4(), uuid4()
    start, end = date(2025, 12, 30), date(2026, 1, 31)
    opening = BankOpeningRead(
        version=1,
        opening_date=start,
        balance=Decimal("50.00"),
        confirmed_at=datetime.now(UTC),
    )
    row = _observed("10.03", None)
    pdf = Period(
        uuid4(),
        source_id,
        start,
        end,
        opening.balance,
        Decimal("60.03"),
        {row_id: row},
    )
    assert [issue.code for issue in chain_issues(pdf, [], opening)] == ["UNRESOLVED_DATE"]
    match = Period(
        uuid4(),
        source_id,
        start,
        end,
        opening.balance,
        Decimal("60.03"),
        {row_id: _observed("10.03", date(2026, 1, 1))},
    )
    assert chain_issues(pdf, [match], opening) == []
