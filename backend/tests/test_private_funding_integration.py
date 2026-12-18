"""Private funding projections, immutable decisions and arbitration in PostgreSQL."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from test_bank_integration import ENTRIES, _authenticate
from test_bank_owner_integration import (
    MOVEMENTS,
    PROFIT_LOSS,
    YEAR_TOTALS,
    _classify,
    _manual,
    _owner_history,
    _post_statement,
)
from test_bank_posting_integration import ALPHA, BRAVO, FEB, Movement, Statement, _get, _source
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _book, _cells, _command, _edit, _not_applicable
from test_book_close_integration import _complete_flat_bank_year, _document_flat_bank_year
from test_book_close_integration import clock as clock
from test_book_year_transitions_integration import _close_year, _reopen_command
from test_expense_bookkeeping_integration import (
    _create_category,
    _create_expense,
    _create_recurring,
    _setup_company,
)
from test_m12_credit_integration import _create_customer
from test_m12_refund_integration import _pay
from test_m12_reporting_integration import _vat
from test_mileage_crud_integration import _create_trip

from jai.db import set_rls_company
from jai.models.expense import Expense
from jai.models.private_funding import FundingResolutionRecord
from jai.services import fixed_asset, fixed_asset_preview
from jai.services.reporting import book_balance, book_close
from jai.services.reporting.book_close_snapshot import FrozenBooks

pytestmark = pytest.mark.integration
ANNUAL = "/api/v1/reports/income-tax"
EXPENSES = "/api/v1/expenses"
SUPPLEMENTS = f"{ANNUAL}/2026/book-supplements"
BOOK_YEAR = "/api/v1/book-years/2026"
VERSIONS = f"{BOOK_YEAR}/versions"


def funding(year=2026):
    return f"{ANNUAL}/{year}/private-funding"


async def purchase_fields(client):
    setup = await _setup_company(client)
    return {
        "category_id": (await _create_category(client))["id"],
        "vat_rate_id": setup["rates"]["NL standard (21%)"]["id"],
        "vat_treatment_id": setup["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"],
    }


def decision(preview, purchase, kind, *, amount="121"):
    item = next(row for row in preview["items"] if row["source"]["expense_id"] == purchase["id"])
    pair = next(pair for pair in item["overlaps"] if pair["target"]["kind"] == kind)
    return {
        "expense_id": purchase["id"],
        "target_id": pair["target"]["id"],
        "target_kind": kind,
        "expected_basis": preview["basis"],
        "reason": "Synthetic evidence reviewed",
        "action": "already_recorded",
        "covered_amount": amount,
    }


def check_status(response, code):
    assert response.status_code == code, response.text
    return response.json()


async def test_live_sources_keep_payments_and_books_intact(
    db_client: AsyncClient,
    admin_session_maker,
    runtime_session_maker,
):
    assert (await db_client.get(funding())).status_code == 401
    company, _ = await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    first = await _get(db_client, funding())
    assert first["items"] == [] and Decimal(first["purchases"]["gross"]) == 0
    private = await _create_expense(
        db_client,
        **fields,
        paid_by="PRIVATE",
        reference="PRIVATE-001",
        business_percentage="60",
    )
    await _create_expense(db_client, **fields, paid_by="BUSINESS")
    await _create_expense(db_client, **fields, paid_by="PRIVATE", include_in_pl=False)
    trip = await _create_trip(db_client)
    await _manual(db_client, movement_date=private["expense_date"], amount="121")
    profit_before = await _get(db_client, PROFIT_LOSS)
    owner_before = await _get(db_client, YEAR_TOTALS)
    assert owner_before["contributions"] is None
    sheet_before = await _book(db_client)
    assert sheet_before["equity_check"]["owner_contributions"] is None
    preview = await _get(db_client, funding())
    assert len(preview["items"]) == 2
    assert Decimal(preview["purchases"]["gross"]) == 121
    assert Decimal(preview["mileage"]["gross"]) == Decimal(trip["amount"])
    assert {row["source"]["trip_id"] for row in preview["items"]} == {None, trip["id"]}
    command = decision(preview, private, "MANUAL")
    invalid_amount = check_status(await db_client.put(
        f"{funding()}/decisions", json={**command, "covered_amount": "1.2345"},
    ), 422)
    assert invalid_amount["detail"][0]["loc"][-1] == "covered_amount"
    assert (
        await db_client.put(
            f"{funding()}/decisions",
            json={
                **command,
                "action": "separate_events",
            },
        )
    ).status_code == 422
    saved = check_status(await db_client.put(f"{funding()}/decisions", json=command), 200)
    assert Decimal(saved["purchases"]["covered"]) == 121
    assert Decimal(saved["purchases"]["net"]) == 0
    assert (await _get(db_client, PROFIT_LOSS)) == profit_before
    owner_after = await _get(db_client, YEAR_TOTALS)
    assert owner_after["items"] == owner_before["items"]
    expected = Decimal(121) + Decimal(trip["amount"])
    assert Decimal(owner_after["contributions"]) == expected
    assert Decimal((await _book(db_client))["equity_check"]["owner_contributions"]) == expected
    stale = check_status(await db_client.put(f"{funding()}/decisions", json=command), 409)
    assert stale["detail"]["code"] == "FUNDING_STALE"

    assert (await db_client.delete(f"{EXPENSES}/{private['id']}")).status_code == 204
    after = await _get(db_client, funding())
    assert len(after["items"]) == 1 and Decimal(after["purchases"]["covered"]) == 0
    revision = FundingResolutionRecord
    async with runtime_session_maker() as session:
        await set_rls_company(session, uuid4())
        assert (await session.scalars(select(revision))).all() == []
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(str(company)))
        record = (await session.scalars(select(revision))).one()
        assert record.source_snapshot["expense_id"] == private["id"]
        assert record.target_snapshot["id"] == command["target_id"]
    # Install/update grants can expose UPDATE again. The immutable trigger still rejects it.
    async with admin_session_maker() as session:
        with pytest.raises(DBAPIError) as failure:
            await session.execute(update(revision).values(reason="unexpected rewrite"))
        assert "append-only" in str(failure.value).lower()
        await session.rollback()


async def test_reappearing_supplement_does_not_restore_already_used_coverage(
    db_client: AsyncClient,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    purchase = await _create_expense(db_client, **fields, paid_by="PRIVATE", reference="MAPLE-001")
    await _create_trip(db_client, one_way_distance_km="20")
    await _manual(db_client, movement_date=purchase["expense_date"], amount="121")
    sheet = await _book(db_client)
    edit = _edit("owner_contributions", "period", "121", "MAPLE-001", mode="additional")
    check_status(
        await db_client.put(f"{ANNUAL}/2026/book-supplements", json=_command(sheet, [edit])), 200
    )
    preview = await _get(db_client, funding())
    (mileage,) = [item for item in preview["items"] if item["source"]["trip_id"]]
    assert mileage["overlaps"] == []
    covered = decision(preview, purchase, "SUPPLEMENT")
    check_status(await db_client.put(f"{funding()}/decisions", json=covered), 200)
    duplicate = await _create_expense(
        db_client,
        **fields,
        paid_by="PRIVATE",
        reference="MAPLE-001",
        expense_date="2026-07-14",
    )
    interim = await _get(db_client, funding())
    command = decision(interim, purchase, "MANUAL")
    check_status(await db_client.put(f"{funding()}/decisions", json=command), 200)
    assert (await db_client.delete(f"{EXPENSES}/{duplicate['id']}")).status_code == 204
    after = await _get(db_client, funding())
    (item,) = [row for row in after["items"] if row["source"]["expense_id"] == purchase["id"]]
    assert Decimal(item["covered_amount"]) == 121 and Decimal(item["net_amount"]) == 0
    pairs = {row["target"]["kind"]: row for row in item["overlaps"]}
    assert pairs["MANUAL"]["state"] == "resolved"
    assert pairs["SUPPLEMENT"]["state"] == "stale"
    assert after["purchases"]["unresolved_sources"] == 1


async def test_cross_year_capacity_and_concurrent_writes_are_serialized(db_client: AsyncClient):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    a = await _create_expense(db_client, **fields, paid_by="PRIVATE", reference="MAPLE-2026")
    b = await _create_expense(
        db_client,
        **fields,
        paid_by="PRIVATE",
        reference="MAPLE-2027",
        expense_date="2027-01-03",
    )
    manual = await _manual(db_client, amount="121", evidence="MAPLE-2026 and MAPLE-2027")
    before_a, before_b = await asyncio.gather(
        _get(db_client, funding()),
        _get(db_client, funding(2027)),
    )
    commands = [decision(before_a, a, "MANUAL"), decision(before_b, b, "MANUAL")]
    results = await asyncio.gather(
        *(
            db_client.put(f"{funding(year)}/decisions", json=cmd)
            for year, cmd in zip([2026, 2027], commands, strict=True)
        )
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    projections = [await _get(db_client, funding(year)) for year in (2026, 2027)]
    assert sum(Decimal(data["purchases"]["covered"]) for data in projections) == 121
    loser = 0 if results[0].status_code == 409 else 1
    over = check_status(
        await db_client.put(
            f"{funding(2026 + loser)}/decisions",
            json={**commands[loser], "expected_basis": projections[loser]["basis"]},
        ),
        409,
    )
    assert over["detail"]["code"] == "FUNDING_CAPACITY"
    separate = {key: value for key, value in commands[loser].items() if key != "covered_amount"}
    separate.update(
        action="separate_events",
        reason="Independent synthetic transaction",
        expected_basis=projections[loser]["basis"],
    )
    distinct = check_status(
        await db_client.put(f"{funding(2026 + loser)}/decisions", json=separate), 200
    )
    assert Decimal(distinct["purchases"]["net"]) == 121
    assert distinct["items"][0]["overlaps"][0]["state"] == "resolved"

    # A revision of the existing contribution invalidates both former decisions.
    revised = await db_client.patch(
        f"/api/v1/bank/owner-movements/{manual['id']}",
        json={
            "expected_version": manual["version"],
            "movement_date": manual["movement_date"],
            "direction": "CONTRIBUTION",
            "amount": "122",
            "explanation": "Synthetic record",
            "evidence": manual["evidence"],
            "reason": "New synthetic evidence",
        },
    )
    check_status(revised, 200)
    for year in (2026, 2027):
        fresh = await _get(db_client, funding(year))
        assert Decimal(fresh["purchases"]["net"]) == 121
        assert fresh["items"][0]["overlaps"][0]["state"] == "stale"


async def test_asset_and_recurring_projection_are_single_gross_sources(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    class FixedDate(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 9, 15)

    monkeypatch.setattr(fixed_asset, "date", FixedDate)
    monkeypatch.setattr(fixed_asset_preview, "date", FixedDate)
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    source = await _create_expense(
        db_client,
        **fields,
        paid_by="PRIVATE",
        net_amount="1000",
        vat_amount="210",
        expense_date="2026-01-02",
        business_percentage="60",
        include_in_pl=False,
    )
    asset_path = f"/api/v1/fixed-assets/expenses/{source['id']}"
    asset_terms = {
        "asset_name": "Synthetic equipment",
        "useful_life_years": 5,
        "residual_value": "0",
        "in_service_date": "2026-01-16",
        "business_percentage": "60",
        "use_type": "MIXED_USE",
    }
    preview = check_status(
        await db_client.post(f"{asset_path}/conversion-preview", json=asset_terms), 200
    )
    assert not preview["conversion_blocked"]
    asset = check_status(
        await db_client.post(
            f"{asset_path}/convert",
            json={
                **asset_terms,
                "preview_token": preview["preview_token"],
            },
        ),
        201,
    )
    template = await _create_recurring(
        db_client,
        **fields,
        start_date="2026-01-02",
        paid_by="PRIVATE",
        max_occurrences=1,
    )
    projection = await _get(db_client, funding())
    (original,) = projection["items"]
    assert original["source"]["asset_id"] == asset["id"]
    assert Decimal(projection["purchases"]["gross"]) == 1210
    assert Decimal((await _book(db_client))["equity_check"]["owner_contributions"]) == 1210
    endpoint = f"/api/v1/recurring-expenses/{template['id']}/run-now"
    check_status(await db_client.post(endpoint), 200)
    assert len((await _get(db_client, funding()))["items"]) == 1
    candidates = (await _get(db_client, f"{EXPENSES}?is_draft=true"))["items"]
    (draft,) = candidates
    generated = await _get(db_client, f"{EXPENSES}/{draft['id']}")
    assert generated["recurring_expense_id"] == template["id"]
    payload = {
        key: generated[key] for key in ("expense_date", "net_amount", "vat_amount", "paid_by")
    }
    check_status(
        await db_client.put(
            f"{EXPENSES}/{generated['id']}",
            json={
                **fields,
                **payload,
                "is_draft": False,
            },
        ),
        200,
    )
    later = await _get(db_client, funding())
    assert Decimal(later["purchases"]["gross"]) == Decimal("1270.50")
    assert Decimal((await _book(db_client))["equity_check"]["owner_contributions"]) == Decimal(
        "1270.50"
    )
    assert any(item["source"]["recurring_expense_id"] == template["id"] for item in later["items"])


async def test_funding_cannot_write_after_close(
    db_client: AsyncClient,
    runtime_session_maker,
    statement_storage,
    clock,
):
    company, _ = await _authenticate(db_client)
    await _setup_company(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    before = await _get(db_client, funding())
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(
            session,
            UUID(str(company)),
            2026,
            actor,
            now=datetime(2027, 2, 1, tzinfo=UTC),
        )
        await session.commit()
    assert (await _get(db_client, funding()))["closed"]
    response = await db_client.put(
        f"{funding()}/decisions",
        json={
            "expense_id": str(uuid4()),
            "target_id": str(uuid4()),
            "target_kind": "MANUAL",
            "expected_basis": before["basis"],
            "reason": "Synthetic attempt",
            "action": "separate_events",
        },
    )
    assert check_status(response, 409)["detail"]["code"] == "BOOK_YEAR_CLOSED"
    async with runtime_session_maker() as session:
        assert await session.scalar(text("SELECT count(*) FROM private_funding_resolution")) == 0


@pytest.mark.parametrize("variant", ["MANUAL", "BANK", "LINKED_MANUAL", "SUPPLEMENT"])
async def test_cross_year_funding_survives_close_and_requires_review_on_reopen(
    db_client: AsyncClient, statement_storage, clock, variant,
):
    kind = "MANUAL" if variant == "LINKED_MANUAL" else variant
    uses_bank = variant in {"BANK", "LINKED_MANUAL"}
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    source_year = "/api/v1/book-years/2026"
    await _source(db_client, ALPHA, 10)
    row = Movement("Deposit", "2026-12-31", "2026-12-31", "2026-12-31", 121, 10, "MAPLE-001")
    statement = Statement(
        "Funding year", ALPHA, ("2026-01-01", "2026-12-31"), 10, (row,) if uses_bank else (),
    )
    await _post_statement(db_client, statement)
    if kind == "MANUAL":
        manual = await _manual(
            db_client, movement_date="2026-12-31", amount="121",
            evidence="Private account record" if uses_bank else "MAPLE-001",
        )
    if kind == "BANK":
        entry, = (await _get(db_client, ENTRIES))["entries"]
        check_status(await _classify(db_client, entry["id"], "OWNER_CONTRIBUTION"), 200)
    elif variant == "LINKED_MANUAL":
        entry, = (await _get(db_client, ENTRIES))["entries"]
        check_status(await db_client.post(_owner_history(entry["id"], "link"), json={
            "expected_version": 0, "manual_movement_id": manual["id"],
            "expected_movement_version": manual["version"], "reason": "Same synthetic source",
        }), 200)
    elif kind == "SUPPLEMENT":
        edit = _edit("owner_contributions", "period", "121", "MAPLE-001", mode="additional")
        sheet = await _book(db_client)
        response = await db_client.put(
            f"{ANNUAL}/2026/book-supplements", json=_command(sheet, [edit]),
        )
        check_status(response, 200)
    await _document_flat_bank_year(db_client, 2026, "10")
    sheet = await _book(db_client)
    edits = [_edit("capital", "closing", "131", "Synthetic closing equity")]
    if not uses_bank:
        edits.append(_edit("cash", "closing", "121", "Synthetic year-end cash count"))
    check_status(
        await db_client.put(f"{ANNUAL}/2026/book-supplements", json=_command(sheet, edits)), 200
    )
    purchase = await _create_expense(
        db_client, **fields, paid_by="PRIVATE", reference="MAPLE-001", expense_date="2027-01-01",
    )
    other = None
    if kind != "SUPPLEMENT":
        other = await _create_expense(
            db_client, **fields, paid_by="PRIVATE", reference="MAPLE-002",
            expense_date="2028-01-01",
        )
    before = await _get(db_client, funding(2027))
    command = decision(before, purchase, kind)
    endpoint = f"{funding(2027)}/decisions"
    saved = check_status(await db_client.put(endpoint, json=command), 200)
    assert Decimal(saved["purchases"]["covered"]) == 121

    clock[0] = datetime(2027, 2, 1, tzinfo=UTC)
    close_preview = await _get(db_client, f"{source_year}/preview")
    assert close_preview["ready"], close_preview["issues"]
    check_status(await db_client.post(f"{source_year}/close", json={
        "command_id": str(uuid4()), "expected_version": 0,
        "expected_basis": close_preview["basis_version"],
    }), 200)
    closed = await _get(db_client, funding(2027))
    first_pair, = closed["items"][0]["overlaps"]
    assert Decimal(closed["purchases"]["net"]) == 0
    assert first_pair["state"] == "resolved" and first_pair["allowed_actions"] == []
    conflict = check_status(await db_client.put(endpoint, json={
        **command, "expected_basis": closed["basis"],
    }), 409)
    assert conflict["detail"]["code"] == "BOOK_YEAR_CLOSED"
    snapshot_path = f"{source_year}/versions/1"
    snapshot = await _get(db_client, snapshot_path)

    clock[0] += timedelta(days=1)
    if kind == "BANK":
        clarified = check_status(await _classify(
            db_client, entry["id"], "OWNER_CONTRIBUTION", expected_version=1,
            reason="Same synthetic contribution with clearer explanation",
        ), 200)
        assert clarified["current"]["version"] == 2
        assert [row["version"] for row in clarified["history"]] == [1, 2]
        assert (await _get(db_client, funding(2027))) == closed
    if uses_bank:
        matched = await _post_statement(db_client, replace(statement, ref="Second original"))
        assert matched["evidence_years"] == [2026] and matched["new_entries"] == 0
        assert (await _get(db_client, funding(2027))) == closed
        new_reference = await _post_statement(db_client, replace(
            statement, ref="Additional remittance", period=("2026-12-31", "2027-01-31"), rows=(
                replace(row, description="MAPLE-001 and MAPLE-002"),
            ),
        ))
        assert new_reference["evidence_years"] == [2026]
        assert new_reference["new_entries"] == 0 and new_reference["linked_entries"] == 1
        assert (await _get(db_client, ENTRIES))["entries"][0]["evidence_count"] == 2
    elif kind == "MANUAL":
        revised = check_status(await db_client.patch(
            f"/api/v1/bank/owner-movements/{manual['id']}",
            json={
                "expected_version": manual["version"], "movement_date": manual["movement_date"],
                "amount": manual["amount"], "direction": manual["direction"],
                "explanation": "Synthetic account record clarified",
                "evidence": "MAPLE-001 and MAPLE-002", "reason": "Append private proof",
            },
        ), 200)
        assert revised["current"]["version"] == manual["version"] + 1
        assert [(part["version"], part["evidence"]) for part in revised["history"]] == [
            (manual["version"], "MAPLE-001"),
            (revised["current"]["version"], "MAPLE-001 and MAPLE-002"),
        ]
    after_evidence = await _get(db_client, funding(2027))
    after_pair, = after_evidence["items"][0]["overlaps"]
    assert after_pair["decision"] == first_pair["decision"]
    assert after_pair["target"]["version"] == first_pair["target"]["version"]
    assert after_pair["state"] == "resolved" and after_pair["allowed_actions"] == []
    assert Decimal(after_evidence["purchases"]["covered"]) == 121
    assert Decimal(after_evidence["purchases"]["net"]) == 0
    if other is not None:
        competing = await _get(db_client, funding(2028))
        new_pair, = competing["items"][0]["overlaps"]
        assert new_pair["state"] == "unresolved"
        assert not new_pair["allowed_actions"]  # Target year is closed.
    supplemented = await _get(db_client, snapshot_path)
    assert supplemented["worksheet"] == snapshot["worksheet"]
    assert supplemented["at_close_evidence"] == snapshot["at_close_evidence"]
    if uses_bank:
        assert [row["kind"] for row in supplemented["subsequent_evidence"]] == ["original"] * 2

    check_status(await db_client.post(f"{source_year}/reopen", json={
        "command_id": str(uuid4()), "expected_version": 1, "reason": "Recheck synthetic evidence",
    }), 200)
    reopened = await _get(db_client, funding(2027))
    assert reopened["items"][0]["overlaps"][0]["state"] == "stale"
    assert Decimal(reopened["purchases"]["net"]) == 121
    stale = check_status(await db_client.put(endpoint, json=command), 409)
    assert stale["detail"]["code"] == "FUNDING_STALE"
    confirmed = check_status(await db_client.put(
        endpoint, json=decision(reopened, purchase, kind),
    ), 200)
    assert Decimal(confirmed["purchases"]["covered"]) == 121
    if other is not None:
        competing = await _get(db_client, funding(2028))
        denied = check_status(await db_client.put(
            f"{funding(2028)}/decisions", json=decision(competing, other, kind),
        ), 409)
        assert denied["detail"]["code"] == "FUNDING_CAPACITY"
    if kind == "BANK":
        check_status(await _classify(
            db_client, entry["id"], "BUSINESS_PAYMENT", expected_version=2,
            reason="Correct the confirmed classification after reopening",
        ), 200)
        assert Decimal((await _get(db_client, funding(2027)))["purchases"]["net"]) == 121
    elif variant == "LINKED_MANUAL":
        detached = check_status(await db_client.post(
            _owner_history(entry["id"], "unlink"),
            json={
                "expected_version": 1, "expected_movement_version": manual["version"] + 1,
                "reason": "Recheck the original association",
            },
        ), 200)
        assert detached["current"]["manual_movement_id"] is None
        assert Decimal((await _get(db_client, funding(2027)))["purchases"]["net"]) == 121
        check_status(await db_client.post(_owner_history(entry["id"], "link"), json={
            "expected_version": 2, "manual_movement_id": manual["id"],
            "expected_movement_version": manual["version"] + 2,
            "reason": "Reassociate the verified synthetic contribution",
        }), 200)
        relinked = await _get(db_client, funding(2027))
        assert relinked["items"][0]["overlaps"][0]["state"] == "stale"
        assert Decimal(relinked["purchases"]["net"]) == 121
    assert (await _get(db_client, snapshot_path))["worksheet"] == snapshot["worksheet"]


@pytest.mark.parametrize("kind", ["MANUAL", "BANK"])
async def test_restoring_contribution_facts_does_not_restore_stale_coverage(
    db_client: AsyncClient, statement_storage, kind,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    purchase = await _create_expense(
        db_client, **fields, paid_by="PRIVATE", reference="PRIVATE-001",
        expense_date="2026-02-14",
    )
    if kind == "MANUAL":
        target = await _manual(
            db_client, movement_date=purchase["expense_date"], amount="121",
            evidence="PRIVATE-001",
        )
    else:
        await _source(db_client, ALPHA, 10)
        day = purchase["expense_date"]
        row = Movement("Deposit", day, day, day, 121, 10, "PRIVATE-001")
        await _post_statement(db_client, Statement("Synthetic February", ALPHA, FEB, 10, (row,)))
        entry, = (await _get(db_client, ENTRIES))["entries"]
        details = check_status(
            await _classify(db_client, entry["id"], "OWNER_CONTRIBUTION"), 200,
        )
        target = {"id": entry["id"], "version": details["current"]["version"]}

    async def revise(*, previous_version, changed, reason):
        if kind == "MANUAL":
            response = await db_client.patch(f"{MOVEMENTS}/{target['id']}", json={
                "expected_version": previous_version, "movement_date": purchase["expense_date"],
                "direction": "CONTRIBUTION", "amount": "70" if changed else "121",
                "explanation": reason, "evidence": "PRIVATE-001", "reason": reason,
            })
        else:
            response = await _classify(
                db_client, target["id"], "BUSINESS_PAYMENT" if changed else "OWNER_CONTRIBUTION",
                expected_version=previous_version, reason=reason,
            )
        return check_status(response, 200)["current"]["version"]

    preview = await _get(db_client, funding())
    saved = check_status(await db_client.put(
        f"{funding()}/decisions", json=decision(preview, purchase, kind),
    ), 200)
    original, = saved["items"][0]["overlaps"]
    assert original["state"] == "resolved"
    assert Decimal(saved["purchases"]["net"]) == 0
    old_command = decision(saved, purchase, kind)

    changed_version = await revise(
        previous_version=target["version"], changed=True, reason="Correct synthetic facts",
    )
    changed = await _get(db_client, funding())
    assert Decimal(changed["purchases"]["covered"]) == 0
    restored_version = await revise(
        previous_version=changed_version, changed=False, reason="Restore verified facts",
    )
    restored = await _get(db_client, funding())
    pair, = restored["items"][0]["overlaps"]
    assert pair["target"]["version"] != original["target"]["version"]
    assert pair["state"] == "stale"
    assert Decimal(restored["purchases"]["covered"]) == 0
    assert Decimal(restored["purchases"]["net"]) == 121
    rejected = check_status(await db_client.put(
        f"{funding()}/decisions", json=old_command,
    ), 409)
    assert rejected["detail"]["code"] == "FUNDING_STALE"

    resaved = check_status(await db_client.put(
        f"{funding()}/decisions", json=decision(restored, purchase, kind),
    ), 200)
    assert resaved["items"][0]["overlaps"][0]["state"] == "resolved"
    assert Decimal(resaved["purchases"]["covered"]) == 121
    assert Decimal(resaved["purchases"]["net"]) == 0
    await revise(
        previous_version=restored_version, changed=False, reason="Clarify unchanged facts",
    )
    clarified = await _get(db_client, funding())
    assert clarified["items"][0]["overlaps"][0]["target"]["version"] == pair["target"]["version"]
    assert clarified["items"][0]["overlaps"][0]["state"] == "resolved"
    assert Decimal(clarified["purchases"]["net"]) == 0


async def test_bank_owner_alias_counts_once_and_reimbursement_cannot_cover(
    db_client: AsyncClient,
    statement_storage,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    await _source(db_client, ALPHA, 10, date="2026-02-01")
    await _post_statement(
        db_client,
        Statement(
            "Funding evidence",
            ALPHA,
            FEB,
            10,
            (
                Movement(
                    "Deposit", "2026-02-14", "2026-02-14", "2026-02-14", 121, 10, "Owner deposit"
                ),
                Movement(
                    "Reimb", "2026-02-18", "2026-02-18", "2026-02-18", -121, 131, "Reimbursement"
                ),
            ),
        ),
    )
    entries = {
        item["description"]: item["id"] for item in (await _get(db_client, ENTRIES))["entries"]
    }
    deposit = entries["Owner deposit"]
    reimbursement = entries["Reimbursement"]
    purchase = await _create_expense(
        db_client,
        **fields,
        paid_by="PRIVATE",
        expense_date="2026-02-14",
    )
    reimbursed = await _create_expense(
        db_client,
        **fields,
        paid_by="PRIVATE",
        expense_date="2026-02-18",
    )
    manual = await _manual(db_client, movement_date="2026-02-14", amount="121")
    check_status(
        await db_client.post(
            _owner_history(deposit, "link"),
            json={
                "expected_version": 0,
                "manual_movement_id": manual["id"],
                "expected_movement_version": manual["version"],
                "reason": "Same synthetic source",
            },
        ),
        200,
    )
    check_status(await _classify(db_client, reimbursement, "PRIVATE_REIMBURSEMENT"), 200)
    check_status(
        await db_client.post(
            f"{ENTRIES}/{reimbursement}/links",
            json={
                "expected_version": 0,
                "reason": "Synthetic reimbursement evidence",
                "targets": [{"kind": "PURCHASE", "id": reimbursed["id"]}],
            },
        ),
        200,
    )
    preview = await _get(db_client, funding())
    assert Decimal(preview["bank_contributions"]) == 0
    assert Decimal(preview["manual_contributions"]) == 121
    _, item = preview["items"]
    (overlap,) = item["overlaps"]
    assert overlap["code"] == "REIMBURSEMENT_LINK"
    assert overlap["allowed_actions"] == []
    rejected = decision(preview, reimbursed, "BANK_PAYMENT")
    error = check_status(await db_client.put(f"{funding()}/decisions", json=rejected), 409)
    assert error["detail"]["code"] == "FUNDING_ACTION_UNAVAILABLE"
    ledger = await _get(db_client, ENTRIES)
    saved = check_status(
        await db_client.put(
            f"{funding()}/decisions",
            json=decision(
                preview,
                purchase,
                "MANUAL",
            ),
        ),
        200,
    )
    assert Decimal(saved["purchases"]["net"]) == 121
    assert saved["purchases"]["unresolved_sources"] == 1
    assert await _get(db_client, ENTRIES) == ledger


async def test_legacy_exchange_basis_remains_unresolved(
    db_client: AsyncClient, admin_session_maker
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    source = await _create_expense(db_client, **fields, paid_by="PRIVATE")
    async with admin_session_maker() as session:
        await session.execute(
            update(Expense)
            .where(Expense.id == UUID(source["id"]))
            .values(
                currency="USD",
                exchange_rate=Decimal("1.2"),
            )
        )
        await session.commit()
    review = await _get(db_client, funding())
    (item,) = review["items"]
    assert item["source"]["base_currency"] is None
    assert Decimal(item["source"]["locked_base_gross"]) == 121
    assert item["net_amount"] is None
    assert review["purchases"]["unresolved_sources"] == 1


async def test_live_annual_rechecks_payer_year_deletion_and_missing_basis(
    db_client: AsyncClient, admin_session_maker, clock,
):
    clock[0] = datetime(2028, 2, 1, tzinfo=UTC)
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    bill = await _create_expense(
        db_client, **fields, paid_by="PRIVATE", expense_date="2026-10-12",
    )
    path = f"{EXPENSES}/{bill['id']}"
    payload = {**fields, "expense_date": "2026-10-12", "net_amount": "100", "vat_amount": "21"}
    def get_year(year):
        return f"/api/v1/book-years/{year}/preview"

    before = await _get(db_client, get_year(2026))
    before_equity = before["worksheet"]["balance_sheet"]["equity_check"]
    assert Decimal(before_equity["owner_contributions"]) == 121
    check_status(await db_client.put(path, json={**payload, "paid_by": "BUSINESS"}), 200)
    changed = await _get(db_client, get_year(2026))
    changed_equity = changed["worksheet"]["balance_sheet"]["equity_check"]
    assert Decimal(changed_equity["owner_contributions"]) == 0
    assert changed["basis_version"] != before["basis_version"]
    assert Decimal(changed["worksheet"]["balance_sheet"]["equity_check"]["native_profit"]) == -100

    check_status(await db_client.put(path, json={
        **payload, "paid_by": "PRIVATE", "expense_date": "2027-01-03",
    }), 200)
    assert Decimal((await _book(db_client))["equity_check"]["owner_contributions"]) == 0
    moved = await _get(db_client, get_year(2027))
    assert moved["worksheet"]["availability"] == "unavailable_year"
    moved_equity = moved["worksheet"]["balance_sheet"]["equity_check"]
    assert Decimal(moved_equity["owner_contributions"]) == 121

    async with admin_session_maker() as session:
        # Legacy foreign expense without the stored comparable currency basis.
        await session.execute(update(Expense).where(Expense.id == UUID(bill["id"])).values(
            currency="USD", exchange_rate=Decimal("1.2"),
        ))
        await session.commit()
    missing = await _get(db_client, get_year(2027))
    assert missing["worksheet"]["balance_sheet"]["equity_check"]["owner_contributions"] is None
    issue = next(row for row in missing["issues"] if row["code"] == "private_funding_basis_missing")
    assert issue["resolution"]["resource_id"] == bill["id"]
    assert issue["severity"] == "blocker"
    assert (await db_client.delete(path)).status_code == 204
    assert Decimal((await _book(db_client, 2027))["equity_check"]["owner_contributions"]) == 0


async def test_active_close_guards_a_future_covered_manual_target(
    db_client: AsyncClient, statement_storage, clock,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    purchase = await _create_expense(
        db_client, **fields, paid_by="PRIVATE", reference="MAPLE-001",
    )
    target = await _manual(
        db_client, movement_date="2027-01-02", amount="121", evidence="MAPLE-001",
    )
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "closing", "-90", "Synthetic closing equity"),
        _edit("vat_receivable", "closing", "21", "Synthetic VAT claim"),
        _edit("trade_creditors", "closing", "121", "Synthetic pending settlement"),
    ]
    check_status(await db_client.put(
        f"{ANNUAL}/2026/book-supplements", json=_command(sheet, edits),
    ), 200)
    endpoint = "/api/v1/book-years/2026"
    preview = await _get(db_client, f"{endpoint}/preview")
    blocked = next(row for row in preview["issues"] if row["code"] == "private_funding_overlap")
    assert blocked["resolution"]["resource_id"] == purchase["id"]
    resolve = decision(await _get(db_client, funding()), purchase, "MANUAL")
    check_status(await db_client.put(f"{funding()}/decisions", json=resolve), 200)
    ready = await _get(db_client, f"{endpoint}/preview")
    assert ready["ready"], ready["issues"]

    async def close(basis):
        return await db_client.post(f"{endpoint}/close", json={
            "command_id": str(uuid4()), "expected_version": 0, "expected_basis": basis,
        })

    stale = check_status(await close(preview["basis_version"]), 409)
    assert stale["detail"]["code"] == "basis_conflict"
    check_status(await close(ready["basis_version"]), 200)
    version_path = f"{endpoint}/versions/1"
    frozen = await _get(db_client, version_path)
    funding_at_close = await _get(db_client, funding())
    assert Decimal(funding_at_close["purchases"]["covered"]) == 121
    assert funding_at_close["later_conflicts"] == []
    assert (await _get(db_client, funding(2027)))["frozen_overlaps"] == []

    later_payment = Movement(
        "later", "2027-01-03", "2027-01-03", "2027-01-03", -121, 10, "Later reimbursement",
    )
    await _post_statement(db_client, Statement(
        "January Alpha", ALPHA, ("2027-01-01", "2027-01-31"), 10, (later_payment,),
    ))
    entry, = (await _get(db_client, ENTRIES))["entries"]
    check_status(await _classify(db_client, entry["id"], "PRIVATE_REIMBURSEMENT"), 200)
    check_status(await db_client.post(f"{ENTRIES}/{entry['id']}/links", json={
        "expected_version": 0, "reason": "Later synthetic bank evidence",
        "targets": [{"kind": "PURCHASE", "id": purchase["id"]}],
    }), 200)
    closed_review = await _get(db_client, funding())
    conflict, = closed_review["later_conflicts"]
    assert conflict["expense_id"] == purchase["id"] and conflict["bank_entry_id"] == entry["id"]
    assert conflict["code"] == "REIMBURSEMENT_LINK"
    assert Decimal(closed_review["purchases"]["covered"]) == 121
    assert (await _get(db_client, version_path))["worksheet"] == frozen["worksheet"]

    target_path = f"{MOVEMENTS}/{target['id']}"
    update_target = {
        "expected_version": target["version"], "movement_date": target["movement_date"],
        "amount": target["amount"], "direction": target["direction"], "reason": "Synthetic update",
        "explanation": "Clearer synthetic reference", "evidence": "MAPLE-001 verified",
    }
    rejected = check_status(
        await db_client.patch(target_path, json={**update_target, "amount": "73"}), 409,
    )
    assert rejected["detail"]["code"] == "BOOK_YEAR_CLOSED"
    clarified = check_status(await db_client.patch(target_path, json=update_target), 200)
    assert clarified["current"]["version"] == target["version"] + 1
    assert (await _get(db_client, version_path))["worksheet"] == frozen["worksheet"]
    assert Decimal((await _get(db_client, YEAR_TOTALS))["contributions"]) == 0

    check_status(await db_client.post(f"{endpoint}/reopen", json={
        "command_id": str(uuid4()), "expected_version": 1, "reason": "Correct the funding proof",
    }), 200)
    reopened_funding = await _get(db_client, funding())
    manual_pair = next(
        pair for pair in reopened_funding["items"][0]["overlaps"]
        if pair["target"]["kind"] == "MANUAL"
    )
    assert manual_pair["state"] == "stale"
    check_status(await db_client.patch(target_path, json={
        **update_target, "expected_version": clarified["current"]["version"], "amount": "73",
    }), 200)
    assert (await _get(db_client, version_path))["worksheet"] == frozen["worksheet"]


@pytest.mark.parametrize("amount", ["0", "121"])
@pytest.mark.parametrize("supplement_first", [False, True])
async def test_documented_owner_balance_conflicts_with_private_purchase(
    db_client: AsyncClient, amount, supplement_first,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    full_balance = _edit("owner_contributions", "period", amount, "Annual owner evidence")
    if supplement_first:
        sheet = await _book(db_client)
        check_status(
            await db_client.put(SUPPLEMENTS, json=_command(sheet, [full_balance])), 200,
        )

    purchase = await _create_expense(db_client, **fields, paid_by="PRIVATE", reference="MAPLE-001")
    sheet = await _book(db_client)
    cell = _cells(sheet, "period")["owner_contributions"]
    if supplement_first:
        assert cell["supplement_status"] == "needs_review"
        assert cell["supplement"]["source_reference"] == "Annual owner evidence"
        assert Decimal(cell["supplement"]["amount"]) == Decimal(amount)
        assert cell["supplemental_amount"] is None and cell["amount"] is None
        assert sheet["equity_check"]["owner_contributions"] is None
        assert (await _get(db_client, YEAR_TOTALS))["contributions"] is None
        issues = (await _get(db_client, f"{BOOK_YEAR}/preview"))["issues"]
        assert any(
            row["code"] == "book_input_needs_review" and row["severity"] == "blocker"
            and row["source"]["row_id"] == "owner_contributions"
            for row in issues
        )
    else:
        body = _command(sheet, [full_balance])
        for response in (
            await db_client.post(f"{SUPPLEMENTS}/preview", json=body),
            await db_client.put(SUPPLEMENTS, json=body),
        ):
            detail = check_status(response, 400)["detail"]
            assert detail["issues"] == [{
                "code": "native_evidence_conflict",
                "row_id": "owner_contributions",
                "position": "period",
            }]
        assert await _book(db_client) == sheet

    additional = _edit("owner_contributions", "period", "121", "MAPLE-001", mode="additional")
    body = _command(sheet, [additional])
    preview = check_status(await db_client.post(f"{SUPPLEMENTS}/preview", json=body), 200)
    assert _cells(preview, "period")["owner_contributions"]["supplement_status"] == "applied"
    check_status(await db_client.put(SUPPLEMENTS, json=body), 200)
    command = decision(await _get(db_client, funding()), purchase, "SUPPLEMENT")
    covered = check_status(await db_client.put(f"{funding()}/decisions", json=command), 200)
    assert Decimal(covered["purchases"]["covered"]) == 121
    assert Decimal(covered["purchases"]["net"]) == 0
    cell = _cells(await _book(db_client), "period")["owner_contributions"]
    assert cell["supplement_status"] == "applied" and Decimal(cell["amount"]) == 121


@pytest.mark.parametrize("kind", ["MANUAL", "BANK", "SUPPLEMENT"])
async def test_later_contribution_blocks_target_year_and_preserves_frozen_source(
    db_client: AsyncClient, statement_storage, clock, kind,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    purchase = await _create_expense(db_client, **fields, paid_by="PRIVATE", reference="MAPLE-001")
    edits = [
        _edit("capital", "closing", "31", "Closing owner equity"),
        _edit("vat_receivable", "closing", "21", "VAT receivable"),
    ]
    sheet = await _book(db_client)
    check_status(await db_client.put(SUPPLEMENTS, json=_command(sheet, edits)), 200)
    assert (await _close_year(db_client, 2026))["version"] == 1
    version_path = f"{VERSIONS}/1"
    original = await _get(db_client, version_path)
    target_book = "/api/v1/book-years/2027"
    target_supplements = f"{ANNUAL}/2027/book-supplements"
    clock[0] = datetime(2028, 1, 2, 10, tzinfo=UTC)

    async def set_supplement(reference):
        sheet = await _book(db_client, 2027)
        edit = _edit("owner_contributions", "period", "121", reference, mode="additional")
        check_status(await db_client.put(target_supplements, json=_command(sheet, [edit])), 200)

    before = await _get(db_client, f"{target_book}/preview")
    if kind == "MANUAL":
        target = await _manual(
            db_client, movement_date="2027-01-02", amount="121", evidence="MAPLE-001",
        )
    elif kind == "BANK":
        row = Movement("Deposit", "2027-01-02", "2027-01-02", "2027-01-02", 121, 10, "MAPLE-001")
        await _post_statement(db_client, Statement(
            "January Alpha", ALPHA, ("2027-01-01", "2027-01-31"), 10, (row,),
        ))
        entry, = (await _get(db_client, ENTRIES))["entries"]
        check_status(await _classify(db_client, entry["id"], "OWNER_CONTRIBUTION"), 200)
    else:
        await set_supplement("Unrelated annual references")
        assert (await _get(db_client, funding(2027)))["frozen_overlaps"] == []
        await set_supplement("MAPLE-001")

    (overlap,) = (await _get(db_client, funding(2027)))["frozen_overlaps"]
    assert overlap["source_year"] == 2026 and overlap["expense_id"] == purchase["id"]
    assert overlap["target"]["kind"] == kind and overlap["target"]["year"] == 2027
    assert Decimal(overlap["target"]["amount"]) == 121
    if kind == "MANUAL":
        assert overlap["target"]["id"] == target["id"]
    if kind == "BANK":
        assert overlap["target"]["bank_entry_id"] == entry["id"]
    frozen = await _get(db_client, funding())
    assert Decimal(frozen["purchases"]["net"]) == 121
    (later,) = frozen["later_conflicts"]
    assert later["target"] == overlap["target"]
    assert (await _get(db_client, version_path))["worksheet"] == original["worksheet"]

    blocked = await _get(db_client, f"{target_book}/preview")
    assert blocked["basis_version"] != before["basis_version"]
    (issue,) = [row for row in blocked["issues"] if row["code"] == "private_funding_overlap"]
    assert issue["severity"] == "blocker"
    assert issue["resolution"]["resource_id"] == overlap["target"]["id"]
    rejection = check_status(await db_client.post(f"{target_book}/close", json={
        "command_id": str(uuid4()), "expected_version": 0,
        "expected_basis": blocked["basis_version"],
    }), 409)
    assert rejection["detail"]["code"] == "book_close_not_ready"

    if kind == "MANUAL":
        check_status(await db_client.post(
            f"{BOOK_YEAR}/reopen", json=_reopen_command(1, "Review the later contribution"),
        ), 200)
        command = decision(await _get(db_client, funding()), purchase, "MANUAL")
        command["action"] = "separate_events"
        del command["covered_amount"]
        check_status(await db_client.put(f"{funding()}/decisions", json=command), 200)
        assert (await _close_year(db_client, 2026))["version"] == 2
        assert (await _get(db_client, funding()))["later_conflicts"] == []
        target_url = f"{MOVEMENTS}/{target['id']}"
        amend = {
            "expected_version": target["version"], "movement_date": target["movement_date"],
            "amount": target["amount"], "direction": target["direction"],
            "reason": "Correct evidence",
            "explanation": "Clarified synthetic evidence", "evidence": "MAPLE-001 verified",
        }
        revised = check_status(await db_client.patch(target_url, json=amend), 200)
        assert (await _get(db_client, funding()))["later_conflicts"] == []
        amend.update(expected_version=revised["current"]["version"], amount="122")
        revised = check_status(await db_client.patch(target_url, json=amend), 200)
        assert len((await _get(db_client, funding(2027)))["frozen_overlaps"]) == 1
        check_status(await db_client.post(f"{target_url}/void", json={
            "expected_version": revised["current"]["version"],
            "reason": "Withdraw the contribution",
        }), 200)
    elif kind == "BANK":
        check_status(
            await _classify(db_client, entry["id"], "UNCLASSIFIED", expected_version=1), 200,
        )
    else:
        await set_supplement("Corrected annual references")
    assert (await _get(db_client, funding()))["later_conflicts"] == []
    assert (await _get(db_client, funding(2027)))["frozen_overlaps"] == []
    assert not any(row["code"] == "private_funding_overlap"
                   for row in (await _get(db_client, f"{target_book}/preview"))["issues"])


async def test_frozen_funding_comparison_uses_accounting_facts(
    db_client: AsyncClient, statement_storage, clock,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    purchase = await _create_expense(db_client, **fields, paid_by="PRIVATE", reference="MAPLE-001")
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "closing", "31", "Closing owner equity"),
        _edit("vat_receivable", "closing", "21", "VAT receivable"),
    ]
    check_status(await db_client.put(SUPPLEMENTS, json=_command(sheet, edits)), 200)

    assert (await _close_year(db_client, 2026))["version"] == 1
    original = await _get(db_client, f"{VERSIONS}/1")
    check_status(await db_client.post(
        f"{BOOK_YEAR}/reopen", json=_reopen_command(1, "Review the same evidence"),
    ), 200)
    assert (await _close_year(db_client, 2026))["version"] == 2
    unchanged = await _get(db_client, f"{VERSIONS}/2/compare/1")
    assert unchanged["previous"]["basis_version"] != unchanged["current"]["basis_version"]
    assert unchanged["funding_sources_changed"] is False
    assert unchanged["previous_owner_funding"] == unchanged["current_owner_funding"]

    check_status(await db_client.post(
        f"{BOOK_YEAR}/reopen", json=_reopen_command(2, "Correct the purchase source"),
    ), 200)
    assert (await db_client.delete(f"{EXPENSES}/{purchase['id']}")).status_code == 204
    replacement = await _create_expense(
        db_client, **fields, paid_by="PRIVATE", reference=purchase["reference"],
    )
    assert replacement["id"] != purchase["id"]
    assert (await _close_year(db_client, 2026))["version"] == 3
    changed = await _get(db_client, f"{VERSIONS}/3/compare/2")
    assert changed["funding_sources_changed"] is True
    assert changed["previous_owner_funding"] == changed["current_owner_funding"]
    assert changed["changes"] == []
    assert (await _get(db_client, f"{VERSIONS}/1"))["worksheet"] == original["worksheet"]


async def test_legacy_funding_close_reads_reopens_and_compares(
    db_client: AsyncClient, statement_storage, clock, monkeypatch, runtime_session_maker,
):
    company_id, _ = await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    day = "2026-10-12"
    manual = await _manual(db_client, movement_date=day, amount="121")
    purchase = await _create_expense(
        db_client, **fields, paid_by="PRIVATE", expense_date=day, reference="MAPLE-001",
    )
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "closing", "31", "Closing owner equity"),
        _edit("vat_receivable", "closing", "21", "VAT receivable"),
    ]
    check_status(await db_client.put(SUPPLEMENTS, json=_command(sheet, edits)), 200)
    load = book_balance._load
    dump = FrozenBooks.model_dump

    async def load_legacy(*args, **kwargs):
        return await load(*args, **{**kwargs, "include_private_funding": False})

    def dump_legacy(snapshot, **kwargs):
        payload = dump(snapshot, **kwargs)
        balance = payload["worksheet"]["balance_sheet"]
        for field in ("private_funding", "legacy_funding_close", "legacy_owner_contributions"):
            del balance[field]
        return payload

    # Generate the old accounting projection and JSON shape before immutable storage.
    with monkeypatch.context() as legacy:
        legacy.setattr(book_balance, "_load", load_legacy)
        legacy.setattr(FrozenBooks, "model_dump", dump_legacy)
        assert (await _close_year(db_client, 2026))["version"] == 1

    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        identity = book_balance.identify_book_year(company_id, 2026)
        record = await book_close.read_version_record(session, identity, 1)
        assert "private_funding" not in record.payload["worksheet"]["balance_sheet"]
    first = await _get(db_client, f"{VERSIONS}/1")
    first_sheet = first["worksheet"]["balance_sheet"]
    assert first_sheet["private_funding"] is None
    assert Decimal(first_sheet["equity_check"]["owner_contributions"]) == 121
    legacy_view = await _get(db_client, funding())
    assert legacy_view["legacy_snapshot"] and legacy_view["closed"] and not legacy_view["items"]
    assert Decimal((await _get(db_client, YEAR_TOTALS))["contributions"]) == 121

    check_status(await db_client.post(
        f"{BOOK_YEAR}/reopen", json=_reopen_command(1, "Check the legacy private purchase"),
    ), 200)
    reopened = await _get(db_client, f"{BOOK_YEAR}/preview")
    assert reopened["ready"] is False
    reopened_sheet = reopened["worksheet"]["balance_sheet"]
    assert reopened_sheet["legacy_funding_close"] == 1
    assert Decimal(reopened_sheet["legacy_owner_contributions"]) == 121
    assert reopened_sheet["equity_check"]["owner_contributions"] is None
    assert any(issue["code"] == "private_funding_overlap" for issue in reopened["issues"])
    review = await _get(db_client, funding())
    command = decision(review, purchase, "MANUAL")
    assert command["target_id"] == manual["id"]
    check_status(await db_client.put(f"{funding()}/decisions", json=command), 200)
    assert (await _close_year(db_client, 2026))["version"] == 2
    result = await _get(db_client, f"{VERSIONS}/2/compare/1")
    assert result["previous_owner_funding"] is None and result["funding_sources_changed"]
    assert Decimal(result["current_owner_funding"]["purchases"]["covered"]) == 121
    assert Decimal((await _book(db_client))["equity_check"]["owner_contributions"]) == 121
    retained = await _get(db_client, f"{VERSIONS}/1")
    for field in ("worksheet", "at_close_evidence"):
        assert retained[field] == first[field]


@pytest.mark.parametrize("purchase_payer", ["PRIVATE", "BUSINESS"])
async def test_shared_year_private_purchase_and_company_payment_have_same_totals(
    db_client: AsyncClient, statement_storage, clock, purchase_payer,
):
    await _authenticate(db_client)
    fields = await purchase_fields(db_client)
    company_pays = purchase_payer == "BUSINESS"
    invoice_date = "2026-10-05"
    draft = check_status(await db_client.post("/api/v1/invoices", json={
        "customer_id": await _create_customer(db_client),
        "invoice_date": invoice_date,
        "tax_mode": "LINE",
        "amounts_include_vat": False,
        "lines": [{
            "name": "Synthetic services", "quantity": "1", "unit_price": "1000",
            "vat_rate_id": fields["vat_rate_id"],
        }],
    }), 201)
    invoice = check_status(await db_client.post(
        f"/api/v1/invoices/{draft['id']}/status", json={"status": "SENT"},
    ), 200)
    payment, = (await _pay(
        db_client, invoice["id"], "1210", payment_date=invoice_date,
    ))["items"]
    supplier = await _create_expense(
        db_client, **fields, paid_by="BUSINESS", expense_date="2026-10-06",
        reference="JUNIPER-001", net_amount="200", vat_amount="42",
    )
    reimbursed = await _create_expense(
        db_client, **fields, paid_by="BUSINESS", expense_date="2026-10-07", reference="PINE-001",
    )
    purchase = await _create_expense(
        db_client, **fields, paid_by=purchase_payer, expense_date="2026-10-12",
        reference="MAPLE-001",
    )
    trip = await _create_trip(
        db_client, trip_date="2026-10-14", one_way_distance_km="50", round_trip=True,
    )

    def movement(reference, day, amount, before, description):
        return Movement(reference, day, day, day, amount, before, description)

    account_a = await _source(db_client, ALPHA, 1000)
    account_b = await _source(db_client, BRAVO, 0)
    receipt_label = f"Paid {invoice['invoice_number']}"
    alpha = [
        movement("a-transfer", "2026-10-03", -300, 1000, "Internal out"),
        movement("payment", invoice_date, 1210, 700, receipt_label),
        movement("reimbursement", "2026-10-08", -130, 1910, "Reimbursement"),
        movement("excess", "2026-10-09", 9, 1780, "Return of excess"),
    ]
    bravo = [
        movement("b-transfer", "2026-10-03", 300, 0, "Internal in"),
        movement("supplier", "2026-10-06", -242, 300, "Paid JUNIPER-001"),
    ]
    if company_pays:
        alpha.extend([
            movement("owner", "2026-10-11", 121, 1789, "Capital contribution"),
            movement("maple", "2026-10-12", -121, 1910, "Paid MAPLE-001"),
        ])
    period = ("2026-01-01", "2026-12-31")
    posted = await _post_statement(
        db_client, Statement("Synthetic A", ALPHA, period, 1000, tuple(alpha)),
        Statement("Synthetic B", BRAVO, period, 0, tuple(bravo)),
    )
    assert posted["new_entries"] == len(alpha) + len(bravo)
    ledger = await _get(db_client, ENTRIES)
    assert {row["source_id"]: Decimal(row["balance"]) for row in ledger["balances"]} == {
        account_a: 1789, account_b: 58,
    }
    entries = {row["description"]: row["id"] for row in ledger["entries"]}

    async def classify(label, classification, **kwargs):
        return check_status(
            await _classify(db_client, entries[label], classification, **kwargs), 200,
        )

    async def link(label, kind, target):
        check_status(await db_client.post(f"{ENTRIES}/{entries[label]}/links", json={
            "expected_version": 0, "reason": "Trace the synthetic settlement",
            "targets": [{"kind": kind, "id": target["id"]}],
        }), 200)

    await classify(
        "Internal out", "INTERNAL_TRANSFER", counterpart_entry_id=entries["Internal in"],
        expected_counterpart_version=0,
    )
    await classify(receipt_label, "BUSINESS_PAYMENT")
    await link(receipt_label, "PAYMENT", payment)
    await classify("Paid JUNIPER-001", "BUSINESS_PAYMENT")
    await link("Paid JUNIPER-001", "PURCHASE", supplier)
    await classify("Reimbursement", "PRIVATE_REIMBURSEMENT")
    await link("Reimbursement", "PURCHASE", reimbursed)
    await classify("Return of excess", "REIMBURSEMENT_RETURN", reimbursement={
        "entry_id": entries["Reimbursement"], "version": 1,
    })
    if company_pays:
        await classify("Capital contribution", "OWNER_CONTRIBUTION")
        await classify("Paid MAPLE-001", "BUSINESS_PAYMENT")
        await link("Paid MAPLE-001", "PURCHASE", purchase)

    for quarter in (1, 2, 3, 4):
        vat = await _vat(db_client, quarter)
        assert (
            Decimal(vat["totals"]["output_vat_total"]["vat"]),
            Decimal(vat["boxes"]["box_5b"]["vat"]),
            Decimal(vat["totals"]["net_payable_or_refundable"]["vat"]),
        ) == ((210, 84, 126) if quarter == 4 else (0, 0, 0))

    sheet = await _book(db_client)
    edits = [
        _edit("capital", "opening", "1000", "Opening owner equity"),
        _edit("capital", "closing", "1721", "Closing owner equity"),
        _edit("vat_payable", "closing", "126", "VAT payable"),
    ]
    for position in ("opening", "closing"):
        edits.extend(
            _not_applicable(row, position)
            for row, amount in _cells(sheet, position).items()
            if amount["status"] == "unknown"
            and not any(edit["row_id"] == row and edit["position"] == position for edit in edits)
        )
    check_status(await db_client.put(SUPPLEMENTS, json=_command(sheet, edits)), 200)
    assert (await _close_year(db_client, 2026))["version"] == 1
    frozen = (await _get(db_client, f"{VERSIONS}/1"))["worksheet"]["balance_sheet"]
    assert Decimal(_cells(frozen, "closing")["bank"]["amount"]) == 1847
    equity = frozen["equity_check"]
    assert Decimal(equity["book_profit"]) == 575 and Decimal(equity["owner_contributions"]) == 146
    assert Decimal(frozen["closing_totals"]["liabilities"]) == 126
    assert Decimal(frozen["closing_totals"]["equity"]) == 1721
    for check in (equity, frozen["opening_totals"], frozen["closing_totals"]):
        assert Decimal(check["difference"]) == 0

    sources = frozen["private_funding"]
    assert Decimal(sources["bank_contributions"]) == (121 if company_pays else 0)
    assert Decimal(sources["purchases"]["net"]) == (0 if company_pays else 121)
    assert Decimal(sources["mileage"]["net"]) == 25
    assert [row["source"]["trip_id"] for row in sources["items"] if row["source"]["trip_id"]] == [
        trip["id"],
    ]
    assert [
        row["source"]["expense_id"] for row in sources["items"] if not row["source"]["trip_id"]
    ] == ([] if company_pays else [purchase["id"]])
    owner = await _get(db_client, YEAR_TOTALS)
    assert Decimal(owner["contributions"]) == 146
    assert [row["bank_entry_id"] for row in owner["items"]] == (
        [entries["Capital contribution"]] if company_pays else []
    )
