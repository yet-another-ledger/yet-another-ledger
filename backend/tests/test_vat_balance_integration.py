"""Read-only annual VAT reconciliation on the actual owner routes and runtime role."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_owner_integration import PROFIT_LOSS, _classify, _post_statement
from test_bank_owner_integration import statement_storage as statement_storage
from test_bank_posting_integration import ALPHA, Movement, Statement, _get, _source
from test_book_balance_integration import _book, _cells, _command, _edit, _not_applicable, _setup
from test_book_close_integration import _complete_common
from test_expense_bookkeeping_integration import _create_expense
from test_income_tax_integration import _freeze_accounting_clock, _purchases
from test_quote_payment_integration import _create_customer

from jai.auth.deps import current_mfa_user
from jai.db import set_rls_company
from jai.main import app
from jai.models.book_year import BookCloseVersionRecord, BookSupplementRevisionRecord, BookYear
from jai.models.company import Company
from jai.services.reporting import book_close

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
    assert "invalid_carry" in codes(duplicate)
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
    result = await _preview(
        db_client,
        VAT,
        command(
            source,
            quarters=[
                quarter(1),
                quarter(2),
                quarter(3),
                quarter(4, "126", kind="filed"),
            ],
        ),
    )
    assert Decimal(result["quarters"][3]["calculation_difference"]) == Decimal("-0.40")
    assert result["quarters"][3]["decision"]["kind"] == "filed"
    assert totals(result["cutoff"]) == (126, 0)
    assert Decimal(result["book_difference"]) == 0
    assert Decimal(result["proposed_book_difference"]) == Decimal("0.40")
    assert result["replacement_required"]
    assert Decimal((await _book(db_client))["closing_totals"]["difference"]) == 0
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
