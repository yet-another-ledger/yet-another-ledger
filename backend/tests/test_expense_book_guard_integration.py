"""Exercise the M21 expense, reporting and asset guards against real close snapshots."""

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pyotp
import pytest
from httpx import AsyncClient, Response
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_posting_integration import ALPHA, _source
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _book, _edit, _setup
from test_book_balance_integration import _command as _book_command
from test_book_close_integration import (
    _VERSIONS,
    _YEARS,
    _complete_common,
    _complete_flat_bank_year,
)
from test_book_close_integration import clock as clock
from test_expense_bookkeeping_integration import _create_expense
from test_income_tax_integration import (
    _ALLOCATIONS,
    _WORKSHEET,
    _purchases,
    _read,
    _rows,
    _sources,
    _supplement,
)
from test_income_tax_integration import _command as _allocation_command
from test_m16_battery_integration import _purchase_dictionaries
from test_recurring_expense_integration import _create_recurring

from jai.api import mcp
from jai.auth.backends import cookie_backend
from jai.db import set_rls_company
from jai.models.agent_operation import AgentOperation
from jai.models.book_year import BookCloseExpenseAttachmentRecord, BookCloseVersionRecord, BookYear
from jai.models.company import Company
from jai.models.expense import Expense
from jai.models.expense_attachment import ExpenseAttachment
from jai.models.mileage import MileageRateAdjustment
from jai.models.user import User
from jai.schemas.agent_token import AgentTokenScope
from jai.schemas.agent_tools import AgentMileageWrite
from jai.services import book_guard, expense, recurring_expense, vat
from jai.services.agent_tokens import AgentPrincipal
from jai.services.ai import _PROBE_PNG_BYTES
from jai.services.reporting import book_close, income_tax, income_tax_catalogue
from jai.services.reporting.book_close_snapshot import FrozenBooks
from jai.services.storage import get_storage

pytestmark = pytest.mark.integration
_VAT = "/api/v1/reports/vat-return?year=2026&quarter=4"
_EXPENSES = "/api/v1/expenses"
_MILEAGE = "/api/v1/mileage-expenses"
_RECALC = f"{_MILEAGE}/rate-recalculation"


def _blocked(response: Response, year: int = 2026, *, years: list[int] | None = None) -> None:
    assert _read(response, 409) == {
        "detail": {
            "code": "BOOK_YEAR_CLOSED",
            "affected_years": years if years is not None else [year],
            "resolution": {"kind": "reopen_book_year", "year": year},
        }
    }


async def _close(
    client: AsyncClient, factory: async_sessionmaker[AsyncSession], company: str, now: datetime,
    *, year: int = 2026,
) -> dict:
    preview = _read(await client.get(f"{_YEARS}/{year}/preview"))
    assert preview["ready"], preview["issues"]
    actor = UUID(_read(await client.get("/api/v1/users/me"))["id"])
    async with factory() as session:
        version = await book_close.capture_book_close(session, UUID(company), year, actor, now=now)
        await session.commit()
    return _read(await client.get(f"{_YEARS}/{year}/versions/{version.version}"))


def _purchase_input(expense: dict) -> dict:
    return {key: expense[key] for key in (
        "expense_date", "category_id", "vat_treatment_id", "vat_rate_id", "net_amount",
        "vat_amount", "depreciation_years", "reference",
    )}


async def _receipt(client: AsyncClient, expense: dict, filename: str) -> dict:
    return _read(await client.post(
        f"{_EXPENSES}/{expense['id']}/attachments",
        files={"file": (filename, _PROBE_PNG_BYTES, "image/png")},
    ), 201)


async def test_same_year_purchase_receipts_are_captured_for_each_company(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    first_company = (await _setup(db_client))["company_id"]
    first_token = db_client.cookies["jai_session"]
    async with admin_session_maker() as session:
        other = Company(name="Synthetic second company", base_currency="EUR", country_code="NL")
        session.add(other)
        await session.flush()
        owner = User(
            email="second-purchase-owner@example.com", hashed_password="synthetic-unused",
            company_id=other.id, role="owner", mfa_enabled=True, totp_secret=pyotp.random_base32(),
        )
        session.add(owner)
        await vat.seed_for_company(session, other.id)
        await session.commit()
        second_company = str(other.id)
        second_token = await cookie_backend.get_strategy().write_token(owner)

    async def post_purchase(token: str, reference: str) -> tuple[dict, dict]:
        db_client.cookies.clear()
        db_client.cookies.set("jai_session", token)
        rates = _read(await db_client.get("/api/v1/vat-rates"))["items"]
        zero = next(rate["id"] for rate in rates if rate["label"] == "Zero (0%)")
        fields = await _purchases(db_client, zero)
        purchase = await _create_expense(
            db_client, **fields, net_amount="2.00", reference=reference,
        )
        original = await _receipt(db_client, purchase, f"{reference}.png")
        await _source(db_client, ALPHA, 10)
        await _complete_flat_bank_year(db_client, 2026)
        sheet = await _book(db_client)
        _read(await db_client.put(f"{_WORKSHEET}/book-supplements", json=_book_command(sheet, [
            _edit("capital", "closing", "8", f"{reference}-EQUITY"),
            _edit("trade_creditors", "closing", "2", purchase["id"], basis="Unpaid purchase"),
        ])))
        return purchase, original

    first, first_original = await post_purchase(first_token, "FIRST-SUPPLIER")
    second, second_original = await post_purchase(second_token, "SECOND-SUPPLIER")
    for token, company, purchase, original, other_original in (
        (first_token, first_company, first, first_original, second_original),
        (second_token, second_company, second, second_original, first_original),
    ):
        db_client.cookies.clear()
        db_client.cookies.set("jai_session", token)
        frozen = await _close(db_client, runtime_session_maker, company, clock[0])
        assert frozen["metadata"]["version"] == 1
        evidence = frozen["at_close_evidence"]
        assert [item["document_id"] for item in evidence["accrual_sources"]] == [purchase["id"]]
        captured, = evidence["expense_attachments"]
        assert (captured["id"], captured["expense_id"]) == (original["id"], purchase["id"])
        assert frozen["subsequent_evidence"] == []
        path = f"{_VERSIONS}/1/attachments"
        content = await db_client.get(f"{path}/{original['id']}/content")
        assert content.status_code == 200 and content.content == _PROBE_PNG_BYTES
        assert (await db_client.get(f"{path}/{other_original['id']}/content")).status_code == 404
        async with runtime_session_maker() as session:
            await set_rls_company(session, UUID(company))
            (payload,) = await session.scalars(select(BookCloseVersionRecord.payload))
        assert payload["receipt_expense_ids"] == [purchase["id"]]


async def test_attachment_delete_preserves_close_evidence_and_cleans_up_only_after_commit(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    supplier = common["supplier"]
    supplier_input = _purchase_input(supplier)
    original = await _receipt(db_client, supplier, "supplier-original.png")
    asset = await _receipt(db_client, common["asset"], "prior-year-asset-original.png")
    pending = _read(await db_client.post(
        "/api/v1/receipt-inbox", files=[("files", ("inbox.png", _PROBE_PNG_BYTES, "image/png"))],
    ), 201)
    inbox_path = f"/api/v1/receipt-inbox/{pending['id']}"
    inbox_posted = _read(await db_client.post(
        f"{inbox_path}/confirm?expected_file_revision={pending['file_revision']}",
        json={**supplier_input, "net_amount": "0.00"},
    ), 201)
    inbox_expense = inbox_posted["expense"]
    inbox_file, = _read(await db_client.get(
        f"{_EXPENSES}/{inbox_expense['id']}/attachments",
    ))["items"]
    recurring = await _create_recurring(
        db_client, category_id=supplier["category_id"],
        vat_treatment_id=supplier["vat_treatment_id"], vat_amount="0.00",
        vat_rate_id=supplier["vat_rate_id"], name="Unconfirmed purchase", start_date="2026-01-03",
        max_occurrences=1,
    )
    assert _read(await db_client.post(
        f"/api/v1/recurring-expenses/{recurring['id']}/run-now",
    ))["generated"] == 1
    listed_draft, = _read(await db_client.get(f"{_EXPENSES}?is_draft=true"))["items"]
    draft_path = f"{_EXPENSES}/{listed_draft['id']}"
    draft = _read(await db_client.get(draft_path))
    draft_file = await _receipt(db_client, draft, "draft-correction.png")

    frozen = await _close(db_client, runtime_session_maker, common["company_id"], clock[0])
    sources = frozen["at_close_evidence"]["accrual_sources"]
    assert any(item["document_id"] == supplier["id"] for item in sources)
    assert any(item["document_id"] == inbox_expense["id"] for item in sources)
    assert common["asset"]["expense_date"].startswith("2025-")
    assert any(item["related_document_id"] == common["asset"]["id"] for item in sources)
    captured = {item["id"]: item for item in frozen["at_close_evidence"]["expense_attachments"]}
    assert set(captured) == {original["id"], asset["id"], inbox_file["id"]}
    assert captured[inbox_file["id"]]["source"] == "receipt_inbox"
    assert captured[inbox_file["id"]]["receipt_inbox_id"] == pending["id"]
    assert captured[original["id"]]["source"] == "expense_upload"
    assert captured[asset["id"]]["expense_id"] == common["asset"]["id"]
    assert not frozen["subsequent_evidence"]

    supplemental = await _receipt(db_client, supplier, "supplier-later-evidence.png")
    asset_supplement = await _receipt(db_client, common["asset"], "asset-later-evidence.png")
    supplemented = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert supplemented["at_close_evidence"] == frozen["at_close_evidence"]
    actor = _read(await db_client.get("/api/v1/users/me"))["id"]
    assert supplemented["subsequent_evidence"] == [{
        "kind": "expense_attachment", "id": item["id"], "expense_id": item["expense_id"],
        "filename": item["filename"], "mime_type": "image/png", "byte_size": len(_PROBE_PNG_BYTES),
        "actor_id": actor, "added_at": item["created_at"], "source": "expense_upload",
        "receipt_inbox_id": None,
    } for item in (supplemental, asset_supplement)]

    for attachment in (original, asset, inbox_file, supplemental):
        path = f"/api/v1/attachments/{attachment['id']}"
        _blocked(await db_client.delete(path))
        listed = _read(await db_client.get(
            f"{_EXPENSES}/{attachment['expense_id']}/attachments",
        ))["items"]
        assert attachment in listed
        content = await db_client.get(f"{path}/content")
        assert content.status_code == 200 and content.content == _PROBE_PNG_BYTES
        history = await db_client.get(f"{_VERSIONS}/1/attachments/{attachment['id']}/content")
        assert history.status_code == 200 and history.content == _PROBE_PNG_BYTES
    assert _read(await db_client.get(inbox_path))["expense_id"] == inbox_expense["id"]

    _blocked(await db_client.put(draft_path, json={
        **_purchase_input(draft), "reference": "DRAFT-CHANGES-CANNOT-CONFIRM-HERE",
    }))
    assert _read(await db_client.get(draft_path))["reference"] is None
    draft_attachment = f"/api/v1/attachments/{draft_file['id']}"
    assert (await db_client.delete(draft_attachment)).status_code == 204
    assert (await db_client.get(f"{draft_attachment}/content")).status_code == 404

    opened = _read(await db_client.post(_EXPENSES, json={
        **supplier_input, "expense_date": "2027-01-10", "reference": "OPEN-REFERENCE",
    }), 201)
    open_file = await _receipt(db_client, opened, "open-purchase.png")
    open_path = f"/api/v1/attachments/{open_file['id']}"
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(common["company_id"]))
        key = (await session.execute(select(ExpenseAttachment.storage_key).where(
            ExpenseAttachment.id == UUID(open_file["id"]),
        ))).scalar_one()
    storage = get_storage()
    assert storage.exists(key)
    original_commit = AsyncSession.commit
    rolled_back_keys: list[str] = []

    async def fail_supplement_commit(session: AsyncSession) -> None:
        for record in session.new:
            if isinstance(record, BookCloseExpenseAttachmentRecord):
                assert storage.exists(record.storage_key)
                rolled_back_keys.append(record.storage_key)
        if rolled_back_keys:
            raise RuntimeError("Injected supplemental receipt commit failure")
        await original_commit(session)

    with monkeypatch.context() as patched:
        patched.setattr(AsyncSession, "commit", fail_supplement_commit)
        with pytest.raises(RuntimeError, match="Injected supplemental receipt commit failure"):
            await _receipt(db_client, supplier, "supplement-rollback.png")
    assert len(rolled_back_keys) == 1 and not storage.exists(rolled_back_keys[0])
    assert _read(await db_client.get(f"{_EXPENSES}/{supplier['id']}/attachments"))["items"] == [
        original, supplemental,
    ]

    async def fail_attachment_commit(session: AsyncSession) -> None:
        if any(isinstance(row, ExpenseAttachment) for row in session.deleted):
            raise RuntimeError("Injected attachment commit failure")
        await original_commit(session)

    with monkeypatch.context() as patched:
        patched.setattr(AsyncSession, "commit", fail_attachment_commit)
        with pytest.raises(RuntimeError, match="Injected attachment commit failure"):
            await db_client.delete(open_path)
    assert (await db_client.get(f"{open_path}/content")).content == _PROBE_PNG_BYTES
    assert storage.exists(key)
    assert (await db_client.delete(open_path)).status_code == 204
    assert not storage.exists(key)
    assert (await db_client.get(f"{open_path}/content")).status_code == 404
    assert _read(await db_client.get(f"{_EXPENSES}/{opened['id']}/attachments"))["items"] == []

    # Simulate the active pointer after a later reasoned reopen.
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, UUID(common["company_id"]))
        await session.execute(update(BookYear).where(BookYear.year == 2026).values(
            active_close_version=None,
        ))
        await session.commit()
    assert (await db_client.delete(f"/api/v1/attachments/{original['id']}")).status_code == 204
    for purchase in (supplier, inbox_expense):
        assert (await db_client.delete(f"{_EXPENSES}/{purchase['id']}")).status_code == 204
    for attachment in (original, supplemental, inbox_file):
        path = f"/api/v1/attachments/{attachment['id']}/content"
        assert (await db_client.get(path)).status_code == 404
        history = await db_client.get(f"{_VERSIONS}/1/attachments/{attachment['id']}/content")
        assert history.status_code == 200 and history.content == _PROBE_PNG_BYTES
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == supplemented


@pytest.mark.parametrize("legacy_snapshot", [False, True])
async def test_receipt_waiting_on_close_lands_only_in_subsequent_evidence(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], monkeypatch: pytest.MonkeyPatch, legacy_snapshot: bool,
) -> None:
    common = await _complete_common(db_client)
    company = UUID(common["company_id"])
    actor = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    waiting = asyncio.Event()

    async def observe_upload_lock(session: AsyncSession, company_id: UUID) -> None:
        waiting.set()
        await book_guard.begin_write(session, company_id)

    dump = FrozenBooks.model_dump

    def dump_without_receipt_membership(snapshot: FrozenBooks, **kwargs: object) -> dict:
        return dump(snapshot, **kwargs, exclude={"receipt_expense_ids"})

    monkeypatch.setattr(expense, "begin_write", observe_upload_lock)
    async with asyncio.TaskGroup() as group, runtime_session_maker() as session:
        with monkeypatch.context() as serialization:
            if legacy_snapshot:
                serialization.setattr(FrozenBooks, "model_dump", dump_without_receipt_membership)
            await book_close.capture_book_close(session, company, 2026, actor, now=clock[0])
        upload = group.create_task(_receipt(db_client, common["supplier"], "waited-for-close.png"))
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert not upload.done()
        await session.commit()
    attachment = upload.result()
    frozen = _read(await db_client.get(f"{_VERSIONS}/1"))
    assert frozen["at_close_evidence"]["expense_attachments"] == []
    assert [item["id"] for item in frozen["subsequent_evidence"]] == [attachment["id"]]


async def test_vat_only_purchase_receipts_follow_the_close_that_recognized_them(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    seed = await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    category, treatment, rate = await _purchase_dictionaries(db_client)
    body = {
        "expense_date": "2026-10-12", "category_id": category, "vat_treatment_id": treatment,
        "vat_rate_id": rate, "net_amount": "100", "vat_amount": "21", "deductible": True,
        "include_in_pl": False,
    }
    baseline_vat = Decimal(_read(await db_client.get(_VAT))["boxes"]["box_5b"]["vat"])
    purchase = _read(await db_client.post(_EXPENSES, json=body), 201)
    assert not purchase["include_in_pl"] and not purchase["is_draft"]
    original = await _receipt(db_client, purchase, "vat-purchase.png")
    without_original = _read(await db_client.post(_EXPENSES, json={
        **body, "expense_date": "2026-12-31", "net_amount": "50", "vat_amount": "10.50",
    }), 201)
    open_purchase = _read(await db_client.post(_EXPENSES, json={
        **body, "expense_date": "2027-01-01",
    }), 201)
    open_original = await _receipt(db_client, open_purchase, "open-purchase.png")
    recurring = await _create_recurring(
        db_client, category_id=category, vat_treatment_id=treatment, vat_rate_id=rate,
        start_date="2026-10-12", net_amount="100", vat_amount="21", max_occurrences=1,
        deductible=True, include_in_pl=False,
    )
    assert _read(await db_client.post(
        f"/api/v1/recurring-expenses/{recurring['id']}/run-now",
    ))["generated"] == 1
    draft, = _read(await db_client.get(f"{_EXPENSES}?is_draft=true"))["items"]
    draft_original = await _receipt(db_client, draft, "unconfirmed-purchase.png")
    vat = _read(await db_client.get(_VAT))
    assert Decimal(vat["boxes"]["box_5b"]["vat"]) - baseline_vat == Decimal("31.50")

    await _complete_flat_bank_year(db_client, 2026)
    frozen = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])
    assert frozen["worksheet"]["profit_loss"]["period_result"] == "0.00"
    evidence = frozen["at_close_evidence"]
    assert evidence["accrual_sources"] == []
    assert [item["id"] for item in evidence["expense_attachments"]] == [original["id"]]
    assert "receipt_expense_ids" not in frozen
    _blocked(await db_client.put(f"{_EXPENSES}/{purchase['id']}", json={
        **body, "vat_amount": "20",
    }))
    _blocked(await db_client.delete(f"/api/v1/attachments/{original['id']}"))

    extra = await _receipt(db_client, purchase, "vat-purchase-supplement.png")
    first_proof = await _receipt(db_client, without_original, "vat-purchase-first-proof.png")
    open_extra = await _receipt(db_client, open_purchase, "open-purchase-supplement.png")
    draft_extra = await _receipt(db_client, draft, "unconfirmed-purchase-supplement.png")
    assert _read(await db_client.get(_VAT)) == vat
    version_path = f"{_VERSIONS}/1"
    supplemented = _read(await db_client.get(version_path))
    assert supplemented["at_close_evidence"] == evidence
    assert {item["id"] for item in supplemented["subsequent_evidence"]} == {
        extra["id"], first_proof["id"],
    }
    for item in (open_original, open_extra, draft_original, draft_extra):
        hidden = await db_client.get(f"{version_path}/attachments/{item['id']}/content")
        assert hidden.status_code == 404

    # Card 16 will publicly reopen the year by moving this same active pointer.
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, UUID(seed["company_id"]))
        await session.execute(update(BookYear).where(BookYear.year == 2026).values(
            active_close_version=None,
        ))
        await session.commit()
    assert (await db_client.delete(f"{_EXPENSES}/{purchase['id']}")).status_code == 204
    for item in (original, extra):
        live = await db_client.get(f"/api/v1/attachments/{item['id']}/content")
        assert live.status_code == 404
    for item in (original, extra, first_proof):
        historical = await db_client.get(f"{version_path}/attachments/{item['id']}/content")
        assert historical.status_code == 200 and historical.content == _PROBE_PNG_BYTES

    open_proof = await _receipt(db_client, without_original, "added-while-reopened.png")
    reclosed = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])
    assert reclosed["metadata"]["version"] == 2
    assert {item["id"] for item in reclosed["at_close_evidence"]["expense_attachments"]} == {
        first_proof["id"], open_proof["id"],
    }
    newest = await _receipt(db_client, without_original, "second-close-supplement.png")
    reclosed = _read(await db_client.get(f"{_VERSIONS}/2"))
    assert [item["id"] for item in reclosed["subsequent_evidence"]] == [newest["id"]]
    assert _read(await db_client.get(version_path)) == supplemented
    for item in (open_proof, newest):
        assert (await db_client.get(
            f"{version_path}/attachments/{item['id']}/content",
        )).status_code == 404
    assert (await db_client.get(
        f"{_VERSIONS}/2/attachments/{original['id']}/content",
    )).status_code == 404


async def test_closed_expense_reference_preserves_live_supplements_and_frozen_edition(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime], monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    supplier, fee = common["supplier"], common["fee"]
    initial = _read(await db_client.get(_WORKSHEET))
    command = _allocation_command(initial, _sources(initial)[fee["id"]], [
        {"row_id": "purchases", "amount": "2.00"},
    ])
    command["supplement_edits"] = [
        _supplement("financial_income", "5.00", "Independent financial statement"),
        _supplement("other_operating_costs", "5.00", "Correction proof 2026-5"),
    ]
    _read(await db_client.put(_ALLOCATIONS, json=command))
    audit = _read(await db_client.get(f"{_ALLOCATIONS}/1"))
    frozen = await _close(db_client, runtime_session_maker, common["company_id"], clock[0])
    supplier_path = f"{_EXPENSES}/{supplier['id']}"
    fee_path = f"{_EXPENSES}/{fee['id']}"
    duplicating = {**_purchase_input(supplier), "reference": "  CORRECTION   Proof 2026-5  "}
    changing_allocation = {**_purchase_input(fee), "reference": "Replaces stored fingerprint"}
    _blocked(await db_client.put(supplier_path, json=duplicating))
    _blocked(await db_client.put(fee_path, json=changing_allocation))
    assert _read(await db_client.get(supplier_path)) == supplier
    assert _read(await db_client.get(fee_path)) == fee
    benign = _read(await db_client.put(supplier_path, json={
        **_purchase_input(supplier), "reference": "Unrelated lookup", "note": "Owner draft note",
    }))
    assert benign["reference"] == "Unrelated lookup" and benign["note"] == "Owner draft note"
    opened = _read(await db_client.post(_EXPENSES, json={
        **_purchase_input(supplier), "expense_date": "2027-01-02",
    }), 201)
    assert _read(await db_client.put(f"{_EXPENSES}/{opened['id']}", json={
        **duplicating, "expense_date": opened["expense_date"],
    }))["reference"].strip() == "CORRECTION   Proof 2026-5"

    edition = income_tax_catalogue.NL_2026
    replacement = replace(edition, identity=edition.identity.model_copy(update={
        "version": "nl-2026-v2-fixture",
    }))
    with monkeypatch.context() as patched:
        patched.setattr(income_tax_catalogue, "EDITION_REGISTRY", (replacement,))
        _blocked(await db_client.put(supplier_path, json=duplicating))
        _blocked(await db_client.put(fee_path, json=changing_allocation))

    company = UUID(common["company_id"])
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        worksheet, _ = await income_tax.project_accounting_on_snapshot(
            session, company, 2026, recognition_through=date(2026, 12, 31),
        )
    rebuilt = worksheet.model_dump(mode="json")
    assert rebuilt["profit_loss"]["period_result"] == "88.00"
    supplement = _rows(rebuilt)["other_operating_costs"]
    assert not supplement["supplement_needs_review"] and supplement["supplemental_delta"] == "5.00"
    manual = _sources(rebuilt)[fee["id"]]
    assert manual["allocation_mode"] == "manual"
    assert manual["splits"] == [{"row_id": "purchases", "amount": "2.00"}]
    assert _read(await db_client.get(f"{_ALLOCATIONS}/1")) == audit
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen


async def test_legacy_purchase_reference_and_file_reach_the_later_recognition_year(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    setup = await _setup(db_client)
    await _source(db_client, ALPHA, 10, date="2025-01-01")
    fields = await _purchases(db_client, setup["rates"]["Zero (0%)"]["id"])
    purchase = _read(await db_client.post(_EXPENSES, json={
        **fields, "net_amount": "0", "expense_date": "2025-12-30", "depreciation_years": 2,
    }), 201)
    attachment = await _receipt(db_client, purchase, "old-legacy-purchase.png")
    await _complete_flat_bank_year(db_client, 2025)
    prior = await _close(db_client, runtime_session_maker, setup["company_id"], clock[0], year=2025)
    await _complete_flat_bank_year(db_client, 2026)
    current = _read(await db_client.get(_WORKSHEET))
    source = _sources(current)[purchase["id"]]
    assert source["recognized_on"] == "2026-12-30"
    _read(await db_client.put(_ALLOCATIONS, json=_allocation_command(current, source, [
        {"row_id": "purchases", "amount": "0"},
    ])))
    frozen = await _close(db_client, runtime_session_maker, setup["company_id"], clock[0])
    for version in (prior, frozen):
        proof, = version["at_close_evidence"]["expense_attachments"]
        assert proof["id"] == attachment["id"] and proof["expense_id"] == purchase["id"]
    _blocked(await db_client.put(f"{_EXPENSES}/{purchase['id']}", json={
        **_purchase_input(purchase), "reference": "Different anniversary reference",
    }))
    path = f"/api/v1/attachments/{attachment['id']}"
    _blocked(await db_client.delete(path), years=[2025, 2026])
    assert (await db_client.get(f"{path}/content")).content == _PROBE_PNG_BYTES
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen
    supplemental = await _receipt(db_client, purchase, "legacy-purchase-extra-proof.png")
    for year in (2025, 2026):
        version_path = f"{_YEARS}/{year}/versions/1"
        detail = _read(await db_client.get(version_path))
        proof, = detail["subsequent_evidence"]
        assert proof["kind"] == "expense_attachment" and proof["id"] == supplemental["id"]
        content_path = f"{version_path}/attachments/{supplemental['id']}/content"
        assert (await db_client.get(content_path)).content == _PROBE_PNG_BYTES


async def test_closed_purchase_and_inbox_keep_snapshots_and_original_files(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    frozen = await _close(db_client, runtime_session_maker, common["company_id"], clock[0])
    supplier = common["supplier"]
    path = f"{_EXPENSES}/{supplier['id']}"
    old_vat = _read(await db_client.get(_VAT))
    tiers = "/api/v1/settings/vat-rate-tiers"
    harmless = {"hoog": 22, "laag": 9, "zero": 0}
    assert _read(await db_client.put(tiers, json=harmless)) == harmless
    _blocked(await db_client.put(tiers, json={**harmless, "zero": 1}))
    assert _read(await db_client.get(tiers)) == harmless
    dictionary_path = f"/api/v1/expense-categories/{supplier['category_id']}"
    _read(await db_client.put(dictionary_path, json={
        "name": "Prospective supplier classification", "default_deductible": False,
    }))
    _blocked(await db_client.delete(dictionary_path))

    body = {
        key: supplier[key] for key in
        ("expense_date", "category_id", "vat_treatment_id",
         "vat_rate_id", "net_amount", "vat_amount")
    }
    _blocked(await db_client.put(path, json={**body, "net_amount": "40"}))
    _blocked(await db_client.put(path, json={**body, "expense_date": "2027-01-02"}))
    _blocked(await db_client.delete(path))
    assert _read(await db_client.get(path)) == supplier

    metadata = _read(await db_client.put(path, json={**body, "note": "Original file retained."}))
    assert metadata["category_name"] == supplier["category_name"]
    assert metadata["deductible"] == supplier["deductible"]
    assert metadata["note"] == "Original file retained."
    staged = _read(await db_client.post(
        "/api/v1/receipt-inbox",
        files=[("files", ("synthetic.png", _PROBE_PNG_BYTES, "image/png"))],
    ), 201)
    inbox = f"/api/v1/receipt-inbox/{staged['id']}"
    confirm = f"{inbox}/confirm?expected_file_revision={staged['file_revision']}"
    _blocked(await db_client.post(confirm, json=body))
    # A recognized earlier expense would invalidate the documented first opening.
    _blocked(await db_client.post(confirm, json={**body, "expense_date": "2025-12-30"}))
    assert _read(await db_client.get(inbox)) == staged
    posted = _read(await db_client.post(confirm, json={**body, "expense_date": "2027-01-05"}), 201)
    assert posted["inbox"]["status"] == "CONFIRMED"
    assert posted["expense"]["attachment_count"] == 1
    _blocked(await db_client.put(f"{_EXPENSES}/{posted['expense']['id']}", json=body))
    assert _read(await db_client.get(_VAT)) == old_vat
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen


async def test_mixed_use_can_confirm_open_year_and_frozen_actual_cannot_be_revised(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client, use_type="MIXED_USE")
    asset = common["asset"]["linked_fixed_asset_id"]
    path = f"/api/v1/fixed-assets/{asset}/annual-use/2026"
    preview = _read(await db_client.post(
        f"{path}/confirm/preview", json={"actual_business_percentage": "100"},
    ))
    confirmed = _read(await db_client.post(f"{path}/confirm", json={
        "actual_business_percentage": "100", "preview_token": preview["preview_token"],
        "reason": "Synthetic actual annual business-use evidence.",
    }))
    frozen = await _close(db_client, runtime_session_maker, common["company_id"], clock[0])
    assert frozen["worksheet"]["profit_loss"]["fixed_asset_depreciation"] == "120.00"
    request = {
        "business_percentage": "80", "expected_version": confirmed["version"],
        "reason": "Synthetic retroactive change of actual use.",
        "preview_token": "0" * 64,
    }
    revision = _read(await db_client.post(f"{path}/revisions/preview", json=request))
    saved = _read(await db_client.get(path))
    before = _read(await db_client.get(f"{path}/revisions"))
    _blocked(await db_client.post(
        f"{path}/revisions", json={**request, "preview_token": revision["preview_token"]},
    ))
    assert _read(await db_client.get(path)) == saved
    assert _read(await db_client.get(f"{path}/revisions")) == before

    future = f"/api/v1/fixed-assets/{asset}/annual-use/2027"
    estimate = _read(await db_client.put(future, json={"estimated_business_percentage": "30"}))
    assert estimate["provisional"]
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen


async def test_recurring_conflict_rolls_back_earlier_open_draft_in_same_batch(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch, clock: list[datetime],
) -> None:
    class JanuaryDate(date):
        @classmethod
        def today(cls) -> date:
            return date(2027, 1, 20)

    monkeypatch.setattr(recurring_expense, "date", JanuaryDate)
    seed = await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    purchase_fields = await _purchases(db_client, seed["rates"]["Zero (0%)"]["id"])
    # The scheduler will create this draft first. Draft-only 2025 does not
    # establish a preceding book while the cursor is still awaiting review.
    earlier = await _create_recurring(
        db_client, **purchase_fields, name="Synthetic open draft", start_date="2025-01-01",
        max_occurrences=1,
    )
    closed = await _create_recurring(
        db_client, **purchase_fields, name="Synthetic closed draft", start_date="2026-12-01",
        max_occurrences=1,
    )
    frozen = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])
    async with runtime_session_maker() as session:
        with pytest.raises(book_guard.BookYearWriteConflict) as blocked:
            await recurring_expense.generate_due_recurring_expenses_all(session)
        assert blocked.value.detail.affected_years == [2026]
        # Even a direct caller catching the conflict cannot commit the earlier
        # draft or its cursor movement.
        await session.commit()
        assert await session.scalar(select(func.count()).select_from(Expense)) == 0
    base = "/api/v1/recurring-expenses"
    assert _read(await db_client.get(f"{base}/{earlier['id']}")) == earlier
    assert _read(await db_client.get(f"{base}/{closed['id']}")) == closed
    _blocked(await db_client.post(f"{base}/{closed['id']}/run-now"))
    assert (await db_client.delete(f"{base}/{closed['id']}")).status_code == 204
    async with runtime_session_maker() as session:
        assert await recurring_expense.generate_due_recurring_expenses_all(session) == 1
        await session.commit()
    assert _read(await db_client.post(f"{base}/{earlier['id']}/run-now"))["generated"] == 0
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen


async def test_mileage_rate_recalculation_rolls_back_both_years_and_future_rate_is_allowed(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    seed = await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    old_trip = _read(await db_client.post(_MILEAGE, json={
        "trip_date": "2026-12-01", "one_way_distance_km": "0.001",
    }), 201)
    future_trip = _read(await db_client.post(_MILEAGE, json={
        "trip_date": "2027-01-10", "one_way_distance_km": "10",
    }), 201)
    frozen = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])
    rules = "/api/v1/mileage-rates"
    proposed = _read(await db_client.post(rules, json={
        "effective_from": "2026-12-01", "rate_per_km": "0.300",
    }), 201)
    preview = _read(await db_client.post(f"{_RECALC}/preview"))
    assert preview["total"] == 2
    payload = {"preview_token": preview["preview_token"]}
    _blocked(await db_client.post(f"{_RECALC}/apply", json=payload))
    _blocked(await db_client.delete(f"{rules}/{old_trip['rate_rule_id']}"))
    assert _read(await db_client.get(f"{_MILEAGE}/{old_trip['id']}")) == old_trip
    assert _read(await db_client.get(f"{_MILEAGE}/{future_trip['id']}")) == future_trip
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(seed["company_id"]))
        assert await session.scalar(select(func.count()).select_from(MileageRateAdjustment)) == 0

    _read(await db_client.put(f"{rules}/{proposed['id']}", json={
        "effective_from": "2027-01-01", "rate_per_km": "0.300",
    }))
    preview = _read(await db_client.post(f"{_RECALC}/preview"))
    assert preview["total"] == 1
    applied = _read(await db_client.post(
        f"{_RECALC}/apply", json={"preview_token": preview["preview_token"]},
    ))
    assert applied["affected_count"] == 1
    assert _read(await db_client.get(f"{_MILEAGE}/{old_trip['id']}")) == old_trip
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen


async def test_mileage_update_resolves_default_before_allowing_closed_note_edit(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    seed = await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    trip = {"trip_date": "2026-12-01", "one_way_distance_km": "0.010", "note": "Recorded"}
    original = _read(await db_client.post(_MILEAGE, json=trip), 201)
    upcoming = {**trip, "trip_date": "2027-01-01"}
    future = _read(await db_client.post(_MILEAGE, json=upcoming), 201)
    bicycle = next(item for item in _read(
        await db_client.get("/api/v1/mileage-transport-types"),
    )["items"] if item["name"] == "Bicycle")
    _read(await db_client.post("/api/v1/mileage-rates", json={
        "transport_type_id": bicycle["id"], "effective_from": "2026-12-01", "rate_per_km": "1.00",
    }), 201)
    frozen = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])

    defaults_path = "/api/v1/settings/mileage-defaults"
    defaults = _read(await db_client.get(defaults_path))
    _read(await db_client.put(defaults_path, json={
        **defaults, "default_transport_type_id": bicycle["id"],
    }))
    changes = {**trip, "note": "Classification request with an edited note"}
    quote = _read(await db_client.post(f"{_MILEAGE}/calculate", json=changes))
    assert quote["amount"] == "0.01"
    path = f"{_MILEAGE}/{original['id']}"
    for fields in ({}, {"transport_type_id": None}, {"transport_type_id": bicycle["id"]}):
        _blocked(await db_client.put(path, json={**changes, **fields}))
        assert _read(await db_client.get(path)) == original
    same_transport = _read(await db_client.put(path, json={
        **changes, "transport_type_id": original["transport_type_id"],
    }))
    assert same_transport["note"] == changes["note"]
    assert same_transport["transport_type_id"] == original["transport_type_id"]
    assert same_transport["rate_rule_id"] == original["rate_rule_id"]
    assert same_transport["amount"] == original["amount"]
    changed_open = _read(await db_client.put(f"{_MILEAGE}/{future['id']}", json={
        **upcoming, "transport_type_id": None,
    }))
    assert changed_open["transport_type_id"] == bicycle["id"]
    assert Decimal(changed_open["amount"]) == Decimal("0.01")
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen


async def test_battery_registry_and_annual_inputs_preserve_closed_quarterly_vat(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    seed = await _setup(db_client)
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    category, treatment, rate = await _purchase_dictionaries(db_client)
    body = {
        "expense_date": "2026-07-12", "category_id": category,
        "vat_treatment_id": treatment, "vat_rate_id": rate,
        "net_amount": "100", "vat_amount": "21", "include_in_pl": False,
    }
    installed = _read(await db_client.post(_EXPENSES, json=body), 201)
    original = await _receipt(db_client, installed, "battery-original.png")
    unregistered = _read(await db_client.post(_EXPENSES, json=body), 201)
    base = "/api/v1/battery-assets"
    register = {
        "acquisition_expense_id": installed["id"], "in_service_date": "2026-10-01",
        "owner_confirms_ordinary_vat_full_deduction": True, "acknowledge_affected_periods": True,
    }
    asset = _read(await db_client.post(base, json=register), 201)
    path = f"{base}/{asset['id']}"
    old_path = f"{path}/annual-use/2026"
    annual_body = {"private_use_percentage": "35", "basis_note": "Synthetic annual evidence."}
    draft = _read(await db_client.put(old_path, json=annual_body))
    saved_draft = _read(await db_client.get(old_path))
    frozen = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])
    vat = _read(await db_client.get(_VAT))

    _blocked(await db_client.post(base, json={
        **register, "acquisition_expense_id": unregistered["id"],
    }))
    annual_confirm = {
        "expected_version": draft["version"], "expected_asset_version": asset["version"],
    }
    _blocked(await db_client.post(f"{old_path}/confirm", json=annual_confirm))
    _blocked(await db_client.post(f"{old_path}/revisions", json={
        **annual_confirm, **annual_body, "private_use_percentage": "45",
        "reason": "Synthetic change to already frozen private use.",
        "acknowledge_affected_periods": ["2026-Q4"],
    }))
    revision = {
        "expected_version": asset["version"], "net_basis": "110",
        "reason": "Synthetic change to already frozen battery basis.",
    }
    proposal = _read(await db_client.post(f"{path}/revisions/preview", json=revision))
    _blocked(await db_client.post(f"{path}/revisions", json={
        **revision, "expected_annual_versions": {"2026": draft["version"]},
        "acknowledge_affected_periods": proposal["affected_periods"],
    }))
    assert _read(await db_client.get(path)) == asset
    assert _read(await db_client.get(old_path)) == saved_draft
    assert _read(await db_client.get(f"{path}/revisions"))["items"] == []
    assert _read(await db_client.get(f"{old_path}/revisions"))["items"] == []

    new_path = f"{path}/annual-use/2027"
    new = _read(await db_client.put(new_path, json=annual_body))
    confirmed = _read(await db_client.post(f"{new_path}/confirm", json={
        **annual_confirm, "expected_version": new["version"],
    }))
    assert confirmed["confirmed"]
    assert _read(await db_client.get(_VAT)) == vat
    assert _read(await db_client.get(f"{_VERSIONS}/1")) == frozen

    clock[0] = clock[0].replace(year=2027)
    await _complete_flat_bank_year(db_client, 2027)
    later_vat = _read(await db_client.get(_VAT.replace("2026", "2027")))
    assert Decimal(later_vat["boxes"]["box_1d"]["known_battery_vat"]) > 0
    later = await _close(db_client, runtime_session_maker, seed["company_id"], clock[0], year=2027)
    assert later["at_close_evidence"]["accrual_sources"] == []
    assert later["at_close_evidence"]["fixed_assets"] == []
    proof, = later["at_close_evidence"]["expense_attachments"]
    assert proof["id"] == original["id"] and proof["expense_id"] == installed["id"]
    original_path = f"/api/v1/attachments/{original['id']}"
    _blocked(await db_client.delete(original_path), 2027, years=[2026, 2027])
    assert (await db_client.get(f"{original_path}/content")).content == _PROBE_PNG_BYTES
    supplemental = await _receipt(db_client, installed, "battery-acquisition-supplement.png")
    unrelated = await _receipt(db_client, unregistered, "unrelated-2026-purchase.png")
    later_version = f"{_YEARS}/2027/versions/1"
    assert [item["id"] for item in _read(await db_client.get(later_version))[
        "subsequent_evidence"
    ]] == [supplemental["id"]]
    for item in (original, supplemental):
        historical = await db_client.get(f"{later_version}/attachments/{item['id']}/content")
        assert historical.status_code == 200 and historical.content == _PROBE_PNG_BYTES
    assert (await db_client.get(
        f"{later_version}/attachments/{unrelated['id']}/content",
    )).status_code == 404


async def test_agent_closed_mileage_uses_safe_mcp_conflict_and_rolls_back_trace(
    db_client: AsyncClient, runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch, clock: list[datetime],
) -> None:
    seed = await _setup(db_client)
    company_id = UUID(seed["company_id"])
    await _source(db_client, ALPHA, 10)
    await _complete_flat_bank_year(db_client, 2026)
    token = _read(await db_client.post("/api/v1/agent-tokens", json={
        "name": "Synthetic mileage test", "scopes": [AgentTokenScope.MILEAGE_CREATE.value],
    }), 201)
    await _close(db_client, runtime_session_maker, seed["company_id"], clock[0])
    monkeypatch.setattr(mcp, "get_session_maker", lambda: runtime_session_maker)
    principal = AgentPrincipal(UUID(token["id"]), company_id, frozenset({
        AgentTokenScope.MILEAGE_CREATE,
    }))
    context = mcp.agent_principal.set(principal)
    request_id = uuid4()
    try:
        mileage = {"trip_date": "2026-12-01", "one_way_distance_km": "10"}
        preview = await mcp.preview_mileage_expense(request_id, AgentMileageWrite(**mileage))
        with pytest.raises(ToolError) as blocked:
            await mcp.server.call_tool("create_mileage_expense", {
                "request_id": str(request_id), "mileage": mileage,
                "preview_token": preview.preview_token,
            })
        assert json.loads(str(blocked.value)) == {
            "detail": {
                "code": "BOOK_YEAR_CLOSED", "affected_years": [2026],
                "resolution": {"kind": "reopen_book_year", "year": 2026},
            },
        }
        async with runtime_session_maker() as session:
            await set_rls_company(session, company_id)
            assert await session.scalar(select(AgentOperation)) is None
            assert await session.scalar(select(func.count()).select_from(Expense)) == 0

        # The failed command left the request ID reusable after updating its date.
        mileage["trip_date"] = "2027-01-05"
        preview = await mcp.preview_mileage_expense(request_id, AgentMileageWrite(**mileage))
        result = await mcp.create_mileage_expense_tool(request_id, preview.mileage,
                                                       preview.preview_token)
        replay = await mcp.create_mileage_expense_tool(request_id, preview.mileage,
                                                       preview.preview_token)
        assert replay.operation.status == "replayed"
        assert replay.mileage == result.mileage
    finally:
        mcp.agent_principal.reset(context)
