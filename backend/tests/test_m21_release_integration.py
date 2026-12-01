"""Reconcile a whole-file bank import with the book and tax history it supports."""

from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_integration import ENTRIES
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    Statement,
    _camt,
    _confirm,
    _new_import,
    _opening,
    _plan,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import (
    _book,
    _cells,
    _command,
    _common_annual_book_edits,
    _edit,
    _movement,
    _seed_common_annual_books,
)
from test_book_close_integration import _SUPPLEMENTS, _VERSIONS
from test_book_close_integration import clock as clock
from test_book_year_transitions_integration import _REOPEN, _close_year, _reopen_command
from test_expense_book_guard_integration import _purchase_input
from test_filing_integration import _DEDUCTION, _FILING, _amount, _preview_command, _request, _vat
from test_income_tax_integration import _read
from test_m12_refund_integration import _pay

from jai.db import set_rls_company
from jai.models.bank_posting import BankPostedStatement

pytestmark = pytest.mark.integration


async def _post_two_accounts(client: AsyncClient, statement: Statement) -> tuple[str, dict]:
    contribution, payout, drawing = statement.rows
    main = replace(
        statement, opening=800, rows=(replace(payout, before=800), replace(drawing, before=918))
    )
    reserve = Statement(
        "BOOK-2026-RESERVE",
        BRAVO,
        statement.period,
        200,
        (replace(contribution, before=200),),
    )
    primary = await _source(client, ALPHA, 800)
    secondary = await _source(client, BRAVO, 205)
    original = _camt(main, reserve)
    path = await _new_import(client, "xml", original)
    plan = await _plan(client, path)
    assert {group["source_id"]: group["state"] for group in plan["groups"]} == {
        primary: "VERIFIED",
        secondary: "BLOCKED",
    }

    before = _read(await client.get(ENTRIES))
    refused = _read(await _confirm(client, path, plan["review_version"]), 409)
    assert refused["detail"]["code"] == "BANK_IMPORT_POSTING_BLOCKED"
    assert _read(await client.get(ENTRIES)) == before
    assert (await client.get(f"{path}/original")).content == original

    _read(await _opening(client, secondary, reserve.opening, 1))
    result = await _ready(client, path)
    assert (result["new_entries"], result["linked_entries"]) == (3, 0)
    assert await _ready(client, path) == result
    ledger = _read(await client.get(ENTRIES))
    assert {row["source_id"]: row["balance"] for row in ledger["balances"]} == {
        primary: "898.00",
        secondary: "300.00",
    }
    assert len(ledger["entries"]) == 3
    return primary, result


async def test_whole_file_import_flows_through_frozen_book_and_filing_versions(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    annual = await _seed_common_annual_books(db_client, post_statement=_post_two_accounts)
    supplier = annual["supplier"]
    sheet = await _book(db_client)
    edits = _common_annual_book_edits(sheet, supplier["id"])
    _read(await db_client.put(_SUPPLEMENTS, json=_command(sheet, edits)))
    first = await _close_year(db_client, 2026)
    frozen = _read(await db_client.get(f"{_VERSIONS}/1"))
    payout_id = annual["entries"]["118.00"]
    original_entries = frozen["at_close_evidence"]["bank_entries"]
    assert {entry["entry_id"] for entry in original_entries} == set(annual["entries"].values())
    payout = next(entry for entry in original_entries if entry["entry_id"] == payout_id)
    assert (payout["accounting_year"], payout["classification"]) == (2026, "PLATFORM_SETTLEMENT")
    (observation,) = payout["observations"]
    assert observation["reviewed"]["import_id"] == annual["statement"]["import_id"]

    clock[0] += timedelta(days=14)
    later_original = _camt(
        Statement(
            "SUPPLEMENTAL-PROCESSOR-PAYOUT",
            ALPHA,
            ("2026-02-01", "2026-02-28"),
            800,
            (_movement("Processor payout", "2026-02-05", 118, 800),),
        )
    )
    ledger = _read(await db_client.get(ENTRIES))
    path = await _new_import(db_client, "xml", later_original)
    assert (await _plan(db_client, path))["evidence_only"]
    evidence = await _ready(db_client, path)
    assert (evidence["new_entries"], evidence["linked_entries"], evidence["evidence_years"]) == (
        0,
        1,
        [2026],
    )
    assert (await db_client.get(f"{path}/original")).content == later_original
    augmented = _read(await db_client.get(f"{_VERSIONS}/1"))
    (added,) = augmented["subsequent_evidence"]
    assert (added["kind"], added["import_id"]) == ("original", evidence["import_id"])
    assert augmented == {**frozen, "subsequent_evidence": [added]}
    assert _read(await db_client.get(ENTRIES)) == ledger
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(annual["company_id"]))
        posted = (await session.scalars(select(BankPostedStatement))).all()
        assert len(posted) == 2
        assert {str(group.import_id) for group in posted} == {annual["statement"]["import_id"]}

    await _pay(db_client, annual["unpaid"]["id"], "120", payment_date="2027-01-12")
    successor = await _book(db_client, 2027)
    assert successor["opening_basis"]["close_version_id"] == first["id"]
    assert _cells(successor, "opening")["trade_debtors"]["amount"] == "120.00"
    assert _cells(successor, "closing")["trade_debtors"]["amount"] == "0.00"
    vat = await _vat(db_client)
    filing = _read(await db_client.get(_FILING))
    command = await _preview_command(db_client, _request(filing, _amount(_DEDUCTION, "5")))
    filing_v1 = _read(await db_client.put(_FILING, json=command))

    purchase_path = f"/api/v1/expenses/{supplier['id']}"
    correction = {**_purchase_input(supplier), "net_amount": "40"}
    blocked = _read(await db_client.put(purchase_path, json=correction), 409)
    assert blocked["detail"]["code"] == "BOOK_YEAR_CLOSED"
    _read(await db_client.post(_REOPEN, json=_reopen_command(1, "Correct the supplier bill")))
    _read(await db_client.put(purchase_path, json=correction))
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "closing", "1758", "SYNTH-CORRECTED-EQUITY"),
        _edit("trade_creditors", "closing", "40", supplier["id"], basis="Corrected payable"),
    ]
    _read(await db_client.put(_SUPPLEMENTS, json=_command(sheet, edits)))
    second = await _close_year(db_client, 2026)
    reclosed = _read(await db_client.get(f"{_VERSIONS}/2"))
    assert second["id"] != first["id"]
    assert reclosed["at_close_evidence"]["bank_entries"] == original_entries
    previous = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert previous["worksheet"] == frozen["worksheet"]
    assert previous["at_close_evidence"] == frozen["at_close_evidence"]
    assert previous["subsequent_evidence"] == [added]
    comparison = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert comparison["bank_changes"] == comparison["account_changes"] == []

    for version, equity, liabilities, profit in (
        (previous, "1768.00", "30.00", "88.00"),
        (reclosed, "1758.00", "40.00", "78.00"),
    ):
        closing = version["worksheet"]["balance_sheet"]
        assert _cells(closing, "closing")["bank"]["amount"] == "1198.00"
        assert _cells(closing, "closing")["trade_debtors"]["amount"] == "120.00"
        assert closing["closing_totals"] == {
            "assets": "1798.00",
            "equity": equity,
            "liabilities": liabilities,
            "liabilities_and_equity": "1798.00",
            "difference": "0.00",
        }
        assert closing["equity_check"]["book_profit"] == profit

    filing = _read(await db_client.get(_FILING))
    assert filing["state"] == "pending_basis_review"
    command = await _preview_command(db_client, _request(filing, _amount(_DEDUCTION, "8")))
    filing_v2 = _read(await db_client.put(_FILING, json=command))
    for revision, book, amount in ((filing_v1, first, "5.00"), (filing_v2, second, "8.00")):
        saved = _read(await db_client.get(f"{_FILING}/revisions/{revision['version']}"))
        (row,) = (item for item in saved["after_inputs"] if item["row_id"] == _DEDUCTION)
        assert row["decision"]["amount"] == amount
        assert saved["basis"]["book_version"]["id"] == book["id"]
    assert await _vat(db_client) == vat
    assert _read(await db_client.get(f"{_VERSIONS}/2")) == reclosed
