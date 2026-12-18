"""Exercise formal close, reasoned reopen and their races through the owner API."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_integration import _confirm_path
from test_bank_owner_integration import DEPOSIT, MOVEMENTS, _manual
from test_bank_posting_integration import (
    ALPHA,
    YEAR,
    Statement,
    _camt,
    _new_import,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import (
    _bank_statement,
    _book,
    _cells,
    _command,
    _edit,
    _movement,
    _setup,
)
from test_book_close_integration import (
    _EARLIEST,
    _PREVIEW,
    _SUPPLEMENTS,
    _VERSIONS,
    _YEARS,
    _complete_common,
    _complete_flat_bank_year,
    _document_flat_bank_year,
)
from test_book_close_integration import clock as clock
from test_expense_book_guard_integration import _purchase_input, _receipt
from test_expense_bookkeeping_integration import _create_expense
from test_filing_integration import _DEDUCTION, _FILING, _amount, _preview_command, _request, _vat
from test_income_tax_integration import _issue_sale, _purchases, _read
from test_m12_refund_integration import _pay

from jai.auth.deps import current_mfa_user
from jai.db import set_rls_company
from jai.main import app
from jai.models.book_year import BookCloseCommandRecord
from jai.models.company import Company
from jai.schemas.book_year import BookCloseBankCoverage, BookCoverageBoundary, BookCoveragePeriod
from jai.services import book_guard, expense
from jai.services.ai import _PROBE_PNG_BYTES
from jai.services.reporting import book_close, income_tax_catalogue

pytestmark = pytest.mark.integration
_CLOSE = f"{_YEARS}/2026/close"
_REOPEN = f"{_YEARS}/2026/reopen"


def _close_command(preview: dict) -> dict:
    return {
        "command_id": str(uuid4()), "expected_version": preview["latest_version"],
        "expected_basis": preview["basis_version"],
    }


def _reopen_command(version: int, reason: str) -> dict:
    return {"command_id": str(uuid4()), "expected_version": version, "reason": reason}


async def _close_year(client: AsyncClient, year: int) -> dict:
    preview = _read(await client.get(f"{_YEARS}/{year}/preview"))
    assert preview["ready"], preview["issues"]
    return _read(await client.post(f"{_YEARS}/{year}/close", json=_close_command(preview)))


async def test_amsterdam_midnight_and_failed_confirmation_can_be_retried(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    clock[0] = _EARLIEST - timedelta(microseconds=1)
    early = _read(await db_client.get(_PREVIEW))
    assert not early["ready"]
    assert early["earliest_close_at"] == "2027-01-01T00:00:00+01:00"
    assert {issue["code"] for issue in early["issues"] if issue["severity"] == "blocker"} == {
        "too_early",
    }
    command = _close_command(early)
    blocked = _read(await db_client.post(_CLOSE, json=command), 409)["detail"]
    assert blocked["code"] == "book_close_not_ready"
    assert blocked["preview"] == early
    assert _read(await db_client.get(_VERSIONS))["versions"] == []

    clock[0] = _EARLIEST
    closed = _read(await db_client.post(_CLOSE, json=command))
    assert closed["closed_at"] == "2026-12-31T23:00:00Z"
    assert closed["version"] == 1
    assert _read(await db_client.post(_CLOSE, json=command)) == closed


async def test_public_two_versions_preserve_originals_filing_and_old_command_replays(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    supplier = common["supplier"]
    actor = _read(await db_client.get("/api/v1/users/me"))["id"]
    original = await _receipt(db_client, supplier, "synthetic-old-original.png")
    purchase_path = f"/api/v1/expenses/{supplier['id']}"
    first_command = _close_command(_read(await db_client.get(_PREVIEW)))
    first = _read(await db_client.post(_CLOSE, json=first_command))
    assert first["actor_id"] == actor and first["reopened"] is None
    original_view = _read(await db_client.get(f"{_VERSIONS}/1"))
    first_sheet = original_view["worksheet"]["balance_sheet"]
    assert first_sheet["equity_check"]["book_profit"] == "88.00"
    assert first_sheet["closing_totals"]["assets"] == "1798.00"
    assert first_sheet["closing_totals"]["liabilities"] == "30.00"
    assert first_sheet["closing_totals"]["equity"] == "1768.00"
    assert _cells(first_sheet, "closing")["trade_debtors"]["amount"] == "120.00"
    assert [item["id"] for item in original_view["at_close_evidence"]["expense_attachments"]] == [
        original["id"],
    ]

    clock[0] += timedelta(days=14)
    await _pay(db_client, common["unpaid"]["id"], "120", payment_date="2027-01-12")
    successor = await _book(db_client, 2027)
    assert _cells(successor, "opening")["trade_debtors"]["amount"] == "120.00"
    assert _cells(successor, "closing")["trade_debtors"]["amount"] == "0.00"
    supplemental = await _receipt(db_client, supplier, "synthetic-later-original.png")
    later_view = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert later_view["worksheet"] == original_view["worksheet"]
    assert later_view["at_close_evidence"] == original_view["at_close_evidence"]
    assert [item["id"] for item in later_view["subsequent_evidence"]] == [supplemental["id"]]
    correction = {**_purchase_input(supplier), "net_amount": "40"}
    assert _read(await db_client.put(purchase_path, json=correction), 409)["detail"]["code"] == (
        "BOOK_YEAR_CLOSED"
    )

    vat = await _vat(db_client)
    filing = _read(await db_client.get(_FILING))
    first_filing = _read(await db_client.put(_FILING, json=await _preview_command(
        db_client, _request(filing, _amount(_DEDUCTION, "5")),
    )))
    assert first_filing["basis"]["book_version"]["id"] == first["id"]
    assert await _vat(db_client) == vat

    reopen_command = _reopen_command(1, "  Correct supplier expense with synthetic evidence  ")
    reopen = _read(await db_client.post(_REOPEN, json=reopen_command))
    assert reopen["version"] == 1
    assert reopen["reopened"]["reason"] == reopen_command["reason"].strip()
    assert reopen["reopened"]["actor_id"] == actor
    assert _read(await db_client.post(_REOPEN, json=reopen_command)) == reopen
    open_preview = _read(await db_client.get(_PREVIEW))
    assert open_preview["state"] == "open" and open_preview["latest_version"] == 1
    assert open_preview["active_version"] is None
    assert _read(await db_client.post(_CLOSE, json=first_command)) == first

    _read(await db_client.put(purchase_path, json=correction))
    sheet = await _book(db_client)
    _read(await db_client.put(_SUPPLEMENTS, json=_command(sheet, [
        _edit("capital", "closing", "1758", "SYNTH-CORRECTED-EQUITY"),
        _edit("trade_creditors", "closing", "40", supplier["id"], basis="Corrected payable"),
    ])))
    assert (await db_client.delete(f"/api/v1/attachments/{original['id']}")).status_code == 204
    second = await _close_year(db_client, 2026)
    assert second["version"] == 2 and second["id"] != first["id"]
    assert _read(await db_client.post(_REOPEN, json=reopen_command)) == reopen
    stale = _read(await db_client.post(
        _REOPEN, json={**reopen_command, "command_id": str(uuid4())},
    ), 409)["detail"]
    assert stale["code"] == "version_conflict" and stale["active_version"] == 2
    changed = _read(await db_client.post(_REOPEN, json={**reopen_command, "reason": "Changed"}),
                    409)["detail"]
    assert changed["code"] == "command_id_conflict" and changed["active_version"] == 2
    history = _read(await db_client.get(_VERSIONS))
    assert history["active_version"] == history["latest_version"] == 2
    assert history["versions"] == [second, {**first, "reopened": reopen["reopened"]}]

    reclosed = _read(await db_client.get(f"{_VERSIONS}/2"))
    second_sheet = reclosed["worksheet"]["balance_sheet"]
    assert second_sheet["equity_check"]["book_profit"] == "78.00"
    assert second_sheet["closing_totals"]["assets"] == "1798.00"
    assert second_sheet["closing_totals"]["liabilities"] == "40.00"
    assert second_sheet["closing_totals"]["equity"] == "1758.00"
    comparison = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert comparison["previous"] == history["versions"][1] and comparison["current"] == second
    assert comparison["filing_rows_comparable"]
    amounts = {
        (item["section"], item["row_id"], item["position"]): Decimal(item["delta"])
        for item in comparison["changes"] if item["delta"] is not None
    }
    assert amounts["totals", "book_profit", "period"] == -10
    assert amounts["native_profit_loss", "expenses", "period"] == 10
    assert amounts["native_profit_loss", "profit", "period"] == -10
    assert amounts["totals", "liabilities", "closing"] == 10
    assert amounts["totals", "equity", "closing"] == -10
    assert ("totals", "assets", "closing") not in amounts
    same = _read(await db_client.get(f"{_VERSIONS}/2/compare/2"))
    assert same["account_changes"] == same["owner_movement_changes"] == []
    assert same["changes"] == same["source_changes"] == same["bank_changes"] == []
    assert _read(await db_client.get(f"{_VERSIONS}/2/compare/9"), 404)["detail"]["version"] == 9

    current_filing = _read(await db_client.get(_FILING))
    assert current_filing["state"] == "pending_basis_review"
    assert current_filing["basis"]["book_version"]["id"] == second["id"]
    assert current_filing["reference_revision"]["version"] == first_filing["version"]
    next_filing = _read(await db_client.put(_FILING, json=await _preview_command(
        db_client, _request(current_filing, _amount(_DEDUCTION, "8")),
    )))
    assert next_filing["previous_basis"]["book_version"]["id"] == first["id"]
    assert next_filing["basis"]["book_version"]["id"] == second["id"]
    for saved, amount in ((first_filing, 5), (next_filing, 8)):
        audit = _read(await db_client.get(f"{_FILING}/revisions/{saved['version']}"))
        row = next(item for item in audit["after_inputs"] if item["row_id"] == _DEDUCTION)
        assert Decimal(row["decision"]["amount"]) == amount
    assert await _vat(db_client) == vat
    assert _read(await db_client.get(f"{_VERSIONS}/2")) == reclosed

    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic later registration", "country_code": "US", "base_currency": "EUR",
    }))
    historic = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert historic["metadata"]["edition"]["country_code"] == "NL"
    assert historic["worksheet"] == original_view["worksheet"]
    assert historic["subsequent_evidence"] == later_view["subsequent_evidence"]
    image = await db_client.get(f"{_VERSIONS}/1/attachments/{original['id']}/content")
    assert image.status_code == 200 and image.content == _PROBE_PNG_BYTES
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(common["company_id"]))
        assert len((await session.scalars(select(BookCloseCommandRecord))).all()) == 3


@pytest.mark.parametrize("new_edition_published", [False, True])
async def test_comparison_keeps_book_amounts_across_filing_editions(
    db_client: AsyncClient, clock: list[datetime], monkeypatch: pytest.MonkeyPatch,
    new_edition_published: bool,
) -> None:
    supplier = (await _complete_common(db_client))["supplier"]
    first = await _close_year(db_client, 2026)
    _read(await db_client.post(_REOPEN, json=_reopen_command(1, "Check the updated filing basis")))
    if new_edition_published:
        edition = income_tax_catalogue.NL_2026
        revised = replace(
            edition,
            identity=edition.identity.model_copy(update={"version": "nl-2026-v2-fixture"}),
            automatic_rows={
                **edition.automatic_rows,
                "invoice": "other_operating_income",
                "expense": "other_operating_costs",
            },
        )
        monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (revised,))
    else:
        _read(await db_client.put("/api/v1/company", json={
            "name": "Synthetic later registration", "country_code": "BE", "base_currency": "EUR",
        }))
    second = await _close_year(db_client, 2026)
    same_amounts = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert same_amounts["previous"]["edition"] == first["edition"]
    assert same_amounts["previous"]["country_code"] == "NL"
    assert same_amounts["current"] == second
    if new_edition_published:
        assert second["country_code"] == "NL" and second["availability"] == "supported"
        assert second["edition"]["version"] == "nl-2026-v2-fixture"
        old, new = [_read(await db_client.get(f"{_VERSIONS}/{version}")) for version in (1, 2)]
        assert [
            next(row["amount"] for row in item["worksheet"]["rows"] if row["id"] == "sales")
            for item in (old, new)
        ] == ["240.00", "0.00"]
    else:
        assert second["country_code"] == "BE"
        assert second["availability"] == "unsupported_country" and second["edition"] is None
    assert not same_amounts["filing_rows_comparable"]
    assert same_amounts["changes"] == same_amounts["source_changes"] == []

    _read(await db_client.post(_REOPEN, json=_reopen_command(2, "Correct the supplier bill")))
    _read(await db_client.put(f"/api/v1/expenses/{supplier['id']}", json={
        **_purchase_input(supplier), "net_amount": "40",
    }))
    sheet = await _book(db_client)
    _read(await db_client.put(_SUPPLEMENTS, json=_command(sheet, [
        _edit("capital", "closing", "1758", "SYNTH-CORRECTED-EQUITY"),
        _edit("trade_creditors", "closing", "40", supplier["id"], basis="Corrected payable"),
    ])))
    assert (await _close_year(db_client, 2026))["version"] == 3
    for previous_version in (1, 2):
        changed = _read(await db_client.get(f"{_VERSIONS}/3/compare/{previous_version}"))
        comparable = new_edition_published and previous_version == 2
        assert changed["filing_rows_comparable"] is comparable
        rows = {(item["section"], item["row_id"]): item for item in changed["changes"]}
        if comparable:
            assert rows["profit_loss", "other_operating_costs"]["delta"] == "10.00"
        else:
            assert all(section != "profit_loss" for section, _ in rows)
        assert rows["native_profit_loss", "expenses"]["delta"] == "10.00"
        assert rows["native_profit_loss", "profit"]["delta"] == "-10.00"
        assert rows["totals", "book_profit"]["delta"] == "-10.00"


async def test_comparison_matches_a_corrected_recognition_date_by_frozen_document(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    supplier = (await _complete_common(db_client))["supplier"]
    await _close_year(db_client, 2026)
    _read(await db_client.post(_REOPEN, json=_reopen_command(1, "Correct the recognition date")))
    _read(await db_client.put(f"/api/v1/expenses/{supplier['id']}", json={
        **_purchase_input(supplier), "expense_date": "2026-12-30",
    }))
    await _close_year(db_client, 2026)
    comparison = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert comparison["filing_rows_comparable"]
    assert comparison["changes"] == []
    source_change, = comparison["source_changes"]
    for side, version, recognized_on in (
        ("previous", 1, "2026-12-29"), ("current", 2, "2026-12-30"),
    ):
        frozen = _read(await db_client.get(f"{_VERSIONS}/{version}"))
        source, = (
            item for item in frozen["at_close_evidence"]["accrual_sources"]
            if item["document_id"] == supplier["id"]
        )
        assert source_change[side] == source
        assert source["id"] == f"expense:{supplier['id']}:{recognized_on}"
        assert source["recognized_on"] == recognized_on
        assert Decimal(source["amount"]) == 30


async def test_comparison_matches_a_reclassified_bank_entry_without_moving_amounts(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    entry_id = common["entries"]["118.00"]
    entry_path = f"/api/v1/bank/entries/{entry_id}"
    await _close_year(db_client, 2026)
    correction = {
        "expected_version": 1, "classification": "BUSINESS_PAYMENT",
        "reason": "A synthetic bank memo establishes an ordinary business receipt",
    }
    blocked = _read(await db_client.put(f"{entry_path}/classification", json=correction), 409)
    assert blocked["detail"]["code"] == "BOOK_YEAR_CLOSED"

    clock[0] += timedelta(days=1)
    imported_path = await _new_import(db_client, "xml", _camt(Statement(
        "LATER-ORIGINAL", ALPHA, ("2026-02-01", "2026-02-28"), 1100,
        (_movement("Processor payout", "2026-02-05", 118, 1100),),
    )))
    assert (await _ready(db_client, imported_path))["evidence_years"] == [2026]
    paid, = _read(await db_client.get(f"/api/v1/invoices/{common['paid']['id']}/payments"))["items"]
    _read(await db_client.post(f"{entry_path}/links", json={
        "expected_version": 0, "reason": "Synthetic optional business trace",
        "targets": [{"kind": "PAYMENT", "id": paid["id"]}],
    }))
    _read(await db_client.post(_REOPEN, json=_reopen_command(1, "Review the original and trace")))
    await _close_year(db_client, 2026)
    previous = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert {item["kind"] for item in previous["subsequent_evidence"]} == {"original", "trace_link"}
    current = _read(await db_client.get(f"{_VERSIONS}/2"))
    payout = next(
        item for item in current["at_close_evidence"]["bank_entries"]
        if item["entry_id"] == entry_id
    )
    assert payout["link_version"] == 1
    evidence_only = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert evidence_only["changes"] == evidence_only["source_changes"] == []
    assert evidence_only["bank_changes"] == []
    assert evidence_only["account_changes"] == evidence_only["owner_movement_changes"] == []

    clock[0] += timedelta(days=1)
    _read(await db_client.post(_REOPEN, json=_reopen_command(2, "Correct the bank classification")))
    saved = _read(await db_client.put(f"{entry_path}/classification", json=correction))["current"]
    await _close_year(db_client, 2026)
    comparison = _read(await db_client.get(f"{_VERSIONS}/3/compare/2"))
    assert comparison["changes"] == comparison["source_changes"] == []
    assert comparison["account_changes"] == comparison["owner_movement_changes"] == []
    change, = comparison["bank_changes"]
    assert change["entry_id"] == entry_id
    for side, version, classification in (
        ("previous", 2, "PLATFORM_SETTLEMENT"), ("current", 3, "BUSINESS_PAYMENT"),
    ):
        detail = _read(await db_client.get(f"{_VERSIONS}/{version}"))
        entry = next(
            item for item in detail["at_close_evidence"]["bank_entries"]
            if item["entry_id"] == entry_id
        )
        assert change[side]["classification"] == classification
        assert change[side]["classification_revision"] == entry["classification_revision"]
        assert change[side]["source_id"] == common["bank_id"]
        assert change[side]["account_label"] == ALPHA
        assert change[side]["booking_on"] == "2026-02-05"
        assert change[side]["accounting_year"] == 2026
        assert change[side]["amount"] == "118.00"
        assert detail["worksheet"]["balance_sheet"]["equity_check"]["book_profit"] == "88.00"
    assert change["current"]["classification_revision"] == saved
    assert saved["reason"] == correction["reason"] and saved["version"] == 2
    assert saved["actor_id"] and saved["changed_at"]


async def test_comparison_shows_year_end_account_closure_at_a_verified_zero_cutoff(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 0)
    await _bank_statement(db_client, Statement("SYNTHETIC ZERO ACCOUNT", ALPHA, YEAR, 0))
    await _document_flat_bank_year(db_client, 2026, "0.00")
    await _close_year(db_client, 2026)
    closure = {"closed_on": YEAR[1], "source_reference": "Synthetic bank certificate"}
    correction = {
        "expected_version": 1, "opening_date": YEAR[0], "balance": "0.00",
        "reason": "Record the last active day", "account_closure": closure,
    }
    path = _confirm_path(source_id)
    blocked = _read(await db_client.post(path, json=correction), 409)
    assert blocked["detail"]["code"] == "BOOK_YEAR_CLOSED"
    _read(await db_client.post(_REOPEN, json=_reopen_command(1, "Correct the account conclusion")))
    _read(await db_client.post(path, json=correction))
    await _close_year(db_client, 2026)

    comparison = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert comparison["changes"] == comparison["source_changes"] == comparison["bank_changes"] == []
    assert comparison["owner_movement_changes"] == []
    change, = comparison["account_changes"]
    assert change["source_id"] == source_id
    for side, version, closed_on in (("previous", 1, None), ("current", 2, YEAR[1])):
        detail = _read(await db_client.get(f"{_VERSIONS}/{version}"))
        frozen, = detail["coverage"]
        facts = change[side]
        assert facts["closed_on"] == closed_on
        assert facts["label"] == frozen["label"]
        assert facts["opening_revision"] == frozen["opening_revision"] == version
        assert facts["closing"]["status"] == "verified"
        assert Decimal(facts["closing"]["signed_balance"]) == 0
        assert facts["periods"] == [{"start": YEAR[0], "end": YEAR[1], "status": "verified"}]
        for position in ("opening", "closing"):
            assert facts[position] == {
                key: value for key, value in frozen[position].items() if key != "evidence"
            }

    clock[0] += timedelta(days=1)
    _read(await db_client.post(path, json={
        **correction, "expected_version": 2, "reason": "Correct certificate reference",
        "account_closure": {**closure, "source_reference": "Corrected certificate reference"},
    }))
    _read(await db_client.post(_REOPEN, json=_reopen_command(2, "Revisit the new evidence")))
    await _close_year(db_client, 2026)
    evidence_only = _read(await db_client.get(f"{_VERSIONS}/3/compare/2"))
    assert evidence_only["account_changes"] == []
    previous, = _read(await db_client.get(f"{_VERSIONS}/2"))["coverage"]
    current, = _read(await db_client.get(f"{_VERSIONS}/3"))["coverage"]
    assert previous["account_closure"] == closure
    assert current["account_closure"]["source_reference"] == "Corrected certificate reference"


def test_comparison_uses_account_coverage_union_and_cutoff_conclusion() -> None:
    first, middle, next_day, last = (
        date(2026, 1, 1), date(2026, 6, 30), date(2026, 7, 1), date(2026, 12, 31),
    )
    cutoff = BookCoverageBoundary(
        status="verified", signed_balance=Decimal(0), asset_amount=Decimal(0),
        overdraft_amount=Decimal(0), evidence=[],
    )
    before = BookCloseBankCoverage(
        source_id=uuid4(), label="Synthetic account", opening_revision=1,
        opening=cutoff, closing=cutoff,
        periods=[
            BookCoveragePeriod(start=first, end=last, status="verified", statement_id=uuid4()),
        ],
    )
    after = before.model_copy(update={
        "label": "Renamed account", "opening_revision": 2,
        "periods": [
            BookCoveragePeriod(start=next_day, end=last, status="verified", statement_id=uuid4()),
            BookCoveragePeriod(start=middle, end=last, status="verified", statement_id=uuid4()),
            BookCoveragePeriod(start=first, end=middle, status="verified", statement_id=uuid4()),
        ],
    })
    assert book_close._bank_account_changes([before], [after]) == []
    after = after.model_copy(update={"periods": [
        BookCoveragePeriod(start=first, end=middle, status="verified"),
        BookCoveragePeriod(start=next_day, end=last, status="unresolved"),
    ]})
    change, = book_close._bank_account_changes([before], [after])
    assert change.previous and change.current
    assert [period.status for period in change.previous.periods] == ["verified"]
    assert [period.status for period in change.current.periods] == ["verified", "unresolved"]

    documented = before.model_copy(update={
        "closing": cutoff.model_copy(update={"status": "documented"}),
    })
    change, = book_close._bank_account_changes([before], [documented])
    assert change.previous and change.current
    assert change.previous.closing.status == "verified"
    assert change.current.closing.status == "documented"


async def test_comparison_matches_a_corrected_manual_owner_date_by_frozen_movement(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 0)
    await _bank_statement(db_client, Statement("SYNTHETIC ZERO ACCOUNT", ALPHA, YEAR, 0))
    await _document_flat_bank_year(db_client, 2026, "0.00")
    contribution = await _manual(db_client, amount="10.00")
    await _manual(db_client, amount="10.00", direction="DRAWING", movement_date="2026-03-01")
    path = f"{MOVEMENTS}/{contribution['id']}"
    await _close_year(db_client, 2026)

    correction = {
        **DEPOSIT, "amount": "10.00", "expected_version": 1,
        "movement_date": "2026-02-13", "reason": "Correct the owner recognition date",
    }
    blocked = _read(await db_client.patch(path, json=correction), 409)
    assert blocked["detail"]["code"] == "BOOK_YEAR_CLOSED"
    _read(await db_client.post(_REOPEN, json=_reopen_command(1, "Correct the owner date")))
    _read(await db_client.patch(path, json=correction))
    await _close_year(db_client, 2026)

    comparison = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert comparison["changes"] == comparison["source_changes"] == comparison["bank_changes"] == []
    assert comparison["account_changes"] == []
    change, = comparison["owner_movement_changes"]
    assert change["movement_id"] == contribution["id"]
    for side, version, movement_date in (
        ("previous", 1, "2026-02-14"), ("current", 2, "2026-02-13"),
    ):
        detail = _read(await db_client.get(f"{_VERSIONS}/{version}"))
        frozen, = (
            item for item in detail["at_close_evidence"]["owner_movements"]
            if item["id"] == contribution["id"]
        )
        facts = change[side]
        assert facts == {key: frozen[key] for key in facts}
        assert facts["movement_date"] == movement_date and facts["version"] == version
        assert facts["origin"] == "MANUAL" and facts["status"] == "ACTIVE"
        assert facts["direction"] == "CONTRIBUTION" and Decimal(facts["amount"]) == 10
        assert facts["bank_entry_id"] is None and facts["bank_effect"] is None

    clock[0] += timedelta(days=1)
    _read(await db_client.patch(path, json={
        **correction, "expected_version": 2,
        "evidence": "Additional synthetic owner evidence", "reason": "Append proof",
    }))
    _read(await db_client.post(_REOPEN, json=_reopen_command(2, "Revisit the new evidence")))
    await _close_year(db_client, 2026)
    evidence_only = _read(await db_client.get(f"{_VERSIONS}/3/compare/2"))
    assert evidence_only["owner_movement_changes"] == []


async def test_comparison_uses_the_frozen_filing_label_for_changed_sales(
    db_client: AsyncClient, clock: list[datetime], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sale = (await _complete_common(db_client))["paid"]
    await _close_year(db_client, 2026)
    reopen = _reopen_command(1, "Record the missing December sale")
    _read(await db_client.post(_REOPEN, json=reopen))
    await _issue_sale(db_client, sale["customer_id"], sale["lines"][0]["vat_rate_id"], "2026-12-30")
    _read(await db_client.put(_SUPPLEMENTS, json=_command(await _book(db_client), [
        _edit("capital", "closing", "1888", "SYNTH-ADDED-SALE-CLOSING-EQUITY"),
    ])))
    await _close_year(db_client, 2026)
    for version in (1, 2):
        snapshot = _read(await db_client.get(f"{_VERSIONS}/{version}"))
        sales = next(row for row in snapshot["worksheet"]["rows"] if row["id"] == "sales")
        assert sales["label"] == "Omzet"

    # The current catalogue is no longer the source of truth for either saved version.
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", ())
    comparison = _read(await db_client.get(f"{_VERSIONS}/2/compare/1"))
    assert comparison["filing_rows_comparable"]
    rows = {(row["section"], row["row_id"]): row for row in comparison["changes"]}
    sales = rows["profit_loss", "sales"]
    assert sales["label"] == "Omzet"
    assert tuple(Decimal(sales[field]) for field in ("previous_amount", "amount", "delta")) == (
        240, 360, 120,
    )
    assert rows["native_profit_loss", "revenue"]["label"] is None
    assert comparison["bank_changes"] == []


async def test_newest_successor_reopens_first_and_reclose_checks_the_new_opening(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    seed = await _setup(db_client)
    clock[0] = datetime(2028, 12, 31, 23, tzinfo=UTC)
    await _source(db_client, ALPHA, 10)
    for year in (2026, 2027, 2028):
        await _complete_flat_bank_year(db_client, year)
        await _close_year(db_client, year)
    command = _reopen_command(1, "Correct a payment in the earlier year")
    for successor in (2028, 2027):
        blocked = _read(await db_client.post(_REOPEN, json=command), 409)["detail"]
        assert blocked == {
            "code": "reopen_successor_first", "year": 2026, "current_version": 1,
            "active_version": 1, "preview": None, "successor_year": successor,
        }
        _read(await db_client.post(f"{_YEARS}/{successor}/reopen", json=_reopen_command(
            1, "Unlock dependent opening before upstream correction",
        )))
    _read(await db_client.post(_REOPEN, json=command))
    successor_path = f"{_YEARS}/2027"
    pending = _read(await db_client.get(f"{successor_path}/preview"))
    assert not pending["ready"]
    assert any(issue["code"] == "predecessor_not_closed" for issue in pending["issues"])

    fields = await _purchases(db_client, seed["rates"]["Zero (0%)"]["id"])
    supplier = await _create_expense(
        db_client, **fields, net_amount="1", expense_date="2026-12-29",
    )
    sheet = await _book(db_client)
    _read(await db_client.put(_SUPPLEMENTS, json=_command(sheet, [
        _edit("capital", "closing", "9", "SYNTH-PRIOR-CORRECTED-EQUITY"),
        _edit("trade_creditors", "closing", "1", supplier["id"], basis="Unpaid correction"),
    ])))
    predecessor = await _close_year(db_client, 2026)
    prepared = _read(await db_client.get(f"{successor_path}/preview"))
    sheet = prepared["worksheet"]["balance_sheet"]
    assert sheet["opening_basis"]["close_version_id"] == predecessor["id"]
    assert sheet["opening_basis"]["close_version"] == 2
    assert sheet["opening_totals"]["equity"] == "9.00"
    assert sheet["opening_totals"]["liabilities"] == "1.00"
    assert not prepared["ready"]
    assert any(issue["code"] == "equity_difference" for issue in prepared["issues"])
    conflict = _read(await db_client.post(
        f"{successor_path}/close", json=_close_command(pending),
    ), 409)["detail"]
    assert conflict["code"] == "basis_conflict" and conflict["preview"] == prepared
    assert _read(await db_client.post(
        f"{successor_path}/close", json=_close_command(prepared),
    ), 409)["detail"]["code"] == "book_close_not_ready"

    _read(await db_client.put("/api/v1/reports/income-tax/2027/book-supplements", json=_command(
        sheet, [
            _edit("capital", "closing", "9", "SYNTH-SUCCESSOR-CORRECTED-EQUITY"),
            _edit("trade_creditors", "closing", "1", supplier["id"], basis="Still unpaid"),
        ],
    )))
    successor = await _close_year(db_client, 2027)
    frozen = _read(await db_client.get(f"{successor_path}/versions/{successor['version']}"))
    assert frozen["worksheet"]["balance_sheet"]["opening_basis"]["close_version_id"] == (
        predecessor["id"]
    )
    first_successor = _read(await db_client.get(f"{successor_path}/versions/1"))
    assert first_successor["worksheet"]["balance_sheet"]["opening_totals"]["equity"] == "10.00"


@pytest.mark.parametrize("close_first", [False, True])
async def test_public_close_and_expense_write_observe_the_same_company_lock(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], monkeypatch: pytest.MonkeyPatch, close_first: bool,
) -> None:
    common = await _complete_common(db_client)
    supplier = common["supplier"]
    supplier_path = f"/api/v1/expenses/{supplier['id']}"
    write = {**_purchase_input(supplier), "expense_date": "2026-12-28"}
    before = _read(await db_client.get(_PREVIEW))
    command = _close_command(before)
    active_writer: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def hold_company_lock(session: AsyncSession) -> None:
        active_writer.set_result(int(await session.scalar(text("SELECT pg_backend_pid()"))))
        await release.wait()

    if close_first:
        evaluate = book_close.evaluate_book_year_on_snapshot

        async def hold_after_close_lock(session: AsyncSession, *args, **kwargs):
            await hold_company_lock(session)
            return await evaluate(session, *args, **kwargs)

        monkeypatch.setattr(book_close, "evaluate_book_year_on_snapshot", hold_after_close_lock)
    else:
        async def hold_after_write_lock(session: AsyncSession, company_id: UUID) -> None:
            await book_guard.begin_write(session, company_id)
            await hold_company_lock(session)

        monkeypatch.setattr(expense, "begin_write", hold_after_write_lock)

    async def close() -> Response:
        return await db_client.post(_CLOSE, json=command)

    async def correct() -> Response:
        return await db_client.put(supplier_path, json=write)

    async with asyncio.TaskGroup() as tasks, runtime_session_maker() as observer:
        first = tasks.create_task(close() if close_first else correct())
        try:
            blocker = await asyncio.wait_for(active_writer, timeout=10)
            second = tasks.create_task(correct() if close_first else close())
            queued = text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted
                    AND :blocker = ANY(pg_blocking_pids(pid))
                )
            """)
            async with asyncio.timeout(10):
                while not await observer.scalar(queued, {"blocker": blocker}):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
            assert not second.done()
        finally:
            release.set()

    if close_first:
        monkeypatch.setattr(book_close, "evaluate_book_year_on_snapshot", evaluate)
        assert _read(first.result())["version"] == 1
        error = _read(second.result(), 409)["detail"]
        assert error["code"] == "BOOK_YEAR_CLOSED" and error["affected_years"] == [2026]
        date = supplier["expense_date"]
    else:
        assert _read(first.result())["expense_date"] == write["expense_date"]
        conflict = _read(second.result(), 409)["detail"]
        assert conflict["code"] == "basis_conflict" and conflict["active_version"] is None
        assert conflict["preview"]["ready"] and conflict["preview"]["basis_version"] != (
            command["expected_basis"]
        )
        assert _read(await db_client.get(_VERSIONS))["versions"] == []
        assert _read(await db_client.post(
            _CLOSE, json=_close_command(conflict["preview"]),
        ))["version"] == 1
        date = write["expense_date"]
    stored = _read(await db_client.get(supplier_path))
    assert stored["expense_date"] == date
    snapshot = _read(await db_client.get(f"{_VERSIONS}/1"))
    source = next(item for item in snapshot["at_close_evidence"]["accrual_sources"]
                  if item["document_id"] == supplier["id"])
    assert source["recognized_on"] == date


async def test_transition_roles_and_commands_are_company_isolated_and_append_only(
    db_client: AsyncClient, clock: list[datetime], monkeypatch: pytest.MonkeyPatch,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    blank = {"command_id": str(uuid4()), "expected_version": 0, "expected_basis": "a" * 64}
    reopen = _reopen_command(1, "My synthetic correction")
    assert (await db_client.get(_PREVIEW)).status_code == 401
    assert (await db_client.post(_CLOSE, json=blank)).status_code == 401
    assert (await db_client.post(_REOPEN, json=reopen)).status_code == 401
    owner = await _setup(db_client)
    assert (await db_client.post(_REOPEN, json={**reopen, "reason": "   "})).status_code == 422
    account = await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    command = _close_command(_read(await db_client.get(_PREVIEW)))
    _read(await db_client.post(_CLOSE, json=command))
    closed = _read(await db_client.get(_PREVIEW))
    assert closed["coverage"][0]["source_id"] == account
    eligibility, = closed["issue_groups"]
    assert eligibility["kind"] == "eligibility" and eligibility["count"] == 1
    issue_index, = eligibility["sources"][0]["issue_indices"]
    assert closed["issues"][issue_index]["code"] == "already_closed"
    async with admin_session_maker() as admin:
        other = Company(name="Isolated synthetic role test", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_company = other.id
        await admin.commit()
        await set_rls_company(admin, UUID(owner["company_id"]))
        with pytest.raises(DBAPIError, match="append-only"):
            await admin.execute(update(BookCloseCommandRecord).values(actor_id=uuid4()))

    fake = SimpleNamespace(role="staff", company_id=owner["company_id"], id=uuid4())
    monkeypatch.setitem(app.dependency_overrides, current_mfa_user, lambda: fake)
    assert _read(await db_client.post(_CLOSE, json=command), 403) == {
        "detail": "Owner access required.",
    }
    assert (await db_client.get(_PREVIEW)).status_code == 403
    assert (await db_client.post(_REOPEN, json=reopen)).status_code == 403
    assert (await db_client.get(f"{_VERSIONS}/1/compare/1")).status_code == 403
    fake.role = "owner"
    fake.company_id = other_company
    conflict = _read(await db_client.post(_CLOSE, json=command), 409)["detail"]
    assert conflict["code"] == "basis_conflict" and conflict["active_version"] is None
    assert conflict["preview"]["latest_version"] == 0
    assert conflict["preview"]["coverage"] == []
    assert account not in str(conflict["preview"]["issue_groups"])
    assert "already_closed" not in {issue["code"] for issue in conflict["preview"]["issues"]}
    fresh = _read(await db_client.get(_PREVIEW))
    assert fresh["issue_groups"] == conflict["preview"]["issue_groups"]
    assert _read(await db_client.get(_VERSIONS))["versions"] == []
    assert (await db_client.get(f"{_VERSIONS}/1/compare/1")).status_code == 404
    async with runtime_session_maker() as session:
        await set_rls_company(session, other_company)
        assert (await session.scalars(select(BookCloseCommandRecord))).all() == []
