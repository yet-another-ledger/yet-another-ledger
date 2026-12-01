"""Exercise closed-year sales and settlement commands on PostgreSQL."""

import asyncio
from datetime import datetime
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_posting_integration import ALPHA, Statement, _get, _source
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _bank_statement, _book, _cells, _movement, _setup
from test_book_close_integration import (
    _VERSIONS,
    _complete_common,
    _complete_flat_bank_year,
    _document_flat_bank_year,
)
from test_book_close_integration import clock as clock
from test_income_tax_integration import _issue_sale, _read
from test_m12_refund_integration import _issue_full_credit, _pay
from test_m16_external_sales_integration import MemoryStorage
from test_quote_payment_integration import (
    _accept_quote,
    _create_customer,
    _create_quote,
    _payment_tax_ids,
    _record,
)

from jai.api import external_sales as external_sales_api
from jai.db import set_rls_company
from jai.models.invoice import Invoice
from jai.schemas.agent_token import AgentTokenScope
from jai.schemas.agent_tools import CreateInvoiceDraftInput, UpdateInvoiceDraftInput
from jai.schemas.invoice import InvoiceWrite
from jai.services.agent_business import create_invoice_draft, update_invoice_draft
from jai.services.agent_tokens import AgentPrincipal
from jai.services.reporting import book_close, book_receivables

pytestmark = pytest.mark.integration
_VAT = "/api/v1/reports/vat-return?year=2026&quarter=4"
_DEC = "2026-12-31"
_JAN = "2027-01-05"


def _closed(response: Response) -> None:
    assert _read(response, 409) == {"detail": {
        "code": "BOOK_YEAR_CLOSED", "affected_years": [2026],
        "resolution": {"kind": "reopen_book_year", "year": 2026},
    }}


async def _close(
    client: AsyncClient, sessions: async_sessionmaker[AsyncSession], company: str, now: datetime,
) -> None:
    actor = UUID((await _get(client, "/api/v1/users/me"))["id"])
    async with sessions() as session:
        await book_close.capture_book_close(session, UUID(company), 2026, actor, now=now)
        await session.commit()


def _cash(on: str, amount: str = "120") -> dict[str, str]:
    return {"payment_date": on, "amount": amount}


def _revision(invoice: dict, changes: dict) -> dict:
    return {
        "expected_updated_at": invoice["updated_at"], "changes": changes,
        "reason": "Check recognition cutoff", "confirm_not_delivered": True,
    }


async def test_payment_uses_company_lock_and_january_collection_preserves_december(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    invoice_id = common["unpaid"]["id"]
    path = f"/api/v1/invoices/{invoice_id}"
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    async with runtime_session_maker() as closing, asyncio.TaskGroup() as tasks:
        await book_close.capture_book_close(
            closing, UUID(common["company_id"]), 2026, actor, now=clock[0],
        )
        old_date_payment = tasks.create_task(db_client.post(f"{path}/payments", json=_cash(_DEC)))
        async with asyncio.timeout(10):
            queued = text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted
                    AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                )
            """)
            while not await closing.scalar(queued):  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert await closing.scalar(select(Invoice.id).where(
            Invoice.id == UUID(invoice_id),
        ).with_for_update(nowait=True)) == UUID(invoice_id)
        await closing.commit()
    _closed(old_date_payment.result())
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    closed_vat = await _get(db_client, _VAT)

    current = await _get(db_client, path)
    _closed(await db_client.post(f"{path}/revisions", json=_revision(current, {
        "invoice_date": _JAN,
    })))
    presented = _read(await db_client.post(f"{path}/revisions", json=_revision(current, {
        "notes": "Readable December invoice note",
    })))
    assert presented["invoice_date"] == _DEC
    assert presented["notes"] == "Readable December invoice note"

    received = _read(await db_client.post(f"{path}/payments", json=_cash(_JAN)), 201)
    assert (received["paid_status"], received["due_amount"]) == ("PAID", "0.000")
    payment = received["items"][0]
    old_path = f"/api/v1/invoices/{common['paid']['id']}"
    old_payment = (await _get(db_client, f"{old_path}/payments"))["items"][0]
    before = [await _get(db_client, url) for url in (
        path, f"{path}/payments", f"{path}/document-chain",
        old_path, f"{old_path}/payments", f"{old_path}/document-chain",
    )]
    _closed(await db_client.put(f"/api/v1/payments/{payment['id']}", json=_cash(_DEC)))
    _closed(await db_client.put(f"/api/v1/payments/{old_payment['id']}", json=_cash(_JAN)))
    _closed(await db_client.delete(f"/api/v1/payments/{old_payment['id']}"))
    assert before == [await _get(db_client, url) for url in (
        path, f"{path}/payments", f"{path}/document-chain",
        old_path, f"{old_path}/payments", f"{old_path}/document-chain",
    )]

    credit = _read(await db_client.post(f"{old_path}/credit-notes", json={
        "invoice_date": _DEC, "full_remaining": True,
    }), 201)
    credit_url = f"/api/v1/invoices/{credit['id']}"
    credit_baseline = await _get(db_client, f"{credit_url}/document-chain")
    _closed(await db_client.post(f"{credit_url}/status", json={"status": "SENT"}))
    assert (await _get(db_client, credit_url))["invoice_number"] is None
    assert await _get(db_client, f"{credit_url}/document-chain") == credit_baseline
    _read(await db_client.put(f"/api/v1/credit-notes/{credit['id']}", json={
        "invoice_date": _JAN, "full_remaining": True,
    }))
    issued = _read(await db_client.post(f"{credit_url}/status", json={"status": "SENT"}))
    assert issued["invoice_date"] == _JAN and issued["status"] == "SENT"

    assert _cells(await _book(db_client), "closing")["trade_debtors"]["amount"] == "120.00"
    assert _cells(await _book(db_client, 2027), "closing")["trade_debtors"]["amount"] == "0.00"
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    assert await _get(db_client, _VAT) == closed_vat


async def test_invoice_revision_and_agent_drafts_respect_the_first_year_boundary(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company = await _setup(db_client)
    customer = await _create_customer(db_client)
    zero = company["rates"]["Zero (0%)"]["id"]
    january_invoice = await _issue_sale(db_client, customer, zero, _JAN)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    await _close(db_client, runtime_session_maker, company["company_id"], clock[0])
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    closed_vat = await _get(db_client, _VAT)
    invoice_url = f"/api/v1/invoices/{january_invoice['id']}"
    revision_url = f"{invoice_url}/revisions"
    baseline = [await _get(db_client, path) for path in (
        invoice_url, revision_url, f"{invoice_url}/document-chain",
    )]
    for past in (_DEC, "2025-12-30"):
        request = _revision(january_invoice, {"invoice_date": past})
        _read(await db_client.post(f"{revision_url}/calculate", json={
            key: request[key] for key in ("expected_updated_at", "changes")
        }))
        _closed(await db_client.post(revision_url, json=request))
    assert baseline == [await _get(db_client, path) for path in (
        invoice_url, revision_url, f"{invoice_url}/document-chain",
    )]

    scope = AgentTokenScope.INVOICE_WRITE_DRAFT
    token = _read(await db_client.post("/api/v1/agent-tokens", json={
        "name": "Synthetic draft author", "scopes": [scope],
    }), 201)
    principal = AgentPrincipal(UUID(token["id"]), UUID(company["company_id"]), frozenset({scope}))
    write = InvoiceWrite.model_validate({
        "customer_id": customer, "invoice_date": "2025-12-30", "tax_mode": "LINE",
        "lines": [{
            "name": "Agent draft", "quantity": "1", "unit_price": "25", "vat_rate_id": zero,
        }],
    })
    request = CreateInvoiceDraftInput(request_id=uuid4(), invoice=write)
    draft = await create_invoice_draft(runtime_session_maker, principal, request)
    replay = await create_invoice_draft(runtime_session_maker, principal, request)
    assert replay.operation.status == "replayed" and draft.invoice.id == replay.invoice.id
    updated = await update_invoice_draft(
        runtime_session_maker, principal, UpdateInvoiceDraftInput(
            request_id=uuid4(), invoice_id=draft.invoice.id,
            invoice=write.model_copy(update={"notes": "User-owned draft note"}),
        ),
    )
    assert updated.invoice.status == "DRAFT" and updated.invoice.notes == "User-owned draft note"
    draft_url = f"/api/v1/invoices/{draft.invoice.id}"
    draft_chain = await _get(db_client, f"{draft_url}/document-chain")
    _closed(await db_client.post(f"{draft_url}/status", json={"status": "SENT"}))
    stored = await _get(db_client, draft_url)
    assert stored["status"] == "DRAFT" and stored["invoice_number"] is None
    assert await _get(db_client, f"{draft_url}/document-chain") == draft_chain

    quote = await _create_quote(db_client, customer, company["rates"]["NL standard (21%)"]["id"])
    await _accept_quote(db_client, quote["id"])
    advance_request = {"input_mode": "PERCENTAGE", "percentage": "50", "invoice_date": _DEC}
    quote_url = f"/api/v1/quotes/{quote['id']}"
    advance = _read(
        await db_client.post(f"{quote_url}/advance-invoices", json=advance_request), 201,
    )
    advance_path = f"/api/v1/invoices/{advance['id']}"
    advance_chain = await _get(db_client, f"{quote_url}/document-chain")
    _closed(await db_client.post(f"{advance_path}/status", json={"status": "SENT"}))
    assert (await _get(db_client, advance_path))["invoice_number"] is None
    assert await _get(db_client, f"{quote_url}/document-chain") == advance_chain
    _read(await db_client.put(f"/api/v1/advance-invoices/{advance['id']}", json={
        **advance_request, "invoice_date": _JAN,
    }))
    _read(await db_client.post(f"{advance_path}/status", json={"status": "SENT"}))
    final = _read(await db_client.post(f"{quote_url}/final-invoice", json={
        "invoice_date": "2027-01-30",
    }), 201)
    assert final["document_kind"] == "FINAL" and final["invoice_number"] is None
    issued = _read(await db_client.post(f"/api/v1/invoices/{final['id']}/status", json={
        "status": "SENT",
    }))
    assert issued["invoice_date"] == "2027-01-30" and issued["status"] == "SENT"
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    assert await _get(db_client, _VAT) == closed_vat


async def _bank_with_settlements(
    client: AsyncClient, *movements: tuple[str, str, int, int],
) -> None:
    await _source(client, ALPHA, 10)
    await _bank_statement(client, Statement(
        "SYNTHETIC SETTLEMENTS", ALPHA, ("2026-01-01", "2026-12-31"), 10,
        tuple(_movement(*item) for item in movements),
    ))
    for entry in (await _get(client, "/api/v1/bank/entries"))["entries"]:
        _read(await client.put(f"/api/v1/bank/entries/{entry['id']}/classification", json={
            "expected_version": 0, "classification": "PLATFORM_SETTLEMENT",
            "reason": "Synthetic settlement",
        }))
    await _document_flat_bank_year(client, 2026, "10")


async def test_converted_draft_preserves_the_original_closed_quote_payment_basis(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    db_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company = await _setup(db_client)
    zero = company["rates"]["Zero (0%)"]["id"]
    quote = await _create_quote(db_client, await _create_customer(db_client), zero)
    quote_path = f"/api/v1/quotes/{quote['id']}"
    await _accept_quote(db_client, quote["id"])
    old = (await _record(db_client, quote["id"], "50", _DEC))["items"][0]
    await _bank_with_settlements(db_client, ("December deposit", _DEC, 50, 10))
    await _close(db_client, runtime_session_maker, company["company_id"], clock[0])
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    closed_vat = await _get(db_client, _VAT)
    original_rows = await _payment_tax_ids(db_session_maker, [old["id"]])
    old_liability = _cells(await _book(db_client), "closing")["other_current_debt"]
    old_payments = await _get(db_client, f"{quote_path}/payments")
    old_chain = await _get(db_client, f"{quote_path}/document-chain")

    _closed(await db_client.post(f"{quote_path}/payments", json=_cash(_DEC, "1")))
    _closed(await db_client.post(f"{quote_path}/payments", json=_cash("2025-12-30", "1")))
    assert await _get(db_client, f"{quote_path}/payments") == old_payments
    assert await _get(db_client, f"{quote_path}/document-chain") == old_chain
    january = await _record(db_client, quote["id"], "20", _JAN)
    assert january["paid_total"] == "70.000"
    assert await _payment_tax_ids(db_session_maker, [old["id"]]) == original_rows

    converted = _read(await db_client.post(f"{quote_path}/convert"), 201)
    assert converted["status"] == "DRAFT"
    assert _cells(await _book(db_client), "closing")["other_current_debt"] == old_liability
    draft_url = f"/api/v1/invoices/{converted['id']}"
    deleted = await db_client.delete(draft_url)
    assert deleted.status_code == 204, deleted.text
    assert _cells(await _book(db_client), "closing")["other_current_debt"] == old_liability
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    assert await _get(db_client, _VAT) == closed_vat


async def test_credit_and_refund_effects_follow_their_own_accounting_dates(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    company = await _setup(db_client)
    customer = await _create_customer(db_client)
    rate = company["rates"]["Zero (0%)"]["id"]
    sale = await _issue_sale(db_client, customer, rate, "2026-12-01")
    await _pay(db_client, sale["id"], "120", payment_date="2026-12-02")
    credit = await _issue_full_credit(db_client, sale["id"], invoice_date="2026-12-10")
    refunds = f"/api/v1/credit-notes/{credit['id']}/refunds"
    old = _read(await db_client.post(refunds, json=_cash("2026-12-20", "40")), 201)["items"][0]
    await _bank_with_settlements(
        db_client, ("Incoming sale", "2026-12-02", 120, 10),
        ("December refund", "2026-12-20", -40, 130),
    )
    await _close(db_client, runtime_session_maker, company["company_id"], clock[0])
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    closed_vat = await _get(db_client, _VAT)
    path = f"/api/v1/invoices/{sale['id']}"

    _closed(await db_client.post(refunds, json=_cash(_DEC, "10")))
    january = _read(await db_client.post(refunds, json=_cash(_JAN, "80")), 201)
    assert january["refunded_total"] == "120.000" and january["remaining_entitlement"] == "0.000"
    new = january["items"][1]
    before = [await _get(db_client, url) for url in (path, f"{path}/document-chain", refunds)]
    _closed(await db_client.put(f"/api/v1/payments/{new['id']}", json=_cash(_DEC, "80")))
    _closed(await db_client.put(f"/api/v1/payments/{old['id']}", json=_cash(_JAN, "40")))
    _closed(await db_client.delete(f"/api/v1/payments/{old['id']}"))
    assert before == [
        await _get(db_client, url) for url in (path, f"{path}/document-chain", refunds)
    ]
    assert _cells(await _book(db_client), "closing")["other_current_debt"]["amount"] == "80.00"
    company_id = UUID(company["company_id"])
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        customers = await book_receivables.read_customer_balances(session, company_id, 2027, "EUR")
    assert customers["other_current_debt", "closing"].amount == 0
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    assert await _get(db_client, _VAT) == closed_vat


async def test_external_posting_revision_and_void_check_effects_before_audit(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company = await _setup(db_client)
    storage = MemoryStorage()
    monkeypatch.setattr(external_sales_api, "get_storage", lambda: storage)
    source = _read(await db_client.post("/api/v1/external-sales-sources", json={
        "name": "Synthetic supplier", "kind": "ENERGY",
    }), 201)["id"]

    async def draft(on: str) -> tuple[str, dict]:
        sale = _read(await db_client.post("/api/v1/external-sales", json={
            "source_id": source, "original_number": f"SYNTH-{on}", "document_date": on,
            "tax_summaries": [{
                "treatment_id": company["treatments"]["NL_DOMESTIC"]["id"],
                "rate_id": company["rates"]["Zero (0%)"]["id"],
                "net_amount": "20.00", "vat_amount": "0.00",
            }],
        }), 201)
        path = f"/api/v1/external-sales/{sale['id']}"
        pending = _read(await db_client.post(f"{path}/files", files={
            "files": ("synthetic-sale.pdf", b"%PDF-synthetic", "application/pdf"),
        }))
        return path, pending

    old_url, old_draft = await draft(_DEC)
    old_sale = _read(await db_client.post(f"{old_url}/confirm", json={
        "expected_version": old_draft["version"],
    }))
    january_url, january_draft = await draft(_JAN)
    backdated_url, backdated = await draft("2026-12-30")
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    await _close(db_client, runtime_session_maker, company["company_id"], clock[0])
    frozen = await _get(db_client, f"{_VERSIONS}/1")
    closed_vat = await _get(db_client, _VAT)
    _closed(await db_client.post(f"{backdated_url}/confirm", json={
        "expected_version": backdated["version"],
    }))
    assert await _get(db_client, backdated_url) == backdated
    january = _read(await db_client.post(f"{january_url}/confirm", json={
        "expected_version": january_draft["version"],
    }))
    for url, sale, date in ((old_url, old_sale, _JAN), (january_url, january, _DEC)):
        request = {
            "expected_version": sale["version"], "reason": "Effective date", "document_date": date,
        }
        _read(await db_client.post(f"{url}/revisions/preview", json=request))
        before = await _get(db_client, f"{url}/revisions")
        _closed(await db_client.post(f"{url}/revisions", json=request))
        assert await _get(db_client, url) == sale
        assert await _get(db_client, f"{url}/revisions") == before
    _closed(await db_client.post(f"{old_url}/void", json={
        "expected_version": old_sale["version"], "reason": "Would remove closed VAT",
    }))
    assert await _get(db_client, old_url) == old_sale
    revised = _read(await db_client.post(f"{old_url}/revisions", json={
        "expected_version": old_sale["version"], "reason": "Presentation only",
        "description": "Readable synthetic description",
    }))
    assert revised["document_date"] == _DEC
    assert revised["description"] == "Readable synthetic description"
    assert await _get(db_client, f"{_VERSIONS}/1") == frozen
    assert await _get(db_client, _VAT) == closed_vat
