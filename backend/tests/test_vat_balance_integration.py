"""Read-only annual VAT reconciliation on the actual owner routes and runtime role."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_owner_integration import PROFIT_LOSS, _classify, _post_statement
from test_bank_owner_integration import statement_storage as statement_storage
from test_bank_posting_integration import ALPHA, Movement, Statement, _get, _source
from test_book_balance_integration import (
    _bank_statement,
    _book,
    _cells,
    _command,
    _edit,
    _not_applicable,
    _setup,
)
from test_book_close_integration import _complete_common
from test_book_year_transitions_integration import _close_year
from test_expense_bookkeeping_integration import _create_expense
from test_income_tax_integration import (
    _ALLOCATIONS,
    _freeze_accounting_clock,
    _purchases,
    _supplement,
)
from test_quote_payment_integration import _create_customer

from jai.auth.deps import current_mfa_user
from jai.db import set_rls_company
from jai.main import app
from jai.models.book_year import BookCloseVersionRecord, BookSupplementRevisionRecord, BookYear
from jai.models.company import Company
from jai.schemas.vat_balance import VatBalanceSaveCommand, VatBalanceSavedBasis
from jai.services.reporting import book_close, vat_balance_save

pytestmark = pytest.mark.integration
ANNUAL = "/api/v1/reports/income-tax"
VAT = f"{ANNUAL}/2026/vat-balance"


def evidence(reference: str) -> dict[str, str]:
    return {
        "reference": reference,
        "explanation": "Synthetic working paper and independently checked figures",
    }


def period(year: int, quarter: int) -> dict[str, int]:
    return {"tax_year": year, "quarter": quarter}


def quarter(number: int, amount: str = "0", *, kind: str = "estimate") -> dict:
    return {
        "quarter": number,
        "kind": kind,
        "amount": amount,
        "evidence": evidence(f"Q{number} working paper"),
        "difference_evidence": evidence(f"Q{number} separate discrepancy explanation"),
    }


def command(preview: dict, **fields: object) -> dict:
    return {
        "expected_book_basis": preview["book_basis"],
        "expected_vat_basis": preview["vat_basis"],
        **fields,
    }


def totals(view: dict) -> tuple[Decimal | None, Decimal | None]:
    return tuple(
        Decimal(view[key]) if view[key] is not None else None for key in ("payable", "receivable")
    )


def codes(preview: dict, view: str = "cutoff") -> set[str]:
    return {item["code"] for item in preview["issues"] if view in item["views"]}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    _freeze_accounting_clock(monkeypatch)
    ticks = [datetime(2027, 2, 2, tzinfo=UTC)]
    monkeypatch.setattr(book_close, "current_close_time", lambda: ticks[0])
    return ticks


async def _preview(client: AsyncClient, path: str, cmd: dict) -> dict:
    response = await client.post(f"{path}/preview", json=cmd)
    assert response.status_code == 200, response.text
    return response.json()


async def _opening(
    client: AsyncClient, year: int, payable: str | None, receivable: str | None
) -> None:
    sheet = await _book(client, year)
    edits = [
        _not_applicable(cell, "opening")
        if amount is None
        else _edit(cell, "opening", amount, f"{cell} historical worksheet")
        for cell, amount in (("vat_payable", payable), ("vat_receivable", receivable))
    ]
    reply = await client.put(f"{ANNUAL}/{year}/book-supplements", json=_command(sheet, edits))
    assert reply.is_success, reply.text


async def _bank(
    client: AsyncClient,
    date_range: tuple[str, str],
    day: str,
    amount: int,
    before: int,
    tax_period: dict[str, int],
) -> str:
    await _post_statement(
        client,
        Statement(
            f"Synthetic VAT {day}",
            ALPHA,
            date_range,
            before,
            (Movement(day, day, day, day, amount, before, "Synthetic VAT settlement"),),
        ),
    )
    entries = await _get(client, f"/api/v1/bank/review?year={day[:4]}")
    entry = next(item for item in entries["items"] if item["booking_date"] == day)
    decision = await _classify(
        client,
        entry["id"],
        "VAT_PAYMENT" if amount < 0 else "VAT_REFUND",
        vat=tax_period,
    )
    assert decision.is_success, decision.text
    return entry["id"]


async def test_empty_unknown_and_preview_has_no_accounting_writes(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    assert (await db_client.get(VAT)).status_code == 401
    company = UUID((await _setup(db_client))["company_id"])
    initial = await _get(db_client, VAT)
    assert len(initial["quarters"]) == 4
    assert initial["settlements"] == []
    assert totals(initial["cutoff"]) == (None, None)
    assert {"unknown_opening", "unknown_quarter"} <= codes(initial)
    assert (await db_client.post(f"{VAT}/preview", json={})).status_code == 422
    invalid = await db_client.post(f"{VAT}/preview", json=command(
        initial, quarters=[quarter(4, "synthetic-sensitive-input")],
        synthetic_sensitive_key="synthetic-sensitive-input",
    ))
    assert invalid.status_code == 422
    assert ["body", "quarters", 0, "estimate", "amount"] in [
        error["loc"] for error in invalid.json()["detail"]
    ]
    assert "synthetic-sensitive-input" not in invalid.text
    assert "synthetic_sensitive_key" not in invalid.text
    stale = await db_client.post(
        f"{VAT}/preview", json=command(initial) | {"expected_book_basis": "old"}
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["rows"] == ["vat_payable", "vat_receivable"]
    manual = {
        "payable": "126",
        "receivable": "80",
        "evidence": evidence("2026 balance"),
        "current_payable": "26",
        "current_receivable": "0",
        "current_evidence": evidence("February balance"),
    }
    preview = await _preview(db_client, VAT, command(initial, manual_balance=manual))
    assert totals(preview["cutoff"]) == (126, 80)
    assert totals(preview["current"]) == (26, 0)
    assert {"unknown_opening", "manual_review"} <= codes(preview)
    assert not preview["replacement_confirmed"]
    assert preview["cells"][0]["detail_reference"] != preview["cells"][1]["detail_reference"]
    assert await _get(db_client, VAT) == initial
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        for model in (BookYear, BookSupplementRevisionRecord, BookCloseVersionRecord):
            assert not (await session.scalars(select(model))).all()


@pytest.mark.parametrize("sign", [1, -1])
async def test_split_settlement_before_and_after_cutoff_and_carryforward(
    db_client: AsyncClient,
    statement_storage,
    clock: list[datetime],
    sign: int,
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 1000, date="2026-01-01")
    await _opening(db_client, 2026, None, "0")
    dec = await _bank(
        db_client,
        ("2026-01-01", "2026-12-31"),
        "2026-12-31",
        -100 * sign,
        1000,
        period(2026, 4),
    )
    clock[0] = datetime(2026, 12, 31, 22, 59, tzinfo=UTC)
    source = await _get(db_client, VAT)
    assert source["current"]["through"] == "2026-12-31"
    assert source["cells"][0]["opening"]["status"] == "not_applicable"
    cmd = command(
        source,
        quarters=[quarter(1), quarter(2), quarter(3), quarter(4, str(130 * sign))],
        adjustments=[
            {
                "period": period(2026, 4),
                "effective_on": "2026-12-31",
                "amount": str(-4 * sign),
                "evidence": evidence("December adjustment notice"),
            }
        ],
    )
    first = await _preview(db_client, VAT, cmd)
    assert totals(first["cutoff"]) == ((26, 0) if sign > 0 else (0, 26))
    assert totals(first["current"]) == totals(first["cutoff"])
    assert first["cutoff"]["items"][-1]["applied_bank_ids"] == [dec]
    clock[0] = datetime(2026, 12, 31, 23, 1, tzinfo=UTC)
    after_midnight = await _preview(db_client, VAT, cmd)
    assert after_midnight["current"]["through"] == "2027-01-01"
    assert after_midnight["vat_basis"] == first["vat_basis"]
    assert after_midnight["cutoff"] == first["cutoff"]
    clock[0] = datetime(2027, 2, 2, tzinfo=UTC)
    jan = await _bank(
        db_client,
        ("2027-01-01", "2027-01-31"),
        "2027-01-05",
        -26 * sign,
        1000 - 100 * sign,
        period(2026, 4),
    )
    after = await _preview(db_client, VAT, cmd)
    assert after["vat_basis"] == first["vat_basis"]
    assert after["cutoff"] == first["cutoff"] and after["quarters"] == first["quarters"]
    assert after["current"]["basis"] != first["current"]["basis"]
    assert totals(after["current"]) == (0, 0)
    assert after["current"]["items"][-1]["applied_bank_ids"] == [dec, jan]

    path = f"{ANNUAL}/2027/vat-balance"
    await _opening(db_client, 2027, "26" if sign > 0 else "0", "26" if sign < 0 else "0")
    following = await _get(db_client, path)
    carry = {
        "period": period(2026, 4),
        "amount": str(26 * sign),
        "evidence": evidence("Prior working papers, signed residual"),
        "consumed_bank_ids": [dec],
        "consumed_adjustment_references": ["December adjustment notice"],
    }
    carry_cmd = command(
        following,
        quarters=[quarter(1), quarter(2), quarter(3), quarter(4)],
        opening_items=[carry],
        adjustments=cmd["adjustments"],
    )
    replay = await _preview(db_client, path, carry_cmd)
    assert totals(replay["cutoff"]) == totals(replay["current"]) == (0, 0)
    carried = replay["cutoff"]["items"][0]
    assert carried["opening_item"]["consumed_bank_ids"] == [dec]
    assert carried["applied_bank_ids"] == [jan]
    assert carried["applied_adjustment_references"] == []
    assert carried["previous_cutoff"] == "2026-12-31"
    for ids in ([], [dec, dec], [jan], [str(uuid4())]):
        mismatch = await _preview(
            db_client,
            path,
            carry_cmd
            | {
                "opening_items": [carry | {"consumed_bank_ids": ids}],
            },
        )
        assert "consumed_mismatch" in codes(mismatch)
        assert totals(mismatch["cutoff"]) == (None, None)
    missing_adjustment = await _preview(
        db_client,
        path,
        carry_cmd
        | {
            "opening_items": [carry | {"consumed_adjustment_references": []}],
        },
    )
    assert "consumed_mismatch" in codes(missing_adjustment)
    duplicate = await _preview(db_client, path, carry_cmd | {"opening_items": [carry, carry]})
    assert "duplicate_opening" in codes(duplicate)
    missing = await _preview(db_client, path, carry_cmd | {"opening_items": [], "adjustments": []})
    assert {"opening_mismatch", "unmatched_period"} <= codes(missing)


@pytest.mark.parametrize(("payable", "receivable"), [(126, 0), (0, 126), (0, 0)])
async def test_current_waits_for_previous_cutoff(
    db_client: AsyncClient, clock: list[datetime], payable: int, receivable: int,
) -> None:
    await _setup(db_client)
    path = f"{ANNUAL}/2028/vat-balance"
    initial = await _get(db_client, path)
    assert "before_opening_cutoff" in codes(initial, "current")
    assert totals(initial["current"]) == (None, None)

    await _opening(db_client, 2028, str(payable), str(receivable))
    carry = [{
        "period": period(2027, 4), "amount": str(payable - receivable),
        "evidence": evidence("Prior working papers, signed residual"),
    }] if payable or receivable else []
    fields = {"quarters": [quarter(1), quarter(2), quarter(3), quarter(4)], "opening_items": carry}
    source = await _get(db_client, path)
    future = await _preview(db_client, path, command(source, **fields))
    assert future["current"]["through"] == "2027-02-02"
    assert future["current"]["kind"] == "incomplete"
    assert totals(future["current"]) == (None, None)
    assert future["current"]["items"] == []
    assert "before_opening_cutoff" in codes(future, "current")
    assert "before_opening_cutoff" not in codes(future)
    assert future["cutoff"]["kind"] == "reconciled"
    assert totals(future["cutoff"]) == (payable, receivable)

    manual = await _preview(db_client, path, command(source, **fields, manual_balance={
        "payable": str(payable), "receivable": str(receivable), "evidence": evidence("Year end"),
        "current_payable": "23", "current_receivable": "17",
        "current_evidence": evidence("February payable and receivable"),
    }))
    assert manual["current"]["kind"] == "manual"
    assert totals(manual["current"]) == (23, 17)
    assert manual["current"]["items"] == []

    clock[0] = datetime(2027, 12, 30, 23, tzinfo=UTC)
    source = await _get(db_client, path)
    boundary = await _preview(db_client, path, command(source, **fields))
    assert boundary["current"]["through"] == "2027-12-31"
    assert boundary["current"]["kind"] == "reconciled"
    assert totals(boundary["current"]) == (payable, receivable)
    assert "before_opening_cutoff" not in codes(boundary, "current")
    assert [item["previous_cutoff"] for item in boundary["current"]["items"]] == (
        ["2027-12-31"] if carry else []
    )


async def test_adjustment_validation_follows_effective_date_per_view(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    await _opening(db_client, 2026, "0", "0")
    initial = await _get(db_client, VAT)
    december = {
        "period": period(2026, 4), "effective_on": "2026-12-31", "amount": "-10",
        "evidence": evidence("December adjustment"),
    }
    january = december | {"effective_on": "2027-01-01"}
    cmd = command(
        initial, quarters=[quarter(1), quarter(2), quarter(3), quarter(4, "126")],
        adjustments=[december],
    )
    baseline = await _preview(db_client, VAT, cmd)
    assert totals(baseline["cutoff"]) == totals(baseline["current"]) == (116, 0)
    for pair in ([december, january], [january, december]):
        duplicate = await _preview(db_client, VAT, cmd | {"adjustments": pair})
        assert duplicate["cutoff"] == baseline["cutoff"]
        assert duplicate["vat_basis"] == baseline["vat_basis"]
        assert duplicate["adjustments"] == baseline["adjustments"]
        assert totals(duplicate["current"]) == (None, None)
        assert "duplicate_adjustment" not in codes(duplicate)
        assert "duplicate_adjustment" in codes(duplicate, "current")

    invalid = january | {"amount": "0", "evidence": evidence("Invalid synthetic adjustment")}
    current_invalid = await _preview(db_client, VAT, cmd | {"adjustments": [invalid, december]})
    assert current_invalid["cutoff"] == baseline["cutoff"]
    assert "invalid_adjustment" not in codes(current_invalid)
    assert "invalid_adjustment" in codes(current_invalid, "current")
    assert totals(current_invalid["current"]) == (None, None)
    future = invalid | {"effective_on": "2027-02-03"}
    future_preview = await _preview(db_client, VAT, cmd | {"adjustments": [future, december]})
    assert future_preview == baseline


async def test_joint_cells_offset_difference_estimate_and_manual_evidence(
    db_client: AsyncClient,
    clock: list[datetime],
) -> None:
    await _setup(db_client)
    await _opening(db_client, 2026, "0", "0")
    sheet = await _book(db_client)
    updated = await db_client.put(
        f"{ANNUAL}/2026/book-supplements",
        json=_command(
            sheet,
            [
                _edit("vat_payable", "closing", "126.40", "Expected original payable"),
                _edit("vat_receivable", "closing", "80", "Expected original receivable"),
                _edit("cash", "closing", "10", "Independent petty cash balance"),
            ],
        ),
    )
    assert updated.is_success, updated.text
    initial = await _get(db_client, VAT)
    quarter_inputs = [
        quarter(1),
        {"kind": "not_applicable", "quarter": 2, "evidence": evidence("No obligation")},
        quarter(3, "-80", kind="filed"),
        quarter(4, "126.40") | {"filed_amount": "126", "filed_on": "2027-01-29"},
    ]
    cmd = command(initial, quarters=quarter_inputs)
    separate = await _preview(db_client, VAT, cmd)
    assert totals(separate["cutoff"]) == (Decimal("126.40"), 80)
    assert separate["quarters"][1]["decision"]["kind"] == "not_applicable"
    assert Decimal(separate["quarters"][3]["filing_difference"]) == Decimal("-0.40")
    assert [cell["periods"] for cell in separate["cells"]] == [[period(2026, 4)], [period(2026, 3)]]
    assert not separate["replacement_required"]
    missing_evidence = {
        key: value for key, value in quarter_inputs[-1].items() if key != "difference_evidence"
    }
    blocked = await _preview(
        db_client, VAT, cmd | {"quarters": quarter_inputs[:-1] + [missing_evidence]}
    )
    assert "filing_difference" in codes(blocked) and totals(blocked["cutoff"]) == (None, None)
    offset = {
        "period": period(2026, 4),
        "offset_period": period(2026, 3),
        "effective_on": "2026-12-31",
        "amount": "-30",
        "evidence": evidence("Synthetic offset notice"),
    }
    adjusted = await _preview(
        db_client, VAT, cmd | {"adjustments": [offset], "confirm_replacement": True}
    )
    assert totals(adjusted["cutoff"]) == (Decimal("96.40"), 50)
    assert adjusted["replacement_required"] and adjusted["replacement_confirmed"]
    assert [Decimal(cell["difference"]) for cell in adjusted["cells"]] == [-30, -30]
    overpayment = await _preview(
        db_client, VAT, cmd | {"adjustments": [offset | {"amount": "-81"}]}
    )
    assert "overpayment" in codes(overpayment)
    assert totals(overpayment["cutoff"]) == (None, None)
    for item in overpayment["cutoff"]["items"][-2:]:
        assert item["residual"] is None and not item["applied_adjustment_references"]
    wrong_direction = await _preview(
        db_client, VAT, cmd | {"adjustments": [offset | {"amount": "30"}]}
    )
    assert "direction_conflict" in codes(wrong_direction)
    duplicate = await _preview(db_client, VAT, cmd | {"adjustments": [offset, offset]})
    assert "duplicate_adjustment" in codes(duplicate)
    manual = await _preview(
        db_client,
        VAT,
        cmd
        | {
            "manual_balance": {
                "payable": "96.40",
                "receivable": "50",
                "evidence": evidence("Independent petty cash balance"),
            }
        },
    )
    assert "duplicate_evidence" in codes(manual) and totals(manual["cutoff"]) == (None, None)


async def test_legacy_close_keeps_frozen_rows_and_company_private(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    statement_storage,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    company = UUID(common["company_id"])
    foreign_entry = common["entries"]["118.00"]
    classified = await _classify(
        db_client,
        foreign_entry,
        "VAT_REFUND",
        expected_version=1,
        vat=period(2026, 1),
    )
    assert classified.is_success, classified.text
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    open_preview = await _get(db_client, VAT)
    before_pl = await _get(db_client, PROFIT_LOSS)
    async with runtime_session_maker() as session:
        close = await book_close.capture_book_close(session, company, 2026, actor, now=clock[0])
        await session.commit()
    assert close.version == 1
    frozen = await _get(db_client, VAT)
    assert frozen["active_close_version"] == 1
    assert "legacy_close" in codes(frozen)
    assert frozen["cutoff"]["kind"] == "frozen"
    assert frozen["cutoff"]["items"] == []
    evidence_only = await _classify(
        db_client, foreign_entry, "VAT_REFUND", expected_version=2,
        vat=period(2026, 1) | {"reference": "Later evidence-only note"},
    )
    assert evidence_only.is_success, evidence_only.text
    updated = await _get(db_client, VAT)
    assert updated["vat_basis"] == frozen["vat_basis"]
    assert updated["cutoff"] == frozen["cutoff"]
    assert updated["settlements"][0]["reference"] == "Later evidence-only note"
    legacy = await _preview(
        db_client, VAT, command(frozen, quarters=[quarter(q) for q in range(1, 5)])
    )
    assert legacy["cutoff"] == frozen["cutoff"]
    assert (await db_client.post(f"{VAT}/preview", json=command(open_preview))).status_code == 409
    assert await _get(db_client, PROFIT_LOSS) == before_pl
    assert foreign_entry in {item["entry_id"] for item in frozen["settlements"]}
    async with admin_session_maker() as session:
        other_company = Company(
            name="Synthetic second tenant", country_code="NL", base_currency="EUR"
        )
        session.add(other_company)
        await session.flush()
        other_id = other_company.id
        await session.commit()
    user = SimpleNamespace(role="owner", company_id=other_id, id=uuid4())
    monkeypatch.setitem(app.dependency_overrides, current_mfa_user, lambda: user)
    other = await _get(db_client, VAT)
    assert other["active_close_version"] is None
    assert other["settlements"] == []
    assert other["cells"][0]["opening"]["status"] == "unknown"
    assert other["cells"][0]["detail_reference"] != frozen["cells"][0]["detail_reference"]

    user.role = "staff"
    assert (await db_client.get(VAT)).status_code == 403
    assert (await db_client.post(f"{VAT}/preview", json=command(other))).status_code == 403


async def test_real_m10_rounding_and_incomplete_private_use(
    db_client: AsyncClient,
    clock: list[datetime],
    statement_storage,
) -> None:
    seeds = await _setup(db_client)
    await _opening(db_client, 2026, "0", "0")
    high = next(rate["id"] for rate in seeds["rates"].values() if Decimal(rate["percent"]) == 21)
    customer = await _create_customer(db_client)
    draft = await db_client.post(
        "/api/v1/invoices",
        json={
            "customer_id": customer,
            "invoice_date": "2026-10-10",
            "tax_mode": "LINE",
            "amounts_include_vat": False,
            "lines": [
                {
                    "name": "Synthetic October service",
                    "quantity": "1",
                    "unit_price": "601.90",
                    "vat_rate_id": high,
                }
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    issued = await db_client.post(
        f"/api/v1/invoices/{draft.json()['id']}/status",
        json={"status": "SENT"},
    )
    assert issued.is_success, issued.text
    await _source(db_client, ALPHA, 1000, date="2026-01-01")
    await _post_statement(
        db_client,
        Statement(
            "Synthetic VAT annual coverage",
            ALPHA,
            ("2026-01-01", "2026-12-31"),
            1000,
        ),
    )
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "opening", "1000", "Initial capital record"),
        _edit("capital", "closing", "1601.90", "Closing capital record"),
        _edit("vat_payable", "closing", "126.40", "Calculated liability before return rounding"),
    ]
    edited = {(edit["row_id"], edit["position"]) for edit in edits}
    for position in ("opening", "closing"):
        edits.extend(
            _not_applicable(row, position)
            for row, amount in _cells(sheet, position).items()
            if amount["status"] == "unknown" and (row, position) not in edited
        )
    saved = await db_client.put(f"{ANNUAL}/2026/book-supplements", json=_command(sheet, edits))
    assert saved.is_success, saved.text
    source = await _get(db_client, VAT)
    assert Decimal(source["quarters"][3]["calculated"]) == Decimal("126.40")
    filed = {**quarter(4, "126", kind="filed"), "filed_on": "2027-01-23", "filed_amount": "126"}
    filed.pop("difference_evidence")
    quarters = [quarter(1), quarter(2), quarter(3), filed]
    inputs = command(source, quarters=quarters, confirm_replacement=True)
    missing = await _preview(db_client, VAT, inputs)
    assert not missing["can_save"] and "calculation_difference" in codes(missing)
    assert (await db_client.put(VAT, json=_save_command(inputs, missing))).status_code == 409
    assert await _get(db_client, VAT) == source

    filed["difference_evidence"] = evidence("Reviewed rounding difference on the filed return")
    result = await _preview(db_client, VAT, inputs)
    assert Decimal(result["quarters"][3]["calculation_difference"]) == Decimal("-0.40")
    assert result["quarters"][3]["decision"]["kind"] == "filed"
    assert totals(result["cutoff"]) == (126, 0)
    assert Decimal(result["book_difference"]) == 0
    assert Decimal(result["proposed_book_difference"]) == Decimal("0.40")
    assert result["replacement_required"]
    assert Decimal((await _book(db_client))["closing_totals"]["difference"]) == 0

    recorded = await db_client.put(VAT, json=_save_command(inputs, result))
    assert recorded.is_success, recorded.text
    sheet = await _book(db_client)
    assert Decimal(sheet["closing_totals"]["difference"]) == Decimal("0.40")
    assert Decimal(sheet["equity_check"]["book_profit"]) == Decimal("601.90")
    years = "/api/v1/book-years/2026"
    readiness = await _get(db_client, f"{years}/preview")
    assert not readiness["ready"]
    rejected = await db_client.post(f"{years}/close", json={
        "command_id": str(uuid4()), "expected_version": 0,
        "expected_basis": readiness["basis_version"],
    })
    assert rejected.status_code == 409, rejected.text

    worksheet = await _get(db_client, f"{ANNUAL}/2026")
    adjustment = {
        "expected_version": worksheet["allocation_version"],
        "expected_basis": worksheet["basis_version"],
        "reason": "Owner-approved accounting adjustment for synthetic VAT rounding",
        "edits": [],
        "supplement_edits": [_supplement("other_operating_income", "0.40", "SYN-ROUNDING-01")],
    }
    proposed = await db_client.post(f"{_ALLOCATIONS}/preview", json=adjustment)
    assert proposed.is_success, proposed.text
    assert Decimal(proposed.json()["profit_loss"]["period_result"]) == Decimal("602.30")
    assert await _get(db_client, f"{ANNUAL}/2026") == worksheet
    approved = await db_client.put(_ALLOCATIONS, json=adjustment)
    assert approved.is_success, approved.text

    sheet = await _book(db_client)
    capital = _edit("capital", "closing", "1602.30", "Approved capital after rounding adjustment")
    corrected = await db_client.put(
        f"{ANNUAL}/2026/book-supplements", json=_command(sheet, [capital]),
    )
    assert corrected.is_success, corrected.text
    balanced = await _book(db_client)
    assert all(
        Decimal(balanced[group]["difference"]) == 0
        for group in ("opening_totals", "closing_totals", "equity_check")
    )
    assert Decimal((await _get(db_client, VAT))["quarters"][3]["calculated"]) == Decimal("126.40")

    fields = await _purchases(db_client, high)
    fields["vat_amount"] = "21.00"
    await _create_expense(
        db_client, **fields, business_percentage="50.000", expense_date="2026-05-04"
    )
    changed = await _get(db_client, VAT)
    assert (await db_client.post(f"{VAT}/preview", json=command(source))).status_code == 409
    assert Decimal(changed["quarters"][3]["private_use"]) == Decimal("10.50")
    assert not changed["quarters"][3]["private_use_complete"]
    assert Decimal(changed["quarters"][1]["private_use"]) == 0
    assert "incomplete_1d" in codes(changed)
    q4 = {"quarter": 4, "kind": "estimate", "amount": "136.90", "evidence": evidence("Estimate")}
    decisions = [quarter(1), quarter(2, "-10.50"), quarter(3), q4]
    incomplete = await _preview(db_client, VAT, command(changed, quarters=decisions))
    assert totals(incomplete["cutoff"]) == (None, None)
    decisions[-1] = q4 | {"difference_evidence": evidence("Verified private-use schedule")}
    supported = await _preview(db_client, VAT, command(changed, quarters=decisions))
    assert totals(supported["cutoff"]) == (Decimal("136.90"), Decimal("10.50"))


def _save_command(inputs: dict, preview: dict) -> dict:
    return inputs | {
        "command_id": str(uuid4()), "expected_cutoff_basis": preview["cutoff"]["basis"],
    }


async def test_two_cell_save_replacement_evidence_retry_and_stale_manual_edit(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    initial = await _get(db_client, VAT)
    await _opening(db_client, 2026, "0", "0")
    selected = {
        "payable": "126", "receivable": "80", "evidence": evidence("Two quarter working paper"),
    }
    inputs = command(await _get(db_client, VAT), manual_balance=selected)
    preview = await _preview(db_client, VAT, inputs)
    accepted = _save_command(inputs, preview)
    assert (await db_client.put(VAT, json=_save_command(
        command(initial, manual_balance=selected), preview,
    ))).status_code == 409
    response = await db_client.put(VAT, json=accepted)
    assert response.status_code == 200, response.text
    first = response.json()
    version = first["saved_revision"]
    assert totals(first["cutoff"]) == (126, 80)
    assert not first["requires_reconfirmation"]
    first_sheet = await _book(db_client)
    assert first_sheet["supplement_version"] == version["book_revision"]
    repeated = await db_client.put(VAT, json=accepted)
    assert repeated.json()["saved_revision"] == version
    assert (await db_client.put(VAT, json=accepted | {
        "manual_balance": selected | {"payable": "127"},
    })).status_code == 409

    selected["payable"] = "127"
    updated = command(first, manual_balance=selected)
    proposal = await _preview(db_client, VAT, updated)
    assert proposal["replacement_required"]
    update = _save_command(updated, proposal)
    assert (await db_client.put(VAT, json=update)).status_code == 409
    assert (await _book(db_client)) == first_sheet
    accepted_change = await db_client.put(VAT, json=update | {"confirm_replacement": True})
    assert accepted_change.is_success, accepted_change.text
    second = accepted_change.json()
    revision = second["saved_revision"]
    assert totals(second["cutoff"]) == (127, 80) and not second["requires_reconfirmation"]
    assert revision["book_revision"] == version["book_revision"] + 1
    assert (revision["cell_revisions"]["vat_receivable"]
            == version["cell_revisions"]["vat_receivable"])
    assert revision["cell_revisions"]["vat_payable"] != version["cell_revisions"]["vat_payable"]
    assert [cell["detail_reference"] for cell in first["cells"]] == [
        cell["detail_reference"] for cell in second["cells"]
    ]
    selected["evidence"] = evidence("Reviewed replacement memo")
    evidence_only = command(second, manual_balance=selected)
    compare = await _preview(db_client, VAT, evidence_only)
    appended = await db_client.put(VAT, json=_save_command(evidence_only, compare))
    assert appended.is_success, appended.text
    final = appended.json()
    assert final["saved_revision"]["version"] == revision["version"] + 1
    assert final["saved_revision"]["cell_revisions"] == revision["cell_revisions"]
    assert final["saved_revision"]["book_revision"] == revision["book_revision"]
    change = await db_client.put(f"{ANNUAL}/2026/book-supplements", json=_command(
        await _book(db_client), [_edit("vat_payable", "closing", "128", "Owner manual correction")],
    ))
    assert change.is_success, change.text
    assert (await _get(db_client, VAT))["requires_reconfirmation"]
    assert (await db_client.put(VAT, json=_save_command(evidence_only, compare))).status_code == 409


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize(
    ("paid_at_cutoff", "later_filing"),
    [(100, False), (100, True), (126, True)],
    ids=["settle-exact-carry", "adjust-partial-carry", "adjust-settled-period"],
)
async def test_frozen_carry_preserves_original_period_and_does_not_consume_twice(
    db_client: AsyncClient,
    clock: list[datetime],
    statement_storage,
    sign: int,
    paid_at_cutoff: int,
    later_filing: bool,
) -> None:
    seeds = await _setup(db_client)
    high = next(rate["id"] for rate in seeds["rates"].values() if Decimal(rate["percent"]) == 21)
    if sign > 0:
        draft = await db_client.post("/api/v1/invoices", json={
            "customer_id": await _create_customer(db_client),
            "invoice_date": "2026-10-10",
            "tax_mode": "LINE",
            "amounts_include_vat": False,
            "lines": [{
                "name": "Synthetic service", "quantity": "1", "unit_price": "600",
                "vat_rate_id": high,
            }],
        })
        assert draft.status_code == 201, draft.text
        issued = await db_client.post(
            f"/api/v1/invoices/{draft.json()['id']}/status", json={"status": "SENT"},
        )
        assert issued.is_success, issued.text
    else:
        purchase = await _purchases(db_client, high)
        purchase["vat_amount"] = "126.00"
        await _create_expense(
            db_client, **purchase, net_amount="600", expense_date="2026-10-10",
            paid_by="PRIVATE", include_in_pl=True,
        )
    await _source(db_client, ALPHA, 1000, date="2026-01-01")
    earlier = await _bank(
        db_client, ("2026-01-01", "2026-12-31"), "2026-12-31",
        -paid_at_cutoff * sign, 1000, period(2026, 4),
    )
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "opening", "1000", "Initial capital"),
        _edit("capital", "closing", "1600" if sign > 0 else "1126", "Closing capital"),
        _edit("vat_payable", "opening", "0", "Opening tax liabilities"),
        _edit("vat_receivable", "opening", "0", "Opening tax assets"),
    ]
    edited = {(entry["row_id"], entry["position"]) for entry in edits}
    for position in ("opening", "closing"):
        edits.extend(
            _not_applicable(row, position)
            for row, amount in _cells(sheet, position).items()
            if amount["status"] == "unknown" and not row.startswith("vat_")
            and (row, position) not in edited
        )
    prepared = await db_client.put(f"{ANNUAL}/2026/book-supplements", json=_command(sheet, edits))
    assert prepared.is_success, prepared.text

    quarters = [
        quarter(1),
        {"quarter": 2, "kind": "not_applicable", "evidence": evidence("Q2 outside scope")},
        quarter(3), quarter(4, str(126 * sign)),
    ]
    inputs = command(await _get(db_client, VAT), quarters=quarters)
    preview = await _preview(db_client, VAT, inputs)
    remaining = 126 - paid_at_cutoff
    expected = (remaining, 0) if sign > 0 else (0, remaining)
    assert totals(preview["cutoff"]) == expected
    save = _save_command(inputs, preview)
    accepted = await db_client.put(VAT, json=save)
    assert accepted.is_success, accepted.text
    closed = await _close_year(db_client, 2026)
    assert closed["version"] == 1
    version_url = "/api/v1/book-years/2026/versions/1"
    frozen_detail = await _get(db_client, version_url)

    frozen = await _get(db_client, VAT)
    assert totals(frozen["cutoff"]) == expected
    assert frozen["cutoff"]["items"][-1]["applied_bank_ids"] == [earlier]
    if not later_filing:
        january = await _bank(
            db_client, ("2027-01-01", "2027-01-31"), "2027-01-05",
            -remaining * sign, 1000 - paid_at_cutoff * sign, period(2026, 4),
        )
        current = await _get(db_client, VAT)
        assert totals(current["current"]) == (0, 0)
        assert current["cutoff"] == frozen["cutoff"]
        replay = await db_client.put(VAT, json=save)
        assert replay.is_success, replay.text
        assert replay.json()["saved_revision"] == accepted.json()["saved_revision"]
        assert await _get(db_client, VAT) == current
        assert await _get(db_client, version_url) == frozen_detail

        successor = f"{ANNUAL}/2027/vat-balance"
        opened = await _get(db_client, successor)
        inputs = command(opened, quarters=[quarter(q) for q in range(1, 5)])
        carried = await _preview(db_client, successor, inputs)
        assert totals(carried["cutoff"]) == totals(carried["current"]) == (0, 0)
        item = next(row for row in carried["cutoff"]["items"] if row["period"] == period(2026, 4))
        assert Decimal(item["opening_item"]["amount"]) == remaining * sign
        assert item["opening_item"]["consumed_bank_ids"] == [earlier]
        assert item["applied_bank_ids"] == [january]
        assert item["source_close_id"] == closed["id"]
        return

    for changed in (
        [quarters[0], quarter(2), *quarters[2:]],
        [quarters[0], quarter(2, kind="filed") | {
            "filed_on": "2027-01-03", "filed_amount": str(sign),
        }, *quarters[2:]],
        [quarters[1] | {"quarter": 1}, *quarters[1:]],
    ):
        changed_inputs = command(frozen, quarters=changed)
        changed_preview = await _preview(db_client, VAT, changed_inputs)
        assert not changed_preview["can_save"] and "closed_difference" in codes(changed_preview)
        denied = await db_client.put(VAT, json=_save_command(changed_inputs, changed_preview))
        assert denied.status_code == 409, denied.text
        assert denied.json()["detail"]["code"] == "vat_balance_closed"
        assert await _get(db_client, VAT) == frozen
    variance = -1 if remaining else 1
    filed = quarters[-1] | {
        "kind": "filed", "filed_on": "2027-01-04", "filed_amount": str((126 + variance) * sign),
    }
    filed_zero = quarters[0] | {
        "kind": "filed", "filed_on": "2027-01-04", "filed_amount": str(2 * sign),
    }
    zero_correction = {
        "period": period(2026, 1), "effective_on": "2027-01-04", "amount": str(-sign),
        "evidence": evidence("Independent January reduction"),
    }
    duplicate = {
        "period": period(2026, 4), "effective_on": "2027-01-04", "amount": str(variance * sign),
        "evidence": evidence(filed["difference_evidence"]["reference"].upper()),
    }
    independent = duplicate | {"evidence": evidence("Independent Q4 reduction")}
    adjustments = [zero_correction, independent] if remaining else [zero_correction]
    inputs = command(frozen, quarters=[filed_zero, *quarters[1:-1], filed], adjustments=[
        duplicate, *adjustments,
    ])
    invalid_date = [filed_zero, *quarters[1:-1], filed | {"filed_on": None}]
    missing = command(frozen, quarters=invalid_date, manual_balance={
        "payable": str(expected[0]), "receivable": str(expected[1]),
        "evidence": evidence("Manual VAT basis"),
    })
    for bad_date in (None, "2026-03-01"):
        missing["quarters"][-1]["filed_on"] = bad_date
        invalid = await _preview(db_client, VAT, missing)
        assert invalid["cutoff"] == frozen["cutoff"] and not invalid["can_save"]
        assert totals(invalid["current"]) == (None, None)
        assert any(
            issue["code"] == "filing_date_required" and issue["period"] == period(2026, 4)
            for issue in invalid["issues"]
        )
        denied = await db_client.put(VAT, json=_save_command(missing, invalid))
        assert denied.status_code == 409, denied.text
        assert await _get(db_client, VAT) == frozen
    conflicting_inputs = inputs | {"adjustments": [duplicate | {"amount": str(2 * sign)}]}
    conflict = await _preview(db_client, VAT, conflicting_inputs)
    assert conflict["cutoff"] == frozen["cutoff"]
    assert "duplicate_adjustment" in codes(conflict, "current") and not conflict["can_save"]
    rejected = await db_client.put(VAT, json=_save_command(conflicting_inputs, conflict))
    assert rejected.status_code == 409, rejected.text
    compare = await _preview(db_client, VAT, inputs)
    assert compare["cutoff"] == frozen["cutoff"]
    remaining_q4 = remaining - 2 if remaining else 1
    due = (remaining_q4 + 1, 0) if sign > 0 else (0, remaining_q4 + 1)
    assert totals(compare["current"]) == due
    response = await db_client.put(VAT, json=_save_command(inputs, compare))
    assert response.is_success, response.text
    subsequent = response.json()
    assert subsequent["adjustments"] == [item | {"offset_period": None} for item in adjustments]
    assert totals((await _get(db_client, VAT))["current"]) == due
    assert subsequent["saved_revision"]["close_version"] == 1
    assert subsequent["saved_revision"]["cell_revisions"] == accepted.json()["saved_revision"][
        "cell_revisions"
    ]

    later = await _bank(
        db_client, ("2027-01-01", "2027-01-31"), "2027-01-05",
        -remaining_q4 * sign, 1000 - paid_at_cutoff * sign, period(2026, 4),
    )
    zero_settlement = await _bank(
        db_client, ("2027-02-01", "2027-02-28"), "2027-02-01",
        -sign, 1000 - (paid_at_cutoff + remaining_q4) * sign, period(2026, 1),
    )
    original = await _get(db_client, VAT)
    assert original["cutoff"] == frozen["cutoff"] and totals(original["current"]) == (0, 0)
    history = await _get(db_client, version_url)
    assert history["vat_basis"] == frozen_detail["vat_basis"]
    assert history["vat_basis"]["cutoff"]["kind"] == "reconciled"
    later_evidence = history["subsequent_vat_basis_revisions"][0]
    assert later_evidence["filing_adjustments"][0]["effective_on"] == "2027-01-04"
    successor = f"{ANNUAL}/2027/vat-balance"
    next_year = await _get(db_client, successor)
    openings = {item["period"]["quarter"]: item for item in next_year["opening_items"]}
    assert set(openings) == {1, 3, 4}
    assert Decimal(openings[1]["amount"]) == 0
    assert openings[4]["consumed_bank_ids"] == [earlier]
    assert Decimal(openings[4]["amount"]) == remaining * sign
    inputs = command(next_year, quarters=[quarter(q) for q in range(1, 5)])
    result = await _preview(db_client, successor, inputs)
    assert totals(result["cutoff"]) == totals(result["current"]) == (0, 0)
    assert result["can_save"] and "unmatched_period" not in codes(result)
    if remaining:
        # A draft created before zero carries were displayed may only list the nonzero opening.
        prior_draft = await _preview(
            db_client, successor, inputs | {"opening_items": [openings[4]]},
        )
        assert prior_draft["cutoff"] == result["cutoff"]
    carried = {item["period"]["quarter"]: item for item in result["cutoff"]["items"]
               if item["period"]["tax_year"] == 2026}
    carry = carried[4]
    assert carry["previous_cutoff"] == "2026-12-31" and carry["source_close_id"] == closed["id"]
    assert carry["applied_bank_ids"] == [later]
    assert carry["applied_adjustment_references"] == [
        filed["difference_evidence"]["reference"],
        *([independent["evidence"]["reference"]] if remaining else []),
    ]
    assert carried[1]["applied_bank_ids"] == [zero_settlement]
    assert carried[1]["applied_adjustment_references"] == [
        filed_zero["difference_evidence"]["reference"], zero_correction["evidence"]["reference"],
    ]
    assert result["inherited_adjustments"] == subsequent["adjustments"]

    false_period = openings[4] | {"period": period(2026, 2)}
    invalid = await _preview(db_client, successor, inputs | {"opening_items": [false_period]})
    assert "invalid_carry" in codes(invalid) and not invalid["can_save"]

@pytest.mark.parametrize("sign, cell", [(1, "vat_payable"), (-1, "vat_receivable")])
async def test_out_of_range_aggregates_and_filing_variance_are_rejected_without_writes(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], sign: int, cell: str,
) -> None:
    company = UUID((await _setup(db_client))["company_id"])
    await _opening(db_client, 2026, "0", "0")
    initial = await _get(db_client, VAT)
    sheet = await _book(db_client)
    maximum = Decimal("999999999999999.99")
    cent = Decimal("0.01") * sign
    boundary = [quarter(1), quarter(2), quarter(3), quarter(4, str(maximum * sign))]
    inputs = command(initial, quarters=[quarter(1, str(cent)), *boundary[1:]])
    over = await _preview(db_client, VAT, inputs)
    assert not over["can_save"]
    assert Decimal(over["cutoff"]["payable" if sign > 0 else "receivable"]) == maximum + abs(cent)
    assert [
        issue["cell"] for issue in over["issues"] if issue["code"] == "amount_out_of_range"
    ] == [cell]
    rejection = await db_client.put(VAT, json=_save_command(inputs, over))
    assert rejection.status_code == 409, rejection.text
    assert rejection.json()["detail"]["code"] == "vat_balance_invalid"
    assert rejection.json()["detail"]["rows"] == [cell]

    filed = boundary[-1] | {"filed_amount": str(-cent), "filed_on": "2027-01-04"}
    inputs = command(initial, quarters=[*boundary[:-1], filed])
    over = await _preview(db_client, VAT, inputs)
    assert not over["can_save"]
    assert "amount_out_of_range" not in codes(over)
    assert "amount_out_of_range" in codes(over, "current")
    issue = next(issue for issue in over["issues"] if issue["code"] == "amount_out_of_range")
    assert issue["period"] == period(2026, 4)
    assert over["filing_adjustments"] == []
    rejection = await db_client.put(VAT, json=_save_command(inputs, over))
    assert rejection.status_code == 409, rejection.text
    assert rejection.json()["detail"]["code"] == "vat_balance_invalid"
    assert await _book(db_client) == sheet
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        assert await session.scalar(text("SELECT count(*) FROM annual_vat_basis")) == 0
        assert await session.scalar(text("SELECT count(*) FROM annual_vat_command")) == 0

    inputs = command(initial, quarters=boundary)
    at_limit = await _preview(db_client, VAT, inputs)
    assert at_limit["can_save"]
    accepted = await db_client.put(VAT, json=_save_command(inputs, at_limit))
    assert accepted.is_success, accepted.text
    assert totals(accepted.json()["cutoff"]) == ((maximum, 0) if sign > 0 else (0, maximum))


async def test_storage_failure_rolls_back_both_cells_basis_and_receipt(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    initial = await _get(db_client, VAT)
    body = command(initial, manual_balance={
        "payable": "126", "receivable": "80", "evidence": evidence("Atomic manual basis"),
    })
    prospective = await _preview(db_client, VAT, body)
    write = VatBalanceSaveCommand.model_validate(_save_command(body, prospective))
    persist = vat_balance_save._store

    async def fail_after_inserts(*args) -> None:
        await persist(*args)
        raise RuntimeError("Simulated storage error after evidence insertion")

    monkeypatch.setattr(vat_balance_save, "_store", fail_after_inserts)
    async with runtime_session_maker() as session:
        with pytest.raises(RuntimeError, match="Simulated storage error"):
            await vat_balance_save.save(session, company, actor, 2026, write, now=clock[0])
        await set_rls_company(session, company)
        for table in ("annual_vat_basis", "annual_vat_command", "book_supplement_decision"):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
    assert await _get(db_client, VAT) == initial
    monkeypatch.setattr(vat_balance_save, "_store", persist)
    retry = await db_client.put(VAT, json=write.model_dump(mode="json"))
    assert retry.is_success, retry.text
    assert totals(retry.json()["cutoff"]) == (126, 80)


@pytest.mark.parametrize(
    "duplicate_code", ["duplicate_opening", "duplicate_quarter", "duplicate_adjustment"],
)
async def test_manual_balance_rejects_duplicate_inputs_without_writes(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], duplicate_code: str,
) -> None:
    company = UUID((await _setup(db_client))["company_id"])
    initial = await _get(db_client, VAT)
    item = {
        "period": period(2025, 4), "amount": "10",
        "evidence": evidence("Opening VAT working paper"),
    }
    valid = command(initial, opening_items=[item], quarters=[quarter(1, "10")], manual_balance={
        "payable": "10", "receivable": "0", "evidence": evidence("Manual year-end balance"),
    })
    adjustment = {
        "period": period(2026, 1), "effective_on": "2028-01-03", "amount": "1",
        "evidence": evidence("Future adjustment"),
    }
    duplicates = {
        "duplicate_opening": {"opening_items": [item, item]},
        "duplicate_quarter": {"quarters": [quarter(1, "10"), quarter(1, "99")]},
        "duplicate_adjustment": {"adjustments": [
            adjustment, adjustment | {"amount": "2", "evidence": evidence("FUTURE ADJUSTMENT")},
        ]},
    }
    inputs = valid | duplicates[duplicate_code]
    preview = await _preview(db_client, VAT, inputs)
    assert not preview["can_save"]
    issue = next(issue for issue in preview["issues"] if issue["code"] == duplicate_code)
    if duplicate_code == "duplicate_adjustment":
        assert issue["adjustment_reference"].lower() == "future adjustment"
    else:
        assert issue["period"] == (
            item["period"] if duplicate_code == "duplicate_opening" else period(2026, 1)
        )
    rejected = await db_client.put(VAT, json=_save_command(inputs, preview))
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "vat_balance_invalid"
    assert await _get(db_client, VAT) == initial
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        for table in (
            "annual_vat_basis", "annual_vat_period", "annual_vat_opening", "annual_vat_command",
            "book_supplement_decision",
        ):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0

    accepted = await db_client.put(VAT, json=_save_command(
        valid, await _preview(db_client, VAT, valid),
    ))
    assert accepted.is_success, accepted.text
    assert totals(accepted.json()["cutoff"]) == (10, 0)


async def test_two_quarter_close_reclose_and_live_inherited_adjustments(
    db_client: AsyncClient, clock: list[datetime], statement_storage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeds = await _setup(db_client)
    high = next(rate["id"] for rate in seeds["rates"].values() if Decimal(rate["percent"]) == 21)
    draft = await db_client.post("/api/v1/invoices", json={
        "customer_id": await _create_customer(db_client),
        "invoice_date": "2026-10-10",
        "tax_mode": "LINE",
        "amounts_include_vat": False,
        "lines": [{
            "name": "Synthetic service", "quantity": "1", "unit_price": "647.62",
            "vat_rate_id": high,
        }],
    })
    assert draft.status_code == 201, draft.text
    issued = await db_client.post(
        f"/api/v1/invoices/{draft.json()['id']}/status", json={"status": "SENT"},
    )
    assert issued.is_success, issued.text
    purchase = await _purchases(db_client, high)
    purchase["vat_amount"] = "80.00"
    await _create_expense(
        db_client, **purchase, net_amount="400", expense_date="2026-04-10",
        paid_by="PRIVATE", include_in_pl=True,
    )
    await _source(db_client, ALPHA, 1000, date="2026-01-01")
    bank = await _bank(
        db_client, ("2026-01-01", "2026-12-31"), "2026-12-31", -10, 1000, period(2026, 4),
    )
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "opening", "1000", "Initial capital"),
        _edit(
            "capital", "closing", "1727.62", "Closing capital",
            basis="Annual VAT reconciliation",
        ),
        _edit("vat_payable", "opening", "0", "Opening tax liabilities"),
        _edit("vat_receivable", "opening", "0", "Opening tax assets"),
    ]
    edited = {(entry["row_id"], entry["position"]) for entry in edits}
    for position in ("opening", "closing"):
        edits.extend(
            _not_applicable(row, position)
            for row, amount in _cells(sheet, position).items()
            if amount["status"] == "unknown" and not row.startswith("vat_")
            and (row, position) not in edited
        )
    supplement_path = f"{ANNUAL}/2026/book-supplements"
    same_reason = "Confirmed annual VAT reconciliation"
    manual_input = _command(sheet, edits) | {"reason": same_reason}
    spoofed = await db_client.put(
        supplement_path, json=manual_input | {"default_vat_reconciliation_reason": True},
    )
    assert spoofed.status_code == 422
    spoofed = await db_client.put(supplement_path, json=manual_input | {"edits": [
        edits[1] | {"decision": edits[1]["decision"] | {"vat_reconciliation_basis": True}},
    ]})
    assert spoofed.status_code == 422
    prepared = await db_client.put(supplement_path, json=manual_input)
    assert prepared.is_success, prepared.text

    years = "/api/v1/book-years"
    successor = f"{ANNUAL}/2027/vat-balance"
    confirmed = [quarter(1), quarter(2, "-80"), quarter(3), quarter(4, "136")]
    next_quarters = [quarter(q) for q in range(1, 5)]

    async def accept(
        path: str, *, reason: str | None = None, **fields: object,
    ) -> tuple[dict, dict]:
        inputs = command(await _get(db_client, path), confirm_replacement=True, **fields)
        compared = await _preview(db_client, path, inputs)
        assert compared["can_save"], compared["issues"]
        payload = _save_command(inputs, compared)
        if reason is not None:
            payload["reason"] = reason
        response = await db_client.put(path, json=payload)
        assert response.is_success, response.text
        return response.json(), payload

    async def close(expected_version: int) -> dict:
        readiness = await _get(db_client, f"{years}/2026/preview")
        assert readiness["ready"], readiness["issues"]
        response = await db_client.post(f"{years}/2026/close", json={
            "command_id": str(uuid4()), "expected_version": expected_version,
            "expected_basis": readiness["basis_version"],
        })
        assert response.is_success, response.text
        return await _get(db_client, f"{years}/2026/versions/{expected_version + 1}")

    async def reopen(version: int) -> None:
        response = await db_client.post(f"{years}/2026/reopen", json={
            "command_id": str(uuid4()), "expected_version": version,
            "reason": "Recheck the original synthetic VAT working paper",
        })
        assert response.is_success, response.text

    first, _ = await accept(VAT, quarters=confirmed)
    assert totals(first["cutoff"]) == (126, 80)
    cells = _cells(await _book(db_client), "closing")
    assert cells["vat_payable"]["vat_reconciliation_basis"] is True
    assert cells["vat_payable"]["evidence"][-1]["vat_reconciliation_reference"] is True
    assert cells["capital"]["supplement"]["basis"] == "Annual VAT reconciliation"
    assert "vat_reconciliation_basis" not in cells["capital"]
    v1 = await close(0)
    manual, automatic = v1["at_close_evidence"]["book_supplement_revisions"]
    assert manual["reason"] == automatic["reason"] == same_reason
    assert "default_vat_reconciliation_reason" not in manual
    assert automatic["default_vat_reconciliation_reason"] is True
    assert all(change["vat_reconciliation_basis"] is True for change in automatic["changes"])
    assert [cell["periods"] for cell in v1["vat_basis"]["cells"]] == [
        [period(2026, 4)], [period(2026, 2)],
    ]
    assert v1["vat_basis"]["cutoff"]["items"][-1]["applied_bank_ids"] == [bank]
    open_before = await _get(db_client, successor)
    unsaved = command(open_before, quarters=next_quarters)
    assert totals((await _preview(db_client, successor, unsaved))["cutoff"]) == (126, 80)

    january = {
        "period": period(2026, 4), "effective_on": "2027-01-01", "amount": "-10",
        "evidence": evidence("January adjustment V1"),
    }
    refund = {
        "period": period(2026, 2), "effective_on": "2027-01-02", "amount": "5",
        "evidence": evidence("January partial credit on reclaimable VAT"),
    }
    await accept(successor, quarters=next_quarters, adjustments=[january, refund])
    original_clock = clock[0]
    clock[0] = datetime(2027, 1, 1, 12, tzinfo=UTC)
    assert totals((await _get(db_client, VAT))["current"]) == (116, 80)
    assert totals((await _get(db_client, successor))["current"]) == (116, 80)
    clock[0] = original_clock
    for adjustments, expected in (
        ([january, refund], (116, 75)),
        ([january | {"amount": "-15"}, refund | {"amount": "8"}], (111, 72)),
        ([], (126, 80)),
    ):
        saved, _ = await accept(successor, quarters=next_quarters, adjustments=adjustments)
        assert totals(saved["current"]) == expected
        original = await _get(db_client, VAT)
        assert totals(original["current"]) == expected
        assert original["cutoff"] == v1["vat_basis"]["cutoff"] | {"kind": "frozen"}
        assert original["adjustments"] == []
        assert list(map(Decimal, (
            cell["opening"]["amount"] for cell in saved["cells"]
        ))) == [126, 80]
        original_preview = await _preview(db_client, VAT, command(original, quarters=confirmed))
        assert totals(original_preview["current"]) == expected
        assert original_preview["cutoff"] == original["cutoff"]
        assert (await _get(db_client, VAT)) == original
        if adjustments:
            copy = command(original, quarters=confirmed, adjustments=[january])
            contested = await _preview(db_client, VAT, copy)
            assert "duplicate_adjustment" in codes(contested, "current")
            assert not contested["can_save"] and contested["cutoff"] == original["cutoff"]
            rejected = await db_client.put(VAT, json=_save_command(copy, contested))
            assert rejected.status_code == 409, rejected.text
            assert (await _get(db_client, VAT)) == original
    cross_year_offset = refund | {
        "period": period(2027, 1),
        "offset_period": period(2026, 2),
        "amount": "-6",
        "evidence": evidence("Offset successor payable against the original refund"),
    }
    offset_book, _ = await accept(
        successor, quarters=[quarter(1, "40"), *next_quarters[1:]], adjustments=[cross_year_offset],
    )
    original = await _get(db_client, VAT)
    assert totals(original["current"]) == (126, 74)
    assert totals(offset_book["current"]) == (160, 74)
    assert all(item["period"]["tax_year"] == 2026 for item in original["current"]["items"])
    await accept(successor, quarters=next_quarters)
    unsaved = command(await _get(db_client, successor), quarters=next_quarters)
    await accept(VAT, quarters=confirmed, adjustments=[january])
    assert (await db_client.post(f"{successor}/preview", json=unsaved)).status_code == 409
    successor_saved, receipt = await accept(successor, quarters=next_quarters)
    assert successor_saved["adjustments"] == []
    assert Decimal(successor_saved["inherited_adjustments"][0]["amount"]) == -10
    assert totals(successor_saved["cutoff"]) == (116, 80)

    stale_draft = command(successor_saved, quarters=next_quarters, confirm_replacement=True)
    stale_save = _save_command(stale_draft, await _preview(db_client, successor, stale_draft))
    await accept(VAT, quarters=confirmed, adjustments=[january | {"amount": "-20"}])
    corrected = await _get(db_client, successor)
    assert totals(corrected["cutoff"]) == (106, 80)
    assert corrected["requires_reconfirmation"] and corrected["adjustments"] == []
    assert (await db_client.put(successor, json=stale_save)).status_code == 409
    replayed = await db_client.put(successor, json=receipt)
    assert replayed.is_success and totals(replayed.json()["cutoff"]) == (106, 80)
    assert replayed.json()["saved_revision"] == successor_saved["saved_revision"]
    copied = command(corrected, quarters=next_quarters, adjustments=[january])
    duplicate = await _preview(db_client, successor, copied)
    assert not duplicate["can_save"] and "duplicate_adjustment" in codes(duplicate)
    rejected = await db_client.put(successor, json=_save_command(copied, duplicate))
    assert rejected.status_code == 409
    readiness = await _get(db_client, f"{years}/2027/preview")
    assert not readiness["ready"]
    assert any(issue["code"] == "vat_balance_reconfirmation" for issue in readiness["issues"])

    await accept(VAT, quarters=confirmed, adjustments=[])
    withdrawn = await _get(db_client, successor)
    assert withdrawn["requires_reconfirmation"] and withdrawn["inherited_adjustments"] == []
    assert totals(withdrawn["cutoff"]) == (126, 80)
    reconfirmed, _ = await accept(successor, quarters=next_quarters)
    assert not reconfirmed["requires_reconfirmation"]
    first_detail = await _get(db_client, f"{years}/2026/versions/1")
    assert first_detail["vat_basis"] == v1["vat_basis"]
    subsequent_v1 = first_detail["subsequent_vat_basis_revisions"]
    assert len(subsequent_v1) == 3
    assert all(item["revision"]["close_version"] == 1 for item in subsequent_v1)

    await reopen(1)
    corrected_quarters = [quarter(1), quarter(2, "-70"), quarter(3), quarter(4, "126")]
    corrected_year, _ = await accept(VAT, reason=same_reason, quarters=corrected_quarters)
    assert totals(corrected_year["cutoff"]) == (116, 70)
    v2 = await close(1)
    assert totals(v2["vat_basis"]["cutoff"]) == (116, 70)
    corrected_supplements = v2["at_close_evidence"]["book_supplement_revisions"][-1]
    assert corrected_supplements["reason"] == same_reason
    assert corrected_supplements["default_vat_reconciliation_reason"] is False
    assert all(
        change["previous_vat_reconciliation_basis"] and change["vat_reconciliation_basis"]
        for change in corrected_supplements["changes"]
    )
    assert v2["vat_basis"]["revision"]["default_reason"] is False
    await accept(VAT, quarters=corrected_quarters, adjustments=[january | {
        "evidence": evidence("January adjustment V2"),
    }])
    first_again = await _get(db_client, f"{years}/2026/versions/1")
    assert first_again["vat_basis"] == v1["vat_basis"]
    assert first_again["subsequent_vat_basis_revisions"] == subsequent_v1
    second_again = await _get(db_client, f"{years}/2026/versions/2")
    assert second_again["vat_basis"] == v2["vat_basis"]
    second_later, = second_again["subsequent_vat_basis_revisions"]
    assert second_later["revision"]["close_version"] == 2
    assert second_later["adjustments"][0]["evidence"]["reference"] == "January adjustment V2"
    compare = await _get(db_client, f"{years}/2026/versions/2/compare/1")
    assert compare["vat_basis_changed"] and compare["vat_evidence_changed"]
    assert compare["previous_vat_basis"] == v1["vat_basis"]
    assert compare["current_vat_basis"] == v2["vat_basis"]

    await reopen(2)
    revised_evidence = corrected_quarters[:-1] + [corrected_quarters[-1] | {
        "evidence": evidence("Corrected original for the same confirmed VAT amount"),
    }]
    await accept(VAT, quarters=revised_evidence)
    # Freeze a synthetic long history through the normal close API. Seed the repetitive
    # evidence identifiers at the snapshot boundary to avoid hundreds of bank writes.
    original_for_cutoff = vat_balance_save.for_cutoff
    extra_bank_ids = [uuid4() for _ in range(500)]
    consumed_references = [f"Historical Q4 adjustment {index}" for index in range(501)]

    def long_history(saved_basis: VatBalanceSavedBasis) -> VatBalanceSavedBasis:
        frozen_basis = original_for_cutoff(saved_basis)
        item = next(item for item in frozen_basis.cutoff.items if item.period.quarter == 4)
        changed = item.model_copy(update={
            "applied_bank_ids": [*extra_bank_ids, *item.applied_bank_ids],
            "applied_adjustment_references": consumed_references,
        })
        return frozen_basis.model_copy(update={"cutoff": frozen_basis.cutoff.model_copy(update={
            "items": [changed if row is item else row for row in frozen_basis.cutoff.items],
        })})

    with monkeypatch.context() as patch:
        patch.setattr(vat_balance_save, "for_cutoff", long_history)
        v3 = await close(2)
    compare = await _get(db_client, f"{years}/2026/versions/3/compare/2")
    assert not compare["vat_basis_changed"] and compare["vat_evidence_changed"]

    late_zero = revised_evidence[0] | {
        "filed_on": "2027-01-03", "filed_amount": "1",
    }
    late_quarters = [late_zero, *revised_evidence[1:]]
    settled_zero = {
        "period": period(2026, 1), "effective_on": "2027-01-03", "amount": "-1",
        "evidence": evidence("Independent January credit for Q1"),
    }
    await accept(VAT, quarters=late_quarters, adjustments=[settled_zero])

    clock[0] = datetime(2028, 2, 2, tzinfo=UTC)
    await _bank_statement(db_client, Statement(
        "SYNTHETIC 2027 ZERO MOVEMENTS", ALPHA, ("2027-01-01", "2027-12-31"), 990,
    ))
    sheet = await _book(db_client, 2027)
    edits = [_edit("capital", "closing", "1727.62", "Unchanged closing capital")]
    edits.extend(
        _not_applicable(row, "closing")
        for row, amount in _cells(sheet, "closing").items()
        if amount["status"] == "unknown" and not row.startswith("vat_") and row != "capital"
    )
    prepared = await db_client.put(f"{ANNUAL}/2027/book-supplements", json=_command(sheet, edits))
    assert prepared.is_success, prepared.text
    year_end_offset = january | {
        "offset_period": period(2026, 2), "amount": "-7",
        "evidence": evidence("2027 authority offset for two prior periods"),
    }
    successor_open = await _get(db_client, successor)
    large_carry = next(item for item in successor_open["opening_items"]
                       if item["period"] == period(2026, 4))
    ids = list(map(str, extra_bank_ids)) + [bank]
    assert large_carry["consumed_bank_ids"] == ids
    assert large_carry["consumed_adjustment_references"] == consumed_references
    compact_openings = [
        {key: item[key] for key in ("period", "amount", "evidence")}
        | {"use_prior_close_consumed": True}
        for item in successor_open["opening_items"]
    ]
    for field in ("consumed_bank_ids", "consumed_adjustment_references"):
        too_large = command(successor_open, quarters=next_quarters, opening_items=[
            {key: large_carry[key] for key in ("period", "amount", "evidence", field)},
        ])
        assert (await db_client.post(f"{successor}/preview", json=too_large)).status_code == 422
    no_source = command(successor_open, quarters=next_quarters, opening_items=[
        compact_openings[-1] | {"period": period(2025, 4)},
    ], manual_balance={"payable": "116", "receivable": "70", "evidence": evidence("Manual")})
    invalid = await _preview(db_client, successor, no_source)
    assert "invalid_carry_source" in codes(invalid) and not invalid["can_save"]
    after_compact, compact_receipt = await accept(
        successor, quarters=next_quarters, adjustments=[year_end_offset],
        opening_items=compact_openings,
    )
    assert large_carry in after_compact["opening_items"]
    replay = await db_client.put(successor, json=compact_receipt)
    assert replay.is_success and replay.json()["saved_revision"] == after_compact["saved_revision"]
    ready = await _get(db_client, f"{years}/2027/preview")
    assert ready["ready"], ready["issues"]
    closed = await db_client.post(f"{years}/2027/close", json={
        "command_id": str(uuid4()), "expected_version": 0, "expected_basis": ready["basis_version"],
    })
    assert closed.is_success, closed.text
    before_closed_successor = await _get(db_client, f"{years}/2027/versions/1")
    original = await _get(db_client, VAT)
    assert totals(original["current"]) == (109, 63)
    assert original["cutoff"] == v3["vat_basis"]["cutoff"] | {"kind": "frozen"}
    assert totals((await _get(db_client, successor))["current"]) == (109, 63)
    third_year = f"{ANNUAL}/2028/vat-balance"
    third_open = await _get(db_client, third_year)
    third_preview = await _preview(
        db_client, third_year, command(third_open, quarters=next_quarters),
    )
    carry = next(item for item in third_preview["cutoff"]["items"]
                 if item["period"] == period(2026, 1))
    assert carry["previous_cutoff"] == "2027-12-31"
    assert Decimal(carry["amount"]) == Decimal(carry["residual"]) == 0
    assert carry["opening_item"]["consumed_adjustment_references"] == [
        late_zero["difference_evidence"]["reference"], settled_zero["evidence"]["reference"],
    ]
    assert carry["applied_adjustment_references"] == []
    assert totals(third_preview["current"]) == (109, 63)
    q4 = next(item for item in third_preview["cutoff"]["items"]
              if item["period"] == period(2026, 4))
    assert q4["opening_item"]["consumed_bank_ids"] == ids
    assert q4["opening_item"]["consumed_adjustment_references"] == [
        *consumed_references, year_end_offset["evidence"]["reference"],
    ]
    assert all(
        year_end_offset["evidence"]["reference"]
        in item["opening_item"]["consumed_adjustment_references"]
        and not item["applied_adjustment_references"]
        for item in third_preview["current"]["items"]
        if item["period"] in (period(2026, 2), period(2026, 4))
    )
    reused = await _preview(db_client, third_year, command(
        third_open, quarters=next_quarters, adjustments=[
            settled_zero | {"effective_on": "2028-01-03"},
        ],
    ))
    assert "duplicate_adjustment" in codes(reused) and not reused["can_save"]
    frozen = await _get(db_client, VAT)
    forbidden = command(frozen, quarters=late_quarters, adjustments=[settled_zero, january])
    proposal = await _preview(db_client, VAT, forbidden)
    assert proposal["can_save"]
    rejected = await db_client.put(VAT, json=_save_command(forbidden, proposal))
    assert rejected.status_code == 409, rejected.text
    assert rejected.json() == {"detail": {
        "code": "BOOK_YEAR_CLOSED",
        "affected_years": [2027],
        "resolution": {"kind": "reopen_book_year", "year": 2027},
    }}
    assert (await _get(db_client, f"{years}/2027/versions/1")) == before_closed_successor
    assert (await _get(db_client, VAT))["adjustments"] == [settled_zero | {"offset_period": None}]
