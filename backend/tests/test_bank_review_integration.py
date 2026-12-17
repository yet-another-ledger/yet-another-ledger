"""Worklist filters over accepted bank postings, using the runtime RLS role."""

from dataclasses import replace
from datetime import date
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text, update
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    FEB,
    JAN,
    JAN_ROW,
    Movement,
    Statement,
    _camt,
    _get,
    _new_import,
    _pdf,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _setup

from jai.db import set_rls_company
from jai.models.bank_posting import BankPostedStatement
from jai.services.reporting.book_close_bank import read_entry_revisions

pytestmark = pytest.mark.integration
REVIEW = "/api/v1/bank/review"


async def test_worklist_pages_filters_and_annual_scope(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    await _setup(db_client)
    # January belongs in the worklist even though the book baseline is February.
    alpha = await _source(db_client, ALPHA, 115, date=FEB[0])
    bravo = await _source(db_client, BRAVO, 0)
    debit = replace(JAN_ROW, ref="synthetic-withdrawal", amount=-5, before=120, description="Debit")
    zero = replace(JAN_ROW, ref="synthetic-zero", amount=0, before=115, description="Zero")
    accepted = await _new_import(
        db_client,
        "xml",
        _camt(Statement("Pre-opening January", ALPHA, JAN, 100, (JAN_ROW, debit, zero))),
    )
    await _ready(db_client, accepted)
    unknown = Movement(
        "synthetic-pdf", "2026-02-02", "2026-02-02", "2026-02-01", 8, 0, "PDF activity"
    )
    await _ready(
        db_client,
        await _new_import(
            db_client,
            "pdf",
            _pdf(Statement("Unknown booking date", BRAVO, FEB, 0, (unknown,))),
        ),
    )
    future = Movement(
        "synthetic-next-year", "2027-01-01", "2027-01-01", "2026-12-31", 1, 115, "Next year"
    )
    await _ready(
        db_client,
        await _new_import(
            db_client,
            "xml",
            _camt(Statement("Next year", ALPHA, ("2027-01-01", "2027-01-31"), 115, (future,))),
        ),
    )

    all_rows = (await _get(db_client, REVIEW))["items"]
    assert len(all_rows) == 5
    assert [row["booking_date"] for row in all_rows] == [
        "2027-01-01",
        "2026-01-02",
        "2026-01-02",
        "2026-01-02",
        None,
    ]
    assert [row["id"] for row in all_rows[1:4]] == sorted(row["id"] for row in all_rows[1:4])
    for page in range(1, 5):
        snapshot = await _get(db_client, f"{REVIEW}?year=2026&page_size=1&page={page}")
        assert snapshot["counts"]["all"] == snapshot["total"] == 4
        assert snapshot["signed_total"] == "23.00"
        assert [row["id"] for row in snapshot["items"]] == [all_rows[page]["id"]]

    annual_ids = {
        row["id"]
        for row in (await _get(db_client, f"{REVIEW}?year=2026&view=unclassified"))["items"]
    }
    preview = await _get(db_client, "/api/v1/book-years/2026/preview")
    expected = {
        issue["source"]["id"]
        for issue in preview["issues"]
        if issue["code"] == "classification_unresolved"
    }
    assert annual_ids == expected
    assert len(expected) == 3
    assert (await _get(db_client, f"{REVIEW}?year=2026&view=unclassified"))["items"][0][
        "close_severity"
    ] == "blocker"
    assert (await _get(db_client, f"{REVIEW}?direction=zero"))["items"][0]["reasons"] == []
    assert (await _get(db_client, f"{REVIEW}?source_id={bravo}"))["items"] == [all_rows[-1]]

    result = await db_client.post(
        f"{REVIEW}/search",
        json={
            "year": 2026,
            "booking_from": JAN[0],
            "booking_to": JAN[1],
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["unknown_booking_dates_excluded"] == 1
    assert [row["id"] for row in result.json()["items"]] == [
        row["id"] for row in all_rows[1:4]
    ]

    result = await db_client.post(
        f"{REVIEW}/search",
        json={
            "source_id": alpha,
            "direction": "outflow",
            "text": " SYNTHETIC-WITHDRAWAL ",
            "amount_min": "5.00",
            "amount_max": "5.00",
        },
    )
    assert result.status_code == 200, result.text
    debit_row, = result.json()["items"]
    assert debit_row["description"] == "Debit"

    classification = await db_client.put(
        f"/api/v1/bank/entries/{debit_row['id']}/classification",
        json={"classification": "BUSINESS_PAYMENT", "expected_version": 0, "reason": "Synthetic"},
    )
    assert classification.status_code == 200, classification.text
    classified, = (await _get(db_client, f"{REVIEW}?year=2026&view=classified"))["items"]
    assert classified["id"] == debit_row["id"]
    assert classified["classification_version"] == 1
    assert classified["close_severity"] == "notice"
    assert classified["link_status"] == "unlinked"

    company = await _get(db_client, "/api/v1/company")
    entry_id = UUID(debit_row["id"])
    # asyncpg rejects more than 32767 bind parameters in a single statement.
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(company["id"]))
        decisions, links = await read_entry_revisions(
            session, {UUID(int=index) for index in range(32768)} | {entry_id},
        )
    assert set(decisions) == {entry_id}
    assert decisions[entry_id].version == 1
    assert not links

    for field in ({"amount_min": "50", "amount_max": "49"}, {"amount_min": "-0.01"}, {"page": 0}):
        assert (await db_client.post(f"{REVIEW}/search", json=field)).status_code == 422
    assert (await db_client.get(REVIEW, params={"text": "private"})).status_code == 422


async def test_worklist_cross_year_unknown_booking_date(
    db_client: AsyncClient, statement_storage, admin_session_maker,
):
    await _setup(db_client)
    start, end = "2026-12-20", "2027-01-10"
    await _source(db_client, ALPHA, 100, date=start)
    movement = Movement("cross-year", "2026-12-27", "2026-12-27", "2026-12-27", 10, 100, "Payment")
    path = await _new_import(
        db_client, "pdf",
        _pdf(Statement("December PDF", ALPHA, (start, "2026-12-31"), 100, (movement,))),
    )
    await _ready(db_client, path)
    # Current intake rejects this ambiguity. Simulate an existing posted
    # coverage span in the disposable test database to exercise both readers.
    async with admin_session_maker() as session:
        await session.execute(text(
            "ALTER TABLE bank_posted_statement DISABLE TRIGGER trg_bank_posted_statement_immutable"
        ))
        await session.execute(update(BankPostedStatement).where(
            BankPostedStatement.import_id == UUID(path.rsplit("/", 1)[-1]),
        ).values(coverage_end=date.fromisoformat(end)))
        await session.execute(text(
            "ALTER TABLE bank_posted_statement ENABLE TRIGGER trg_bank_posted_statement_immutable"
        ))
        await session.commit()

    all_rows = await _get(db_client, REVIEW)
    entry, = all_rows["items"]
    assert entry["booking_date"] is None
    for year in (2026, 2027):
        annual = await _get(db_client, f"{REVIEW}?year={year}&view=unclassified")
        row, = annual["items"]
        assert row["id"] == entry["id"]
        assert row["close_severity"] == "blocker"
        assert set(row["reasons"]) == {
            "classification_unresolved", "bank_cutoff_unresolved", "booking_date_unknown",
        }
        assert annual["counts"]["unclassified"] == annual["total"] == 1
        assert annual["signed_total"] == "10.00"

        preview = await _get(db_client, f"/api/v1/book-years/{year}/preview")
        for code in ("classification_unresolved", "bank_cutoff_unresolved"):
            issue, = [issue for issue in preview["issues"] if issue["code"] == code]
            assert issue["source"]["id"] == row["id"]
            assert issue["severity"] == "blocker"

        ranged = await db_client.post(f"{REVIEW}/search", json={
            "year": year, "view": "unclassified", "booking_from": start, "booking_to": end,
        })
        assert ranged.status_code == 200, ranged.text
        assert ranged.json()["unknown_booking_dates_excluded"] == 1
        assert ranged.json()["total"] == 0
        assert ranged.json()["items"] == []
