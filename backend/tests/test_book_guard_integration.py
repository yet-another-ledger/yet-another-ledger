"""Exercise the shared book write guard through PostgreSQL and the owner API."""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_import_integration import TestBankFileStorage
from test_bank_integration import ENTRIES, _confirm_path, _register_source
from test_bank_owner_integration import DEPOSIT, MOVEMENTS, _classify, _manual
from test_bank_pdf import _pdf_page
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    JAN,
    Statement,
    _approve_csv,
    _camt,
    _confirm,
    _counts,
    _csv,
    _get,
    _new_import,
    _opening,
    _plan,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import (
    _book,
    _cells,
    _command,
    _edit,
    _movement,
    _not_applicable,
    _setup,
)
from test_book_close_integration import (
    _EARLIEST,
    _PREVIEW,
    _VERSIONS,
    _complete_common,
    _complete_flat_bank_year,
    _open_new_january_account,
)
from test_book_close_integration import clock as clock
from test_income_tax_integration import _read

from jai.models.bank import BankOpening, BankOpeningRevision, BankSource
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.schemas.bank_posting import BankPostingRequest
from jai.services import bank_posting, book_guard
from jai.services.reporting import book_balance, book_close
from jai.services.reporting.book_close_snapshot import FrozenBooks

pytestmark = pytest.mark.integration
_SUPPLEMENTS = "/api/v1/reports/income-tax/2026/book-supplements"
_ALLOCATIONS = "/api/v1/reports/income-tax/2026/allocations"
_NEXT_JAN = ("2027-01-01", "2027-01-31")
_CLOSED = {
    "code": "BOOK_YEAR_CLOSED", "affected_years": [2026],
    "resolution": {"kind": "reopen_book_year", "year": 2026},
}


async def test_first_opening_waits_for_company_lock_and_sees_inserted_close(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    source = await _register_source(db_client, {"label": ALPHA, "iban": ALPHA})
    blank = await _get(db_client, _PREVIEW)
    identity = book_balance.identify_book_year(company_id, 2026)
    snapshot = FrozenBooks.model_validate({
        "worksheet": blank["worksheet"], "coverage": [],
        "at_close_evidence": {
            "book_rows": [], "accrual_sources": [], "bank_entries": [],
            "book_supplement_revisions": [], "allocation_revisions": [],
        },
    })
    async with runtime_session_maker() as closing, asyncio.TaskGroup() as tasks:
        await book_guard.begin_write(closing, company_id)
        assert not list(await closing.scalars(select(BookYear)))
        opening = tasks.create_task(_opening(db_client, source["id"], 10))
        try:
            async with asyncio.timeout(10):
                queued = text("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted
                        AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    )
                """)
                while not await closing.scalar(queued):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
            # If the waiter locked the account first, this NOWAIT would fail.
            assert await closing.scalar(select(BankSource.id).with_for_update(nowait=True)) == (
                UUID(source["id"])
            )
            await book_balance.ensure_book_year(closing, identity, "EUR")
            closing.add(BookCloseVersionRecord(
                company_id=company_id, book_year_id=identity.id, version=1, id=uuid4(),
                actor_id=actor_id, closed_at=clock[0], country_code="NL",
                availability=snapshot.worksheet.availability,
                availability_key=snapshot.worksheet.availability_key,
                edition_version=snapshot.worksheet.edition.version if snapshot.worksheet.edition
                else None,
                basis_version=blank["basis_version"], payload=snapshot.model_dump(mode="json"),
            ))
            await closing.flush()
            await closing.execute(update(BookYear).where(BookYear.id == identity.id).values(
                active_close_version=1, close_version_counter=1,
            ))
        except BaseException:
            await closing.rollback()
            raise
        else:
            await closing.commit()

    assert _read(opening.result(), 409)["detail"] == _CLOSED
    assert (await _get(db_client, "/api/v1/bank/sources"))["items"][0]["opening"] is None
    clock[0] += timedelta(days=1)
    prospective = await db_client.post(_confirm_path(source["id"]), json={
        "expected_version": 0, "opening_date": _NEXT_JAN[0], "balance": "10",
        "account_opened_on": _NEXT_JAN[0],
    })
    assert _read(prospective)["opening"]["account_opened_on"] == _NEXT_JAN[0]


@pytest.mark.parametrize("opening_date", ["2027-01-01", "2027-02-01"])
async def test_prospective_bank_source_preserves_closed_year_until_dated_activation(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    opening_date: str,
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()

    frozen = await _get(db_client, f"{_VERSIONS}/1")
    annual = await _book(db_client)
    source = await _register_source(db_client, {"label": BRAVO, "iban": BRAVO})
    source_id = source["id"]
    path = _confirm_path(source_id)
    assert source["opening"] is None
    before = await _get(db_client, ENTRIES)
    assert await _book(db_client) == annual

    pending = await _get(db_client, "/api/v1/book-years/2027/preview")
    pending_coverage = next(item for item in pending["coverage"] if item["source_id"] == source_id)
    assert pending_coverage["opening"]["status"] == "unresolved"
    assert pending_coverage["closing"]["status"] == "unresolved"
    assert any(issue["code"] == "bank_coverage_gap" and issue["source"]["id"] == source_id
               for issue in pending["issues"])

    body = {"expected_version": 0, "opening_date": opening_date, "balance": "5.00"}
    assert _read(await db_client.post(path, json=body), 409)["detail"] == _CLOSED
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company_id)
        assert await session.scalar(select(BankOpening).where(
            BankOpening.source_id == UUID(source_id),
        )) is None
    assert await _get(db_client, ENTRIES) == before
    assert await _book(db_client) == annual
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen

    confirmed = _read(await db_client.post(path, json={**body, "account_opened_on": opening_date}))
    assert confirmed["opening"]["version"] == 1
    successor = await _get(db_client, "/api/v1/book-years/2027/preview")
    coverage = next(item for item in successor["coverage"] if item["source_id"] == source_id)
    assert coverage["periods"][0]["start"] == opening_date
    assert coverage["periods"][0]["end"] == "2027-12-31"
    assert await _book(db_client) == annual
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen


@pytest.mark.parametrize("opening_date", ["2027-01-01", "2027-02-01"])
async def test_existing_prospective_bank_proof_cannot_change_closed_coverage(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    opening_date: str,
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    source_id = await _open_new_january_account(db_client, opening_date)
    await _complete_flat_bank_year(db_client, 2026)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()

    frozen = await _get(db_client, f"{_VERSIONS}/1")
    annual = await _book(db_client)
    before = await _get(db_client, ENTRIES)
    coverage = next(item for item in frozen["coverage"] if item["source_id"] == source_id)
    assert coverage["opening"]["status"] == coverage["closing"]["status"] == "not_yet_open"
    assert not coverage["periods"]
    assert _cells(annual, "closing")["bank"]["native_amount"] == "10.00"

    path = _confirm_path(source_id)
    body = {"expected_version": 1, "opening_date": opening_date, "balance": "5.00",
            "reason": "Correct the actual opening date from bank evidence."}
    for disputed in (None, "2026-12-31"):
        response = await db_client.post(path, json={**body, "account_opened_on": disputed})
        assert _read(response, 409)["detail"] == _CLOSED
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company_id)
        assert not list(await session.scalars(select(BankOpeningRevision).where(
            BankOpeningRevision.source_id == UUID(source_id),
        )))
    assert await _get(db_client, ENTRIES) == before
    assert await _book(db_client) == annual
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen

    revised = _read(await db_client.post(path, json={
        **body, "account_opened_on": "2027-01-01", "balance": "6.00",
    }))["opening"]
    assert revised["version"] == 2 and revised["balance"] == "6.00"
    metadata = _read(await db_client.post(path, json={
        **body, "expected_version": 2, "balance": "6.00", "reason": "Clarify the bank reference.",
    }))["opening"]
    assert metadata["version"] == 3 and metadata["account_opened_on"] == "2027-01-01"
    assert _cells(await _book(db_client), "closing")["bank"]["native_amount"] == "10.00"
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen


async def test_undated_activation_reports_every_affected_closed_year(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    for year in (2026, 2027):
        clock[0] = datetime(year, 12, 31, 23, tzinfo=UTC)
        await _complete_flat_bank_year(db_client, year)
        async with runtime_session_maker() as session:
            await book_close.capture_book_close(session, company_id, year, actor, now=clock[0])
            await session.commit()

    closed = {year: await _book(db_client, year) for year in (2026, 2027)}
    source = await _register_source(db_client, {"label": BRAVO, "iban": BRAVO})
    path = _confirm_path(source["id"])
    body = {"expected_version": 0, "opening_date": "2028-01-01", "balance": "5.00"}
    assert _read(await db_client.post(path, json=body), 409)["detail"] == {
        "code": "BOOK_YEAR_CLOSED", "affected_years": [2026, 2027],
        "resolution": {"kind": "reopen_book_year", "year": 2027},
    }
    confirmed = _read(await db_client.post(path, json={**body, "account_opened_on": "2028-01-01"}))
    assert confirmed["opening"]["version"] == 1
    for year, sheet in closed.items():
        assert await _book(db_client, year) == sheet


async def test_effective_year_moves_and_audit_only_edits(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    source_id = await _source(db_client, ALPHA, 10)
    old = await _manual(db_client, movement_date="2026-03-01", amount="5")
    new = await _manual(db_client, movement_date="2027-03-01", amount="5")
    # Offset the contribution so the equity reconciliation stays flat.
    await _manual(db_client, movement_date="2026-04-01", direction="DRAWING", amount="5")
    await _complete_flat_bank_year(db_client, 2026)
    sheet = await _book(db_client)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()
    frozen = await _get(db_client, f"{_VERSIONS}/1")

    for movement, other in ((old, new), (new, old)):
        path = f"{MOVEMENTS}/{movement['id']}"
        body = {
            **DEPOSIT, "expected_version": 1, "reason": "Correct the movement date",
            "movement_date": other["movement_date"], "amount": "5",
        }
        assert _read(await db_client.patch(path, json=body), 409)["detail"] == _CLOSED
        assert (await _get(db_client, path))["current"] == movement
    assert _read(await db_client.post(f"{MOVEMENTS}/{old['id']}/void", json={
        "expected_version": 1, "reason": "Duplicate",
    }), 409)["detail"] == _CLOSED
    assert _read(await db_client.post(MOVEMENTS, json=DEPOSIT), 409)["detail"] == _CLOSED

    same = _read(await db_client.patch(f"{MOVEMENTS}/{old['id']}", json={
        **DEPOSIT, "expected_version": 1, "reason": "Correct the written explanation",
        "movement_date": old["movement_date"], "amount": "5",
        "explanation": "Description corrected",
    }))
    assert same["current"]["version"] == 2
    assert same["current"]["explanation"] == "Description corrected"
    corrected = _read(await _opening(db_client, source_id, 10, version=1))
    assert corrected["opening"]["version"] == 2
    assert _read(await _opening(
        db_client, source_id, 10, version=2, date="2027-01-01",
    ), 409)["detail"] == _CLOSED

    supplement = _command(sheet, [_edit("capital", "closing", "11", "Revised equity")])
    for method, url in (
        (db_client.post, f"{_SUPPLEMENTS}/preview"), (db_client.put, _SUPPLEMENTS),
    ):
        assert _read(await method(url, json=supplement), 409)["detail"] == _CLOSED
    annual = await _get(db_client, "/api/v1/reports/income-tax/2026")
    allocation = {
        "expected_version": annual["allocation_version"], "expected_basis": annual["basis_version"],
        "reason": "Reclassify accounting totals", "edits": [], "supplement_edits": [{
            "row_id": "financial_income", "decision": {
                "kind": "amount", "amount": "1", "source_reference": "Revised annual totals",
            },
        }],
    }
    for method, url in (
        (db_client.post, f"{_ALLOCATIONS}/preview"), (db_client.put, _ALLOCATIONS),
    ):
        assert _read(await method(url, json=allocation), 409)["detail"] == _CLOSED

    assert _read(await db_client.post(MOVEMENTS, json={**DEPOSIT, "movement_date": "2027-06-01"}),
                 201)["current"]["movement_date"] == "2027-06-01"
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen


async def test_whole_file_conflict_retains_originals_and_retries_after_remedy(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    bravo = await _open_new_january_account(db_client)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()
    clock[0] += timedelta(days=1)
    ledger = await _get(db_client, ENTRIES)
    counts = await _counts(admin_session_maker)
    snapshot = await _get(db_client, f"{_VERSIONS}/1")

    rows = (_movement("January successor cash", "2027-01-04", 5, 5),)
    path = await _new_import(db_client, "xml", _camt(
        Statement("Valid new original from a closed source", ALPHA, JAN, 10),
        Statement("Claims activity before the second account opened", BRAVO,
                  ("2026-12-01", _NEXT_JAN[1]), 5, rows),
    ))
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED" and plan["closed_year_conflict"] == _CLOSED
    assert plan["evidence_years"] == []
    assert [group["state"] for group in plan["groups"]] == ["VERIFIED", "BLOCKED"]
    assert _read(await _confirm(db_client, path, plan["review_version"]), 409)["detail"] == _CLOSED
    assert await _counts(admin_session_maker) == counts
    assert await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, f"{_VERSIONS}/1") == snapshot
    assert (await _get(db_client, f"{path}/preview"))["status"] != "CONFIRMED"
    assert (await db_client.get(f"{path}/original")).status_code == 200

    # Step 16 owns formal reopen. Clear the active pointer only in this test.
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company_id)
        await session.execute(update(BookYear).where(BookYear.year == 2026).values(
            active_close_version=None,
        ))
        await session.commit()

    assert _read(await db_client.post(_confirm_path(bravo), json={
        "expected_version": 1, "opening_date": "2026-12-01",
        "account_opened_on": "2026-12-01", "balance": "5",
        "reason": "Correct the bank's original first activity date",
    }))["opening"]["version"] == 2
    ready = await _plan(db_client, path)
    assert ready["state"] == "READY" and ready["review_version"] == plan["review_version"]
    receipt = _read(await _confirm(db_client, path, ready["review_version"]))
    assert receipt["new_entries"] == 1 and len(receipt["groups"]) == 2
    assert receipt["evidence_years"] == []
    assert _read(await _confirm(db_client, path, ready["review_version"])) == receipt
    assert await _get(db_client, f"{_VERSIONS}/1") == snapshot


async def test_recognized_classification_and_post_close_original_confirm_replay(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    company_id = UUID(common["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=_EARLIEST)
        await session.commit()
    clock[0] += timedelta(days=1)
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    vat = "/api/v1/reports/vat-return?year=2026&quarter=1"
    quarterly_vat = await _get(db_client, vat)
    payout = next(row for row in frozen["at_close_evidence"]["bank_entries"]
                  if row["amount"] == "118.00")
    entry = payout["entry_id"]
    assert _read(await _classify(db_client, entry, "BUSINESS_PAYMENT",
                                expected_version=payout["classification_version"]),
                 409)["detail"] == _CLOSED
    assert _read(await _classify(db_client, entry, "PLATFORM_SETTLEMENT",
                                expected_version=payout["classification_version"]))[
        "current"]["version"] == payout["classification_version"] + 1

    path = await _new_import(db_client, "xml", _camt(Statement(
        "Independent copy", ALPHA, ("2026-02-01", "2026-02-28"), 1100,
        (_movement("Processor payout", "2026-02-05", 118, 1100),),
    )))
    plan = await _plan(db_client, path)
    assert plan["state"] == "READY" and plan["evidence_years"] == [2026]
    assert plan["evidence_only"]
    counts = await _counts(admin_session_maker)
    ledger = await _get(db_client, ENTRIES)
    body = {"expected_review_version": plan["review_version"],
            "evidence_reason": "Independent proof of the same original facts",
            "expected_evidence": {"years": [2026], "evidence_only": True}}
    left, right = await asyncio.gather(*(
        db_client.post(f"{path}/confirm", json=body) for _ in range(2)
    ))
    result = _read(left)
    assert _read(right) == result
    assert result["evidence_years"] == [2026] and result["new_entries"] == 0
    assert result["linked_entries"] == 1
    group, = result["groups"]
    automatic, = group["evidence_matches"]
    assert group["evidence_years"] == [2026] and group["source_id"] == payout["source_id"]
    assert automatic["entry_id"] == entry and automatic["action"] == "MATCH"
    assert automatic["reason"] is None and automatic["evidence_years"] == [2026]
    assert automatic["observation"]["statement_id"] == group["statement_id"]
    assert automatic["observation"]["location"]["kind"] == "XML"
    assert await _counts(admin_session_maker) == (counts[0] + 1, *counts[1:])
    assert (await _plan(db_client, path))["confirmation"] == result
    updated = await _get(db_client, f"{_VERSIONS}/1")
    evidence, = updated.pop("subsequent_evidence")
    assert evidence["actor_id"] == str(actor)
    assert evidence["added_at"] == result["confirmed_at"]
    assert evidence["import_id"] == result["import_id"]
    assert evidence["import_revision"] == result["review_version"]
    assert evidence["reason"] == body["evidence_reason"]
    assert updated == {key: value for key, value in frozen.items() if key != "subsequent_evidence"}

    manual = await _new_import(db_client, "csv", _csv((
        _movement("Different description from the CSV channel", "2026-02-05", 118, 1100),
    )))
    await _approve_csv(
        db_client, manual, payout["source_id"], period=("2026-02-01", "2026-02-28"),
    )
    reviewed = await _plan(db_client, manual)
    assert reviewed["state"] == "REVIEW_REQUIRED", reviewed
    overlap, = reviewed["groups"][0]["overlaps"]
    decision = {
        "action": "LINK_EXISTING", "candidate_id": overlap["incoming"]["candidate_id"],
        "entry_id": entry, "reason": "Matched the bank counterparty original",
    }
    body = {"expected_review_version": reviewed["review_version"], "decisions": [decision]}
    checked = _read(await db_client.post(f"{manual}/confirmation-plan", json=body))
    assert checked["state"] == "READY" and checked["evidence_years"] == [2026]
    assert checked["evidence_only"] and checked["confirmation"] is None
    assert (await _plan(db_client, manual))["state"] == "REVIEW_REQUIRED"
    unsafe = _read(await db_client.post(f"{manual}/confirmation-plan", json={
        **body, "decisions": [{
            "action": "KEEP_BOTH", "candidate_id": decision["candidate_id"],
            "reason": "Synthetic alternate decision",
        }],
    }))
    assert unsafe["state"] != "READY" and unsafe["evidence_years"] == []
    assert await _counts(admin_session_maker) == (counts[0] + 1, *counts[1:])
    assert _read(await db_client.post(f"{manual}/confirmation-plan", json={
        **body, "expected_review_version": reviewed["review_version"] + 1,
    }), 409)["detail"]["code"] == "BANK_IMPORT_VERSION_CONFLICT"
    wrong_effect = _read(await db_client.post(f"{manual}/confirm", json={
        **body, "expected_evidence": {"years": [], "evidence_only": False},
    }), 409)["detail"]
    assert wrong_effect["code"] == "BANK_IMPORT_EFFECT_CONFLICT"
    assert wrong_effect["plan"]["evidence_years"] == [2026]
    body["expected_evidence"] = {"years": [2026], "evidence_only": True}
    assert (await db_client.post(f"{manual}/confirm", json=body)).status_code == 422
    body["evidence_reason"] = "Independent CSV proof for the 2026 close"
    clock[0] += timedelta(days=1)
    confirmed = _read(await db_client.post(f"{manual}/confirm", json=body))
    assert confirmed["evidence_years"] == [2026] and confirmed["linked_entries"] == 1
    match, = confirmed["groups"][0]["evidence_matches"]
    assert match == {
        "observation": overlap["incoming"], "entry_id": entry, "action": "LINK_EXISTING",
        "reason": decision["reason"], "evidence_years": [2026],
    }
    assert _read(await db_client.post(f"{manual}/confirm", json=body)) == confirmed
    final = await _get(db_client, f"{_VERSIONS}/1")
    additions = final.pop("subsequent_evidence")
    assert final == updated and await _get(db_client, ENTRIES) == ledger
    assert await _get(db_client, vat) == quarterly_vat
    assert await _counts(admin_session_maker) == (counts[0] + 2, *counts[1:])
    assert additions[-1]["reason"] == body["evidence_reason"]
    assert additions[-1]["added_at"] == confirmed["confirmed_at"] != result["confirmed_at"]
    assert (await _plan(db_client, f"/api/v1/bank/imports/{additions[-1]['import_id']}"))[
        "confirmation"
    ] == confirmed


async def test_mixed_confirmation_rolls_back_posting_and_close_evidence(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    statement_storage: TestBankFileStorage,
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = UUID((await _complete_common(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _open_new_january_account(db_client)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company, 2026, actor, now=clock[0])
        await session.commit()
    clock[0] += timedelta(days=2)
    path = await _new_import(db_client, "xml", _camt(
        Statement("Independent February original", ALPHA, ("2026-02-01", "2026-02-28"), 1100,
                  (_movement("Processor payout", "2026-02-05", 118, 1100),)),
        Statement("January successor cash", BRAVO, _NEXT_JAN, 5,
                  (_movement("January successor cash", "2027-01-04", 5, 5),)),
    ))
    plan = await _plan(db_client, path)
    assert plan["state"] == "READY" and plan["evidence_years"] == [2026]
    assert not plan["evidence_only"]
    counts = await _counts(admin_session_maker)
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    ledger = await _get(db_client, ENTRIES)
    command = BankPostingRequest(
        expected_review_version=plan["review_version"], evidence_reason="Independent February copy",
    )
    append = bank_posting.append_close_evidence_on_snapshot

    async def fail_after_append(*args, **kwargs):
        await append(*args, **kwargs)
        raise RuntimeError("synthetic post-confirmation failure")

    async with runtime_session_maker() as session:
        with monkeypatch.context() as patch:
            patch.setattr(bank_posting, "append_close_evidence_on_snapshot", fail_after_append)
            with pytest.raises(RuntimeError, match="synthetic post-confirmation failure"):
                await bank_posting.confirm(
                    session, company, actor, UUID(plan["import_id"]), command, statement_storage,
                )
    assert await _counts(admin_session_maker) == counts
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    assert await _get(db_client, ENTRIES) == ledger
    assert (await _plan(db_client, path))["confirmation"] is None
    assert (await db_client.get(f"{path}/original")).status_code == 200
    body = command.model_dump(mode="json")
    result = _read(await db_client.post(f"{path}/confirm", json=body))
    assert result["new_entries"] == result["linked_entries"] == 1
    assert len(result["groups"][0]["evidence_matches"]) == 1
    assert result["groups"][1]["evidence_matches"] == []
    assert _read(await db_client.post(f"{path}/confirm", json=body)) == result


async def test_annual_summary_only_attaches_for_recognized_totals(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()
    clock[0] += timedelta(days=1)
    counts = await _counts(admin_session_maker)
    for ending_balance in (11, 10):
        data = _pdf_page(
            f"<p>IBAN: {ALPHA}</p><p>Reporting year: 2026</p>"
            f"<p>Opening balance: EUR 10.00</p><p>Closing balance: EUR {ending_balance}.00</p>",
            heading="Annual balance summary",
        )
        path = await _new_import(db_client, "pdf", data)
        plan = await _plan(db_client, path)
        response = await _confirm(db_client, path, plan["review_version"])
        if ending_balance == 11:
            assert plan["closed_year_conflict"] == _CLOSED
            assert _read(response, 409)["detail"] == _CLOSED
            assert await _counts(admin_session_maker) == counts
        else:
            assert plan["state"] == "READY" and plan["evidence_years"] == [2026]
            assert plan["groups"][0]["booked_movement"] is None
            result = _read(response)
            assert result["evidence_years"] == [2026]
            assert result["linked_entries"] == result["new_entries"] == 0
            assert await _counts(admin_session_maker) == (counts[0] + 1, *counts[1:])


async def test_new_history_cannot_change_a_closed_first_year_opening(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company_id = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2026, actor, now=clock[0])
        await session.commit()

    clock[0] += timedelta(days=1)
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    assert frozen["worksheet"]["balance_sheet"]["opening_basis"]["kind"] == "documented"
    earlier_period = await _new_import(db_client, "xml", _camt(Statement(
        "New prior December history, same cutoff balance", ALPHA,
        ("2025-12-01", "2025-12-31"), 10,
    )))
    plan = await _plan(db_client, earlier_period)
    assert plan["groups"][0]["state"] == "VERIFIED"
    assert plan["closed_year_conflict"] == _CLOSED
    assert _read(await _confirm(db_client, earlier_period, plan["review_version"]),
                 409)["detail"] == _CLOSED

    # A new empty worksheet identity does not establish an earlier book.
    earlier = await _book(db_client, 2025)
    body = _command(earlier, [_edit("capital", "closing", "10", "Prior-date equity evidence")])
    history = "/api/v1/reports/income-tax/2025/book-supplements"
    assert _read(await db_client.put(history, json=body), 409)["detail"] == _CLOSED
    assert _read(await db_client.post(MOVEMENTS, json={
        **DEPOSIT, "movement_date": "2025-10-12",
    }), 409)["detail"] == _CLOSED
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen


@pytest.mark.parametrize(("kind", "closed_year", "revised_year", "blocked"), [
    ("book", 2026, 2025, True),
    ("book", 2026, 2024, False),
    ("allocation", 2027, 2026, True),
    ("allocation", 2028, 2026, False),
])
async def test_first_applicability_revision_matches_predecessor_rule(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    kind: str,
    closed_year: int,
    revised_year: int,
    blocked: bool,
) -> None:
    company = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10, date=f"{closed_year}-01-01")
    await _complete_flat_bank_year(db_client, closed_year)
    clock[0] = datetime(closed_year + 1, 1, 3, tzinfo=UTC)
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company, closed_year, actor, now=clock[0])
        await session.commit()
    version_path = f"/api/v1/book-years/{closed_year}/versions/1"
    frozen = await _get(db_client, version_path)
    assert frozen["worksheet"]["balance_sheet"]["opening_basis"]["kind"] == "documented"
    vat = "/api/v1/reports/vat-return?year=2026&quarter=1"
    quarterly_vat = await _get(db_client, vat)
    worksheet = f"/api/v1/reports/income-tax/{revised_year}"
    if kind == "book":
        path, version_field = f"{worksheet}/book-supplements", "supplement_version"
        body = _command(
            await _book(db_client, revised_year), [_not_applicable("securities", "closing")],
        )
    else:
        path, version_field = f"{worksheet}/allocations", "allocation_version"
        current = await _get(db_client, worksheet)
        body = {
            "expected_version": current["allocation_version"],
            "expected_basis": current["basis_version"],
            "reason": "Synthetic review of the applicability of the books row",
            "supplement_edits": [{
                "row_id": "financial_income",
                "decision": {
                    "kind": "not_applicable",
                    "source_reference": "SYNTHETIC-APPLICABILITY",
                },
            }],
        }
    assert body["expected_version"] == 0
    preview = await db_client.post(f"{path}/preview", json=body)
    assert (await db_client.get(f"{path}/1")).status_code == 404
    save = await db_client.put(path, json=body)
    if blocked:
        detail = {
            "code": "BOOK_YEAR_CLOSED", "affected_years": [closed_year],
            "resolution": {"kind": "reopen_book_year", "year": closed_year},
        }
        assert _read(preview, 409)["detail"] == _read(save, 409)["detail"] == detail
        assert (await db_client.get(f"{path}/1")).status_code == 404
    else:
        assert _read(preview)[version_field] == 0
        assert _read(save)[version_field] == 1
        assert (await db_client.get(f"{path}/1")).status_code == 200
    assert await _get(db_client, version_path) == frozen
    assert await _get(db_client, vat) == quarterly_vat

    # Evaluate the live facts as if the year had reopened, then undo the pointer change.
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company)
        await session.execute(update(BookYear).where(BookYear.year == closed_year).values(
            active_close_version=None,
        ))
        identity = book_balance.identify_book_year(company, closed_year)
        evaluation = await book_close.evaluate_book_year_on_snapshot(
            session, identity, now=clock[0],
        )
        assert evaluation.preview.worksheet.balance_sheet.opening_basis.kind == "documented"
        assert all(issue.code != "predecessor_not_closed" for issue in evaluation.preview.issues)
        await session.rollback()
