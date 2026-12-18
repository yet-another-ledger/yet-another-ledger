"""Individually review VAT bank evidence against real RLS and year locks."""

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_bank_integration import ENTRIES, _authenticate
from test_bank_owner_integration import (
    PROFIT_LOSS,
    _classification,
    _classify,
    _post_statement,
)
from test_bank_owner_integration import statement_storage as statement_storage
from test_bank_posting_integration import ALPHA, Movement, Statement, _get, _source
from test_book_close_integration import _PREVIEW, _VERSIONS, _YEARS, _complete_common
from test_book_close_integration import clock as clock
from test_expense_bookkeeping_integration import _setup_company
from test_m12_credit_integration import _issued_standard

from jai.db import set_rls_company
from jai.services import bank_owner
from jai.services.reporting import book_close

pytestmark = pytest.mark.integration
REVIEW = "/api/v1/bank/review"
VAT_RETURN = "/api/v1/reports/vat-return?year=2026&quarter=4"
Q4 = {"tax_year": 2026, "quarter": 4}


def _row(ref: str, day: str, amount: int, before: int) -> Movement:
    return Movement(ref, day, day, day, amount, before, f"Belastingdienst {ref}")


async def test_two_january_payments_preserve_prior_year_cutoff_and_reports(
    db_client: AsyncClient, runtime_session_maker, admin_session_maker,
    clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    company = UUID(common["company_id"])
    clock[0] = datetime(2027, 2, 2, tzinfo=UTC)
    ledger = await _get(db_client, ENTRIES)
    december = next(entry for entry in ledger["entries"] if entry["amount"] == "118.00")
    prior = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=1,
        vat={**Q4, "quarter": 3, "reference": "Reviewed in December"},
    )
    assert prior.is_success, prior.text
    preview = await _get(db_client, _PREVIEW)
    assert preview["ready"], preview["issues"]
    reason_only = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=2,
        vat=prior.json()["current"]["vat"], reason="Additional audit note before close",
    )
    assert reason_only.is_success, reason_only.text
    assert (await _get(db_client, _PREVIEW))["basis_version"] == preview["basis_version"]
    period_change = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=3, vat=Q4,
    )
    assert period_change.is_success, period_change.text
    changed = await _get(db_client, _PREVIEW)
    assert changed["basis_version"] != preview["basis_version"]
    prior = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=4,
        vat=prior.json()["current"]["vat"],
    )
    assert prior.is_success, prior.text
    preview = await _get(db_client, _PREVIEW)
    before = [await _get(db_client, path) for path in (VAT_RETURN, PROFIT_LOSS)]
    rows = (_row("SYNTH-100", "2027-01-03", -100, 1198), _row("SYNTH-026", "2027-01-14", -26, 1098))
    await _post_statement(db_client, Statement(
        "Independent January statement", ALPHA, ("2027-01-01", "2027-01-31"), 1198, rows,
    ))
    entries = (await _get(db_client, f"{REVIEW}?year=2027"))["items"]
    assert {row["amount"] for row in entries} == {"-100.00", "-26.00"}
    for entry in entries:
        assert entry["classification"] == "UNCLASSIFIED"
        assert "tax_indicator" in entry["reasons"] and not entry["batch_classifiable"]

    # Classify one before and one after the prior tax year closes.
    first, second = [entry["id"] for entry in entries]
    decision = await _classify(db_client, first, "VAT_PAYMENT", vat=Q4)
    assert decision.is_success, decision.text
    assert (await _get(db_client, _PREVIEW))["basis_version"] == preview["basis_version"]
    async with runtime_session_maker() as session:
        closed = await book_close.capture_book_close(session, company, 2026, actor, now=clock[0])
        await session.commit()
    assert closed.basis_version == preview["basis_version"]
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    assert all(row["entry_id"] != first for row in frozen["at_close_evidence"]["bank_entries"])
    decision = await _classify(db_client, second, "VAT_PAYMENT", vat={**Q4, "reference": "Listed"})
    assert decision.is_success, decision.text
    january_evidence = await _classify(
        db_client, second, "VAT_PAYMENT", expected_version=1,
        vat={**Q4, "reference": "January follow-up"},
    )
    assert january_evidence.is_success, january_evidence.text
    filtered = await _get(db_client, f"{REVIEW}?year=2027&vat_tax_year=2026&vat_quarter=4")
    assert {item["id"] for item in filtered["items"]} == {first, second}
    assert [row["vat_period"] for row in filtered["items"]] == [Q4, Q4]
    for search in ("year=2026&vat_quarter=4", "year=2027&vat_quarter=3"):
        assert (await _get(db_client, f"{REVIEW}?vat_tax_year=2026&{search}"))["total"] == 0
    captured = next(
        row for row in frozen["at_close_evidence"]["bank_entries"]
        if row["entry_id"] == december["id"]
    )
    assert captured["classification_revision"]["vat"] == prior.json()["current"]["vat"]
    version = captured["classification_version"]
    blocked = await _classify(
        db_client, december["id"], "VAT_REFUND", vat=Q4, expected_version=version,
    )
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "BOOK_YEAR_CLOSED"
    invalid = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=version,
        vat=prior.json()["current"]["vat"], reason="<script>hidden</script>\u202e",
    )
    assert invalid.status_code == 422
    assert await _get(db_client, _classification(december["id"])) == prior.json()
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen

    append_evidence = bank_owner.append_closed_vat_evidence

    async def fail_after_append(session, entry, revision):
        await append_evidence(session, entry, revision)
        await session.flush()
        raise HTTPException(503, "Synthetic post-write failure")

    with monkeypatch.context() as patch:
        patch.setattr(bank_owner, "append_closed_vat_evidence", fail_after_append)
        failed = await _classify(
            db_client, december["id"], "VAT_REFUND", expected_version=version,
            vat=prior.json()["current"]["vat"],
        )
    assert failed.status_code == 503
    assert await _get(db_client, _classification(december["id"])) == prior.json()
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    evidence = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=version,
        vat={**Q4, "quarter": 3, "reference": "<b>Additional original reference</b>"},
        reason="<script>hidden</script><b>Verified after close</b>",
    )
    assert evidence.is_success, evidence.text
    assert evidence.json()["history"][:-1] == prior.json()["history"]
    assert evidence.json()["current"]["vat"]["reference"] == "Additional original reference"
    assert [await _get(db_client, path) for path in (VAT_RETURN, PROFIT_LOSS)] == before
    later = await _get(db_client, f"{_VERSIONS}/1")
    addition, = later.pop("subsequent_evidence")
    assert later == {key: value for key, value in frozen.items() if key != "subsequent_evidence"}
    assert addition == {
        "id": addition["id"], "kind": "vat_classification", "entry_id": december["id"],
        "classification_version": version + 1, "actor_id": str(actor),
        "added_at": evidence.json()["current"]["changed_at"], "reason": "Verified after close",
        "reference": "Additional original reference",
    }
    retry = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=version,
        vat=prior.json()["current"]["vat"],
    )
    assert retry.status_code == 409
    assert (await _get(db_client, f"{_VERSIONS}/1"))["subsequent_evidence"] == [addition]

    reopened = await db_client.post(f"{_YEARS}/2026/reopen", json={
        "expected_version": 1, "reason": "Reviewed after reopen", "command_id": str(uuid4()),
    })
    assert reopened.is_success, reopened.text
    while_open = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=version + 1,
        vat=Q4, reason="Corrected the period after reopening",
    )
    assert while_open.is_success, while_open.text
    open_note = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=version + 2,
        vat=Q4, reason="Another note while reopened",
    )
    assert open_note.is_success, open_note.text
    async with runtime_session_maker() as session:
        reclosed = await book_close.capture_book_close(session, company, 2026, actor, now=clock[0])
        await session.commit()
    assert reclosed.version == 2
    frozen_two = await _get(db_client, f"{_VERSIONS}/2")
    assert frozen_two["subsequent_evidence"] == []
    reason_only = await _classify(
        db_client, december["id"], "VAT_REFUND", expected_version=version + 3,
        vat=Q4, reason="<b>Additional note only</b>",
    )
    assert reason_only.is_success, reason_only.text
    new_detail = await _get(db_client, f"{_VERSIONS}/2")
    new_evidence, = new_detail.pop("subsequent_evidence")
    assert new_evidence["classification_version"] == version + 4
    assert new_evidence["reason"] == "Additional note only"
    assert new_evidence["reference"] is None
    assert new_detail == {k: v for k, v in frozen_two.items() if k != "subsequent_evidence"}
    assert (await _get(db_client, f"{_VERSIONS}/1"))["subsequent_evidence"] == [addition]

    async with admin_session_maker() as admin:
        await admin.execute(text(
            "GRANT UPDATE, DELETE, TRUNCATE ON book_close_vat_evidence TO jai_app"
        ))
        await admin.commit()
    async with runtime_session_maker() as session:
        await set_rls_company(session, uuid4())
        assert await session.scalar(text("SELECT count(*) FROM book_close_vat_evidence")) == 0
        await session.rollback()
        for statement in (
            "UPDATE book_close_vat_evidence SET classification_version = 1",
            "DELETE FROM book_close_vat_evidence",
            "TRUNCATE book_close_vat_evidence",
        ):
            await set_rls_company(session, company)
            with pytest.raises(DBAPIError, match="append-only"):
                await session.execute(text(statement))
            await session.rollback()


async def test_refund_history_immutable_and_incompatible_with_business_links(
    db_client: AsyncClient, runtime_session_maker, admin_session_maker,
) -> None:
    company, _ = await _authenticate(db_client)
    rates = (await _setup_company(db_client))["rates"]
    invoice = await _issued_standard(db_client, rates["NL standard (21%)"]["id"])
    await _source(db_client, ALPHA, 10)
    await _post_statement(db_client, Statement(
        "Synthetic receipt", ALPHA, ("2026-01-01", "2026-01-31"), 10,
        (_row("SYNTH-REFUND", "2026-01-03", 118, 10),),
    ))
    entry, = (await _get(db_client, ENTRIES))["entries"]
    entry_id = entry["id"]
    link_path = f"{ENTRIES}/{entry_id}/links"
    command = {"expected_version": 0, "reason": "Synthetic prior tracing",
               "targets": [{"id": invoice["id"], "kind": "INVOICE"}]}
    linked = await db_client.post(link_path, json=command)
    assert linked.is_success, linked.text
    linked_vat = await _classify(db_client, entry_id, "VAT_REFUND", vat=Q4)
    assert linked_vat.status_code == 409
    assert linked_vat.json()["detail"]["code"] == "BANK_VAT_BUSINESS_LINK_CONFLICT"
    assert (await db_client.post(f"{link_path}/remove", json={
        "expected_version": 1, "reason": "Corrected the synthetic link",
    })).is_success

    wrong = await _classify(db_client, entry_id, "VAT_PAYMENT", vat=Q4)
    assert wrong.status_code == 409
    assert wrong.json()["detail"]["code"] == "BANK_CLASSIFICATION_MISMATCH"
    for vat in (None, {**Q4, "quarter": 0}, {**Q4, "tax_year": "2026"}):
        assert (await _classify(db_client, entry_id, "VAT_REFUND", vat=vat)).status_code == 422
    assert (await _classify(db_client, entry_id, "BUSINESS_PAYMENT", vat=Q4)).status_code == 422
    for reference in ("", "<b></b>", "\u2067"):
        assert (await _classify(
            db_client, entry_id, "VAT_REFUND", vat={**Q4, "reference": reference},
        )).status_code == 422
    evidence = {**Q4, "reference": "<script>hidden</script> Synthetic Q4 refund"}
    refund = await _classify(
        db_client, entry_id, "VAT_REFUND", vat=evidence, reason="<b>Matched synthetic Q4</b>",
    )
    assert refund.is_success, refund.text
    assert refund.json()["current"]["vat"] == {**Q4, "reference": "Synthetic Q4 refund"}
    assert refund.json()["current"]["reason"] == "Matched synthetic Q4"
    assert [row["action"] for row in (await _get(db_client, link_path))["history"]] == [
        "CONFIRM", "REMOVE",
    ]
    relink = await db_client.post(link_path, json={**command, "expected_version": 2})
    assert relink.status_code == 409
    assert relink.json()["detail"]["code"] == "BANK_BUSINESS_LINK_VAT_CONFLICT"
    assert await _get(db_client, _classification(entry_id)) == refund.json()
    results = await asyncio.gather(*(
        _classify(
            db_client, entry_id, "VAT_REFUND", expected_version=1,
            vat={**Q4, "reference": reference},
        ) for reference in ("Synthetic concurrent A", "Synthetic concurrent B")
    ))
    assert sorted(result.status_code for result in results) == [200, 409]
    latest = await _get(db_client, _classification(entry_id))
    assert latest["history"][0] == refund.json()["current"]
    assert latest["current"]["version"] == 2

    async with admin_session_maker() as admin:
        await admin.execute(text(
            "GRANT UPDATE, DELETE, TRUNCATE ON bank_classification_vat, "
            "book_close_vat_evidence, annual_vat_settlement TO jai_app"
        ))
        await admin.commit()
    async with runtime_session_maker() as session:
        await set_rls_company(session, uuid4())
        assert await session.scalar(text("SELECT count(*) FROM bank_classification_vat")) == 0
        await session.rollback()
        for statement in (
            "UPDATE bank_classification_vat SET quarter = 3",
            "DELETE FROM bank_classification_vat",
            "TRUNCATE bank_classification_vat, book_close_vat_evidence, annual_vat_settlement",
        ):
            await set_rls_company(session, company)
            with pytest.raises(DBAPIError, match="append-only"):
                await session.execute(text(statement))
            await session.rollback()
