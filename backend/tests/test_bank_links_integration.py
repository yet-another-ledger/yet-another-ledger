"""Verify trace-only bank links through real imports and the runtime role."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from test_bank_import_integration import statement_storage as statement_storage
from test_bank_integration import ENTRIES, _authenticate
from test_bank_posting_integration import (
    ALPHA,
    YEAR,
    Movement,
    Statement,
    _approve_csv,
    _camt,
    _csv,
    _get,
    _new_import,
    _ready,
    _source,
)
from test_expense_bookkeeping_integration import _create_category, _create_expense, _setup_company
from test_m12_advance_integration import _additional_formal_quote
from test_m12_credit_integration import _issued_standard
from test_m12_final_integration import _issued_advance
from test_m12_refund_integration import _issue_full_credit, _pay

from jai.db import set_rls_company

pytestmark = pytest.mark.integration
PROFIT_LOSS = "/api/v1/reports/profit-loss?from=2026-01-01&to=2026-12-31"


def _link_path(entry: dict) -> str:
    return f"{ENTRIES}/{entry['id']}/links"


async def test_exact_invoice_suggestions_preserve_all_matches_and_ignore_prefixes(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    tax = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    first, second = [await _issued_standard(db_client, tax) for _ in range(2)]
    a, b = first["invoice_number"], second["invoice_number"]
    source = await _source(db_client, ALPHA, 0)
    rows = (
        Movement(a, "2026-02-01", "2026-02-01", "2026-02-01", 118, 0, f"Paid ({b})."),
        Movement("batch-a", "2026-02-02", "2026-02-02", "2026-02-02", 1, 118, f"Prefix {a}0"),
        Movement("batch-b", "2026-02-03", "2026-02-03", "2026-02-03", 1, 119, "Net payout"),
    )
    camt = await _new_import(db_client, "xml", _camt(
        Statement("References", ALPHA, YEAR, 0, rows), only_detail=True,
    ))
    await _ready(db_client, camt)
    entries = {item["description"]: item for item in (await _get(db_client, ENTRIES))["entries"]}
    suggested = await _get(db_client, _link_path(entries[rows[0].description]))
    assert {item["number"]: item["match_sources"] for item in suggested["candidates"]} == {
        a: ["REFERENCE"], b: ["DESCRIPTION"],
    }
    for row in rows[1:]:
        blank = await _get(db_client, _link_path(entries[row.description]))
        assert blank["candidates"] == [] and blank["confirmed"] is None and blank["history"] == []

    # An overlapping CSV can contribute its description with no reference field.
    csv_rows = tuple(Movement(
        row.ref, row.booking, row.value, row.activity, row.amount, row.before, row.description,
    ) for row in rows)
    statement = await _new_import(db_client, "csv", _csv(csv_rows))
    await _approve_csv(db_client, statement, source)
    await _ready(db_client, statement)
    assert (await _get(db_client, _link_path(entries[rows[0].description])))["candidates"] == (
        suggested["candidates"]
    )
    result = await db_client.get(_link_path(entries[rows[2].description]), params={
        "kind": "INVOICE", "search": str(second["id"]),
    })
    assert result.status_code == 200, result.text
    manual, = result.json()["candidates"]
    assert manual["id"] == second["id"] and manual["match_sources"] == []


@pytest.mark.parametrize("separator", [" ", ":"])
async def test_short_invoice_number_needs_its_own_occurrence_in_bank_evidence(
    db_client: AsyncClient, statement_storage, separator: str,
) -> None:
    await _authenticate(db_client)
    rate = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    short = await _issued_standard(db_client, rate)
    short_number = str(short["invoice_number"])
    numbering = await db_client.put("/api/v1/settings/numbering", json={
        "template": short_number + separator + "{{SEQUENCE:2}}", "sequence_start": 1,
    })
    assert numbering.status_code == 200, numbering.text
    long = await _issued_standard(db_client, rate)
    long_number = str(long["invoice_number"])
    assert long_number == f"{short_number}{separator}02"

    source = await _source(db_client, ALPHA, 0)
    rows = (
        Movement("long-only", "2026-02-01", "2026-02-01", "2026-02-01", 118, 0,
                 f"Paid {long_number}"),
        Movement("two-numbers", "2026-02-02", "2026-02-02", "2026-02-02", 1, 118,
                 f"Paid ({long_number}) and {short_number}."),
        Movement(short_number, "2026-02-03", "2026-02-03", "2026-02-03", 1, 119,
                 f"Settlement {long_number}"),
        Movement("legacy-only", "2026-02-04", "2026-02-04", "2026-02-04", 1, 120,
                 f"Invoice {short_number}: paid"),
    )
    camt = await _new_import(db_client, "xml", _camt(
        Statement("Overlapping invoice numbers", ALPHA, YEAR, 0, rows), only_detail=True,
    ))
    assert (await _ready(db_client, camt))["new_entries"] == len(rows)
    entries = {item["description"]: item for item in (await _get(db_client, ENTRIES))["entries"]}
    expected = [
        {long_number: ["DESCRIPTION"]},
        {long_number: ["DESCRIPTION"], short_number: ["DESCRIPTION"]},
        {long_number: ["DESCRIPTION"], short_number: ["REFERENCE"]},
        {short_number: ["DESCRIPTION"]},
    ]
    for row, sources in zip(rows, expected, strict=True):
        result = await _get(db_client, _link_path(entries[row.description]))
        assert {item["number"]: item["match_sources"] for item in result["candidates"]} == sources

    csv = await _new_import(db_client, "csv", _csv(rows))
    await _approve_csv(db_client, csv, source)
    assert (await _ready(db_client, csv))["linked_entries"] == len(rows)
    for row, sources in zip(rows, expected, strict=True):
        result = await _get(db_client, _link_path(entries[row.description]))
        assert {item["number"]: item["match_sources"] for item in result["candidates"]} == sources

    # The UUID search returns only the short record, so the long record can
    # suppress its false evidence tag only if it is read outside the search.
    path = _link_path(entries[rows[0].description])
    result = await db_client.get(path, params={"kind": "INVOICE", "search": str(short["id"])})
    assert result.status_code == 200, result.text
    manual, = result.json()["candidates"]
    assert manual["id"] == short["id"] and manual["match_sources"] == []


async def test_invoice_suggestions_resolve_case_at_each_complete_occurrence(
    db_client: AsyncClient, statement_storage,
) -> None:
    await _authenticate(db_client)
    rate = (await _setup_company(db_client))["rates"]["NL standard (21%)"]["id"]
    invoices = {}
    for template, number in (
        ("INV-{{SEQUENCE:1}}2", "INV-12"),
        ("inv-1{{SEQUENCE:1}}", "inv-12"),
        ("Only-{{SEQUENCE:1}}", "Only-3"),
        ("INV-12:EXT-{{SEQUENCE:1}}5", "INV-12:EXT-45"),
        ("INV-12:ext-4{{SEQUENCE:1}}", "INV-12:ext-45"),
    ):
        settings = await db_client.put("/api/v1/settings/numbering", json={
            "template": template, "sequence_start": 1,
        })
        assert settings.status_code == 200, settings.text
        invoice = await _issued_standard(db_client, rate)
        assert invoice["invoice_number"] == number
        invoices[number] = invoice["id"]

    source = await _source(db_client, ALPHA, 0)
    cases = {
        "Paid INV-12": ("INV-12",),
        "Paid inv-12": ("inv-12",),
        "Paid INV-12 and inv-12.": ("INV-12", "inv-12"),
        "Paid Inv-12": (),
        "Paid only-3": ("Only-3",),
        "Paid INV-12:Ext-45": (),
        "Paid INV-12:Ext-45 and INV-12.": ("INV-12",),
    }
    rows = []
    for index, description in enumerate(cases, start=1):
        day = f"2026-02-{index:02d}"
        rows.append(Movement(f"case-{index}", day, day, day, 121, (index - 1) * 121, description))
    camt = await _new_import(db_client, "xml", _camt(
        Statement("Case-sensitive invoice numbers", ALPHA, YEAR, 0, tuple(rows)), only_detail=True,
    ))
    assert (await _ready(db_client, camt))["new_entries"] == len(rows)
    csv = await _new_import(db_client, "csv", _csv(tuple(rows)))
    await _approve_csv(db_client, csv, source)
    assert (await _ready(db_client, csv))["linked_entries"] == len(rows)
    entries = {item["description"]: item for item in (await _get(db_client, ENTRIES))["entries"]}

    for description, numbers in cases.items():
        result = await _get(db_client, _link_path(entries[description]))
        assert {item["id"]: item["match_sources"] for item in result["candidates"]} == {
            invoices[number]: ["DESCRIPTION"] for number in numbers
        }

    for description, number in (
        ("Paid INV-12", "inv-12"),
        ("Paid inv-12", "INV-12"),
        ("Paid Inv-12", "INV-12"),
        ("Paid Inv-12", "inv-12"),
        ("Paid INV-12:Ext-45", "INV-12"),
    ):
        path = _link_path(entries[description])
        result = await db_client.get(path, params={"kind": "INVOICE", "search": invoices[number]})
        assert result.status_code == 200, result.text
        manual, = result.json()["candidates"]
        assert manual["id"] == invoices[number] and manual["match_sources"] == []


async def test_confirmation_and_removal_are_trace_only_and_audited(
    db_client: AsyncClient, statement_storage,
) -> None:
    _, actor_id = await _authenticate(db_client)
    data = await _setup_company(db_client)
    invoice = await _issued_standard(db_client, data["rates"]["NL standard (21%)"]["id"])
    payment = (await _pay(db_client, invoice["id"], "120"))["items"][0]
    source = await _source(db_client, ALPHA, 0)
    rows = (Movement("net", "2026-02-04", "2026-02-04", "2026-02-04",
                     118, 0, f"Payment {invoice['invoice_number']}."),)
    statement = await _new_import(db_client, "csv", _csv(rows))
    await _approve_csv(db_client, statement, source)
    await _ready(db_client, statement)
    original = (await db_client.get(f"{statement}/original")).content
    before_ledger = await _get(db_client, ENTRIES)
    before_report = await _get(db_client, PROFIT_LOSS)
    invoice_path = f"/api/v1/invoices/{invoice['id']}"
    before_invoice = await _get(db_client, invoice_path)
    assert before_invoice["paid_status"] == "PARTIALLY_PAID"

    entry, = before_ledger["entries"]
    path = _link_path(entry)
    initial = await _get(db_client, path)
    assert [item["id"] for item in initial["candidates"]] == [invoice["id"]]
    manual = await db_client.get(path, params={
        "kind": "PAYMENT", "search": str(invoice["invoice_number"]),
    })
    assert manual.status_code == 200, manual.text
    assert [item["id"] for item in manual.json()["candidates"]] == [payment["id"]]
    private = await db_client.post(f"{path}/search", json={
        "kind": "PAYMENT", "text": str(invoice["invoice_number"]),
    })
    assert private.status_code == 200, private.text
    candidate, = private.json()["candidates"]
    assert candidate["id"] == manual.json()["candidates"][0]["id"]
    assert Decimal(candidate["difference"]) == Decimal("-2")
    assert candidate["related_settlement_id"] == invoice["id"]
    assert "linked_invoice_reference" in candidate["reasons"]

    command = {"expected_version": 0, "reason": "Compared the settlement with the actual receipt",
               "targets": [{"kind": "PAYMENT", "id": payment["id"]}]}
    bad = await db_client.post(path, json={**command, "targets": [
        *command["targets"], {"kind": "INVOICE", "id": invoice["id"]},
    ]})
    assert bad.status_code == 409
    assert bad.json()["detail"]["code"] == "BANK_BUSINESS_LINK_OVERLAPPING_TARGETS"
    assert await _get(db_client, path) == initial
    replies = await asyncio.gather(*(db_client.post(path, json=command) for _ in range(2)))
    success, stale = sorted(replies, key=lambda item: item.status_code)
    assert success.status_code == 200, success.text
    assert stale.status_code == 409, stale.text
    assert stale.json() == {"detail": {
        "code": "BANK_BUSINESS_LINK_VERSION_CONFLICT", "current_version": 1,
    }}
    worklist = "/api/v1/bank/review"
    linked, = (await _get(db_client, f"{worklist}?link_status=linked"))["items"]
    assert (linked["id"], linked["link_version"], linked["classification"]) == (
        entry["id"], 1, "UNCLASSIFIED",
    )
    saved = success.json()
    link = saved["confirmed"]
    assert [Decimal(link[key]) for key in ("bank_amount", "business_amount", "difference")] == [
        Decimal("118"), Decimal("120"), Decimal("-2"),
    ]
    assert saved["history"][0]["actor_id"] == str(actor_id)
    assert saved["history"][0]["reason"] == command["reason"]
    removed = await db_client.post(f"{path}/remove", json={
        "expected_version": 1, "reason": "Correct the reviewed evidence association",
    })
    assert removed.status_code == 200, removed.text
    assert removed.json()["confirmed"] is None
    assert (await _get(db_client, f"{worklist}?link_status=linked"))["items"] == []
    unlinked, = (await _get(db_client, f"{worklist}?link_status=unlinked"))["items"]
    assert unlinked["link_version"] == 2
    assert [event["action"] for event in removed.json()["history"]] == ["CONFIRM", "REMOVE"]
    assert removed.json()["history"][1]["link"] == link
    assert await _get(db_client, path) == removed.json()
    assert await _get(db_client, ENTRIES) == before_ledger
    assert await _get(db_client, PROFIT_LOSS) == before_report
    assert await _get(db_client, invoice_path) == before_invoice
    assert (await db_client.get(f"{statement}/original")).content == original


async def test_paid_final_link_uses_issued_residual_after_the_advance_application(
    db_client: AsyncClient, statement_storage,
) -> None:
    _, actor_id = await _authenticate(db_client)
    quote = await _additional_formal_quote(db_client, await _setup_company(db_client))
    advance = await _issued_advance(db_client, quote["id"], "50")
    payable = Decimal("60.50")
    advance_payments = await _pay(db_client, advance["id"], str(payable))
    assert advance_payments["paid_status"] == "PAID"
    draft = await db_client.post(
        f"/api/v1/quotes/{quote['id']}/final-invoice", json={"invoice_date": "2026-03-01"},
    )
    assert draft.status_code == 201, draft.text
    invoice_id = draft.json()["id"]
    invoice_path = f"/api/v1/invoices/{invoice_id}"
    issued = await db_client.post(f"{invoice_path}/status", json={"status": "SENT"})
    assert issued.status_code == 200, issued.text
    final = issued.json()
    number = final["invoice_number"]
    assert number and number != advance["invoice_number"]
    assert Decimal(final["total_incl_vat"]) == Decimal("121.00")
    assert Decimal(final["payable_before_payments"]) == payable
    payment_date = "2026-03-02"
    await _pay(db_client, invoice_id, str(payable), payment_date=payment_date)

    source = await _source(db_client, ALPHA, 0)
    original = (
        "Booked,Value,Activity,Amount,Currency,Before,After,Description\n"
        f"{payment_date},{payment_date},{payment_date},60.50,EUR,0.00,60.50,Payment {number}.\n"
    ).encode()
    statement = await _new_import(db_client, "csv", original)
    await _approve_csv(db_client, statement, source)
    assert (await _ready(db_client, statement))["new_entries"] == 1
    before_ledger = await _get(db_client, ENTRIES)
    before_report = await _get(db_client, PROFIT_LOSS)
    before_invoice = await _get(db_client, invoice_path)
    before_payments = await _get(db_client, f"{invoice_path}/payments")
    assert before_invoice["paid_status"] == "PAID" and Decimal(before_invoice["due_amount"]) == 0
    payment, = before_payments["items"]
    assert Decimal(payment["amount"]) == payable

    entry, = before_ledger["entries"]
    path = _link_path(entry)
    suggested = await _get(db_client, path)
    candidate, = suggested["candidates"]
    assert Decimal(suggested["bank_amount"]) == payable
    assert candidate["kind"] == "INVOICE"
    assert candidate["id"] == invoice_id and candidate["number"] == number
    assert candidate["match_sources"] == ["DESCRIPTION"]
    assert Decimal(candidate["amount"]) == Decimal(candidate["comparable_amount"]) == payable
    manual = await db_client.get(path, params={"kind": "INVOICE", "search": number})
    assert manual.status_code == 200, manual.text
    assert manual.json()["candidates"] == [candidate]

    reason = "Matched the payment to the issued final invoice number"
    confirmed = await db_client.post(path, json={
        "expected_version": suggested["version"], "reason": reason,
        "targets": [{"kind": candidate["kind"], "id": candidate["id"]}],
    })
    assert confirmed.status_code == 200, confirmed.text
    saved = await _get(db_client, path)
    assert saved == confirmed.json()
    link = saved["confirmed"]
    assert Decimal(link["bank_amount"]) == Decimal(link["business_amount"]) == payable
    assert Decimal(link["difference"]) == 0
    allocation, = link["targets"]
    assert allocation["target"] == {
        key: value for key, value in candidate.items() if key != "match_sources"
    }
    event, = saved["history"]
    assert (event["action"], event["actor_id"], event["reason"], event["link"]) == (
        "CONFIRM", str(actor_id), reason, link,
    )
    assert await _get(db_client, invoice_path) == before_invoice
    assert await _get(db_client, f"{invoice_path}/payments") == before_payments
    assert await _get(db_client, ENTRIES) == before_ledger
    assert await _get(db_client, PROFIT_LOSS) == before_report
    downloaded = await db_client.get(f"{statement}/original")
    assert downloaded.status_code == 200 and downloaded.content == original


async def test_refund_and_purchase_group_preserves_audited_targets_after_expense_delete(
    db_client: AsyncClient, statement_storage, admin_session_maker, runtime_session_maker,
) -> None:
    company_id, actor_id = await _authenticate(db_client)
    data = await _setup_company(db_client)
    rate = data["rates"]["NL standard (21%)"]["id"]
    invoice = await _issued_standard(db_client, rate)
    await _pay(db_client, invoice["id"], "121")
    credit = await _issue_full_credit(db_client, invoice["id"])
    # Native credit totals can be presented as a business document; recorded
    # refunds are separately typed, supplier expenses are separately created.
    refund_path = f"/api/v1/credit-notes/{credit['id']}/refunds"
    refund = await db_client.post(refund_path, json={
        "payment_date": "2026-02-04", "amount": "20", "reference": "R-123",
    })
    assert refund.status_code == 201, refund.text
    refund_id = refund.json()["items"][0]["id"]
    other_refund = await db_client.post(refund_path, json={
        "payment_date": "2026-02-06", "amount": "2", "reference": "R-124",
    })
    assert other_refund.status_code == 201, other_refund.text
    other_id = next(item["id"] for item in other_refund.json()["items"] if item["id"] != refund_id)
    category = await _create_category(db_client)
    purchase = await _create_expense(
        db_client, category_id=category["id"],
        vat_treatment_id=data["purch_treatments"]["NL_DOMESTIC_PURCH"]["id"], vat_rate_id=rate,
        net_amount="20", vat_amount="4.20", expense_date="2026-02-05", reference="FEE-123",
    )
    await _source(db_client, ALPHA, 50)
    rows = (Movement("out", "2026-02-05", "2026-02-05", "2026-02-05", -22, 50, "Transfer"),)
    statement = await _new_import(
        db_client, "xml", _camt(Statement("Debit", ALPHA, YEAR, 50, rows)),
    )
    await _ready(db_client, statement)
    entry, = (await _get(db_client, ENTRIES))["entries"]
    path = _link_path(entry)
    before_report = await _get(db_client, PROFIT_LOSS)
    credit_candidates = (await db_client.get(path, params={
        "kind": "INVOICE", "search": str(credit["invoice_number"]),
    })).json()["candidates"]
    assert Decimal(credit_candidates[0]["amount"]) == -Decimal(credit["total_incl_vat"])

    command = {
        "expected_version": 0,
        "reason": "Allocate part of the supplier invoice",
        "targets": [
            {"kind": "REFUND", "id": refund_id},
            {"kind": "PURCHASE", "id": purchase["id"], "allocated_amount": "3.20"},
        ],
    }
    response = await db_client.post(path, json=command)
    assert response.status_code == 200, response.text
    link = response.json()["confirmed"]
    assert Decimal(link["business_amount"]) == Decimal("-23.20")
    assert Decimal(link["difference"]) == Decimal("1.20")
    assert [item["target"]["kind"] for item in link["targets"]] == ["REFUND", "PURCHASE"]
    assert (await _get(db_client, PROFIT_LOSS)) == before_report

    second_company = uuid4()
    async with admin_session_maker() as session:
        await set_rls_company(session, company_id)
        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(text("UPDATE bank_business_link_revision SET reason = 'changed'"))
        await session.rollback()
        await set_rls_company(session, company_id)
        with pytest.raises(IntegrityError, match="fk_bank_business_link_payment"):
            await session.execute(text("""
                INSERT INTO bank_business_link_target
                    (company_id, entry_id, version, position, kind, payment_id)
                VALUES (:company, :entry, 1, 3, 'PAYMENT', :refund)
            """), {"company": company_id, "entry": entry["id"], "refund": other_id})
        await session.rollback()
        with pytest.raises(IntegrityError, match="fk_bank_business_link_entry"):
            await session.execute(text("""
                INSERT INTO bank_business_link_revision
                    (company_id, entry_id, version, action, reason, actor_id, changed_at, link)
                VALUES (:company, :entry, 1, 'CONFIRM', 'Test', :actor, now(), '{}'::jsonb)
            """), {"company": second_company, "entry": entry["id"], "actor": actor_id})
        await session.rollback()
    async with runtime_session_maker() as session:
        await set_rls_company(session, second_company)
        assert (await session.scalar(text("SELECT count(*) FROM bank_business_link_revision"))) == 0
        assert (await session.scalar(text("SELECT count(*) FROM bank_business_link_target"))) == 0

    deleted = await db_client.delete(f"/api/v1/expenses/{purchase['id']}")
    assert deleted.status_code == 204, deleted.text
    assert (await _get(db_client, path))["confirmed"] == link
    removed = await db_client.post(f"{path}/remove", json={
        "expected_version": 1, "reason": "Re-checked",
    })
    assert removed.status_code == 200, removed.text
    assert removed.json()["history"][1]["link"] == link
