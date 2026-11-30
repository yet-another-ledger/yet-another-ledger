"""Bank PDF upload, review generation and M20 transport on isolated PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from io import BytesIO
from uuid import UUID, uuid4

import httpx
import pytest
from pypdf import PdfReader
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_import_integration import IMPORTS, TestBankFileStorage, _upload
from test_bank_import_integration import statement_storage as statement_storage
from test_bank_integration import ENTRIES, SECOND, _authenticate, _register_source
from test_bank_pdf import (
    _join,
    _pdf_page,
    _raster_markup,
    _table,
    annual_pdf,
    annual_pdf_with_continuation,
    complete_text_pdf,
    empty_statement_pdf,
    hybrid_pdf,
    raster_pdf,
    reordered_payment_pdf,
    sample_pdf,
)

from jai.api import settings as settings_api
from jai.db import set_rls_company
from jai.models._enums import SettingLevel
from jai.models.bank_import import BankImportRevision, BankPdfPageAttempt
from jai.schemas.bank_import import BankCandidateRead, BankPdfPageFailure
from jai.schemas.setting import SETTING_KEY_AI, AiSettings
from jai.services import ai, bank_import, bank_pdf, bank_pdf_ocr, settings
from jai.services.storage import Storage

pytestmark = pytest.mark.integration
_SETTINGS = "/api/v1/settings/ai"
_REAL_OCR = bank_pdf_ocr.recognize_page
_MODEL_ROWS = [
    {
        "transaction_date": "2026-04-28",
        "description": "Morning Van",
        "transaction_type": "Card",
        "money_in": None,
        "money_out": "8.00",
        "balance_after": "467.50",
    }
]
_SELECTABLE_MODEL_ROWS = [
    {
        "transaction_date": "2026-02-03",
        "description": "Birch Books as seen by the provider",
        "money_in": "89.75",
        "balance_after": "489.75",
    },
    {
        "transaction_date": "2026-02-08",
        "description": "Evening Workshop North Dock",
        "money_out": "14.25",
        "balance_after": "475.50",
    },
]


@pytest.fixture(autouse=True)
def _isolate_background_sessions_and_settings(
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    settings._cache.clear()
    monkeypatch.setattr(bank_import, "get_session_maker", lambda: runtime_session_maker)
    yield
    settings._cache.clear()


@pytest.fixture(autouse=True)
def _recognize_fixture_scans(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[bytes, int], str]:
    """Supply the fixture's visible raster lines independently of model responses."""
    transcripts: dict[tuple[bytes, int], str] = {}
    original_sample = sample_pdf
    original_hybrid = hybrid_pdf
    original_continuation = annual_pdf_with_continuation
    original_raster = raster_pdf

    async def recognize(content: bytes, page: int, _deadline: float) -> str:
        return transcripts.get((content, page), "")

    def sample(*, scanned_last: bool = False, **options: object) -> bytes:
        content = original_sample(scanned_last=scanned_last, **options)
        if scanned_last:
            transcripts[content, 2] = "2026-04-28     Morning Van     Card     -8.00     467.50"
        return content

    def hybrid(*, with_text_rows: bool = False, in_bottom_margin: bool = False) -> bytes:
        content = original_hybrid(with_text_rows=with_text_rows, in_bottom_margin=in_bottom_margin)
        closing = "467.50" if with_text_rows else "392.00"
        transcripts[content, 1] = f"2026-04-28    Morning Van    Card    -8.00    {closing}"
        return content

    def continuation(*, detailed: bool) -> bytes:
        content = original_continuation(detailed=detailed)
        transcripts[content, 2] = (
            "2026-03-31    Canal Studio    Transfer    +90.00    490.00\n"
            "2026-06-30    North Depot    Card        -20.00    470.00"
            if detailed else "Annual balance summary continued: Credits EUR 90.00; Debits EUR 20.00"
        )
        return content

    def raster(*texts: str) -> bytes:
        content = original_raster(*texts)
        transcripts.update({(content, page): text for page, text in enumerate(texts, 1)})
        return content

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    module = sys.modules[__name__]
    for name, wrapper in {
        "sample_pdf": sample,
        "hybrid_pdf": hybrid,
        "annual_pdf_with_continuation": continuation,
        "raster_pdf": raster,
    }.items():
        monkeypatch.setattr(module, name, wrapper)
    return transcripts


async def _get_preview(client: httpx.AsyncClient, path: str) -> dict:
    response = await client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    return response.json()


async def _upload_pdf(client: httpx.AsyncClient, content: bytes, source_id: str) -> str:
    response = await _upload(
        client, source_id, filename="invented.pdf", content=content, content_type="application/pdf"
    )
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["file"]["format"] == "PDF"
    return f"{IMPORTS}/{item['id']}"


async def _enable_pdf(client: httpx.AsyncClient, protocol: str = "responses") -> None:
    initial = await client.get(_SETTINGS)
    assert initial.status_code == 200
    assert initial.json()["bank_pdf_fallback_enabled"] is False
    configured = await client.put(
        _SETTINGS,
        json={
            "enabled": True,
            "api_protocol": protocol,
            "api_key": "generated-synthetic-key",
            "base_url": "https://provider.invalid/v1",
            "expected_base_url": "https://provider.invalid/v1",
            "model": "synthetic-vision",
        },
    )
    assert configured.status_code == 200, configured.text
    changed = await client.put(_SETTINGS, json={"bank_pdf_fallback_enabled": True})
    assert changed.status_code == 200, changed.text
    assert changed.json()["bank_pdf_fallback_enabled"] is True
    assert changed.json()["api_protocol"] == protocol
    assert changed.json()["base_url"] == "https://provider.invalid/v1"
    assert changed.json()["api_key_set"] is True
    assert "api_key" not in changed.json()


def _mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], Awaitable[httpx.Response]],
) -> None:
    original = ai.suggest_bank_pdf_page

    async def suggest(
        cfg: AiSettings,
        content: bytes,
        page_number: int,
        *,
        before_dispatch: Callable[[], Awaitable[None]],
    ) -> tuple[list[BankCandidateRead], BankPdfPageFailure | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock:
            return await original(
                cfg, content, page_number, client=mock, before_dispatch=before_dispatch
            )

    monkeypatch.setattr(ai, "suggest_bank_pdf_page", suggest)


def _provider_claim(request: httpx.Request, *, protocol: str = "responses") -> None:
    assert request.headers.get("Authorization") == "Bearer generated-synthetic-key"
    data = json.loads(request.content)
    assert data["model"] == "synthetic-vision"
    if protocol == "responses":
        assert request.url.path == "/v1/responses"
        assert data["store"] is False
        content = data["input"][0]["content"]
        images = [part["image_url"] for part in content if part["type"] == "input_image"]
    else:
        assert request.url.path == "/v1/chat/completions"
        content = data["messages"][0]["content"]
        images = [part["image_url"]["url"] for part in content if part["type"] == "image_url"]
    assert len(images) == 1 and images[0].startswith("data:image/png;base64,")


def _success(*, rows: list[dict] | None = None, protocol: str = "responses") -> httpx.Response:
    result = json.dumps({"rows": _MODEL_ROWS if rows is None else rows})
    if protocol == "responses":
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": result,
                            }
                        ],
                    }
                ],
            },
        )
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": result},
                    "finish_reason": "stop",
                }
            ]
        },
    )


async def test_pdf_preview_preserves_text_summary_missing_page_and_original(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Text pages and explicitly disabled fallback must stay local.")

    _mock_transport(monkeypatch, forbidden)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    content = sample_pdf()
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert preview["status"] == "READY"
    assert preview["pdf"]["completed_pages"] == preview["pdf"]["total_pages"] == 2
    (group,) = preview["statements"]
    assert group["source_id"] == source["id"]
    assert len(group["candidates"]) == 3
    assert group["candidates"][-1]["source_location"]["page"] == 2
    assert (await db_client.get(f"{path}/original")).content == content
    other = await _register_source(db_client, SECOND)
    mismatch = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Check source identity",
            "statements": [{"id": group["id"], "source_id": other["id"]}],
        },
    )
    assert mismatch.status_code == 400, mismatch.text
    assert mismatch.json()["detail"] == "BANK_PDF_SOURCE_MISMATCH"

    missing = await _get_preview(
        db_client,
        await _upload_pdf(
            db_client,
            sample_pdf(missing_last=True),
            source["id"],
        ),
    )
    assert missing["completeness"] == "INCOMPLETE"
    assert missing["statements"][0]["diagnostics"][0]["code"] == "BANK_PDF_PAGE_COUNT"

    annual = await _get_preview(db_client, await _upload_pdf(db_client, annual_pdf(), source["id"]))
    assert annual["pdf"]["summary_only"] is True
    assert annual["statements"][0]["candidates"] == []
    assert annual["pdf"]["pages"][0]["status"] == "SUMMARY_ONLY"
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize(("declaration", "placement", "complete"), [
    ("Page 1 of 2", "left", False),
    ("Pagina 1 van 2", "right", False),
    ("Page 2 of 1", "delimited", False),
    ("Page 1 of 1", "right", True),
    ("Pagina 1 van 1", "left", True),
    (None, "left", True),
    ("Page 1 of 2", "center", False),
    ("Pagina 1 van 1", "center", True),
    ("Page 1 of 2", "title", False),
    ("Page 1 of 1", "title", True),
    ("Page 1 of 2", "unknown", False),
    ("Page 1 of 1", "unknown", True),
    ("Page 1 of 2", "conflicting", False),
])
async def test_text_pdf_preserves_pagination_and_metadata_on_the_same_row(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    declaration: str | None,
    placement: str,
    complete: bool,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    label = "Afschriftnummer" if (declaration or "").startswith("Pagina") else "Statement number"
    metadata = f"{label}: 202602"
    aligned_fields: dict[str, str] = {}
    if declaration is None:
        banner = f"<p>{metadata}&emsp;2</p>"
    elif placement == "delimited":
        banner = f"<p>{metadata} | {declaration}</p>"
    else:
        if placement == "center":
            fields = (metadata, declaration, "Generated on: 2026-03-01", "BIC: TESTNL2A")
            aligned_fields = {"Generated on": "2026-03-01", "BIC": "TESTNL2A"}
        elif placement == "title":
            fields = ("Bank statement", declaration, metadata)
            aligned_fields = {"Statement title": "Bank statement"}
        elif placement == "unknown":
            fields = ("Invented Bank", metadata, declaration, "Member service")
        elif placement == "conflicting":
            fields = ("Page 1 of 1", metadata, declaration)
        elif placement == "left":
            fields = (declaration, metadata)
        else:
            fields = (metadata, declaration)
        banner = (
            '<div style="display:flex;justify-content:space-between">'
            + "".join(f"<span>{field}</span>" for field in fields)
            + "</div>"
        )
    content = _pdf_page(
        banner + f"<p>IBAN: {source['iban']}</p><p>Currency: EUR</p>"
        "<p>Account holder: Turn to Page 4 of 9</p>"
        "<p>Statement period: 2026-02-01 to 2026-02-28</p>"
        "<p>Opening balance: 110.00</p><p>Closing balance: 137.00</p>"
        "<p>Total money in: 27.00</p><p>Total money out: 0.00</p>"
        "<p>Number of transactions: 1</p>"
        + _table(
            "<tr><td>2026-02-08</td><td>Page 3 of 7</td><td>Transfer</td>"
            "<td>27.00</td><td></td><td>137.00</td></tr>"
        ),
        heading="" if placement == "title" else "Bank statement",
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    (page,) = preview["pdf"]["pages"]
    (group,) = preview["statements"]
    assert preview["status"] == ("READY" if complete else "NEEDS_REVIEW")
    assert preview["completeness"] == ("COMPLETE" if complete else "INCOMPLETE")
    assert group["extraction_complete"] is complete
    (row,) = group["candidates"]
    assert Decimal(row["amount"]) == 27 and row["description"] == "Page 3 of 7"
    observations = {item["source_label"]: item for item in page["observations"]}
    assert observations["Account holder"]["raw_value"] == "Turn to Page 4 of 9"
    diagnostics = [item for item in group["diagnostics"] if item["code"] == "BANK_PDF_PAGE_COUNT"]
    if declaration is None:
        assert "Page" not in observations
        assert observations[label]["raw_value"].split() == ["202602", "2"]
    else:
        assert observations[label]["raw_value"] == "202602"
        pagination = observations["Page"]
        assert pagination["raw_value"] == declaration
        assert pagination["source_location"] == observations[label]["source_location"]
        assert pagination["source_location"]["page"] == 1 and pagination["source_location"]["row"]
        (original_page,) = PdfReader(BytesIO(content)).pages
        original_lines = original_page.extract_text(extraction_mode="layout").splitlines()
        original_line = original_lines[pagination["source_location"]["row"] - 1]
        assert declaration in original_line and metadata in original_line
        for field_label, value in aligned_fields.items():
            assert observations[field_label]["raw_value"] == value and value in original_line
            assert observations[field_label]["source_location"] == pagination["source_location"]
        if placement == "conflicting":
            assert [
                item["raw_value"] for item in page["observations"] if item["source_label"] == "Page"
            ] == ["Page 1 of 1", declaration]
        if not complete:
            assert [item["location"] for item in diagnostics] == [pagination["source_location"]]
    assert bool(diagnostics) is not complete
    assert (await db_client.get(f"{path}/original")).content == content
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize(("placement", "brand", "declaration", "complete"), [
    ("right", "Harborlight Bank", "Page 1 of 2", False),
    ("left", "Page 4 of 9 Holdings", "Page 1 of 1", True),
    ("before-divider", "Eikendal", "Pagina 1 van 2", False),
    ("after-divider", "Willows Mutual", "Pagina 1 van 1", True),
    ("plain", "Page 4 of 9 Holdings", None, True),
    ("plain", "Turn to&ensp;Page 4 of 9", None, True),
])
async def test_text_pdf_counts_a_page_cell_beside_unlabelled_brand(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    placement: str,
    brand: str,
    declaration: str | None,
    complete: bool,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    if placement == "plain":
        banner = f"<p>{brand}</p>"
    elif placement == "before-divider":
        banner = f"<p>{declaration} | {brand}</p>"
    elif placement == "after-divider":
        banner = f"<p>{brand} | {declaration}</p>"
    else:
        left, right = (declaration, brand) if placement == "left" else (brand, declaration)
        banner = (
            '<div style="display:flex;justify-content:space-between">'
            f"<span>{left}</span><span>{right}</span></div>"
        )
    footer = placement in {"left", "after-divider"}
    content = _pdf_page(
        ("" if footer else banner)
        + f"<p>IBAN: {source['iban']}</p><p>Currency: EUR</p>"
        "<p>Statement period: 2026-02-01 to 2026-02-28</p>"
        "<p>Opening balance: 90.00</p><p>Closing balance: 117.00</p>"
        "<p>Total money in: 27.00</p><p>Total money out: 0.00</p>"
        "<p>Number of transactions: 1</p>"
        + _table(
            "<tr><td>2026-02-08</td><td>Page 4 of 9</td><td>Transfer</td>"
            "<td>27.00</td><td></td><td>117.00</td></tr>"
        )
        + (banner if footer else ""),
        heading="",
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    (page,) = preview["pdf"]["pages"]
    (statement,) = preview["statements"]
    (row,) = statement["candidates"]
    assert row["description"] == "Page 4 of 9" and Decimal(row["amount"]) == 27
    assert preview["status"] == ("READY" if complete else "NEEDS_REVIEW")
    assert page["status"] == "TEXT_EXTRACTED" and statement["extraction_complete"] is complete
    observations = {item["source_label"]: item for item in page["observations"]}
    diagnostics = [
        item for item in statement["diagnostics"] if item["code"] == "BANK_PDF_PAGE_COUNT"
    ]
    if declaration is None:
        assert "Page" not in observations and not diagnostics
    else:
        pagination = observations["Page"]
        assert pagination["raw_value"] == declaration
        anchor = pagination["source_location"]
        assert anchor["page"] == 1 and anchor["row"] is not None
        (original_page,) = PdfReader(BytesIO(content)).pages
        original_lines = original_page.extract_text(extraction_mode="layout").splitlines()
        original = original_lines[anchor["row"] - 1]
        assert declaration in original and brand in original
        assert observations["Text beside page number"]["raw_value"] == brand
        assert observations["Text beside page number"]["source_location"] == anchor
        assert [item["location"] for item in diagnostics] == ([] if complete else [anchor])
    assert (await db_client.get(f"{path}/original")).content == content
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize(("dutch", "total_pages", "unused_amount", "name_prefix", "malformed"), [
    (False, 1, "", "", False),
    (False, 2, "", "", False),
    (True, 1, "", "", False),
    (True, 2, "", "", False),
    (False, 1, "-", "", False),
    (False, 1, "—", "", False),
    (True, 2, "—", "", False),
    (False, 1, "", "Harbor Books", False),
    (True, 2, "", "Noorderhaven", False),
    (False, 2, "-", "", True),
    (True, 1, "—", "Noorderhaven", True),
])
async def test_pdf_pagination_does_not_split_a_reordered_transaction(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    dutch: bool,
    total_pages: int,
    unused_amount: str,
    name_prefix: str,
    malformed: bool,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    content = reordered_payment_pdf(
        source["iban"], dutch=dutch, total_pages=total_pages, unused_amount=unused_amount,
        first_name_line=name_prefix, malformed_date=malformed,
        close_footer="left" if total_pages == 2 else "right",
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    (page,) = preview["pdf"]["pages"]
    (statement,) = preview["statements"]
    merchant = "Pagina 4 van 9" if dutch else "Page 4 of 9"
    header, footer = (
        ("Pagina 1", f"Pagina 1 van {total_pages}")
        if dutch else ("Page 1", f"Page 1 of {total_pages}")
    )
    complete = total_pages == 1 and not malformed
    assert preview["status"] == ("READY" if complete else "NEEDS_REVIEW")
    assert statement["extraction_complete"] is complete
    if malformed:
        assert page["status"] == "FAILED" and not statement["candidates"]
        unresolved = [
            item for item in page["observations"]
            if item["source_label"] == "Unresolved printed transaction-shaped line"
        ]
        assert [item["raw_value"].split()[0] for item in unresolved] == (
            ["Transfer", "Pagina"] if name_prefix else ["Page"]
        )
        assert "SYN-123" in unresolved[0]["raw_value"]
        assert (merchant if name_prefix else ("08-02-XXXX" if dutch else "2026-02-XX")) in (
            unresolved[-1]["raw_value"]
        )
        anchor = unresolved[0]["source_location"]
    else:
        assert page["status"] == "TEXT_EXTRACTED"
        (transaction,) = statement["candidates"]
        name = f"{name_prefix}\n{merchant}" if name_prefix else merchant
        assert transaction["description"] == name and transaction["reference"] == "SYN-123"
        assert Decimal(transaction["amount"]) == (-27 if dutch else 27)
        assert Decimal(transaction["balance_after"]) == (63 if dutch else 117)
        assert transaction["booking_date"] == ("2026-02-08" if dutch else None)
        assert transaction["value_date"] is None
        assert transaction["transaction_date"] == (None if dutch else "2026-02-08")
        (date_fact,) = transaction["date_observations"]
        anchor = transaction["source_location"]
        assert date_fact["source_location"] == anchor
        assert date_fact["source_label"] == ("Boekdatum" if dutch else "Date")
    assert anchor["page"] == 1
    (original,) = PdfReader(BytesIO(content)).pages
    lines = original.extract_text(extraction_mode="layout").splitlines()
    assert all(part in lines[anchor["row"] - 1] for part in (name_prefix or merchant, "SYN-123"))
    if name_prefix:
        assert lines[anchor["row"]].strip() == merchant
    declarations = [item for item in page["observations"] if item["source_label"] == "Page"]
    assert [item["raw_value"] for item in declarations] == [header, footer]
    assert "Harborlight Bank" in lines[declarations[0]["source_location"]["row"] - 1]
    assert lines[declarations[1]["source_location"]["row"] - 1].strip() == footer
    assert {
        item["source_label"]: item["raw_value"] for item in page["observations"]
    }["Generated on"] == "2026-03-01"
    assert [
        item["location"] for item in statement["diagnostics"]
        if item["code"] == "BANK_PDF_PAGE_COUNT"
    ] == ([] if total_pages == 1 else [declarations[1]["source_location"]])
    assert (await db_client.get(f"{path}/original")).content == content
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize("unreadable_body", [False, True])
async def test_balance_summary_totals_cannot_become_transaction_suggestions(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    unreadable_body: bool,
) -> None:
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        return _success(rows=[
            {"transaction_date": "2026-12-31", "money_in": "90.00"},
            {"transaction_date": "2026-12-31", "money_out": "20.00"},
        ])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = annual_pdf(letterhead=True, unreadable_body=unreadable_body)
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert preview["pdf"]["summary_only"] is not unreadable_body
    (page,) = preview["pdf"]["pages"]
    assert page["status"] == ("FAILED" if unreadable_body else "SUMMARY_ONLY")
    assert page["failure"] == ("INVALID_SUGGESTION" if unreadable_body else None)
    assert page["suggestions"] == []
    assert calls == int(unreadable_body)
    assert {(item["source_label"], item["raw_value"]) for item in page["observations"]} >= {
        ("Document title", "Annual balance summary"),
        ("Total credits", "EUR 90.00"),
        ("Total debits", "EUR 20.00"),
    }
    assert (await db_client.get(f"{path}/original")).content == content
    (group,) = preview["statements"]
    assert group["opening_balance"] == "400.00" and group["closing_balance"] == "470.00"
    assert group["candidates"] == []
    adopted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Checked the original annual summary",
            "accept_pdf_pages": [1],
        },
    )
    assert adopted.status_code == 400, adopted.text
    assert adopted.json()["detail"] == "BANK_PDF_PAGE_NOT_SUGGESTED"


@pytest.mark.parametrize("explicit_empty", [False, True])
async def test_pdf_disallows_model_rows_without_transaction_evidence_in_summary_or_empty_page(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    explicit_empty: bool,
) -> None:
    calls = 0
    day, debit, closing = ("2026-04-30", "90.00", "400.00") if explicit_empty else (
        "2026-12-31", "20.00", "470.00"
    )

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        return _success(rows=[
            {"transaction_date": day, "money_in": "90.00", "balance_after": "490.00"},
            {"transaction_date": day, "money_out": debit, "balance_after": closing},
        ])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = (
        empty_statement_pdf(with_seal=True)
        if explicit_empty
        else annual_pdf_with_continuation(detailed=False)
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert preview["status"] == "NEEDS_REVIEW" and preview["completeness"] == "INCOMPLETE"
    assert calls == 1 and not preview["pdf"]["summary_only"]
    pages = preview["pdf"]["pages"]
    last = pages[-1]
    assert last["status"] == "FAILED" and last["failure"] == "INVALID_SUGGESTION"
    assert last["suggestions"] == []
    first_observations = {
        (item["source_label"], item["raw_value"], item["source_location"]["page"])
        for item in pages[0]["observations"]
    }
    if explicit_empty:
        assert ("No transactions", "No transactions", 1) in first_observations
    else:
        assert [page["status"] for page in pages] == ["SUMMARY_ONLY", "FAILED"]
        assert first_observations >= {
            ("Document title", "Annual balance summary", 1),
            ("Total credits", "EUR 90.00", 1),
            ("Total debits", "EUR 20.00", 1),
        }
    (group,) = preview["statements"]
    assert group["opening_balance"] == "400.00" and group["closing_balance"] == closing
    assert group["candidates"] == []
    adopted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Compared page with original",
            "accept_pdf_pages": [last["page_number"]],
        },
    )
    assert adopted.status_code == 400, adopted.text
    assert adopted.json()["detail"] == "BANK_PDF_PAGE_NOT_SUGGESTED"
    assert (await _get_preview(db_client, path)) == preview
    assert (await db_client.get(f"{path}/original")).content == content


async def test_summary_cover_allows_a_distinct_hybrid_page_with_printed_transaction_details(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{
            "transaction_date": "2026-06-30",
            "description": "North Depot",
            "money_out": "20.00",
            "balance_after": "470.00",
        }])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = annual_pdf_with_continuation(detailed=True)
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert not preview["pdf"]["summary_only"]
    assert [page["status"] for page in preview["pdf"]["pages"]] == ["SUMMARY_ONLY", "SUGGESTED"]
    (printed_row,) = preview["statements"][0]["candidates"]
    assert printed_row["source_location"]["page"] == 2 and printed_row["source_location"]["row"]
    accepted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Verified the imaged detail against the original",
            "accept_pdf_pages": [2],
        },
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["status"] == "READY" and result["completeness"] == "COMPLETE"
    assert [page["status"] for page in result["pdf"]["pages"]] == ["SUMMARY_ONLY", "REVIEWED"]
    first, last = result["statements"][0]["candidates"]
    assert first == printed_row
    assert (last["description"], last["amount"], last["source_location"]["page"]) == (
        "North Depot", "-20.00", 2
    )
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("scanned_page", [None, 1, 2])
async def test_annual_cover_keeps_unmarked_continuation_as_aggregate_evidence(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    _recognize_fixture_scans: dict[tuple[bytes, int], str],
    scanned_page: int | None,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[
            {"transaction_date": "2026-12-31", "money_in": "90.00", "balance_after": "490.00"},
            {"transaction_date": "2026-12-31", "money_out": "20.00", "balance_after": "470.00"},
        ])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    cover = (
        "Annual balance summary 2026\nOpening balance: EUR 400.00\n"
        "Total credits: EUR 90.00\nTotal debits: EUR 20.00\nClosing balance: EUR 470.00"
    )
    scan = (
        "Bank statement\n2026-12-31    Aggregate credits    +90.00    490.00\n"
        "2026-12-31    Aggregate debits     -20.00    470.00\nPage 2 of 2"
    )
    aggregate_table = _table(
        "<tr><td>2026-12-31</td><td>Aggregate credits</td><td>Credit</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
        "<tr><td>2026-12-31</td><td>Aggregate debits</td><td>Debit</td>"
        "<td></td><td>20.00</td><td>470.00</td></tr>"
    )
    content = _join(
        raster_pdf(cover) if scanned_page == 1 else annual_pdf(),
        raster_pdf(scan) if scanned_page == 2 else _pdf_page(aggregate_table),
    )
    if scanned_page is not None:
        _recognize_fixture_scans[content, scanned_page] = cover if scanned_page == 1 else scan
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    (statement,) = preview["statements"]
    first, continuation = preview["pdf"]["pages"]
    assert first["status"] == "SUMMARY_ONLY"
    assert preview["status"] == "NEEDS_REVIEW" and not statement["candidates"]
    assert (statement["opening_balance"], statement["closing_balance"]) == ("400.00", "470.00")
    assert not continuation["suggestions"]
    evidence = [item for item in continuation["observations"] if "Aggregate" in item["raw_value"]]
    assert len(evidence) == 2
    assert all(item["source_label"] in {"Reported aggregate row", "Reported annual aggregate row"}
               and item["source_location"]["page"] == 2 for item in evidence)
    assert (await db_client.get(f"{path}/original")).content == content
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize("heading", ["Transaction appendix", "Transaction<br>appendix"])
async def test_annual_appendix_preserves_a_real_counterparty_on_its_continuation(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    heading: str,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    content = _join(
        annual_pdf(),
        _pdf_page(_table(
            "<tr><td>2026-03-31</td><td>Canal Studio</td><td>Transfer</td>"
            "<td>90.00</td><td></td><td>490.00</td></tr>"
        ), heading=heading),
        _pdf_page(_table(
            "<tr><td>2026-06-30</td><td>Total</td><td>Card</td>"
            "<td></td><td>20.00</td><td>470.00</td></tr>"
        ), heading=""),
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert preview["status"] == "READY" and preview["pdf"]["completed_pages"] == 3
    (statement,) = preview["statements"]
    assert [(row["description"], row["source_location"]["page"])
            for row in statement["candidates"]] == [("Canal Studio", 2), ("Total", 3)]


@pytest.mark.parametrize(
    ("heading", "scan"),
    [
        ("Annual totals continued", None),
        ("2026 Annual totals (continued)", None),
        ("2026 Annual totals by transaction type (continued)", None),
        ("2026 Annual totals by\ntransaction type (continued)", None),
        ("2026 Annual totals by\ntransaction type (continued)", 2),
        ("2026 Annual\ntotals according\nto processing channel", None),
        ("2026 Annual totals (grouped\nby processing channel)", 2),
        ("Annual totals 2026\nby payment channel", None),
        ("Card payment totals for each merchant category", None),
        ("Summary of transactions grouped by settlement channel", 2),
        ("Total credits by receiving account", None),
        ("Total credits:\nreceiving account", None),
        ("Continuation of the 2026 Annual totals", 1),
        ("Jaartotalen 2026 – vervolg", 2),
        ("(2026) Jaartotalen – vervolg", None),
        ("Jaartotalen per betaalmethode", 2),
        ("Jaartotalen\nuitgesplitst naar\nbetaalmethode", 2),
        ("Totaal uitgesplitst naar rubriek", None),
        ("Jaaroverzicht per betaalproduct", None),
    ],
)
async def test_annual_totals_section_retains_named_categories_and_no_transactions(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    heading: str,
    scan: int | None,
) -> None:
    if scan is not None and shutil.which("tesseract") is None:
        pytest.skip("Local OCR engine is unavailable")
    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", _REAL_OCR)

    async def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("A readable annual totals page must be handled locally")

    _mock_transport(monkeypatch, forbidden)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    cover = (
        "Annual balance summary 2026\nOpening balance: EUR 400.00\n"
        "Total credits: EUR 90.00\nTotal debits: EUR 20.00\nClosing balance: EUR 470.00\n"
        "Page 1 of 2"
    )
    rows = (
        "<tr><td>2026-12-30</td><td>Merchant rebates</td><td>Transfer</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
        "<tr><td>2026-12-31</td><td>Debit corrections</td><td>Card</td>"
        "<td></td><td>20.00</td><td>470.00</td></tr>"
    )
    scan_text = (
        f"Bank statement\n{heading}\n"
        "Date        Counterparty         Type        Money in   Money out   Balance\n"
        "2026-12-30  Merchant rebates     Transfer    90.00                  490.00\n"
        "2026-12-31  Debit corrections    Card                   20.00       470.00\n"
        "Card interchange: EUR 7.00\nPage 2 of 2"
    )
    html_heading = heading.replace("\n", "<br>")
    content = _join(
        raster_pdf(cover) if scan == 1 else annual_pdf(),
        raster_pdf(scan_text) if scan == 2 else _pdf_page(
            f"<h2>{html_heading}</h2>" + _table(rows)
            + "<p>Card interchange: EUR 7.00</p><p>Page 2 of 2</p>",
        ),
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert preview["pdf"]["summary_only"]
    first, second = preview["pdf"]["pages"]
    assert first["status"] == second["status"] == "SUMMARY_ONLY"
    (statement,) = preview["statements"]
    assert not statement["candidates"]
    assert (statement["opening_balance"], statement["closing_balance"]) == ("400.00", "470.00")
    (section,) = [item for item in second["observations"] if item["source_label"] in {
        "Totals section", "Document title",
    }]
    assert bank_pdf._heading_subject(section["raw_value"]) == bank_pdf._heading_subject(heading)
    assert section["source_location"]["page"] == 2 and section["source_location"]["row"]
    assert len(section["raw_value"].splitlines()) == len(heading.splitlines())
    aggregates = [
        item for item in second["observations"] if item["source_label"] == "Reported aggregate row"
    ]
    assert len(aggregates) == 3
    assert all(item["source_location"]["page"] == 2 and item["source_location"]["row"]
               for item in aggregates)
    assert all(item["source_location"]["row"] > section["source_location"]["row"]
               for item in aggregates)
    assert all(
        name in item["raw_value"]
        for name, item in zip(("Merchant rebates", "Debit corrections", "Card interchange"),
                              aggregates, strict=True)
    )
    assert (await db_client.get(f"{path}/original")).content == content
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize(
    ("claim", "detail", "adoptable"),
    [
        ("No transactions in this statement", False, False),
        ("No transactions in this statement", True, False),
        ("No transactions on this page", True, True),
    ],
)
async def test_empty_declarations_respect_their_printed_scope(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    _recognize_fixture_scans: dict[tuple[bytes, int], str],
    claim: str,
    detail: bool,
    adoptable: bool,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[
            {"transaction_date": "2026-04-30", "money_in": "90.00", "balance_after": "490.00"},
            {"transaction_date": "2026-04-30", "money_out": "90.00", "balance_after": "400.00"},
        ])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    last = (
        "2026-04-30    Oak Library    Transfer    +90.00    490.00\n"
        "2026-04-30    Hazel Studio   Transfer    -90.00    400.00"
        if detail else "Terms and contact information"
    ) + "\nPage 2 of 2"
    content = _join(
        empty_statement_pdf(with_seal=False, claim=claim, footer="<p>Page 1 of 2</p>"),
        raster_pdf(last),
    )
    _recognize_fixture_scans[content, 2] = last
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    first, second = preview["pdf"]["pages"]
    assert first["status"] == "EMPTY"
    assert second["status"] == ("SUGGESTED" if adoptable else "FAILED")
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "Checked the scope printed on the original",
        "accept_pdf_pages": [2],
    })
    if adoptable:
        assert adopted.status_code == 200, adopted.text
        assert adopted.json()["status"] == "READY"
    else:
        assert adopted.status_code == 400, adopted.text
        assert (await _get_preview(db_client, path))["statements"][0]["candidates"] == []
    assert (await db_client.get(f"{path}/original")).content == content


async def test_scanned_annual_summary_retains_annual_facts_without_model_rows(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("The original is a visually identified summary without transaction details.")

    _mock_transport(monkeypatch, forbidden)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        "Annual balance summary 2026\nOpening balance: EUR 400.00\n"
        "Total credits: EUR 90.00\nTotal debits: EUR 20.00\nClosing balance: EUR 470.00"
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    assert preview["pdf"]["summary_only"] is True
    (page,) = preview["pdf"]["pages"]
    assert page["status"] == "SUMMARY_ONLY" and page["attempt"] is None
    assert {item["source_label"] for item in page["observations"]} >= {
        "Document title", "Scanned Total credits", "Scanned Total debits",
    }
    (group,) = preview["statements"]
    assert group["currency"] == "EUR" and group["coverage_end"] == "2026-12-31"
    assert group["opening_balance"] == "400.00" and group["closing_balance"] == "470.00"
    assert group["candidates"] == []
    rejected = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "Checked the original annual summary",
        "accept_pdf_pages": [1],
    })
    assert rejected.status_code == 400, rejected.text
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_real_ocr_keeps_total_counterparties_and_rejects_netted_subset(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", _REAL_OCR)
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "Date          Description          Money in      Money out      Balance\n"
        "2026-02-02    Oak Library             90.00                      490.00\n"
        "2026-03-03    Total                   20.00                      510.00\n"
        "2026-03-04    Total                                  20.00       490.00\n"
        "Closing balance: 490.00"
    )
    rows = [
        {"transaction_date": "2026-02-02", "description": "Oak Library",
         "money_in": "90.00", "balance_after": "490.00"},
        {"transaction_date": "2026-03-03", "description": "Total",
         "money_in": "20.00", "balance_after": "510.00"},
        {"transaction_date": "2026-03-04", "description": "Total",
         "money_out": "20.00", "balance_after": "490.00"},
    ]
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        return _success(rows=rows[:1] if calls == 1 else rows)

    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    (page,) = preview["pdf"]["pages"]
    assert page["status"] == "FAILED" and page["failure"] == "INVALID_SUGGESTION"
    assert sum(
        item["source_label"] == "Scanned transaction row" for item in page["observations"]
    ) == 3
    rejected = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "One row omits the offsetting payments",
        "accept_pdf_pages": [1],
    })
    assert rejected.status_code == 400, rejected.text
    retry = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": preview["review_version"],
    })
    assert retry.status_code == 200, retry.text
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": retry.json()["review_version"],
        "reason": "Compared all three rows against the original",
        "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200, adopted.text
    assert adopted.json()["status"] == "READY" and calls == 2
    (group,) = adopted.json()["statements"]
    assert [(row["description"], Decimal(row["amount"])) for row in group["candidates"]] == [
        ("Oak Library", Decimal("90")), ("Total", Decimal("20")), ("Total", Decimal("-20")),
    ]
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("currency", ["EUR", "USD", None])
async def test_fully_scanned_statement_uses_currency_visible_on_original(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    currency: str | None,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{**_MODEL_ROWS[0], "balance_after": "392.00"}])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    reported = "" if currency is None else f"Currency: {currency}\n"
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\n{reported}"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "2026-04-28    Morning Van    Card    -8.00    392.00\nClosing balance: 392.00"
    )
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    (group,) = preview["statements"]
    assert group["currency"] == currency and group["source_id"] == source["id"]
    assert group["candidates"] == []
    assert preview["pdf"]["pages"][0]["status"] == "SUGGESTED"
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "Compared the scan to the advisory row",
        "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200, adopted.text
    current = await _get_preview(db_client, path)
    assert current["status"] == ("READY" if currency == "EUR" else "NEEDS_REVIEW")
    assert current["statements"][0]["currency"] == currency
    assert current["statements"][0]["candidates"][0]["description"] == "Morning Van"
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("reviewed_opening", ["400.00", None])
async def test_pdf_retry_recovers_local_evidence_and_keeps_explicit_review_fields(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    reviewed_opening: str | None,
) -> None:
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    visible = (
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "2026-04-28    Morning Van    Card    -8.00    392.00\nClosing balance: 392.00"
    )
    content = raster_pdf(visible)
    reads = 0

    async def recognize(original: bytes, page: int, _deadline: float) -> str:
        nonlocal reads
        assert original == content and page == 1
        reads += 1
        return "" if reads == 1 else visible

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{**_MODEL_ROWS[0], "balance_after": "392.00"}])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    (page,) = initial["pdf"]["pages"]
    (group,) = initial["statements"]
    assert page["failure"] == "INVALID_SUGGESTION" and page["observations"] == []
    assert group["currency"] is None and reads == 1
    manual = await db_client.patch(f"{path}/review", json={
        "expected_review_version": initial["review_version"],
        "reason": "Set opening and confirm coverage after looking at original",
        "statements": [{
            "id": group["id"], "source_id": source["id"], "opening_balance": reviewed_opening,
            "coverage_start": "2026-02-02",
        }],
    })
    assert manual.status_code == 200, manual.text
    generation = manual.json()["review_version"]
    retry = await db_client.post(
        f"{path}/pdf/pages/1/retry", json={"expected_review_version": generation}
    )
    assert retry.status_code == 200, retry.text
    retry_body = retry.json()
    (page,) = retry_body["pdf"]["pages"]
    (recovered,) = retry_body["statements"]
    assert reads == 2 and page["status"] == "SUGGESTED"
    assert recovered["source_id"] == source["id"] and recovered["currency"] == "EUR"
    assert recovered["account_identifier"] == source["iban"]
    assert recovered["coverage_start"] == "2026-02-02" and recovered["coverage_end"] == "2026-04-30"
    assert recovered["opening_balance"] == reviewed_opening
    assert recovered["closing_balance"] == "392.00"
    assert page["attempt"]["review_version"] == generation
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": retry_body["review_version"],
        "reason": "Verify the recovered row against the original",
        "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200, adopted.text
    assert adopted.json()["status"] == ("READY" if reviewed_opening else "NEEDS_REVIEW")
    assert adopted.json()["statements"][0]["extraction_complete"]
    assert (await db_client.get(f"{path}/original")).content == content

    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempts = list(await session.scalars(
            select(BankPdfPageAttempt).order_by(BankPdfPageAttempt.started_at)
        ))
        assert [(item.trigger, item.outcome) for item in attempts] == [
            ("AUTOMATIC", "INVALID_SUGGESTION"), ("RETRY", "SUGGESTED"),
        ]
        revisions = list(await session.scalars(
            select(BankImportRevision)
            .where(BankImportRevision.version.in_([generation, retry_body["review_version"]]))
            .order_by(BankImportRevision.version)
        ))
        before, after = (bank_import._stored_pdf(revision) for revision in revisions)
        assert before is not None and not before.pages[0].observations
        assert after is not None and any(
            item.source_label == "Scanned currency" and item.raw_value == "EUR"
            and item.source_location.row == 3 for item in after.pages[0].observations
        )


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize(("currency", "reviewed_opening"), [
    ("EUR", "400.00"), ("EUR", None), ("USD", "400.00"),
])
async def test_retry_recovers_missing_context_even_when_real_ocr_already_proves_a_row(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    currency: str,
    reviewed_opening: str | None,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: {currency}\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "2026-04-28    Morning Van    Card    -8.00    392.00\nClosing balance: 392.00"
    )
    reads = 0

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        assert original == content and page == 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        reads += 1
        if reads > 1:
            return visible
        # Simulate a first pass that reads only the table. In one case local
        # OCR also proved currency already and needs to recover the balances.
        keep = ("2026-04-28", "Currency:") if currency == "USD" else ("2026-04-28",)
        return "\n".join(line for line in visible.text.splitlines() if line.startswith(keep))

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{**_MODEL_ROWS[0], "balance_after": "392.00"}])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    (page,) = initial["pdf"]["pages"]
    (group,) = initial["statements"]
    assert page["status"] == "SUGGESTED" and reads == 1
    assert group["currency"] == ("USD" if currency == "USD" else None)
    assert group["opening_balance"] is None
    original_row = next(
        item for item in page["observations"] if item["source_label"] == "Scanned transaction row"
    )
    manual = await db_client.patch(f"{path}/review", json={
        "expected_review_version": initial["review_version"],
        "reason": "Set or explicitly clear the reviewed opening value",
        "statements": [{"id": group["id"], "opening_balance": reviewed_opening}],
    })
    assert manual.status_code == 200, manual.text
    generation = manual.json()["review_version"]
    retried = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": generation,
    })
    assert retried.status_code == 200, retried.text
    preview = retried.json()
    (page,) = preview["pdf"]["pages"]
    (group,) = preview["statements"]
    assert reads == 2 and page["status"] == "SUGGESTED"
    assert {(item["source_label"], item["raw_value"]) for item in page["observations"]} >= {
        ("Scanned Opening balance", "400.00"), ("Scanned currency", currency),
    }
    assert [
        item for item in page["observations"] if item["source_label"] == "Scanned transaction row"
    ] == [original_row]
    assert sum(item["source_label"] == "Scanned currency" for item in page["observations"]) == 1
    assert group["currency"] == currency and group["opening_balance"] == reviewed_opening
    assert group["closing_balance"] == "392.00" and group["coverage_start"] == "2026-02-01"
    assert page["attempt"]["review_version"] == generation
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "Compare the recovered context and transaction to the original",
        "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200, adopted.text
    ready = currency == "EUR" and reviewed_opening is not None
    assert adopted.json()["status"] == ("READY" if ready else "NEEDS_REVIEW")
    assert adopted.json()["statements"][0]["extraction_complete"]
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize("edit_during_ocr", [False, True])
async def test_local_summary_retry_blocks_older_adoption_and_allows_manual_edits(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    edit_during_ocr: bool,
) -> None:
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        "Annual balance summary for 2026\nCurrency: EUR\n"
        f"IBAN: {source['iban']}\nStatement period: 2026-01-01 to 2026-12-31\n"
        "Opening balance: 400.00\n"
        "2026-12-31    Payments received    +90.00    490.00\n"
        "2026-12-31    Payments sent        -20.00    470.00\n"
        "Total credits: 90.00\nTotal debits: 20.00\nClosing balance: 470.00"
    )
    reads = calls = 0
    started, release = asyncio.Event(), asyncio.Event()

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        reads += 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        if reads == 1:
            return "\n".join(line for line in visible.text.splitlines()
                             if not line.startswith("Annual balance summary"))
        started.set()
        await release.wait()
        return visible

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        return _success(rows=[
            {"transaction_date": "2026-12-31", "description": "Payments received",
             "money_in": "90.00", "balance_after": "490.00"},
            {"transaction_date": "2026-12-31", "description": "Payments sent",
             "money_out": "20.00", "balance_after": "470.00"},
        ])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    assert initial["pdf"]["pages"][0]["status"] == "SUGGESTED"
    version = initial["review_version"]
    expected = {"expected_review_version": version}
    retry_path = f"{path}/pdf/pages/1/retry"
    retry = asyncio.create_task(db_client.post(retry_path, json=expected))
    accept = {**expected, "reason": "Reviewed the original", "accept_pdf_pages": [1]}
    try:
        async with asyncio.timeout(15):
            await started.wait()
            running = await _get_preview(db_client, path)
            (page,) = running["pdf"]["pages"]
            assert running["review_version"] == version and page["status"] == "PENDING"
            assert page["suggestions"] == [] and page["attempt"]["finished_at"] is None
            duplicate = await db_client.post(retry_path, json=expected)
            assert duplicate.status_code == 200 and duplicate.json() == running
            rejected = await db_client.patch(f"{path}/review", json=accept)
            assert rejected.status_code == 400, rejected.text
            if edit_during_ocr:
                edited = await db_client.patch(f"{path}/review", json={
                    **expected, "reason": "Explicitly clear the opening value",
                    "statements": [{"id": initial["statements"][0]["id"], "opening_balance": None}],
                })
                assert edited.status_code == 200, edited.text
    finally:
        release.set()
        result = await retry
    assert reads == 2 and calls == 1
    assert (await db_client.get(f"{path}/original")).content == content
    current = await _get_preview(db_client, path)
    (group,) = current["statements"]
    assert current["review_version"] == version + 1 and not group["candidates"]
    if edit_during_ocr:
        assert result.status_code == 409, result.text
        assert current == edited.json() and group["opening_balance"] is None
        assert current["pdf"]["pages"][0]["status"] == "PENDING"
    else:
        assert result.status_code == 200, result.text
        assert result.json() == current and current["pdf"]["summary_only"]
        assert current["pdf"]["pages"][0]["attempt"]["finished_at"]
        assert (await db_client.patch(f"{path}/review", json=accept)).status_code == 409
        accept["expected_review_version"] = current["review_version"]
        assert (await db_client.patch(f"{path}/review", json=accept)).status_code == 400
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        (attempt,) = list(await session.scalars(
            select(BankPdfPageAttempt).where(BankPdfPageAttempt.review_version == version)
        ))
        assert attempt.outcome == ("STALE" if edit_during_ocr else "SUMMARY_ONLY")
        assert attempt.finished_at is not None


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_retry_reclassifies_scanned_statement_totals_before_adoption(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "2026-02-02    Oak Library          +90.00    490.00\n"
        "2026-02-03    North Depot          -90.00    400.00\n"
        "Statement totals\n"
        "2026-04-30    Payments received    +90.00    490.00\n"
        "2026-04-30    Payments sent        -90.00    400.00\n"
        "Closing balance: 400.00"
    )
    reads = calls = 0
    details = [
        {"transaction_date": "2026-02-02", "description": "Oak Library",
         "money_in": "90.00", "balance_after": "490.00"},
        {"transaction_date": "2026-02-03", "description": "North Depot",
         "money_out": "90.00", "balance_after": "400.00"},
    ]
    totals = [{**row, "transaction_date": "2026-04-30", "description": name}
              for row, name in zip(details, ("Payments received", "Payments sent"), strict=True)]

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        reads += 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        return visible if reads > 1 else "\n".join(
            line for line in visible.text.splitlines() if not line.startswith("Statement totals")
        )

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        return _success(rows=details + totals if calls <= 2 else details)

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    assert initial["statements"][0]["currency"] == "EUR"
    assert len(initial["pdf"]["pages"][0]["suggestions"]) == 4
    first = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": initial["review_version"],
    })
    assert first.status_code == 200, first.text
    (page,) = first.json()["pdf"]["pages"]
    assert page["failure"] == "INVALID_SUGGESTION" and not page["suggestions"]
    aggregates = [item for item in page["observations"]
                  if item["source_label"] == "Reported aggregate row"]
    detail = [item for item in page["observations"]
              if item["source_label"] == "Scanned transaction row"]
    assert len(aggregates) == len(detail) == 2
    assert all("Payments" in item["raw_value"] for item in aggregates)
    assert all("Payments" not in item["raw_value"] for item in detail)
    rejected = await db_client.patch(f"{path}/review", json={
        "expected_review_version": first.json()["review_version"],
        "reason": "The provider included the page totals", "accept_pdf_pages": [1],
    })
    assert rejected.status_code == 400, rejected.text
    second = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": first.json()["review_version"],
    })
    assert second.status_code == 200 and reads == calls == 3, second.text
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": second.json()["review_version"],
        "reason": "Verified both real transactions in order", "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200 and adopted.json()["status"] == "READY", adopted.text
    (statement,) = adopted.json()["statements"]
    assert [row["description"] for row in statement["candidates"]] == ["Oak Library", "North Depot"]
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("unplaced_name", ["North Depot", "North Dep0t"])
@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_complete_ocr_retry_places_a_retained_detail_before_the_footer(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    unplaced_name: str,
) -> None:
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "Summary of transactions\nTransaction details\n"
        "Date          Counterparty         Type        Money in      Money out    Balance\n"
        "2026-02-02    Birch Books          Transfer       90.00                    490.00\n"
        "2026-02-03    North Depot          Card                          90.00     400.00\n"
        "Statement totals\n"
        "Date          Counterparty         Type        Money in      Money out    Balance\n"
        "2026-04-30    Payments received    Credit         90.00                    490.00\n"
        "2026-04-30    Payments sent        Debit                         90.00     400.00\n"
        "Closing balance: 400.00"
    )
    details = [
        {"transaction_date": "2026-02-02", "description": "Birch Books",
         "money_in": "90.00", "balance_after": "490.00"},
        {"transaction_date": "2026-02-03", "description": "North Depot",
         "money_out": "90.00", "balance_after": "400.00"},
    ]
    reads = 0

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        assert original == content and page == 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        reads += 1
        if reads <= 2:
            omitted = "North Depot" if reads == 1 else "Statement totals"
            assert omitted in visible.text
            return "\n".join(
                line.replace("North Depot", unplaced_name)
                for line in visible.text.splitlines() if omitted not in line
            )
        return visible

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=details[:1] if reads == 1 else details)

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    (initial_page,) = initial["pdf"]["pages"]
    assert [row["description"] for row in initial_page["suggestions"]] == [
        "Birch Books",
    ], initial_page
    partial = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": initial["review_version"],
    })
    assert partial.status_code == 200, partial.text
    weaker = partial.json()
    (page,) = weaker["pdf"]["pages"]
    assert page["failure"] == "INVALID_SUGGESTION" and not page["suggestions"]
    totals = [item for item in page["observations"]
              if item["source_label"] == "Reported aggregate row"]
    assert len(totals) == 2 and all("Payments" in item["raw_value"] for item in totals)
    (unplaced,) = [item for item in page["observations"]
                   if item["source_label"] == "Unresolved transaction-shaped line"]
    assert unplaced_name in unplaced["raw_value"] and unplaced["source_location"]["row"]
    rejected = await db_client.patch(f"{path}/review", json={
        "expected_review_version": weaker["review_version"],
        "reason": "The new detail still has no verified position",
        "accept_pdf_pages": [1],
    })
    assert rejected.status_code == 400, rejected.text
    retried = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": weaker["review_version"],
    })
    assert retried.status_code == 200 and reads == 3, retried.text
    recovered = retried.json()
    (page,) = recovered["pdf"]["pages"]
    assert page["status"] == "SUGGESTED"
    financial = [item for item in page["observations"] if item["source_label"] in {
        "Scanned transaction row", "Totals section", "Reported aggregate row",
    }]
    assert [
        item["source_label"] for item in financial
    ] == ["Totals section", "Scanned transaction row", "Scanned transaction row",
          "Totals section", "Reported aggregate row", "Reported aggregate row"]
    positions = [item["source_location"]["row"] for item in financial]
    assert positions == sorted(set(positions))
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": recovered["review_version"],
        "reason": "Verified both real transactions before the printed footer",
        "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200, adopted.text
    assert adopted.json()["status"] == "READY" and adopted.json()["completeness"] == "COMPLETE"
    (statement,) = adopted.json()["statements"]
    assert [(row["description"], row["amount"]) for row in statement["candidates"]] == [
        ("Birch Books", "90.00"), ("North Depot", "-90.00"),
    ]
    assert (await db_client.get(f"{path}/original")).content == content
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        revision = await session.scalar(select(BankImportRevision).where(
            BankImportRevision.import_id == UUID(weaker["id"]),
            BankImportRevision.version == weaker["review_version"],
        ))
        assert revision is not None
        pdf = bank_import._stored_pdf(revision)
        assert pdf is not None
        assert unplaced in [item.model_dump(mode="json") for item in pdf.pages[0].observations]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize("earlier_heading", [None, "Value date"])
async def test_pdf_retry_reconciles_date_heading_without_downgrading_or_guessing(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    earlier_heading: str | None,
) -> None:
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    content = raster_pdf(
        "Bank statement\nCurrency: EUR\nStatement period: 2026-01-01 to 2026-01-31\n"
        "Opening balance: 100.00\n"
        "Booking date   Counterparty      Type       Money in   Money out   Balance\n"
        "2026-01-03     Paper Trees       Transfer    +20.00                 120.00\n"
        "Closing balance: 120.00\nNumber of transactions: 1"
    )
    reads = 0

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        reads += 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        assert "Booking date" in visible.text and "2026-01-03" in visible.text
        if reads == 1 and earlier_heading:
            return visible.text.replace("Booking date", earlier_heading)
        if reads in {1, 4}:
            return "\n".join(
                line for line in visible.text.splitlines() if "Booking date" not in line
            )
        return visible

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        field = "transaction_date" if reads == 2 else "booking_date"
        return _success(rows=[{
            field: "2026-01-03", "money_in": "20.00", "balance_after": "120.00",
        }])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    await _enable_pdf(db_client)
    current = initial
    for status in ("FAILED", "FAILED" if earlier_heading else "SUGGESTED"):
        response = await db_client.post(f"{path}/pdf/pages/1/retry", json={
            "expected_review_version": current["review_version"],
        })
        assert response.status_code == 200, response.text
        current = response.json()
        (page,) = current["pdf"]["pages"]
        assert page["status"] == status, page
    if earlier_heading:
        assert page["failure"] == "INVALID_SUGGESTION"
        assert any(item["source_label"] == "Conflicting scanned transaction columns"
                   for item in page["observations"])
    else:
        weaker = await db_client.post(f"{path}/pdf/pages/1/retry", json={
            "expected_review_version": current["review_version"],
        })
        assert weaker.status_code == 200, weaker.text
        current = weaker.json()
        (page,) = current["pdf"]["pages"]
        (suggestion,) = page["suggestions"]
        assert suggestion["booking_date"] == "2026-01-03" and suggestion["transaction_date"] is None
        assert any(item["source_label"] == "Scanned transaction columns"
                   and "Booking date" in item["raw_value"] for item in page["observations"])
        stale = await db_client.patch(f"{path}/review", json={
            "expected_review_version": initial["review_version"],
            "reason": "Old generation cannot adopt", "accept_pdf_pages": [1],
        })
        assert stale.status_code == 409, stale.text
        adopted = await db_client.patch(f"{path}/review", json={
            "expected_review_version": current["review_version"],
            "reason": "Compared the original booking date", "accept_pdf_pages": [1],
        })
        assert adopted.status_code == 200 and adopted.json()["status"] == "READY", adopted.text
        assert adopted.json()["statements"][0]["candidates"] == [suggestion]
    assert (await db_client.get(f"{path}/original")).content == content
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        revision = await session.scalar(select(BankImportRevision).where(
            BankImportRevision.import_id == UUID(initial["id"]),
            BankImportRevision.version == initial["review_version"],
        ))
        assert revision is not None
        frozen = bank_import._stored_pdf(revision)
        assert frozen is not None and frozen.model_dump(mode="json") == initial["pdf"]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize("possibly_distinct", [False, True])
async def test_pdf_retry_recovers_unique_malformed_date_and_preserves_distinct_evidence(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    possibly_distinct: bool,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    rows = "2026-01-03  Paper Trees     Transfer     +20.00                 120.00\n"
    if possibly_distinct:
        rows = "2026-01-04  Paper Trees     Transfer     +20.00                 140.00\n" + rows
    content = raster_pdf(
        "Bank statement\nCurrency: EUR\nStatement period: 2026-01-01 to 2026-01-31\n"
        "Opening balance: 100.00\n"
        "Date        Counterparty    Type         Money in   Money out   Balance\n"
        + rows + f"Closing balance: {140 if possibly_distinct else 120}.00\n"
        f"Number of transactions: {2 if possibly_distinct else 1}"
    )
    reads = 0

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        reads += 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        assert "2026-01-03" in visible.text
        if reads == 1:
            misread = "2026-01-04" if possibly_distinct else "2026-01-03"
            return visible.text.replace(misread, "2026-01-0B")
        return "\n".join(line for line in visible.text.splitlines() if "2026-01-04" not in line)

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{
            "transaction_date": "2026-01-03", "money_in": "20.00", "balance_after": "120.00",
        }])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    (initial_page,) = initial["pdf"]["pages"]
    assert any("2026-01-0B" in item["raw_value"] for item in initial_page["observations"])
    await _enable_pdf(db_client)
    response = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": initial["review_version"],
    })
    assert response.status_code == 200, response.text
    current = response.json()
    (page,) = current["pdf"]["pages"]
    still_unresolved = any("2026-01-0B" in item["raw_value"] for item in page["observations"])
    assert still_unresolved is possibly_distinct
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": current["review_version"],
        "reason": "Confirmed the printed dates and balances", "accept_pdf_pages": [1],
    })
    if possibly_distinct:
        assert page["failure"] == "INVALID_SUGGESTION" and not page["suggestions"]
        assert current["completeness"] == "INCOMPLETE" and adopted.status_code == 400
    else:
        assert page["status"] == "SUGGESTED"
        assert adopted.status_code == 200 and adopted.json()["status"] == "READY", adopted.text
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize("page_field", [
    "Page 1 of 2",
    "Statement number: SYN-049        Page 1 of 2",
    "Statement number: SYN-049        Page 1 of 2        Generated on: 2026-03-01",
    "Business bank statement                Page 1 of 2             BIC: TESTNL2A",
])
async def test_real_ocr_retry_recovers_a_missing_printed_page_total(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    page_field: str,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(
        db_client, {"label": "Synthetic account", "iban": "NL42TEST1234567890"},
    )
    await _enable_pdf(db_client)
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "2026-02-02    Birch Books          +90.00    490.00\n"
        "2026-02-03    North Depot          -90.00    400.00\n"
        f"Closing balance: 400.00\n{page_field}"
    )
    details = [
        {"transaction_date": "2026-02-02", "description": "Birch Books",
         "money_in": "90.00", "balance_after": "490.00"},
        {"transaction_date": "2026-02-03", "description": "North Depot",
         "money_out": "90.00", "balance_after": "400.00"},
    ]
    reads: list[str] = []

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        assert original == content and page == 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        assert "Page 1 of 2" in visible.text
        reads.append(visible.text)
        return visible if len(reads) == 2 else visible.text.replace("Page 1 of 2", "Page 1")

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=details)

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    current = await _get_preview(db_client, path)
    (page,) = current["pdf"]["pages"]
    assert page["status"] == "SUGGESTED", (page["failure"], reads)
    assert [item["raw_value"] for item in page["observations"] if item["source_label"] == "Page"
            ] == ["Page 1"]
    assert all(item["code"] != "BANK_PDF_PAGE_COUNT"
               for item in current["statements"][0]["diagnostics"])
    for _ in range(2):
        retry = await db_client.post(f"{path}/pdf/pages/1/retry", json={
            "expected_review_version": current["review_version"],
        })
        assert retry.status_code == 200, retry.text
        current = retry.json()
        (page,) = current["pdf"]["pages"]
        (group,) = current["statements"]
        anchor = next(item for item in page["observations"] if item["raw_value"] == "Page 1 of 2")
        printed = reads[1].splitlines()[anchor["source_location"]["row"] - 1]
        assert "Page 1 of 2" in printed
        expected = {}
        if page_field.startswith("Statement number:"):
            expected["Statement number"] = "SYN-049"
        if "Generated on:" in page_field:
            expected["Generated on"] = "2026-03-01"
        if page_field.startswith("Business bank statement"):
            expected.update({"Statement title": "Business bank statement", "BIC": "TESTNL2A"})
        for label, raw in expected.items():
            assert raw in printed
            assert any(
                item["raw_value"] == raw and item["source_label"] == label
                and item["source_location"] == anchor["source_location"]
                for item in page["observations"]
            )
        (diagnostic,) = [item for item in group["diagnostics"]
                         if item["code"] == "BANK_PDF_PAGE_COUNT"]
        assert diagnostic["location"] == anchor["source_location"]
    accepted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": current["review_version"],
        "reason": "Verified the rows and the printed two-page declaration",
        "accept_pdf_pages": [1],
    })
    assert accepted.status_code == 200 and len(reads) == 3, accepted.text
    assert accepted.json()["status"] == "NEEDS_REVIEW"
    assert accepted.json()["completeness"] == "INCOMPLETE"
    (statement,) = accepted.json()["statements"]
    assert not statement["extraction_complete"]
    assert [item["code"] for item in statement["diagnostics"]] == ["BANK_PDF_PAGE_COUNT"]
    assert [row["amount"] for row in statement["candidates"]] == ["90.00", "-90.00"]
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize(("malformed", "legacy"), [
    ("E UR", False), ("E?R", False), ("EUK", False), ("EUK", True),
])
async def test_retry_replaces_only_malformed_ocr_currency_in_current_snapshot(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    malformed: str,
    legacy: bool,
) -> None:
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\n"
        "Statement period: 2026-02-01 to 2026-04-30\nOpening balance: 400.00\n"
        "2026-04-28    Morning Van    Card    -8.00    392.00\nClosing balance: 392.00"
    )
    reads = 0

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal reads
        reads += 1
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        if reads == 1:
            return visible.text.replace("Currency: EUR", f"Currency: {malformed}")
        return visible

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{**_MODEL_ROWS[0], "balance_after": "392.00"}])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    with monkeypatch.context() as previous:
        if legacy:
            validate = bank_pdf.reported_currency
            previous.setattr(
                bank_pdf, "reported_currency", lambda raw: "EUK" if raw == "EUK" else validate(raw)
            )
        path = await _upload_pdf(db_client, content, source["id"])
        before = await _get_preview(db_client, path)
    assert before["pdf"]["pages"][0]["status"] == "SUGGESTED"
    assert before["statements"][0]["currency"] == ("EUK" if legacy else None)
    recovered = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": before["review_version"],
    })
    assert recovered.status_code == 200 and reads == 2, recovered.text
    after = recovered.json()
    assert after["statements"][0]["currency"] == "EUR"
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": after["review_version"],
        "reason": "Verified the printed currency and detail", "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200 and adopted.json()["status"] == "READY", adopted.text
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        revisions = list(await session.scalars(
            select(BankImportRevision).where(
                BankImportRevision.version.in_([before["review_version"], after["review_version"]])
            ).order_by(BankImportRevision.version)
        ))
        for revision, expected in zip(revisions, (malformed, "EUR"), strict=True):
            pdf = bank_import._stored_pdf(revision)
            assert pdf is not None
            assert [item.raw_value for item in pdf.pages[0].observations
                    if item.source_label == "Scanned currency"] == [expected]


@pytest.mark.parametrize(("printed_opening", "malformed_opening", "manual"), [
    ("400.00", "4OO.00", False),
    ("1,000.00", "1,OOO.00", False),
    ("400.00", "4OO.00", True),
])
async def test_unreadable_ocr_balances_and_period_can_be_recovered(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    printed_opening: str,
    malformed_opening: str,
    manual: bool,
) -> None:
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    opening = printed_opening.replace(",", "")
    closing = str(Decimal(opening) - Decimal("8.00"))
    period = "2026-02-01 to 2026-04-30"
    visible = (
        f"Bank statement\nIBAN: {source['iban']}\nCurrency: EUR\nStatement period: {period}\n"
        f"Opening balance: {printed_opening}\n"
        f"2026-04-28    Morning Van    Card    -8.00    {closing}\nClosing balance: {closing}"
    )
    broken = visible.replace(printed_opening, malformed_opening)
    if not manual:
        broken = broken.replace(period, "2026-02-O1 to 2026-04-30").replace(
            f"Closing balance: {closing}", "Closing balance: OOO.00"
        )
    content = raster_pdf(visible)
    transcripts = iter((broken, visible))

    async def recognize(original: bytes, page: int, deadline: float) -> str:
        assert original == content and page == 1
        return next(transcripts)

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{**_MODEL_ROWS[0], "balance_after": closing}])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    before = await _get_preview(db_client, path)
    (group,) = before["statements"]
    assert before["pdf"]["pages"][0]["status"] == "SUGGESTED"
    invalid_codes = {"BANK_PDF_REPORTED_OPENING"}
    if not manual:
        invalid_codes.update({"BANK_PDF_REPORTED_CLOSING", "BANK_PDF_REPORTED_PERIOD"})
    assert invalid_codes <= {item["code"] for item in group["diagnostics"]}
    assert group["opening_balance"] is None
    after = before
    if not manual:
        recovered = await db_client.post(f"{path}/pdf/pages/1/retry", json={
            "expected_review_version": before["review_version"],
        })
        assert recovered.status_code == 200, recovered.text
        after = recovered.json()
        (recovered_group,) = after["statements"]
        assert recovered_group["opening_balance"] == opening
        assert recovered_group["closing_balance"] == closing
        assert recovered_group["coverage_start"] == "2026-02-01"
        assert recovered_group["coverage_end"] == "2026-04-30"
        assert invalid_codes.isdisjoint(item["code"] for item in recovered_group["diagnostics"])
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": after["review_version"],
        "reason": "Verified the printed context and detail",
        "accept_pdf_pages": [1],
        **({"statements": [{"id": group["id"], "opening_balance": opening}]} if manual else {}),
    })
    assert adopted.status_code == 200, adopted.text
    finished = adopted.json()
    (statement,) = finished["statements"]
    assert finished["status"] == "READY" and statement["opening_balance"] == opening
    assert invalid_codes.isdisjoint(item["code"] for item in statement["diagnostics"])
    if manual:
        cleared = await db_client.patch(f"{path}/review", json={
            "expected_review_version": finished["review_version"],
            "reason": "Clear the manually set value",
            "statements": [{"id": group["id"], "opening_balance": None}],
        })
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["status"] == "NEEDS_REVIEW"
        assert invalid_codes <= {
            item["code"] for item in cleared.json()["statements"][0]["diagnostics"]
        }
    assert (await db_client.get(f"{path}/original")).content == content
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        revisions = list(await session.scalars(
            select(BankImportRevision).where(
                BankImportRevision.version.in_([
                    before["review_version"], finished["review_version"],
                ])
            ).order_by(BankImportRevision.version)
        ))
        for revision, expected in zip(
            revisions, (malformed_opening, malformed_opening if manual else printed_opening),
            strict=True,
        ):
            pdf = bank_import._stored_pdf(revision)
            assert pdf is not None
            assert [item.raw_value for item in pdf.pages[0].observations
                    if item.source_label == "Scanned Opening balance"] == [expected]


@pytest.mark.parametrize("mismatch", [None, "printed_date", "date_meaning"])
async def test_scanned_appendix_matches_each_advisory_transaction_against_the_original(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    _recognize_fixture_scans: dict[tuple[bytes, int], str],
    mismatch: str | None,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[
            {"transaction_date": "2026-03-31", "money_in": "90.00", "balance_after": "490.00"},
            {
                ("booking_date" if mismatch == "date_meaning" else "transaction_date"):
                    "2026-06-28" if mismatch == "printed_date" else "2026-06-30",
                "money_out": "20.00", "balance_after": "470.00",
            },
        ])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    appendix = (
        "Bank statement\n"
        "Date        Counterparty       Type        Money in    Money out   Balance\n"
        "2026-03-31  Canal Studio       Transfer    90.00                    490.00\n"
        "2026-06-30  North Depot        Card                    20.00        470.00"
    )
    content = _join(annual_pdf(), raster_pdf(appendix))
    _recognize_fixture_scans[content, 2] = appendix
    path = await _upload_pdf(db_client, content, source["id"])
    preview = await _get_preview(db_client, path)
    cover, detail = preview["pdf"]["pages"]
    assert cover["status"] == "SUMMARY_ONLY"
    assert detail["status"] == ("SUGGESTED" if mismatch is None else "FAILED")
    assert all(
        item["source_location"]["page"] == 2 and item["source_location"]["row"] is not None
        for item in detail["observations"]
    )
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "Compared the appendix against the original",
        "accept_pdf_pages": [2],
    })
    if mismatch is None:
        assert adopted.status_code == 200, adopted.text
        assert adopted.json()["status"] == "READY"
        assert [row["amount"] for row in adopted.json()["statements"][0]["candidates"]] == [
            "90.00", "-20.00",
        ]
    else:
        assert adopted.status_code == 400, adopted.text
        assert (await _get_preview(db_client, path))["statements"][0]["candidates"] == []
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("broader_grants", [False, True])
async def test_pdf_attempt_audit_protects_original_identity_and_allows_one_acknowledgement(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    broader_grants: bool,
) -> None:
    company, actor = await _authenticate(db_client)
    source = await _register_source(db_client)
    path = await _upload_pdf(db_client, sample_pdf(), source["id"])
    version = (await _get_preview(db_client, path))["review_version"]
    attempt_id = uuid4()
    different_id = uuid4()
    async with runtime_session_maker() as session:
        role = await session.scalar(text("SELECT quote_ident(current_user)"))
        assert role is not None
    if broader_grants:
        async with admin_session_maker.begin() as admin:
            # Exercise the table trigger independently of the runtime ACL.
            await admin.execute(text(f"GRANT UPDATE, DELETE ON bank_pdf_page_attempt TO {role}"))
    async with runtime_session_maker.begin() as session:
        await set_rls_company(session, company)
        await session.execute(
            text("""
                INSERT INTO bank_pdf_page_attempt
                    (id, company_id, import_id, review_version, page_number, trigger, actor_id,
                     started_at)
                VALUES (:id, :company, :import_id, :version, 1, 'RETRY', :actor, now())
            """),
            {
                "id": attempt_id, "company": company, "import_id": UUID(path.rsplit("/", 1)[-1]),
                "version": version, "actor": actor,
            },
        )
        acknowledge = "finished_at = now(), outcome = 'SUGGESTED'"
        params = {"id": attempt_id, "different_id": different_id}
        for field in (
            "id = :different_id", "company_id = :different_id", "import_id = :different_id",
            "review_version = review_version + 1", "page_number = page_number + 1",
            "trigger = 'AUTOMATIC'", "actor_id = :different_id",
            "started_at = started_at - interval '1 second'",
        ):
            expected = "identity cannot be changed" if broader_grants else "permission denied"
            with pytest.raises(DBAPIError, match=expected):
                async with session.begin_nested():
                    await session.execute(
                        text(f"UPDATE bank_pdf_page_attempt SET {field}, {acknowledge}"
                             " WHERE id = :id"),
                        params,
                    )
        delete = text("DELETE FROM bank_pdf_page_attempt WHERE id = :id")
        expected = "cannot be deleted" if broader_grants else "permission denied"
        with pytest.raises(DBAPIError, match=expected):
            async with session.begin_nested():
                await session.execute(delete, params)
        await set_rls_company(session, different_id)
        update = text(
            f"UPDATE bank_pdf_page_attempt SET {acknowledge} WHERE id = :id RETURNING id"
        )
        assert await session.get(BankPdfPageAttempt, attempt_id) is None
        assert await session.scalar(update, params) is None
        await set_rls_company(session, company)
        assert await session.scalar(update, params) == attempt_id
        with pytest.raises(DBAPIError, match="can be finalized once"):
            async with session.begin_nested():
                await session.execute(update, params)
        with pytest.raises(DBAPIError, match=expected):
            async with session.begin_nested():
                await session.execute(delete, params)
        saved = await session.get(BankPdfPageAttempt, attempt_id)
        assert saved is not None and saved.outcome == "SUGGESTED" and saved.finished_at is not None
        assert (saved.actor_id, saved.page_number, saved.review_version) == (actor, 1, version)


@pytest.mark.parametrize(
    ("footer", "transaction_count", "closing", "model_output", "status"),
    [
        ("Page 1", 2, "475.50", "full", "TEXT_EXTRACTED"),
        ("Printed for account holder", 2, "475.50", "full", "SUGGESTED"),
        ("Printed for account holder", 2, "475.50", "subset", "FAILED"),
        ("Printed for account holder", 2, "475.50", "empty", "FAILED"),
        ("Printed for account holder", 2, "475.00", "full", "FAILED"),
        ("Printed for account holder", 3, "475.50", "full", "FAILED"),
        ("Printed for account holder", None, "475.50", "full", "FAILED"),
    ],
)
async def test_pdf_page_confirmation_requires_full_transcription_and_printed_coverage(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    footer: str,
    transaction_count: int | None,
    closing: str,
    model_output: str,
    status: str,
) -> None:
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        model_count = {"full": 2, "subset": 1, "empty": 0}[model_output]
        return _success(rows=_SELECTABLE_MODEL_ROWS[:model_count])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    path = await _upload_pdf(
        db_client,
        complete_text_pdf(footer=footer, transaction_count=transaction_count, closing=closing),
        source["id"],
    )
    preview = await _get_preview(db_client, path)
    (page,) = preview["pdf"]["pages"]
    (group,) = preview["statements"]
    assert page["status"] == status
    assert page["suggestions"] == []
    assert len(group["candidates"]) == 2
    if status == "TEXT_EXTRACTED":
        assert preview["status"] == "READY" and calls == 0
        assert any(item["raw_value"] == footer for item in page["observations"])
        return
    assert preview["status"] == "NEEDS_REVIEW" and calls == 1
    accepted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Compared candidates against the original page",
            "accept_pdf_pages": [1],
        },
    )
    if status == "FAILED":
        assert page["failure"] == "INVALID_SUGGESTION"
        assert accepted.status_code == 400, accepted.text
        assert accepted.json()["detail"] == "BANK_PDF_PAGE_NOT_SUGGESTED"
        return
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["status"] == "READY" and result["completeness"] == "COMPLETE"
    assert result["pdf"]["pages"][0]["status"] == "REVIEWED"
    assert result["statements"][0]["candidates"] == group["candidates"]


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_pdf_automatic_fallback_uses_configured_one_page_transport(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
) -> None:
    calls: list[httpx.Request] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request, protocol=protocol)
        calls.append(request)
        return _success(protocol=protocol)

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client, protocol)
    path = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    preview = await _get_preview(db_client, path)
    assert len(calls) == 1
    assert preview["completeness"] == "INCOMPLETE"
    assert preview["pdf"]["completed_pages"] == 1
    text, scan = preview["pdf"]["pages"]
    assert text["status"] == "TEXT_EXTRACTED" and text["attempt"] is None
    assert scan["status"] == "SUGGESTED"
    assert scan["attempt"]["trigger"] == "AUTOMATIC" and scan["attempt"]["finished_at"]
    assert scan["suggestions"][0]["source_location"]["page"] == 2
    assert scan["suggestions"][0]["amount"] == "-8.00"
    assert len(preview["statements"][0]["candidates"]) == 2


@pytest.mark.parametrize("manual_retry", [False, True])
async def test_duplicate_pdf_upload_keeps_one_automatic_worker_and_completes_all_pages(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    manual_retry: bool,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    requests: list[str] = []
    rows = [
        {"transaction_date": "2026-04-27", "description": "Oak Library",
         "money_in": "12.00", "balance_after": "412.00"},
        {"transaction_date": "2026-04-28", "description": "Birch Books",
         "money_out": "8.00", "balance_after": "404.00"},
    ]

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        upload = json.loads(request.content)["input"][0]["content"]
        image = next(part["image_url"] for part in upload if part["type"] == "input_image")
        requests.append(image)
        if len(requests) == 1:
            started.set()
            await release.wait()
        return _success(rows=[rows[0 if image == requests[0] else 1]])

    _mock_transport(monkeypatch, provider)
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        "Currency: EUR\nStatement period: 2026-04-01 to 2026-04-30\n"
        "Opening balance: EUR 400.00\n"
        "2026-04-27   Oak Library   Transfer   +12.00   412.00\nPage 1 of 2",
        "2026-04-28   Birch Books   Card   -8.00   404.00\n"
        "Closing balance: EUR 404.00\nTotal credits: EUR 12.00\nTotal debits: EUR 8.00\n"
        "Number of transactions: 2\nPage 2 of 2",
    )
    first = asyncio.create_task(_upload_pdf(db_client, content, source["id"]))
    try:
        async with asyncio.timeout(10):
            await started.wait()
            duplicate = await _upload(
                db_client, source["id"], filename="same-original.pdf", content=content,
                content_type="application/pdf",
            )
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"], duplicate.text
        item_id = duplicate.json()["item"]["id"]
        path = f"{IMPORTS}/{item_id}"
        running = await _get_preview(db_client, path)
        first_page, second_page = running["pdf"]["pages"]
        assert [page["status"] for page in (first_page, second_page)] == ["PENDING"] * 2
        assert first_page["attempt"]["finished_at"] is None and second_page["attempt"] is None
        assert len(requests) == 1
        if manual_retry:
            retried = await db_client.post(f"{path}/pdf/pages/2/retry", json={
                "expected_review_version": running["review_version"],
            })
            assert retried.status_code == 200, retried.text
            assert retried.json()["pdf"]["pages"][1]["status"] == "SUGGESTED"
    finally:
        release.set()
        original_path = await first

    assert original_path == path
    preview = await _get_preview(db_client, path)
    pages = preview["pdf"]["pages"]
    assert [page["status"] for page in pages] == ["SUGGESTED", "SUGGESTED"]
    assert all(page["attempt"]["finished_at"] and len(page["suggestions"]) == 1 for page in pages)
    assert [page["attempt"]["review_version"] for page in pages] == (
        [running["review_version"] + 1, running["review_version"]] if manual_retry else
        [running["review_version"], running["review_version"] + 1]
    )
    assert len(requests) == (3 if manual_retry else 2)
    assert len(set(requests)) == 2
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"],
        "reason": "Compared both page suggestions with the scanned originals",
        "accept_pdf_pages": [1, 2],
    })
    assert adopted.status_code == 200 and adopted.json()["status"] == "READY", adopted.text
    (statement,) = adopted.json()["statements"]
    assert [row["amount"] for row in statement["candidates"]] == ["12.00", "-8.00"]
    assert (await db_client.get(f"{path}/original")).content == content
    assert (await db_client.get(ENTRIES)).json()["entries"] == []

    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempts = list(await session.scalars(
            select(BankPdfPageAttempt)
            .where(BankPdfPageAttempt.import_id == UUID(item_id))
            .order_by(BankPdfPageAttempt.started_at)
        ))
        assert all(attempt.finished_at is not None for attempt in attempts)
        audit = [(attempt.page_number, attempt.trigger, attempt.outcome) for attempt in attempts]
        assert audit == (
            [(1, "AUTOMATIC", "STALE"), (2, "RETRY", "SUGGESTED"), (1, "AUTOMATIC", "SUGGESTED")]
            if manual_retry else [(1, "AUTOMATIC", "SUGGESTED"), (2, "AUTOMATIC", "SUGGESTED")]
        )


@pytest.mark.parametrize("with_text_rows", [False, True])
async def test_hybrid_page_uses_fallback_and_stays_incomplete_until_reviewed(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    with_text_rows: bool,
) -> None:
    calls: list[httpx.Request] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        calls.append(request)
        balance = "467.50" if with_text_rows else "392.00"
        return _success(rows=[{**_MODEL_ROWS[0], "balance_after": balance}])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    path = await _upload_pdf(db_client, hybrid_pdf(with_text_rows=with_text_rows), source["id"])
    preview = await _get_preview(db_client, path)
    assert len(calls) == 1
    assert preview["completeness"] == "INCOMPLETE"
    assert preview["pdf"]["summary_only"] is False
    assert preview["pdf"]["completed_pages"] == 0
    (page,) = preview["pdf"]["pages"]
    assert page["status"] == "SUGGESTED" and page["attempt"]["trigger"] == "AUTOMATIC"
    assert page["suggestions"][0]["source_location"]["page"] == 1


@pytest.mark.parametrize("model_output", ["raster", "full", "without-balance"])
async def test_hybrid_adoption_adds_only_raster_row_and_keeps_existing_edits(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    model_output: str,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        rows = _SELECTABLE_MODEL_ROWS if model_output != "raster" else []
        if model_output == "without-balance":
            rows = [{**row, "balance_after": None} for row in rows]
            rows[0]["description"] = "Birch Books"
        return _success(rows=[*rows, *_MODEL_ROWS])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    content = hybrid_pdf(with_text_rows=True, in_bottom_margin=model_output != "raster")
    path = await _upload_pdf(db_client, content, source["id"])
    original = await _get_preview(db_client, path)
    assert original["pdf"]["pages"][0]["failure"] == "FALLBACK_DISABLED"
    assert original["completeness"] == "INCOMPLETE"
    (group,) = original["statements"]
    birch, evening = group["candidates"]
    edited = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": original["review_version"],
            "reason": "Verified description from original",
            "statements": [
                {
                    "id": group["id"],
                    "candidates": [{"id": birch["id"], "description": "Reviewed Birch Books"}],
                }
            ],
        },
    )
    assert edited.status_code == 200, edited.text
    await _enable_pdf(db_client)
    retry = await db_client.post(
        f"{path}/pdf/pages/1/retry",
        json={"expected_review_version": edited.json()["review_version"]},
    )
    assert retry.status_code == 200, retry.text
    advisory = retry.json()
    (page,) = advisory["pdf"]["pages"]
    assert page["status"] == "SUGGESTED"
    assert [row["description"] for row in page["suggestions"]] == ["Morning Van"]
    accepted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": advisory["review_version"],
            "reason": "Verified the additional imaged row",
            "accept_pdf_pages": [1],
        },
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["status"] == "READY"
    candidates = result["statements"][0]["candidates"]
    assert candidates[:2] == [{**birch, "description": "Reviewed Birch Books"}, evening]
    assert [row["amount"] for row in candidates] == ["89.75", "-14.25", "-8.00"]
    assert [row["source_location"]["row"] is not None for row in candidates] == [True, True, False]
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


@pytest.mark.parametrize("debit", [Decimal("90.00"), Decimal("70.00")])
async def test_hybrid_adoption_persists_original_order_through_same_date_and_balance(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    debit: Decimal,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    middle, closing = Decimal("490.00") - debit, Decimal("510.00") - debit
    image_line = f"2026-02-02    Pine Workshop    Card    -{debit}    {middle}"
    image = _raster_markup(image_line, (680, 35), "width:100%;height:24px")
    content = _pdf_page(
        f"<p>IBAN: {source['iban']}</p><p>Currency: EUR</p>"
        "<p>Statement period: 2026-02-01 to 2026-02-28</p><p>Opening balance: 400.00</p>"
        + _table(
            "<tr><td>2026-02-02</td><td>Amber Glass</td><td>Transfer</td>"
            "<td>90.00</td><td></td><td>490.00</td></tr>"
            f'<tr><td colspan="6">{image}</td></tr>'
            "<tr><td>2026-02-02</td><td>Cedar Tools</td><td>Transfer</td>"
            f"<td>20.00</td><td></td><td>{closing}</td></tr>"
        ) + f"<p>Closing balance: {closing}</p>"
    )

    async def recognize(original: bytes, page: int, _deadline: float) -> str:
        assert original == content and page == 1
        return "\n".join([
            "2026-02-02    Amber Glass      Transfer    +90.00    490.00",
            image_line,
            f"2026-02-02    Cedar Tools      Transfer    +20.00    {closing}",
        ])

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success(rows=[{
            "transaction_date": "2026-02-02", "description": "Pine Workshop",
            "money_out": str(debit), "balance_after": str(middle),
        }])

    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    (group,) = initial["statements"]
    amber, cedar = group["candidates"]
    edit = {"description": "Reviewed Amber Glass"}
    if debit == Decimal("70.00"):
        edit["balance_after"] = "492.00"
    revised = await db_client.patch(f"{path}/review", json={
        "expected_review_version": initial["review_version"],
        "reason": "Retain the reviewed selectable row",
        "statements": [{"id": group["id"], "candidates": [{"id": amber["id"], **edit}]}],
    })
    assert revised.status_code == 200, revised.text
    await _enable_pdf(db_client)
    retry = await db_client.post(f"{path}/pdf/pages/1/retry", json={
        "expected_review_version": revised.json()["review_version"],
    })
    assert retry.status_code == 200, retry.text
    (page,) = retry.json()["pdf"]["pages"]
    assert page["status"] == "SUGGESTED", page
    (pine,) = page["suggestions"]
    adopted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": retry.json()["review_version"],
        "reason": "Verified the three original positions", "accept_pdf_pages": [1],
    })
    assert adopted.status_code == 200, adopted.text
    result = adopted.json()
    expected = [{**amber, **edit}, pine, cedar]
    assert result["status"] == "READY" and result["completeness"] == "COMPLETE"
    assert result["statements"][0]["candidates"] == expected
    assert (await _get_preview(db_client, path))["statements"][0]["candidates"] == expected
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize(
    ("expired_during_scan", "failed_last_page"), [(False, False), (False, True), (True, False)],
)
@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_automatic_pdf_fallback_scans_budget_skipped_page_before_dispatch(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    expired_during_scan: bool,
    failed_last_page: bool,
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(
        "Bank statement\nCurrency: EUR\nStatement period: 2026-01-01 to 2026-01-31\n"
        "Opening balance: 100.00\n2026-01-03    Paper Trees    +20.00    120.00\nPage 1 of 2",
        "2026-01-04    North Depot    -5.00     115.00\n"
        "Closing balance: 115.00\nTotal credits: 20.00\nTotal debits: 5.00\n"
        "Number of transactions: 2\nPage 2 of 2",
    )
    clock = bank_pdf.monotonic
    clock_calls = 0
    empty_at_upload_deadline = False
    events: list[tuple[str, int]] = []

    def expire_upload_budget_between_pages() -> float:
        nonlocal clock_calls, empty_at_upload_deadline
        clock_calls += 1
        expired = empty_at_upload_deadline or (clock_calls == 3 and not expired_during_scan)
        empty_at_upload_deadline = False
        return clock() + 46 if expired else clock()

    async def recognize(original: bytes, page: int, deadline: float) -> str | bank_pdf_ocr.OcrPage:
        nonlocal empty_at_upload_deadline
        assert original == content and deadline > clock()
        if expired_during_scan and page == 2 and ("provider", 1) not in events:
            empty_at_upload_deadline = True
            return ""
        visible = await _REAL_OCR(original, page, deadline)
        assert visible is not None
        assert ("Paper Trees" if page == 1 else "North Depot") in visible.text
        events.append(("local", page))
        return visible

    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        page = 1 + sum(event == "provider" for event, _ in events)
        assert events[-1] == ("local", page), events
        events.append(("provider", page))
        if page == 1:
            return _success(rows=[{
                "transaction_date": "2026-01-03", "money_in": "20.00", "balance_after": "120.00",
            }])
        return _success(rows=[{
            "transaction_date": "2026-01-04", "money_out": "5.00",
            "balance_after": "113.00" if failed_last_page else "115.00",
        }])

    monkeypatch.setattr(bank_pdf, "monotonic", expire_upload_budget_between_pages)
    monkeypatch.setattr(bank_pdf_ocr, "recognize_page", recognize)
    _mock_transport(monkeypatch, provider)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    first, last = initial["pdf"]["pages"]
    assert events == [("local", 1), ("provider", 1), ("local", 2), ("provider", 2)]
    assert first["status"] == "SUGGESTED"
    assert last["status"] == ("FAILED" if failed_last_page else "SUGGESTED")
    assert first["attempt"]["trigger"] == last["attempt"]["trigger"] == "AUTOMATIC"
    assert any("North Depot" in item["raw_value"] for item in last["observations"])
    accepted = await db_client.patch(f"{path}/review", json={
        "expected_review_version": initial["review_version"],
        "reason": "Compared the physical pages",
        "accept_pdf_pages": [1] if failed_last_page else [1, 2],
    })
    assert accepted.status_code == 200, accepted.text
    final = accepted.json()
    assert final["completeness"] == ("INCOMPLETE" if failed_last_page else "COMPLETE")
    assert final["status"] == ("NEEDS_REVIEW" if failed_last_page else "READY")
    assert final["pdf"]["completed_pages"] == (1 if failed_last_page else 2)
    assert (await db_client.get(f"{path}/original")).content == content


async def test_pdf_coverage_compares_adopted_rows_to_printed_balances(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        _provider_claim(request)
        return _success()

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    path = await _upload_pdf(db_client, hybrid_pdf(with_text_rows=True), source["id"])
    advisory = await _get_preview(db_client, path)
    (group,) = advisory["statements"]
    (suggestion,) = advisory["pdf"]["pages"][0]["suggestions"]
    accepted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": advisory["review_version"],
            "reason": "Reviewed imaged transaction",
            "accept_pdf_pages": [1],
            "statements": [{"id": group["id"], "candidates": [{
                "id": suggestion["id"], "amount": "-7.00",
            }]}],
        },
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["status"] == "NEEDS_REVIEW" and result["completeness"] == "INCOMPLETE"
    (diagnostic,) = result["statements"][0]["diagnostics"]
    assert diagnostic["code"] == "BANK_PDF_PAGE_TOTALS"
    assert diagnostic["location"]["page"] == 1 and diagnostic["location"]["row"]


async def test_committed_pdf_opt_out_stops_fresh_retry_and_automatic_attempt(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updated, commit = asyncio.Event(), asyncio.Event()
    queued: list[tuple[UUID, UUID, UUID, Storage]] = []
    original_process = bank_import.process_pending_pdf
    original_save = settings_api.set_setting

    async def hold_automatic(company: UUID, actor: UUID, item: UUID, storage: Storage) -> None:
        queued.append((company, actor, item, storage))

    async def pause_opt_out(
        session: AsyncSession,
        key: str,
        value: AiSettings,
        *,
        level: SettingLevel,
        exclude_unset: bool,
    ) -> None:
        await original_save(session, key, value, level=level, exclude_unset=exclude_unset)
        assert value.bank_pdf_fallback_enabled is False
        updated.set()
        await commit.wait()

    async def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("A fresh bank page attempt sent data after the preference was disabled.")

    _mock_transport(monkeypatch, forbidden)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    manual = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    manual_preview = await _get_preview(db_client, manual)
    await _enable_pdf(db_client)
    monkeypatch.setattr(bank_import, "process_pending_pdf", hold_automatic)
    automatic = await _upload_pdf(db_client, hybrid_pdf(), source["id"])
    assert (await _get_preview(db_client, automatic))["pdf"]["pages"][0]["status"] == "PENDING"
    (background_args,) = queued

    monkeypatch.setattr(settings_api, "set_setting", pause_opt_out)
    disabling = asyncio.create_task(
        db_client.put(_SETTINGS, json={"bank_pdf_fallback_enabled": False})
    )
    try:
        async with asyncio.timeout(10):
            await updated.wait()
        # The opt-out upsert has already invalidated the cache. A concurrent
        # reader can still fill it with the previously committed preference.
        async with runtime_session_maker() as other:
            old = await settings.get_setting(
                other, SETTING_KEY_AI, level=SettingLevel.GLOBAL, value_type=AiSettings
            )
            assert old is not None and old.bank_pdf_fallback_enabled is True
        assert (await db_client.get(_SETTINGS)).json()["bank_pdf_fallback_enabled"] is True
    finally:
        commit.set()
        disabled = await disabling
    assert disabled.status_code == 200 and disabled.json()["bank_pdf_fallback_enabled"] is False
    assert (await db_client.get(_SETTINGS)).json()["bank_pdf_fallback_enabled"] is False

    retry = await db_client.post(
        f"{manual}/pdf/pages/2/retry",
        json={"expected_review_version": manual_preview["review_version"]},
    )
    assert retry.status_code == 200, retry.text
    await original_process(*background_args)
    automatic_preview = await _get_preview(db_client, automatic)
    for page in (retry.json()["pdf"]["pages"][1], automatic_preview["pdf"]["pages"][0]):
        assert page["status"] == "FAILED" and page["failure"] == "FALLBACK_DISABLED"
        assert page["attempt"] is None


@pytest.mark.parametrize("trigger", ["AUTOMATIC", "RETRY"])
async def test_pdf_opt_out_after_reservation_but_before_send_finishes_attempt(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
) -> None:
    reserved, release = asyncio.Event(), asyncio.Event()
    queued: list[tuple[UUID, UUID, UUID, Storage]] = []
    commit = AsyncSession.commit
    process = bank_import.process_pending_pdf

    async def hold_automatic(company: UUID, actor: UUID, item: UUID, storage: Storage) -> None:
        queued.append((company, actor, item, storage))

    async def pause_reservation(session: AsyncSession) -> None:
        if any(isinstance(item, BankPdfPageAttempt) for item in session.new):
            reserved.set()
            await release.wait()
        await commit(session)

    async def forbidden(_request: httpx.Request) -> httpx.Response:
        pytest.fail("A reserved attempt sent bank data after the opt-out committed.")

    _mock_transport(monkeypatch, forbidden)
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    if trigger == "AUTOMATIC":
        await _enable_pdf(db_client)
        monkeypatch.setattr(bank_import, "process_pending_pdf", hold_automatic)
    path = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    initial = await _get_preview(db_client, path)
    if trigger == "RETRY":
        await _enable_pdf(db_client)
    monkeypatch.setattr(AsyncSession, "commit", pause_reservation)
    if trigger == "AUTOMATIC":
        (args,) = queued
        task = asyncio.create_task(process(*args))
    else:
        task = asyncio.create_task(
            db_client.post(
                f"{path}/pdf/pages/2/retry",
                json={"expected_review_version": initial["review_version"]},
            )
        )
    try:
        async with asyncio.timeout(10):
            await reserved.wait()
            disabled = await db_client.put(_SETTINGS, json={"bank_pdf_fallback_enabled": False})
            assert (
                disabled.status_code == 200
                and disabled.json()["bank_pdf_fallback_enabled"] is False
            )
            assert (await db_client.get(_SETTINGS)).json()["bank_pdf_fallback_enabled"] is False
    finally:
        release.set()
        result = await task
    if result is not None:
        assert result.status_code == 200, result.text
    last = (await _get_preview(db_client, path))["pdf"]["pages"][-1]
    assert last["status"] == "FAILED" and last["failure"] == "FALLBACK_DISABLED"
    assert last["attempt"]["finished_at"] and last["attempt"]["trigger"] == trigger
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempt = (await session.scalars(select(BankPdfPageAttempt))).one()
        assert attempt.outcome == "FALLBACK_DISABLED" and attempt.finished_at is not None


async def test_concurrent_partial_ai_save_preserves_explicit_pdf_opt_out(
    db_client: httpx.AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opt_out_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    commit = asyncio.Event()
    original_save = settings_api.set_setting

    async def pause_opt_out(
        session: AsyncSession,
        key: str,
        value: AiSettings,
        *,
        level: SettingLevel,
        exclude_unset: bool,
    ) -> None:
        await original_save(session, key, value, level=level, exclude_unset=exclude_unset)
        if not opt_out_pid.done():
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            opt_out_pid.set_result(pid)
            await commit.wait()

    await _authenticate(db_client)
    await _enable_pdf(db_client)
    monkeypatch.setattr(settings_api, "set_setting", pause_opt_out)
    disabling = asyncio.create_task(
        db_client.put(_SETTINGS, json={"bank_pdf_fallback_enabled": False})
    )
    partial: asyncio.Task[httpx.Response] | None = None
    saved: httpx.Response | None = None
    try:
        async with asyncio.timeout(10):
            blocker = await opt_out_pid
            partial = asyncio.create_task(
                db_client.put(_SETTINGS, json={"model": "replacement-model"})
            )
            async with runtime_session_maker() as observer:
                blocked = text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                    "AND :blocker = ANY(pg_blocking_pids(pid)))"
                )
                # PostgreSQL exposes this lock wait through a query, without an event.
                while not await observer.scalar(blocked, {"blocker": blocker}):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
    finally:
        commit.set()
        disabled = await disabling
        if partial is not None:
            saved = await partial
    assert saved is not None and disabled.status_code == saved.status_code == 200
    assert saved.json()["bank_pdf_fallback_enabled"] is False
    assert saved.json()["api_protocol"] == "responses"
    assert saved.json()["api_key_set"] is True
    assert saved.json()["base_url"] == "https://provider.invalid/v1"
    configured = await db_client.get(_SETTINGS)
    assert configured.status_code == 200
    assert configured.json()["bank_pdf_fallback_enabled"] is False
    assert configured.json()["model"] == "replacement-model"


async def test_disabled_retry_timeout_and_no_rows_leave_original_page_unresolved(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("synthetic transport timeout", request=request)
        return _success(rows=[])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    path = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    preview = await _get_preview(db_client, path)
    last = preview["pdf"]["pages"][-1]
    assert last["status"] == "FAILED" and last["failure"] == "FALLBACK_DISABLED"
    assert last["attempt"] is None and calls == 0

    async def retry(page: int, version: int) -> httpx.Response:
        return await db_client.post(
            f"{path}/pdf/pages/{page}/retry", json={"expected_review_version": version}
        )

    assert (await retry(1, preview["review_version"])).status_code == 400
    assert (await retry(3, preview["review_version"])).status_code == 404
    disabled = await retry(2, preview["review_version"])
    assert disabled.status_code == 200 and calls == 0
    assert disabled.json()["pdf"]["pages"][-1]["failure"] == "FALLBACK_DISABLED"
    await _enable_pdf(db_client)
    failed = await retry(2, preview["review_version"])
    assert failed.status_code == 200, failed.text
    data = failed.json()
    assert data["completeness"] == "INCOMPLETE" and data["pdf"]["completed_pages"] == 1
    last = data["pdf"]["pages"][-1]
    assert last["status"] == "FAILED" and last["failure"] == "TIMEOUT"
    assert last["attempt"]["trigger"] == "RETRY"
    assert last["attempt"]["review_version"] == preview["review_version"]
    assert last["attempt"]["finished_at"]
    empty = await retry(2, data["review_version"])
    assert empty.status_code == 200, empty.text
    last = empty.json()["pdf"]["pages"][-1]
    assert last["status"] == "FAILED" and last["failure"] == "INVALID_SUGGESTION"
    assert last["suggestions"] == []
    assert calls == 2


async def test_pdf_retry_superseded_while_waiting_for_settings_does_not_dispatch(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        return _success()

    _mock_transport(monkeypatch, provider)
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    path = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    preview = await _get_preview(db_client, path)
    await _enable_pdf(db_client)
    version = preview["review_version"]
    (group,) = preview["statements"]
    candidate = group["candidates"][0]
    blocker_query = text(
        "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
        "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
    )

    async with runtime_session_maker() as holder:
        await set_rls_company(holder, company)
        await settings.lock_global_setting(holder, SETTING_KEY_AI)
        retry = asyncio.create_task(db_client.post(
            f"{path}/pdf/pages/2/retry", json={"expected_review_version": version}
        ))
        try:
            async with asyncio.timeout(10):
                while not await holder.scalar(blocker_query):  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
                reserved = (await holder.scalars(select(BankPdfPageAttempt))).one()
                assert reserved.review_version == version and reserved.finished_at is None
                assert calls == 0
                edited = await db_client.patch(
                    f"{path}/review",
                    json={
                        "expected_review_version": version,
                        "reason": "Verified an original row during the settings lock wait",
                        "statements": [{
                            "id": group["id"],
                            "candidates": [
                                {"id": candidate["id"], "description": "Corrected Birch Books"}
                            ],
                        }],
                    },
                )
                assert edited.status_code == 200, edited.text
                assert edited.json()["review_version"] == version + 1
        finally:
            await holder.rollback()
            stale = await retry

    assert calls == 0
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "BANK_IMPORT_VERSION_CONFLICT"
    assert stale.json()["detail"]["current_review_version"] == version + 1
    current = await _get_preview(db_client, path)
    assert current == edited.json()
    assert current["statements"][0]["candidates"][0]["description"] == "Corrected Birch Books"
    assert current["pdf"]["pages"][1]["suggestions"] == []
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempt = (await session.scalars(select(BankPdfPageAttempt))).one()
        assert attempt.review_version == version and attempt.outcome == "STALE"
        assert attempt.finished_at is not None


async def test_in_flight_stale_generation_cannot_modify_review_and_retry_keeps_edit(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return _success()

    _mock_transport(monkeypatch, provider)
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    path = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    await _enable_pdf(db_client)
    preview = await _get_preview(db_client, path)
    attempted_version = preview["review_version"]
    retry = f"{path}/pdf/pages/2/retry"
    payload = {"expected_review_version": attempted_version}
    task = asyncio.create_task(db_client.post(retry, json=payload))
    try:
        async with asyncio.timeout(10):
            await started.wait()
        running = await _get_preview(db_client, path)
        last = running["pdf"]["pages"][-1]
        assert last["status"] == "PENDING" and last["attempt"]["finished_at"] is None
        # A duplicate request during the same page/generation claim does not
        # start another provider call or block on the first request.
        duplicate = await db_client.post(retry, json=payload)
        assert duplicate.status_code == 200 and calls == 1
        group = running["statements"][0]
        candidate = group["candidates"][0]
        edited = await db_client.patch(
            f"{path}/review",
            json={
                **payload,
                "reason": "Read the original counterparty",
                "statements": [
                    {
                        "id": group["id"],
                        "candidates": [
                            {
                                "id": candidate["id"],
                                "description": "Corrected Birch Books",
                            }
                        ],
                    }
                ],
            },
        )
        assert edited.status_code == 200, edited.text
    finally:
        release.set()
        stale = await task
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "BANK_IMPORT_VERSION_CONFLICT"
    after = await _get_preview(db_client, path)
    assert after["statements"][0]["candidates"][0]["description"] == "Corrected Birch Books"
    assert after["pdf"]["pages"][-1]["suggestions"] == []

    again = await db_client.post(retry, json={"expected_review_version": after["review_version"]})
    assert again.status_code == 200, again.text
    suggestion = again.json()
    assert suggestion["pdf"]["pages"][-1]["attempt"]["review_version"] == after["review_version"]
    accepted = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": suggestion["review_version"],
            "reason": "Checked scanned page against original",
            "accept_pdf_pages": [2],
            "statements": [{"id": group["id"], "closing_balance": "467.50"}],
        },
    )
    assert accepted.status_code == 200, accepted.text
    result = accepted.json()
    assert result["pdf"]["pages"][-1]["status"] == "REVIEWED"
    assert result["pdf"]["completed_pages"] == 2
    assert result["completeness"] == "COMPLETE"
    assert [row["description"] for row in result["statements"][0]["candidates"]] == [
        "Corrected Birch Books",
        "Evening Workshop\nNorth Dock",
        "Morning Van",
    ]
    assert (await db_client.get(ENTRIES)).json()["entries"] == []

    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempts = list(
            await session.scalars(
                select(BankPdfPageAttempt).order_by(BankPdfPageAttempt.started_at)
            )
        )
        assert [attempt.outcome for attempt in attempts] == ["STALE", "SUGGESTED"]
        assert [attempt.review_version for attempt in attempts] == [
            attempted_version,
            after["review_version"],
        ]
        await set_rls_company(session, uuid4())
        assert await session.scalar(select(BankPdfPageAttempt)) is None


async def test_active_retry_hides_previous_suggestion_from_adoption(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        if calls == 2:
            started.set()
            await release.wait()
            return _success(rows=[{**_MODEL_ROWS[0], "description": "Latest advisory row"}])
        return _success()

    _mock_transport(monkeypatch, provider)
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    path = await _upload_pdf(db_client, sample_pdf(scanned_last=True), source["id"])
    initial = await _get_preview(db_client, path)
    assert initial["pdf"]["pages"][-1]["status"] == "SUGGESTED"
    payload = {"expected_review_version": initial["review_version"]}
    retry = asyncio.create_task(db_client.post(f"{path}/pdf/pages/2/retry", json=payload))
    try:
        async with asyncio.timeout(10):
            await started.wait()
            running = (await _get_preview(db_client, path))["pdf"]["pages"][-1]
            assert running["status"] == "PENDING" and running["suggestions"] == []
            rejected = await db_client.patch(
                f"{path}/review",
                json={
                    **payload,
                    "reason": "An older tab retained the suggested page",
                    "accept_pdf_pages": [2],
                },
            )
            assert rejected.status_code == 400, rejected.text
            assert rejected.json()["detail"] == "BANK_PDF_PAGE_NOT_SUGGESTED"
    finally:
        release.set()
        finished = await retry
    assert finished.status_code == 200, finished.text
    last = finished.json()["pdf"]["pages"][-1]
    assert last["status"] == "SUGGESTED"
    assert [row["description"] for row in last["suggestions"]] == ["Latest advisory row"]
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempts = list(
            await session.scalars(
                select(BankPdfPageAttempt).order_by(BankPdfPageAttempt.started_at)
            )
        )
        assert [attempt.outcome for attempt in attempts] == ["SUGGESTED", "SUGGESTED"]


async def test_publishing_another_retry_does_not_restore_hidden_suggestions(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_started, first_release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        calls += 1
        call = calls
        if call == 4:
            first_started.set()
            await first_release.wait()
        return _success(rows=[{**_MODEL_ROWS[0], "description": f"Attempt {call}"}])

    _mock_transport(monkeypatch, provider)
    company, _ = await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    content = raster_pdf(*["2026-04-28   Morning Van   Card   -8.00   467.50"] * 3)
    path = await _upload_pdf(db_client, content, source["id"])
    initial = await _get_preview(db_client, path)
    assert [page["status"] for page in initial["pdf"]["pages"]] == ["SUGGESTED"] * 3
    expected = {"expected_review_version": initial["review_version"]}
    first = asyncio.create_task(db_client.post(f"{path}/pdf/pages/1/retry", json=expected))
    try:
        async with asyncio.timeout(10):
            await first_started.wait()
        running = (await _get_preview(db_client, path))["pdf"]["pages"][0]
        assert running["status"] == "PENDING" and running["suggestions"] == []
        assert running["attempt"]["finished_at"] is None
        other = await db_client.post(f"{path}/pdf/pages/2/retry", json=expected)
        assert other.status_code == 200, other.text
        advanced = other.json()
        assert advanced["review_version"] == initial["review_version"] + 1
        hidden, published, untouched = advanced["pdf"]["pages"]
        assert hidden["status"] == "PENDING" and hidden["suggestions"] == []
        assert hidden["attempt"] is None
        assert published["status"] == "SUGGESTED"
        assert published["suggestions"][0]["description"] == "Attempt 5"
        assert untouched == initial["pdf"]["pages"][2]
        assert (await _get_preview(db_client, path)) == advanced

        rejected = await db_client.patch(
            f"{path}/review",
            json={
                "expected_review_version": advanced["review_version"],
                "reason": "An old tab retained page one's suggestion",
                "accept_pdf_pages": [1],
            },
        )
        assert rejected.status_code == 400, rejected.text
        assert rejected.json()["detail"] == "BANK_PDF_PAGE_NOT_SUGGESTED"
    finally:
        first_release.set()
        stale = await first
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "BANK_IMPORT_VERSION_CONFLICT"
    assert (await _get_preview(db_client, path)) == advanced
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        attempts = list(await session.scalars(
            select(BankPdfPageAttempt)
            .where(BankPdfPageAttempt.trigger == "RETRY")
            .order_by(BankPdfPageAttempt.page_number)
        ))
        assert [(attempt.page_number, attempt.outcome) for attempt in attempts] == [
            (1, "STALE"), (2, "SUGGESTED")
        ]
        assert all(attempt.finished_at for attempt in attempts)


async def test_sequential_page_adoption_keeps_other_published_suggestions(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {**_MODEL_ROWS[0], "description": f"Van {page}", "balance_after": f"{400 - 8 * page}.00"}
        for page in range(1, 4)
    ]
    calls = 0

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        _provider_claim(request)
        row = rows[calls]
        calls += 1
        return _success(rows=[row])

    _mock_transport(monkeypatch, provider)
    await _authenticate(db_client)
    source = await _register_source(db_client)
    await _enable_pdf(db_client)
    path = await _upload_pdf(
        db_client,
        raster_pdf(
            *(f"2026-04-28 {row['description']} -8.00 {row['balance_after']}" for row in rows)
        ),
        source["id"],
    )
    preview = await _get_preview(db_client, path)
    original_suggestions = preview["pdf"]["pages"]
    assert [page["status"] for page in original_suggestions] == ["SUGGESTED"] * 3
    for page in range(1, 4):
        accepted = await db_client.patch(
            f"{path}/review",
            json={
                "expected_review_version": preview["review_version"],
                "reason": f"Verified page {page}",
                "accept_pdf_pages": [page],
            },
        )
        assert accepted.status_code == 200, accepted.text
        preview = await _get_preview(db_client, path)
        latest = preview["pdf"]["pages"]
        assert [item["status"] for item in latest[:page]] == ["REVIEWED"] * page
        assert latest[page:] == original_suggestions[page:]
    assert calls == preview["pdf"]["completed_pages"] == 3
    candidates = preview["statements"][0]["candidates"]
    assert [row["description"] for row in candidates] == [row["description"] for row in rows]
    assert [row["source_location"]["page"] for row in candidates] == [1, 2, 3]
