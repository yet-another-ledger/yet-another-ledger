"""Bank suggestions and competing allocations through RLS-authorized production routes."""

import asyncio
import logging
from decimal import Decimal
from xml.sax.saxutils import escape

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine
from test_bank_import_integration import statement_storage as statement_storage
from test_bank_integration import ENTRIES, _authenticate
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    YEAR,
    Movement,
    Statement,
    _camt,
    _get,
    _new_import,
    _ready,
    _source,
)
from test_expense_bookkeeping_integration import _create_category, _create_expense, _setup_company
from test_m12_credit_integration import _issued_standard
from test_m12_refund_integration import _pay

pytestmark = pytest.mark.integration
REVIEW = "/api/v1/bank/review"


async def _posted(db_client, account, rows):
    await _ready(db_client, await _new_import(
        db_client, "xml", _camt(Statement("Synthetic receipts", account, YEAR, 0, rows)),
    ))


@pytest.mark.parametrize(("marker", "reason"), [
    ("reversal", "reversal_indicator"),
    ("platform payout", "platform_indicator"),
    ("tax authority", "tax_indicator"),
    ("private", "private_indicator"),
])
async def test_payment_reference_risk_prevents_promotion(
    db_client: AsyncClient, statement_storage, marker, reason,
):
    await _authenticate(db_client)
    vat = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, vat)
    payment, = (await _pay(db_client, invoice["id"], "120"))["items"]
    await _source(db_client, ALPHA, 0)
    day = "2026-02-02"
    reference = f"{marker} {invoice['invoice_number']}"
    await _posted(db_client, ALPHA, (Movement(reference, day, day, day, 120, 0, "Receipt"),))

    row, = (await _get(db_client, REVIEW))["items"]
    assert row["match"]["status"] == "needs_review"
    assert row["match"]["suggested"]["id"] == payment["id"]
    assert row["match"]["suggested"]["match_sources"] == ["REFERENCE"]
    assert reason in row["reasons"]


@pytest.mark.parametrize(("description", "reversed_flag", "possible"), [
    ("Ordinary incoming transfer", False, False),
    ("Synthetic return", True, True),
    ("Synthetic reversal", False, True),
])
async def test_reversal_blocks_matching_on_both_sides_across_filters(
    db_client: AsyncClient, statement_storage, description, reversed_flag, possible,
):
    await _authenticate(db_client)
    data = await _setup_company(db_client)
    category = await _create_category(db_client)
    day, earlier = "2026-02-02", "2026-01-10"
    purchase = await _create_expense(
        db_client, category_id=category["id"],
        vat_treatment_id=data["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"],
        vat_rate_id=data["rates"]["NL standard (21%)"]["id"],
        expense_date=day, reference="P-121", supplier_name="Synthetic supplier", paid_by="BUSINESS",
    )
    await _source(db_client, ALPHA, 200)
    rows = (
        Movement("older-debit", earlier, earlier, earlier, -121, 200, "Older debit"),
        Movement("original-debit", day, day, day, -121, 79, "Paid P-121"),
        Movement("credit", day, day, day, 121, -42, description, reversed=reversed_flag),
        Movement("unrelated", day, day, day, 12, 79, "Unrelated credit"),
    )
    await _ready(db_client, await _new_import(
        db_client, "xml", _camt(Statement("Synthetic reversal", ALPHA, YEAR, 200, rows)),
    ))
    before = await _get(db_client, REVIEW)
    posted = {row["description"]: row for row in before["items"]}
    original, credit = posted["Paid P-121"], posted[description]
    original_id, credit_id = original["id"], credit["id"]
    assert original["match"]["status"] == ("needs_review" if possible else "high_confidence")
    assert original["match"]["suggested"]["id"] == purchase["id"]
    assert ("reversal_indicator" in credit["reasons"]) == possible
    for row, counterpart in ((original, credit), (credit, original)):
        related = [group["related_entry_ids"] for group in row["risk_groups"]
                   if group["reason"] == "possible_counter_entry"]
        assert related == ([[counterpart["id"]]] if possible else [])
        assert "confirmed_reversal" not in row["reasons"]
    credit_detail = await _get(db_client, f"{REVIEW}/{credit_id}")
    assert credit_detail["reversal_candidate_ids"] == ([original_id] if possible else [])

    async def record_reversal(original_entry_id: str, expected_version: int) -> None:
        response = await db_client.put(f"{ENTRIES}/{credit_id}/review", json={
            "action": "record_reversal", "expected_version": expected_version,
            "original_entry_id": original_entry_id, "reason": "Synthetic statement verified",
        })
        assert response.status_code == 200, response.text

    await record_reversal(original_id, 0)
    filtered = await db_client.post(f"{REVIEW}/search", json={"text": "Paid P-121"})
    assert filtered.status_code == 200, filtered.text
    filtered_row, = filtered.json()["items"]
    assert filtered_row["id"] == original_id
    assert filtered.json()["counts"]["high_confidence"] == 0
    assert (await _get(db_client, f"{REVIEW}?view=high_confidence"))["items"] == []

    for entry_id, partner_id in ((original_id, credit_id), (credit_id, original_id)):
        detail = await _get(db_client, f"{REVIEW}/{entry_id}")
        assert "confirmed_reversal" in detail["reasons"]
        group, = (group for group in detail["risk_groups"]
                  if group["reason"] == "confirmed_reversal")
        assert group["related_entry_ids"] == [partner_id]
        assert Decimal(group["signed_total"]) == Decimal(0)
        assert {related["id"] for related in detail["related_entries"]} == {partner_id}
        assert "conflicting_decision" in detail["match"]["reasons"]
        assert detail["match"]["suggested"] is None
        if entry_id == original_id:
            assert detail["match"] == filtered_row["match"]
            search = await db_client.post(
                f"{ENTRIES}/{entry_id}/links/search", json={"text": "P-121"},
            )
            assert search.status_code == 200, search.text
            assert search.json()["match"] == detail["match"]
            candidate, = search.json()["candidates"]
            assert candidate["id"] == purchase["id"]

    # A current decision can replace the confirmed relation with one outside the risk window.
    older_id = posted["Older debit"]["id"]
    await record_reversal(older_id, 1)
    after = await _get(db_client, REVIEW)
    assert after["signed_total"] == before["signed_total"]
    assert {row["id"]: row["amount"] for row in after["items"]} == {
        row["id"]: row["amount"] for row in before["items"]
    }
    after_by_id = {row["id"]: row for row in after["items"]}
    assert "confirmed_reversal" in after_by_id[older_id]["reasons"]
    assert "confirmed_reversal" not in after_by_id[original_id]["reasons"]
    assert after_by_id[original_id]["match"] == original["match"]


async def test_marked_debit_blocks_promotion_of_its_possible_original_receipt(
    db_client: AsyncClient, statement_storage,
):
    await _authenticate(db_client)
    vat = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, vat)
    payment, = (await _pay(db_client, invoice["id"], "120"))["items"]
    await _source(db_client, ALPHA, 0)
    day, next_day = "2026-02-02", "2026-02-03"
    await _posted(db_client, ALPHA, (
        Movement("receipt", day, day, day, 120, 0, invoice["invoice_number"]),
        Movement("return", next_day, next_day, next_day, -120, 120, "Return", reversed=True),
        Movement("unrelated", next_day, next_day, next_day, 12, 0, "Unrelated credit"),
    ))

    rows = {row["description"]: row for row in (await _get(db_client, REVIEW))["items"]}
    receipt, debit = rows[invoice["invoice_number"]], rows["Return"]
    assert receipt["match"]["status"] == "needs_review"
    assert receipt["match"]["suggested"]["id"] == payment["id"]
    assert receipt["risk_groups"][0]["related_entry_ids"] == [debit["id"]]
    assert receipt["risk_groups"][0]["reason"] == "possible_counter_entry"
    assert "confirmed_reversal" not in receipt["reasons"]
    assert "reversal_indicator" in debit["reasons"]


@pytest.mark.parametrize(("remittance", "status"), [
    ("<Strd><CdtrRefInf><Ref>OTHER-999</Ref></CdtrRefInf></Strd>", "needs_review"),
    ("<Strd><CdtrRefInf><Ref>P-1‮21</Ref></CdtrRefInf></Strd>", "needs_review"),
    ("<Strd><CdtrRefInf><Ref>p-121</Ref></CdtrRefInf></Strd>", "high_confidence"),
    ("<Strd><CdtrRefInf><Ref>NOTPROVIDED</Ref></CdtrRefInf></Strd>", "high_confidence"),
    ("<Ustrd>OTHER-999</Ustrd>", "high_confidence"),
])
async def test_purchase_matching_distinguishes_camt_creditor_reference_from_free_text(
    db_client: AsyncClient, statement_storage, remittance, status,
):
    await _authenticate(db_client)
    data = await _setup_company(db_client)
    category = await _create_category(db_client)
    day = "2026-02-02"
    purchase = await _create_expense(
        db_client, category_id=category["id"],
        vat_treatment_id=data["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"],
        vat_rate_id=data["rates"]["NL standard (21%)"]["id"],
        expense_date=day, reference="P-121", supplier_name="Synthetic supplier", paid_by="BUSINESS",
    )
    await _source(db_client, ALPHA, 200)
    debit = Movement("debit", day, day, day, -121, 200, "Debit")
    synthetic = _camt(Statement("Synthetic purchase", ALPHA, YEAR, 200, (debit,))).replace(
        b"<Ustrd>Debit</Ustrd></RmtInf>",
        (f"{remittance}</RmtInf><RltdPties><Cdtr><Pty><Nm>Synthetic supplier</Nm>"
         "</Pty></Cdtr></RltdPties>").encode(),
    )
    await _ready(db_client, await _new_import(db_client, "xml", synthetic))

    row, = (await _get(db_client, REVIEW))["items"]
    assert row["match"]["status"] == status
    candidate = row["match"]["suggested"]
    assert candidate["id"] == purchase["id"]
    assert "exact_party" in candidate["reasons"]
    assert ("reference_conflict" in candidate["reasons"]) == (status == "needs_review")
    if "‮" in remittance:
        assert candidate["match_sources"] == []


@pytest.mark.parametrize(("supplier", "party", "exact", "mismatch"), [
    ("Synthetic supplier<West>", "Synthetic supplier", False, True),
    ("Synthetic supplier", "Synthetic supplier<West>", False, True),
    ("Synthetic supplier", " SYNTHETIC    SUPPLIER ", True, False),
    ("Synthetic supplier", None, False, False),
])
async def test_purchase_matching_compares_original_party_but_displays_clean_text(
    db_client: AsyncClient, statement_storage, supplier, party, exact, mismatch,
):
    await _authenticate(db_client)
    data = await _setup_company(db_client)
    category = await _create_category(db_client)
    day = "2026-02-02"
    purchase = await _create_expense(
        db_client, category_id=category["id"],
        vat_treatment_id=data["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"],
        vat_rate_id=data["rates"]["NL standard (21%)"]["id"],
        expense_date=day, supplier_name=supplier, paid_by="BUSINESS",
    )
    await _source(db_client, ALPHA, 200)
    debit = Movement("debit", day, day, day, -121, 200, "Debit")
    synthetic = _camt(Statement("Synthetic purchase", ALPHA, YEAR, 200, (debit,)))
    if party is not None:
        synthetic = synthetic.replace(b"</RmtInf>", (
            f"</RmtInf><RltdPties><Cdtr><Pty><Nm>{escape(party)}</Nm></Pty></Cdtr></RltdPties>"
        ).encode())
    await _ready(db_client, await _new_import(db_client, "xml", synthetic))

    row, = (await _get(db_client, REVIEW))["items"]
    assert row["match"]["status"] == ("high_confidence" if exact else "needs_review")
    detail = await _get(db_client, f"{REVIEW}/{row['id']}")
    candidate, = detail["candidates"]
    assert candidate["id"] == purchase["id"]
    assert candidate["label"] == "Synthetic supplier"
    assert {"exact_amount", "within_seven_days"} <= set(candidate["reasons"])
    assert ("exact_party" in candidate["reasons"]) == exact
    assert ("party_mismatch" in candidate["reasons"]) == mismatch
    assert "<West>" not in str(detail)
    if party == "Synthetic supplier<West>":
        response = await db_client.post(f"{REVIEW}/search", json={"text": "Synthetic supplier"})
        assert response.status_code == 200, response.text
        found, = response.json()["items"]
        hit, = found["evidence_matches"]
        field, = hit["fields"]
        assert field["value"] == "Synthetic supplier"
    if exact:
        conflicting = synthetic.replace(
            escape(party).encode(), b"Synthetic supplier&lt;West&gt;",
        )
        await _ready(db_client, await _new_import(db_client, "xml", conflicting))
        revised, = (await _get(db_client, REVIEW))["items"]
        assert revised["id"] == row["id"]
        assert revised["match"]["status"] == "needs_review"
        assert "bank_evidence_conflict" in revised["reasons"]


async def test_incoming_payment_reference_is_not_created_by_display_cleanup(
    db_client: AsyncClient, statement_storage,
):
    await _authenticate(db_client)
    vat = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, vat)
    payment, = (await _pay(db_client, invoice["id"], "120"))["items"]
    await _source(db_client, ALPHA, 0)
    day = "2026-02-02"
    number = invoice["invoice_number"]
    split = len(number) // 2
    reference = f"{number[:split]}<b></b>{number[split:]}"
    await _posted(db_client, ALPHA, (Movement("receipt", day, day, day, 120, 0, reference),))

    row, = (await _get(db_client, REVIEW))["items"]
    assert row["match"]["status"] == "needs_review"
    assert row["match"]["suggested"] is None
    result = await db_client.post(f"{ENTRIES}/{row['id']}/links/search", json={"kind": "PAYMENT"})
    assert result.status_code == 200, result.text
    candidate, = result.json()["candidates"]
    assert candidate["id"] == payment["id"]
    assert candidate["match_sources"] == []
    assert row["description"] == number


@pytest.mark.parametrize(("amount", "difference", "status"), [
    ("119.999", "0.001", "needs_review"),
    ("120.001", "-0.001", "needs_review"),
    ("120.000", "0.000", "high_confidence"),
])
async def test_payment_suggestion_and_confirmation_agree_at_full_precision(
    db_client: AsyncClient, statement_storage, amount, difference, status,
):
    await _authenticate(db_client)
    vat = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, vat)
    payment, = (await _pay(db_client, invoice["id"], amount))["items"]
    await _source(db_client, ALPHA, 0)
    day = "2026-02-02"
    await _posted(db_client, ALPHA, (
        Movement("receipt", day, day, day, 120, 0, f"Paid {invoice['invoice_number']}"),
    ))

    row, = (await _get(db_client, REVIEW))["items"]
    assert row["match"]["status"] == status
    candidate = row["match"]["suggested"]
    assert candidate["id"] == payment["id"]
    assert Decimal(candidate["difference"]) == Decimal(difference)
    path = f"{ENTRIES}/{row['id']}/links"
    search = await db_client.post(f"{path}/search", json={})
    assert search.status_code == 200, search.text
    assert search.json()["match"]["suggested"]["difference"] == candidate["difference"]

    confirm = await db_client.post(path, json={
        "expected_version": 0, "reason": "Synthetic receipt reviewed individually",
        "targets": [{"id": payment["id"], "kind": "PAYMENT"}],
    })
    assert confirm.status_code == 200, confirm.text
    confirmed = confirm.json()["confirmed"]
    assert Decimal(confirmed["business_amount"]) == Decimal(amount)
    assert confirmed["difference"] == candidate["difference"]


async def test_hidden_competitor_and_concurrent_partial_capacity(
    db_client: AsyncClient, statement_storage, caplog: pytest.LogCaptureFixture,
):
    await _authenticate(db_client)
    vat = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, vat)
    payment, = (await _pay(db_client, invoice["id"], "120"))["items"]
    alpha = await _source(db_client, ALPHA, 0)
    await _source(db_client, BRAVO, 0)
    number = invoice["invoice_number"]
    name = "Synthetic Maple Workshop"
    first = Movement("receipt-a", "2026-02-02", "2026-02-02", "2026-02-02",
                     120, 0, f"{name} {number} {ALPHA}")
    second = Movement("receipt-b", "2026-02-04", "2026-02-04", "2026-02-04",
                      120, 0, f"Independent imported notice for {number}")
    await _posted(db_client, ALPHA, (first,))
    row, = (await _get(db_client, f"{REVIEW}?view=high_confidence"))["items"]
    assert row["match"]["suggested"]["id"] == payment["id"]
    await _posted(db_client, BRAVO, (second,))
    ids = {item["description"]: item["id"] for item in (await _get(db_client, ENTRIES))["entries"]}
    a_id, b_id = ids[first.description], ids[second.description]
    with caplog.at_level(logging.INFO):
        caplog.clear()
        for term in (name, ALPHA):
            filtered = await db_client.post(f"{REVIEW}/search", json={
                "source_id": alpha, "page_size": 1, "text": term,
            })
            assert filtered.status_code == 200, filtered.text
            assert term not in str(filtered.request.url)
            row, = filtered.json()["items"]
            assert row["id"] == a_id
            assert row["match"]["status"] == "needs_review"
            assert row["match"]["competing_entry_ids"] == [b_id]
            found = await db_client.post(f"{ENTRIES}/{a_id}/links/search", json={"text": term})
            assert found.status_code == 200, found.text
            assert term not in str(found.request.url)
        assert all(term not in caplog.text for term in (name, ALPHA))

    body = {"expected_version": 0, "reason": "Synthetic manual receipt allocation",
            "targets": [{"id": payment["id"], "kind": "PAYMENT", "allocated_amount": "75"}]}
    results = await asyncio.gather(*(db_client.post(f"{ENTRIES}/{id_}/links", json=body)
                                     for id_ in (a_id, b_id)))
    ok, conflict = sorted(results, key=lambda reply: reply.status_code)
    assert ok.status_code == 200, ok.text
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["code"] == "BANK_BUSINESS_LINK_CAPACITY_EXCEEDED"
    other_path = conflict.request.url.path
    snapshot = await db_client.post(f"{other_path}/search", json={"kind": "PAYMENT"})
    candidate, = snapshot.json()["candidates"]
    assert Decimal(candidate["available_amount"]) == Decimal("45")
    assert "target_in_use" in candidate["reasons"]

    overlap = await db_client.post(other_path, json={**body, "targets": [{
        "id": invoice["id"], "kind": "INVOICE", "allocated_amount": "10",
    }]})
    assert overlap.status_code == 409
    assert overlap.json()["detail"]["code"] == "BANK_BUSINESS_LINK_OVERLAPPING_TARGETS"
    body["targets"][0]["allocated_amount"] = "45"
    partial = await db_client.post(other_path, json=body)
    assert partial.status_code == 200, partial.text
    saved, = (await _get(db_client, f"/api/v1/invoices/{invoice['id']}/payments"))["items"]
    assert saved == payment


async def test_review_thousand_rows_has_bounded_statement_count(
    db_client: AsyncClient, statement_storage, runtime_db_engine: AsyncEngine,
):
    await _authenticate(db_client)
    vat = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, vat)
    await _pay(db_client, invoice["id"], "120")
    await _source(db_client, ALPHA, 0)
    rows = (Movement("receipt", "2026-02-02", "2026-02-02", "2026-02-02", 120, 0,
                     f"Receipt {invoice['invoice_number']}"), *(
        Movement(f"term-{index}", "2026-02-03", "2026-02-03", "2026-02-03", 1, 120 + index,
                 f"Unique synthetic item {index}") for index in range(999)
    ))
    await _posted(db_client, ALPHA, rows)
    statements = []

    def ran_statement(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    event.listen(runtime_db_engine.sync_engine, "before_cursor_execute", ran_statement)
    try:
        high = await db_client.post(f"{REVIEW}/search", json={
            "view": "high_confidence", "page_size": 1,
        })
    finally:
        event.remove(runtime_db_engine.sync_engine, "before_cursor_execute", ran_statement)
    assert high.status_code == 200, high.text
    assert len(statements) <= 24, len(statements)
    assert high.json()["counts"]["all"] == 1000
    assert high.json()["counts"]["no_match"] == 999
    assert high.json()["counts"]["high_confidence"] == 1
    assert high.json()["items"][0]["match"]["suggested"]["id"]
    unmatched = await _get(db_client, f"{REVIEW}?view=no_match&page_size=1")
    assert unmatched["total"] == 999
