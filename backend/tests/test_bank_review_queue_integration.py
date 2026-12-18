"""Review distinct posted movements while preserving the M21 annual basis."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    JAN,
    JAN_ROW,
    Statement,
    _camt,
    _get,
    _new_import,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _setup

from jai.config import get_settings
from jai.db import set_rls_company
from jai.models.bank_review import BankEntryReviewRevision
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.services import book_guard
from jai.services.reporting import book_balance
from jai.services.reporting.book_close_snapshot import FrozenBooks

pytestmark = pytest.mark.integration
REVIEW = "/api/v1/bank/review"
PREVIEW = "/api/v1/book-years/2026/preview"


def _command(entry: dict) -> str:
    return f"/api/v1/bank/entries/{entry['id']}/review"


def _classification(entry: dict) -> str:
    return f"/api/v1/bank/entries/{entry['id']}/classification"


async def _supplier_entries(client: AsyncClient) -> dict[str, dict]:
    await _source(client, ALPHA, 100)
    movements = (
        replace(JAN_ROW, ref="synthetic-debit-1", amount=-20, description="Synthetic debit one"),
        replace(JAN_ROW, ref="synthetic-debit-2", amount=-20, before=80,
                description="Synthetic debit two"),
        replace(JAN_ROW, ref="synthetic-credit-1", before=60,
                description="Synthetic supplier credit",
                reversed=True),
    )
    raw = _camt(Statement("Supplier evidence", ALPHA, JAN, 100, movements))
    raw = raw.replace(
        b"<RmtInf><Ustrd>Synthetic debit",
        b"<RltdPties><Cdtr><Pty><Nm>Synthetic Supplier</Nm></Pty></Cdtr></RltdPties>"
        b"<RmtInf><Ustrd>Synthetic debit",
    ).replace(
        b"<RmtInf><Ustrd>Synthetic supplier credit",
        b"<RltdPties><Dbtr><Pty><Nm> synthetic  supplier </Nm></Pty></Dbtr></RltdPties>"
        b"<RmtInf><Ustrd>Synthetic supplier credit",
    )
    await _ready(client, await _new_import(client, "xml", raw))
    return {row["description"]: row for row in (await _get(client, REVIEW))["items"]}


def _blockers(preview: dict) -> set[tuple[str, str]]:
    return {
        (item["code"], item["source"]["id"])
        for item in preview["issues"] if item["severity"] == "blocker"
    }


async def test_locate_worklist_anchor_and_filtered_successor(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    rows = await _supplier_entries(db_client)
    ordered = sorted(rows.values(), key=lambda row: row["id"])
    origin, successor = ordered[1:]
    filters = {
        "year": 2026, "view": "unclassified", "page_size": 1, "anchor_entry_id": origin["id"],
    }

    async def locate(**overrides: str) -> dict:
        response = await db_client.post(f"{REVIEW}/search", json={**filters, **overrides})
        assert response.status_code == 200, response.text
        return response.json()

    result = await locate()
    assert result["page"] == 2
    assert result["anchor_result_id"] == result["items"][0]["id"] == origin["id"]
    response = await db_client.put(_classification(origin), json={
        "expected_version": 0, "classification": "BUSINESS_PAYMENT",
        "reason": "Verified synthetic movement",
    })
    assert response.status_code == 200, response.text
    result = await locate()
    assert result["page"] == 2
    assert result["anchor_result_id"] == result["items"][0]["id"] == successor["id"]
    assert (await locate(text=ordered[0]["description"]))["anchor_result_id"] is None
    assert (await locate(anchor_entry_id=str(uuid4())))["anchor_result_id"] is None


async def test_supplier_group_deferral_classification_and_explicit_follow_up(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    rows = await _supplier_entries(db_client)
    credit = rows["Synthetic supplier credit"]
    debit = rows["Synthetic debit one"]
    debit_two = rows["Synthetic debit two"]
    before = await _get(db_client, PREVIEW)
    original = _blockers(before)
    queue = await _get(db_client, f"{REVIEW}?year=2026&view=needs_review&page_size=1")
    assert queue["total"] == 3 and queue["signed_total"] == "-20.00"
    group = next(
        item for item in credit["risk_groups"] if item["reason"] == "opposing_supplier_movement"
    )
    assert set(group["related_entry_ids"]) == {debit["id"], debit_two["id"]}
    assert group["signed_total"] == "-20.00"
    assert "duplicate_charge" in debit["reasons"]
    assert "reversal_indicator" in credit["reasons"]
    detail = await _get(db_client, f"{REVIEW}/{credit['id']}?year=2026")
    assert detail["review"]["current"] is None
    assert detail["close_severity"] == "blocker"
    assert set(detail["reversal_candidate_ids"]) == {debit["id"], debit_two["id"]}
    related = {item["id"]: item for item in detail["related_entries"]}
    assert related[debit["id"]]["reference"] == "synthetic-debit-1-book"
    assert related[debit_two["id"]]["reference"] == "synthetic-debit-2-book"
    assert related[debit["id"]]["location"] != related[debit_two["id"]]["location"]

    async def review(action: str, version: int, **fields: object) -> dict:
        response = await db_client.put(_command(credit), json={
            "action": action, "expected_version": version, "reason": "Synthetic review", **fields,
        })
        assert response.status_code == 200, response.text
        return response.json()["current"]

    assert (await db_client.put(_command(credit), json={
        "action": "resume", "expected_version": 0, "reason": "Wait", "review_date": JAN[0],
    })).status_code == 422
    assert (await review("defer", 0, review_date="2026-07-12"))["review_date"] == "2026-07-12"
    deferred = await _get(db_client, f"{REVIEW}?year=2026&view=deferred")
    assert [row["id"] for row in deferred["items"]] == [credit["id"]]
    assert deferred["counts"]["unclassified"] == 3
    assert deferred["items"][0]["close_severity"] == "blocker"
    after_deferral = await _get(db_client, PREVIEW)
    assert _blockers(after_deferral) == original
    assert after_deferral["basis_version"] == before["basis_version"]
    group, = (item for item in after_deferral["issue_groups"] if item["kind"] == "classification")
    assert group["count"] == 3
    deferred_source, = (item for item in group["sources"] if item["deferred"])
    deferred_issue = after_deferral["issues"][deferred_source["issue_indices"][0]]
    assert deferred_issue["source"]["id"] == credit["id"]
    assert not (await review("resume", 1))["deferred"]

    assert (await review("record_reversal", 2, original_entry_id=debit["id"]))[
        "reversal_entry_id"
    ] == debit["id"]
    assert (await review("require_document", 3, related_entry_ids=[debit_two["id"]]))[
        "document_follow_up"
    ]
    assert (await review("defer", 4))["deferred"]
    response = await db_client.put(_classification(credit), json={
        "expected_version": 0, "classification": "BUSINESS_PAYMENT",
        "reason": "Verified synthetic supplier receipt",
    })
    assert response.status_code == 200, response.text
    snapshot = await _get(db_client, f"{REVIEW}/{credit['id']}?year=2026")
    assert snapshot["classification"] == "BUSINESS_PAYMENT"
    assert snapshot["document_follow_up"] and not snapshot["deferred"]
    assert snapshot["close_severity"] == "notice"
    assert snapshot["review"]["current"]["action"] == "classified"
    assert snapshot["review"]["current"]["classification_version"] == 1
    assert snapshot["review"]["current"]["previous_version"] == 5
    assert snapshot["review"]["current"]["document_related_entry_ids"] == [debit_two["id"]]
    assert snapshot["review"]["current"]["reversal_entry_id"] == debit["id"]
    assert _blockers(await _get(db_client, PREVIEW)) == {
        (code, key) for code, key in original
        if key != credit["id"] or code != "classification_unresolved"
    }
    needs_review = await _get(db_client, f"{REVIEW}?year=2026&view=needs_review")
    assert needs_review["total"] == 3
    assert await review("defer", 6)
    assert await review("resume", 7)
    assert not (await review("resolve_document", 8))["document_follow_up"]
    classified = await _get(db_client, f"{REVIEW}?year=2026&view=classified&link_status=unlinked")
    assert [row["id"] for row in classified["items"]] == [credit["id"]]
    assert (await review("require_document", 9))["document_related_entry_ids"] == []
    final = await _get(db_client, f"{REVIEW}/{credit['id']}")
    assert final["classification_version"] == 1
    assert final["review"]["history"][3]["document_follow_up"]
    assert final["review"]["history"][3]["document_related_entry_ids"] == [debit_two["id"]]
    assert len((await _get(db_client, REVIEW))["items"]) == 3


async def test_transfer_and_manual_risks_across_account_and_direction_filters(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    alpha = await _source(db_client, ALPHA, 100)
    await _source(db_client, BRAVO, 0)
    manual_response = await db_client.post("/api/v1/bank/owner-movements", json={
        "movement_date": JAN_ROW.booking, "amount": "20.00", "direction": "DRAWING",
        "explanation": "Synthetic manual owner movement",
    })
    assert manual_response.status_code in {200, 201}, manual_response.text
    debit = replace(JAN_ROW, ref="test-transfer-out", amount=-20, description="Test payment")
    credit = replace(JAN_ROW, ref="test-transfer-in", before=0, description="Synthetic receipt")
    raw = _camt(Statement("Sender", ALPHA, JAN, 100, (debit,)),
                Statement("Receiver", BRAVO, JAN, 0, (credit,)))
    await _ready(db_client, await _new_import(db_client, "xml", raw))
    incoming, = (await _get(db_client, f"{REVIEW}?direction=inflow"))["items"]
    queue = await _get(db_client, f"{REVIEW}?source_id={alpha}&view=needs_review&direction=outflow")
    outgoing, = queue["items"]
    groups = {group["reason"]: group for group in outgoing["risk_groups"]}
    assert groups["possible_own_transfer"]["related_entry_ids"] == [incoming["id"]]
    assert groups["possible_own_transfer"]["signed_total"] == "0.00"
    assert groups["manual_owner_candidate"]["related_movement_ids"] == [
        manual_response.json()["current"]["id"],
    ]
    assert incoming["classification"] == outgoing["classification"] == "UNCLASSIFIED"


async def test_competing_edits_year_guard_and_runtime_rls(
    db_client: AsyncClient, statement_storage, runtime_session_maker, admin_session_maker,
):
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    movements = await _supplier_entries(db_client)
    entry = movements["Synthetic supplier credit"]
    debit = movements["Synthetic debit one"]
    responses = await asyncio.gather(*[
        db_client.put(_command(entry), json={
            "action": "defer", "expected_version": 0, "reason": reason,
        }) for reason in ("First observer", "Second observer")
    ])
    assert sorted(result.status_code for result in responses) == [200, 409]
    stale = next(result.json()["detail"] for result in responses if result.status_code == 409)
    assert stale == {"code": "BANK_REVIEW_STALE", "current_version": 1, "entry_id": entry["id"]}
    assert (await db_client.put(_command(entry), json={
        "action": "record_reversal", "expected_version": 1, "reason": "Unknown original",
        "original_entry_id": str(uuid4()),
    })).status_code == 404

    # Reproduce the grants made when application roles are provisioned again.
    app_role = get_settings().postgres_app_user
    assert app_role and app_role.isidentifier()
    async with admin_session_maker() as session:
        await session.execute(text(
            f'GRANT UPDATE, DELETE ON bank_entry_review_revision TO "{app_role}"'
        ))
        await session.commit()
    async with runtime_session_maker() as session:
        await set_rls_company(session, uuid4())
        assert not list(await session.scalars(select(BankEntryReviewRevision)))
        await session.rollback()
        await set_rls_company(session, company_id)
        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(text("UPDATE bank_entry_review_revision SET reason = 'tampered'"))
        await session.rollback()
        await set_rls_company(session, company_id)
        with pytest.raises(DBAPIError, match="requires a new revision"):
            await session.execute(text("""
                INSERT INTO bank_entry_review_document_entry (
                    company_id, entry_id, version, related_entry_id
                ) VALUES (:company, :entry, 1, :related)
            """), {"company": company_id, "entry": UUID(entry["id"]), "related": UUID(debit["id"])})
        await session.rollback()
        await set_rls_company(session, company_id)
        with pytest.raises(DBAPIError, match="same-company actor"):
            await session.execute(text("""
                INSERT INTO bank_entry_review_revision (
                    company_id, entry_id, version, previous_version, action, reason,
                    actor_id, changed_at, classification_version, deferred, document_follow_up
                ) VALUES (
                    :company, :entry, 2, 1, 'resume', 'Cross-tenant', :actor, now(), 0, false, false
                )
            """), {"company": company_id, "entry": UUID(entry["id"]), "actor": uuid4()})

    preview = await _get(db_client, PREVIEW)
    identity = book_balance.identify_book_year(company_id, 2026)
    snapshot = FrozenBooks.model_validate({
        "worksheet": preview["worksheet"], "coverage": [],
        "at_close_evidence": {
            "book_rows": [], "accrual_sources": [], "bank_entries": [],
            "book_supplement_revisions": [], "allocation_revisions": [],
        },
    })
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company_id)
        await book_balance.ensure_book_year(session, identity, "EUR")
        session.add(BookCloseVersionRecord(
            company_id=company_id, book_year_id=identity.id, version=1, id=uuid4(),
            actor_id=actor_id, closed_at=datetime(2027, 1, 2, tzinfo=UTC), country_code="NL",
            availability=snapshot.worksheet.availability,
            availability_key=snapshot.worksheet.availability_key,
            edition_version=snapshot.worksheet.edition.version
            if snapshot.worksheet.edition else None,
            basis_version=preview["basis_version"], payload=snapshot.model_dump(mode="json"),
        ))
        await session.flush()
        await session.execute(update(BookYear).where(BookYear.id == identity.id).values(
            active_close_version=1, close_version_counter=1,
        ))
        await session.commit()
    result = await db_client.put(_command(entry), json={
        "action": "resume", "expected_version": 1, "reason": "A closed-year edit",
    })
    assert result.status_code == 409
    assert result.json()["detail"]["code"] == "BOOK_YEAR_CLOSED"
    detail = await _get(db_client, f"{REVIEW}/{entry['id']}")
    assert detail["review"]["current"]["deferred"]
    assert len(detail["review"]["history"]) == 1
    assert detail["review_actions"] == []
    assert detail["review_closed_year"] == result.json()["detail"]
