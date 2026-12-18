"""Verify owner capital and bank classifications through real bank imports and PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pyotp
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from test_bank_import_integration import statement_storage as statement_storage
from test_bank_integration import ENTRIES, _authenticate
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    FEB,
    JAN,
    Movement,
    Statement,
    _approve_csv,
    _camt,
    _csv,
    _get,
    _new_import,
    _pdf,
    _ready,
    _source,
)
from test_expense_bookkeeping_integration import _create_category, _create_expense, _setup_company

from jai.auth.backends import cookie_backend
from jai.db import set_rls_company
from jai.models.bank_owner import (
    BankClassificationRevision,
    BankOwnerMovement,
    BankOwnerMovementRevision,
)
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.models.company import Company
from jai.models.expense import Expense
from jai.models.user import User
from jai.services import book_guard
from jai.services.reporting import book_balance, book_close
from jai.services.reporting.book_close_snapshot import FrozenBooks

pytestmark = pytest.mark.integration

MOVEMENTS = "/api/v1/bank/owner-movements"
YEAR_TOTALS = f"{MOVEMENTS}?year=2026"
PROFIT_LOSS = "/api/v1/reports/profit-loss?from=2026-01-01&to=2026-12-31"
DEPOSIT = {
    "movement_date": "2026-02-14",
    "direction": "CONTRIBUTION",
    "amount": "120.00",
    "explanation": "Opening working funds.",
    "evidence": "Private account record, February row 3.",
}


def _classification(entry_id: str) -> str:
    return f"{ENTRIES}/{entry_id}/classification"


def _owner_history(entry_id: str, action: str) -> str:
    return f"{ENTRIES}/{entry_id}/owner-history/{action}"


async def _manual(client: AsyncClient, **changes: str | None) -> dict:
    response = await client.post(MOVEMENTS, json={**DEPOSIT, **changes})
    assert response.status_code == 201, response.text
    return response.json()["current"]


async def _classify(
    client: AsyncClient, entry_id: str, classification: str, **changes: object,
) -> Response:
    return await client.put(_classification(entry_id), json={
        "expected_version": 0,
        "classification": classification,
        "reason": "Reviewed against the synthetic statement.",
        **changes,
    })


async def _post_statement(client: AsyncClient, *statements: Statement) -> dict:
    path = await _new_import(client, "xml", _camt(*statements))
    return await _ready(client, path)


async def _wait_for_decision_writers(holder: AsyncSession, count: int) -> None:
    queued = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
    )
    async with asyncio.timeout(10):
        while (await holder.scalar(queued) or 0) < count:  # noqa: ASYNC110
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("bank_first", [False, True])
async def test_competing_bank_and_manual_writes_check_the_winning_transaction(
    db_client: AsyncClient, statement_storage, admin_session_maker, bank_first: bool,
) -> None:
    company_id, _ = await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 0)
    rows = (Movement("cash", "2026-02-14", "2026-02-14", "2026-02-13", 120, 0, "Owner cash"),)
    path = await _new_import(db_client, "csv", _csv(rows))
    await _approve_csv(db_client, path, source)
    assert (await _ready(db_client, path))["new_entries"] == 1
    ledger = await _get(db_client, ENTRIES)
    profit = await _get(db_client, PROFIT_LOSS)
    entry, = ledger["entries"]
    entry_id = entry["id"]
    before = await _get(db_client, _classification(entry_id))
    assert before["manual_candidates"] == [] and before["current"]["version"] == 0

    async def create() -> Response:
        return await db_client.post(MOVEMENTS, json={**DEPOSIT, "movement_date": "2026-02-13"})

    async def classify() -> Response:
        return await _classify(db_client, entry_id, "OWNER_CONTRIBUTION")

    first, second = (classify, create) if bank_first else (create, classify)
    async with admin_session_maker() as holder:
        await book_guard.begin_write(holder, company_id)
        async with asyncio.TaskGroup() as tasks:
            try:
                first_task = tasks.create_task(first())
                await _wait_for_decision_writers(holder, 1)
                second_task = tasks.create_task(second())
                await _wait_for_decision_writers(holder, 2)
            finally:
                await holder.rollback()

    winner, conflict = first_task.result(), second_task.result()
    assert conflict.status_code == 409, conflict.text
    detail = conflict.json()["detail"]
    assert detail["current_version"] == 0
    totals = await _get(db_client, YEAR_TOTALS)
    assert totals["contributions"] == "120.00"
    if bank_first:
        assert winner.status_code == 200, winner.text
        assert detail["code"] == "BANK_OWNER_BANK_CANDIDATES_CONFLICT"
        assert detail["bank_candidates"] == [{
            "entry_id": entry_id,
            "classification_version": 1,
            "movement_date": "2026-02-14",
            "matched_dates": [{"kind": "TRANSACTION", "date": "2026-02-13"}],
            "direction": "CONTRIBUTION",
            "amount": "120.00",
            "linked_manual_movement_id": None,
        }]
        assert await _get(db_client, _classification(entry_id)) == winner.json()
        assert [item["origin"] for item in totals["items"]] == ["BANK"]
    else:
        assert winner.status_code == 201, winner.text
        assert detail["code"] == "BANK_MANUAL_CANDIDATES_CONFLICT"
        manual = winner.json()["current"]
        assert await _get(db_client, _classification(entry_id)) == {
            **before, "manual_candidates": [manual],
        }
        assert totals["items"] == [manual]
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, PROFIT_LOSS) == profit


@pytest.mark.parametrize(
    ("previous", "direction", "amount", "total"),
    [
        ("BUSINESS_PAYMENT", "CONTRIBUTION", 120, "contributions"),
        ("PRIVATE_REIMBURSEMENT", "DRAWING", -120, "drawings"),
    ],
)
async def test_manual_link_corrects_existing_classification_with_one_owner_fact(
    db_client: AsyncClient, statement_storage,
    previous: str, direction: str, amount: int, total: str,
) -> None:
    _, actor = await _authenticate(db_client)
    opening = 120
    await _source(db_client, ALPHA, opening, date="2026-02-01")
    rows = (Movement("cash", "2026-02-14", "2026-02-13", "2026-02-12", amount, opening, "Cash"),)
    await _post_statement(db_client, Statement("February cash", ALPHA, FEB, opening, rows))
    ledger = await _get(db_client, ENTRIES)
    profit = await _get(db_client, PROFIT_LOSS)
    entry, = ledger["entries"]
    entry_id = entry["id"]
    classified = await _classify(db_client, entry_id, previous)
    assert classified.status_code == 200, classified.text

    manual = await _manual(db_client, direction=direction, movement_date="2026-02-12")
    review = await _get(db_client, _classification(entry_id))
    assert review["manual_candidates"] == [manual]
    owner_classification = f"OWNER_{direction}"
    conflict = await _classify(db_client, entry_id, owner_classification, expected_version=1)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "BANK_MANUAL_CANDIDATES_CONFLICT"
    assert conflict.json()["detail"]["current_version"] == 1
    assert await _get(db_client, _classification(entry_id)) == review

    reason = "Correct the earlier decision after reviewing private-account evidence."
    linked = await db_client.post(_owner_history(entry_id, "link"), json={
        "expected_version": 1,
        "manual_movement_id": manual["id"],
        "expected_movement_version": 1,
        "reason": reason,
    })
    assert linked.status_code == 200, linked.text
    decision = linked.json()
    prior, correction = decision["history"]
    assert prior == review["current"]
    assert correction == decision["current"]
    assert (correction["action"], correction["classification"]) == (
        "LINK_MANUAL", owner_classification,
    )
    assert (correction["version"], correction["reason"], correction["actor_id"]) == (
        2, reason, str(actor),
    )
    assert correction["recognized_date"] == "2026-02-14"
    assert decision["observations"] == review["observations"]
    assert decision["manual_candidates"] == []
    totals = await _get(db_client, YEAR_TOTALS)
    assert totals[total] == "120.00" and totals["items"] == [decision["linked_manual_movement"]]
    assert totals["items"][0]["movement_date"] == "2026-02-12"
    manual_history = await _get(db_client, f"{MOVEMENTS}/{manual['id']}")
    assert [revision["action"] for revision in manual_history["history"]] == ["CREATE", "LINK"]
    assert manual_history["history"][-1]["reason"] == reason
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, PROFIT_LOSS) == profit


async def test_distinct_manual_confirmation_requires_the_exact_current_candidates(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 0, date="2026-02-01")
    rows = (Movement("cash", "2026-02-14", "2026-02-14", "2026-02-14", 120, 0, "Owner cash"),)
    await _post_statement(db_client, Statement("February cash", ALPHA, FEB, 0, rows))
    ledger = await _get(db_client, ENTRIES)
    profit = await _get(db_client, PROFIT_LOSS)
    entry, = ledger["entries"]
    entry_id = entry["id"]
    first = await _manual(db_client)
    first_id = first["id"]
    initial = await _get(db_client, _classification(entry_id))
    assert initial["manual_candidates"] == [first]
    second = await _manual(db_client, explanation="Another equal manual contribution.")
    second_id = second["id"]

    async def reject(versions: dict[str, int], candidates: list[dict]) -> None:
        conflict = await _classify(
            db_client, entry_id, "OWNER_CONTRIBUTION", distinct_manual_versions=versions,
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["code"] == "BANK_MANUAL_CANDIDATES_CONFLICT"
        latest = await _get(db_client, _classification(entry_id))
        assert latest["current"] == initial["current"] and latest["history"] == []
        assert sorted(latest["manual_candidates"], key=lambda item: item["id"]) == sorted(
            candidates, key=lambda item: item["id"],
        )

    await reject({first_id: 1}, [first, second])
    revised = await db_client.patch(f"{MOVEMENTS}/{first_id}", json={
        **DEPOSIT, "expected_version": 1, "reason": "Clarify the evidence summary.",
    })
    assert revised.status_code == 200, revised.text
    await reject({first_id: 1, second_id: 1}, [revised.json()["current"], second])
    voided = await db_client.post(f"{MOVEMENTS}/{second_id}/void", json={
        "expected_version": 1, "reason": "Discard the separate candidate.",
    })
    assert voided.status_code == 200, voided.text
    await reject({first_id: 2, second_id: 1}, [revised.json()["current"]])

    saved = await _classify(
        db_client, entry_id, "OWNER_CONTRIBUTION", distinct_manual_versions={first_id: 2},
        reason="Confirmed two separate deposits from different accounts.",
    )
    assert saved.status_code == 200, saved.text
    committed, = saved.json()["history"]
    assert committed["version"] == 1 and committed["manual_movement_id"] is None
    assert committed["reason"] == "Confirmed two separate deposits from different accounts."
    totals = await _get(db_client, YEAR_TOTALS)
    assert totals["contributions"] == "240.00"
    assert {item["origin"] for item in totals["items"]} == {"MANUAL", "BANK"}
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, PROFIT_LOSS) == profit


async def test_historical_link_unlink_relink_preserves_one_owner_fact_and_bank_basis(
    db_client: AsyncClient, statement_storage, admin_session_maker,
) -> None:
    _, actor = await _authenticate(db_client)
    source_id = await _source(db_client, ALPHA, 120, date="2026-03-01")
    empty = {
        "year": 2026, "items": [], "contributions": "0.00",
        "contribution_currency": "EUR", "drawings": "0.00",
    }
    assert await _get(db_client, YEAR_TOTALS) == empty
    manual = await _manual(db_client)
    manual_id = manual["id"]
    assert manual["origin"] == "MANUAL" and manual["bank_entry_id"] is None
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "120.00"

    rows = (
        Movement("actual-owner", "2026-02-14", "2026-02-13", "2026-02-12", 120, 0, "Owner cash"),
        Movement(
            "other-receipt", "2026-02-14", "2026-02-14", "2026-02-14", 120, 120, "Other funds",
        ),
        Movement("bank-out", "2026-02-20", "2026-02-20", "2026-02-20", -120, 240, "Other out"),
    )
    receipt = await _post_statement(
        db_client, Statement("Historical February", ALPHA, FEB, 0, rows),
    )
    assert receipt["new_entries"] == 3
    ledger = await _get(db_client, ENTRIES)
    balance, = ledger["balances"]
    assert balance["source_id"] == source_id
    assert balance["balance"] == "120.00" and balance["balance_as_of"] == "2026-03-01"
    entries = {entry["description"]: entry["id"] for entry in ledger["entries"]}
    wrong, correct = entries["Other funds"], entries["Owner cash"]
    details = await _get(db_client, _classification(correct))
    assert details["bank_effect"] == "PRE_OPENING"
    assert details["current"]["version"] == 0 and details["history"] == []
    assert details["manual_candidates"] == [manual]
    evidence, = details["observations"]
    observation = evidence["reviewed"]
    assert observation["location"]["kind"] == "XML" and observation["filename"] == "statement.xml"
    assert observation["booking_date"] == "2026-02-14"
    assert observation["value_date"] == "2026-02-13"
    assert observation["transaction_date"] == "2026-02-12"
    assert evidence["original"]["location"] == observation["location"]

    link_body = {
        "expected_version": 0,
        "expected_movement_version": 1,
        "manual_movement_id": manual_id,
        "reason": "Reviewed the same amount and booking day.",
    }
    linked = await db_client.post(_owner_history(wrong, "link"), json=link_body)
    assert linked.status_code == 200, linked.text
    linked_details = linked.json()
    assert linked_details["current"]["classification"] == "OWNER_CONTRIBUTION"
    assert linked_details["current"]["opening_version"] == 1
    assert linked_details["current"]["actor_id"] == str(actor)
    assert linked_details["linked_manual_movement"]["bank_effect"] == "PRE_OPENING"
    totals = await _get(db_client, YEAR_TOTALS)
    assert totals["items"] == [linked_details["linked_manual_movement"]]
    assert totals["contributions"] == "120.00" and totals["drawings"] == "0.00"
    assert await _get(db_client, ENTRIES) == ledger

    blocked = await db_client.post(_owner_history(correct, "link"), json={
        **link_body, "expected_movement_version": 2,
    })
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "BANK_MANUAL_HISTORY_LINK_CONFLICT"
    assert (await _get(db_client, _classification(correct)))["manual_candidates"] == []
    duplicate = await db_client.post(_owner_history(wrong, "link"), json=link_body)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["current_version"] == 1

    undone = await db_client.post(_owner_history(wrong, "unlink"), json={
        "expected_version": 1,
        "expected_movement_version": 2,
        "reason": "Identify the other receipt as unrelated and review again.",
    })
    assert undone.status_code == 200, undone.text
    undo = undone.json()
    assert undo["current"]["classification"] == "UNCLASSIFIED"
    assert undo["current"]["version"] == 2
    assert undo["linked_manual_movement"] is None
    assert [row["action"] for row in undo["history"]] == ["LINK_MANUAL", "UNLINK_MANUAL"]
    assert undo["history"][0] == linked_details["current"]
    assert undo["history"][1]["actor_id"] == str(actor)
    assert undo["manual_candidates"] == [{**manual, "version": 3}]
    assert (await _get(db_client, _classification(correct)))["manual_candidates"] == [
        {**manual, "version": 3},
    ]
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "120.00"
    assert await _get(db_client, ENTRIES) == ledger

    relinked = await db_client.post(_owner_history(correct, "link"), json={
        **link_body, "expected_movement_version": 3, "reason": "Confirmed the original evidence.",
    })
    assert relinked.status_code == 200, relinked.text
    detail = await _get(db_client, f"{MOVEMENTS}/{manual_id}")
    assert detail["current"]["bank_entry_id"] == correct and detail["current"]["version"] == 4
    assert [row["action"] for row in detail["history"]] == ["CREATE", "LINK", "UNLINK", "LINK"]
    assert detail["history"][1]["bank_entry_id"] == wrong
    assert detail["history"][2]["bank_entry_id"] is None
    assert all(row["actor_id"] == str(actor) for row in detail["history"])
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "120.00"
    assert await _get(db_client, f"{MOVEMENTS}?year=2025") == {**empty, "year": 2025}
    assert await _get(db_client, ENTRIES) == ledger
    async with admin_session_maker() as session:
        with pytest.raises(DBAPIError, match="bank_classification_revision is append-only"):
            await session.execute(text("UPDATE bank_classification_revision SET reason = reason"))


async def test_transfer_private_reimbursement_and_ordinary_classifications_do_not_post_funds(
    db_client: AsyncClient, statement_storage, admin_session_maker,
) -> None:
    await _authenticate(db_client)
    seeds = await _setup_company(db_client)
    category = await _create_category(db_client)
    expense = await _create_expense(
        db_client,
        category_id=category["id"],
        vat_treatment_id=seeds["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"],
        vat_rate_id=seeds["rates"]["NL standard (21%)"]["id"],
        net_amount="40.00",
        vat_amount="0.00",
        expense_date="2026-01-09",
        paid_by="PRIVATE",
        include_in_pl=True,
    )
    profit = await _get(db_client, PROFIT_LOSS)
    assert Decimal(profit["expense_actual"]) == 40
    assert (await _get(db_client, YEAR_TOTALS))["items"] == []
    alpha = await _source(db_client, ALPHA, 120)
    bravo = await _source(db_client, BRAVO, 0)
    alpha_rows = (
        Movement("drop", "2026-01-07", "2026-01-07", "2026-01-07", -35, 120, "To own Bravo"),
        Movement(
            "repay", "2026-01-15", "2026-01-15", "2026-01-15", -40, 85, "Private reimbursement",
        ),
        Movement("vendor", "2026-01-17", "2026-01-17", "2026-01-17", -20, 45, "Supplier payout"),
        Movement(
            "processor", "2026-01-22", "2026-01-22", "2026-01-22", 118, 25, "PSP net settlement",
        ),
    )
    bravo_rows = (
        Movement("incoming", "2026-01-08", "2026-01-08", "2026-01-07", 35, 0, "From own Alpha"),
    )
    result = await _post_statement(
        db_client,
        Statement("January Alpha", ALPHA, JAN, 120, alpha_rows),
        Statement("January Bravo", BRAVO, JAN, 0, bravo_rows),
    )
    assert result["new_entries"] == 5
    ledger = await _get(db_client, ENTRIES)
    assert {row["source_id"]: Decimal(row["balance"]) for row in ledger["balances"]} == {
        alpha: Decimal(143), bravo: Decimal(35),
    }
    entries = {entry["description"]: entry["id"] for entry in ledger["entries"]}
    debit, credit = entries["To own Bravo"], entries["From own Alpha"]
    detail = await _get(db_client, _classification(debit))
    assert [(item["entry"]["id"], item["version"]) for item in detail["transfer_candidates"]] == [
        (credit, 0),
    ]
    invalid = await _classify(
        db_client, debit, "INTERNAL_TRANSFER",
        counterpart_entry_id=entries["Supplier payout"], expected_counterpart_version=0,
    )
    assert invalid.status_code == 409
    assert invalid.json()["detail"]["code"] == "BANK_TRANSFER_MISMATCH"
    transfer = await _classify(
        db_client, debit, "INTERNAL_TRANSFER",
        counterpart_entry_id=credit, expected_counterpart_version=0,
    )
    assert transfer.status_code == 200, transfer.text
    outgoing = transfer.json()
    incoming = await _get(db_client, _classification(credit))
    for own, opposite, detail in ((debit, credit, outgoing), (credit, debit, incoming)):
        assert detail["entry"]["id"] == own
        assert detail["current"]["counterpart_entry_id"] == opposite
        assert detail["transfer_counterpart"]["entry"]["id"] == opposite
        assert detail["current"]["classification"] == "INTERNAL_TRANSFER"
        assert detail["current"]["version"] == 1
    assert outgoing["current"]["changed_at"] == incoming["current"]["changed_at"]
    assert Decimal(outgoing["entry"]["amount"]) + Decimal(incoming["entry"]["amount"]) == 0

    for label, classification in (
        ("Private reimbursement", "PRIVATE_REIMBURSEMENT"),
        ("Supplier payout", "BUSINESS_PAYMENT"),
        ("PSP net settlement", "PLATFORM_SETTLEMENT"),
    ):
        response = await _classify(db_client, entries[label], classification)
        assert response.status_code == 200, response.text
        assert response.json()["current"]["classification"] == classification
    assert (await _get(db_client, YEAR_TOTALS))["items"] == []
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, PROFIT_LOSS) == profit
    assert await _get(db_client, f"/api/v1/expenses/{expense['id']}") == expense
    async with admin_session_maker() as session:
        assert len((await session.scalars(select(Expense))).all()) == 1

    manual = await _manual(db_client, amount="35.00", movement_date="2026-01-07")
    assert (await _get(db_client, _classification(credit)))["manual_candidates"] == []
    blocked_link = await db_client.post(_owner_history(credit, "link"), json={
        "expected_version": 1,
        "expected_movement_version": 1,
        "manual_movement_id": manual["id"],
        "reason": "Cannot skip undoing the existing transfer pair.",
    })
    assert blocked_link.status_code == 409
    assert blocked_link.json()["detail"]["code"] == "BANK_MANUAL_HISTORY_LINK_CONFLICT"
    blocked_classification = await _classify(
        db_client, credit, "OWNER_CONTRIBUTION", expected_version=1,
        distinct_manual_versions={manual["id"]: 1},
    )
    assert blocked_classification.status_code == 409
    assert blocked_classification.json()["detail"]["code"] == "BANK_TRANSFER_LINK_CONFLICT"
    assert await _get(db_client, _classification(debit)) == outgoing
    assert await _get(db_client, _classification(credit)) == incoming

    stale_undo = await _classify(
        db_client, debit, "UNCLASSIFIED", expected_version=1, expected_counterpart_version=0,
    )
    assert stale_undo.status_code == 409
    assert stale_undo.json()["detail"]["current_counterpart_version"] == 1
    undo = await _classify(
        db_client, debit, "UNCLASSIFIED", expected_version=1, expected_counterpart_version=1,
    )
    assert undo.status_code == 200, undo.text
    for entry_id in debit, credit:
        decision = await _get(db_client, _classification(entry_id))
        assert decision["current"]["classification"] == "UNCLASSIFIED"
        assert decision["transfer_counterpart"] is None
        assert [row["classification"] for row in decision["history"]] == [
            "INTERNAL_TRANSFER", "UNCLASSIFIED",
        ]
    assert (await _get(db_client, _classification(credit)))["manual_candidates"] == [manual]
    assert await _get(db_client, ENTRIES) == ledger


async def test_csv_owner_classification_manual_versions_and_mismatch_checks(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 180)
    rows = (
        Movement("draw", "2026-02-14", "2026-02-14", "2026-02-13", -120, 180, "Private drawing"),
        Movement("credit", "2026-02-16", "2026-02-16", "2026-02-16", 50, 60, "Cash contribution"),
    )
    original_file = _csv(rows)
    path = await _new_import(db_client, "csv", original_file)
    approved = await _approve_csv(db_client, path, source)
    group, = approved["statements"]
    drawing_review = next(row for row in group["candidates"] if row["amount"] == "-120.00")
    edited = await db_client.patch(f"{path}/review", json={
        "expected_review_version": approved["review_version"],
        "reason": "Add synthetic accounting context during review.",
        "statements": [{"id": group["id"], "candidates": [{
            "id": drawing_review["id"],
            "description": "Reviewed private drawing",
            "reference": "REVIEW_NOTE_ONLY",
        }]}],
    })
    assert edited.status_code == 200, edited.text
    assert (await _ready(db_client, path))["new_entries"] == 2
    downloaded = await db_client.get(f"{path}/original")
    assert downloaded.status_code == 200 and downloaded.content == original_file
    ledger = await _get(db_client, ENTRIES)
    entries = {row["description"]: row["id"] for row in ledger["entries"]}
    drawing_id = entries["Reviewed private drawing"]
    original = await _manual(db_client, direction="DRAWING", amount="100.00")
    movement_id = original["id"]
    manual_path = f"{MOVEMENTS}/{movement_id}"
    link = _owner_history(drawing_id, "link")
    base = {
        "expected_version": 0,
        "manual_movement_id": movement_id,
        "expected_movement_version": 1,
        "reason": "Review synthetic cash drawing.",
    }
    wrong_amount = await db_client.post(link, json=base)
    assert wrong_amount.status_code == 409
    assert wrong_amount.json()["detail"]["code"] == "BANK_MANUAL_HISTORY_MISMATCH"

    revision = {
        **DEPOSIT,
        "expected_version": 1,
        "reason": "Correct the manual amount and verify the banking date.",
        "movement_date": "2026-02-12",
        "direction": "DRAWING",
    }
    updated = await db_client.patch(manual_path, json=revision)
    assert updated.status_code == 200, updated.text
    assert updated.json()["current"]["version"] == 2
    wrong_date = await db_client.post(link, json={**base, "expected_movement_version": 2})
    assert wrong_date.status_code == 409
    assert wrong_date.json()["detail"]["code"] == "BANK_MANUAL_HISTORY_MISMATCH"
    revision = {**revision, "movement_date": "2026-02-13", "expected_version": 2}
    corrected = await db_client.patch(manual_path, json=revision)
    assert corrected.status_code == 200, corrected.text
    stale = await db_client.post(link, json={**base, "expected_movement_version": 2})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "BANK_OWNER_MOVEMENT_VERSION_CONFLICT"
    assert stale.json()["detail"]["current_movement_version"] == 3

    detail = await _get(db_client, _classification(drawing_id))
    assert detail["manual_candidates"] == [corrected.json()["current"]]
    row, = detail["observations"]
    assert row["reviewed"]["location"] == row["original"]["location"]
    assert row["original"]["location"] == {"kind": "ROW", "row": 3, "page": None, "xml_path": None}
    assert row["original"]["description"] == "Private drawing"
    assert row["original"]["reference"] is None
    assert row["reviewed"]["description"] == "Reviewed private drawing"
    assert row["reviewed"]["reference"] == "REVIEW_NOTE_ONLY"
    assert {(pair["kind"], pair["date"]) for pair in detail["manual_link_dates"]} == {
        ("BOOKING", "2026-02-14"), ("VALUE", "2026-02-14"), ("TRANSACTION", "2026-02-13"),
    }
    invalid = await _classify(db_client, drawing_id, "OWNER_CONTRIBUTION")
    assert invalid.status_code == 409
    assert invalid.json()["detail"]["code"] == "BANK_CLASSIFICATION_MISMATCH"
    linked = await db_client.post(link, json={**base, "expected_movement_version": 3})
    assert linked.status_code == 200, linked.text
    assert linked.json()["linked_manual_movement"]["bank_effect"] == "BOOKED"
    assert linked.json()["linked_manual_movement"]["movement_date"] == "2026-02-13"
    assert linked.json()["current"]["recognized_date"] == "2026-02-14"
    assert (await db_client.post(f"{manual_path}/void", json={
        "expected_version": 4, "reason": "Would break evidence association.",
    })).status_code == 409
    linked_revision = await db_client.patch(manual_path, json={
        **revision, "expected_version": 4, "amount": "121.00",
    })
    assert linked_revision.status_code == 409
    assert linked_revision.json()["detail"]["code"] == "BANK_MANUAL_HISTORY_LINK_CONFLICT"

    credit = await _classify(db_client, entries["Cash contribution"], "OWNER_CONTRIBUTION")
    assert credit.status_code == 200, credit.text
    totals = await _get(db_client, YEAR_TOTALS)
    assert (totals["contributions"], totals["drawings"]) == ("50.00", "120.00")
    assert {item["origin"] for item in totals["items"]} == {"MANUAL", "BANK"}
    assert await _get(db_client, ENTRIES) == ledger

    unlinked = await db_client.post(_owner_history(drawing_id, "unlink"), json={
        "expected_version": 1, "expected_movement_version": 4, "reason": "Recheck manual receipt.",
    })
    assert unlinked.status_code == 200, unlinked.text
    voided = await db_client.post(f"{manual_path}/void", json={
        "expected_version": 5, "reason": "Manual claim was withdrawn.",
    })
    assert voided.status_code == 200, voided.text
    assert voided.json()["current"]["status"] == "VOID"
    active = await _get(db_client, YEAR_TOTALS)
    assert active["drawings"] == "0.00" and len(active["items"]) == 1
    history = await _get(db_client, f"{YEAR_TOTALS}&include_voided=true")
    assert history == {**active, "items": [*active["items"], voided.json()["current"]]}
    assert await _get(db_client, manual_path) == voided.json()
    assert voided.json()["history"][-1]["reason"] == "Manual claim was withdrawn."
    void_revision = await db_client.patch(manual_path, json={
        **revision, "expected_version": 6, "amount": "121.00",
    })
    assert void_revision.status_code == 409
    assert void_revision.json()["detail"]["code"] == "BANK_OWNER_MOVEMENT_INACTIVE"


@pytest.mark.parametrize("manual_date", ["2025-12-31", "2026-01-01"])
async def test_camt_link_preserves_manual_year_and_uses_bank_booking_for_opening_effect(
    db_client: AsyncClient, statement_storage, manual_date: str,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 1000, date="2026-01-01")
    manual = await _manual(db_client, movement_date=manual_date)
    await _post_statement(db_client, Statement("January capital", ALPHA, JAN, 1000, (
        Movement("deposit", "2026-01-02", "2026-01-01", "2025-12-31", 120, 1000, "Owner"),
    )))
    ledger = await _get(db_client, ENTRIES)
    entry, = ledger["entries"]
    detail = await _get(db_client, _classification(entry["id"]))
    assert detail["manual_candidates"] == [manual]
    assert detail["manual_link_dates"] == [
        {"kind": "BOOKING", "date": "2026-01-02"},
        {"kind": "VALUE", "date": "2026-01-01"},
        {"kind": "TRANSACTION", "date": "2025-12-31"},
    ]
    classified = await _classify(
        db_client, entry["id"], "OWNER_CONTRIBUTION",
        distinct_manual_versions={manual["id"]: manual["version"]},
        reason="Initially treated the posted deposit as a separate contribution.",
    )
    assert classified.status_code == 200, classified.text
    linked = await db_client.post(_owner_history(entry["id"], "link"), json={
        "expected_version": 1,
        "expected_movement_version": 1,
        "manual_movement_id": manual["id"],
        "reason": "Match the posted cash to the bank's separate dates.",
    })
    assert linked.status_code == 200, linked.text
    assert linked.json()["current"]["recognized_date"] == "2026-01-02"
    assert linked.json()["bank_effect"] == "BOOKED"
    recorded = await _get(db_client, f"{MOVEMENTS}/{manual['id']}")
    assert recorded["current"]["movement_date"] == manual_date
    assert recorded["current"]["bank_effect"] == recorded["history"][-1]["bank_effect"] == "BOOKED"
    year = manual_date[:4]
    other_year = "2025" if year == "2026" else "2026"
    included = await _get(db_client, f"{MOVEMENTS}?year={year}")
    assert included["items"] == [recorded["current"]] and included["contributions"] == "120.00"
    excluded = await _get(db_client, f"{MOVEMENTS}?year={other_year}")
    assert excluded["items"] == [] and excluded["contributions"] == "0.00"
    assert await _get(db_client, ENTRIES) == ledger


async def test_manual_create_replay_is_durable_and_preserves_independent_equal_movements(
    db_client: AsyncClient,
) -> None:
    await _authenticate(db_client)
    first = {**DEPOSIT, "client_submission_id": str(uuid4())}
    original = await db_client.post(MOVEMENTS, json=first)
    assert original.status_code == 201, original.text
    replay = await db_client.post(MOVEMENTS, json={**first, "amount": "120.0"})
    assert replay.status_code == 201 and replay.json() == original.json()
    movement_id = original.json()["current"]["id"]
    conflict = await db_client.post(MOVEMENTS, json={**first, "amount": "121.00"})
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == {
        "code": "BANK_OWNER_SUBMISSION_CONFLICT",
        "current_movement_id": movement_id,
        "current_movement_version": 1,
        "current_version": 1,
        "current_counterpart_version": None,
    }
    second = {**first, "client_submission_id": str(uuid4())}
    concurrent = await asyncio.gather(
        db_client.post(MOVEMENTS, json=second), db_client.post(MOVEMENTS, json=second),
    )
    assert [response.status_code for response in concurrent] == [201, 201]
    assert concurrent[0].json() == concurrent[1].json()
    second_id = concurrent[0].json()["current"]["id"]
    assert second_id != movement_id
    totals = await _get(db_client, YEAR_TOTALS)
    assert {item["id"] for item in totals["items"]} == {movement_id, second_id}
    assert totals["contributions"] == "240.00"

    voided = await db_client.post(f"{MOVEMENTS}/{movement_id}/void", json={
        "expected_version": 1, "reason": "Test retained submission after voiding.",
    })
    assert voided.status_code == 200, voided.text
    replay = await db_client.post(MOVEMENTS, json=first)
    assert replay.status_code == 201 and replay.json() == voided.json()
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "120.00"


async def test_manual_create_requires_exact_bank_candidates_and_keeps_successful_replay(
    db_client: AsyncClient, statement_storage,
) -> None:
    _, actor = await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 0)
    rows = (
        Movement("cash-one", "2026-02-14", "2026-02-14", "2026-02-13", 73, 0, "First cash"),
        Movement("cash-two", "2026-02-14", "2026-02-14", "2026-02-13", 73, 73, "Second cash"),
    )
    original_file = _csv(rows)
    path = await _new_import(db_client, "csv", original_file)
    await _approve_csv(db_client, path, source)
    assert (await _ready(db_client, path))["new_entries"] == 2
    ledger = await _get(db_client, ENTRIES)
    profit = await _get(db_client, PROFIT_LOSS)
    ids = {entry["description"]: entry["id"] for entry in ledger["entries"]}
    first, second = ids["First cash"], ids["Second cash"]
    classified = await _classify(db_client, first, "OWNER_CONTRIBUTION")
    assert classified.status_code == 200, classified.text

    draft = {
        **DEPOSIT, "amount": "73.00", "client_submission_id": str(uuid4()),
        "explanation": "A separate contribution paid in cash.",
    }

    async def reject(expected: dict[str, int], **changes: object) -> list[dict]:
        attempted = await db_client.post(MOVEMENTS, json={**draft, **changes})
        assert attempted.status_code == 409, attempted.text
        detail = attempted.json()["detail"]
        assert detail["code"] == "BANK_OWNER_BANK_CANDIDATES_CONFLICT"
        assert detail["current_version"] == 0
        assert detail["current_movement_version"] is None
        candidates = detail["bank_candidates"]
        assert {row["entry_id"]: row["classification_version"] for row in candidates} == expected
        return candidates

    assert await reject({first: 1}) == [{
        "entry_id": first,
        "classification_version": 1,
        "movement_date": "2026-02-14",
        "matched_dates": [
            {"kind": "BOOKING", "date": "2026-02-14"},
            {"kind": "VALUE", "date": "2026-02-14"},
        ],
        "direction": "CONTRIBUTION",
        "amount": "73.00",
        "linked_manual_movement_id": None,
    }]
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "73.00"
    assert (await _classify(db_client, second, "OWNER_CONTRIBUTION")).status_code == 200
    await reject({first: 1, second: 1}, distinct_bank_versions={first: 1})
    updated = await _classify(
        db_client, first, "OWNER_CONTRIBUTION", expected_version=1, reason="Verified again.",
    )
    assert updated.status_code == 200, updated.text
    current_versions = {first: 2, second: 1}
    await reject(current_versions, distinct_bank_versions={first: 1, second: 1})
    await reject(current_versions, distinct_bank_versions={**current_versions, str(uuid4()): 1})
    confirmed = {**draft, "distinct_bank_versions": current_versions}
    accepted = await db_client.post(MOVEMENTS, json=confirmed)
    assert accepted.status_code == 201, accepted.text
    manual = accepted.json()
    manual_id = manual["current"]["id"]
    assert [row["action"] for row in manual["history"]] == ["CREATE"]
    totals = await _get(db_client, YEAR_TOTALS)
    assert totals["contributions"] == "219.00"
    assert {item["id"] for item in totals["items"]} == {first, second, manual_id}

    edited = await db_client.patch(f"{MOVEMENTS}/{manual_id}", json={
        **DEPOSIT, "amount": "73.00", "expected_version": 1, "reason": "Improve the audit note.",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["history"][0] == manual["history"][0]
    assert (await _classify(db_client, second, "BUSINESS_PAYMENT", expected_version=1)).is_success
    replay = await db_client.post(MOVEMENTS, json=confirmed)
    assert replay.status_code == 201 and replay.json() == edited.json()
    replay_without_candidate_map = await db_client.post(MOVEMENTS, json=draft)
    assert replay_without_candidate_map.status_code == 201
    assert replay_without_candidate_map.json() == edited.json()
    different = await db_client.post(MOVEMENTS, json={**confirmed, "explanation": "Changed value."})
    assert different.status_code == 409
    assert different.json()["detail"]["code"] == "BANK_OWNER_SUBMISSION_CONFLICT"
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "146.00"

    removed = await _classify(db_client, first, "BUSINESS_PAYMENT", expected_version=2)
    assert removed.status_code == 200, removed.text
    fresh_id = str(uuid4())
    assert await reject({}, client_submission_id=fresh_id, distinct_bank_versions={first: 2}) == []
    valid = await db_client.post(MOVEMENTS, json={**draft, "client_submission_id": fresh_id})
    assert valid.status_code == 201, valid.text
    assert valid.json()["current"]["id"] != manual_id
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "146.00"
    bank = await _get(db_client, _classification(first))
    assert bank["history"][:2] == [classified.json()["current"], updated.json()["current"]]
    assert all(row["actor_id"] == str(actor) for row in bank["history"])
    assert bank["observations"] == classified.json()["observations"]
    assert (await db_client.get(f"{path}/original")).content == original_file
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, PROFIT_LOSS) == profit


@pytest.mark.parametrize("difference", ["movement_date", "direction", "amount"])
async def test_economic_manual_revision_reviews_bank_and_preserves_prior_audit(
    db_client: AsyncClient, statement_storage, difference: str,
) -> None:
    _, actor = await _authenticate(db_client)
    await _source(db_client, ALPHA, 100, date="2026-02-01")
    rows = (Movement("cash", "2026-02-14", "2026-02-13", "2026-02-12", -83, 100, "Cash"),)
    await _post_statement(db_client, Statement("February cash", ALPHA, FEB, 100, rows))
    ledger = await _get(db_client, ENTRIES)
    profit = await _get(db_client, PROFIT_LOSS)
    entry_id = ledger["entries"][0]["id"]
    classified = await _classify(db_client, entry_id, "OWNER_DRAWING")
    assert classified.status_code == 200, classified.text

    goal = {**DEPOSIT, "movement_date": "2026-02-12", "direction": "DRAWING", "amount": "83.00"}
    mistaken = {"movement_date": "2026-02-11", "direction": "CONTRIBUTION", "amount": "82.00"}
    manual = await _manual(db_client, **{**goal, difference: mistaken[difference]})
    detail_path = f"{MOVEMENTS}/{manual['id']}"
    original = await _get(db_client, detail_path)
    draft = {**goal, "expected_version": 1, "reason": "Correct the independent movement."}

    async def reject(version: int, **changes: object) -> None:
        blocked = await db_client.patch(detail_path, json={**draft, **changes})
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"] == {
            "code": "BANK_OWNER_BANK_CANDIDATES_CONFLICT",
            "current_version": 1,
            "current_movement_version": 1,
            "bank_candidates": [{
                "entry_id": entry_id,
                "classification_version": version,
                "movement_date": "2026-02-14",
                "matched_dates": [{"kind": "TRANSACTION", "date": "2026-02-12"}],
                "direction": "DRAWING",
                "amount": "83.00",
                "linked_manual_movement_id": None,
            }],
        }
        assert await _get(db_client, detail_path) == original

    await reject(1)
    updated = await _classify(db_client, entry_id, "OWNER_DRAWING", expected_version=1)
    assert updated.status_code == 200, updated.text
    await reject(2, distinct_bank_versions={entry_id: 1})
    response = await db_client.patch(detail_path, json={
        **draft, "distinct_bank_versions": {entry_id: 2},
    })
    assert response.status_code == 200, response.text
    previous, current = response.json()["history"]
    assert previous == original["history"][0]
    assert (current["version"], current["action"], current["reason"], current["actor_id"]) == (
        2, "REVISE", draft["reason"], str(actor),
    )
    assert (await _get(db_client, YEAR_TOTALS))["drawings"] == "166.00"
    bank = await _get(db_client, _classification(entry_id))
    assert bank["history"] == updated.json()["history"]
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, PROFIT_LOSS) == profit


async def test_confirmed_csv_booking_can_be_used_but_alternate_dates_need_original_support(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 0)
    rows = (Movement(
        "reviewed-booking", "2026-02-16", "2026-02-15", "2026-02-14", 120, 0, "Owner cash",
    ),)
    raw = _csv(rows).replace(b"\n2026-02-16,2026-02-15,", b"\n,,", 1)
    path = await _new_import(db_client, "csv", raw)
    approved = await _approve_csv(db_client, path, source)
    group, = approved["statements"]
    row, = group["candidates"]
    assert row["booking_date"] is None and row["value_date"] is None
    edited = await db_client.patch(f"{path}/review", json={
        "expected_review_version": approved["review_version"],
        "reason": "Verify the missing dates in independent account evidence.",
        "statements": [{"id": group["id"], "candidates": [{
            "id": row["id"], "booking_date": "2026-02-16", "value_date": "2026-02-15",
        }]}],
    })
    assert edited.status_code == 200, edited.text
    assert (await _ready(db_client, path))["new_entries"] == 1
    booked = await _manual(db_client, movement_date="2026-02-16")
    unverified_value = await _manual(db_client, movement_date="2026-02-15")
    wrong_direction = await _manual(db_client, movement_date="2026-02-16", direction="DRAWING")
    entry, = (await _get(db_client, ENTRIES))["entries"]
    detail = await _get(db_client, _classification(entry["id"]))
    assert detail["manual_candidates"] == [booked]
    assert detail["manual_link_dates"] == [
        {"kind": "BOOKING", "date": "2026-02-16"},
        {"kind": "TRANSACTION", "date": "2026-02-14"},
    ]
    evidence, = detail["observations"]
    assert evidence["original"]["booking_date"] is None
    assert evidence["original"]["value_date"] is None
    assert evidence["reviewed"]["booking_date"] == "2026-02-16"
    assert evidence["reviewed"]["value_date"] == "2026-02-15"
    linkage = {
        "expected_version": 0,
        "expected_movement_version": 1,
        "reason": "Compare the selected movement to the reviewed bank entry.",
    }
    link_path = _owner_history(entry["id"], "link")
    for rejected in unverified_value, wrong_direction:
        conflict = await db_client.post(link_path, json={
            **linkage, "manual_movement_id": rejected["id"],
        })
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "BANK_MANUAL_HISTORY_MISMATCH"
    linked = await db_client.post(link_path, json={**linkage, "manual_movement_id": booked["id"]})
    assert linked.status_code == 200, linked.text
    assert linked.json()["linked_manual_movement"]["id"] == booked["id"]

    # A linked entry still represents an existing owner movement, recorded by
    # its manual side. Only date meanings supported by the same policy match.
    for kind, proposed_date in (("BOOKING", "2026-02-16"), ("TRANSACTION", "2026-02-14")):
        conflict = await db_client.post(MOVEMENTS, json={**DEPOSIT, "movement_date": proposed_date})
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["detail"]["bank_candidates"] == [{
            "entry_id": entry["id"],
            "classification_version": 1,
            "movement_date": "2026-02-16",
            "matched_dates": [{"kind": kind, "date": proposed_date}],
            "direction": "CONTRIBUTION",
            "amount": "120.00",
            "linked_manual_movement_id": booked["id"],
        }]
    await _manual(db_client, movement_date="2026-02-15")
    existing = await _get(db_client, f"{MOVEMENTS}/{booked['id']}")
    assert [row["action"] for row in existing["history"]] == ["CREATE", "LINK"]
    assert await _get(db_client, _classification(entry["id"])) == linked.json()


async def test_competing_links_serialize_without_partial_history(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 0, date="2026-02-01")
    manual = await _manual(db_client)
    rows = (
        Movement("one", "2026-02-14", "2026-02-14", "2026-02-14", 120, 0, "First receipt"),
        Movement("two", "2026-02-14", "2026-02-14", "2026-02-14", 120, 120, "Other receipt"),
    )
    await _post_statement(db_client, Statement("February receipts", ALPHA, FEB, 0, rows))
    ledger = await _get(db_client, ENTRIES)
    body = {
        "expected_version": 0,
        "manual_movement_id": manual["id"],
        "expected_movement_version": 1,
        "reason": "Review private evidence.",
    }
    responses = await asyncio.gather(*(
        db_client.post(_owner_history(row["id"], "link"), json=body) for row in ledger["entries"]
    ))
    assert sorted(response.status_code for response in responses) == [200, 409]
    loser = next(response for response in responses if response.status_code == 409)
    assert loser.json()["detail"]["code"] == "BANK_OWNER_MOVEMENT_VERSION_CONFLICT"
    ids = [row["id"] for row in ledger["entries"]]
    decisions = [await _get(db_client, _classification(entry_id)) for entry_id in ids]
    assert sorted(len(decision["history"]) for decision in decisions) == [0, 1]
    detail = await _get(db_client, f"{MOVEMENTS}/{manual['id']}")
    assert [revision["action"] for revision in detail["history"]] == ["CREATE", "LINK"]
    assert (await _get(db_client, YEAR_TOTALS))["contributions"] == "120.00"
    assert await _get(db_client, ENTRIES) == ledger


async def test_pdf_activity_date_does_not_become_a_recognized_bank_date(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 0)
    rows = (
        Movement("pdf-1", "2026-01-14", "2026-01-14", "2026-01-13", 120, 0, "Owner evidence"),
    )
    statement = Statement("January PDF", ALPHA, JAN, 0, rows)
    pdf_path = await _new_import(db_client, "pdf", _pdf(statement))
    await _ready(db_client, pdf_path)
    entry, = (await _get(db_client, ENTRIES))["entries"]
    classification = await _get(db_client, _classification(entry["id"]))
    assert classification["entry"]["booking_date"] is None
    assert classification["entry"]["transaction_date"] == "2026-01-13"
    assert classification["bank_effect"] == "UNKNOWN"
    manual = await _manual(db_client, movement_date="2026-01-13")
    assert classification["manual_link_dates"] == classification["manual_candidates"] == []
    rejected = await db_client.post(_owner_history(entry["id"], "link"), json={
        "expected_version": 0,
        "expected_movement_version": 1,
        "manual_movement_id": manual["id"],
        "reason": "Check whether the PDF activity date is enough.",
    })
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "BANK_BOOKING_DATE_REQUIRED"
    refused = await _classify(db_client, entry["id"], "OWNER_CONTRIBUTION")
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "BANK_BOOKING_DATE_REQUIRED"
    ordinary = await _classify(db_client, entry["id"], "BUSINESS_PAYMENT")
    assert ordinary.status_code == 200, ordinary.text

    camt_path = await _new_import(db_client, "xml", _camt(statement))
    assert (await _ready(db_client, camt_path))["linked_entries"] == 1
    reinforced = await _get(db_client, _classification(entry["id"]))
    assert reinforced["current"] == ordinary.json()["current"]
    assert reinforced["entry"]["booking_date"] == "2026-01-14"
    assert {row["reviewed"]["location"]["kind"] for row in reinforced["observations"]} == {
        "XML", "PAGE",
    }


async def test_same_company_constraints_and_owner_scope(
    db_client: AsyncClient, statement_storage, admin_session_maker, runtime_session_maker,
) -> None:
    first_id, _ = await _authenticate(db_client)
    await _source(db_client, ALPHA, 0, date="2026-02-01")
    submission_id = str(uuid4())
    first_manual = await _manual(db_client, client_submission_id=submission_id)
    row = Movement("own", "2026-02-14", "2026-02-14", "2026-02-14", 120, 0, "First owner")
    await _post_statement(db_client, Statement("First tenant", ALPHA, FEB, 0, (row,)))
    first_entry, = (await _get(db_client, ENTRIES))["entries"]
    classified = await _classify(
        db_client, first_entry["id"], "OWNER_CONTRIBUTION",
        distinct_manual_versions={first_manual["id"]: first_manual["version"]},
    )
    assert classified.status_code == 200, classified.text
    async with admin_session_maker() as session:
        company = Company(name="Other owner company", base_currency="EUR")
        session.add(company)
        await session.flush()
        owner = User(
            email="other-owner-movement@example.test",
            hashed_password="synthetic",
            company_id=company.id,
            role="owner",
            mfa_enabled=True,
            totp_secret=pyotp.random_base32(),
        )
        session.add(owner)
        await session.commit()
        second_id, actor_id = company.id, owner.id
        token = await cookie_backend.get_strategy().write_token(owner)

    db_client.cookies.clear()
    db_client.cookies.set("jai_session", token)
    assert (await _get(db_client, YEAR_TOTALS))["items"] == []
    for path in f"{MOVEMENTS}/{first_manual['id']}", _classification(first_entry["id"]):
        assert (await db_client.get(path)).status_code == 404
    await _source(db_client, BRAVO, 120, date="2026-02-01")
    other_row = Movement("other", "2026-02-14", "2026-02-14", "2026-02-14", -120, 120, "Other")
    await _post_statement(db_client, Statement("Other tenant", BRAVO, FEB, 120, (other_row,)))
    other_entry, = (await _get(db_client, ENTRIES))["entries"]
    detail = await _get(db_client, _classification(other_entry["id"]))
    assert detail["transfer_candidates"] == []
    cross = await _classify(
        db_client, other_entry["id"], "INTERNAL_TRANSFER",
        counterpart_entry_id=first_entry["id"], expected_counterpart_version=1,
    )
    assert cross.status_code == 404
    cross = await db_client.post(_owner_history(other_entry["id"], "link"), json={
        "expected_version": 0,
        "expected_movement_version": 1,
        "manual_movement_id": first_manual["id"],
        "reason": "Evidence with a foreign company identity.",
    })
    assert cross.status_code == 404
    second_manual = await _manual(
        db_client, direction="DRAWING", client_submission_id=submission_id,
    )

    async with runtime_session_maker() as session:
        await set_rls_company(session, second_id)
        assert len((await session.scalars(select(BankOwnerMovement))).all()) == 1
        assert not (await session.scalars(select(BankClassificationRevision))).all()
        with pytest.raises(IntegrityError, match="fk_bank_owner_revision_entry"):
            session.add(BankOwnerMovementRevision(
                company_id=second_id,
                movement_id=UUID(second_manual["id"]),
                version=2,
                previous_version=1,
                movement_date=date(2026, 2, 14),
                direction="DRAWING",
                amount=Decimal("120.00"),
                explanation="Synthetic bank association",
                evidence=None,
                is_void=False,
                bank_entry_id=UUID(first_entry["id"]),
                bank_effect="BOOKED",
                action="LINK",
                reason="Exercise the same-company foreign key",
                actor_id=actor_id,
                changed_at=datetime.now(UTC),
            ))
            await session.flush()

        await session.rollback()
        await set_rls_company(session, first_id)
        with pytest.raises(IntegrityError, match="fk_bank_classification_counterpart"):
            session.add(BankClassificationRevision(
                company_id=first_id,
                entry_id=UUID(first_entry["id"]),
                version=2,
                previous_version=1,
                classification="INTERNAL_TRANSFER",
                counterpart_entry_id=UUID(other_entry["id"]),
                action="CLASSIFY",
                reason="Exercise the same-company counterpart constraint",
                actor_id=actor_id,
                changed_at=datetime.now(UTC),
            ))
            await session.flush()

    foreign_confirmation = await db_client.post(MOVEMENTS, json={
        **DEPOSIT, "distinct_bank_versions": {first_entry["id"]: 1},
    })
    assert foreign_confirmation.status_code == 409
    assert foreign_confirmation.json()["detail"]["bank_candidates"] == []
    assert (await _manual(db_client))["direction"] == "CONTRIBUTION"


async def test_excess_reimbursement_return_preserves_expense_cash_and_history(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
) -> None:
    company, actor = await _authenticate(db_client)
    seeds = await _setup_company(db_client)
    category = await _create_category(db_client)
    expense = await _create_expense(
        db_client,
        category_id=category["id"],
        vat_treatment_id=seeds["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"],
        vat_rate_id=seeds["rates"]["NL standard (21%)"]["id"],
        net_amount="100.00", vat_amount="21.00", expense_date="2026-01-09",
        paid_by="BUSINESS", include_in_pl=True,
    )
    await _source(db_client, ALPHA, 200)
    rows = (
        Movement("repay", "2026-01-10", "2026-01-10", "2026-01-10", -130, 200, "Reimbursement"),
        Movement("excess", "2026-01-11", "2026-01-11", "2026-01-11", 9, 70, "Excess returned"),
        Movement("supplier", "2026-01-12", "2026-01-12", "2026-01-12", 8, 79, "Supplier refund"),
        Movement("more", "2026-01-13", "2026-01-13", "2026-01-13", 125, 87, "Other return"),
        Movement("also", "2026-01-14", "2026-01-14", "2026-01-14", 124, 212, "Second return"),
    )
    assert (await _post_statement(
        db_client, Statement("January Alpha", ALPHA, JAN, 200, rows),
    ))["new_entries"] == 5
    ledger = await _get(db_client, ENTRIES)
    ids = {entry["description"]: entry["id"] for entry in ledger["entries"]}
    original, returned, supplier, more, also = (ids[row.description] for row in rows)
    profit = await _get(db_client, PROFIT_LOSS)
    owner = await _get(db_client, YEAR_TOTALS)

    async def reject(entry: str, kind: str, code: str, **kwargs: object) -> None:
        response = await _classify(db_client, entry, kind, **kwargs)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == code

    await reject(original, "REIMBURSEMENT_RETURN", "BANK_CLASSIFICATION_MISMATCH")
    await reject(returned, "PRIVATE_REIMBURSEMENT", "BANK_CLASSIFICATION_MISMATCH")
    assert (await _classify(db_client, supplier, "BUSINESS_PAYMENT")).status_code == 200
    assert (await _classify(db_client, original, "PRIVATE_REIMBURSEMENT")).status_code == 200
    assert (await _classify(
        db_client, original, "PRIVATE_REIMBURSEMENT", expected_version=1,
    )).status_code == 200
    old_ref = {"entry_id": original, "version": 1}
    reference = {"entry_id": original, "version": 2}
    await reject(
        returned, "REIMBURSEMENT_RETURN", "BANK_REIMBURSEMENT_VERSION_CONFLICT",
        reimbursement=old_ref,
    )
    await reject(
        returned, "REIMBURSEMENT_RETURN", "BANK_REIMBURSEMENT_MISMATCH",
        reimbursement={"entry_id": supplier, "version": 1},
    )
    assert (await _classify(
        db_client, returned, "BUSINESS_PAYMENT", reimbursement=reference,
    )).status_code == 422
    assert (await _classify(
        db_client, returned, "REIMBURSEMENT_RETURN",
        reimbursement={"entry_id": str(uuid4()), "version": 1},
    )).status_code == 404
    detail = await _get(db_client, _classification(returned))
    assert [(item["entry"]["id"], item["version"]) for item in detail[
        "reimbursement_candidates"
    ]] == [(original, 2)]
    response = await _classify(db_client, returned, "REIMBURSEMENT_RETURN", reimbursement=reference)
    assert response.status_code == 200, response.text
    assert response.json()["current"]["reimbursement"] == reference
    detail = await _get(db_client, _classification(original))
    assert [row["entry"]["id"] for row in detail["reimbursement_returns"]] == [returned]
    await reject(
        original, "BUSINESS_PAYMENT", "BANK_REIMBURSEMENT_HAS_RETURNS", expected_version=2,
    )
    await reject(
        more, "REIMBURSEMENT_RETURN", "BANK_REIMBURSEMENT_RETURN_EXCESS", reimbursement=reference,
    )

    # Detach and leave a reasoned return. Two individually satisfiable claims now race.
    detached = await _classify(db_client, returned, "REIMBURSEMENT_RETURN", expected_version=1)
    assert detached.status_code == 200, detached.text
    assert detached.json()["current"]["reimbursement"] is None
    assert detached.json()["history"][0]["reimbursement"] == reference
    async with runtime_session_maker() as holder:
        await book_guard.begin_write(holder, company)
        async with asyncio.TaskGroup() as tasks:
            claims = [tasks.create_task(_classify(
                db_client, entry, "REIMBURSEMENT_RETURN", reimbursement=reference,
            )) for entry in (more, also)]
            try:
                await _wait_for_decision_writers(holder, 2)
            finally:
                await holder.rollback()
    assert sorted(claim.result().status_code for claim in claims) == [200, 409]
    loser = next(claim.result() for claim in claims if claim.result().status_code == 409)
    assert loser.json()["detail"]["code"] == "BANK_REIMBURSEMENT_RETURN_EXCESS"
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, uuid4())
        assert not list(await session.scalars(select(BankClassificationRevision)))
    assert await _get(db_client, f"/api/v1/expenses/{expense['id']}") == expense
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, YEAR_TOTALS) == owner
    assert await _get(db_client, PROFIT_LOSS) == profit
    assert (await _get(db_client, _classification(supplier)))["current"]["classification"] == (
        "BUSINESS_PAYMENT"
    )

    # Capture the evaluator's bank evidence and seed a close for the write guard.
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company)
        identity = book_balance.identify_book_year(company, 2026)
        now = datetime(2027, 1, 2, tzinfo=UTC)
        evaluation = await book_close.evaluate_book_year_on_snapshot(session, identity, now=now)
        assert evaluation.projection is not None and evaluation.bank is not None
        evidence = await book_close._capture_evidence(
            session, evaluation.projection, evaluation.bank, evaluation.fixed_assets,
        )
        worksheet = evaluation.preview.worksheet
        snapshot = FrozenBooks(
            worksheet=worksheet, coverage=evaluation.bank.coverage, at_close_evidence=evidence,
        )
        await book_balance.ensure_book_year(session, identity, "EUR")
        session.add(BookCloseVersionRecord(
            company_id=company, book_year_id=identity.id, version=1, id=uuid4(),
            actor_id=actor, closed_at=now, country_code="NL", availability=worksheet.availability,
            availability_key=worksheet.availability_key,
            edition_version=worksheet.edition.version if worksheet.edition else None,
            basis_version=evaluation.preview.basis_version,
            payload=snapshot.model_dump(mode="json"),
        ))
        await session.flush()
        await session.execute(update(BookYear).where(BookYear.id == identity.id).values(
            active_close_version=1, close_version_counter=1,
        ))
        await session.commit()
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        closed = await session.scalar(select(BookCloseVersionRecord))
        assert closed is not None
        frozen = {item["entry_id"]: item for item in closed.payload["at_close_evidence"][
            "bank_entries"
        ]}
        assert frozen[returned]["classification_revision"]["reimbursement"] is None
        winner = next(claim.result().json()["entry"]["id"] for claim in claims
                      if claim.result().status_code == 200)
        assert frozen[winner]["classification_revision"]["reimbursement"] == reference
    await reject(
        returned, "REIMBURSEMENT_RETURN", "BOOK_YEAR_CLOSED",
        expected_version=2, reimbursement=reference,
    )
    await reject(winner, "BUSINESS_PAYMENT", "BOOK_YEAR_CLOSED", expected_version=1)
    final = await _get(db_client, _classification(winner))
    assert final["current"]["reimbursement"] == reference
