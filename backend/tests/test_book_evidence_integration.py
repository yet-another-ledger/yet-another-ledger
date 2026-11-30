"""Cutoff-specific balance evidence, bank coverage and revision history."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_import_integration import IMPORTS, _upload
from test_bank_integration import ENTRIES, _confirm_path, _register_source
from test_bank_owner_integration import YEAR_TOTALS, _manual, _owner_history
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    FEB,
    YEAR,
    Movement,
    Statement,
    _camt,
    _new_import,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import (
    _ANNUAL,
    _bank_statement,
    _book,
    _cells,
    _command,
    _edit,
    _movement,
    _not_applicable,
    _setup,
    _use_legacy_cash_events,
)
from test_expense_bookkeeping_integration import _create_expense
from test_income_tax_integration import _issue_sale, _purchases, _read
from test_m12_refund_integration import _pay
from test_quote_payment_integration import _create_customer

from jai.api.reports import book_prior_close_reader
from jai.config import get_settings
from jai.db import set_rls_company
from jai.main import app
from jai.models.bank import BankSource
from jai.models.book_year import (
    BookSupplementBankAllocationRecord,
    BookSupplementDecisionRecord,
    BookSupplementRevisionRecord,
)
from jai.models.company import Company
from jai.schemas.income_tax import BookBalanceSheet, BookYearIdentity
from jai.services.reporting import book_balance

pytestmark = pytest.mark.integration
_CHARLIE = "NL15TEST0000000003"
_DELTA = "NL85TEST0000000004"
_OVERDRAFT = "NL68MOCK2718281828"
_SUPPLEMENTS = f"{_ANNUAL}/2026/book-supplements"


def _formatted_iban(iban: str) -> str:
    return " ".join(iban[start:start + 4] for start in range(0, len(iban), 4)).lower()


def _allocate(
    position: str, amounts: dict[str, str], mode: str = "additional",
    *, source_reference: str = "Portal balance records 1–2",
) -> dict:
    return {
        "row_id": "bank",
        "position": position,
        "decision": {
            "kind": "bank_amount",
            "mode": mode,
            "basis": "Independent portal balance on the requested cutoff",
            "source_reference": source_reference,
            "bank_allocations": [
                {"source_id": source_id, "amount": amount} for source_id, amount in amounts.items()
            ],
        },
    }


async def test_verified_deposits_and_overdraft_reconcile_without_netting_between_banks(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    deposit = await _source(db_client, ALPHA, 1000)
    overdraft = await _source(db_client, _OVERDRAFT, -200)
    path = await _new_import(db_client, "xml", _camt(
        Statement("Reserve Bank", ALPHA, YEAR, 1000),
    ))
    await _ready(db_client, path)
    path = await _new_import(db_client, "xml", _camt(
        Statement("Operating Account Overdraft", _OVERDRAFT, YEAR, -200),
    ))
    await _ready(db_client, path)
    overdraft_import = path.rsplit("/", 1)[1]
    ledger = _read(await db_client.get(ENTRIES))
    assert {item["source_id"]: item["balance"] for item in ledger["balances"]} == {
        deposit: "1000.00", overdraft: "-200.00",
    }

    book = await _book(db_client)
    edits = []
    for position in ("opening", "closing"):
        cells = _cells(book, position)
        bank, debt = cells["bank"], cells["other_current_debt"]
        assert (bank["native_amount"], bank["amount"]) == ("1000.00", "1000.00")
        assert (debt["native_amount"], debt["amount"]) == ("200.00", "200.00")
        assert {
            account["source_id"]: account["native_amount"] for account in bank["bank_accounts"]
        } == {
            deposit: "1000.00", overdraft: "-200.00",
        }
        assert debt["bank_accounts"] == []
        assert any(
            item["bank_source_id"] == overdraft and item["bank_import_id"] == overdraft_import
            and item["amount"] == "-200.00" for item in debt["evidence"]
        )
        assert not any(item["bank_source_id"] == deposit for item in debt["evidence"])
        edits.append(_edit("capital", position, "800", f"Capital ledger at {position}"))
        edits.extend(
            _not_applicable(row, position) for row, value in cells.items()
            if value["status"] == "unknown" and value["can_mark_not_applicable"]
            and row != "capital"
        )
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, edits)))
    for position in ("opening", "closing"):
        assert saved[f"{position}_totals"] == {
            "assets": "1000.00", "equity": "800.00", "liabilities": "200.00",
            "liabilities_and_equity": "1000.00", "difference": "0.00",
        }
    assert saved["equity_check"]["difference"] == "0.00"
    audit = (await db_client.get(f"{_SUPPLEMENTS}/1")).content

    for reference in (overdraft, _formatted_iban(_OVERDRAFT), overdraft_import):
        duplicate = _edit("other_current_debt", "closing", "200", reference, mode="additional")
        rejected = _read(await db_client.post(
            f"{_SUPPLEMENTS}/preview", json=_command(saved, [duplicate]),
        ), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": "other_current_debt", "position": "closing"},
        ]
    other_debt = _edit(
        "other_current_debt", "closing", "45", "Independent loan with six months remaining",
        mode="additional",
    )
    augmented = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(saved, [other_debt]),
    ))
    debt = _cells(augmented, "closing")["other_current_debt"]
    assert (debt["native_amount"], debt["supplemental_amount"], debt["amount"]) == (
        "200.00", "45.00", "245.00",
    )
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit

    following = await _book(db_client, 2027)
    assert following["opening_basis"]["kind"] == "provisional_carry"
    assert following["opening_totals"] == saved["closing_totals"]
    seeded = BookBalanceSheet.model_validate(saved)
    version_id = uuid4()

    async def read_close(
        session: AsyncSession, predecessor: BookYearIdentity,
    ) -> book_balance.PriorCloseBasis:
        return book_balance.PriorCloseBasis(
            predecessor, "EUR", version_id, 1,
            {row.id: row.closing for row in seeded.rows if row.closing is not None},
        )

    app.dependency_overrides[book_prior_close_reader] = lambda: read_close
    try:
        trusted = await _book(db_client, 2027)
    finally:
        app.dependency_overrides.pop(book_prior_close_reader)
    assert trusted["opening_basis"]["close_version_id"] == str(version_id)
    assert trusted["opening_totals"] == saved["closing_totals"]
    for row in ("bank", "other_current_debt"):
        prior = _cells(saved, "closing")[row]
        previous = _cells(following, "opening")[row]
        closed = _cells(trusted, "opening")[row]
        assert previous["amount"] == closed["amount"] == prior["amount"]
        assert closed["evidence"][1:] == prior["evidence"]
        assert any(item["bank_import_id"] == overdraft_import for item in previous["evidence"])
        assert not closed["can_edit"]


@pytest.mark.parametrize("signed", [-200, 0])
async def test_blank_and_only_verified_negative_or_zero_bank_balances(
    db_client: AsyncClient, statement_storage, signed: int,
) -> None:
    await _setup(db_client)
    account = (await _register_source(db_client, {"label": "Operating", "iban": _OVERDRAFT}))["id"]
    blank = _cells(await _book(db_client), "closing")
    for row in ("bank", "other_current_debt"):
        cell = blank[row]
        assert (cell["status"], cell["native_amount"], cell["amount"]) == ("unknown", None, None)
    assert any(
        item["bank_source_id"] == account for item in blank["other_current_debt"]["evidence"]
    )

    _read(await db_client.post(_confirm_path(account), json={
        "expected_version": 0, "opening_date": YEAR[0], "balance": str(signed),
    }))
    await _bank_statement(db_client, Statement("Operating bank proof", _OVERDRAFT, YEAR, signed))
    verified = _cells(await _book(db_client), "closing")
    assert (verified["bank"]["status"], verified["bank"]["amount"]) == ("confirmed_zero", "0.00")
    assert verified["other_current_debt"]["amount"] == f"{abs(signed)}.00"

    missing = (await _register_source(db_client, {"label": "Reserve", "iban": ALPHA}))["id"]
    partial = _cells(await _book(db_client), "closing")
    assert (partial["bank"]["native_amount"], partial["bank"]["amount"]) == ("0.00", None)
    debt = partial["other_current_debt"]
    assert debt["amount"] is None
    assert debt["native_amount"] == f"{abs(signed)}.00"
    assert any(item["bank_source_id"] == missing for item in debt["evidence"])
    assert any(item["bank_source_id"] == account for item in debt["evidence"]) == bool(signed)


@pytest.mark.parametrize("verified", [-200, -205, 25])
async def test_manual_overdraft_carries_and_rechecks_later_signed_statement(
    db_client: AsyncClient, statement_storage, verified: int,
) -> None:
    await _setup(db_client)
    date_range = ("2025-01-01", "2025-12-31")
    deposit = await _source(db_client, ALPHA, 1000, date=date_range[0])
    overdraft = await _source(db_client, _OVERDRAFT, verified, date=date_range[0])
    url = f"{_ANNUAL}/2025/book-supplements"
    original = await _book(db_client, 2025)
    source = "Separate signed bank balance confirmations"
    bank = _allocate("closing", {deposit: "1000", overdraft: "-200"}, source_reference=source)
    debt = _edit(
        "other_current_debt", "closing", "45", "Independent operating loan",
        mode="additional",
    )
    duplicate = _edit(
        "other_current_debt", "closing", "200", _formatted_iban(_OVERDRAFT), mode="additional",
    )
    rejected = _read(await db_client.post(
        f"{url}/preview", json=_command(original, [bank, duplicate]),
    ), 400)
    assert {item["row_id"] for item in rejected["detail"]["issues"]} == {
        "bank", "other_current_debt",
    }
    assert all(item["code"] == "duplicate_evidence" for item in rejected["detail"]["issues"])
    saved = _read(await db_client.put(url, json=_command(original, [bank, debt])))
    revision = await db_client.get(f"{url}/1")
    changes = {item["row_id"]: item for item in _read(revision)["changes"]}
    assert changes["bank"]["decision"]["amount"] == "800.00"
    assert changes["bank"]["effective_amount"] == "1000.00"
    assert changes["other_current_debt"]["effective_amount"] == "245.00"
    assert {item["source_id"]: item["amount"] for item in (
        changes["bank"]["decision"]["bank_allocations"]
    )} == {deposit: "1000.00", overdraft: "-200.00"}

    next_year = await _book(db_client)
    for book, position in ((saved, "closing"), (next_year, "opening")):
        cells = _cells(book, position)
        bank_amount, debt_amount = cells["bank"], cells["other_current_debt"]
        assert (bank_amount["supplemental_amount"], bank_amount["amount"]) == (
            "1000.00", "1000.00",
        )
        assert (debt_amount["supplemental_amount"], debt_amount["amount"]) == (
            "245.00", "245.00",
        )
        signed = next(
            item for item in debt_amount["evidence"] if item["bank_source_id"] == overdraft
        )
        assert (signed["source_id"], signed["amount"]) == (source, "-200.00")

    await _bank_statement(
        db_client, Statement("Replacement deposit proof", ALPHA, date_range, 1000),
    )
    await _bank_statement(
        db_client, Statement("Replacement overdraft proof", _OVERDRAFT, date_range, verified),
    )
    for book, position in ((await _book(db_client, 2025), "closing"),
                           (await _book(db_client), "opening")):
        cells = _cells(book, position)
        bank_amount, debt_amount = cells["bank"], cells["other_current_debt"]
        assert bank_amount["supplement_status"] == (
            "superseded" if verified == -200 else "needs_review"
        )
        assert bank_amount["amount"] == (None if verified > 0 else "1000.00")
        assert debt_amount["native_amount"] == f"{max(-verified, 0)}.00"
        assert debt_amount["supplemental_amount"] == "45.00"
        assert debt_amount["amount"] == ("245.00" if verified == -200 else None)
        if verified != -200:
            assert bank_amount["bank_discrepancies"] == [{
                "source_id": overdraft, "manual_amount": "-200.00",
                "native_amount": f"{verified}.00", "difference": f"{verified + 200}.00",
            }]
    assert (await db_client.get(f"{url}/1")).content == revision.content


@pytest.mark.parametrize(("first_row", "alias"), [
    ("long_term_debt", "iban"), ("bank", "iban"), ("bank", "uuid"),
])
async def test_typed_overdraft_and_term_debt_reject_same_cutoff_account_in_either_order(
    db_client: AsyncClient, first_row: str, alias: str,
) -> None:
    await _setup(db_client)
    account = await _source(db_client, _OVERDRAFT, -200)
    bank = _allocate("closing", {account: "-200"}, source_reference="December bank balance letter")
    debt = _edit(
        "long_term_debt", "closing", "200",
        _formatted_iban(_OVERDRAFT) if alias == "iban" else account.upper(),
        basis="Operating account overdraft balance repayable on demand",
    )
    first, second = (bank, debt) if first_row == "bank" else (debt, bank)
    original = await _book(db_client)
    command = _command(original, [first])
    _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    before = _read(await db_client.put(_SUPPLEMENTS, json=command))
    revision = await db_client.get(f"{_SUPPLEMENTS}/1")
    (change,) = _read(revision)["changes"]
    assert change["row_id"] == first_row
    cells = _cells(before, "closing")
    assert cells["long_term_debt"]["amount"] == ("200.00" if first == debt else None)
    assert cells["other_current_debt"]["amount"] == ("200.00" if first == bank else None)

    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        rejected = _read(await verb(route, json=_command(before, [second])), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": second["row_id"], "position": "closing"},
        ]
    assert await _book(db_client) == before
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == revision.content
    _read(await db_client.get(f"{_SUPPLEMENTS}/2"), 404)


async def test_mixed_bank_balances_keep_distinct_same_amount_debts(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    deposit = await _source(db_client, ALPHA, 200)
    overdraft = await _source(db_client, _OVERDRAFT, -200)
    book = await _book(db_client)
    bank = _allocate(
        "closing", {deposit: "200", overdraft: "-200"}, source_reference="Bank balance letters",
    )
    duplicate = _edit("long_term_debt", "closing", "200", _OVERDRAFT)
    rejected = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [bank, duplicate]),
    ), 400)
    assert {item["row_id"]: item["code"] for item in rejected["detail"]["issues"]} == {
        "bank": "duplicate_evidence", "long_term_debt": "duplicate_evidence",
    }
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    deposit_reference = _edit(
        "long_term_debt", "closing", "200", _formatted_iban(ALPHA),
        basis="Separate credit facility recorded alongside the deposit account",
    )
    preview = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [bank, deposit_reference]),
    ))
    assert _cells(preview, "closing")["long_term_debt"]["amount"] == "200.00"

    debts = [
        _edit("long_term_debt", "closing", "200", "Signed equipment loan agreement FAC-29 §4"),
        _edit("trade_creditors", "closing", "200", "Supplier invoice SUP-228 balance"),
        _edit("vat_payable", "closing", "200", "VAT return NL-2026-Q4 box 5g"),
    ]
    command = _command(book, [bank, *debts])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet, position in (
        (preview, "closing"), (saved, "closing"), (await _book(db_client, 2027), "opening"),
    ):
        cells = _cells(sheet, position)
        assert cells["bank"]["amount"] == "200.00"
        assert cells["bank"]["supplement"]["amount"] == "0.00"
        assert cells["other_current_debt"]["amount"] == "200.00"
        assert all(cells[edit["row_id"]]["amount"] == "200.00" for edit in debts)
        assert {item["bank_source_id"]: item["amount"] for item in cells["bank"]["evidence"]
                if item["kind"] == "book_supplement"} == {deposit: "200.00", overdraft: "-200.00"}


async def test_saved_duplicate_overdraft_and_term_debt_are_reviewed_without_rewriting_history(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(db_client)
    account = await _source(db_client, _OVERDRAFT, -200)
    bank = _allocate("closing", {account: "-200"}, source_reference="December bank balance letter")
    debt = _edit("long_term_debt", "closing", "200", _OVERDRAFT)
    before = await _book(db_client)
    resolver = book_balance.resolve_bank_reference
    with monkeypatch.context() as earlier:
        # Retain a revision produced by the behavior before account matching for term debt.
        earlier.setattr(
            book_balance, "resolve_bank_reference",
            lambda index, reference, **kwargs: None if reference == _OVERDRAFT else resolver(
                index, reference, **kwargs,
            ),
        )
        old = _read(await db_client.put(_SUPPLEMENTS, json=_command(before, [bank, debt])))
    cells = _cells(old, "closing")
    assert cells["other_current_debt"]["amount"] == cells["long_term_debt"]["amount"] == "200.00"
    revision = await db_client.get(f"{_SUPPLEMENTS}/1")
    changes = {item["row_id"]: item for item in _read(revision)["changes"]}
    assert changes["bank"]["decision"]["bank_allocations"] == [
        {"source_id": account, "amount": "-200.00"},
    ]

    current = await _book(db_client)
    following = await _book(db_client, 2027)
    assert following["opening_basis"]["kind"] == "provisional_carry"
    for sheet, position, origin in (
        (current, "closing", "local"), (following, "opening", "inherited"),
    ):
        cells = _cells(sheet, position)
        for edit in (bank, debt):
            cell = cells[edit["row_id"]]
            assert (cell["amount"], cell["supplement_status"], cell["supplement_origin"]) == (
                None, "needs_review", origin,
            )
            assert cell["supplement"]["source_reference"] == edit["decision"]["source_reference"]
        assert cells["other_current_debt"]["amount"] is None
        assert cells["bank"]["supplement"]["bank_allocations"] == [
            {"source_id": account, "amount": "-200.00"},
        ]

    independent = _edit("long_term_debt", "closing", "200", "Signed loan FAC-422 §3")
    command = _command(current, [independent])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet, position in (
        (preview, "closing"), (saved, "closing"), (await _book(db_client, 2027), "opening"),
    ):
        cells = _cells(sheet, position)
        assert cells["bank"]["amount"] == "0.00"
        assert cells["other_current_debt"]["amount"] == "200.00"
        assert cells["long_term_debt"]["amount"] == "200.00"
        assert cells["long_term_debt"]["supplement"]["source_reference"] == "Signed loan FAC-422 §3"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == revision.content


async def test_documented_historical_scalar_overdraft_carries_with_its_source(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    prior = await _book(db_client, 2025)
    source = "Archived statement before registering bank accounts"
    edit = _edit("bank", "closing", "-128.91", source)
    url = f"{_ANNUAL}/2025/book-supplements"
    for conflicting in (
        _not_applicable("other_current_debt", "closing"),
        _edit("other_current_debt", "closing", "20", "This is the entire debt row"),
    ):
        rejected = _read(await db_client.post(
            f"{url}/preview", json=_command(prior, [edit, conflicting]),
        ), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "native_evidence_conflict", "row_id": "other_current_debt",
             "position": "closing"},
        ]
    saved = _read(await db_client.put(
        url, json=_command(prior, [edit]),
    ))
    following = await _book(db_client)
    assert following["opening_basis"]["previous_book_year"] == saved["book_year"]
    for sheet, position in ((saved, "closing"), (following, "opening")):
        cells = _cells(sheet, position)
        bank, debt = cells["bank"], cells["other_current_debt"]
        assert (bank["amount"], bank["supplement"]["amount"]) == ("0.00", "-128.91")
        assert bank["bank_accounts"] == []
        assert (debt["amount"], debt["supplemental_amount"]) == ("128.91", "128.91")
        proof = next(item for item in debt["evidence"] if item["kind"] == "book_supplement")
        assert (proof["source_id"], proof["amount"], proof["bank_source_id"]) == (
            source, "-128.91", None,
        )


@pytest.mark.parametrize("historical_amount", ["125.00", "0.00"])
async def test_partial_bank_supplement_establishes_quiet_predecessor_while_active(
    db_client: AsyncClient, historical_amount: str,
) -> None:
    await _setup(db_client)
    main = (await _register_source(db_client, {"label": "Main", "iban": ALPHA}))["id"]
    reserve = (await _register_source(db_client, {"label": "Reserve", "iban": BRAVO}))["id"]
    historical_url = f"{_ANNUAL}/2024/book-supplements"

    reference = "Main account cutoff balance on 2024-12-31"
    partial = _allocate("closing", {main: historical_amount}, source_reference=reference)
    historical = _read(await db_client.put(
        historical_url, json=_command(await _book(db_client, 2024), [partial]),
    ))
    bank = _cells(historical, "closing")["bank"]
    assert bank["amount"] is None and bank["status"] == "unknown"
    assert bank["supplement_status"] == "applied"
    assert bank["supplemental_amount"] == historical_amount
    assert historical["closing_totals"]["assets"] is None
    (proof,) = [item for item in bank["evidence"] if item["kind"] == "book_supplement"]
    assert (proof["source_id"], proof["bank_source_id"], proof["amount"]) == (
        reference, main, historical_amount,
    )
    first_revision = await db_client.get(f"{historical_url}/1")
    (change,) = _read(first_revision)["changes"]
    assert change["decision"]["amount"] == historical_amount
    assert change["decision"]["bank_allocations"] == [
        {"source_id": main, "amount": historical_amount},
    ]
    assert change["effective_amount"] is None

    current = await _book(db_client)
    quiet = await _book(db_client, 2025)
    assert quiet["supplement_version"] == 0
    assert quiet["opening_basis"]["previous_book_year"] == historical["book_year"]
    assert quiet["opening_basis"]["kind"] == "provisional_carry"
    assert current["opening_basis"]["kind"] == "provisional_carry"
    assert current["opening_basis"]["previous_book_year"] == quiet["book_year"]
    for book, position in ((quiet, "opening"), (quiet, "closing"), (current, "opening")):
        bank = _cells(book, position)["bank"]
        assert bank["amount"] is None and bank["status"] == "unknown"
        assert book[f"{position}_totals"]["assets"] is None
    opening = _cells(current, "opening")
    assert opening["bank"]["supplement"] is None
    (carry,) = [item for item in opening["bank"]["evidence"] if item["kind"] == "provisional_carry"]
    assert carry["source_id"] == quiet["book_year"]["id"] and carry["amount"] is None

    complete_opening = [
        _allocate(
            "opening", {main: "0", reserve: "0"}, source_reference="2026 bank cutoff records",
        ),
        _edit("capital", "opening", "0", "2026 opening equity review"),
        *(
            _not_applicable(row, "opening")
            for row, cell in opening.items() if cell["status"] == "unknown"
            and cell["can_mark_not_applicable"] and row not in {"bank", "capital"}
        ),
    ]
    command = _command(current, complete_opening)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    assert await _book(db_client) == saved
    for sheet in (preview, saved):
        assert sheet["opening_basis"] == current["opening_basis"]
        assert sheet["opening_totals"]["difference"] == "0.00"
        assert _cells(sheet, "opening")["bank"]["amount"] == "0.00"
        assert _cells(sheet, "closing")["bank"]["amount"] is None
        assert sheet["closing_totals"]["assets"] is None

    removal = {**partial, "decision": None}
    _read(await db_client.put(historical_url, json=_command(historical, [removal])))
    corrected = await _book(db_client)
    assert corrected["opening_basis"]["kind"] == "documented"
    assert corrected["opening_basis"]["previous_book_year"] is None
    assert (await db_client.get(f"{historical_url}/1")).content == first_revision.content


@pytest.mark.usefixtures("statement_storage")
@pytest.mark.parametrize(("position", "year"), [("opening", 2025), ("closing", 2026)])
async def test_posted_deposit_is_recognized_at_connected_bank_cutoff(
    db_client: AsyncClient, position: str, year: int,
) -> None:
    await _setup(db_client)
    first = await _source(db_client, ALPHA, 0, date=f"{year}-01-01")
    second = await _source(db_client, BRAVO, 35, date=f"{year}-01-01")
    deposit = _movement("Synthetic loan received", f"{year}-06-28", 150, 0)
    outflow = _movement("Synthetic equipment paid", f"{year}-06-29", -50, 150)
    await _bank_statement(db_client, Statement(
        "Synthetic first-half statement", ALPHA, (f"{year}-01-01", f"{year}-06-30"), 0,
        (deposit, outflow),
    ))
    await _bank_statement(db_client, Statement(
        "Synthetic second-half statement", ALPHA, (f"{year}-07-01", f"{year}-12-31"), 100,
    ))
    entries = {
        item["description"]: item["id"] for item in _read(await db_client.get(ENTRIES))["entries"]
    }
    deposit_id, outflow_id = entries[deposit.description], entries[outflow.description]
    book = await _book(db_client)
    bank = _cells(book, position)["bank"]
    assert bank["native_amount"] == "100.00"
    expected_proofs = {"bank_account", "bank_coverage"}
    if position == "opening":
        expected_proofs.add("provisional_carry")
    assert {item["kind"] for item in bank["evidence"]} == expected_proofs
    assert all(item["bank_entry_id"] is None for item in bank["evidence"])
    assert {item["source_id"]: item["status"] for item in bank["bank_accounts"]} == {
        first: "verified", second: "missing",
    }

    duplicates = [
        _allocate(position, {second: "150"}, source_reference=deposit_id),
        _edit("cash", position, "150", deposit_id.upper()),
        _edit("financial_assets", position, "151", deposit_id),
    ]
    for edit in duplicates:
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            rejected = _read(await verb(route, json=_command(book, [edit])), 400)
            assert rejected["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": edit["row_id"], "position": position},
            ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    independent = [
        _allocate(position, {second: "35"}, source_reference="Independent B balance"),
        _edit("cash", position, "25", "Independent cash count"),
        _edit("equipment", position, "50", outflow_id),
        _edit("long_term_debt", position, "150", deposit_id),
    ]
    command = _command(book, independent)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, position)
        assert (cells["bank"]["native_amount"], cells["bank"]["supplemental_amount"]) == (
            "100.00", "35.00",
        )
        rows = ("bank", "cash", "equipment", "long_term_debt")
        assert [cells[row]["amount"] for row in rows] == [
            "135.00", "25.00", "50.00", "150.00",
        ]
    revision = _read(await db_client.get(f"{_SUPPLEMENTS}/1"))
    assert {change["row_id"]: change["decision"] for change in revision["changes"]}[
        "long_term_debt"
    ]["source_reference"] == deposit_id


@pytest.mark.usefixtures("statement_storage")
async def test_posted_entry_ownership_survives_unproved_cutoff_amount(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    first = await _source(db_client, ALPHA, 0)
    second = await _source(db_client, BRAVO, 20)
    deposit = Movement(
        "Synthetic deposit", "2026-01-02", "2025-12-31", "2025-12-31", 150, 0,
        "Synthetic deposit from opening cash",
    )
    await _bank_statement(db_client, Statement(
        "Synthetic January CAMT", ALPHA, ("2026-01-01", "2026-01-31"), 0, (deposit,),
    ))
    (entry,) = _read(await db_client.get(ENTRIES))["entries"]
    book = await _book(db_client)
    assert _cells(book, "closing")["bank"]["native_amount"] is None
    assert _cells(book, "opening")["bank"]["native_amount"] == "20.00"
    wrong_owner = _allocate("closing", {second: "150"}, source_reference=entry["id"])
    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        rejected = _read(await verb(route, json=_command(book, [wrong_owner])), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
        ]

    # The booking is after opening. Its earlier value date can support opening
    # cash without reusing an inflow that already contributes to opening bank.
    opening_cash = _edit("cash", "opening", "150", entry["id"])
    own_allocation = _allocate("closing", {first: "150"}, source_reference=entry["id"])
    command = _command(book, [opening_cash, own_allocation])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        assert _cells(sheet, "opening")["cash"]["amount"] == "150.00"
        assert _cells(sheet, "closing")["bank"]["supplemental_amount"] == "150.00"


async def test_native_invoice_and_receipt_cannot_be_reused_at_the_same_cutoff(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(db_client, customer, zero, "2026-12-01")
    await _pay(db_client, invoice["id"], "40.00", payment_date="2026-12-10")
    book = await _book(db_client)
    debtor = _cells(book, "closing")["trade_debtors"]
    assert debtor["amount"] == "80.00"
    aliases = [invoice["id"], invoice["invoice_number"].swapcase()]
    for fact in ("invoice_issuance", "payment"):
        proof = next(item for item in debtor["evidence"] if item["kind"] == fact)
        edit = _edit("other_receivables", "closing", proof["amount"], proof["source_id"])
        response = _read(
            await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])), 400,
        )
        assert response["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": "other_receivables", "position": "closing"},
        ]
        aliases.append(proof["source_id"])
    for alias in set(aliases):
        edit = _edit("other_receivables", "closing", "80.00", alias)
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            response = _read(await verb(route, json=_command(book, [edit])), 400)
            assert response["detail"]["issues"][0]["code"] == "duplicate_evidence"

    same_document = [
        _edit("other_receivables", "closing", "120", f"{invoice['id']}#independent-refund"),
        _edit("cash", "closing", "120", f"{invoice['id']}#separate-cash-annex"),
        _edit("other_receivables", "opening", "120", invoice["id"]),
    ]
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, same_document)))
    assert _cells(saved, "closing")["trade_debtors"]["amount"] == "80.00"
    assert _cells(saved, "closing")["other_receivables"]["amount"] == "120.00"
    assert _cells(saved, "opening")["other_receivables"]["amount"] == "120.00"


async def test_all_si2_revision_ids_are_aliases_of_the_same_native_charge(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(db_client, customer, zero, "2026-12-01")
    revisions = f"/api/v1/invoices/{invoice['id']}/revisions"
    for price in ("125", "130"):
        line = invoice["lines"][0]
        invoice = _read(await db_client.post(revisions, json={
            "expected_updated_at": invoice["updated_at"],
            "changes": {"lines": [{
                "line_id": line["id"], "name": line["name"], "quantity": line["quantity"],
                "unit_price": price, "vat_rate_id": zero,
            }]},
            "reason": "Corrected an undelivered synthetic invoice",
            "confirm_not_delivered": True,
        }))
    await _pay(db_client, invoice["id"], "40", payment_date="2026-12-10")
    history = _read(await db_client.get(revisions))["items"]
    assert len(history) == 2
    book = await _book(db_client)
    assert _cells(book, "closing")["trade_debtors"]["amount"] == "90.00"
    for revision in history:
        edit = _edit("other_receivables", "closing", "90", revision["id"])
        response = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])), 400)
        assert response["detail"]["issues"][0]["code"] == "duplicate_evidence"


async def test_new_native_invoice_suppresses_an_existing_duplicate_decision(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    draft = _read(await db_client.post("/api/v1/invoices", json={
        "customer_id": customer,
        "invoice_date": "2026-12-29",
        "tax_mode": "LINE",
        "amounts_include_vat": False,
        "lines": [{
            "name": "Synthetic sale", "quantity": "1", "unit_price": "120", "vat_rate_id": zero,
        }],
    }), 201)
    book = await _book(db_client)
    edit = _edit("other_receivables", "closing", "120", draft["id"])
    _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])))
    before = _read(await db_client.get(f"{_SUPPLEMENTS}/1"))
    _read(await db_client.post(
        f"/api/v1/invoices/{draft['id']}/status", json={"status": "SENT"},
    ))

    rows = _cells(await _book(db_client), "closing")
    assert rows["trade_debtors"]["amount"] == "120.00"
    assert rows["other_receivables"]["amount"] is None
    assert rows["other_receivables"]["supplement_status"] == "needs_review"
    assert _read(await db_client.get(f"{_SUPPLEMENTS}/1")) == before


async def test_independent_supplement_preserves_an_unresolved_receivables_cutoff(
    db_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeds = await _setup(db_client)
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(
        db_client, customer, seeds["rates"]["Zero (0%)"]["id"], "2025-12-12",
    )
    (receipt,) = (await _pay(db_client, invoice["id"], "60", payment_date="2025-12-22"))["items"]
    url = f"{_ANNUAL}/2025/book-supplements"
    additional = _edit(
        "trade_debtors", "closing", "50", "External customer ledger #517",
        basis="Separate external receivable outstanding at the 2025-12-31 cutoff",
        mode="additional",
    )
    complete = await _book(db_client, 2025)
    preview = _read(await db_client.post(f"{url}/preview", json=_command(complete, [additional])))
    assert _cells(preview, "closing")["trade_debtors"]["amount"] == "110.00"

    _use_legacy_cash_events(monkeypatch)
    _read(await db_client.delete(f"/api/v1/payments/{receipt['id']}"))
    opaque = await _book(db_client, 2025)
    command = _command(opaque, [additional])
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    assert await _book(db_client, 2025) == opaque
    saved = _read(await db_client.put(url, json=command))
    for sheet in (preview, saved, await _book(db_client, 2025)):
        debtors = _cells(sheet, "closing")["trade_debtors"]
        assert (debtors["status"], debtors["native_amount"], debtors["supplemental_amount"],
                debtors["amount"]) == ("unknown", "120.00", "50.00", None)
        assert debtors["supplement"]["amount"] == "50.00"
        assert [
            (item["kind"], item["source_id"], item["amount"]) for item in debtors["evidence"]
        ] == [
            ("invoice_issuance", invoice["id"], "120.00"),
            ("history_unavailable", receipt["id"], None),
            ("book_supplement", "External customer ledger #517", "50.00"),
        ]
    original = await db_client.get(f"{url}/1")
    (change,) = _read(original)["changes"]
    assert change["decision"]["amount"] == "50.00"
    assert change["previous_amount"] is change["effective_amount"] is None

    # The archived receipt is usable because its native history entry did not prove an amount.
    full = _edit(
        "trade_debtors", "closing", "110", receipt["id"],
        basis="Full cutoff balance includes the archived 2025-12-22 receipt and external ledger",
    )
    command = _command(saved, [full])
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    saved = _read(await db_client.put(url, json=command))
    for sheet in (preview, saved, await _book(db_client, 2025)):
        debtors = _cells(sheet, "closing")["trade_debtors"]
        assert (debtors["status"], debtors["native_amount"], debtors["supplemental_amount"],
                debtors["amount"]) == ("calculated", "120.00", "-10.00", "110.00")
        assert debtors["supplement"]["amount"] == debtors["evidence"][-1]["amount"] == "110.00"
    (change,) = _read(await db_client.get(f"{url}/2"))["changes"]
    assert change["previous_decision"]["amount"] == "50.00"
    assert change["decision"]["source_reference"] == receipt["id"]
    assert change["effective_amount"] == "110.00"
    assert (await db_client.get(f"{url}/1")).content == original.content


async def test_applicable_verified_zero_bank_rejects_not_applicable_at_both_cutoffs(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    source = await _source(db_client, ALPHA, 0)
    await _bank_statement(db_client, Statement("Confirmed zero account", ALPHA, YEAR, 0))
    book = await _book(db_client)

    for position in ("opening", "closing"):
        bank = _cells(book, position)["bank"]
        assert (bank["native_amount"], bank["amount"], bank["status"]) == (
            "0.00", "0.00", "confirmed_zero",
        )
        assert bank["bank_accounts"] == [{
            "source_id": source, "label": ALPHA, "iban": ALPHA,
            "status": "verified", "native_amount": "0.00",
        }]
        assert not bank["can_mark_not_applicable"]
        command = _command(book, [_not_applicable("bank", position)])
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            detail = _read(await verb(route, json=command), 400)["detail"]
            assert detail["code"] == "invalid_supplement"
            assert detail["issues"] == [
                {"code": "native_evidence_conflict", "row_id": "bank", "position": position},
            ]

    assert await _book(db_client) == book


@pytest.mark.usefixtures("statement_storage")
async def test_actual_opening_proves_first_year_bank_cutoff_without_adding_an_account(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    label = "New synthetic account"
    registered = await _register_source(db_client, {"label": label, "iban": ALPHA})
    source = registered["id"]
    opened = "2026-04-18"
    opening = {"opening_date": opened, "balance": "0"}
    _read(await db_client.post(_confirm_path(source), json={"expected_version": 0, **opening}))
    receipt = await _bank_statement(db_client, Statement(
        "First statement", ALPHA, (opened, YEAR[1]), 0,
        (_movement("Opening-day deposit", opened, 39, 0),),
    ))
    unknown = _cells(await _book(db_client), "opening")["bank"]
    assert unknown["status"] == "unknown" and unknown["native_amount"] is None
    assert unknown["bank_accounts"] == [{
        "source_id": source, "label": label, "iban": ALPHA,
        "status": "missing", "native_amount": None,
    }]
    assert all(proof["kind"] != "bank_account_not_yet_open" for proof in unknown["evidence"])

    _read(await db_client.post(_confirm_path(source), json={
        "expected_version": 1, **opening, "account_opened_on": opened,
        "reason": "Verified the date from the original account opening confirmation.",
    }))
    first_year = await _book(db_client)
    assert first_year["opening_basis"]["previous_book_year"] is None
    before = _cells(first_year, "opening")["bank"]
    assert before["status"] == "confirmed_zero"
    assert before["native_amount"] == before["amount"] == "0.00"
    assert before["bank_accounts"] == [] and before["can_mark_not_applicable"]
    (proof,) = before["evidence"]
    assert proof == {
        "kind": "bank_account_not_yet_open", "source_id": source, "reference": label,
        "explanation_key": "incomeTax.balance.evidence.bank_account_not_yet_open",
        "effective_on": opened, "amount": None, "bank_source_id": source,
        "period_start": None, "period_end": None, "related_invoice_id": None,
        "related_quote_id": None, "bank_import_id": None, "bank_entry_id": None,
    }
    after = _cells(first_year, "closing")["bank"]
    assert after["native_amount"] == after["amount"] == "39.00"
    assert after["bank_accounts"] == [{
        "source_id": source, "label": label, "iban": ALPHA,
        "status": "verified", "native_amount": "39.00",
    }]
    assert [(proof["kind"], proof["bank_import_id"]) for proof in after["evidence"]] == [
        ("bank_account", None), ("bank_coverage", receipt["import_id"]),
    ]

    (entry,) = _read(await db_client.get(ENTRIES))["entries"]
    references = [
        source.upper(), receipt["import_id"], receipt["groups"][0]["statement_id"], entry["id"],
        registered["iban"], _formatted_iban(registered["iban"]), proof["reference"],
        f"{label} · IBAN {ALPHA}", f"IBAN {ALPHA}",
        f"{label} · Account ID {source}", f"Account ID {source}",
        f"{label.upper()}  ·  账户  ID  {source.upper()}", f"账户 ID {source}",
    ]
    conflicts = [(reference, "39", "documented_balance") for reference in references]
    conflicts.append((source, "-39", "additional"))
    for reference, amount, mode in conflicts:
        contradicting = _command(first_year, [
            _edit("bank", "opening", amount, reference, mode=mode),
        ])
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            detail = _read(await verb(route, json=contradicting), 400)["detail"]
            assert detail["code"] == "invalid_supplement"
            assert detail["issues"] == [
                {"code": "native_evidence_conflict", "row_id": "bank", "position": "opening"},
            ]
    assert await _book(db_client) == first_year
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    for independent_reference in (
        f"Historical funds · Account ID {source}",
        f"{label} · 账户 ID {source}#predecessor-statement",
        f"{label} · Account ID {receipt['import_id']}",
    ):
        command = _command(first_year, [_edit("bank", "opening", "25", independent_reference)])
        preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
        assert _cells(preview, "opening")["bank"]["amount"] == "25.00"

    zero = _command(first_year, [_edit("bank", "opening", "0", source)])
    zero_preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=zero))
    assert _cells(zero_preview, "opening")["bank"]["amount"] == "0.00"

    draft = _command(first_year, [_edit("other_receivables", "opening", "11", source)])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=draft))
    assert _cells(preview, "opening")["other_receivables"]["amount"] == "11.00"

    active = await _source(db_client, BRAVO, 25)
    mixed = _cells(await _book(db_client), "opening")["bank"]
    assert mixed["status"] == "calculated" and mixed["native_amount"] == mixed["amount"] == "25.00"
    assert mixed["bank_accounts"] == [{
        "source_id": active, "label": BRAVO, "iban": BRAVO,
        "status": "verified", "native_amount": "25.00",
    }]
    assert {item["source_id"]: item["amount"] for item in mixed["evidence"]} == {
        source: None, active: "25.00",
    }
    assert proof in mixed["evidence"]


@pytest.mark.parametrize(("reference_kind", "replace"), [
    ("uuid", False), ("uuid", True), ("iban", True), ("formatted_iban", False), ("label", True),
    ("shown_iban", True), ("en_id", True), ("zh_id", True),
])
async def test_actual_opening_invalidates_old_scalar_bank_evidence_without_changing_audit(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    reference_kind: str,
    replace: bool,
) -> None:
    await _setup(db_client)
    source_id = uuid4()
    label = "Later registered account"
    reference = {
        "uuid": str(source_id), "iban": ALPHA,
        "formatted_iban": _formatted_iban(ALPHA), "label": label,
        "shown_iban": f"{label} · IBAN {ALPHA}",
        "en_id": f"{label} · Account ID {source_id}", "zh_id": f"{label} · 账户 ID {source_id}",
    }[reference_kind]
    original_edit = _edit("bank", "opening", "39.00", reference)
    original_url = f"{_SUPPLEMENTS}/1"
    first = await _book(db_client)
    old_sheet = _read(await db_client.put(_SUPPLEMENTS, json=_command(first, [original_edit])))
    old_bank = _cells(old_sheet, "opening")["bank"]
    assert (old_bank["amount"], old_bank["supplement_status"]) == ("39.00", "applied")
    original = await db_client.get(original_url)
    revision = _read(original)

    if reference_kind in {"uuid", "en_id", "zh_id"}:
        # The registration API issues its own UUID, so seed the ID cited in the saved proof.
        async with admin_session_maker() as admin, admin.begin():
            admin.add(BankSource(
                id=source_id, company_id=UUID(first["book_year"]["company_id"]),
                iban=ALPHA, label=label, currency="EUR", created_by=UUID(revision["actor_id"]),
            ))
        source = str(source_id)
    else:
        source = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    opened = "2026-04-18"
    _read(await db_client.post(_confirm_path(source), json={
        "expected_version": 0, "opening_date": opened, "account_opened_on": opened, "balance": "0",
    }))

    current = await _book(db_client)
    assert current["supplement_version"] == 1
    assert current["basis_version"] != old_sheet["basis_version"]
    bank = _cells(current, "opening")["bank"]
    assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
        "0.00", None, None,
    )
    assert (bank["status"], bank["supplement_status"]) == ("unknown", "needs_review")
    assert bank["supplement"] == old_bank["supplement"] and bank["supplement_origin"] == "local"
    assert bank["bank_accounts"] == [] and bank["can_mark_not_applicable"]
    excluded, manual = bank["evidence"]
    assert (excluded["kind"], excluded["bank_source_id"], excluded["effective_on"]) == (
        "bank_account_not_yet_open", source, opened,
    )
    assert (manual["kind"], manual["source_id"], manual["amount"]) == (
        "book_supplement", reference, None,
    )
    assert (await db_client.get(original_url)).content == original.content

    repair = (
        _edit("bank", "opening", "25", "Independent historical bank statement")
        if replace else {**original_edit, "decision": None}
    )
    command = _command(current, [repair])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        resolved = _cells(sheet, "opening")["bank"]
        assert resolved["native_amount"] == "0.00" and resolved["evidence"][0] == excluded
        assert (resolved["amount"], resolved["status"], resolved["supplement_status"]) == (
            ("25.00", "calculated", "applied") if replace else ("0.00", "confirmed_zero", None)
        )
    (change,) = _read(await db_client.get(f"{_SUPPLEMENTS}/2"))["changes"]
    assert change["previous_decision"] == old_bank["supplement"]
    assert change["previous_amount"] is None
    assert change["effective_amount"] == ("25.00" if replace else "0.00")
    assert (await db_client.get(original_url)).content == original.content


async def test_later_zero_bank_evidence_keeps_stale_not_applicable_visible_until_removed(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    future = (await _register_source(db_client, {"label": "Future account", "iban": BRAVO}))["id"]
    _read(await db_client.post(_confirm_path(future), json={
        "expected_version": 0,
        "opening_date": "2027-02-01",
        "account_opened_on": "2027-02-01",
        "balance": "0",
    }))
    decision = _not_applicable("bank", "closing")
    ordinary = _not_applicable("intangibles", "closing")
    command = _command(await _book(db_client), [decision, ordinary])
    projected = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (projected, saved):
        rows = _cells(sheet, "closing")
        assert rows["bank"]["status"] == rows["intangibles"]["status"] == "not_applicable"
        assert rows["bank"]["can_mark_not_applicable"]
        assert rows["intangibles"]["can_mark_not_applicable"]
        assert rows["bank"]["bank_accounts"] == []
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    assert _read(original)["changes"][0]["decision"] == decision["decision"]

    source = await _source(db_client, ALPHA, 0)
    await _bank_statement(db_client, Statement("Later confirmed zero account", ALPHA, YEAR, 0))
    latest = await _book(db_client)
    bank = _cells(latest, "closing")["bank"]
    assert (bank["native_amount"], bank["amount"], bank["status"], bank["supplement_status"]) == (
        "0.00", "0.00", "confirmed_zero", "needs_review",
    )
    assert bank["supplement"] == decision["decision"] and bank["supplement_origin"] == "local"
    assert not bank["can_mark_not_applicable"]
    assert bank["supplemental_amount"] is None
    assert bank["bank_accounts"] == [{
        "source_id": source, "label": ALPHA, "iban": ALPHA,
        "status": "verified", "native_amount": "0.00",
    }]
    coverage = next(proof for proof in bank["evidence"] if proof["kind"] == "bank_coverage")
    assert coverage["bank_source_id"] == source and coverage["bank_import_id"] is not None
    (exclusion,) = [
        proof for proof in bank["evidence"] if proof["kind"] == "bank_account_not_yet_open"
    ]
    assert (exclusion["bank_source_id"], exclusion["effective_on"], exclusion["amount"]) == (
        future, "2027-02-01", None,
    )
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content

    removal = _command(latest, [{**decision, "decision": None}])
    projected = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=removal))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=removal))
    native_evidence = [item for item in bank["evidence"] if item["kind"] != "book_supplement"]
    for sheet in (projected, saved, await _book(db_client)):
        rows = _cells(sheet, "closing")
        restored = rows["bank"]
        assert (restored["native_amount"], restored["amount"], restored["status"]) == (
            "0.00", "0.00", "confirmed_zero",
        )
        assert restored["supplement"] is None and restored["supplement_status"] is None
        assert restored["bank_accounts"] == bank["bank_accounts"]
        assert restored["evidence"] == native_evidence
        assert rows["intangibles"]["status"] == "not_applicable"
    (change,) = _read(await db_client.get(f"{_SUPPLEMENTS}/2"))["changes"]
    assert change["previous_decision"] == decision["decision"] and change["decision"] is None
    assert change["previous_amount"] == change["effective_amount"] == "0.00"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_registered_acquisition_is_one_asset_and_can_prove_an_open_supplier_payable(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    purchase = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2025-12-31",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Opening equipment on supplier credit",
            "useful_life_years": 5,
            "in_service_date": "2026-01-01",
            "residual_value": "0.00",
            "business_percentage": "100.000",
            "use_type": "FULL_BUSINESS",
        },
    )
    book = await _book(db_client)
    opening = _cells(book, "opening")
    evidence = opening["equipment"]["evidence"]
    (proof,) = [item for item in evidence if item["kind"] == "fixed_asset"]
    assert (proof["source_id"], proof["amount"], opening["equipment"]["native_amount"]) == (
        purchase["linked_fixed_asset_id"], "600.00", "600.00",
    )
    payable = _edit(
        "trade_creditors", "opening", "600", purchase["id"],
        basis="Unpaid invoice for the equipment acquired on 2025-12-31",
    )
    for source in (purchase["linked_fixed_asset_id"], purchase["id"].upper()):
        for row, mode in (("equipment", "additional"), ("inventory", "documented_balance")):
            repeated_asset = _edit(
                row, "opening", "600", source,
                basis="Original cost of the registered equipment", mode=mode,
            )
            command = _command(book, [payable, repeated_asset])
            for verb, route in (
                (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
            ):
                rejected = _read(await verb(route, json=command), 400)
                assert rejected["detail"]["issues"] == [
                    {"code": "duplicate_evidence", "row_id": row, "position": "opening"},
                ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    command = _command(book, [payable])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        opening = _cells(sheet, "opening")
        equipment = opening["equipment"]
        assert (equipment["amount"], equipment["supplement"], equipment["evidence"]) == (
            "600.00", None, evidence,
        )
        assert opening["trade_creditors"]["native_amount"] is None
        assert opening["trade_creditors"]["amount"] == "600.00"
        assert opening["trade_creditors"]["supplement_status"] == "applied"


async def test_matched_manual_capital_blocks_bank_alias_and_preserves_in_kind_contribution(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 120, date="2026-03-01")
    manual = await _manual(db_client)
    movement = Movement("owner", "2026-02-14", "2026-02-14", "2026-02-14", 120, 0, "Owner cash")
    await _bank_statement(db_client, Statement("Historical owner cash", ALPHA, FEB, 0, (movement,)))
    (entry,) = _read(await db_client.get(ENTRIES))["entries"]
    before = await _book(db_client)
    in_kind = _edit(
        "owner_contributions", "period", "120", "Independent in-kind transfer note #1",
        basis="Separate non-cash contribution of office stock", mode="additional",
    )
    draft = _command(before, [in_kind])
    _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=draft))

    linked = _read(await db_client.post(_owner_history(entry["id"], "link"), json={
        "expected_version": 0,
        "expected_movement_version": manual["version"],
        "manual_movement_id": manual["id"],
        "reason": "The bank entry confirms the manual contribution covered by the opening balance.",
    }))["linked_manual_movement"]
    assert (linked["bank_effect"], linked["bank_entry_id"]) == ("PRE_OPENING", entry["id"])
    totals = _read(await db_client.get(YEAR_TOTALS))
    assert totals["contributions"] == "120.00" and totals["items"] == [linked]
    book = await _book(db_client)
    capital = _cells(book, "period")["owner_contributions"]
    assert capital["native_amount"] == capital["amount"] == "120.00"
    assert capital["evidence"] == _cells(before, "period")["owner_contributions"]["evidence"]
    (proof,) = capital["evidence"]
    assert (proof["kind"], proof["source_id"], proof["bank_entry_id"]) == (
        "owner_movement", manual["id"], None,
    )
    stale = _read(await db_client.put(_SUPPLEMENTS, json=draft), 409)
    assert stale["detail"]["code"] == "basis_conflict"

    for source in (manual["id"], entry["id"].upper()):
        repeated_deposit = _edit(
            "owner_contributions", "period", "120", source,
            basis="The same 2026-02-14 owner deposit", mode="additional",
        )
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            rejected = _read(await verb(route, json=_command(book, [repeated_deposit])), 400)
            assert rejected["detail"]["issues"] == [
                {
                    "code": "duplicate_evidence", "row_id": "owner_contributions",
                    "position": "period",
                },
            ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    command = _command(book, [in_kind])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        capital = _cells(sheet, "period")["owner_contributions"]
        assert (capital["native_amount"], capital["supplemental_amount"], capital["amount"]) == (
            "120.00", "120.00", "240.00",
        )
        assert capital["evidence"][0] == proof


async def test_native_zero_equipment_and_settled_receivable_preserve_their_cutoff_evidence(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    zero = seeds["rates"]["Zero (0%)"]["id"]
    empty = await _book(db_client)
    initial = _cells(empty, "closing")["equipment"]
    assert (initial["native_amount"], initial["status"], initial["evidence"]) == (
        "0.00", "confirmed_zero", [],
    )
    assert initial["can_mark_not_applicable"]
    equipment_na = _not_applicable("equipment", "closing")
    inventory_na = _not_applicable("inventory", "closing")
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(
        empty, [equipment_na, inventory_na],
    )))
    assert _cells(saved, "closing")["equipment"]["status"] == "not_applicable"
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    assert _read(original)["changes"][0]["decision"] == equipment_na["decision"]

    fields = await _purchases(db_client, zero)
    asset = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2021-01-01",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Synthetic fully depreciated equipment",
            "useful_life_years": 5,
            "in_service_date": "2021-01-01",
            "residual_value": "0.00",
            "business_percentage": "100.000",
            "use_type": "FULL_BUSINESS",
        },
    )
    customer = await _create_customer(db_client)
    invoice = await _issue_sale(db_client, customer, zero, "2026-02-01")
    await _pay(db_client, invoice["id"], "120.00", payment_date="2026-02-06")
    book = await _book(db_client)
    closing = _cells(book, "closing")
    assert closing["equipment"]["supplement_status"] == "needs_review"
    assert closing["equipment"]["supplement"] == equipment_na["decision"]
    assert closing["equipment"]["supplement_origin"] == "local"
    assert closing["equipment"]["supplemental_amount"] is None
    assert closing["inventory"]["can_mark_not_applicable"]
    assert closing["inventory"]["status"] == "not_applicable"
    assert {item["kind"] for item in closing["trade_debtors"]["evidence"]} == {
        "invoice_issuance", "payment",
    }
    for position, row in (
        ("opening", "equipment"), ("closing", "equipment"), ("closing", "trade_debtors"),
    ):
        cell = _cells(book, position)[row]
        assert (cell["native_amount"], cell["amount"], cell["status"]) == (
            "0.00", "0.00", "confirmed_zero",
        )
        assert not cell["can_mark_not_applicable"]
        if row == "equipment":
            (proof,) = [item for item in cell["evidence"] if item["kind"] == "fixed_asset"]
            assert (proof["source_id"], proof["amount"]) == (asset["linked_fixed_asset_id"], "0.00")
        command = _command(book, [_not_applicable(row, position)])
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            assert _read(await verb(route, json=command), 400)["detail"]["issues"] == [
                {"code": "native_evidence_conflict", "row_id": row, "position": position},
            ]

    separate = _edit("cash", "closing", "15", "Independent cash count #1")
    for source in (asset["linked_fixed_asset_id"], asset["id"]):
        for position, row, mode in (
            ("opening", "equipment", "additional"),
            ("closing", "equipment", "additional"),
            ("closing", "other_receivables", "documented_balance"),
        ):
            duplicate = _edit(
                row, position, "600", source,
                basis="Original purchase amount of the fully depreciated asset", mode=mode,
            )
            command = _command(book, [separate, duplicate])
            for verb, route in (
                (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
            ):
                assert _read(await verb(route, json=command), 400)["detail"]["issues"] == [
                    {"code": "duplicate_evidence", "row_id": row, "position": position},
                ]

    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/2"), 404)
    removal = _command(book, [{**equipment_na, "decision": None}])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=removal))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=removal))
    for sheet in (preview, saved, await _book(db_client)):
        restored = _cells(sheet, "closing")["equipment"]
        assert (restored["amount"], restored["status"]) == ("0.00", "confirmed_zero")
        assert restored["supplement"] is None and restored["supplement_status"] is None
        assert restored["evidence"] == [
            item for item in closing["equipment"]["evidence"] if item["kind"] == "fixed_asset"
        ]
    (change,) = _read(await db_client.get(f"{_SUPPLEMENTS}/2"))["changes"]
    assert change["previous_decision"] == equipment_na["decision"] and change["decision"] is None
    assert change["previous_amount"] == change["effective_amount"] == "0.00"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content

    independent = _edit(
        "equipment", "closing", "230", "Separate equipment register #2",
        basis="Another asset that is held at the cutoff and absent from the native register",
        mode="additional",
    )
    command = _command(saved, [independent])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        equipment = _cells(sheet, "closing")["equipment"]
        assert (
            equipment["native_amount"], equipment["supplemental_amount"], equipment["amount"],
        ) == ("0.00", "230.00", "230.00")
        assert [
            (proof["kind"], proof["source_id"], proof["amount"]) for proof in equipment["evidence"]
        ] == [
            ("fixed_asset", asset["linked_fixed_asset_id"], "0.00"),
            ("book_supplement", independent["decision"]["source_reference"], "230.00"),
        ]


async def test_new_year_bank_applicability_leaves_prior_provisional_decision_at_its_cutoff(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    prior_na = _not_applicable("bank", "closing")
    other_na = _not_applicable("intangibles", "closing")
    saved = _read(await db_client.put(
        _SUPPLEMENTS, json=_command(await _book(db_client), [prior_na, other_na]),
    ))
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    assert _read(original)["changes"][0]["decision"] == prior_na["decision"]

    account = (await _register_source(
        db_client, {"label": "New Year account", "iban": ALPHA},
    ))["id"]
    _read(await db_client.post(_confirm_path(account), json={
        "expected_version": 0, "opening_date": "2027-01-01",
        "account_opened_on": "2027-01-01", "balance": "0",
    }))
    book = await _book(db_client, 2027)
    opening = _cells(book, "opening")
    assert book["opening_basis"]["previous_book_year"] == saved["book_year"]
    assert book["opening_basis"]["kind"] == "provisional_carry"
    bank = opening["bank"]
    assert (bank["native_amount"], bank["amount"], bank["status"]) == (
        "0.00", "0.00", "confirmed_zero",
    )
    assert bank["supplement"] is bank["supplement_origin"] is bank["supplement_status"] is None
    assert not bank["can_mark_not_applicable"]
    assert [(item["kind"], item["amount"]) for item in bank["evidence"]] == [
        ("bank_account", "0.00"), ("provisional_carry", None),
    ]
    assert opening["intangibles"]["supplement"] == other_na["decision"]
    assert opening["intangibles"]["supplement_origin"] == "inherited"
    assert opening["intangibles"]["status"] == "not_applicable"

    url = f"{_ANNUAL}/2027/book-supplements"
    proposed_na = _not_applicable("bank", "opening")
    for edit, code in (
        (proposed_na, "native_evidence_conflict"),
        ({**proposed_na, "decision": None}, "no_change"),
    ):
        command = _command(book, [edit])
        for verb, route in ((db_client.post, f"{url}/preview"), (db_client.put, url)):
            assert _read(await verb(route, json=command), 400)["detail"]["issues"] == [
                {"code": code, "row_id": "bank", "position": "opening"},
            ]
    assert await _book(db_client, 2027) == book
    _read(await db_client.get(f"{url}/1"), 404)

    # A second account needs evidence at the new opening and can be supplemented there.
    second = (await _register_source(db_client, {"label": "Second account", "iban": BRAVO}))["id"]
    _read(await db_client.post(_confirm_path(second), json={
        "expected_version": 0, "opening_date": "2027-02-01",
        "account_opened_on": "2027-01-01", "balance": "0",
    }))
    book = await _book(db_client, 2027)
    bank = _cells(book, "opening")["bank"]
    assert (bank["native_amount"], bank["amount"], bank["status"]) == ("0.00", None, "unknown")
    assert bank["supplement"] is None and not bank["can_mark_not_applicable"]
    command = _command(book, [_allocate("opening", {second: "0.00"})])
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    new_year = _read(await db_client.put(url, json=command))
    for sheet in (preview, new_year, await _book(db_client, 2027)):
        bank = _cells(sheet, "opening")["bank"]
        assert bank["amount"] == "0.00" and bank["supplement_origin"] == "local"
    (change,) = _read(await db_client.get(f"{url}/1"))["changes"]
    assert change["previous_decision"] is change["previous_supplement_revision"] is None
    assert change["previous_amount"] is None and change["effective_amount"] == "0.00"
    assert change["effective_supplement_revision"]["book_year"] == book["book_year"]
    prior = _cells(await _book(db_client), "closing")["bank"]
    assert prior["supplement"] == prior_na["decision"]
    assert prior["status"] == "not_applicable" and prior["supplement_status"] == "applied"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_later_numeric_bank_proof_flags_existing_duplicate_without_rewriting_revision(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    source = await _source(db_client, ALPHA, 0)
    book = await _book(db_client)
    opening = _cells(book, "opening")["bank"]
    closing = _cells(book, "closing")["bank"]
    assert opening["native_amount"] == "0.00" and closing["native_amount"] is None
    edit = _edit("cash", "closing", "25", source, basis="Prior manual cutoff working paper")
    opening_edit = {**edit, "position": "opening"}
    issue = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [opening_edit]),
    ), 400)["detail"]["issues"]
    assert issue == [{"code": "duplicate_evidence", "row_id": "cash", "position": "opening"}]

    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])))
    assert _cells(saved, "closing")["cash"]["amount"] == "25.00"
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    (change,) = _read(original)["changes"]
    assert change["effective_amount"] == "25.00"

    await _bank_statement(db_client, Statement("Later confirmed bank balance", ALPHA, YEAR, 0))
    closing = _cells(await _book(db_client), "closing")
    assert closing["bank"]["amount"] == "0.00"
    cash = closing["cash"]
    assert (cash["amount"], cash["supplemental_amount"], cash["supplement_status"]) == (
        None, None, "needs_review",
    )
    assert cash["supplement"]["source_reference"] == source
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_recognized_aliases_only_support_their_native_fact_at_each_cutoff(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    account = await _register_source(db_client, {"label": "Account A portal", "iban": ALPHA})
    first = account["id"]
    _read(await db_client.post(_confirm_path(first), json={
        "expected_version": 0, "opening_date": YEAR[0], "balance": "150.00",
    }))
    second = await _source(db_client, BRAVO, 20)
    import_path = await _new_import(db_client, "xml", _camt(
        Statement("Account A full year", ALPHA, YEAR, 150),
        Statement("Account B first half", BRAVO, (YEAR[0], "2026-06-30"), 20),
    ))
    await _ready(db_client, import_path)
    fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    asset = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2021-01-01",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Fully depreciated equipment for cutoff provenance",
            "useful_life_years": 5,
            "in_service_date": "2021-01-01",
            "residual_value": "0.00",
            "business_percentage": "100.000",
            "use_type": "FULL_BUSINESS",
        },
    )
    book = await _book(db_client)
    closing = _cells(book, "closing")
    assert closing["equipment"]["status"] == "confirmed_zero"
    assert closing["cash"]["status"] == "unknown"
    bank = closing["bank"]
    assert (bank["native_amount"], bank["amount"]) == ("150.00", None)
    groups = {
        proof["bank_source_id"]: proof for proof in bank["evidence"]
        if proof["kind"] == "bank_coverage" and proof["bank_import_id"] is not None
    }
    first_group, second_group = groups[first], groups[second]
    import_id = first_group["bank_import_id"]
    assert import_id == second_group["bank_import_id"] == import_path.rsplit("/", 1)[1]
    assert (first_group["amount"], second_group["amount"]) == ("150.00", None)
    account_a_aliases = (
        first, first_group["source_id"], asset["linked_fixed_asset_id"],
        account["iban"], _formatted_iban(account["iban"]),
    )
    duplicates = [
        edit
        for alias in account_a_aliases for amount in ("0", "150")
        for edit in (
            _edit("cash", "closing", amount, alias),
            _allocate("closing", {second: amount}, source_reference=alias),
        )
    ]
    duplicates.extend(_edit("cash", "closing", amount, import_id) for amount in ("0", "150"))
    duplicates.append(_edit("cash", "opening", "0", second_group["source_id"]))
    for edit in duplicates:
        command = _command(book, [edit])
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            response = _read(await verb(route, json=command), 400)
            assert response["detail"]["issues"] == [{
                "code": "duplicate_evidence",
                "row_id": edit["row_id"],
                "position": edit["position"],
            }], edit
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    for reference in (second_group["source_id"], f"{import_id}#B-cutoff-annex", BRAVO):
        history = _allocate("closing", {second: "20"}, source_reference=reference)
        historical_preview = _read(await db_client.post(
            f"{_SUPPLEMENTS}/preview", json=_command(book, [history]),
        ))
        assert _cells(historical_preview, "closing")["bank"]["amount"] == "170.00"

    edits = [
        _allocate("closing", {second: "20"}, source_reference=import_id.upper()),
        _edit("cash", "closing", "0", "Independent year-end counts"),
        _edit("inventory", "closing", "0", "Independent year-end counts"),
    ]
    command = _command(book, edits)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        closing = _cells(sheet, "closing")
        bank = closing["bank"]
        assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
            "150.00", "20.00", "170.00",
        )
        for row in ("cash", "inventory"):
            assert (closing[row]["amount"], closing[row]["status"]) == ("0.00", "confirmed_zero")
            (proof,) = closing[row]["evidence"]
            assert proof["kind"] == "book_supplement" and proof["amount"] == "0.00"


async def test_confirmed_group_ownership_outlives_cutoff_balance_evidence(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    first = await _source(db_client, ALPHA, 150, date="2025-01-01")
    second = await _source(db_client, BRAVO, 20)
    old_path = await _new_import(db_client, "xml", _camt(
        Statement("Prior first half", ALPHA, ("2025-01-01", "2025-06-30"), 150),
        Statement("Prior second half", ALPHA, ("2025-07-01", "2025-12-31"), 150),
    ))
    old_statements = _read(await db_client.get(f"{old_path}/preview"))["statements"]
    old_statement_id = next(item["id"] for item in old_statements if (
        item["coverage_start"] == "2025-01-01"
    ))
    await _ready(db_client, old_path)
    first_half_path = await _new_import(db_client, "xml", _camt(
        Statement("Current first half", ALPHA, (YEAR[0], "2026-06-30"), 150),
    ))
    await _ready(db_client, first_half_path)
    await _bank_statement(db_client, Statement(
        "Current second half", ALPHA, ("2026-07-01", YEAR[1]), 150,
    ))

    book = await _book(db_client)
    bank = _cells(book, "closing")["bank"]
    first_half_id = first_half_path.rsplit("/", 1)[1]
    old_id = old_path.rsplit("/", 1)[1]
    history = next(proof for proof in bank["evidence"] if proof["bank_import_id"] == first_half_id)
    assert history["bank_source_id"] == first and history["amount"] is None
    assert all(proof["source_id"] != old_statement_id for proof in bank["evidence"])
    old_opening_proof = next(proof for proof in _cells(book, "opening")["bank"]["evidence"] if (
        proof["bank_import_id"] == old_id
    ))
    assert old_opening_proof["amount"] == "150.00"

    for reference in (first_half_id, history["source_id"], old_id, old_statement_id):
        duplicate = _allocate("closing", {second: "150"}, source_reference=reference)
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            rejected = _read(await verb(route, json=_command(book, [duplicate])), 400)
            assert rejected["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
            ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    independent = _allocate("closing", {second: "20"}, source_reference=f"{first_half_id}#B-annex")
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [independent])))
    for sheet in (saved, await _book(db_client)):
        assert _cells(sheet, "closing")["bank"]["amount"] == "170.00"


@pytest.mark.parametrize("reference_kind", ["uuid", "iban"])
async def test_exact_bank_identity_takes_precedence_over_another_accounts_label(
    db_client: AsyncClient, reference_kind: str,
) -> None:
    await _setup(db_client)
    second = (await _register_source(db_client, {"label": ALPHA, "iban": BRAVO}))["id"]
    label = second if reference_kind == "uuid" else BRAVO
    first = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    _read(await db_client.post(_confirm_path(first), json={
        "expected_version": 0, "opening_date": YEAR[0], "balance": "150.00",
    }))
    await _bank_statement(db_client, Statement("Verified matching label", ALPHA, YEAR, 150))
    book = await _book(db_client)
    bank = _cells(book, "closing")["bank"]
    reference = next(proof["reference"] for proof in bank["evidence"] if (
        proof["kind"] == "bank_account" and proof["bank_source_id"] == first
    ))
    assert reference == label
    exact = _allocate("closing", {second: "150"}, source_reference=reference.upper())
    preview = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [exact]),
    ))
    assert _cells(preview, "closing")["bank"]["amount"] == "300.00"

    for reference in (ALPHA, _formatted_iban(ALPHA)):
        wrong_owner = _allocate("closing", {second: "150"}, source_reference=reference)
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            rejected = _read(await verb(route, json=_command(book, [wrong_owner])), 400)
            assert rejected["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
            ]


async def test_displayed_bank_reference_checks_each_allocation_and_preserves_shared_labels(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    label = "Synthetic Bank Portal"
    first = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    _read(await db_client.post(_confirm_path(first), json={
        "expected_version": 0, "opening_date": YEAR[0], "balance": "150.00",
    }))
    second = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    third = await _source(db_client, _CHARLIE, 20)
    await _bank_statement(db_client, Statement("Verified first account", ALPHA, YEAR, 150))
    book = await _book(db_client)
    bank = _cells(book, "closing")["bank"]
    same_label_accounts = {
        item["source_id"]: (item["iban"], item["status"])
        for item in bank["bank_accounts"] if item["label"] == label
    }
    assert same_label_accounts == {first: (ALPHA, "verified"), second: (BRAVO, "missing")}
    reference = next(proof["reference"] for proof in bank["evidence"] if (
        proof["kind"] == "bank_account" and proof["bank_source_id"] == first
    ))

    # The matching negative allocation belongs to C, even though the decision totals -170.
    invalid = _allocate("closing", {third: "-150", second: "-20"}, source_reference=reference)
    vat = _edit("vat_payable", "closing", "10", "Independent VAT ledger")
    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        rejected = _read(await verb(route, json=_command(book, [invalid, vat])), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
        ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    # This reference has an amount match only for B, which shares A's displayed label.
    edit = _allocate(
        "closing", {second: "150", third: "20"}, source_reference="synthetic  bank portal",
    )
    cash = _edit("cash", "closing", "150", "Synthetic Bank Portal#cash-count")
    command = _command(book, [edit, cash])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, "closing")
        bank = cells["bank"]
        assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
            "150.00", "170.00", "320.00",
        )
        assert cells["cash"]["amount"] == "150.00"


async def test_copied_bank_display_requires_the_registered_iban_and_label_to_agree(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    label = "Synthetic Canal Operating Accounts"
    first = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    second = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    _read(await db_client.post(_confirm_path(first), json={
        "expected_version": 0, "opening_date": YEAR[0], "balance": "54.00",
    }))
    await _bank_statement(db_client, Statement("Verified first account", ALPHA, YEAR, 54))
    book = await _book(db_client)
    bank_accounts = _cells(book, "closing")["bank"]["bank_accounts"]
    accounts = {
        account["source_id"]: account for account in bank_accounts
    }
    shown_first = f"{accounts[first]['label']} · IBAN {accounts[first]['iban']}"
    for alias in (shown_first, f"{label} · IBAN {_formatted_iban(ALPHA)}", ALPHA):
        wrong_owner = _allocate("closing", {second: "54"}, source_reference=alias)
        repeat_asset = _edit("cash", "closing", "54", alias)
        command = _command(book, [wrong_owner, repeat_asset])
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            assert _read(await verb(route, json=command), 400)["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": row, "position": "closing"}
                for row in ("bank", "cash")
            ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    for reference in (f"Unregistered label · IBAN {ALPHA}", f"{shown_first}#B-cutoff-annex"):
        edit = _allocate("closing", {second: "54"}, source_reference=reference)
        preview = _read(await db_client.post(
            f"{_SUPPLEMENTS}/preview", json=_command(book, [edit]),
        ))
        assert _cells(preview, "closing")["bank"]["amount"] == "108.00"

    shown_second = f"{accounts[second]['label']} · IBAN {accounts[second]['iban']}"
    edit = _allocate("closing", {second: "23.41"}, source_reference=shown_second)
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])))
    for sheet in (saved, await _book(db_client)):
        bank = _cells(sheet, "closing")["bank"]
        assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
            "54.00", "23.41", "77.41",
        )
        assert bank["supplement"]["source_reference"] == shown_second


@pytest.mark.parametrize(("reference_kind", "manual_amount", "expected_status"), [
    ("account", "20", "superseded"),
    ("account", "19", "needs_review"),
    ("import", "20", "superseded"),
])
async def test_later_bank_proof_supersedes_only_its_own_allocated_balance(
    db_client: AsyncClient, reference_kind: str, manual_amount: str, expected_status: str,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 150)
    second = await _source(db_client, BRAVO, 20)
    path = await _new_import(db_client, "xml", _camt(
        Statement("Account A", ALPHA, YEAR, 150), Statement("Account B", BRAVO, YEAR, 20),
    ))
    import_id = path.rsplit("/", 1)[1]
    book = await _book(db_client)
    reference, other_reference = (second, import_id) if reference_kind == "account" else (
        import_id, second,
    )
    edits = [
        _allocate("closing", {second: manual_amount}, source_reference=reference),
        _edit("cash", "closing", "0", other_reference),
    ]
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, edits)))
    closing = _cells(saved, "closing")
    assert closing["bank"]["supplement_status"] == "applied"
    assert closing["cash"]["status"] == "confirmed_zero"
    audit = (await db_client.get(f"{_SUPPLEMENTS}/1")).content

    await _ready(db_client, path)
    closing = _cells(await _book(db_client), "closing")
    assert closing["bank"]["native_amount"] == "170.00"
    assert closing["bank"]["supplement_status"] == expected_status
    if expected_status == "superseded":
        assert closing["bank"]["amount"] == "170.00"
        assert closing["bank"]["bank_discrepancies"] == []
    else:
        assert closing["bank"]["amount"] is None
        assert closing["bank"]["bank_discrepancies"] == [{
            "source_id": second, "manual_amount": "19.00", "native_amount": "20.00",
            "difference": "1.00",
        }]
    cash = closing["cash"]
    assert (cash["amount"], cash["supplement_status"]) == (None, "needs_review")
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit


async def test_later_bank_proof_cannot_support_an_unrelated_saved_allocation(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    first = await _source(db_client, ALPHA, 150)
    second = await _source(db_client, BRAVO, 20)
    path = await _new_import(db_client, "xml", _camt(Statement("Account A only", ALPHA, YEAR, 150)))
    import_id = path.rsplit("/", 1)[1]
    split = _allocate("closing", {first: "150", second: "20"}, source_reference=import_id)
    book = await _book(db_client)
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [split])))
    assert _cells(saved, "closing")["bank"]["amount"] == "170.00"
    audit = (await db_client.get(f"{_SUPPLEMENTS}/1")).content

    await _ready(db_client, path)
    current = await _book(db_client)
    bank = _cells(current, "closing")["bank"]
    assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
        "150.00", None, None,
    )
    assert bank["supplement_status"] == "needs_review"
    assert bank["supplement"]["source_reference"] == import_id

    correction = _allocate("closing", {second: "20"}, source_reference=second)
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(current, [correction])))
    assert _cells(saved, "closing")["bank"]["amount"] == "170.00"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit


async def test_manual_bank_and_cash_supplements_require_distinct_nonzero_facts(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    account = await _source(db_client, ALPHA, 20)
    book = await _book(db_client)
    reference = "Independent year-end working paper"
    same_fact = [
        (reference, reference.upper()),
        (account, _formatted_iban(ALPHA)),
    ]
    for bank_reference, cash_reference in same_fact:
        edits = [
            _allocate("closing", {account: "20"}, source_reference=bank_reference),
            _edit("cash", "closing", "30", cash_reference),
        ]
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            rejected = _read(await verb(route, json=_command(book, edits)), 400)
            assert rejected["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": row, "position": "closing"}
                for row in ("bank", "cash")
            ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    distinct_items = [
        _allocate("closing", {account: "20"}, source_reference=f"{reference}#bank"),
        _edit("cash", "closing", "30", f"{reference}#cash"),
    ]
    command = _command(book, distinct_items)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        closing = _cells(sheet, "closing")
        assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("20.00", "30.00")


@pytest.mark.parametrize(("bank_alias", "cash_alias", "cash_amount", "first_saved"), [
    ("label", "formatted_iban", "54.37", None),
    ("formatted_iban", "label", "64.12", None),
    ("label", "uuid", "64.12", "bank"),
    ("iban", "label", "64.12", "cash"),
])
async def test_unique_bank_label_aliases_reject_duplicate_opening_evidence_atomically(
    db_client: AsyncClient, bank_alias: str, cash_alias: str, cash_amount: str,
    first_saved: str | None,
) -> None:
    await _setup(db_client)
    account = await _register_source(db_client, {
        "label": "Synthetic Harbor Current", "iban": ALPHA,
    })
    book = await _book(db_client)
    assert book["opening_basis"]["kind"] == "undocumented"
    label = _cells(book, "opening")["bank"]["bank_accounts"][0]["label"]
    references = {
        "label": label.swapcase().replace(" ", "  "), "uuid": account["id"],
        "iban": account["iban"], "formatted_iban": _formatted_iban(account["iban"]),
    }
    bank = _allocate("opening", {account["id"]: "54.37"}, source_reference=references[bank_alias])
    cash = _edit("cash", "opening", cash_amount, references[cash_alias])
    duplicates = {"bank": bank, "cash": cash}
    audit = None
    if first_saved is not None:
        _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [duplicates.pop(first_saved)])))
        book = await _book(db_client)
        audit = (await db_client.get(f"{_SUPPLEMENTS}/1")).content

    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        rejected = _read(await verb(route, json=_command(book, list(duplicates.values()))), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": row, "position": "opening"}
            for row in duplicates
        ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/{book['supplement_version'] + 1}"), 404)

    independent_cash = _edit("cash", "opening", "54.37", f"{label}#independent-cash-count")
    edits = [bank, independent_cash] if first_saved != "bank" else [independent_cash]
    command = _command(book, edits)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        opening = _cells(sheet, "opening")
        for row in ("bank", "cash"):
            cell = opening[row]
            assert (cell["amount"], cell["supplement_status"]) == ("54.37", "applied")
    if audit is not None:
        assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit


@pytest.mark.parametrize(("first_saved", "cash_alias"), [
    ("bank", "iban"), ("cash", "uuid"), (None, "uuid"), (None, "label"),
])
async def test_shared_bank_label_checks_explicit_account_aliases_in_either_edit_order(
    db_client: AsyncClient, first_saved: str | None, cash_alias: str,
) -> None:
    await _setup(db_client)
    label = "Synthetic Canal Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    book = await _book(db_client)
    references = {"iban": _formatted_iban(BRAVO), "uuid": alpha.upper(), "label": label.lower()}
    edits = {
        "bank": _allocate(
            "closing", {alpha: "54.37", bravo: "-54.37"}, source_reference=label,
        ),
        "cash": _edit("cash", "closing", "54.37", references[cash_alias]),
    }
    audit = None
    if first_saved is not None:
        book = _read(await db_client.put(
            _SUPPLEMENTS, json=_command(book, [edits.pop(first_saved)]),
        ))
        audit = (await db_client.get(f"{_SUPPLEMENTS}/1")).content

    capital = _edit("capital", "closing", "77.78", "Independent equity working paper")
    command = _command(book, [*edits.values(), capital])
    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        detail = _read(await verb(route, json=command), 400)["detail"]
        assert detail["code"] == "invalid_supplement"
        assert detail["issues"] == [
            {"code": "duplicate_evidence", "row_id": row, "position": "closing"} for row in edits
        ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/{book['supplement_version'] + 1}"), 404)
    if audit is not None:
        assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit


@pytest.mark.parametrize("proof_kind", ["shared_label", "statement_file"])
async def test_bank_allocations_keep_independent_cash_and_only_claim_selected_nonzero_accounts(
    db_client: AsyncClient, proof_kind: str,
) -> None:
    await _setup(db_client)
    label = "Synthetic Canal Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    charlie = (await _register_source(db_client, {"label": label, "iban": _CHARLIE}))["id"]
    book = await _book(db_client)
    reference = label if proof_kind == "shared_label" else "2026 annual bank statement.pdf"

    for amounts in ({alpha: "54.37"}, {alpha: "54.37", charlie: "0"}):
        edits = [
            _allocate("closing", amounts, source_reference=reference),
            _edit("cash", "closing", "54.37", _formatted_iban(_CHARLIE)),
        ]
        preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=_command(book, edits)))
        assert _cells(preview, "closing")["cash"]["amount"] == "54.37"
        assert _cells(preview, "closing")["bank"]["supplemental_amount"] == "54.37"

    edits = [
        _allocate(
            "closing", {alpha: "54.37", bravo: "23.41", charlie: "0"}, source_reference=reference,
        ),
        _edit("cash", "closing", "54.37", f"{label}#Independent physical cash count"),
        _edit("capital", "closing", "132.15", "Independent equity working paper"),
        *(
            _not_applicable(row, "closing")
            for row, cell in _cells(book, "closing").items()
            if row not in {"bank", "cash", "capital"} and cell["can_mark_not_applicable"]
        ),
    ]
    command = _command(book, edits)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, "closing")
        assert sheet["closing_totals"]["difference"] == "0.00"
        assert (cells["bank"]["amount"], cells["cash"]["amount"]) == ("77.78", "54.37")
        assert {
            item["bank_source_id"]: item["amount"]
            for item in cells["bank"]["evidence"] if item["kind"] == "book_supplement"
        } == {alpha: "54.37", bravo: "23.41", charlie: "0.00"}


@pytest.mark.parametrize(("first_saved", "account_alias", "asset_row"), [
    ("bank", "formatted_iban", "cash"),
    ("cash", "uuid", "cash"),
    ("bank", "display", "inventory"),
    ("bank", "shared_label", "cash"),
    ("cash", "normalized_shared_label", "cash"),
])
async def test_filename_allocations_and_account_asset_reject_duplicates_in_either_order(
    db_client: AsyncClient, first_saved: str, account_alias: str, asset_row: str,
) -> None:
    await _setup(db_client)
    label = "Synthetic Canal Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    book = await _book(db_client)
    references = {
        "formatted_iban": _formatted_iban(ALPHA), "uuid": alpha.upper(),
        "display": f"{label} · IBAN {ALPHA}",
        "shared_label": label, "normalized_shared_label": label.upper().replace(" ", "  "),
    }
    bank = _allocate(
        "closing", {alpha: "54.37", bravo: "23.41"},
        source_reference="2026 annual bank statement.pdf",
    )
    asset = _edit(asset_row, "closing", "54.37", references[account_alias])
    first, second = (bank, asset) if first_saved == "bank" else (asset, bank)
    book = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [first])))
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    (change,) = _read(original)["changes"]
    assert change["decision"]["source_reference"] == first["decision"]["source_reference"]

    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        command = _command(book, [second])
        assert _read(await verb(route, json=command), 400)["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": second["row_id"], "position": "closing"},
        ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/2"), 404)

    opening_asset = {**asset, "position": "opening"}
    independent_asset = _edit(asset_row, "closing", "54.37", "Independent physical count sheet")
    shared = account_alias in {"shared_label", "normalized_shared_label"}
    liability = _edit(
        "long_term_debt", "closing", "54.37" if shared else "20", label if shared else bravo,
        basis="Separate credit facility recorded alongside the deposit account",
    )
    edits = [opening_asset, independent_asset, liability]
    if first_saved != "bank":
        edits.append(bank)
    command = _command(book, edits)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, "closing")
        assert _cells(sheet, "opening")[asset_row]["amount"] == "54.37"
        assert (cells["bank"]["amount"], cells[asset_row]["amount"]) == ("77.78", "54.37")
        debt = cells["long_term_debt"]
        assert (debt["amount"], debt["supplement_status"]) == (
            "54.37" if shared else "20.00", "applied",
        )
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


@pytest.mark.parametrize("first_saved", ["bank", "cash"])
async def test_shared_bank_label_rejects_complete_manual_group_total_in_either_edit_order(
    db_client: AsyncClient, first_saved: str,
) -> None:
    await _setup(db_client)
    label = "Synthetic Estuary Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    bank = _allocate(
        "closing", {alpha: "54.37", bravo: "23.41"},
        source_reference="2026 bank statements.pdf",
    )
    cash = _edit(
        "cash", "closing", "77.78", label.upper().replace(" ", "  "),
        basis="Total for the two accounts on the 2026 bank statements.",
    )
    edits = {"bank": bank, "cash": cash}
    book = await _book(db_client)
    batch = await db_client.post(f"{_SUPPLEMENTS}/preview", json=_command(book, [bank, cash]))
    assert _read(batch, 400)["detail"]["issues"] == [
        {"code": "duplicate_evidence", "row_id": row, "position": "closing"} for row in edits
    ]
    book = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edits.pop(first_saved)])))
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    (second,) = edits.values()
    command = _command(book, [second])
    for rejected in (
        await db_client.post(f"{_SUPPLEMENTS}/preview", json=command),
        await db_client.put(_SUPPLEMENTS, json=command),
    ):
        assert _read(rejected, 400)["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": second["row_id"], "position": "closing"},
        ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/2"), 404)

    independent = _edit("cash", "closing", "77.78", "Independent physical cash count sheet")
    liability = _edit(
        "long_term_debt", "closing", "77.78", label,
        basis="Separate credit agreement issued under the same business unit label.",
    )
    edits_for_balance = [
        independent, liability,
        _edit("capital", "closing", "77.78", "Independent equity working paper"),
        *(
            _not_applicable(row, "closing")
            for row, cell in _cells(book, "closing").items()
            if row not in {"bank", "cash", "capital", "long_term_debt"}
            and cell["can_mark_not_applicable"]
        ),
    ]
    if first_saved == "cash":
        edits_for_balance.append(bank)
    command = _command(book, edits_for_balance)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        closing = _cells(sheet, "closing")
        assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("77.78", "77.78")
        assert closing["long_term_debt"]["amount"] == "77.78"
        assert sheet["closing_totals"]["assets"] == "155.56"
        assert sheet["closing_totals"]["difference"] == "0.00"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_complete_native_bank_group_resolves_shared_label_and_actual_file_aliases(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    label = "Synthetic Estuary Operating Accounts"
    filename = "Synthetic Estuary annual statement 2026.xml"
    for iban, amount in ((ALPHA, "54.00"), (BRAVO, "23.00")):
        source = (await _register_source(db_client, {"label": label, "iban": iban}))["id"]
        _read(await db_client.post(_confirm_path(source), json={
            "expected_version": 0, "opening_date": YEAR[0], "balance": amount,
        }))
    content = _camt(
        Statement("Estuary A", ALPHA, YEAR, 54), Statement("Estuary B", BRAVO, YEAR, 23),
    )
    item = _read(await _upload(
        db_client, filename=filename, content_type="application/xml", content=content,
    ))["item"]
    cash = _edit("cash", "closing", "77", filename)
    before = await _book(db_client)
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(before, [cash])))
    assert _cells(saved, "closing")["cash"]["amount"] == "77.00"
    original = await db_client.get(f"{_SUPPLEMENTS}/1")

    await _ready(db_client, f"{IMPORTS}/{item['id']}")
    book = await _book(db_client)
    for sheet, position in ((book, "closing"), (await _book(db_client, 2027), "opening")):
        cells = _cells(sheet, position)
        assert (cells["bank"]["amount"], cells["bank"]["native_amount"]) == ("77.00", "77.00")
        cash_cell = cells["cash"]
        assert (cash_cell["amount"], cash_cell["supplement_status"]) == (None, "needs_review")
    aliases = (
        label, filename.swapcase().replace(" ", "  "), item["id"], item["file"]["id"].upper(),
    )
    for reference in aliases:
        repeat = _edit("cash", "closing", "77", reference, basis="Total from the bank accounts.")
        command = _command(book, [repeat])
        for rejected in (
            await db_client.post(f"{_SUPPLEMENTS}/preview", json=command),
            await db_client.put(_SUPPLEMENTS, json=command),
        ):
            assert _read(rejected, 400)["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": "cash", "position": "closing"},
            ], reference
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/2"), 404)

    distinct = _edit("cash", "closing", "77", f"{filename}#independent cash count")
    command = _command(book, [distinct])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, "closing")
        assert (cells["bank"]["amount"], cells["cash"]["amount"]) == ("77.00", "77.00")
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_reused_annual_bank_filename_resolves_at_each_cutoff(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    previous_dates = ("2025-01-01", "2025-12-31")
    current_dates = ("2026-02-01", YEAR[1])
    await _source(db_client, ALPHA, 54, date=previous_dates[0])
    await _source(db_client, BRAVO, 23, date=previous_dates[0])
    filename = "statement.xml"
    imports = []
    for year, dates in ((2025, previous_dates), (2026, current_dates)):
        item = _read(await _upload(
            db_client, filename=filename, content_type="application/xml", content=_camt(
                Statement(f"Estuary A {year}", ALPHA, dates, 54),
                Statement(f"Estuary B {year}", BRAVO, dates, 23),
            ),
        ))["item"]
        imports.append(item)

    previous_url = f"{_ANNUAL}/2025/book-supplements"
    previous = await _book(db_client, 2025)
    copied = _edit("cash", "closing", "77", filename)
    before_confirmation = _read(await db_client.put(
        previous_url, json=_command(previous, [copied]),
    ))
    assert _cells(before_confirmation, "closing")["cash"]["amount"] == "77.00"
    original = await db_client.get(f"{previous_url}/1")
    assert original.status_code == 200
    for item in imports:
        await _ready(db_client, f"{IMPORTS}/{item['id']}")

    for year, item in zip((2025, 2026), imports, strict=True):
        book = await _book(db_client, year)
        bank = _cells(book, "closing")["bank"]
        assert bank["amount"] == "77.00"
        assert {
            proof["bank_import_id"] for proof in bank["evidence"]
            if proof["kind"] == "bank_coverage" and proof["amount"] is not None
        } == {item["id"]}
        url = f"{_ANNUAL}/{year}/book-supplements"
        for reference in (filename.upper(), item["id"], item["file"]["id"]):
            duplicate = _edit("cash", "closing", "77", reference, basis=f"{year} bank totals.")
            command = _command(book, [duplicate])
            for response in (
                await db_client.post(f"{url}/preview", json=command),
                await db_client.put(url, json=command),
            ):
                assert _read(response, 400)["detail"]["issues"] == [
                    {"code": "duplicate_evidence", "row_id": "cash", "position": "closing"},
                ], (year, reference)

    previous = await _book(db_client, 2025)
    current = await _book(db_client)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    for book, position, origin in (
        (previous, "closing", "local"), (current, "opening", "inherited"),
    ):
        cells = _cells(book, position)
        assert cells["bank"]["amount"] == "77.00"
        cash = cells["cash"]
        assert (cash["amount"], cash["supplement_status"], cash["supplement_origin"]) == (
            None, "needs_review", origin,
        )
        assert cash["supplement"]["source_reference"] == filename

    independent = _edit("cash", "closing", "77", "2026 physical cash count")
    command = _command(current, [independent])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for book in (preview, saved, await _book(db_client)):
        closing = _cells(book, "closing")
        assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("77.00", "77.00")
    assert (await db_client.get(f"{previous_url}/1")).content == original.content


async def test_reused_bank_filename_prefers_verified_zero_and_keeps_its_account_owners(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    previous_dates = ("2025-01-01", "2025-12-31")
    alpha = await _source(db_client, ALPHA, 54, date=previous_dates[0])
    await _source(db_client, BRAVO, 0)
    charlie = await _source(db_client, _CHARLIE, 11)
    previous_path = await _new_import(db_client, "xml", _camt(
        Statement("Estuary A 2025", ALPHA, previous_dates, 54),
    ))
    current_path = await _new_import(db_client, "xml", _camt(
        Statement("Estuary B 2026", BRAVO, YEAR, 0),
        Statement("Estuary C January–June", _CHARLIE, (YEAR[0], "2026-06-30"), 11),
    ))
    for path in (previous_path, current_path):
        await _ready(db_client, path)

    book = await _book(db_client)
    bank = _cells(book, "closing")["bank"]
    assert bank["amount"] is None
    assert bank["native_amount"] == "0.00"
    assert {
        proof["bank_import_id"] for proof in bank["evidence"]
        if proof["kind"] == "bank_coverage" and proof["amount"] is not None
    } == {current_path.rsplit("/", 1)[-1]}
    for edit in (
        _edit("cash", "closing", "0", "statement.xml"),
        _allocate("closing", {alpha: "54"}, source_reference="statement.xml"),
    ):
        command = _command(book, [edit])
        rejected = await db_client.post(f"{_SUPPLEMENTS}/preview", json=command)
        assert _read(rejected, 400)["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": edit["row_id"], "position": "closing"},
        ]

    owned = _allocate("closing", {charlie: "11"}, source_reference="statement.xml")
    preview = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [owned]),
    ))
    bank = _cells(preview, "closing")["bank"]
    assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
        "0.00", "11.00", None,
    )


async def test_same_cutoff_bank_filenames_keep_duplicate_cash_under_review(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 54)
    await _source(db_client, BRAVO, 23)
    filename = "statement.xml"
    imports = []
    for label, iban, amount in (("Estuary A", ALPHA, 54), ("Estuary B", BRAVO, 23)):
        item = _read(await _upload(
            db_client, filename=filename, content_type="application/xml",
            content=_camt(Statement(label, iban, YEAR, amount)),
        ))["item"]
        imports.append(item)

    first = await _book(db_client)
    command = _command(first, [_edit("cash", "closing", "54", filename)])
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    assert _cells(saved, "closing")["cash"]["amount"] == "54.00"
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    assert original.status_code == 200

    previous_imports = set()
    for item, native_amount in zip(imports, ("54.00", "77.00"), strict=True):
        await _ready(db_client, f"{IMPORTS}/{item['id']}")
        previous_imports.add(item["id"])
        current = await _book(db_client)
        following = await _book(db_client, 2027)
        assert following["opening_basis"]["kind"] == "provisional_carry"
        for sheet, position, origin in (
            (current, "closing", "local"), (following, "opening", "inherited"),
        ):
            bank = _cells(sheet, position)["bank"]
            assert bank["native_amount"] == native_amount
            assert {
                proof["bank_import_id"] for proof in bank["evidence"]
                if proof["kind"] == "bank_coverage" and proof["amount"] is not None
            } == previous_imports
            cash = _cells(sheet, position)["cash"]
            assert (cash["amount"], cash["supplement_status"], cash["supplement_origin"]) == (
                None, "needs_review", origin,
            )

    for sheet, position, url in (
        (current, "closing", _SUPPLEMENTS),
        (following, "opening", f"{_ANNUAL}/2027/book-supplements"),
    ):
        for reference, amount in (
            (filename.upper(), "54"), (filename, "77"),
            (imports[0]["file"]["id"], "54"), (imports[1]["id"], "23"),
        ):
            duplicate = _edit(
                "cash", position, amount, reference, basis="Independent physical cash count.",
            )
            command = _command(sheet, [duplicate])
            for response in (
                await db_client.post(f"{url}/preview", json=command),
                await db_client.put(url, json=command),
            ):
                assert _read(response, 400)["detail"]["issues"] == [
                    {"code": "duplicate_evidence", "row_id": "cash", "position": position},
                ]

    capital = _edit("capital", "closing", "77", "2026 equity working paper EQ-01")
    command = _command(current, [capital])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    current = await _book(db_client)
    for sheet in (preview, saved, current):
        cash = _cells(sheet, "closing")["cash"]
        assert (cash["amount"], cash["supplement_status"]) == (None, "needs_review")
    assert _cells(await _book(db_client, 2027), "opening")["cash"]["amount"] is None

    independent = _edit("cash", "closing", "54", "2026-12-31 signed cash count CC-0042")
    loan = _edit("long_term_debt", "closing", "54", "Independent loan agreement LN-0047")
    command = _command(current, [independent, loan, *(
        _not_applicable(row, "closing")
        for row, cell in _cells(current, "closing").items()
        if row not in {"capital", "cash", "long_term_debt"} and cell["can_mark_not_applicable"]
    )])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        closing = _cells(sheet, "closing")
        assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("77.00", "54.00")
        assert sheet["closing_totals"]["assets"] == "131.00"
        assert sheet["closing_totals"]["difference"] == "0.00"
    assert _cells(await _book(db_client, 2027), "opening")["cash"]["amount"] == "54.00"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_confirmed_bank_filename_resolves_only_unique_files_and_preserves_owned_subsets(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 54)
    bravo = await _source(db_client, BRAVO, 23)
    charlie = await _source(db_client, _CHARLIE, 11)
    filename = "Synthetic Estuary statement.xml"

    async def confirm(filename: str, *statements: Statement) -> dict:
        item = _read(await _upload(
            db_client, filename=filename, content=_camt(*statements),
            content_type="application/xml",
        ))["item"]
        await _ready(db_client, f"{IMPORTS}/{item['id']}")
        return item

    first = await confirm(
        filename, Statement("Estuary A annual", ALPHA, YEAR, 54),
        Statement("Estuary B January–June", BRAVO, (YEAR[0], "2026-06-30"), 23),
    )
    book = await _book(db_client)
    aliases = (filename, first["id"], first["file"]["id"])
    for reference in aliases:
        allocation = _allocate("closing", {bravo: "23"}, source_reference=reference)
        preview = _read(await db_client.post(
            f"{_SUPPLEMENTS}/preview", json=_command(book, [allocation]),
        ))
        closing = _cells(preview, "closing")["bank"]
        assert (closing["native_amount"], closing["supplemental_amount"]) == ("54.00", "23.00")
        assert closing["amount"] is None  # Charlie still has no cutoff proof.
        wrong_account = _allocate("closing", {charlie: "11"}, source_reference=reference)
        rejected = await db_client.post(
            f"{_SUPPLEMENTS}/preview", json=_command(book, [wrong_account]),
        )
        assert _read(rejected, 400)["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
        ], reference

    second = await confirm(
        filename.upper().replace(" ", "  "), Statement("Independent C annual", _CHARLIE, YEAR, 11),
    )
    book = await _book(db_client)
    for reference in (first["id"], first["file"]["id"], second["id"], second["file"]["id"]):
        cash = _edit("cash", "closing", "54", reference)
        rejected = await db_client.post(f"{_SUPPLEMENTS}/preview", json=_command(book, [cash]))
        assert _read(rejected, 400)["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": "cash", "position": "closing"},
        ], reference

    bank = _allocate("closing", {bravo: "23"}, source_reference=filename)
    duplicate = _edit("cash", "closing", "54", filename, basis="Independent physical cash count.")
    rejected = await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [bank, duplicate]),
    )
    assert _read(rejected, 400)["detail"]["issues"] == [
        {"code": "duplicate_evidence", "row_id": "cash", "position": "closing"},
    ]

    cash = _edit("cash", "closing", "54", "2026-12-31 Estuary signed cash count CC-0003")
    command = _command(book, [bank, cash])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        closing = _cells(sheet, "closing")
        assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("88.00", "54.00")


async def test_same_bank_filename_keeps_whole_original_ownership_without_cutoff_proof(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    alpha = await _source(db_client, ALPHA, 54)
    bravo = await _source(db_client, BRAVO, 23)
    charlie = await _source(db_client, _CHARLIE, 11)
    filename = "statement.xml"
    import_ids = []
    for iban, amount in ((ALPHA, 54), (BRAVO, 23)):
        path = await _new_import(db_client, "xml", _camt(
            Statement(f"Estuary {iban} first half", iban, (YEAR[0], "2026-06-30"), amount),
        ))
        await _ready(db_client, path)
        import_ids.append(path.rsplit("/", 1)[-1])

    book = await _book(db_client)
    assert _cells(book, "closing")["bank"]["native_amount"] is None
    for amounts in ({alpha: "54", bravo: "23"}, {charlie: "11"}):
        wrong = _allocate("closing", amounts, source_reference=filename)
        command = _command(book, [wrong])
        for response in (
            await db_client.post(f"{_SUPPLEMENTS}/preview", json=command),
            await db_client.put(_SUPPLEMENTS, json=command),
        ):
            assert _read(response, 400)["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
            ]

    owned = _allocate("closing", {alpha: "54"}, source_reference=filename)
    preview = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [owned]),
    ))
    assert _cells(preview, "closing")["bank"]["supplemental_amount"] == "54.00"
    exact = _allocate("closing", {alpha: "54"}, source_reference=import_ids[0])
    bank = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [exact])))
    duplicate = _edit("cash", "closing", "53", filename.upper())
    rejected = await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(bank, [duplicate]),
    )
    assert _read(rejected, 400)["detail"]["issues"] == [
        {"code": "duplicate_evidence", "row_id": "cash", "position": "closing"},
    ]


async def test_complete_mixed_bank_group_rechecks_signed_total_on_read_and_carry(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _setup(db_client)
    label = "Synthetic Estuary Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    charlie = (await _register_source(db_client, {"label": label, "iban": _CHARLIE}))["id"]
    period = ("2025-01-01", "2025-12-31")
    url = f"{_ANNUAL}/2025/book-supplements"
    book = await _book(db_client, 2025)
    bank = _allocate(
        "closing", {alpha: "54.37", bravo: "-23.41"},
        source_reference="2025 Estuary A and B statement.pdf",
    )
    cash = _edit("cash", "closing", "40.96", label)
    command = _command(book, [bank, cash])
    saved = _read(await db_client.put(url, json=command))
    closing = _cells(saved, "closing")
    assert (closing["bank"]["amount"], closing["bank"]["supplemental_amount"]) == (None, "54.37")
    debt = closing["other_current_debt"]
    assert (debt["amount"], debt["supplemental_amount"]) == (None, "23.41")
    assert closing["cash"]["amount"] == "40.96"
    original = await db_client.get(f"{url}/1")

    _read(await db_client.post(_confirm_path(charlie), json={
        "expected_version": 0, "opening_date": period[0], "balance": "10.00",
    }))
    await _bank_statement(db_client, Statement("Estuary C native cutoff", _CHARLIE, period, 10))
    prior = await _book(db_client, 2025)
    current = await _book(db_client)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    for sheet, position, origin in ((prior, "closing", "local"), (current, "opening", "inherited")):
        cells = _cells(sheet, position)
        assert cells["bank"]["native_amount"] == "10.00"
        for row in ("bank", "cash"):
            cell = cells[row]
            assert (cell["amount"], cell["supplement_status"], cell["supplement_origin"]) == (
                None, "needs_review", origin,
            )
    assert (await db_client.get(f"{url}/1")).content == original.content

    for non_match in ("30.96", "87.78"):
        different = _edit("cash", "closing", non_match, label, basis="A separate cash voucher.")
        preview = _read(await db_client.post(f"{url}/preview", json=_command(prior, [different])))
        cells = _cells(preview, "closing")
        assert (cells["bank"]["amount"], cells["cash"]["amount"]) == ("64.37", non_match)
        assert cells["other_current_debt"]["amount"] == "23.41"

    cash = _edit("cash", "closing", "40.96", "Independent physical cash count sheet")
    saved = _read(await db_client.put(url, json=_command(prior, [cash])))
    for sheet, position in ((saved, "closing"), (await _book(db_client), "opening")):
        cells = _cells(sheet, position)
        assert (cells["bank"]["amount"], cells["cash"]["amount"]) == ("64.37", "40.96")
        assert cells["other_current_debt"]["amount"] == "23.41"
    assert (await db_client.get(f"{url}/1")).content == original.content


async def test_cutoff_proof_resolves_a_saved_shared_label_asset_against_the_allocation(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    label = "Synthetic Estuary Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    cash = _edit("cash", "closing", "54.37", label, basis="The amount in the annual statement")
    statement = "2026 bank statements.pdf"
    book = await _book(db_client)

    equal_allocations = _allocate(
        "closing", {alpha: "54.37", bravo: "54.37"}, source_reference=statement,
    )
    invalid = _command(book, [equal_allocations, cash])
    rejected = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=invalid), 400)
    assert rejected["detail"]["issues"] == [
        {"code": "duplicate_evidence", "row_id": row, "position": "closing"}
        for row in ("bank", "cash")
    ]

    # B's missing balance leaves the shared reference ambiguous at the cutoff.
    bank = _allocate("closing", {alpha: "54.37"}, source_reference=statement)
    command = _command(book, [bank, cash])
    before = _read(await db_client.put(_SUPPLEMENTS, json=command))
    cells = _cells(before, "closing")
    assert (cells["bank"]["amount"], cells["bank"]["supplemental_amount"]) == (None, "54.37")
    assert (cells["cash"]["amount"], cells["cash"]["supplement_status"]) == ("54.37", "applied")
    revision_url = f"{_SUPPLEMENTS}/1"
    original = await db_client.get(revision_url)
    original_cash = next(c for c in _read(original)["changes"] if c["row_id"] == "cash")
    assert original_cash["decision"]["source_reference"] == label
    assert original_cash["effective_amount"] == "54.37"

    _read(await db_client.post(_confirm_path(bravo), json={
        "expected_version": 0, "opening_date": YEAR[0], "balance": "23.00",
    }))
    await _bank_statement(db_client, Statement("Source B cutoff proof", BRAVO, YEAR, 23))
    current = await _book(db_client)
    cells = _cells(current, "closing")
    assert cells["bank"]["native_amount"] == "23.00"
    for row in ("bank", "cash"):
        assert (cells[row]["amount"], cells[row]["supplement_status"]) == (None, "needs_review")
    assert (await db_client.get(revision_url)).content == original.content

    independent = _edit("cash", "closing", "54.37", f"{label}#physical cash count")
    command = _command(current, [independent])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, "closing")
        assert (cells["bank"]["amount"], cells["cash"]["amount"]) == ("77.37", "54.37")
    assert (await db_client.get(revision_url)).content == original.content


@pytest.mark.parametrize("proof_kind", ["shared_label", "statement_file", "allocated_label"])
async def test_saved_bank_allocation_duplicate_is_rechecked_in_prior_and_provisional_carry(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, proof_kind: str,
) -> None:
    await _setup(db_client)
    label = "Synthetic Canal Operating Accounts"
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    bravo = (await _register_source(db_client, {"label": label, "iban": BRAVO}))["id"]
    url = f"{_ANNUAL}/2025/book-supplements"
    prior = await _book(db_client, 2025)
    reference = label if proof_kind == "shared_label" else "2025 annual bank statement.pdf"
    bank = _allocate("closing", {alpha: "54.37", bravo: "23.41"}, source_reference=reference)
    cash_reference = label if proof_kind == "allocated_label" else _formatted_iban(ALPHA)
    cash = _edit("cash", "closing", "54.37", cash_reference)

    # Write the legacy revision via the API with the two source identities still separate.
    resolver = book_balance.resolve_bank_reference
    with monkeypatch.context() as earlier:
        earlier.setattr(
            book_balance, "resolve_bank_reference",
            lambda index, reference, **kwargs: None if reference == cash_reference else resolver(
                index, reference, **kwargs,
            ),
        )
        previous = _read(await db_client.put(url, json=_command(prior, [bank, cash])))
        cells = _cells(previous, "closing")
        assert (cells["bank"]["amount"], cells["cash"]["amount"]) == ("77.78", "54.37")
    original = await db_client.get(f"{url}/1")
    assert original.status_code == 200

    prior = await _book(db_client, 2025)
    current = await _book(db_client)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    for sheet, position, origin in ((prior, "closing", "local"), (current, "opening", "inherited")):
        for edit in (bank, cash):
            cell = _cells(sheet, position)[edit["row_id"]]
            assert (cell["amount"], cell["supplement_status"], cell["supplement_origin"]) == (
                None, "needs_review", origin,
            )
            assert cell["supplement"]["source_reference"] == edit["decision"]["source_reference"]

    if proof_kind == "shared_label":
        correction = {**cash, "decision": None}
        expected_cash = (None, None)
    else:
        correction = _edit("cash", "closing", "54.37", "Independent cash count sheet")
        expected_cash = ("54.37", "applied")
    command = _command(prior, [correction])
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    saved = _read(await db_client.put(url, json=command))
    for sheet, position in (
        (preview, "closing"), (saved, "closing"), (await _book(db_client), "opening"),
    ):
        cells = _cells(sheet, position)
        assert (cells["bank"]["amount"], cells["bank"]["supplement_status"]) == ("77.78", "applied")
        assert (cells["cash"]["amount"], cells["cash"]["supplement_status"]) == expected_cash
    assert saved["supplement_version"] == 2
    assert (await db_client.get(f"{url}/1")).content == original.content


@pytest.mark.parametrize("proof", ["verified", "unproved", "not_yet_open"])
async def test_unique_bank_label_has_the_same_allocation_owner_as_uuid_and_iban(
    db_client: AsyncClient, proof: str,
) -> None:
    await _setup(db_client)
    label = "Synthetic Dune Business Current"
    alpha = await _register_source(db_client, {"label": label, "iban": ALPHA})
    bravo = (await _register_source(db_client, {"label": "Second account", "iban": BRAVO}))["id"]
    if proof != "unproved":
        opening_on = "2026-02-01" if proof == "not_yet_open" else YEAR[0]
        _read(await db_client.post(_confirm_path(alpha["id"]), json={
            "expected_version": 0, "opening_date": opening_on, "balance": "31.13",
            "account_opened_on": opening_on,
        }))
    book = await _book(db_client)
    bank = _cells(book, "opening")["bank"]
    alpha_proof = next(item for item in bank["evidence"] if (
        item["bank_source_id"] == alpha["id"] and item["kind"] in {
            "bank_account", "bank_account_not_yet_open",
        }
    ))
    assert alpha_proof["reference"] == label
    expected_native = "31.13" if proof == "verified" else None
    assert bank["native_amount"] == expected_native

    for alias in (label.lower().replace(" ", "  "), alpha["id"], _formatted_iban(alpha["iban"])):
        wrong_owner = _allocate("opening", {bravo: "54.37"}, source_reference=alias)
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            command = _command(book, [wrong_owner])
            rejected = _read(await verb(route, json=command), 400)
            assert rejected["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": "bank", "position": "opening"},
            ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/1"), 404)

    annex = _allocate("opening", {bravo: "54.37"}, source_reference=f"{label}#B-cutoff-annex")
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [annex])))
    bank = _cells(saved, "opening")["bank"]
    assert bank["supplemental_amount"] == "54.37" and bank["supplement_status"] == "applied"
    assert bank["amount"] == {"verified": "85.50", "unproved": None, "not_yet_open": "54.37"}[proof]


async def test_later_bank_identity_revalidates_saved_and_inherited_duplicates(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    label = "Synthetic Marsh Business Current"
    url = f"{_ANNUAL}/2025/book-supplements"
    prior = await _book(db_client, 2025)
    bank = _edit("bank", "closing", "54.37", label)
    cash = _edit("cash", "closing", "54.37", _formatted_iban(ALPHA))
    saved = _read(await db_client.put(url, json=_command(prior, [bank, cash])))
    original = await db_client.get(f"{url}/1")
    for row in ("bank", "cash"):
        assert _cells(saved, "closing")[row]["amount"] == "54.37"

    alpha = await _register_source(db_client, {"label": label, "iban": ALPHA})
    prior = await _book(db_client, 2025)
    current = await _book(db_client)
    assert current["opening_basis"]["kind"] == "provisional_carry"
    for sheet, position, origin in ((prior, "closing", "local"), (current, "opening", "inherited")):
        for edit in (bank, cash):
            cell = _cells(sheet, position)[edit["row_id"]]
            assert (cell["amount"], cell["supplement_status"], cell["supplement_origin"]) == (
                None, "needs_review", origin,
            )
            assert cell["supplement"]["source_reference"] == edit["decision"]["source_reference"]
    assert (await db_client.get(f"{url}/1")).content == original.content

    fixed_bank = _allocate("closing", {alpha["id"]: "54.37"}, source_reference=label)
    clear_cash = {**cash, "decision": None}
    command = _command(prior, [fixed_bank, clear_cash])
    preview = _read(await db_client.post(f"{url}/preview", json=command))
    resolved = _read(await db_client.put(url, json=command))
    current = await _book(db_client)
    for sheet, position in ((preview, "closing"), (resolved, "closing"), (current, "opening")):
        cells = _cells(sheet, position)
        assert (cells["bank"]["amount"], cells["bank"]["supplement_status"]) == ("54.37", "applied")
        assert cells["cash"]["supplement"] is None and cells["cash"]["amount"] is None
    assert (await db_client.get(f"{url}/1")).content == original.content


async def test_account_label_and_older_equipment_title_keep_separate_evidence(
    db_client: AsyncClient,
) -> None:
    seeds = await _setup(db_client)
    label = "Synthetic Workshop Reserve"
    fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    asset = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2025-12-20",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": label,
            "useful_life_years": 5,
            "in_service_date": YEAR[0],
            "residual_value": "0.00",
            "business_percentage": "100.000",
            "use_type": "FULL_BUSINESS",
        },
    )
    alpha = (await _register_source(db_client, {"label": label, "iban": ALPHA}))["id"]
    book = await _book(db_client)
    label_alloc = _allocate("opening", {alpha: "600"}, source_reference=label)
    command = _command(book, [label_alloc])
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    asset_id = asset["linked_fixed_asset_id"]
    for sheet in (preview, saved, await _book(db_client)):
        cells = _cells(sheet, "opening")
        assert (cells["bank"]["amount"], cells["equipment"]["amount"]) == ("600.00", "600.00")
        assert any(proof["source_id"] == asset_id for proof in cells["equipment"]["evidence"])

    bravo = (await _register_source(db_client, {"label": asset_id, "iban": BRAVO}))["id"]
    book = await _book(db_client)
    reused_asset = _allocate("closing", {bravo: "490"}, source_reference=asset_id)
    rejected = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [reused_asset]),
    ), 400)
    assert rejected["detail"]["issues"] == [
        {"code": "duplicate_evidence", "row_id": "bank", "position": "closing"},
    ]


@pytest.mark.parametrize("first_saved", [None, "bank", "cash"])
async def test_offsetting_bank_allocations_still_consume_nonzero_manual_evidence(
    db_client: AsyncClient, first_saved: str | None,
) -> None:
    await _setup(db_client)
    first = await _source(db_client, ALPHA, 150)
    second = await _source(db_client, BRAVO, -150)
    book = await _book(db_client)
    reference = "Independent cutoff memorandum"
    bank = _allocate("closing", {first: "150", second: "-150"}, source_reference=reference)
    cash = _edit("cash", "closing", "150", reference.upper())
    duplicates = {"bank": bank, "cash": cash}
    audit = None
    if first_saved is not None:
        _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [duplicates.pop(first_saved)])))
        book = await _book(db_client)
        audit = (await db_client.get(f"{_SUPPLEMENTS}/1")).content
    for verb, route in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        rejected = _read(await verb(route, json=_command(book, list(duplicates.values()))), 400)
        assert rejected["detail"]["issues"] == [
            {"code": "duplicate_evidence", "row_id": row, "position": "closing"}
            for row in duplicates
        ]
    assert await _book(db_client) == book
    _read(await db_client.get(f"{_SUPPLEMENTS}/{book['supplement_version'] + 1}"), 404)
    if audit is not None:
        assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit

    # An independent zero position can share the same working-paper reference.
    zero_bank = _allocate("closing", {first: "0", second: "0"}, source_reference=reference)
    zero_bank_edits = [zero_bank, cash] if first_saved != "cash" else [zero_bank]
    zero_preview = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, zero_bank_edits),
    ))
    closing = _cells(zero_preview, "closing")
    assert (closing["bank"]["status"], closing["cash"]["amount"]) == ("confirmed_zero", "150.00")
    zero_cash = _edit("cash", "closing", "0", reference)
    zero_cash_edits = [bank, zero_cash] if first_saved != "bank" else [zero_cash]
    zero_preview = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, zero_cash_edits),
    ))
    closing = _cells(zero_preview, "closing")
    assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("150.00", "0.00")
    assert closing["other_current_debt"]["amount"] == "150.00"

    distinct = [
        _allocate("closing", {first: "150", second: "-150"}, source_reference=f"{reference}#bank"),
        _edit("cash", "closing", "150", f"{reference}#count"),
    ]
    command = _command(book, distinct)
    preview = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
    saved = _read(await db_client.put(_SUPPLEMENTS, json=command))
    for sheet in (preview, saved, await _book(db_client)):
        closing = _cells(sheet, "closing")
        assert (closing["bank"]["amount"], closing["cash"]["amount"]) == ("150.00", "150.00")
        assert closing["other_current_debt"]["amount"] == "150.00"
    if audit is not None:
        assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == audit


async def test_account_coverage_replaces_equal_amounts_and_keeps_disagreement_visible(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    zero = await _source(db_client, ALPHA, 0)
    second = await _source(db_client, BRAVO, 100)
    third = await _source(db_client, _CHARLIE, 35)
    fourth = await _source(db_client, _DELTA, 10)
    await _bank_statement(db_client, Statement("Confirmed zero account", ALPHA, YEAR, 0))
    book = await _book(db_client)
    bank = _cells(book, "closing")["bank"]
    assert (bank["native_amount"], bank["amount"], bank["status"]) == ("0.00", None, "unknown")
    assert {row["source_id"]: row["status"] for row in bank["bank_accounts"]} == {
        zero: "verified", second: "missing", third: "missing", fourth: "missing",
    }
    for kind in ("bank_account", "bank_coverage"):
        native = next(proof for proof in bank["evidence"] if (
            proof["kind"] == kind and proof["bank_source_id"] == zero and proof["amount"] == "0.00"
        ))
        duplicate = _edit("cash", "closing", "100", native["source_id"])
        command = _command(book, [duplicate])
        for verb, route in (
            (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
        ):
            assert _read(await verb(route, json=command), 400)["detail"]["issues"] == [
                {"code": "duplicate_evidence", "row_id": "cash", "position": "closing"},
            ]

    unassigned = _edit("bank", "closing", "135", "Unassigned balance")
    issue = _read(
        await db_client.post(f"{_SUPPLEMENTS}/preview", json=_command(book, [unassigned])), 400,
    )["detail"]["issues"][0]
    assert issue["code"] == "bank_allocation_required"
    verified = _allocate("closing", {zero: "0"})
    issue = _read(
        await db_client.post(f"{_SUPPLEMENTS}/preview", json=_command(book, [verified])), 400,
    )["detail"]["issues"][0]
    assert issue["code"] == "native_evidence_conflict"
    wrong_total = _edit("bank", "closing", "99", "Portal statement")
    wrong_total["decision"]["bank_allocations"] = [{"source_id": second, "amount": "100"}]
    issue = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [wrong_total]),
    ), 400)["detail"]["issues"][0]
    assert issue["code"] == "invalid_bank_allocation"
    partial = _allocate("closing", {second: "100"})
    projected = _read(await db_client.post(
        f"{_SUPPLEMENTS}/preview", json=_command(book, [partial]),
    ))
    bank = _cells(projected, "closing")["bank"]
    assert bank["amount"] is None and bank["supplemental_amount"] == "100.00"

    for mode in ("documented_balance", "additional"):
        edit = _allocate("closing", {second: "100", third: "35", fourth: "10"}, mode)
        command = _command(book, [edit])
        projected = _read(await db_client.post(f"{_SUPPLEMENTS}/preview", json=command))
        bank = _cells(projected, "closing")["bank"]
        assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
            "0.00", "145.00", "145.00",
        )
    _read(await db_client.put(_SUPPLEMENTS, json=command))
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    original_decision = _read(original)["changes"][0]["decision"]
    assert original_decision["amount"] == "145.00"

    await _bank_statement(db_client, Statement("Second account B", BRAVO, YEAR, 100))
    bank = _cells(await _book(db_client), "closing")["bank"]
    assert (
        bank["native_amount"], bank["supplemental_amount"], bank["amount"],
        bank["supplement_status"],
    ) == ("100.00", "45.00", "145.00", "partially_superseded")
    assert bank["bank_discrepancies"] == []

    extra = Movement(
        "one-unit", "2026-08-08", "2026-08-08", "2026-08-08", 1, 35, "Bank interest",
    )
    await _bank_statement(db_client, Statement("Third account C", _CHARLIE, YEAR, 35, (extra,)))
    latest = await _book(db_client)
    bank = _cells(latest, "closing")["bank"]
    assert (
        bank["native_amount"], bank["supplemental_amount"], bank["amount"],
        bank["supplement_status"],
    ) == ("136.00", "10.00", None, "needs_review")
    assert bank["status"] == "unknown"
    assert latest["closing_totals"]["assets"] is None
    assert bank["bank_discrepancies"] == [{
        "source_id": third, "manual_amount": "35.00", "native_amount": "36.00",
        "difference": "1.00",
    }]
    proofs = {
        proof["kind"]: proof for proof in bank["evidence"] if proof["bank_source_id"] == third
    }
    assert proofs["bank_coverage"]["amount"] == "36.00"
    assert proofs["bank_coverage"]["bank_import_id"] is not None
    assert proofs["book_supplement"]["amount"] == "35.00"
    assert len(bank["supplement"]["bank_allocations"]) == 3
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content

    # An explicit re-review keeps the still needed allocation in a new revision.
    review = _command(latest, [_allocate("closing", {fourth: "10"})])
    resolved = _read(await db_client.put(_SUPPLEMENTS, json=review))
    bank = _cells(resolved, "closing")["bank"]
    assert bank["amount"] == "146.00" and bank["bank_discrepancies"] == []
    revision = _read(await db_client.get(f"{_SUPPLEMENTS}/2"))["changes"][0]
    assert revision["previous_decision"] == original_decision
    assert revision["decision"]["bank_allocations"] == [{"source_id": fourth, "amount": "10.00"}]

    await _bank_statement(db_client, Statement("Fourth account D", _DELTA, YEAR, 10))
    bank = _cells(await _book(db_client), "closing")["bank"]
    assert bank["amount"] == "146.00" and bank["supplement_status"] == "superseded"
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


@pytest.mark.parametrize("reference_kind", ["historical", "fuzzy_label", "shared_label"])
async def test_standalone_bank_balance_before_actual_activity_can_be_documented(
    db_client: AsyncClient, reference_kind: str,
) -> None:
    await _setup(db_client)
    label = "Future account"
    ibans = (ALPHA, BRAVO) if reference_kind == "shared_label" else (ALPHA,)
    for iban in ibans:
        future = (await _register_source(db_client, {"label": label, "iban": iban}))["id"]
        _read(await db_client.post(_confirm_path(future), json={
            "expected_version": 0,
            "opening_date": "2027-02-01",
            "account_opened_on": "2027-02-01",
            "balance": "0",
        }))
    book = await _book(db_client)
    reference = {
        "historical": "Independent historical bank balance",
        "fuzzy_label": "Future account predecessor record",
        "shared_label": label,
    }[reference_kind]
    edit = _edit("bank", "closing", "25", reference)
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])))
    bank = _cells(saved, "closing")["bank"]
    assert bank["bank_accounts"] == []
    assert (bank["native_amount"], bank["supplemental_amount"], bank["amount"]) == (
        "0.00", "25.00", "25.00",
    )


async def test_committed_revision_rejects_late_decisions_and_preserves_audit_bytes(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    await _setup(db_client)
    edits = [
        _edit("trade_creditors", "closing", "30", "December supplier statement"),
        _edit("cash", "opening", "5", "Opening cash count"),
    ]
    book = await _book(db_client)
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, edits)))
    revision_url = f"{_SUPPLEMENTS}/1"
    annual_url = f"{_ANNUAL}/2026"
    original = await db_client.get(revision_url)
    before = await db_client.get(annual_url)
    revision = _read(original)
    assert {(change["row_id"], change["position"]) for change in revision["changes"]} == {
        ("trade_creditors", "closing"), ("cash", "opening"),
    }
    assert _read(before)["balance_sheet"] == saved

    company_id = UUID(book["book_year"]["company_id"])
    revision_identity = {"company_id": company_id, "book_year_id": UUID(book["book_year"]["id"])}
    cash = insert(BookSupplementDecisionRecord).values(
        **revision_identity, row_id="cash", position="closing", kind="amount",
        mode="documented_balance", amount=Decimal("45"), basis="Closing cash count",
        source_reference="Closing cash ledger",
    )
    async with runtime_session_maker() as runtime:
        with pytest.raises(IntegrityError, match="requires a new supplement revision"):
            async with runtime.begin():
                await set_rls_company(runtime, company_id)
                assert await runtime.scalar(text("SELECT current_user")) == (
                    get_settings().postgres_app_user
                )
                await runtime.execute(insert(BookSupplementRevisionRecord).values(
                    **revision_identity, version=2, previous_version=1,
                    basis_version=saved["basis_version"], opening_provenance={},
                    reason="Synthetic rollback probe", actor_id=UUID(revision["actor_id"]),
                    saved_at=datetime.now(UTC),
                ))
                await runtime.execute(cash.values(version=2))
                await runtime.execute(cash.values(version=1))

    assert (await db_client.get(revision_url)).content == original.content
    assert (await db_client.get(annual_url)).content == before.content
    assert _read(await db_client.get(f"{_SUPPLEMENTS}/2"), 404)["detail"]["code"] == (
        "revision_not_found"
    )

    second = _edit("cash", "closing", "45", "Closing cash ledger")
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(saved, [second])))
    assert saved["supplement_version"] == 2
    assert _cells(saved, "closing")["cash"]["amount"] == "45.00"
    assert (await db_client.get(revision_url)).content == original.content


async def test_book_allocation_reference_is_company_scoped_for_the_runtime_role(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    await _setup(db_client)
    own = UUID(await _source(db_client, ALPHA, 100))
    late = UUID(await _source(db_client, BRAVO, 50))
    book = await _book(db_client)
    first = _allocate("closing", {str(own): "100"})
    _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [first])))
    original = await db_client.get(f"{_SUPPLEMENTS}/1")
    actor = UUID(_read(original)["actor_id"])
    company_id = UUID(book["book_year"]["company_id"])
    book_year_id = UUID(book["book_year"]["id"])
    async with admin_session_maker() as admin:
        company = Company(name="Other synthetic enterprise", base_currency="EUR")
        admin.add(company)
        await admin.flush()
        other = BankSource(
            company_id=company.id, iban=_CHARLIE, label="Other balance",
            currency="EUR", created_by=actor,
        )
        admin.add(other)
        await admin.commit()
        foreign = other.id

    book = await _book(db_client)
    edit = _allocate("closing", {str(foreign): "100"})
    for verb, route in ((db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS)):
        rejected = _read(await verb(route, json=_command(book, [edit])), 400)
        assert rejected["detail"]["issues"][0]["code"] == "invalid_bank_allocation"

    async with runtime_session_maker() as runtime:
        await set_rls_company(runtime, company_id)
        assert await runtime.scalar(text("SELECT current_user")) == get_settings().postgres_app_user
        assert await runtime.scalar(select(BankSource.id).where(BankSource.id == foreign)) is None
        key = {"company_id": company_id, "book_year_id": book_year_id, "version": 2}
        async with runtime.begin_nested():
            await runtime.execute(insert(BookSupplementRevisionRecord).values(
                **key, previous_version=1, basis_version=book["basis_version"],
                opening_provenance={}, reason="Synthetic direct constraint probe",
                actor_id=actor, saved_at=datetime.now(UTC),
            ))
        cell = {**key, "row_id": "bank", "position": "closing"}
        async with runtime.begin_nested():
            await runtime.execute(insert(BookSupplementDecisionRecord).values(
                **cell, kind="amount", mode="additional", amount=Decimal("100"), basis="Synthetic",
                source_reference="New portal balance",
                previous_kind="amount", previous_mode="additional",
                previous_amount=Decimal("100"), previous_basis="Frozen portal balance",
                previous_source_reference="Original portal reading",
            ))
        for previous in (False, True):
            await runtime.execute(insert(BookSupplementBankAllocationRecord).values(
                **cell, is_previous=previous, source_id=own, amount=Decimal("100"),
            ))
            with pytest.raises(IntegrityError, match="fk_book_supplement_bank_allocation_source"):
                async with runtime.begin_nested():
                    await runtime.execute(insert(BookSupplementBankAllocationRecord).values(
                        **cell, is_previous=previous, source_id=foreign, amount=Decimal("100"),
                    ))
        with pytest.raises(IntegrityError, match="requires a new amount decision"):
            async with runtime.begin_nested():
                await runtime.execute(insert(BookSupplementBankAllocationRecord).values(
                    **(cell | {"version": 1}),
                    is_previous=False, source_id=late, amount=Decimal("50"),
                ))
        await runtime.rollback()
    assert (await db_client.get(f"{_SUPPLEMENTS}/1")).content == original.content


async def test_historical_baseline_gap_and_true_future_account_are_distinct(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    current = await _source(db_client, ALPHA, 0)
    historical = await _source(db_client, BRAVO, 40, date="2026-03-01")
    future = (await _register_source(db_client, {"label": "New account", "iban": _CHARLIE}))["id"]
    opening = {
        "expected_version": 0,
        "opening_date": "2027-02-01",
        "account_opened_on": "2027-02-01",
        "balance": "0",
    }
    _read(await db_client.post(
        _confirm_path(future), json={**opening, "account_opened_on": 1801440000},
    ), 422)
    _read(await db_client.post(_confirm_path(future), json=opening))
    opening.pop("account_opened_on")
    corrected = _read(await db_client.post(
        _confirm_path(future), json={**opening, "expected_version": 1, "reason": "Retain launch"},
    ))
    assert corrected["opening"]["account_opened_on"] == "2027-02-01"

    book = await _book(db_client)
    bank = _cells(book, "opening")["bank"]
    assert (bank["native_amount"], bank["amount"]) == ("0.00", None)
    assert {row["source_id"]: row["status"] for row in bank["bank_accounts"]} == {
        current: "verified", historical: "missing",
    }
    edit = _allocate("opening", {historical: "40"})
    saved = _read(await db_client.put(_SUPPLEMENTS, json=_command(book, [edit])))
    assert _cells(saved, "opening")["bank"]["amount"] == "40.00"

    # Confirming the 2026 cutoff for two existing accounts must not make
    # the documented 2027 account appear in the 2026 balance.
    await _bank_statement(db_client, Statement("Existing zero", ALPHA, YEAR, 0))
    await _bank_statement(db_client, Statement("March onwards", BRAVO, ("2026-03-01", YEAR[1]), 40))
    latest = _cells(await _book(db_client), "closing")["bank"]
    assert latest["amount"] == "40.00" and latest["status"] == "calculated"
    assert {row["source_id"] for row in latest["bank_accounts"]} == {current, historical}

    created_after_statement = _read(await db_client.post(_confirm_path(historical), json={
        "expected_version": 1,
        "opening_date": "2026-03-01",
        "account_opened_on": "2026-02-20",
        "balance": "40",
        "reason": "Actual launch documented",
    }))
    assert created_after_statement["opening"]["account_opened_on"] == "2026-02-20"
    assert _cells(await _book(db_client), "opening")["bank"]["supplement_status"] == "needs_review"
    # A later correction cannot negate already stored authoritative coverage.
    conflict = _read(await db_client.post(_confirm_path(historical), json={
        "expected_version": 2,
        "opening_date": "2026-12-31",
        "account_opened_on": "2026-05-01",
        "balance": "40",
        "reason": "Test contradiction",
    }), 409)
    assert conflict["detail"]["code"] == "BANK_OPENING_EVIDENCE_CONFLICT"


async def test_override_audits_the_exact_inherited_amount_and_local_removal(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    prior = await _book(db_client)
    closing = _edit("trade_creditors", "closing", "30", "Supplier statement")
    prior = _read(await db_client.put(_SUPPLEMENTS, json=_command(prior, [closing])))
    current_url = f"{_ANNUAL}/2027/book-supplements"
    current = await _book(db_client, 2027)
    inherited = _cells(current, "opening")["trade_creditors"]
    assert (inherited["amount"], inherited["supplement_origin"]) == ("30.00", "inherited")
    remove = {"row_id": "trade_creditors", "position": "opening", "decision": None}
    blocked = _read(await db_client.post(
        f"{current_url}/preview", json=_command(current, [remove]),
    ), 400)
    assert blocked["detail"]["issues"][0]["code"] == "no_change"

    local = _edit("trade_creditors", "opening", "40", "Reviewed book for 2027")
    current = _read(await db_client.put(current_url, json=_command(current, [local])))
    assert _cells(current, "opening")["trade_creditors"]["supplement_origin"] == "local"
    first = _read(await db_client.get(f"{current_url}/1"))
    change = first["changes"][0]
    assert change["previous_decision"]["amount"] == change["previous_amount"] == "30.00"
    assert change["previous_supplement_revision"] == {
        "book_year": prior["book_year"], "version": 1, "position": "closing",
    }

    closing["decision"]["amount"] = "45"
    prior = _read(await db_client.put(_SUPPLEMENTS, json=_command(prior, [closing])))
    assert _read(await db_client.get(f"{current_url}/1")) == first
    current = await _book(db_client, 2027)
    command = _command(current, [remove])
    proposed = _read(await db_client.post(f"{current_url}/preview", json=command))
    assert _cells(proposed, "opening")["trade_creditors"]["amount"] == "45.00"
    saved = _read(await db_client.put(current_url, json=command))
    assert _cells(saved, "opening")["trade_creditors"]["amount"] == "45.00"
    assert _cells(saved, "opening")["trade_creditors"]["supplement_origin"] == "inherited"
    revision = await db_client.get(f"{current_url}/2")
    second = _read(revision)["changes"][0]
    assert second["previous_amount"] == "40.00"
    assert second["previous_supplement_revision"]["position"] == "opening"
    assert second["decision"] is None
    assert second["effective_amount"] == "45.00"
    assert second["effective_supplement_revision"] == {
        "book_year": prior["book_year"], "version": 2, "position": "closing",
    }
    closing["decision"]["amount"] = "50"
    _read(await db_client.put(_SUPPLEMENTS, json=_command(prior, [closing])))
    assert _cells(await _book(db_client, 2027), "opening")["trade_creditors"]["amount"] == "50.00"
    assert (await db_client.get(f"{current_url}/2")).content == revision.content


async def test_empty_book_identity_follows_settings_until_monetary_basis(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    company_url = "/api/v1/company"
    company = {"name": "Synthetic enterprise", "base_currency": "USD", "country_code": "NL"}
    future = (await _register_source(db_client, {"label": "Future account", "iban": BRAVO}))["id"]
    _read(await db_client.post(_confirm_path(future), json={
        "expected_version": 0, "opening_date": "2027-04-18", "account_opened_on": "2027-04-18",
        "balance": "0.00",
    }))
    before_cutoff = await _book(db_client)
    assert before_cutoff["currency"] == "EUR"
    assert _cells(before_cutoff, "closing")["bank"]["status"] == "confirmed_zero"
    _read(await db_client.put(company_url, json=company))
    empty = await _book(db_client)
    assert empty["book_year"] == before_cutoff["book_year"] and empty["currency"] == "USD"
    _read(await db_client.put(company_url, json={**company, "base_currency": "EUR"}))
    account = await _source(db_client, ALPHA, 100)
    factual = await _book(db_client)
    assert factual["book_year"] == empty["book_year"]
    assert factual["currency"] == "EUR"
    assert _cells(factual, "opening")["bank"]["amount"] == "100.00"

    _read(await db_client.post(_confirm_path(account), json={
        "expected_version": 1,
        "opening_date": "2027-03-01",
        "balance": "100",
        "reason": "Correct misplaced baseline",
    }))
    _read(await db_client.put(company_url, json=company))
    historic = await _book(db_client)
    assert historic["book_year"] == empty["book_year"]
    assert historic["currency"] == "EUR"
    assert _cells(historic, "opening")["bank"]["amount"] is None
