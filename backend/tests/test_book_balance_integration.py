"""Dated book inputs, customer settlement, and carry through the actual annual API."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_integration import _confirm_path, _register_source
from test_bank_owner_integration import MOVEMENTS, _manual
from test_bank_posting_integration import (
    ALPHA,
    Movement,
    Statement,
    _camt,
    _new_import,
    _ready,
    _source,
)
from test_bank_posting_integration import (
    statement_storage as statement_storage,
)
from test_expense_bookkeeping_integration import _create_expense
from test_income_tax_integration import (
    _freeze_accounting_clock,
    _issue_sale,
    _purchases,
    _read,
    _supplement,
)
from test_m12_advance_integration import _additional_formal_quote
from test_m12_correction_followup_integration import _issued_final
from test_m12_final_integration import _issued_advance
from test_m12_refund_integration import _issue_full_credit, _pay
from test_quote_payment_integration import (
    _accept_quote,
    _create_customer,
    _create_quote,
    _full_auth,
    _record,
    _setup_company,
)

from jai.api.reports import book_prior_close_reader
from jai.auth.deps import current_mfa_user
from jai.db import set_rls_company
from jai.main import app
from jai.models._enums import DocumentChainEventType
from jai.models.book_year import BookSupplementRevisionRecord, BookYear
from jai.models.company import Company
from jai.models.document import DocumentChainEvent
from jai.schemas.income_tax import BookBalanceSheet, BookYearIdentity
from jai.services import expense, fixed_asset, fixed_asset_preview
from jai.services import payment as payment_service
from jai.services.reporting import income_tax_catalogue, pl
from jai.services.reporting.book_balance import PriorCloseBasis, identify_book_year

pytestmark = pytest.mark.integration

_ANNUAL = "/api/v1/reports/income-tax"
_BANK = "/api/v1/bank"


async def _annual(client: AsyncClient, year: int = 2026) -> dict:
    return _read(await client.get(f"{_ANNUAL}/{year}"))


async def _book(client: AsyncClient, year: int = 2026) -> dict:
    return (await _annual(client, year))["balance_sheet"]


def _cells(sheet: dict, position: str) -> dict:
    return {row["id"]: row[position] for row in sheet["rows"] if row[position] is not None}


def _edit(
    row: str,
    position: str,
    amount: str,
    source: str,
    *,
    basis: str = "Reconciled synthetic source on the boundary",
    mode: str = "documented_balance",
) -> dict:
    return {
        "row_id": row,
        "position": position,
        "decision": {
            "kind": "amount",
            "mode": mode,
            "amount": amount,
            "basis": basis,
            "source_reference": source,
        },
    }


def _not_applicable(row: str, position: str) -> dict:
    return {
        "row_id": row,
        "position": position,
        "decision": {
            "kind": "not_applicable",
            "basis": "Reviewed operations without this position",
            "source_reference": "SYNTHETIC-SCOPE",
        },
    }


def _command(sheet: dict, edits: list[dict]) -> dict:
    return {
        "expected_version": sheet["supplement_version"],
        "expected_basis": sheet["basis_version"],
        "reason": "Review synthetic annual working papers",
        "edits": edits,
    }


def _zero_opening(sheet: dict) -> dict:
    return _command(sheet, [
        _edit("capital", "opening", "0", "Opening equity review"),
        *(
            _not_applicable(row, "opening")
            for row, cell in _cells(sheet, "opening").items()
            if row != "capital" and cell["status"] == "unknown"
        ),
    ])


async def _bank_statement(client: AsyncClient, statement: Statement) -> dict:
    path = await _new_import(client, "xml", _camt(statement))
    return await _ready(client, path)


def _movement(reference: str, day: str, amount: int, before: int) -> Movement:
    return Movement(reference, day, day, day, amount, before, reference)


async def _setup(client: AsyncClient) -> dict:
    await _full_auth(client)
    return await _setup_company(client)


async def test_documented_first_year_and_preview_survive_concurrent_blank_year_views(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    source = await _register_source(db_client, {"label": "First business account", "iban": ALPHA})
    _read(await db_client.post(_confirm_path(source["id"]), json={
        "expected_version": 0, "opening_date": "2026-01-01",
        "account_opened_on": "2026-01-01", "balance": "200.00",
    }))
    initial = await _book(db_client)
    opening = _cells(initial, "opening")
    assert opening["bank"]["amount"] == "200.00"
    decisions = [_edit("capital", "opening", "200", "FIRST-YEAR-EQUITY")]
    decisions.extend(
        _not_applicable(row, "opening")
        for row, cell in opening.items() if row != "capital" and cell["status"] == "unknown"
    )
    url = f"{_ANNUAL}/2026/book-supplements"
    documented = _read(await db_client.put(url, json=_command(initial, decisions)))
    assert documented["opening_basis"]["kind"] == "documented"
    assert documented["opening_basis"]["previous_book_year"] is None
    assert documented["opening_totals"]["difference"] == "0.00"

    draft = _command(documented, [_edit("vat_payable", "closing", "21", "Q4 VAT RETURN")])
    preview = _read(await db_client.post(f"{url}/preview", json=draft))
    previous_sheets = await asyncio.gather(*(_book(db_client, 2025) for _ in range(3)))
    assert all(sheet["book_year"] == previous_sheets[0]["book_year"] for sheet in previous_sheets)
    assert all(sheet["supplement_version"] == 0 for sheet in previous_sheets)
    assert await _book(db_client) == documented
    assert _read(await db_client.post(f"{url}/preview", json=draft)) == preview
    saved = _read(await db_client.put(url, json=draft))
    assert _cells(saved, "closing")["vat_payable"]["amount"] == "21.00"
    assert saved["opening_basis"] == documented["opening_basis"]


@pytest.mark.parametrize("read_quiet_year_first", [False, True])
@pytest.mark.parametrize("settled", [False, True])
async def test_quiet_predecessor_is_recognized_from_an_older_issued_invoice(
    db_client: AsyncClient, settled: bool, read_quiet_year_first: bool,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    draft = _read(await db_client.post("/api/v1/invoices", json={
        "customer_id": customer, "invoice_date": "2024-12-20", "tax_mode": "LINE",
        "amounts_include_vat": False,
        "lines": [{
            "name": "Synthetic historic sale", "quantity": "1", "unit_price": "120.00",
            "vat_rate_id": seeds["rates"]["Zero (0%)"]["id"],
        }],
    }), 201)
    assert (await _book(db_client))["opening_basis"]["previous_book_year"] is None
    sale = _read(await db_client.post(
        f"/api/v1/invoices/{draft['id']}/status", json={"status": "SENT"},
    ))
    if settled:
        await _pay(db_client, sale["id"], "120.00", payment_date="2024-12-27")
    if read_quiet_year_first:
        await _book(db_client, 2025)

    current = await _book(db_client)
    opening = _cells(current, "opening")
    expected = "0.00" if settled else "120.00"
    debtors = opening["trade_debtors"]
    assert debtors["native_amount"] == debtors["amount"] == expected
    assert debtors["status"] == ("confirmed_zero" if settled else "calculated")
    assert any(
        item["kind"] == "invoice_issuance" and item["source_id"] == sale["id"]
        for item in debtors["evidence"]
    )
    assert any(item["kind"] == "payment" for item in debtors["evidence"]) == settled
    assert opening["capital"]["amount"] is None
    assert opening["cash"]["amount"] is None
    previous_identity = identify_book_year(UUID(seeds["company_id"]), 2025).model_dump(mode="json")
    assert current["opening_basis"]["kind"] == "provisional_carry"
    assert current["opening_basis"]["previous_book_year"] == previous_identity
    decisions = [_edit("capital", "opening", expected, "Synthetic opening equity review")]
    decisions.extend(
        _not_applicable(row, "opening")
        for row, cell in opening.items() if row != "capital" and cell["status"] == "unknown"
    )
    url = f"{_ANNUAL}/2026/book-supplements"
    command = _command(current, decisions)
    preview = _read(await db_client.post(f"{url}/preview", json=command))

    prior_views = await asyncio.gather(*(_book(db_client, 2025) for _ in range(3)))
    historical = await _book(db_client, 2024)
    assert historical["equity_check"]["book_profit"] == "120.00"
    for prior in prior_views:
        assert prior["book_year"] == previous_identity
        assert prior["opening_basis"]["previous_book_year"] == historical["book_year"]
        assert prior["supplement_version"] == 0
        for position in ("opening", "closing"):
            assert _cells(prior, position)["trade_debtors"]["native_amount"] == expected
    assert await _book(db_client) == current
    assert _read(await db_client.post(f"{url}/preview", json=command)) == preview
    saved = _read(await db_client.put(url, json=command))
    assert saved["opening_basis"] == preview["opening_basis"] == current["opening_basis"]
    assert saved["opening_totals"]["difference"] == "0.00"


async def test_quiet_predecessor_uses_current_dated_owner_movement_in_its_own_company(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(db_client)
    historical = await _manual(db_client, movement_date="2023-02-14")
    await _manual(db_client, movement_date="2025-01-01", amount="34.00")
    old = await _book(db_client, 2023)
    assert old["equity_check"]["owner_contributions"] == "120.00"

    current = await _book(db_client, 2025)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    assert current["equity_check"]["owner_contributions"] == "34.00"
    opening = _cells(current, "opening")
    assert opening["capital"]["amount"] is None
    assert opening["cash"]["amount"] is None
    quiet = await _book(db_client, 2024)
    assert quiet["equity_check"]["owner_contributions"] == "0.00"
    assert current["opening_basis"]["previous_book_year"] == quiet["book_year"]
    assert await _book(db_client, 2025) == current

    async with admin_session_maker() as admin:
        other = Company(name="Synthetic independent books", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_id = other.id
        await admin.commit()
    foreign_owner = SimpleNamespace(id=uuid4(), company_id=other_id, role="owner")
    with monkeypatch.context() as tenant:
        tenant.setitem(app.dependency_overrides, current_mfa_user, lambda: foreign_owner)
        foreign = await _book(db_client, 2025)
    assert foreign["book_year"]["company_id"] == str(other_id)
    assert foreign["opening_basis"]["kind"] == "undocumented"
    assert foreign["opening_basis"]["previous_book_year"] is None

    voided = _read(await db_client.post(f"{MOVEMENTS}/{historical['id']}/void", json={
        "expected_version": historical["version"], "reason": "Historic receipt was withdrawn.",
    }))
    assert voided["current"]["status"] == "VOID"
    after_void = await _book(db_client, 2025)
    assert after_void["opening_basis"]["kind"] == "undocumented"
    assert after_void["opening_basis"]["previous_book_year"] is None
    assert after_void["equity_check"]["owner_contributions"] == "34.00"


@pytest.mark.parametrize("read_quiet_year_first", [False, True])
@pytest.mark.parametrize("historical_position", ["opening", "closing"])
async def test_documented_balance_establishes_quiet_predecessors_without_carrying_old_amounts(
    db_client: AsyncClient, read_quiet_year_first: bool, historical_position: str,
) -> None:
    seeds = await _setup(db_client)
    company_id = UUID(seeds["company_id"])
    initial = await _book(db_client, 2025)
    assert initial["opening_basis"]["previous_book_year"] is None
    current_url = f"{_ANNUAL}/2025/book-supplements"
    equity_zero = _edit("capital", "opening", "0", "2025 opening equity review")
    stale = _command(initial, [equity_zero])
    _read(await db_client.post(f"{current_url}/preview", json=stale))

    historical = await _book(db_client, 2023)
    historical_balances = {"cash": "500.00", "long_term_debt": "200.00", "capital": "300.00"}
    historical_edits = [
        _edit(row, historical_position, amount, f"2023 {historical_position} balance for {row}")
        for row, amount in historical_balances.items()
    ]
    historical_edits.extend(
        _not_applicable(row, historical_position)
        for row, cell in _cells(historical, historical_position).items()
        if row not in historical_balances and cell["status"] == "unknown"
    )
    historical_url = f"{_ANNUAL}/2023/book-supplements"
    documented = _read(
        await db_client.put(historical_url, json=_command(historical, historical_edits))
    )
    assert documented[f"{historical_position}_totals"]["assets"] == "500.00"
    assert documented[f"{historical_position}_totals"]["difference"] == "0.00"
    if historical_position == "opening":
        assert documented["opening_basis"]["kind"] == "documented"
        assert documented["closing_totals"]["difference"] is None
    document_revision = _read(await db_client.get(f"{historical_url}/1"))

    if read_quiet_year_first:
        await _book(db_client, 2024)
    latest = await _book(db_client, 2026)
    assert latest["opening_basis"]["kind"] == "provisional_carry"
    assert latest["opening_basis"]["previous_book_year"] == initial["book_year"]
    assert _cells(latest, "opening")["long_term_debt"]["amount"] is None

    current = await _book(db_client, 2025)
    predecessor = identify_book_year(company_id, 2024).model_dump(mode="json")
    assert current["book_year"] == initial["book_year"]
    assert current["opening_basis"]["kind"] == "provisional_carry"
    assert current["opening_basis"]["previous_book_year"] == predecessor
    opening = _cells(current, "opening")
    for row in historical_balances:
        assert opening[row]["status"] == "unknown"
        assert opening[row]["amount"] is None
        assert opening[row]["supplement"] is None
        (proof,) = opening[row]["evidence"]
        assert proof["kind"] == "provisional_carry"
        assert proof["source_id"] == predecessor["id"] and proof["amount"] is None
    assert _read(await db_client.put(current_url, json=stale), 409)["detail"]["code"] == (
        "basis_conflict"
    )

    quiet = await _book(db_client, 2024)
    assert quiet["book_year"] == predecessor and quiet["supplement_version"] == 0
    assert quiet["opening_basis"]["kind"] == "provisional_carry"
    assert quiet["opening_basis"]["previous_book_year"] == historical["book_year"]
    for row, amount in historical_balances.items():
        expected = amount if historical_position == "closing" else None
        assert _cells(quiet, "opening")[row]["amount"] == expected
        assert _cells(quiet, "closing")[row]["amount"] is None
    assert await _book(db_client, 2025) == current

    zero_edits = [equity_zero]
    zero_edits.extend(
        _not_applicable(row, "opening")
        for row, cell in opening.items() if row != "capital" and cell["status"] == "unknown"
    )
    zero_review = _command(current, zero_edits)
    preview = _read(await db_client.post(f"{current_url}/preview", json=zero_review))
    saved = _read(await db_client.put(current_url, json=zero_review))
    for sheet in (preview, saved):
        assert sheet["opening_basis"] == current["opening_basis"]
        assert sheet["opening_totals"]["difference"] == "0.00"
    assert await _book(db_client, 2025) == saved
    assert _read(await db_client.get(f"{historical_url}/1")) == document_revision


@pytest.mark.parametrize(("position", "row"), [
    ("opening", "cash"), ("period", "owner_drawings"),
])
@pytest.mark.parametrize("remove", [False, True])
async def test_historical_book_lineage_requires_an_active_monetary_decision(
    db_client: AsyncClient, position: str, row: str, remove: bool,
) -> None:
    await _setup(db_client)
    historical = await _book(db_client, 2023)
    historical_url = f"{_ANNUAL}/2023/book-supplements"
    quiet = await _book(db_client, 2024)
    blank = await _book(db_client, 2025)
    assert blank["opening_basis"]["kind"] == "undocumented"
    assert blank["opening_basis"]["previous_book_year"] is None

    zero = _read(await db_client.put(historical_url, json=_command(historical, [
        _edit(row, position, "0", "2023 signed reconciliation"),
    ])))
    assert _cells(zero, position)[row]["status"] == "confirmed_zero"
    first_audit = _read(await db_client.get(f"{historical_url}/1"))
    anchored = await _book(db_client, 2025)
    assert anchored["opening_basis"]["kind"] == "provisional_carry"
    assert anchored["opening_basis"]["previous_book_year"] == quiet["book_year"]
    assert _cells(anchored, "opening")["cash"]["amount"] is None

    replacement = _not_applicable(row, position)
    if remove:
        replacement["decision"] = None
    _read(await db_client.put(historical_url, json=_command(zero, [replacement])))
    assert await _book(db_client, 2025) == blank
    assert _read(await db_client.get(f"{historical_url}/1")) == first_audit


async def test_documented_noncash_contribution_establishes_quiet_predecessor(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    current_url = f"{_ANNUAL}/2026/book-supplements"
    blank = await _book(db_client)
    assert blank["opening_basis"]["previous_book_year"] is None
    first_year_command = _zero_opening(blank)
    preview = _read(await db_client.post(f"{current_url}/preview", json=first_year_command))
    assert preview["opening_basis"]["kind"] == "documented"

    historical = await _book(db_client, 2024)
    url = f"{_ANNUAL}/2024/book-supplements"
    contribution = _edit(
        "owner_contributions", "period", "125", "Inventory list INV-01", mode="additional",
    )
    saved = _read(await db_client.put(url, json=_command(historical, [contribution])))
    assert saved["equity_check"]["owner_contributions"] == "125.00"
    documented = _read(await db_client.put(url, json=_command(saved, [
        _not_applicable("owner_drawings", "period"),
    ])))
    assert documented["equity_check"]["owner_contributions"] == "125.00"

    current = await _book(db_client)
    predecessor = identify_book_year(UUID(seeds["company_id"]), 2025).model_dump(mode="json")
    assert current["opening_basis"]["kind"] == "provisional_carry"
    assert current["opening_basis"]["previous_book_year"] == predecessor
    for row in ("capital", "inventory", "cash"):
        cell = _cells(current, "opening")[row]
        assert cell["status"] == "unknown" and cell["amount"] is None
        (proof,) = cell["evidence"]
        assert proof["kind"] == "provisional_carry"
        assert proof["source_id"] == predecessor["id"] and proof["amount"] is None
    quiet = await _book(db_client, 2025)
    assert quiet["book_year"] == predecessor and quiet["supplement_version"] == 0
    assert quiet["opening_basis"]["previous_book_year"] == historical["book_year"]
    assert quiet["equity_check"]["owner_contributions"] == "0.00"
    assert await _book(db_client) == current

    stale = _read(await db_client.put(current_url, json=first_year_command), 409)
    assert stale["detail"]["code"] == "basis_conflict"
    reviewed = _zero_opening(current)
    preview = _read(await db_client.post(f"{current_url}/preview", json=reviewed))
    saved = _read(await db_client.put(current_url, json=reviewed))
    assert preview["opening_basis"] == saved["opening_basis"] == current["opening_basis"]


@pytest.mark.parametrize("remove", [False, True])
async def test_sourced_profit_establishes_quiet_predecessor_while_active(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    remove: bool,
) -> None:
    seeds = await _setup(db_client)
    current_url = f"{_ANNUAL}/2028/book-supplements"
    blank = await _book(db_client, 2028)
    assert blank["opening_basis"]["kind"] == "undocumented"
    assert blank["opening_basis"]["previous_book_year"] is None
    first_year_command = _zero_opening(blank)
    preview = _read(await db_client.post(f"{current_url}/preview", json=first_year_command))
    assert preview["opening_basis"]["kind"] == "documented"

    historical = await _annual(db_client)
    assert historical["balance_sheet"]["equity_check"]["book_profit"] == "0.00"
    url = f"{_ANNUAL}/2026/allocations"
    command = {
        "expected_version": 0,
        "expected_basis": historical["basis_version"],
        "reason": "Review external accounting working papers",
    }
    income = _supplement("financial_income", "125", "External working paper IN-01")
    _read(await db_client.put(url, json={**command, "supplement_edits": [income]}))
    first_audit = _read(await db_client.get(f"{url}/1"))
    not_applicable = {"kind": "not_applicable", "source_reference": "No relevant financing"}
    _read(await db_client.put(url, json={
        **command, "expected_version": 1,
        "supplement_edits": [{"row_id": "financial_costs", "decision": not_applicable}],
    }))
    source_year = await _book(db_client)
    assert source_year["equity_check"]["book_profit"] == "125.00"

    successor = await _book(db_client, 2028)
    previous = identify_book_year(UUID(seeds["company_id"]), 2027).model_dump(mode="json")
    assert successor["opening_basis"]["kind"] == "provisional_carry"
    assert successor["opening_basis"]["previous_book_year"] == previous
    for row in ("capital", "cash"):
        cell = _cells(successor, "opening")[row]
        assert cell["status"] == "unknown" and cell["amount"] is None
    quiet = await _book(db_client, 2027)
    assert quiet["book_year"] == previous and quiet["supplement_version"] == 0
    assert quiet["opening_basis"]["previous_book_year"] == source_year["book_year"]
    assert await _book(db_client, 2028) == successor
    stale = _read(await db_client.put(current_url, json=first_year_command), 409)
    assert stale["detail"]["code"] == "basis_conflict"
    preview = _read(await db_client.post(f"{current_url}/preview", json=_zero_opening(successor)))
    assert preview["opening_basis"] == successor["opening_basis"]

    async with admin_session_maker() as admin:
        other = Company(name="Synthetic independent books", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_id = other.id
        await admin.commit()
    foreign_owner = SimpleNamespace(id=uuid4(), company_id=other_id, role="owner")
    with monkeypatch.context() as tenant:
        tenant.setitem(app.dependency_overrides, current_mfa_user, lambda: foreign_owner)
        foreign = await _book(db_client, 2028)
    assert foreign["book_year"]["company_id"] == str(other_id)
    assert foreign["opening_basis"] == blank["opening_basis"]

    replacement = {"row_id": "financial_income", "decision": None if remove else not_applicable}
    _read(await db_client.put(url, json={
        **command, "expected_version": 2, "supplement_edits": [replacement],
    }))
    assert (await _book(db_client))["equity_check"]["book_profit"] == "0.00"
    assert await _book(db_client, 2028) == blank
    assert (await _book(db_client, 2027))["opening_basis"] == quiet["opening_basis"]
    assert _read(await db_client.get(f"{url}/1")) == first_audit


@pytest.mark.parametrize(("country", "version"), [
    ("BE", "nl-2026-v1"), ("NL", "nl-2026-test-variant"),
])
async def test_sourced_profit_lineage_resolves_each_historical_edition_chain(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, country: str, version: str,
) -> None:
    await _setup(db_client)
    original = await _annual(db_client)
    url = f"{_ANNUAL}/2026/allocations"
    row = "financial_income"
    _read(await db_client.put(url, json={
        "expected_version": 0, "expected_basis": original["basis_version"],
        "reason": "Record the original edition's confirmed zero",
        "supplement_edits": [_supplement(row, "0", "2026 confirmed interest total")],
    }))

    catalogue = income_tax_catalogue.NL_2026
    alternative = replace(catalogue, identity=catalogue.identity.model_copy(update={
        "country_code": country, "version": version,
    }))
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (alternative, catalogue))
    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic bookkeeping", "base_currency": "EUR", "country_code": country,
    }))
    changed = await _annual(db_client)
    assert changed["edition"] == {
        **original["edition"], "country_code": country, "version": version,
    }
    assert changed["allocation_version"] == 0
    revised = _read(await db_client.put(url, json={
        "expected_version": 0, "expected_basis": changed["basis_version"],
        "reason": "Review the alternative edition's applicable rows",
        "supplement_edits": [{"row_id": row, "decision": {
            "kind": "not_applicable", "source_reference": "No relevant financing",
        }}],
    }))
    _read(await db_client.put(url, json={
        "expected_version": 1, "expected_basis": revised["basis_version"],
        "reason": "Remove an applicability decision in the alternative edition",
        "supplement_edits": [{"row_id": row, "decision": None}],
    }))
    successor = await _book(db_client, 2028)
    assert successor["opening_basis"]["kind"] == "provisional_carry"
    assert successor["opening_basis"]["previous_book_year"]["year"] == 2027
    assert _cells(successor, "opening")["capital"]["amount"] is None


async def test_quiet_predecessor_amount_is_rechecked_when_its_closing_is_documented(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    older = await _book(db_client, 2023)
    _read(await db_client.put(f"{_ANNUAL}/2023/book-supplements", json=_command(older, [
        _edit("long_term_debt", "closing", "200", "2023 closing loan statement"),
    ])))
    current = await _book(db_client, 2025)
    assert _cells(current, "opening")["long_term_debt"]["amount"] is None
    current_url = f"{_ANNUAL}/2025/book-supplements"
    closing = _edit("cash", "closing", "50", "2025 closing cash count")
    draft = _command(current, [closing])
    _read(await db_client.post(f"{current_url}/preview", json=draft))

    quiet = await _book(db_client, 2024)
    quiet_url = f"{_ANNUAL}/2024/book-supplements"
    _read(await db_client.put(quiet_url, json=_command(quiet, [
        _edit("long_term_debt", "closing", "150", "2024 closing loan statement"),
    ])))
    assert _read(await db_client.put(current_url, json=draft), 409)["detail"]["code"] == (
        "basis_conflict"
    )
    rechecked = await _book(db_client, 2025)
    assert rechecked["opening_basis"] == current["opening_basis"]
    assert _cells(rechecked, "opening")["long_term_debt"]["amount"] == "150.00"
    _read(await db_client.put(current_url, json=_command(rechecked, [
        _edit("long_term_debt", "opening", "151", "2025 corrected loan cutoff"),
    ])))
    revision = _read(await db_client.get(f"{current_url}/1"))
    (change,) = revision["changes"]
    assert change["previous_amount"] == "150.00"
    assert change["previous_supplement_revision"] == {
        "book_year": quiet["book_year"], "version": 1, "position": "closing",
    }


@pytest.mark.parametrize(("historical_position", "row"), [
    ("opening", "cash"), ("closing", "cash"), ("period", "owner_contributions"),
])
async def test_quiet_predecessor_balance_anchor_cannot_cross_companies(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    historical_position: str,
    row: str,
) -> None:
    await _setup(db_client)
    historical = await _book(db_client, 2023)
    _read(await db_client.put(f"{_ANNUAL}/2023/book-supplements", json=_command(historical, [
        _edit(row, historical_position, "50", f"Synthetic {historical_position} reconciliation"),
    ])))
    assert (await _book(db_client, 2025))["opening_basis"]["kind"] == "provisional_carry"

    async with admin_session_maker() as admin:
        other = Company(name="Synthetic independent books", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_id = other.id
        await admin.commit()
    foreign_owner = SimpleNamespace(id=uuid4(), company_id=other_id, role="owner")
    with monkeypatch.context() as tenant:
        tenant.setitem(app.dependency_overrides, current_mfa_user, lambda: foreign_owner)
        foreign = await _book(db_client, 2025)
    assert foreign["book_year"]["company_id"] == str(other_id)
    assert foreign["opening_basis"]["kind"] == "undocumented"
    assert foreign["opening_basis"]["previous_book_year"] is None


@pytest.mark.usefixtures("statement_storage")
async def test_confirmed_previous_bank_coverage_establishes_carry_before_worksheet_read(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 200, date="2026-01-01")
    without_coverage = await _book(db_client)
    assert without_coverage["opening_basis"]["previous_book_year"] is None
    await _bank_statement(
        db_client,
        Statement(
            "SYNTHETIC-2025-CAMT", ALPHA, ("2025-01-01", "2025-12-31"), 100,
            (_movement("Prior deposit", "2025-04-01", 100, 100),),
        ),
    )
    provisional = await _book(db_client)
    assert provisional["book_year"] == without_coverage["book_year"]
    assert provisional["opening_basis"]["kind"] == "provisional_carry"
    assert _cells(provisional, "opening")["bank"]["amount"] == "200.00"
    assert provisional["basis_version"] != without_coverage["basis_version"]
    prior = await _book(db_client, 2025)
    assert provisional["opening_basis"]["previous_book_year"] == prior["book_year"]
    assert _cells(prior, "closing")["bank"]["amount"] == "200.00"
    assert await _book(db_client) == provisional


@pytest.mark.usefixtures("statement_storage")
async def test_older_posted_bank_coverage_establishes_lineage_across_a_coverage_gap(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 200, date="2026-01-01")
    statement = Statement(
        "SYNTHETIC-2023-CAMT", ALPHA, ("2023-01-01", "2023-12-31"), 100,
        (_movement("Historic deposit", "2023-04-01", 20, 100),),
    )
    pending_path = await _new_import(db_client, "xml", _camt(statement))
    pending = await _book(db_client, 2025)
    assert pending["opening_basis"]["kind"] == "undocumented"
    assert pending["opening_basis"]["previous_book_year"] is None

    await _ready(db_client, pending_path)
    current = await _book(db_client, 2025)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    assert _cells(current, "opening")["bank"]["amount"] is None
    old = await _book(db_client, 2023)
    assert _cells(old, "closing")["bank"]["amount"] == "120.00"
    quiet = await _book(db_client, 2024)
    assert _cells(quiet, "opening")["bank"]["amount"] == "120.00"
    assert _cells(quiet, "closing")["bank"]["amount"] is None
    assert current["opening_basis"]["previous_book_year"] == quiet["book_year"]
    assert await _book(db_client, 2025) == current


@pytest.mark.parametrize("purchase_year", [2023, 2025])
async def test_previous_tax_only_purchase_establishes_carry_before_worksheet_read(
    db_client: AsyncClient, purchase_year: int,
) -> None:
    seeds = await _setup(db_client)
    rate = seeds["rates"]["NL standard (21%)"]["id"]
    fields = {**await _purchases(db_client, rate), "vat_amount": "21.00"}
    purchase = await _create_expense(
        db_client, **fields, expense_date=f"{purchase_year}-12-20", include_in_pl=False,
    )
    assert purchase["include_in_pl"] is False
    current = await _book(db_client)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    previous = await _annual(db_client, 2025)
    assert previous["accounting_basis"] == "empty"
    assert current["opening_basis"]["previous_book_year"] == previous["balance_sheet"]["book_year"]
    assert await _book(db_client) == current


async def test_trusted_previous_close_uses_stable_identity_without_previous_worksheet_read(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    previous = identify_book_year(UUID(seeds["company_id"]), 2025)
    version_id = uuid4()

    async def read_close(session: AsyncSession, predecessor: BookYearIdentity) -> PriorCloseBasis:
        assert predecessor == previous
        return PriorCloseBasis(previous, "USD", version_id, 1, {})

    app.dependency_overrides[book_prior_close_reader] = lambda: read_close
    try:
        sheet = await _book(db_client)
        assert sheet["currency"] == "USD"
        assert sheet["opening_basis"]["previous_book_year"] == previous.model_dump(mode="json")
        assert sheet["opening_basis"]["kind"] == "prior_close"
        assert sheet["opening_basis"]["close_version_id"] == str(version_id)
        assert not _cells(sheet, "opening")["capital"]["can_edit"]
        response = await db_client.post(
            f"{_ANNUAL}/2026/book-supplements/preview",
            json=_command(sheet, [_edit("capital", "opening", "75", "NEW-OPENING")]),
        )
        assert _read(response, 400)["detail"]["issues"][0]["code"] == "prior_close_locked"
    finally:
        app.dependency_overrides.pop(book_prior_close_reader)


async def test_equipment_balance_stays_on_booked_depreciation_until_year_end(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AccountingDate(date):
        current = date(2026, 11, 15)

        @classmethod
        def today(cls) -> date:
            return cls.current

    for module in (expense, fixed_asset, fixed_asset_preview, pl):
        monkeypatch.setattr(module, "date", AccountingDate)

    seeds = await _setup(db_client)
    fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    acquisition = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2025-12-31",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Synthetic opening equipment",
            "useful_life_years": 5,
            "in_service_date": "2026-01-01",
            "residual_value": "0.00",
            "business_percentage": "100.000",
            "use_type": "FULL_BUSINESS",
        },
    )
    asset_id = acquisition["linked_fixed_asset_id"]
    register_url = f"/api/v1/fixed-assets/{asset_id}?year=2026"
    profit_loss_url = "/api/v1/reports/profit-loss?from=2026-01-01&to=2026-12-31"
    register = _read(await db_client.get(register_url))["yearly_deltas"][0]
    assert Decimal(register["opening_book_value"]) == Decimal("600")
    assert Decimal(register["closing_book_value"]) == Decimal("500")
    assert Decimal(register["planned_closing_book_value"]) == Decimal("480")
    report = _read(await db_client.get(profit_loss_url))
    assert Decimal(report["fixed_asset_depreciation"]) == Decimal("100")
    annual = await _annual(db_client)
    assert annual["profit_loss"]["fixed_asset_depreciation"] == "100.00"

    book = annual["balance_sheet"]
    opening = _cells(book, "opening")
    closing = _cells(book, "closing")
    assert opening["equipment"]["amount"] == "600.00"
    assert closing["equipment"]["status"] == "calculated"
    assert closing["equipment"]["native_amount"] == closing["equipment"]["amount"] == "500.00"
    (opening_proof,) = opening["equipment"]["evidence"]
    assert opening_proof["effective_on"] == "2026-01-01"
    assert opening_proof["period_end"] == "2025-12-31"
    (closing_proof,) = closing["equipment"]["evidence"]
    assert closing_proof["kind"] == "fixed_asset" and closing_proof["source_id"] == asset_id
    assert closing_proof["amount"] == "500.00"
    assert closing_proof["effective_on"] == closing_proof["period_end"] == "2026-10-31"

    edits = [
        _edit("capital", "opening", "600", "SYNTHETIC-OPENING-CAPITAL"),
        _edit("capital", "closing", "500", "SYNTHETIC-BOOKED-CAPITAL"),
    ]
    for position, cells in (("opening", opening), ("closing", closing)):
        edits.extend(
            _not_applicable(row, position)
            for row, value in cells.items()
            if value["status"] == "unknown" and row != "capital"
        )
    preview = _read(await db_client.post(
        f"{_ANNUAL}/2026/book-supplements/preview", json=_command(book, edits),
    ))
    assert preview["opening_totals"]["difference"] == "0.00"
    assert preview["closing_totals"]["difference"] == "0.00"
    assert preview["equity_check"]["difference"] == "0.00"
    assert preview["opening_basis"]["kind"] == "documented"
    await _book(db_client, 2025)
    assert await _book(db_client) == book

    AccountingDate.current = date(2026, 11, 16)
    assert await _book(db_client) == book
    AccountingDate.current = date(2026, 11, 30)
    month_end = _cells(await _book(db_client), "closing")["equipment"]
    assert month_end["amount"] == "490.00"
    assert month_end["evidence"][0]["period_end"] == "2026-11-30"

    AccountingDate.current = date(2027, 1, 20)
    register = _read(await db_client.get(register_url))["yearly_deltas"][0]
    assert Decimal(register["closing_book_value"]) == Decimal("480")
    annual = await _annual(db_client)
    assert annual["profit_loss"]["fixed_asset_depreciation"] == "120.00"
    historical = annual["balance_sheet"]
    assert _cells(historical, "opening")["equipment"] == opening["equipment"]
    equipment = _cells(historical, "closing")["equipment"]
    assert equipment["native_amount"] == equipment["amount"] == "480.00"
    (proof,) = equipment["evidence"]
    assert proof["source_id"] == asset_id and proof["amount"] == "480.00"
    assert proof["effective_on"] == proof["period_end"] == "2026-12-31"


@pytest.mark.parametrize(
    "acquired_on, in_service_on, net_amount, residual_value, closing_value, opening_value, carries",
    [
        pytest.param(
            "2019-01-01", "2019-01-01", "1600.00", "200.00", "200.00", "200.00", True,
            id="residual",
        ),
        pytest.param(
            "2019-01-01", "2019-01-01", "1600.00", "0.00", "0.00", "0.00", True,
            id="fully-depreciated",
        ),
        pytest.param(
            "2024-05-16", None, "1600.00", "0.00", "1600.00", "1600.00", True,
            id="pending-already-carried",
        ),
        pytest.param(
            "2025-05-16", None, "1600.00", "0.00", "1600.00", "0.00", True,
            id="pending-prior-purchase",
        ),
        pytest.param(
            "2025-12-31", None, "600.00", "0.00", "600.00", "0.00", False,
            id="pending-at-cutoff",
        ),
        pytest.param(
            "2025-12-31", "2026-01-01", "600.00", "0.00", "600.00", "0.00", False,
            id="first-year",
        ),
    ],
)
async def test_equipment_predecessor_respects_the_acquisition_and_use_cutoff(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    acquired_on: str,
    in_service_on: str | None,
    net_amount: str,
    residual_value: str,
    closing_value: str,
    opening_value: str,
    carries: bool,
) -> None:
    _freeze_accounting_clock(monkeypatch)
    seeds = await _setup(db_client)
    fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    acquisition = await _create_expense(
        db_client,
        **fields,
        net_amount=net_amount,
        expense_date=acquired_on,
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Synthetic opening equipment",
            "useful_life_years": 5,
            "in_service_date": in_service_on,
            "residual_value": residual_value,
            "business_percentage": "100.000",
            "use_type": "FULL_BUSINESS",
        },
    )
    asset_id = acquisition["linked_fixed_asset_id"]
    current = await _book(db_client)
    previous_identity = identify_book_year(UUID(seeds["company_id"]), 2025).model_dump(mode="json")
    expected_predecessor = previous_identity if carries else None
    assert current["opening_basis"]["previous_book_year"] == expected_predecessor
    assert current["currency"] == "EUR"
    opening = _cells(current, "opening")
    equipment = opening["equipment"]
    assert equipment["native_amount"] == equipment["amount"] == closing_value
    (proof,) = [item for item in equipment["evidence"] if item["kind"] == "fixed_asset"]
    assert proof["source_id"] == asset_id and proof["amount"] == closing_value
    assert proof["period_start"] == acquired_on and proof["period_end"] == "2025-12-31"

    decisions = [_edit("capital", "opening", closing_value, "SYNTHETIC-OPENING-CAPITAL")]
    decisions.extend(
        _not_applicable(row, "opening")
        for row, cell in opening.items() if row != "capital" and cell["status"] == "unknown"
    )
    url = f"{_ANNUAL}/2026/book-supplements"
    command = _command(current, decisions)
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    assert preview["opening_basis"]["kind"] == (
        "provisional_carry" if carries else "documented"
    )
    assert preview["opening_basis"]["previous_book_year"] == expected_predecessor
    assert preview["basis_version"] == current["basis_version"]
    assert preview["opening_totals"]["difference"] == "0.00"

    prior = await _annual(db_client, 2025)
    assert prior["profit_loss"]["fixed_asset_depreciation"] == "0.00"
    previous_sheet = prior["balance_sheet"]
    assert previous_sheet["currency"] == current["currency"]
    assert previous_sheet["book_year"] == previous_identity
    assert previous_sheet["supplement_version"] == 0
    for position, value in (("opening", opening_value), ("closing", closing_value)):
        previous_equipment = _cells(previous_sheet, position)["equipment"]
        assert previous_equipment["native_amount"] == value
        proofs = [item for item in previous_equipment["evidence"] if item["kind"] == "fixed_asset"]
        cutoff = date(2024 if position == "opening" else 2025, 12, 31)
        assert [item["source_id"] for item in proofs] == (
            [asset_id] if date.fromisoformat(acquired_on) <= cutoff else []
        )
    assert await _book(db_client) == current
    assert _read(await db_client.post(f"{url}/preview", json=command)) == preview
    saved = _read(await db_client.put(url, json=command))
    assert saved["opening_basis"] == preview["opening_basis"]
    assert saved["opening_totals"]["difference"] == "0.00"
    assert _cells(saved, "opening")["equipment"] == equipment
    assert await _book(db_client, 2025) == previous_sheet
    assert await _book(db_client) == saved


async def _seed_common_annual_books(
    db_client: AsyncClient,
    *,
    use_type: str = "FULL_BUSINESS",
    post_statement: Callable[[AsyncClient, Statement], Awaitable[tuple[str, dict]]] | None = None,
) -> dict:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    fields = await _purchases(db_client, zero)
    fee = await _create_expense(
        db_client,
        **fields,
        net_amount="2.00",
        expense_date="2026-02-28",
    )
    supplier = await _create_expense(
        db_client,
        **fields,
        net_amount="30.00",
        expense_date="2026-12-29",
    )
    asset = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2025-12-31",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Synthetic opening equipment",
            "useful_life_years": 5,
            "in_service_date": "2026-01-01",
            "residual_value": "0.00",
            "business_percentage": "100.000" if use_type == "FULL_BUSINESS" else "50.000",
            "use_type": use_type,
        },
    )
    paid = await _issue_sale(db_client, customer, zero, "2026-02-02")
    unpaid = await _issue_sale(db_client, customer, zero, "2026-12-31")
    await _pay(db_client, paid["id"], "120", payment_date="2026-02-05")
    annual_statement = Statement(
        "BOOK-2026",
        ALPHA,
        ("2026-01-01", "2026-12-31"),
        1000,
        (
            _movement("Owner contribution", "2026-01-05", 100, 1000),
            _movement("Processor payout", "2026-02-05", 118, 1100),
            _movement("Owner drawing", "2026-10-01", -20, 1218),
        ),
    )
    if post_statement is None:
        bank_id = await _source(db_client, annual_statement.account, annual_statement.opening)
        statement = await _bank_statement(db_client, annual_statement)
    else:
        bank_id, statement = await post_statement(db_client, annual_statement)
    entries = _read(await db_client.get(f"{_BANK}/entries"))["entries"]
    for entry in entries:
        decision = {
            "100.00": "OWNER_CONTRIBUTION",
            "-20.00": "OWNER_DRAWING",
            "118.00": "PLATFORM_SETTLEMENT",
        }[entry["amount"]]
        _read(
            await db_client.put(
                f"{_BANK}/entries/{entry['id']}/classification",
                json={
                    "expected_version": 0,
                    "classification": decision,
                    "reason": "Synthetic evidence",
                },
            )
        )

    return {
        "company_id": seeds["company_id"], "asset": asset, "fee": fee, "supplier": supplier,
        "bank_id": bank_id, "paid": paid, "unpaid": unpaid, "statement": statement,
        "entries": {entry["amount"]: entry["id"] for entry in entries},
    }


def _common_annual_book_edits(initial: dict, supplier_id: str) -> list[dict]:
    edits = [
        _edit("capital", "opening", "1600", "SYNTH-OPENING-EQUITY"),
        _edit("capital", "closing", "1768", "SYNTH-CLOSING-EQUITY"),
        _edit(
            "trade_creditors", "closing", "30", supplier_id, basis="Unpaid supplier at cutover"
        ),
        _edit("vat_payable", "closing", "0", "SYNTHETIC-NO-VAT-UNPAID", basis="No VAT owing"),
    ]
    for position in ("opening", "closing"):
        edits.extend(
            _not_applicable(row, position)
            for row, amount in _cells(initial, position).items()
            if amount["status"] == "unknown"
            and not any(edit["row_id"] == row and edit["position"] == position for edit in edits)
        )
    return edits


async def test_common_balance_sheet_stays_between_december_and_january(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _freeze_accounting_clock(monkeypatch)
    common = await _seed_common_annual_books(db_client)
    asset, fee, supplier = common["asset"], common["fee"], common["supplier"]
    bank_id, unpaid = common["bank_id"], common["unpaid"]
    initial = await _book(db_client)
    assert initial["opening_basis"]["kind"] == "undocumented"
    assert initial["closing_totals"]["difference"] is None
    edits = _common_annual_book_edits(initial, supplier["id"])
    url = f"{_ANNUAL}/2026/book-supplements"
    command = _command(initial, edits)
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    assert preview["opening_basis"]["kind"] == "documented"
    assert (
        preview["supplement_version"] == 0 and preview["basis_version"] == initial["basis_version"]
    )
    assert await _book(db_client) == initial
    assert _read(await db_client.get(f"{url}/1"), 404)["detail"]["code"] == "revision_not_found"
    saved = _read(await db_client.put(url, json=command))
    assert await _book(db_client) == saved
    assert saved["supplement_version"] == 1
    assert saved["opening_totals"] == {
        "assets": "1600.00",
        "equity": "1600.00",
        "liabilities": "0.00",
        "liabilities_and_equity": "1600.00",
        "difference": "0.00",
    }
    assert saved["closing_totals"] == {
        "assets": "1798.00",
        "equity": "1768.00",
        "liabilities": "30.00",
        "liabilities_and_equity": "1798.00",
        "difference": "0.00",
    }
    assert saved["equity_check"] == {
        "opening_equity": "1600.00",
        "closing_equity": "1768.00",
        "owner_contributions": "100.00",
        "owner_drawings": "20.00",
        "equity_result": "88.00",
        "native_profit": "88.00",
        "supplemental_profit_delta": "0.00",
        "book_profit": "88.00",
        "difference": "0.00",
        "provisional": True,
    }
    closing = _cells(saved, "closing")
    assert closing["equipment"]["evidence"][0]["source_id"] == asset["linked_fixed_asset_id"]
    assert closing["equipment"]["native_amount"] == "480.00"
    assert closing["trade_creditors"]["supplemental_amount"] == "30.00"
    assert closing["trade_creditors"]["native_amount"] is None
    assert closing["vat_payable"]["status"] == "confirmed_zero"
    assert closing["intangibles"]["status"] == "not_applicable"
    assert closing["bank"]["evidence"][0]["source_id"] == bank_id
    assert closing["bank"]["native_amount"] == "1198.00"
    assert closing["trade_debtors"]["native_amount"] == "120.00"
    audit = _read(await db_client.get(f"{url}/1"))
    assert audit["version"] == 1 and audit["previous_version"] == 0
    assert {change["decision"]["source_reference"] for change in audit["changes"]} >= {
        supplier["id"],
        "SYNTH-OPENING-EQUITY",
    }
    assert fee["id"] not in {change["decision"]["source_reference"] for change in audit["changes"]}

    january = await _pay(db_client, unpaid["id"], "120", payment_date="2027-01-12")
    assert january["due_amount"] == "0.000"
    assert await _book(db_client) == saved
    await _bank_statement(
        db_client,
        Statement(
            "BOOK-2027",
            ALPHA,
            ("2027-01-01", "2027-12-31"),
            1198,
            (_movement("January payment", "2027-01-12", 120, 1198),),
        ),
    )
    closing_after = _cells(await _book(db_client), "closing")
    assert closing_after["bank"]["native_amount"] == "1198.00"
    assert closing_after["trade_debtors"]["native_amount"] == "120.00"
    following = await _book(db_client, 2027)
    assert following["opening_basis"]["kind"] == "provisional_carry"
    assert following["opening_basis"]["previous_book_year"] == saved["book_year"]
    assert _cells(following, "opening")["trade_debtors"]["amount"] == "120.00"
    assert _cells(following, "opening")["trade_creditors"]["amount"] == "30.00"
    assert _cells(following, "closing")["trade_debtors"]["native_amount"] == "0.00"
    assert _cells(following, "closing")["bank"]["native_amount"] == "1318.00"
    assert _read(await db_client.get(f"{url}/1")) == audit

    seeded = BookBalanceSheet.model_validate(saved)
    version_id = uuid4()

    async def read_close(session: AsyncSession, predecessor: BookYearIdentity) -> PriorCloseBasis:
        assert predecessor == seeded.book_year
        return PriorCloseBasis(
            predecessor,
            "EUR",
            version_id,
            3,
            {row.id: row.closing for row in seeded.rows if row.closing is not None},
        )

    app.dependency_overrides[book_prior_close_reader] = lambda: read_close
    try:
        closed_basis = await _book(db_client, 2027)
        assert closed_basis["book_year"] == following["book_year"]
        assert closed_basis["opening_basis"]["kind"] == "prior_close"
        assert closed_basis["opening_basis"]["close_version_id"] == str(version_id)
        assert closed_basis["opening_basis"]["close_version"] == 3
        assert closed_basis["opening_totals"] == saved["closing_totals"]
        assert not _cells(closed_basis, "opening")["capital"]["can_edit"]
        prior_na = _cells(closed_basis, "opening")["intangibles"]
        assert prior_na["status"] == "not_applicable" and not prior_na["can_mark_not_applicable"]
        rejected = await db_client.post(
            f"{_ANNUAL}/2027/book-supplements/preview",
            json=_command(closed_basis, [_edit("capital", "opening", "123", "REPLACEMENT")]),
        )
        assert _read(rejected, 400)["detail"]["issues"][0]["code"] == "prior_close_locked"
    finally:
        app.dependency_overrides.pop(book_prior_close_reader)


async def test_evidenced_supplements_validate_and_append_with_no_filing_edition(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    _read(
        await db_client.put(
            "/api/v1/company",
            json={
                "name": "Generic books",
                "base_currency": "EUR",
                "country_code": "US",
            },
        )
    )
    annual = await _annual(db_client)
    assert annual["availability"] == "unsupported_country" and annual["rows"] == []
    book = annual["balance_sheet"]
    assert book["equity_check"]["book_profit"] == "0.00"
    url = f"{_ANNUAL}/2026/book-supplements"
    psp = _edit("psp_in_transit", "closing", "118", "SYNTHETIC  PSP ITEM")
    vat = _edit(
        "vat_payable",
        "closing",
        "21",
        "SYNTHETIC VAT DUE",
        basis="EUR 42 declared less EUR 21 settled by the cutoff",
    )
    for invalid, code in (
        ([_edit("cash", "period", "5", "CASH COUNT")], "invalid_position"),
        ([psp, _edit("cash", "closing", "5", "synthetic psp item")], "duplicate_evidence"),
        ([psp, psp], "duplicate_edit"),
        (
            [_edit("owner_drawings", "period", "-1", "NONCASH", mode="additional")],
            "negative_amount",
        ),
    ):
        failure = _read(await db_client.post(f"{url}/preview", json=_command(book, invalid)), 400)
        assert failure["detail"]["issues"][0]["code"] == code
    non_decimal = _edit("cash", "closing", "5e1", "CASH COUNT")
    _read(await db_client.put(url, json=_command(book, [non_decimal])), 422)
    save = _command(book, [psp, vat])
    proposed = _read(await db_client.post(f"{url}/preview", json=save))
    assert _cells(proposed, "closing")["psp_in_transit"]["amount"] == "118.00"
    assert _cells(proposed, "closing")["vat_payable"]["amount"] == "21.00"
    assert await _book(db_client) == book
    same_version = {**save, "expected_basis": "f" * 64}
    assert (
        _read(await db_client.put(url, json=same_version), 409)["detail"]["code"]
        == "basis_conflict"
    )

    answers = await asyncio.gather(
        db_client.put(url, json=save),
        db_client.put(url, json=save),
    )
    assert sorted(answer.status_code for answer in answers) == [200, 409]
    assert (
        next(answer for answer in answers if answer.status_code == 409).json()["detail"]["code"]
        == "version_conflict"
    )
    current = await _book(db_client)
    assert _cells(current, "closing")["psp_in_transit"]["supplemental_amount"] == "118.00"
    still_owed = _read(await db_client.get(f"{url}/1"))
    paid = _edit(
        "vat_payable",
        "closing",
        "0",
        "SYNTHETIC VAT PAID",
        basis="Retained settlement confirms no VAT debt on this cutoff",
    )
    second = _read(await db_client.put(url, json=_command(current, [paid])))
    assert _cells(second, "closing")["vat_payable"]["status"] == "confirmed_zero"
    revised = _read(await db_client.get(f"{url}/2"))
    assert revised["previous_version"] == 1
    assert revised["changes"][0]["previous_decision"]["amount"] == "21.00"
    assert revised["changes"][0]["decision"]["amount"] == "0.00"
    assert _read(await db_client.get(f"{url}/1")) == still_owed
    assert await _book(db_client) == second


async def test_credits_refunds_and_formal_advance_application_use_business_dates(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    standard = await _issue_sale(db_client, customer, zero, "2026-11-15")
    paid = await _pay(db_client, standard["id"], "120", payment_date="2026-11-20")
    credit = await _issue_full_credit(db_client, standard["id"], invoice_date="2026-12-15")
    refund = _read(
        await db_client.post(
            f"/api/v1/credit-notes/{credit['id']}/refunds",
            json={
                "payment_date": "2027-01-25",
                "amount": "120",
            },
        ),
        201,
    )
    formal = await _additional_formal_quote(db_client, seeds)
    advance = await _issued_advance(db_client, formal["id"], "50")
    await _pay(db_client, advance["id"], "60.50", payment_date="2026-02-05")
    final = await _issued_final(db_client, formal["id"], invoice_date="2027-01-07")
    assert Decimal(final["base_payable_before_payments"]) == Decimal("60.50")
    first = _cells(await _book(db_client), "closing")
    assert first["trade_debtors"]["amount"] == "0.00"
    assert first["other_current_debt"]["amount"] == "120.00"
    assert all(item["kind"] != "refund" for item in first["trade_debtors"]["evidence"])
    assert {item["source_id"] for item in first["other_current_debt"]["evidence"]} >= {
        standard["id"],
        credit["id"],
        paid["items"][0]["id"],
    }
    second = _cells(await _book(db_client, 2027), "closing")
    assert second["trade_debtors"]["amount"] == "60.50"
    assert second["other_current_debt"]["amount"] == "0.00"
    (application,) = [
        item for item in second["trade_debtors"]["evidence"] if item["kind"] == "application"
    ]
    assert application["amount"] == "-60.50" and application["related_invoice_id"] == final["id"]
    (refund_evidence,) = [
        item for item in second["trade_debtors"]["evidence"] if item["kind"] == "refund"
    ]
    assert refund_evidence["amount"] == "120.00"
    assert refund_evidence["related_invoice_id"] == credit["id"]
    assert refund_evidence["source_id"] == refund["items"][0]["id"]


async def test_legacy_quote_receipt_is_carried_once_through_conversion(db_client: AsyncClient):
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    rate = seeds["rates"]["NL standard (21%)"]["id"]
    quote = await _create_quote(db_client, customer, rate)
    await _accept_quote(db_client, quote["id"])
    payment = (await _record(
        db_client, quote["id"], "50", "2025-12-22", reference="Quote deposit 501",
    ))["items"][0]
    before = _cells(await _book(db_client, 2025), "closing")
    assert before["trade_debtors"]["amount"] == "0.00"
    assert before["other_current_debt"]["amount"] == "50.00"
    (advance_proof,) = before["other_current_debt"]["evidence"]
    assert (
        advance_proof["kind"], advance_proof["source_id"], advance_proof["reference"],
        advance_proof["effective_on"], advance_proof["amount"],
    ) == ("payment", payment["id"], "Quote deposit 501", "2025-12-22", "50.00")
    assert advance_proof["related_invoice_id"] is None
    assert advance_proof["related_quote_id"] == quote["id"]
    payments_url = f"/api/v1/quotes/{advance_proof['related_quote_id']}/payments"
    (logged_receipt,) = _read(await db_client.get(payments_url))["items"]
    assert logged_receipt["id"] == payment["id"]
    assert logged_receipt["payment_date"] == advance_proof["effective_on"]

    draft = _read(await db_client.post(f"/api/v1/quotes/{quote['id']}/convert"), 201)
    issued = _read(
        await db_client.post(
            f"/api/v1/invoices/{draft['id']}/status",
            json={"status": "SENT"},
        )
    )
    invoice_year = int(issued["invoice_date"][:4])
    assert invoice_year > 2025
    after = _cells(await _book(db_client, invoice_year), "closing")
    assert Decimal(after["trade_debtors"]["amount"]) == Decimal(issued["base_due_amount"])
    assert after["other_current_debt"]["amount"] == "0.00"
    (proof,) = [item for item in after["trade_debtors"]["evidence"] if item["kind"] == "payment"]
    assert proof["source_id"] == payment["id"] and proof["related_invoice_id"] == issued["id"]
    assert proof["related_quote_id"] == quote["id"]
    earlier = _cells(await _book(db_client, 2025), "closing")
    assert earlier["trade_debtors"]["amount"] == "0.00"
    assert earlier["other_current_debt"]["amount"] == "50.00"
    (earlier_proof,) = earlier["other_current_debt"]["evidence"]
    assert earlier_proof["source_id"] == payment["id"]
    assert earlier_proof["related_quote_id"] == quote["id"]


async def test_each_customer_line_evidence_reconciles_to_its_own_amount(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    invoice = await _issue_sale(db_client, customer, zero, "2025-12-12")
    quote = await _create_quote(db_client, customer, zero)
    await _accept_quote(db_client, quote["id"])
    (deposit,) = (await _record(db_client, quote["id"], "50", "2025-12-22"))["items"]

    rows = _cells(await _book(db_client, 2025), "closing")
    debtors = rows["trade_debtors"]
    customer_debt = rows["other_current_debt"]
    assert debtors["amount"] == "120.00"
    assert customer_debt["amount"] == "50.00"
    assert [(proof["source_id"], proof["amount"]) for proof in debtors["evidence"]] == [
        (invoice["id"], "120.00"),
    ]
    assert [(proof["source_id"], proof["amount"]) for proof in customer_debt["evidence"]] == [
        (deposit["id"], "50.00"),
    ]


async def test_january_receipt_memo_amount_and_delete_preserve_december(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(
        db_client, customer, seeds["rates"]["Zero (0%)"]["id"], "2025-12-12"
    )
    (receipt,) = (await _pay(db_client, invoice["id"], "80", payment_date="2026-01-12"))["items"]
    path = f"/api/v1/payments/{receipt['id']}"
    payload = {"payment_date": "2026-01-12", "amount": "80", "reference": "Corrected memo"}

    before = _cells(await _book(db_client, 2025), "closing")
    assert before["trade_debtors"]["amount"] == "120.00"
    assert before["other_current_debt"]["amount"] == "0.00"
    _read(await db_client.put(path, json=payload))
    assert _cells(await _book(db_client, 2025), "closing") == before

    _read(await db_client.put(path, json={**payload, "amount": "60"}))
    assert _cells(await _book(db_client, 2025), "closing") == before
    assert _cells(await _book(db_client), "closing")["trade_debtors"]["amount"] == "60.00"

    _read(await db_client.delete(path))
    assert _cells(await _book(db_client, 2025), "closing") == before
    assert _cells(await _book(db_client), "closing")["trade_debtors"]["amount"] == "120.00"


async def test_open_receivables_follow_cash_corrections_across_the_cutoff(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(
        db_client, customer, seeds["rates"]["Zero (0%)"]["id"], "2025-12-12"
    )
    (receipt,) = (await _pay(db_client, invoice["id"], "80", payment_date="2025-12-22"))["items"]
    path = f"/api/v1/payments/{receipt['id']}"

    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"]["amount"] == "40.00"
    _read(await db_client.put(path, json={"payment_date": "2026-01-12", "amount": "60"}))
    moved = _cells(await _book(db_client, 2025), "closing")["trade_debtors"]
    assert moved["amount"] == "120.00"
    assert all(proof["source_id"] != receipt["id"] for proof in moved["evidence"])

    _read(await db_client.put(path, json={"payment_date": "2025-12-30", "amount": "50"}))
    corrected = _cells(await _book(db_client, 2025), "closing")["trade_debtors"]
    assert corrected["amount"] == "70.00"
    (proof,) = [proof for proof in corrected["evidence"] if proof["kind"] == "payment"]
    assert (proof["effective_on"], proof["amount"], proof["source_id"]) == (
        "2025-12-30", "-50.00", receipt["id"],
    )

    _read(await db_client.delete(path))
    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"] == moved

    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(seeds["company_id"]))
        events = (await session.scalars(
            select(DocumentChainEvent)
            .where(DocumentChainEvent.event_type.in_({
                DocumentChainEventType.INVOICE_PAYMENT_UPDATED,
                DocumentChainEventType.INVOICE_PAYMENT_DELETED,
            }))
            .order_by(DocumentChainEvent.event_order)
        )).all()
    assert len(events) == 3
    assert [
        (event.metadata_json["before"]["payment_date"],
         event.metadata_json["after"]["payment_date"] if event.metadata_json["after"] else None)
        for event in events
    ] == [
        ("2025-12-22", "2026-01-12"),
        ("2026-01-12", "2025-12-30"),
        ("2025-12-30", None),
    ]
    assert Decimal(events[0].metadata_json["before"]["base_amount"]) == 80
    assert Decimal(events[0].metadata_json["after"]["base_amount"]) == 60
    assert Decimal(events[-1].metadata_json["before"]["base_amount"]) == 50
    chain = _read(await db_client.get(f"/api/v1/invoices/{invoice['id']}/document-chain"))
    for event in chain["events"]:
        if event["event_type"] in {"INVOICE_PAYMENT_UPDATED", "INVOICE_PAYMENT_DELETED"}:
            assert set(event["metadata"]) == {"payment_id", "amount"}


async def test_open_receivables_use_current_si2_basis_and_exact_revision(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    invoice = await _issue_sale(db_client, customer, zero, "2025-12-12")
    invoice_id = invoice["id"]
    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"]["amount"] == "120.00"
    for price in ("125.00", "130.00"):
        old = invoice["lines"][0]
        invoice = _read(await db_client.post(f"/api/v1/invoices/{invoice_id}/revisions", json={
            "expected_updated_at": invoice["updated_at"],
            "changes": {"lines": [{
                "line_id": old["id"], "name": old["name"], "quantity": old["quantity"],
                "unit_price": price, "vat_rate_id": zero,
            }]},
            "reason": "Corrected an undelivered invoice",
            "confirm_not_delivered": True,
        }))
    worksheet = await _annual(db_client, 2025)
    assert worksheet["profit_loss"]["profit"] == "130.00"
    debtors = _cells(worksheet["balance_sheet"], "closing")["trade_debtors"]
    assert debtors["amount"] == "130.00"
    history = _read(await db_client.get(f"/api/v1/invoices/{invoice_id}/revisions"))["items"]
    revision_id = history[0]["id"]
    assert Decimal(history[0]["after_snapshot"]["invoice"]["base_total_incl_vat"]) == 130
    assert {(proof["source_id"], proof["amount"]) for proof in debtors["evidence"]} == {
        (invoice_id, "130.00"), (revision_id, None),
    }
    assert all(proof["related_invoice_id"] == invoice_id for proof in debtors["evidence"])


def _use_legacy_cash_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate legacy app writes without modifying an append-only event."""
    async def append_legacy(session: AsyncSession, **values: object) -> DocumentChainEvent:
        metadata = values.pop("metadata")
        assert isinstance(metadata, dict)
        event = DocumentChainEvent(**values, metadata_json={
            "payment_id": str(metadata["payment_id"]),
            "amount": str(metadata["amount"]),
        })
        session.add(event)
        await session.flush()
        return event

    monkeypatch.setattr(payment_service, "append_document_chain_event", append_legacy)


async def test_detected_historic_payment_edit_and_delete_are_explicitly_unknown(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    first = await _issue_sale(db_client, customer, zero, "2020-10-01")
    second = await _issue_sale(db_client, customer, zero, "2020-11-01")
    edited = (await _pay(db_client, first["id"], "30", payment_date="2020-10-02"))["items"][0]
    removed = (await _pay(db_client, second["id"], "20", payment_date="2020-11-02"))["items"][0]
    assert _cells(await _book(db_client, 2020), "closing")["trade_debtors"]["amount"] == "190.00"
    _use_legacy_cash_events(monkeypatch)
    _read(
        await db_client.put(
            f"/api/v1/payments/{edited['id']}",
            json={
                "amount": "30",
                "payment_date": "2021-01-02",
            },
        )
    )
    _read(await db_client.delete(f"/api/v1/payments/{removed['id']}"))
    historical = await _book(db_client, 2020)
    debtors = _cells(historical, "closing")["trade_debtors"]
    assert debtors["status"] == "unknown" and debtors["amount"] is None
    assert debtors["native_amount"] == "240.00" and not debtors["can_mark_not_applicable"]
    unavailable = [item for item in debtors["evidence"] if item["kind"] == "history_unavailable"]
    assert {item["source_id"] for item in unavailable} == {edited["id"], removed["id"]}
    assert all(item["effective_on"] == "2020-12-31" for item in unavailable)
    detail = _read(await db_client.post(
        f"{_ANNUAL}/2020/book-supplements/preview",
        json=_command(historical, [_not_applicable("trade_debtors", "closing")]),
    ), 400)["detail"]
    assert detail["issues"][0]["code"] == "native_evidence_conflict"


async def test_latest_dated_receipt_mutation_resolves_legacy_history_for_that_receipt(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(db_client, customer, zero, "2025-12-01")
    other_invoice = await _issue_sale(db_client, customer, zero, "2026-02-01")
    (receipt,) = (await _pay(db_client, invoice["id"], "40", payment_date="2026-01-12"))["items"]
    (other_receipt,) = (await _pay(
        db_client, other_invoice["id"], "30", payment_date="2026-02-03",
    ))["items"]
    path = f"/api/v1/payments/{receipt['id']}"
    january = {"payment_date": "2026-01-12", "amount": "40"}
    original = _cells(await _book(db_client, 2025), "closing")["trade_debtors"]
    assert original["amount"] == "120.00"

    with monkeypatch.context() as legacy:
        _use_legacy_cash_events(legacy)
        _read(await db_client.put(path, json={**january, "reference": "Legacy memo"}))
    opaque = _cells(await _book(db_client, 2025), "closing")["trade_debtors"]
    assert (opaque["status"], opaque["amount"], opaque["native_amount"]) == (
        "unknown", None, "120.00",
    )
    (unknown,) = [proof for proof in opaque["evidence"] if proof["kind"] == "history_unavailable"]
    assert (unknown["source_id"], unknown["effective_on"]) == (receipt["id"], "2025-12-31")

    _read(await db_client.put(f"/api/v1/payments/{other_receipt['id']}", json={
        "payment_date": "2026-02-03", "amount": "25",
    }))
    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"] == opaque

    _read(await db_client.put(path, json={**january, "reference": "Dated January memo"}))
    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"] == original
    with monkeypatch.context() as legacy:
        _use_legacy_cash_events(legacy)
        _read(await db_client.put(path, json={**january, "reference": "Second legacy memo"}))
    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"] == opaque

    _read(await db_client.put(path, json={**january, "payment_date": "2025-12-24"}))
    corrected = _cells(await _book(db_client, 2025), "closing")["trade_debtors"]
    assert corrected["amount"] == corrected["native_amount"] == "80.00"
    assert all(proof["kind"] != "history_unavailable" for proof in corrected["evidence"])
    (proof,) = [proof for proof in corrected["evidence"] if proof["kind"] == "payment"]
    assert (proof["source_id"], proof["effective_on"], proof["amount"]) == (
        receipt["id"], "2025-12-24", "-40.00",
    )
    _read(await db_client.delete(path))
    assert _cells(await _book(db_client, 2025), "closing")["trade_debtors"] == original

    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(seeds["company_id"]))
        events = (await session.scalars(
            select(DocumentChainEvent)
            .where(DocumentChainEvent.invoice_id == UUID(invoice["id"]))
            .where(DocumentChainEvent.event_type.in_({
                DocumentChainEventType.INVOICE_PAYMENT_UPDATED,
                DocumentChainEventType.INVOICE_PAYMENT_DELETED,
            }))
            .order_by(DocumentChainEvent.event_order)
        )).all()
    assert len(events) == 5
    assert all(event.metadata_json["payment_id"] == receipt["id"] for event in events)
    assert set(events[0].metadata_json) == set(events[2].metadata_json) == {"payment_id", "amount"}
    assert [
        (event.metadata_json["before"]["payment_date"],
         event.metadata_json["after"]["payment_date"] if event.metadata_json["after"] else None)
        for event in (events[1], events[3], events[4])
    ] == [
        ("2026-01-12", "2026-01-12"),
        ("2026-01-12", "2025-12-24"),
        ("2025-12-24", None),
    ]


async def test_opaque_legacy_deletion_can_use_a_separate_dated_cash_source(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(
        db_client, customer, seeds["rates"]["Zero (0%)"]["id"], "2025-12-12"
    )
    (receipt,) = (await _pay(db_client, invoice["id"], "60", payment_date="2025-12-22"))["items"]
    _use_legacy_cash_events(monkeypatch)
    _read(await db_client.delete(f"/api/v1/payments/{receipt['id']}"))

    sheet = await _book(db_client, 2025)
    rows = _cells(sheet, "closing")
    debtors = rows["trade_debtors"]
    assert debtors["status"] == "unknown" and debtors["amount"] is None
    assert debtors["native_amount"] == "120.00"
    assert rows["other_current_debt"]["amount"] == "0.00"
    assert [(proof["kind"], proof["source_id"], proof["amount"])
            for proof in debtors["evidence"]] == [
        ("invoice_issuance", invoice["id"], "120.00"),
        ("history_unavailable", receipt["id"], None),
    ]
    url = f"{_ANNUAL}/2025/book-supplements"
    command = _command(sheet, [_edit(
        "trade_debtors", "closing", "60", "2025 year-end receivables ledger and receipt #501",
        basis=("The entire 2025 closing ledger contains only the EUR 120 invoice less the "
               "archived EUR 60 receipt dated 2025-12-22."),
    )])
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    assert _cells(preview, "closing")["trade_debtors"]["amount"] == "60.00"
    assert await _book(db_client, 2025) == sheet
    saved = _read(await db_client.put(url, json=command))
    supplemented = _cells(saved, "closing")["trade_debtors"]
    assert supplemented["amount"] == "60.00"
    assert supplemented["native_amount"] == "120.00"
    assert supplemented["supplemental_amount"] == "-60.00"


@pytest.mark.parametrize("legacy_deletion", [False, True])
async def test_january_refund_changes_preserve_prior_customer_debt(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    legacy_deletion: bool,
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(db_client, customer, zero, "2025-11-15")
    await _pay(db_client, invoice["id"], "120", payment_date="2025-11-20")
    credit = await _issue_full_credit(db_client, invoice["id"], invoice_date="2025-12-15")
    (refund,) = _read(await db_client.post(
        f"/api/v1/credit-notes/{credit['id']}/refunds", json={
            "payment_date": "2026-01-12", "amount": "120",
        },
    ), 201)["items"]
    path = f"/api/v1/payments/{refund['id']}"
    before = _cells(await _book(db_client, 2025), "closing")
    debt = before["other_current_debt"]
    assert debt["amount"] == "120.00"
    assert sum(Decimal(proof["amount"]) for proof in debt["evidence"]) == Decimal("120")
    _read(await db_client.put(path, json={"payment_date": "2026-01-12", "amount": "60"}))
    assert _cells(await _book(db_client, 2025), "closing") == before
    assert _cells(await _book(db_client), "closing")["other_current_debt"]["amount"] == "60.00"

    if legacy_deletion:
        _use_legacy_cash_events(monkeypatch)
    _read(await db_client.delete(path))
    assert _cells(await _book(db_client, 2025), "closing") == before
    assert _cells(await _book(db_client), "closing")["other_current_debt"]["amount"] == "120.00"


async def test_opaque_legacy_quote_receipt_only_affects_customer_debt(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    await _issue_sale(db_client, customer, zero, "2025-12-12")
    quote = await _create_quote(db_client, customer, zero)
    await _accept_quote(db_client, quote["id"])
    (deposit,) = (await _record(db_client, quote["id"], "50", "2025-12-22"))["items"]

    _use_legacy_cash_events(monkeypatch)
    _read(await db_client.delete(f"/api/v1/payments/{deposit['id']}"))
    after = _cells(await _book(db_client, 2025), "closing")
    assert after["trade_debtors"]["amount"] == "120.00"
    assert after["other_current_debt"]["status"] == "unknown"
    (proof,) = after["other_current_debt"]["evidence"]
    assert (proof["kind"], proof["source_id"]) == ("history_unavailable", deposit["id"])
    assert proof["related_quote_id"] == quote["id"]


async def test_other_company_legacy_sources_and_book_history_are_isolated(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    rate = seeds["rates"]["Zero (0%)"]["id"]
    own = await _issue_sale(db_client, customer, rate, "2026-05-07")
    own_purchase = await _create_expense(db_client, **await _purchases(db_client, rate))
    foreign_invoice, foreign_customer = uuid4(), uuid4()
    async with admin_session_maker() as admin:
        other = Company(name="Synthetic other legal owner", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_id = other.id
        await admin.execute(
            text("""
            INSERT INTO customer SELECT (jsonb_populate_record(
                NULL::customer, to_jsonb(c) || jsonb_build_object(
                    'id', CAST(:foreign AS uuid), 'company_id', CAST(:company AS uuid)
                )
            )).* FROM customer AS c WHERE c.id = :original
        """),
            {"foreign": foreign_customer, "company": other_id, "original": UUID(customer)},
        )
        await admin.execute(
            text("""
            INSERT INTO invoice SELECT (jsonb_populate_record(
                NULL::invoice, to_jsonb(i) || jsonb_build_object(
                    'id', CAST(:foreign AS uuid), 'company_id', CAST(:company AS uuid),
                    'customer_id', CAST(:customer AS uuid), 'base_total_incl_vat', 9999
                )
            )).* FROM invoice AS i WHERE i.id = :original
        """),
            {
                "foreign": foreign_invoice,
                "company": other_id,
                "customer": foreign_customer,
                "original": UUID(own["id"]),
            },
        )
        await admin.execute(
            text("""
            INSERT INTO expense SELECT (jsonb_populate_record(
                NULL::expense, to_jsonb(e) || jsonb_build_object(
                    'id', CAST(:foreign AS uuid), 'company_id', CAST(:company AS uuid),
                    'expense_date', DATE '2025-06-14'
                )
            )).* FROM expense AS e WHERE e.id = :original
        """),
            {"foreign": uuid4(), "company": other_id, "original": UUID(own_purchase["id"])},
        )
        await admin.commit()

    sheet = await _book(db_client)
    assert sheet["opening_basis"]["previous_book_year"] is None
    read = _cells(sheet, "closing")["trade_debtors"]
    assert read["amount"] == "120.00"
    assert {proof["source_id"] for proof in read["evidence"]} == {own["id"]}
    assert str(foreign_invoice) not in str(sheet)
    url = f"{_ANNUAL}/2026/book-supplements"
    _read(await db_client.put(url, json=_command(sheet, [_edit("cash", "closing", "2", "CASH")])))
    async with runtime_session_maker() as runtime:
        await set_rls_company(runtime, other_id)
        assert not (await runtime.scalars(select(BookYear))).all()
        assert not (await runtime.scalars(select(BookSupplementRevisionRecord))).all()
        await set_rls_company(runtime, UUID(seeds["company_id"]))
        assert (await runtime.scalars(select(BookYear.id))).one() == UUID(sheet["book_year"]["id"])
        assert (await runtime.scalars(select(BookSupplementRevisionRecord.version))).one() == 1
        with pytest.raises(DBAPIError):
            await runtime.execute(text("UPDATE book_supplement_decision SET amount = 3"))
