"""Pre-close reads and immutable history through the real owner API and runtime role."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_import_integration import IMPORTS, _upload
from test_bank_integration import _register_source
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    JAN,
    YEAR,
    Statement,
    _approve_csv,
    _camt,
    _confirm,
    _confirm_path,
    _csv,
    _new_import,
    _pdf,
    _plan,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import (
    _annual,
    _bank_statement,
    _book,
    _cells,
    _command,
    _common_annual_book_edits,
    _edit,
    _movement,
    _not_applicable,
    _seed_common_annual_books,
    _setup,
)
from test_expense_bookkeeping_integration import _create_expense
from test_income_tax_integration import _freeze_accounting_clock, _purchases, _read
from test_m12_refund_integration import _pay

from jai.api.book_years import book_close_clock
from jai.auth.deps import current_mfa_user
from jai.db import set_rls_company
from jai.main import app
from jai.models.bank_import import BankImport, BankImportRevision
from jai.models.book_year import BookCloseEvidenceRecord, BookCloseVersionRecord, BookYear
from jai.models.company import Company
from jai.schemas.book_year import BookCloseSubsequentEvidence
from jai.services import book_guard
from jai.services.reporting import book_close, income_tax_catalogue

pytestmark = pytest.mark.integration
_YEARS = "/api/v1/book-years"
_PREVIEW = f"{_YEARS}/2026/preview"
_VERSIONS = f"{_YEARS}/2026/versions"
_SUPPLEMENTS = "/api/v1/reports/income-tax/2026/book-supplements"
_EARLIEST = datetime(2026, 12, 31, 23, tzinfo=UTC)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    _freeze_accounting_clock(monkeypatch)
    current = [_EARLIEST]
    monkeypatch.setitem(app.dependency_overrides, book_close_clock, lambda: current[0])
    monkeypatch.setattr(book_guard, "current_time", lambda: current[0])
    return current


async def _complete_common(client: AsyncClient, *, use_type: str = "FULL_BUSINESS") -> dict:
    common = await _seed_common_annual_books(client, use_type=use_type)
    sheet = await _book(client)
    edits = _common_annual_book_edits(sheet, common["supplier"]["id"])
    _read(await client.put(_SUPPLEMENTS, json=_command(sheet, edits)))
    return common


async def _complete_flat_bank_year(client: AsyncClient, year: int) -> None:
    await _bank_statement(client, Statement(
        f"ESTABLISHED BANK {year}", ALPHA, (f"{year}-01-01", f"{year}-12-31"), 10,
    ))
    await _document_flat_bank_year(client, year, "10")


async def _document_flat_bank_year(
    client: AsyncClient, year: int, capital: str, bank_edits: list[dict] | None = None,
) -> None:
    sheet = await _book(client, year)
    edits = list(bank_edits or ())
    for position in ("opening", "closing"):
        cells = _cells(sheet, position)
        bank_is_documented = any(edit["position"] == position for edit in bank_edits or ())
        if cells["capital"]["can_edit"]:
            edits.append(_edit("capital", position, capital, f"EQUITY-{year}-{position}"))
        edits.extend(
            _not_applicable(row, position) for row, cell in cells.items()
            if row != "capital" and cell["can_edit"] and cell["status"] == "unknown"
            and not (bank_is_documented and row in {"bank", "other_current_debt"})
        )
    _read(await client.put(
        f"/api/v1/reports/income-tax/{year}/book-supplements", json=_command(sheet, edits),
    ))


def _issues(preview: dict, code: str) -> list[dict]:
    return [issue for issue in preview["issues"] if issue["code"] == code]


async def test_empty_concurrent_preview_and_history_leave_no_book_year(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    assert (await db_client.get(_PREVIEW)).status_code == 401
    company_id = UUID((await _setup(db_client))["company_id"])
    reads = await asyncio.gather(*(db_client.get(_PREVIEW) for _ in range(5)))
    previews = [_read(response) for response in reads]
    blank = previews[0]
    assert all(item == blank for item in previews)
    assert blank["state"] == "open" and not blank["ready"]
    assert blank["coverage"] == []
    closing = _cells(blank["worksheet"]["balance_sheet"], "closing")
    assert closing["bank"]["amount"] is None and closing["bank"]["status"] == "unknown"
    assert closing["equipment"]["amount"] == "0.00"
    assert _read(await db_client.get(_VERSIONS)) == {
        "book_year": blank["book_year"], "state": "open", "active_version": None,
        "latest_version": 0, "versions": [],
    }
    missing = _read(await db_client.get(f"{_VERSIONS}/1"), 404)
    assert missing == {
        "detail": {"code": "book_close_version_not_found", "year": 2026, "version": 1},
    }
    assert (await db_client.get(f"{_VERSIONS}/0")).status_code == 422
    assert (await db_client.get(f"{_YEARS}/1999/preview")).status_code == 422
    assert (await db_client.post(f"{_YEARS}/2026/close", json={})).status_code == 422
    assert (await db_client.post(f"{_YEARS}/2026/reopen", json={})).status_code == 422
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        assert not (await session.scalars(select(BookYear))).all()
        assert not (await session.scalars(select(BookCloseVersionRecord))).all()
    annual = await _book(db_client)
    assert annual["book_year"] == blank["book_year"]
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        assert (await session.scalars(select(BookYear))).one().id == UUID(annual["book_year"]["id"])


async def test_readiness_boundary_and_only_material_pending_imports(
    db_client: AsyncClient,
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    clock[0] = _EARLIEST - timedelta(microseconds=1)
    early = _read(await db_client.get(_PREVIEW))
    assert not early["ready"]
    assert early["earliest_close_at"] == "2027-01-01T00:00:00+01:00"
    assert [issue["code"] for issue in early["issues"] if issue["severity"] == "blocker"] == [
        "too_early",
    ]

    eligibility, = (group for group in early["issue_groups"] if group["kind"] == "eligibility")
    assert eligibility["blocker_count"] == 1
    assert early["issues"][eligibility["sources"][0]["issue_indices"][0]]["code"] == "too_early"

    clock[0] = _EARLIEST
    ready = _read(await db_client.get(_PREVIEW))
    assert ready["ready"] and ready["basis_version"] == early["basis_version"]
    sheet = ready["worksheet"]["balance_sheet"]
    assert sheet["closing_totals"]["assets"] == "1798.00"
    assert sheet["equity_check"]["equity_result"] == sheet["equity_check"]["book_profit"] == "88.00"
    assert sheet["equity_check"]["difference"] == "0.00"
    payout, = _issues(ready, "optional_business_link_missing")
    assert payout["severity"] == "notice" and payout["amount"] == "118.00"
    assert payout["source"]["bank_import_id"] == common["statement"]["import_id"]
    assert payout["source"]["bank_source_id"] == common["bank_id"]
    assert payout["resolution"]["resource_id"] == common["entries"]["118.00"]
    assert "filing_inputs_pending" in {issue["code"] for issue in ready["issues"]}
    assert {group["kind"] for group in ready["issue_groups"]} == {"filing", "optional_links"}
    assert all(group["blocker_count"] == 0 for group in ready["issue_groups"])
    optional, = (group for group in ready["issue_groups"] if group["kind"] == "optional_links")
    assert optional["count"] == optional["notice_count"] == 1
    assert ready["issues"][optional["sources"][0]["issue_indices"][0]] == payout
    coverage, = ready["coverage"]
    assert coverage["opening"]["signed_balance"] == "1000.00"
    assert coverage["closing"]["signed_balance"] == coverage["closing"]["asset_amount"] == "1198.00"
    assert coverage["closing"]["overdraft_amount"] == "0.00"
    assert coverage["periods"] == [{
        "start": YEAR[0], "end": YEAR[1], "status": "verified",
        "statement_id": common["statement"]["groups"][0]["statement_id"],
        "import_id": common["statement"]["import_id"],
        "review_version": common["statement"]["review_version"],
    }]

    unrelated_path = await _new_import(
        db_client, "xml", _camt(Statement("UNRELATED", BRAVO, YEAR, 0)),
    )
    pending = _read(await db_client.get(_PREVIEW))
    found, = _issues(pending, "pending_import")
    assert pending["ready"] and pending["basis_version"] == ready["basis_version"]
    assert found["severity"] == "notice"
    assert unrelated_path.endswith(found["resolution"]["resource_id"])
    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic books with no filing edition", "base_currency": "EUR",
        "country_code": "US",
    }))
    unsupported = _read(await db_client.get(_PREVIEW))
    assert unsupported["ready"] and unsupported["worksheet"]["edition"] is None
    edition_notice, = _issues(unsupported, "filing_edition_unavailable")
    assert edition_notice["severity"] == "notice"

    conflicting_path = await _new_import(
        db_client, "xml", _camt(Statement("CONFLICT", ALPHA, JAN, 1001)),
    )
    review = _read(await db_client.get(_PREVIEW))
    conflict, = _issues(review, "import_conflicts_with_books")
    assert not review["ready"] and review["basis_version"] != pending["basis_version"]
    assert conflict["severity"] == "blocker" and conflict["source"]["bank_source_id"] == common[
        "bank_id"
    ]
    assert conflicting_path.endswith(conflict["resolution"]["resource_id"])


async def test_foreign_pending_groups_leave_verified_eur_books_ready(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    await _source(db_client, BRAVO, 0)
    await _bank_statement(db_client, Statement("ESTABLISHED BANK B", BRAVO, YEAR, 0))
    ready = _read(await db_client.get(_PREVIEW))
    assert ready["ready"]

    foreign = _camt(Statement("FOREIGN JANUARY", ALPHA, JAN, 1001)).replace(b"EUR", b"USD")
    foreign_path = await _new_import(db_client, "xml", foreign)
    plan = await _plan(db_client, foreign_path)
    assert plan["state"] == "BLOCKED"
    assert "CURRENCY_MISMATCH" in {issue["code"] for issue in plan["groups"][0]["issues"]}
    denied = await _confirm(db_client, foreign_path, plan["review_version"])
    detail = _read(denied, 409)["detail"]
    assert any(
        issue["code"] == "CURRENCY_MISMATCH" for issue in detail["plan"]["groups"][0]["issues"]
    )

    # CAMT can still expose EUR at the group level when the booked money is USD.
    mixed = _camt(Statement(
        "FOREIGN MONEY WITH EUR ACCOUNT LABEL", ALPHA, ("2026-02-01", "2026-02-28"), 1100,
        (_movement("Processor payout", "2026-02-05", 119, 1100),),
    )).replace(b'Ccy="EUR"', b'Ccy="USD"')
    mixed_path = await _new_import(db_client, "xml", mixed)
    mixed_group, = _read(await db_client.get(f"{mixed_path}/preview"))["statements"]
    assert mixed_group["currency"] == "EUR"
    assert mixed_group["candidates"][0]["camt"]["currency"] == "USD"

    preview = _read(await db_client.get(_PREVIEW))
    assert preview["ready"] and preview["basis_version"] == ready["basis_version"]
    assert preview["coverage"] == ready["coverage"]
    pending = _issues(preview, "pending_import")
    assert {item["resolution"]["resource_id"] for item in pending} == {
        path.rsplit("/", 1)[-1] for path in (foreign_path, mixed_path)
    }
    assert all(
        item["severity"] == "notice" and item["source"]["bank_source_id"] == common["bank_id"]
        for item in pending
    )

    # An unrelated foreign group in the same file leaves the EUR conflict material.
    combined = _camt(
        Statement("FOREIGN BRAVO", BRAVO, JAN, 5),
        Statement("EUR ALPHA CONFLICT", ALPHA, JAN, 1001),
    )
    before_eur, eur_and_end = combined.split(b"</Stmt>", 1)
    grouped_path = await _new_import(
        db_client, "xml", before_eur.replace(b"EUR", b"USD") + b"</Stmt>" + eur_and_end,
    )
    blocked = _read(await db_client.get(_PREVIEW))
    assert not blocked["ready"]
    conflict, = _issues(blocked, "import_conflicts_with_books")
    assert conflict["severity"] == "blocker"
    assert conflict["source"]["bank_source_id"] == common["bank_id"]
    assert grouped_path.endswith(conflict["resolution"]["resource_id"])


async def test_foreign_pending_does_not_supply_missing_eur_coverage(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 10)
    await _bank_statement(db_client, Statement("ESTABLISHED EUR JANUARY", ALPHA, JAN, 10))
    remaining = ("2026-02-01", YEAR[1])
    foreign_path = await _new_import(db_client, "xml", _camt(Statement(
        "FOREIGN REMAINDER", ALPHA, remaining, 10,
    )).replace(b"EUR", b"USD"))
    preview = _read(await db_client.get(_PREVIEW))
    assert not preview["ready"]
    pending, = _issues(preview, "pending_import")
    assert foreign_path.endswith(pending["resolution"]["resource_id"])
    assert not _issues(preview, "import_needed_for_books")
    gap, = _issues(preview, "bank_coverage_gap")
    assert gap["source"]["bank_source_id"] == source_id
    assert (gap["period_start"], gap["period_end"]) == remaining

    euro_path = await _new_import(db_client, "xml", _camt(Statement(
        "EUR REMAINDER", ALPHA, remaining, 10,
    )))
    euro = _read(await db_client.get(_PREVIEW))
    needed, = _issues(euro, "import_needed_for_books")
    assert euro_path.endswith(needed["resolution"]["resource_id"])
    assert (needed["period_start"], needed["period_end"]) == remaining
    assert euro["coverage"] == preview["coverage"]


@pytest.mark.parametrize("complete_coverage", [True, False], ids=["verified", "gap"])
async def test_selected_upload_source_does_not_assign_a_different_iban_to_books(
    db_client: AsyncClient, clock: list[datetime], complete_coverage: bool,
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 10)
    if complete_coverage:
        await _complete_flat_bank_year(db_client, 2026)
        reported_period = JAN
    else:
        await _bank_statement(db_client, Statement("ESTABLISHED JANUARY", ALPHA, JAN, 10))
        reported_period = ("2026-02-01", YEAR[1])
    ready = _read(await db_client.get(_PREVIEW))
    assert ready["ready"] is complete_coverage

    uploaded = _read(await _upload(
        db_client, source_id, filename="different-account.xml", content_type="application/xml",
        content=_camt(Statement("DIFFERENT IBAN", BRAVO, reported_period, 25)),
    ))["item"]
    path = f"{IMPORTS}/{uploaded['id']}"
    parsed, = _read(await db_client.get(f"{path}/preview"))["statements"]
    assert uploaded["source_id"] == source_id
    assert parsed["account_identifier"] == BRAVO and parsed["source_id"] is None
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED"
    assert "SOURCE_REQUIRED" in {issue["code"] for issue in plan["groups"][0]["issues"]}

    result = _read(await db_client.get(_PREVIEW))
    pending, = _issues(result, "pending_import")
    assert pending["severity"] == "notice"
    assert pending["resolution"]["resource_id"] == uploaded["id"]
    assert pending["source"]["bank_source_id"] is None
    assert result["ready"] == ready["ready"] and result["coverage"] == ready["coverage"]
    assert result["basis_version"] == ready["basis_version"]
    assert not _issues(result, "import_conflicts_with_books")
    assert not _issues(result, "import_needed_for_books")

    balance = 25 if complete_coverage else 10
    same = await _new_import(db_client, "xml", _camt(Statement(
        "ACTUAL BOOK ACCOUNT", ALPHA, reported_period, balance,
    )))
    result = _read(await db_client.get(_PREVIEW))
    code = "import_conflicts_with_books" if complete_coverage else "import_needed_for_books"
    material, = _issues(result, code)
    assert material["severity"] == "blocker" and material["source"]["bank_source_id"] == source_id
    assert same.endswith(material["resolution"]["resource_id"])
    assert not result["ready"]


async def test_mixed_camt_conflict_follows_registered_original_instead_of_upload_source(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    selected = await _source(db_client, ALPHA, 10)
    original = await _source(db_client, BRAVO, 0)
    await _bank_statement(db_client, Statement("ESTABLISHED ORIGINAL", BRAVO, YEAR, 0))
    await _complete_flat_bank_year(db_client, 2026)
    assert _read(await db_client.get(_PREVIEW))["ready"]

    uploaded = _read(await _upload(
        db_client, selected, filename="mixed-accounts.xml", content_type="application/xml",
        content=_camt(
            Statement("UNREGISTERED GROUP", "NL15TEST0000000003", JAN, 5),
            Statement("REGISTERED GROUP", BRAVO, JAN, 1),
        ),
    ))["item"]
    path = f"{IMPORTS}/{uploaded['id']}"
    unknown, known = _read(await db_client.get(f"{path}/preview"))["statements"]
    assert unknown["source_id"] is None and known["source_id"] == original
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED"
    assert "SOURCE_REQUIRED" in {issue["code"] for issue in plan["groups"][0]["issues"]}

    result = _read(await db_client.get(_PREVIEW))
    conflict, = _issues(result, "import_conflicts_with_books")
    assert not result["ready"] and conflict["severity"] == "blocker"
    assert conflict["source"]["bank_source_id"] == original
    assert conflict["resolution"]["resource_id"] == uploaded["id"]


async def test_reader_preserves_one_snapshot_and_pending_coverage_has_a_target(
    db_client: AsyncClient,
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 10)
    await _bank_statement(db_client, Statement("JAN", ALPHA, JAN, 10))
    arrived, release = asyncio.Event(), asyncio.Event()
    real_evaluate = book_close.evaluate_bank

    async def pause(*args, **kwargs):
        arrived.set()
        await asyncio.wait_for(release.wait(), 10)
        return await real_evaluate(*args, **kwargs)

    monkeypatch.setattr(book_close, "evaluate_bank", pause)
    pending_preview = asyncio.create_task(db_client.get(_PREVIEW))
    try:
        await asyncio.wait_for(arrived.wait(), 10)
        pending_path = await _new_import(
            db_client, "xml", _camt(Statement("FEB-DEC", ALPHA, ("2026-02-01", YEAR[1]), 10)),
        )
    finally:
        release.set()
    coherent = _read(await pending_preview)
    assert not _issues(coherent, "import_needed_for_books")
    gap, = _issues(coherent, "bank_coverage_gap")
    assert gap["period_start"] == "2026-02-01" and gap["period_end"] == YEAR[1]
    assert gap["resolution"]["resource_id"] == source_id
    fresh = _read(await db_client.get(_PREVIEW))
    needed, = _issues(fresh, "import_needed_for_books")
    assert needed["severity"] == "blocker" and pending_path.endswith(
        needed["resolution"]["resource_id"],
    )
    assert needed["source"]["bank_source_id"] == source_id


async def test_annual_csv_conflicting_with_booked_february_blocks_despite_equal_cutoffs(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    source_id = common["bank_id"]
    deposit = _movement("Owner contribution", "2026-01-05", 100, 1000)
    payout = _movement("Processor payout", "2026-02-05", 118, 1100)
    drawing = _movement("Owner drawing", "2026-10-01", -20, 1218)
    await _bank_statement(db_client, Statement(
        "FEB", ALPHA, ("2026-02-01", "2026-02-28"), 1100, (payout,),
    ))
    ready = _read(await db_client.get(_PREVIEW))
    assert ready["ready"]

    corroborating = await _new_import(db_client, "csv", _csv((deposit, payout, drawing)))
    unmapped = _read(await db_client.get(_PREVIEW))
    assert unmapped["ready"] and unmapped["basis_version"] == ready["basis_version"]
    await _approve_csv(db_client, corroborating, source_id)
    assert (await _plan(db_client, corroborating))["state"] == "READY"
    only_notice = _read(await db_client.get(_PREVIEW))
    assert only_notice["ready"] and only_notice["basis_version"] == ready["basis_version"]
    notice, = _issues(only_notice, "pending_import")
    assert corroborating.endswith(notice["resolution"]["resource_id"])

    uncertain = await _new_import(db_client, "csv", _csv((
        deposit, replace(payout, description="Other source wording"), drawing,
    )))
    await _approve_csv(db_client, uncertain, source_id)
    assert (await _plan(db_client, uncertain))["state"] == "REVIEW_REQUIRED"
    only_notices = _read(await db_client.get(_PREVIEW))
    assert only_notices["ready"] and only_notices["basis_version"] == ready["basis_version"]
    assert uncertain.rsplit("/", 1)[-1] in {
        issue["resolution"]["resource_id"] for issue in _issues(only_notices, "pending_import")
    }

    conflicting = await _new_import(db_client, "csv", _csv((
        deposit, replace(payout, amount=119), replace(drawing, amount=-21, before=1219),
    )))
    approved, = (await _approve_csv(db_client, conflicting, source_id))["statements"]
    assert approved["account_identifier"] is None and approved["source_id"] == source_id
    assert approved["csv"]["mapping_confirmed"]
    plan = await _plan(db_client, conflicting)
    group, = plan["groups"]
    assert plan["state"] == "BLOCKED"
    assert (group["opening_balance"], group["closing_balance"]) == ("1000.00", "1198.00")
    issue, = group["issues"]
    assert issue["code"] == "BALANCE_CHAIN_CONFLICT"

    blocked = _read(await db_client.get(_PREVIEW))
    assert not blocked["ready"] and blocked["basis_version"] != ready["basis_version"]
    blocker, = _issues(blocked, "import_conflicts_with_books")
    assert blocker["severity"] == "blocker" and blocker["source"]["bank_source_id"] == source_id
    assert conflicting.endswith(blocker["resolution"]["resource_id"])
    assert await _plan(db_client, conflicting) == plan
    assert _read(await db_client.get(_PREVIEW)) == blocked


async def test_conflicting_bookings_after_the_year_do_not_block_the_prior_year(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    drawing = _movement("Owner drawing", "2026-10-01", -20, 1218)
    next_credit = _movement("Next credit", "2027-01-03", 100, 1198)
    next_debit = _movement("Next debit", "2027-01-15", -100, 1298)
    await _bank_statement(db_client, Statement(
        "NEXT YEAR", ALPHA, ("2027-01-01", "2027-01-31"), 1198, (next_credit, next_debit),
    ))
    ready = _read(await db_client.get(_PREVIEW))
    assert ready["ready"]

    incoming = await _new_import(db_client, "csv", _csv((
        drawing, replace(next_credit, amount=101), replace(next_debit, amount=-101, before=1299),
    )))
    await _approve_csv(
        db_client, incoming, common["bank_id"], period=("2026-10-01", "2027-01-31"),
    )
    plan = await _plan(db_client, incoming)
    issue, = plan["groups"][0]["issues"]
    assert plan["state"] == "BLOCKED" and issue["code"] == "BALANCE_CHAIN_CONFLICT"

    prior = _read(await db_client.get(_PREVIEW))
    assert prior["ready"] and prior["basis_version"] == ready["basis_version"]
    notice, = _issues(prior, "pending_import")
    assert incoming.endswith(notice["resolution"]["resource_id"])
    current = _read(await db_client.get(f"{_YEARS}/2027/preview"))
    conflict, = _issues(current, "import_conflicts_with_books")
    assert incoming.endswith(conflict["resolution"]["resource_id"])


@pytest.mark.parametrize("change", ("amount", "booking-year", "missing-booking"))
async def test_stable_bank_conflict_is_scoped_by_booking_evidence(
    db_client: AsyncClient, clock: list[datetime], change: str,
) -> None:
    common = await _complete_common(db_client)
    drawing = _movement("Owner drawing", "2026-10-01", -20, 1218)
    credit = replace(
        _movement("Next credit", "2027-01-03", 100, 1198),
        value="2026-12-30", activity="2026-12-29",
    )
    debit = _movement("Next debit", "2027-01-15", -100, 1298)
    period = ("2026-10-01", "2027-01-31")
    accepted = Statement("ORIGINAL CROSS YEAR", ALPHA, period, 1218, (drawing, credit, debit))
    await _bank_statement(db_client, accepted)
    before = _read(await db_client.get(_PREVIEW))
    assert before["ready"] and before["coverage"][0]["closing"]["signed_balance"] == "1198.00"
    next_preview = f"{_YEARS}/2027/preview"
    next_before = _read(await db_client.get(next_preview))
    assert not _issues(next_before, "import_conflicts_with_books")

    if change == "booking-year":
        proposal = replace(
            accepted, ref="CHANGED BOOKING", period=(period[0], YEAR[1]),
            rows=(
                drawing, replace(credit, booking="2026-12-28"),
                replace(debit, booking="2026-12-31"),
            ),
        )
    else:
        proposal = replace(
            accepted, ref="CHANGED AMOUNT",
            rows=(drawing, replace(credit, amount=101), replace(debit, amount=-101, before=1299)),
        )
    content = _camt(proposal)
    if change == "missing-booking":
        content = content.replace(b"<BookgDt><Dt>2027-01-03</Dt></BookgDt>", b"")
    incoming = await _new_import(db_client, "xml", content)
    plan = await _plan(db_client, incoming)
    group, = plan["groups"]
    assert plan["state"] == "BLOCKED" and group["closing_balance"] == "1198.00"
    rejected = _read(await _confirm(db_client, incoming, plan["review_version"]), 409)
    codes = {issue["code"] for issue in group["issues"]}
    if change == "missing-booking":
        assert "UNRESOLVED_DATE" in codes
        assert rejected["detail"]["code"] == "BANK_IMPORT_POSTING_BLOCKED"
        preview = _read(await db_client.get(f"{incoming}/preview"))
        candidate, = [
            row for row in preview["statements"][0]["candidates"]
            if row["description"] == credit.description
        ]
        assert candidate["booking_date"] is None
        assert candidate["value_date"] == credit.value
        assert candidate["transaction_date"] == credit.activity
    else:
        assert codes == {"BANK_IDENTITY_CONFLICT"}
        assert rejected["detail"]["code"] == "BANK_IMPORT_IDENTITY_CONFLICT"

    prior = _read(await db_client.get(_PREVIEW))
    assert prior["coverage"][0]["closing"]["signed_balance"] == "1198.00"
    if change == "booking-year":
        assert not prior["ready"] and prior["basis_version"] != before["basis_version"]
        prior_issue, = _issues(prior, "import_conflicts_with_books")
        assert (prior_issue["period_start"], prior_issue["period_end"]) == (
            "2026-12-28", "2026-12-31",
        )
    else:
        assert prior["ready"] and prior["basis_version"] == before["basis_version"]
        prior_issue, = _issues(prior, "pending_import")
        assert prior_issue["severity"] == "notice"
    assert incoming.endswith(prior_issue["resolution"]["resource_id"])
    current = _read(await db_client.get(next_preview))
    assert not current["ready"] and current["basis_version"] != next_before["basis_version"]
    conflict, = _issues(current, "import_conflicts_with_books")
    assert conflict["source"]["bank_source_id"] == common["bank_id"]
    assert (conflict["period_start"], conflict["period_end"]) == ("2027-01-03", "2027-01-15")
    assert incoming.endswith(conflict["resolution"]["resource_id"])
    if change == "missing-booking":
        cutoff, = _issues(current, "bank_cutoff_unresolved")
        assert cutoff["source"]["id"] == candidate["id"]
        assert incoming.endswith(cutoff["resolution"]["resource_id"])


@pytest.mark.parametrize("position", ("opening", "closing"))
async def test_documented_bank_boundary_preserves_uncovered_calendar_interval(
    db_client: AsyncClient, clock: list[datetime], position: str,
) -> None:
    await _setup(db_client)
    rest_of_year = ("2026-02-01", YEAR[1])
    recorded, absent = (rest_of_year, JAN) if position == "opening" else (JAN, rest_of_year)
    source_id = await _source(db_client, ALPHA, 10, date=recorded[0])
    await _bank_statement(db_client, Statement("BANK PERIOD", ALPHA, recorded, 10))
    sheet = await _book(db_client)
    reference = "DOCUMENTED-BALANCE-ONLY"
    edits = [{
        "row_id": "bank", "position": position, "decision": {
            "kind": "bank_amount", "mode": "documented_balance",
            "basis": "Balance reported at the cut-off only, without any booking evidence",
            "source_reference": reference,
            "bank_allocations": [{"source_id": source_id, "amount": "10.00"}],
        },
    }]
    for boundary in ("opening", "closing"):
        edits.append(_edit("capital", boundary, "10.00", f"SYNTHETIC-EQUITY-{boundary}"))
        edits.extend(
            _not_applicable(row, boundary)
            for row, cell in _cells(sheet, boundary).items()
            if row not in {"bank", "capital"} and cell["status"] == "unknown"
            and (row != "other_current_debt" or boundary != position)
        )
    _read(await db_client.put(_SUPPLEMENTS, json=_command(sheet, edits)))
    preview = _read(await db_client.get(_PREVIEW))
    sheet = preview["worksheet"]["balance_sheet"]
    assert sheet["opening_totals"]["difference"] == sheet["closing_totals"]["difference"] == "0.00"
    assert sheet["equity_check"]["difference"] == "0.00"
    coverage, = preview["coverage"]
    cutoff = coverage[position]
    assert cutoff["status"] == "documented" and cutoff["signed_balance"] == "10.00"
    proof, = [item for item in cutoff["evidence"] if item["kind"] == "book_supplement"]
    assert proof["source_id"] == reference and proof["amount"] == "10.00"
    assert proof["period_start"] is proof["period_end"] is None
    assert [(item["start"], item["end"], item["status"]) for item in coverage["periods"]] == [
        (*period, "verified" if period == recorded else "unresolved")
        for period in (JAN, rest_of_year)
    ]
    gap, = _issues(preview, "bank_coverage_gap")
    assert (gap["period_start"], gap["period_end"]) == absent
    assert gap["resolution"]["resource_id"] == source_id
    assert not preview["ready"]
    assert [issue["code"] for issue in preview["issues"] if issue["severity"] == "blocker"] == [
        "bank_coverage_gap",
    ]

    await _bank_statement(db_client, Statement("EXPLICIT GAP EVIDENCE", ALPHA, absent, 10))
    resolved = _read(await db_client.get(_PREVIEW))
    assert resolved["ready"] and not _issues(resolved, "bank_coverage_gap")
    assert {period["status"] for period in resolved["coverage"][0]["periods"]} == {"verified"}


async def test_verified_coverage_begins_at_confirmed_new_account_opening(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _complete_common(db_client)
    source_id = await _source(db_client, BRAVO, 0, date="2026-03-01")
    _read(await db_client.post(_confirm_path(source_id), json={
        "expected_version": 1, "opening_date": "2026-03-01", "account_opened_on": "2026-03-01",
        "balance": "0.00", "reason": "Confirmed from the bank's opening record.",
    }))
    await _bank_statement(db_client, Statement("AFTER OPENING", BRAVO, ("2026-03-01", YEAR[1]), 0))
    preview = _read(await db_client.get(_PREVIEW))
    assert preview["ready"] and not _issues(preview, "bank_coverage_gap")
    coverage, = [item for item in preview["coverage"] if item["source_id"] == source_id]
    assert coverage["opening"]["status"] == "not_yet_open"
    period, = coverage["periods"]
    assert (period["start"], period["end"], period["status"]) == ("2026-03-01", YEAR[1], "verified")


async def _open_new_january_account(client: AsyncClient, opened_on: str = "2027-01-01") -> str:
    source_id = (await _register_source(client, {"label": BRAVO, "iban": BRAVO}))["id"]
    _read(await client.post(_confirm_path(source_id), json={
        "expected_version": 0, "opening_date": opened_on,
        "account_opened_on": opened_on, "balance": "5.00",
    }))
    return source_id


async def test_matching_new_january_account_preserves_prior_year_basis_and_snapshot(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    source_id = await _open_new_january_account(db_client)
    clock[0] = datetime(2027, 2, 3, 11, tzinfo=UTC)
    before = _read(await db_client.get(_PREVIEW))
    assert before["ready"]
    account, = [item for item in before["coverage"] if item["source_id"] == source_id]
    assert account["opening"]["status"] == account["closing"]["status"] == "not_yet_open"
    assert account["periods"] == []

    path = await _new_import(db_client, "xml", _camt(Statement(
        "MATCHING NEW JANUARY ACCOUNT", BRAVO, ("2027-01-01", "2027-01-31"), 5,
    )))
    plan = await _plan(db_client, path)
    assert plan["state"] == "READY" and not plan["groups"][0]["issues"]
    pending = _read(await db_client.get(_PREVIEW))
    notice, = _issues(pending, "pending_import")
    assert notice["severity"] == "notice" and path.endswith(notice["resolution"]["resource_id"])
    assert pending["ready"]
    assert [pending[key] for key in ("basis_version", "coverage", "worksheet")] == [
        before[key] for key in ("basis_version", "coverage", "worksheet")
    ]

    async with runtime_session_maker() as session:
        sealed = await book_close.capture_book_close(
            session, company_id, 2026, actor_id, now=clock[0],
        )
        await session.commit()
    assert sealed.basis_version == before["basis_version"]
    detail_url = f"{_VERSIONS}/{sealed.version}"
    frozen = _read(await db_client.get(detail_url))
    assert frozen["coverage"] == before["coverage"] and frozen["subsequent_evidence"] == []

    confirmed = _read(await _confirm(db_client, path, plan["review_version"]))
    assert confirmed["new_entries"] == confirmed["linked_entries"] == 0
    assert _read(await db_client.get(detail_url)) == frozen
    closed = _read(await db_client.get(_PREVIEW))
    assert closed["basis_version"] == before["basis_version"]
    assert closed["coverage"] == frozen["coverage"] and closed["worksheet"] == frozen["worksheet"]


@pytest.mark.parametrize(
    ("opened_on", "period", "balance", "plan_issue", "prior_affected", "current_affected"),
    [
        pytest.param(
            "2027-01-01", ("2027-01-01", "2027-01-31"), 6, "BALANCE_CHAIN_CONFLICT",
            None, ("2027-01-01", "2027-01-31"), id="new-account-opening-amount",
        ),
        pytest.param(
            None, ("2027-01-01", "2027-01-31"), 11, "BALANCE_CHAIN_CONFLICT",
            ("2027-01-01", "2027-01-01"), ("2027-01-01", "2027-01-31"),
            id="continuing-account-cutoff",
        ),
        pytest.param(
            "2027-01-02", ("2027-01-01", "2027-01-31"), 5, "ACCOUNT_OPENING_DATE_CONFLICT",
            None, ("2027-01-01", "2027-01-31"), id="coverage-before-opening-in-new-year",
        ),
        pytest.param(
            "2027-01-01", ("2026-12-01", "2027-01-31"), 5, "ACCOUNT_OPENING_DATE_CONFLICT",
            ("2026-12-01", "2026-12-31"), ("2027-01-01", "2027-01-31"),
            id="coverage-claims-prior-year-activity",
        ),
    ],
)
async def test_pending_bank_conflict_at_new_year_depends_on_actual_opening(
    db_client: AsyncClient,
    clock: list[datetime],
    opened_on: str | None,
    period: tuple[str, str],
    balance: int,
    plan_issue: str,
    prior_affected: tuple[str, str] | None,
    current_affected: tuple[str, str],
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    iban = ALPHA
    if opened_on is not None:
        iban = BRAVO
        source_id = await _open_new_january_account(db_client, opened_on)
    clock[0] = datetime(2027, 2, 3, 11, tzinfo=UTC)
    before = _read(await db_client.get(_PREVIEW))
    assert before["ready"]

    statement = Statement("NEW YEAR REVIEW", iban, period, balance)
    path = await _new_import(db_client, "xml", _camt(statement))
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED"
    assert [issue["code"] for issue in plan["groups"][0]["issues"]] == [plan_issue]

    prior = _read(await db_client.get(_PREVIEW))
    assert prior["ready"] is (prior_affected is None)
    assert (prior["basis_version"] == before["basis_version"]) is (prior_affected is None)
    assert prior["coverage"] == before["coverage"] and prior["worksheet"] == before["worksheet"]
    if prior_affected is None:
        assert not _issues(prior, "import_conflicts_with_books")
        notice, = _issues(prior, "pending_import")
        assert notice["severity"] == "notice" and path.endswith(notice["resolution"]["resource_id"])
    else:
        prior_issue, = _issues(prior, "import_conflicts_with_books")
        assert (prior_issue["period_start"], prior_issue["period_end"]) == prior_affected
        assert prior_issue["year"] == 2026 and prior_issue["severity"] == "blocker"
        assert prior_issue["source"]["bank_source_id"] == source_id
        assert path.endswith(prior_issue["resolution"]["resource_id"])

    current = _read(await db_client.get(f"{_YEARS}/2027/preview"))
    current_issue, = _issues(current, "import_conflicts_with_books")
    assert (current_issue["period_start"], current_issue["period_end"]) == current_affected
    assert current_issue["year"] == 2027 and current_issue["severity"] == "blocker"
    assert current_issue["source"]["bank_source_id"] == source_id
    assert path.endswith(current_issue["resolution"]["resource_id"])


async def test_january_file_for_new_account_still_flags_an_explicit_prior_year_booking(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    source_id = await _open_new_january_account(db_client)
    clock[0] = datetime(2027, 2, 3, 11, tzinfo=UTC)
    assert _read(await db_client.get(_PREVIEW))["ready"]

    statement = Statement(
        "JANUARY WITH DECEMBER BOOKING", BRAVO, ("2027-01-01", "2027-01-31"), 5,
        (_movement("Claimed December activity", "2026-12-30", 1, 5),),
    )
    path = await _new_import(db_client, "xml", _camt(statement))
    group, = _read(await db_client.get(f"{path}/preview"))["statements"]
    assert group["coverage_start"] == "2027-01-01"
    assert "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE" in {
        issue["code"] for issue in group["diagnostics"]
    }
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED"
    prior = _read(await db_client.get(_PREVIEW))
    assert not prior["ready"]
    conflict, = _issues(prior, "import_conflicts_with_books")
    assert conflict["period_start"] == conflict["period_end"] == "2026-12-30"
    assert conflict["source"]["bank_source_id"] == source_id
    assert path.endswith(conflict["resolution"]["resource_id"])


async def test_proven_account_closure_caps_coverage_and_freezes_the_certificate(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    source_id = await _source(db_client, ALPHA, 0)
    replacement_id = (await _register_source(db_client, {
        "label": "Synthetic replacement", "iban": BRAVO, "replaces_source_id": source_id,
    }))["id"]
    _read(await db_client.post(_confirm_path(replacement_id), json={
        "expected_version": 0, "opening_date": "2026-04-01", "account_opened_on": "2026-04-01",
        "balance": "0.00",
    }))
    final = await _bank_statement(db_client, Statement(
        "FINAL ORIGINAL", ALPHA, (YEAR[0], "2026-03-31"), 0,
    ))
    await _bank_statement(db_client, Statement("REPLACEMENT", BRAVO, ("2026-04-01", YEAR[1]), 0))
    await _document_flat_bank_year(db_client, 2026, "0.00", [{
        "row_id": "bank", "position": "closing", "decision": {
            "kind": "bank_amount", "mode": "documented_balance", "basis": "Bank balance letter",
            "source_reference": "2026-SYNTHETIC-ZERO",
            "bank_allocations": [{"source_id": source_id, "amount": "0.00"}],
        },
    }])
    preview = _read(await db_client.get(_PREVIEW))
    gap, = [issue for issue in preview["issues"] if issue["severity"] == "blocker"]
    assert gap["code"] == "bank_coverage_gap"
    assert (gap["period_start"], gap["period_end"]) == ("2026-04-01", YEAR[1])
    assert gap["resolution"]["bank_source_id"] == source_id

    closure = {"closed_on": "2026-03-31", "source_reference": "Synthetic certificate A-123"}
    body = {"opening_date": YEAR[0], "balance": "0.00", "reason": "Bank certificate received"}
    path = _confirm_path(source_id)
    saved = _read(await db_client.post(path, json={
        **body, "expected_version": 1, "account_closure": closure,
    }))
    assert saved["opening"]["account_closure"] == closure
    kept = _read(await db_client.post(path, json={**body, "expected_version": 2}))
    assert kept["opening"]["account_closure"] == closure
    stale = _read(await db_client.post(path, json={
        **body, "expected_version": 2, "account_closure": None,
    }), 409)
    assert stale["detail"] == {"code": "BANK_OPENING_VERSION_CONFLICT", "current_version": 3}

    preview = _read(await db_client.get(_PREVIEW))
    assert preview["ready"]
    coverage = {item["source_id"]: item for item in preview["coverage"]}
    old = coverage[source_id]
    assert old["account_closure"] == closure and old["opening_revision"] == 3
    assert old["opening"]["status"] == "verified" and old["closing"]["status"] == "closed"
    assert old["closing"]["signed_balance"] == "0.00"
    assert old["closing"]["asset_amount"] == old["closing"]["overdraft_amount"] == "0.00"
    first, after = old["periods"]
    assert first["import_id"] == final["import_id"]
    assert (first["start"], first["end"], first["status"]) == (YEAR[0], "2026-03-31", "verified")
    assert (after["start"], after["end"], after["status"]) == ("2026-04-01", YEAR[1], "closed")
    assert after["import_id"] is None
    assert coverage[replacement_id]["account_closure"] is None
    assert coverage[replacement_id]["opening"]["status"] == "not_yet_open"
    assert coverage[replacement_id]["closing"]["status"] == "verified"
    bank_cell = _cells(preview["worksheet"]["balance_sheet"], "closing")["bank"]
    proof, = [item for item in bank_cell["evidence"] if item["kind"] == "bank_account_closed"]
    assert proof["effective_on"] == closure["closed_on"]
    assert proof["reference"] == closure["source_reference"]
    assert proof["amount"] == "0.00" and proof["bank_source_id"] == source_id
    terminal, = [item for item in bank_cell["evidence"]
                 if item["bank_import_id"] == final["import_id"]]
    assert terminal["amount"] == "0.00" and terminal["effective_on"] == closure["closed_on"]
    assert bank_cell["supplement_status"] == "superseded"
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor_id, now=clock[0])
        await session.commit()
    original = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert original["coverage"] == preview["coverage"]
    frozen, = [
        item for item in original["at_close_evidence"]["book_rows"]
        if item["row_id"] == "bank" and item["position"] == "closing"
    ]
    assert [item for item in frozen["evidence"] if item["kind"] == "bank_account_closed"] == [proof]

    clock[0] = datetime(2027, 12, 31, 23, tzinfo=UTC)
    next_year = ("2027-01-01", "2027-12-31")
    await _bank_statement(db_client, Statement("REPLACEMENT NEXT YEAR", BRAVO, next_year, 0))
    await _document_flat_bank_year(db_client, 2027, "0.00")
    successor = _read(await db_client.get(f"{_YEARS}/2027/preview"))
    assert successor["ready"]
    old, = [item for item in successor["coverage"] if item["source_id"] == source_id]
    assert old["opening"]["status"] == old["closing"]["status"] == "closed"
    successor_period, = old["periods"]
    assert (successor_period["start"], successor_period["end"], successor_period["status"]) == (
        *next_year, "closed",
    )
    for boundary in ("opening", "closing"):
        assert [item for item in old[boundary]["evidence"]
                if item["kind"] == "bank_account_closed"] == [proof]

    blocked = _read(await db_client.post(path, json={
        **body, "expected_version": 3, "account_closure": None,
    }), 409)
    assert blocked["detail"] == {
        "code": "BOOK_YEAR_CLOSED", "affected_years": [2026],
        "resolution": {"kind": "reopen_book_year", "year": 2026},
    }
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == original
    assert _read(await db_client.get(f"{_YEARS}/2027/preview")) == successor


@pytest.mark.parametrize(
    ("statement_periods", "closed_on", "balance", "issue"),
    [
        ([], "2025-12-31", 0, "date_before_opening"),
        ([JAN, ("2026-03-01", "2026-03-31")], "2026-03-31", 0, "coverage_gap"),
        ([JAN], "2026-01-31", 7, "nonzero_terminal_balance"),
        ([JAN, ("2026-02-01", "2026-02-28")], "2026-01-31", 0, "statement_after_closure"),
    ],
)
async def test_account_closure_rejects_unproven_terminal_evidence(
    db_client: AsyncClient, statement_periods: list[tuple[str, str]], closed_on: str,
    balance: int, issue: str,
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, balance)
    for period in statement_periods:
        await _bank_statement(db_client, Statement(
            f"SYNTHETIC {period[0]}", ALPHA, period, balance,
        ))
    path = _confirm_path(source_id)
    correction = {
        "expected_version": 1, "opening_date": YEAR[0], "balance": f"{balance}.00",
        "reason": "Synthetic bank evidence",
    }
    closure = {"closed_on": closed_on, "source_reference": "Synthetic certificate"}
    denied = _read(await db_client.post(path, json={**correction, "account_closure": closure}), 409)
    assert denied["detail"] == {
        "code": "BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT", "current_version": 1,
        "closure_issue": issue,
    }
    for invalid in (
        {**closure, "source_reference": " \t\n "},
        {**closure, "closed_on": 1774915200},
    ):
        response = await db_client.post(path, json={**correction, "account_closure": invalid})
        assert response.status_code == 422
    correction.pop("reason")
    response = await db_client.post(path, json={**correction, "account_closure": None})
    assert response.status_code == 422
    source, = _read(await db_client.get("/api/v1/bank/sources"))["items"]
    assert source["opening"]["version"] == 1 and source["opening"]["account_closure"] is None


async def test_december_terminal_statement_and_conflicting_later_activity_remain_separate(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    source_id = await _source(db_client, ALPHA, 0)
    await _bank_statement(db_client, Statement("LAST ACTIVE YEAR", ALPHA, YEAR, 0))
    closure = {"closed_on": YEAR[1], "source_reference": "Synthetic year-end closure certificate"}
    _read(await db_client.post(_confirm_path(source_id), json={
        "expected_version": 1, "opening_date": YEAR[0], "balance": "0.00",
        "reason": "Synthetic bank evidence", "account_closure": closure,
    }))
    await _document_flat_bank_year(db_client, 2026, "0.00")
    latest = _read(await db_client.get(_PREVIEW))
    current, = latest["coverage"]
    assert latest["ready"] and current["closing"]["status"] == "verified"
    assert current["account_closure"] == closure
    proof, = [item for item in current["closing"]["evidence"]
             if item["kind"] == "bank_account_closed"]
    assert proof["effective_on"] == YEAR[1] and proof["amount"] == "0.00"

    next_month = ("2027-01-01", "2027-01-31")
    conflicting = await _new_import(db_client, "xml", _camt(Statement(
        "CONTRADICTORY ACTIVITY AFTER TERMINATION", ALPHA, next_month, 0,
        (_movement("later-deposit", "2027-01-05", 2, 0),),
    )))
    planned = await _plan(db_client, conflicting)
    assert planned["state"] == "BLOCKED"
    issue, = planned["groups"][0]["issues"]
    assert issue["code"] == "ACCOUNT_CLOSURE_DATE_CONFLICT"
    assert issue["account_closed_on"] == YEAR[1]
    denied = _read(await _confirm(db_client, conflicting, planned["review_version"]), 409)
    assert denied["detail"]["code"] == "BANK_IMPORT_POSTING_BLOCKED"
    assert denied["detail"]["plan"]["groups"][0]["issues"] == [issue]
    assert _read(await db_client.get(_PREVIEW))["ready"]
    following = _read(await db_client.get(f"{_YEARS}/2027/preview"))
    conflict, = _issues(following, "import_conflicts_with_books")
    assert (conflict["period_start"], conflict["period_end"]) == next_month
    assert conflict["source"]["bank_source_id"] == source_id
    future, = following["coverage"]
    assert future["opening"]["status"] == future["closing"]["status"] == "closed"
    assert [(item["start"], item["end"], item["status"]) for item in future["periods"]] == [
        ("2027-01-01", "2027-12-31", "closed"),
    ]
    ledger = _read(await db_client.get("/api/v1/bank/entries", params={"source_id": source_id}))
    assert ledger["sources"][0]["opening"]["account_closure"] == closure
    assert ledger["entries"] == [] and ledger["balances"][0]["coverage_end"] == YEAR[1]

    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()
    original = _read(await db_client.get(f"{_VERSIONS}/1"))
    body = {"expected_version": 2, "opening_date": YEAR[0], "balance": "0.00",
            "reason": "Review the dated terminal certificate."}
    denied = _read(await db_client.post(_confirm_path(source_id), json={
        **body, "account_closure": None,
    }), 409)
    assert denied["detail"] == {
        "code": "BOOK_YEAR_CLOSED", "affected_years": [2026],
        "resolution": {"kind": "reopen_book_year", "year": 2026},
    }
    amended = _read(await db_client.post(_confirm_path(source_id), json={
        **body, "account_closure": {**closure, "source_reference": "Corrected certificate title"},
    }))
    assert amended["opening"]["version"] == 3
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == original


async def test_racing_closure_and_post_cutoff_confirmation_cannot_both_commit(
    db_client: AsyncClient,
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 0)
    await _bank_statement(db_client, Statement("TERMINAL ORIGINAL", ALPHA, JAN, 0))
    next_path = await _new_import(db_client, "xml", _camt(Statement(
        "ZERO POST-CUTOFF ORIGINAL", ALPHA, ("2026-02-01", "2026-02-28"), 0,
    )))
    plan = await _plan(db_client, next_path)
    assert plan["state"] == "READY"
    closure = {"closed_on": JAN[1], "source_reference": "Synthetic closure certificate"}
    revised, posted = await asyncio.gather(
        db_client.post(_confirm_path(source_id), json={
            "expected_version": 1, "opening_date": YEAR[0], "balance": "0.00",
            "reason": "Synthetic bank evidence", "account_closure": closure,
        }),
        _confirm(db_client, next_path, plan["review_version"]),
    )
    ledger = _read(await db_client.get("/api/v1/bank/entries", params={"source_id": source_id}))
    if revised.status_code == 200:
        rejected = _read(posted, 409)["detail"]["plan"]["groups"][0]["issues"]
        assert [item["code"] for item in rejected] == ["ACCOUNT_CLOSURE_DATE_CONFLICT"]
        assert ledger["sources"][0]["opening"]["account_closure"] == closure
        assert ledger["balances"][0]["coverage_end"] == JAN[1]
    else:
        assert _read(revised, 409)["detail"]["closure_issue"] == "statement_after_closure"
        assert posted.status_code == 200, posted.text
        assert ledger["sources"][0]["opening"]["account_closure"] is None
        assert ledger["balances"][0]["coverage_end"] == "2026-02-28"


@pytest.mark.parametrize("prior_fact", [None, "opening", "statement"])
async def test_migrated_account_only_requires_a_predecessor_when_earlier_books_are_proven(
    db_client: AsyncClient, clock: list[datetime], prior_fact: str | None,
) -> None:
    await _setup(db_client)
    source_id = (await _register_source(db_client, {"label": ALPHA, "iban": ALPHA}))["id"]
    opening_date = "2025-01-01" if prior_fact == "opening" else YEAR[0]
    _read(await db_client.post(_confirm_path(source_id), json={
        "expected_version": 0, "opening_date": opening_date, "account_opened_on": "2024-06-01",
        "balance": "10.00",
    }))
    if prior_fact == "statement":
        await _bank_statement(db_client, Statement(
            "ACCEPTED HISTORY", ALPHA, ("2025-01-01", "2025-12-31"), 10,
        ))
    await _complete_flat_bank_year(db_client, 2026)

    result = _read(await db_client.get(_PREVIEW))
    sheet = result["worksheet"]["balance_sheet"]
    basis = sheet["opening_basis"]
    coverage, = result["coverage"]
    assert coverage["opening"]["status"] == coverage["closing"]["status"] == "verified"
    period, = coverage["periods"]
    assert (period["start"], period["end"], period["status"]) == (*YEAR, "verified")
    assert sheet["opening_totals"]["difference"] == sheet["closing_totals"]["difference"] == "0.00"
    assert sheet["equity_check"]["difference"] == "0.00"
    if prior_fact is None:
        assert result["ready"]
        assert basis["kind"] == "documented" and basis["previous_book_year"] is None
    else:
        assert not result["ready"]
        assert basis["kind"] == "provisional_carry" and basis["previous_book_year"]["year"] == 2025
        blocker, = [issue for issue in result["issues"] if issue["severity"] == "blocker"]
        assert blocker["code"] == "predecessor_not_closed"


@pytest.mark.parametrize(
    ("account_date", "opening_date", "balance", "status"),
    [
        pytest.param("2027-01-01", "2027-01-01", 0, "verified", id="january-1-zero"),
        pytest.param("2027-01-02", "2027-01-02", 0, "not_yet_open", id="january-2-zero"),
        pytest.param(None, "2027-01-01", 0, "unresolved", id="pending-account"),
        pytest.param("2027-01-01", "2027-01-02", 0, "unresolved", id="unknown-opening-amount"),
        pytest.param("2027-01-01", "2027-01-01", 5, "unresolved", id="nonzero-opening"),
    ],
)
async def test_new_account_opening_alongside_inherited_bank_balances(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    account_date: str | None,
    opening_date: str,
    balance: int,
    status: str,
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    first_source = await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    async with runtime_session_maker() as session:
        first = await book_close.capture_book_close(
            session, company_id, 2026, actor_id, now=clock[0],
        )
        await session.commit()
    original = _read(await db_client.get(f"{_VERSIONS}/1"))

    clock[0] = datetime(2027, 12, 31, 23, tzinfo=UTC)
    await _complete_flat_bank_year(db_client, 2027)
    next_preview = f"{_YEARS}/2027/preview"
    initial = _read(await db_client.get(next_preview))
    assert initial["ready"]

    new_source = (await _register_source(db_client, {"label": BRAVO, "iban": BRAVO}))["id"]
    if account_date is not None:
        _read(await db_client.post(_confirm_path(new_source), json={
            "expected_version": 0, "opening_date": opening_date, "account_opened_on": account_date,
            "balance": f"{balance}.00",
        }))
        await _bank_statement(db_client, Statement(
            "NEW EUR ACCOUNT", BRAVO, (opening_date, "2027-12-31"), balance,
        ))
    result = _read(await db_client.get(next_preview))
    old_sheet, sheet = (item["worksheet"]["balance_sheet"] for item in (initial, result))
    assert sheet["opening_basis"] == old_sheet["opening_basis"]
    assert sheet["opening_basis"]["close_version_id"] == str(first.id)
    assert sheet["opening_totals"] == old_sheet["opening_totals"]
    assert _cells(sheet, "opening")["bank"] == _cells(old_sheet, "opening")["bank"]
    by_source = {item["source_id"]: item for item in result["coverage"]}
    assert by_source[first_source] == initial["coverage"][0]
    added = by_source[new_source]
    assert added["opening"]["status"] == status
    assert added["closing"]["signed_balance"] == (
        f"{balance}.00" if account_date is not None else None
    )
    if status == "unresolved":
        assert not result["ready"]
        issue, = [issue for issue in _issues(result, "bank_boundary_missing")
                  if issue["resolution"]["position"] == "opening"]
        assert issue["severity"] == "blocker"
        assert issue["source"]["bank_source_id"] == new_source
        assert issue["resolution"]["position"] == "opening"
        assert issue["resolution"]["resource_id"] == new_source
    else:
        assert result["ready"]
        assert added["opening"]["signed_balance"] == "0.00"
        proof_kind = "bank_account" if status == "verified" else "bank_account_not_yet_open"
        proof, = [proof for proof in added["opening"]["evidence"] if proof["kind"] == proof_kind]
        assert proof["bank_source_id"] == new_source and proof["effective_on"] == opening_date
        period, = added["periods"]
        assert (period["start"], period["end"], period["status"]) == (
            opening_date, "2027-12-31", "verified",
        )
        async with runtime_session_maker() as session:
            await book_close.capture_book_close(session, company_id, 2027, actor_id, now=clock[0])
            await session.commit()
        closed = _read(await db_client.get(f"{_YEARS}/2027/versions/1"))
        assert closed["coverage"] == result["coverage"]
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == original


async def test_pdf_booking_period_crossing_year_end_needs_cutoff_evidence(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _setup(db_client)
    source_id = await _source(db_client, ALPHA, 100, date="2026-12-01")
    statement = Statement(
        "Cross-year PDF", ALPHA, ("2026-12-20", "2027-01-10"), 100,
        (_movement("Synthetic cross-year payment", "2026-12-27", 10, 100),),
    )
    path = await _new_import(db_client, "pdf", _pdf(statement))
    intake = await _plan(db_client, path)
    assert intake["state"] == "BLOCKED"
    assert intake["groups"][0]["issues"][0]["code"] == "UNRESOLVED_DATE"
    preview = _read(await db_client.get(_PREVIEW))
    cutoff, = _issues(preview, "bank_cutoff_unresolved")
    assert cutoff["severity"] == "blocker" and cutoff["amount"] == "10.00"
    assert cutoff["source"]["bank_source_id"] == source_id
    assert path.endswith(cutoff["source"]["bank_import_id"])
    assert cutoff["resolution"]["resource_id"] == cutoff["source"]["bank_import_id"]


async def test_one_euro_unexplained_mismatch_blocks_even_with_zero_opening_difference(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    await _complete_common(db_client)
    initial = await _book(db_client)
    _read(await db_client.put(_SUPPLEMENTS, json=_command(initial, [
        _edit("capital", "closing", "1769", "SYNTH-ONE-EURO-MISMATCH"),
    ])))
    preview = _read(await db_client.get(_PREVIEW))
    assert not preview["ready"] and not _issues(preview, "opening_balance_difference")
    mismatch, = _issues(preview, "closing_balance_difference")
    assert mismatch["amount"] == "-1.00" and mismatch["resolution"]["position"] == "closing"
    equity, = _issues(preview, "equity_difference")
    assert equity["amount"] == "1.00"


@pytest.mark.parametrize(
    ("use_type", "in_service_on", "percentage"),
    [
        ("FULL_BUSINESS", None, "100.000"),
        ("MIXED_USE", None, "50.000"),
        ("MIXED_USE", "2027-01-20", "50.000"),
    ],
    ids=["pending-full-business", "pending-mixed-use", "in-service-next-year"],
)
async def test_december_asset_purchase_can_close_before_its_first_depreciation(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    use_type: str,
    in_service_on: str | None,
    percentage: str,
) -> None:
    clock[0] = datetime(2027, 1, 21, 12, tzinfo=UTC)
    seeds = await _setup(db_client)
    company_id = UUID(seeds["company_id"])
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _bank_statement(db_client, Statement("DECEMBER EQUIPMENT BANK", ALPHA, YEAR, 10))
    fields = await _purchases(db_client, seeds["rates"]["Zero (0%)"]["id"])
    purchase = await _create_expense(
        db_client,
        **fields,
        net_amount="600.00",
        expense_date="2026-12-29",
        client_submission_id=str(uuid4()),
        fixed_asset={
            "asset_name": "Synthetic December equipment",
            "in_service_date": in_service_on,
            "useful_life_years": 5,
            "residual_value": "0.00",
            "use_type": use_type,
            "business_percentage": percentage,
        },
    )
    asset_id = purchase["linked_fixed_asset_id"]
    asset_url = f"/api/v1/fixed-assets/{asset_id}"
    asset = _read(await db_client.get(asset_url))
    assert asset["pending_in_service"] is (in_service_on is None)
    assert asset["in_service_date"] == in_service_on
    assert asset["acquisition_expense_id"] == purchase["id"]

    initial = await _book(db_client)
    edits = [
        _edit("capital", "opening", "10", "EQUIPMENT-OPENING-EQUITY"),
        _edit("capital", "closing", "10", "EQUIPMENT-CLOSING-EQUITY"),
        _edit(
            "trade_creditors", "closing", "600", purchase["id"], basis="Unpaid equipment purchase",
        ),
    ]
    for position in ("opening", "closing"):
        edits.extend(
            _not_applicable(row, position)
            for row, cell in _cells(initial, position).items()
            if cell["status"] == "unknown"
            and not any(edit["row_id"] == row and edit["position"] == position for edit in edits)
        )
    _read(await db_client.put(_SUPPLEMENTS, json=_command(initial, edits)))

    preview = _read(await db_client.get(_PREVIEW))
    assert preview["ready"] and not _issues(preview, "asset_use_missing")
    worksheet = preview["worksheet"]
    assert worksheet["profit_loss"]["fixed_asset_depreciation"] == "0.00"
    assert worksheet["profit_loss"]["fixed_asset_depreciation_provisional"] is False
    sheet = worksheet["balance_sheet"]
    closing = _cells(sheet, "closing")
    assert closing["equipment"]["native_amount"] == closing["equipment"]["amount"] == "600.00"
    assert closing["trade_creditors"]["supplemental_amount"] == "600.00"
    for position, amount in (("opening", "10.00"), ("closing", "610.00")):
        totals = sheet[f"{position}_totals"]
        assert totals["assets"] == totals["liabilities_and_equity"] == amount
        assert totals["difference"] == "0.00"
    assert sheet["equity_check"]["book_profit"] == sheet["equity_check"]["difference"] == "0.00"

    async with runtime_session_maker() as session:
        sealed = await book_close.capture_book_close(
            session, company_id, 2026, actor_id, now=clock[0],
        )
        await session.commit()
    detail_url = f"{_VERSIONS}/{sealed.version}"
    frozen = _read(await db_client.get(detail_url))
    evidence = frozen["at_close_evidence"]
    assert evidence["accrual_sources"] == []
    saved, = evidence["fixed_assets"]
    assert saved["asset_id"] == asset_id and saved["acquisition_expense_id"] == purchase["id"]
    assert saved["acquisition_on"] == "2026-12-29" and saved["acquisition_cost"] == "600.000"
    assert saved["in_service_on"] == in_service_on and saved["register_version"] == asset["version"]
    assert saved["use_type"] == use_type and saved["default_business_percentage"] == percentage
    assert saved["actual_business_percentage"] is None
    if use_type == "MIXED_USE" and in_service_on is None:
        assert saved["annual_use_id"] and saved["annual_use_version"] == 1
        assert saved["estimated_business_percentage"] == percentage
    else:
        assert saved["annual_use_id"] is None and saved["estimated_business_percentage"] is None
    supplier_revision, = evidence["book_supplement_revisions"]
    supplier_proof, = [
        change["decision"] for change in supplier_revision["changes"]
        if change["row_id"] == "trade_creditors" and change["position"] == "closing"
    ]
    assert supplier_proof["source_reference"] == purchase["id"]

    if in_service_on is None:
        activation = {
            "expected_version": asset["version"],
            "in_service_date": "2027-01-20",
            "reason": "Synthetic January commissioning",
            "preview_token": "0" * 64,
        }
        revisions_url = f"{asset_url}/service-date/revisions"
        revision = _read(await db_client.post(f"{revisions_url}/preview", json=activation))
        activated = _read(await db_client.post(revisions_url, json={
            **activation, "preview_token": revision["preview_token"],
        }))
        assert activated["in_service_date"] == "2027-01-20"
        assert activated["pending_in_service"] is False
        assert _read(await db_client.get(detail_url)) == frozen


async def test_asset_use_unknown_and_unknown_overdraft_block_with_a_known_bank_asset_subtotal(
    db_client: AsyncClient, clock: list[datetime],
) -> None:
    common = await _complete_common(db_client, use_type="MIXED_USE")
    asset_id = common["asset"]["linked_fixed_asset_id"]
    first = _read(await db_client.get(_PREVIEW))
    assert first["worksheet"]["profit_loss"]["fixed_asset_depreciation"] == "60.00"
    assert first["worksheet"]["profit_loss"]["fixed_asset_depreciation_provisional"] is True
    missing, = _issues(first, "asset_use_missing")
    assert missing["severity"] == "blocker"
    assert missing["resolution"]["kind"] == "fixed_asset"
    assert missing["resolution"]["resource_id"] == asset_id

    debt_id = await _source(db_client, BRAVO, -40)
    initial = await _book(db_client)
    _read(await db_client.put(_SUPPLEMENTS, json=_command(initial, [{
        "row_id": "bank", "position": "closing", "decision": {
            "kind": "bank_amount", "mode": "documented_balance",
            "basis": "Synthetic historical overdraft statement",
            "source_reference": "MANUAL-OVERDRAFT-EVIDENCE",
            "bank_allocations": [{"source_id": debt_id, "amount": "-40.00"}],
        },
    }])))
    documented = _read(await db_client.get(_PREVIEW))
    debt = next(item for item in documented["coverage"] if item["source_id"] == debt_id)
    assert debt["opening"]["status"] == "verified"
    assert debt["opening"]["signed_balance"] == "-40.00"
    assert debt["opening"]["asset_amount"] == "0.00"
    assert debt["opening"]["overdraft_amount"] == "40.00"
    assert debt["closing"]["status"] == "documented"
    assert debt["closing"]["signed_balance"] == "-40.00"
    await _bank_statement(db_client, Statement(
        "OVERDRAFT", BRAVO, YEAR, -40,
        (_movement("Synthetic overdraft charge", "2026-07-12", -1, -40),),
    ))
    current = _read(await db_client.get(_PREVIEW))
    debt = next(item for item in current["coverage"] if item["source_id"] == debt_id)
    assert debt["closing"]["status"] == "unresolved"
    assert debt["closing"]["signed_balance"] == "-41.00"
    assert debt["closing"]["overdraft_amount"] is None
    assert {proof["amount"] for proof in debt["closing"]["evidence"]} >= {"-40.00", "-41.00"}
    closing = _cells(current["worksheet"]["balance_sheet"], "closing")
    assert closing["bank"]["amount"] == "1198.00"
    assert closing["other_current_debt"]["amount"] is None
    discrepancy, = _issues(current, "bank_allocation_discrepancy")
    assert discrepancy["severity"] == "blocker" and discrepancy["amount"] == "-1.00"
    assert discrepancy["resolution"]["bank_source_id"] == debt_id


async def test_cutoff_original_cannot_be_appended_to_its_frozen_close(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    january = await _bank_statement(db_client, Statement(
        "JANUARY CUTOFF PROOF", ALPHA, ("2027-01-01", "2027-01-31"), 10,
    ))
    assert january["new_entries"] == january["linked_entries"] == 0
    clock[0] = datetime(2027, 2, 3, 11, tzinfo=UTC)
    assert _read(await db_client.get(_PREVIEW))["ready"]
    async with runtime_session_maker() as session:
        sealed = await book_close.capture_book_close(
            session, company_id, 2026, actor_id, now=clock[0],
        )
        await session.commit()

    detail_url = f"{_VERSIONS}/{sealed.version}"
    frozen = _read(await db_client.get(detail_url))
    assert frozen["subsequent_evidence"] == []
    account, = frozen["coverage"]
    assert january["import_id"] not in {period["import_id"] for period in account["periods"]}
    assert frozen["at_close_evidence"]["bank_entries"] == []
    assert any(
        proof["bank_import_id"] == january["import_id"]
        for proof in account["closing"]["evidence"]
    )
    assert any(
        proof["bank_import_id"] == january["import_id"]
        for row in frozen["at_close_evidence"]["book_rows"]
        if row["row_id"] == "bank" and row["position"] == "closing"
        for proof in row["evidence"]
    )
    duplicate = BookCloseSubsequentEvidence(
        id=uuid4(), kind="original", actor_id=actor_id, added_at=clock[0] + timedelta(days=1),
        reference="Synthetic January bank statement", reason="Retain original as provenance",
        import_id=UUID(january["import_id"]), import_revision=january["review_version"],
    )
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        payload = (await session.scalars(select(BookCloseVersionRecord.payload))).one()
        await session.rollback()
        with pytest.raises(ValueError, match="This original was already present at close"):
            await book_close.append_close_evidence(
                session, company_id, 2026, sealed.version, duplicate,
            )
        await session.commit()
        await set_rls_company(session, company_id)
        assert (await session.scalars(select(BookCloseEvidenceRecord))).all() == []
        assert (await session.scalars(select(BookCloseVersionRecord.payload))).one() == payload
    assert _read(await db_client.get(detail_url)) == frozen

    clock[0] += timedelta(days=1)
    later_import = await _bank_statement(db_client, Statement(
        "LATER FEBRUARY ORIGINAL", ALPHA, ("2026-02-01", "2026-02-28"), 10,
    ))
    assert later_import["new_entries"] == later_import["linked_entries"] == 0
    later_data, = _read(await db_client.get(detail_url))["subsequent_evidence"]
    later = BookCloseSubsequentEvidence.model_validate(later_data)
    assert later.import_id == UUID(later_import["import_id"])
    assert later.import_revision == later_import["review_version"]
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        persisted, = (await session.scalars(select(BookCloseEvidenceRecord))).all()
        assert persisted.id == later.id
        assert (await session.scalars(select(BookCloseVersionRecord.payload))).one() == payload
    async with runtime_session_maker() as session:
        with pytest.raises(DBAPIError, match="uq_book_close_evidence_original"):
            await book_close.append_close_evidence(
                session, company_id, 2026, sealed.version, later.model_copy(update={"id": uuid4()}),
            )
    assert _read(await db_client.get(detail_url)) == {
        **frozen, "subsequent_evidence": [later.model_dump(mode="json")],
    }


async def test_versions_preserve_edition_and_separate_subsequent_provenance_under_rls(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    company_id = UUID(common["company_id"])
    async with runtime_session_maker() as session:
        sealed = await book_close.capture_book_close(
            session, company_id, 2026, actor_id, now=_EARLIEST,
        )
        await session.commit()
    detail_url = f"{_VERSIONS}/1"
    original = _read(await db_client.get(detail_url))
    assert original["subsequent_evidence"] == []
    assert original["metadata"]["id"] == str(sealed.id)
    assert _read(await db_client.get(_VERSIONS))["versions"] == [original["metadata"]]
    at_close = original["at_close_evidence"]
    payout = next(row for row in at_close["bank_entries"] if row["amount"] == "118.00")
    assert payout["classification_revision"]["classification"] == "PLATFORM_SETTLEMENT"
    assert payout["observations"][0]["reviewed"]["import_id"] == common["statement"]["import_id"]
    assert payout["link_version"] is None
    fixed_asset, = at_close["fixed_assets"]
    assert fixed_asset["asset_id"] == common["asset"]["linked_fixed_asset_id"]
    assert fixed_asset["register_version"] == 1
    assert fixed_asset["default_business_percentage"] == "100.000"
    assert at_close["book_supplement_revisions"][0]["version"] == 1
    assert any(source["document_id"] == common["supplier"]["id"] for source in at_close[
        "accrual_sources"
    ])
    frozen_sales = next(row for row in original["worksheet"]["rows"] if row["id"] == "sales")
    edition = income_tax_catalogue.NL_2026
    new_edition = replace(
        edition, identity=edition.identity.model_copy(update={"version": "nl-2026-v2-fixture"}),
        rows=tuple(row.model_copy(update={"label": "Synthetic later label"})
                   if row.id == "sales" else row for row in edition.rows),
    )
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (new_edition,))
    changed = await _annual(db_client)
    assert changed["edition"]["version"] == "nl-2026-v2-fixture"
    assert next(row for row in changed["rows"] if row["id"] == "sales")["label"] != frozen_sales[
        "label"
    ]
    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic revised country", "country_code": "US", "base_currency": "EUR",
    }))
    assert (await _annual(db_client))["availability"] == "unsupported_country"
    await _pay(db_client, common["unpaid"]["id"], "120", payment_date="2027-01-12")
    successor = await _book(db_client, 2027)
    assert successor["opening_basis"]["close_version_id"] == str(sealed.id)
    assert _cells(successor, "opening")["trade_debtors"]["amount"] == "120.00"
    assert _cells(successor, "closing")["trade_debtors"]["amount"] == "0.00"

    clock[0] += timedelta(days=1)
    imported_path = await _new_import(
        db_client, "xml", _camt(Statement(
            "LATER-ORIGINAL", ALPHA, ("2026-02-01", "2026-02-28"), 1100,
            (_movement("Processor payout", "2026-02-05", 118, 1100),),
        )),
    )
    later_import = await _ready(db_client, imported_path)
    assert later_import["new_entries"] == 0 and later_import["linked_entries"] == 1
    assert later_import["evidence_years"] == [2026]
    paid, = _read(await db_client.get(
        f"/api/v1/invoices/{common['paid']['id']}/payments",
    ))["items"]
    clock[0] += timedelta(days=1)
    link = _read(await db_client.post(
        f"/api/v1/bank/entries/{payout['entry_id']}/links", json={
            "expected_version": 0, "reason": "Synthetic later optional trace",
            "targets": [{"kind": "PAYMENT", "id": paid["id"]}],
        },
    ))
    after = _read(await db_client.get(detail_url))
    event, trace = [
        BookCloseSubsequentEvidence.model_validate(item) for item in after["subsequent_evidence"]
    ]
    assert event.kind == "original" and event.actor_id == actor_id
    assert event.import_id == UUID(later_import["import_id"])
    assert event.import_revision == later_import["review_version"]
    assert trace.kind == "trace_link" and trace.actor_id == actor_id
    assert trace.entry_id == UUID(payout["entry_id"]) and trace.link_revision == link["version"]
    assert trace.reason == "Synthetic later optional trace"
    assert {key: value for key, value in after.items() if key != "subsequent_evidence"} == {
        key: value for key, value in original.items() if key != "subsequent_evidence"
    }
    closed = _read(await db_client.get(_PREVIEW))
    assert closed["state"] == "closed" and not closed["ready"]
    assert closed["worksheet"] == original["worksheet"]

    foreign_import_id = uuid4()
    async with admin_session_maker() as admin:
        other = Company(name="Independent carryforward", base_currency="EUR", country_code="NL")
        admin.add(other)
        await admin.flush()
        other_id = other.id
        admin.add(BankImport(
            id=foreign_import_id, company_id=other_id, source_id=None,
            sha256="a" * 64, created_by=uuid4(),
        ))
        await admin.flush()
        admin.add(BankImportRevision(
            company_id=other_id, import_id=foreign_import_id, version=1, statement_count=0,
            operation="UPLOAD", status="PENDING_EXTRACTION", completeness="PENDING",
            diagnostics=[], pdf_preview=None, reason=None, actor_id=None,
        ))
        await admin.commit()
        # The immutability trigger protects historical data even for a privileged owner.
        for model in (BookCloseVersionRecord, BookCloseEvidenceRecord):
            with pytest.raises(DBAPIError, match="append-only"):
                await admin.execute(update(model).values(actor_id=uuid4()))
            await admin.rollback()

    failures = (
        ({"import_id": foreign_import_id, "import_revision": 1}, "evidence_import_revision"),
        ({"actor_id": uuid4()}, "same-company actor"),
        ({"added_at": _EARLIEST}, "must follow its close version"),
    )
    for changes, error in failures:
        async with runtime_session_maker() as session:
            with pytest.raises(DBAPIError, match=error):
                await book_close.append_close_evidence(
                    session, company_id, 2026, 1,
                    event.model_copy(update={"id": uuid4(), **changes}),
                )
    fake = SimpleNamespace(role="owner", company_id=other_id, id=uuid4())
    monkeypatch.setitem(app.dependency_overrides, current_mfa_user, lambda: fake)
    assert _read(await db_client.get(_VERSIONS))["versions"] == []
    assert _read(await db_client.get(detail_url), 404)["detail"]["code"] == (
        "book_close_version_not_found"
    )
    fake.role = "staff"
    assert (await db_client.get(_PREVIEW)).status_code == 403
    async with runtime_session_maker() as session:
        await set_rls_company(session, other_id)
        assert (await session.scalars(select(BookCloseVersionRecord))).all() == []
        assert (await session.scalars(select(BookCloseEvidenceRecord))).all() == []
