"""Invented layout-driven bank PDFs with independent exact amount expectations."""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
from base64 import b64encode
from datetime import date
from decimal import Decimal
from functools import cache

import pytest
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter

from jai.services import ai, bank_pdf

_ACCOUNT = "<p>Account holder: Invented Glass Works</p><p>IBAN: NL69TEST0000000001</p>"
_PERIOD = "<p>Statement period: 2026-02-01 to 2026-04-30</p>"
_TABLE = """
  <table>
    <col style="width:16%"><col style="width:29%"><col style="width:16%">
    <col style="width:12%"><col style="width:12%"><col style="width:15%">
    <tr><th>Date</th><th>Counterparty</th><th>Type</th><th>{money_in}</th>
      <th>{money_out}</th><th>{balance_heading}</th></tr>
    {rows}
  </table>
"""
_CREDIT_DEBIT = """
  <tr><td>2026-02-03</td><td>Birch Books</td><td>Transfer</td>
    <td>89.75</td><td></td><td>489.75</td></tr>
  <tr><td>2026-02-08</td>
    <td><span style="white-space:nowrap">Evening Workshop</span><br>North Dock</td>
    <td>Card</td><td></td><td>-14.25</td><td>475.50</td></tr>
"""
_LAST_ROW = """
  <tr><td>2026-04-28</td><td>Morning Van</td><td>Card</td>
    <td></td><td>8.00</td><td>467.50</td></tr>
"""


@cache
def _pdf_page(body: str, *, heading: str = "Bank statement") -> bytes:
    html = f"""
        <meta charset="utf-8">
        <style>
          @page {{ size: A4; margin: 22mm; }}
          body {{ font: 10pt sans-serif; }}
          table {{ width:100%; table-layout:fixed; border-collapse:collapse; }}
          th, td {{ padding:4px 6px; text-align:left; vertical-align:top; }}
          td:nth-child(n+4) {{ text-align:right; }}
        </style>
        <h1>{heading}</h1>
        {body}
    """.encode()
    # WeasyPrint registers XML namespaces at import. Keep PDF rendering in a
    # separate process so using a fixture cannot change SVG tests or their order.
    return subprocess.run(
        [sys.executable, "-m", "weasyprint", "-", "-"],
        input=html,
        capture_output=True,
        check=True,
    ).stdout


def _table(rows: str, balance_heading: str | None = None, *, asymmetric: bool = False) -> str:
    template = (
        _TABLE.replace("width:29%", "width:22%").replace(
            '<col style="width:12%">', '<col style="width:19%">', 1
        )
        if asymmetric
        else _TABLE
    )
    return template.format(
        rows=rows,
        money_in="Money in" if balance_heading is None or asymmetric else "Money<br>in",
        money_out="Money out" if balance_heading is None else "Money<br>out",
        balance_heading="Balance" if balance_heading is None else balance_heading,
    )


def _join(*pages: bytes) -> bytes:
    buffer = io.BytesIO()
    with PdfWriter() as writer:
        for content in pages:
            reader = PdfReader(io.BytesIO(content))
            assert len(reader.pages) == 1
            writer.add_page(reader.pages[0])
        writer.write(buffer)
    return buffer.getvalue()


def sample_pdf(
    *,
    scanned_last: bool = False,
    missing_last: bool = False,
    balance_heading: str | None = None,
    asymmetric: bool = False,
) -> bytes:
    first = _pdf_page(
        _ACCOUNT
        + _PERIOD
        + "<p>Currency: EUR</p><p>Opening balance: EUR 400.00</p>"
        + _table(_CREDIT_DEBIT, balance_heading, asymmetric=asymmetric)
        + "<p>Page 1 of 2</p>"
    )
    if missing_last:
        return first
    if scanned_last:
        return _join(first, raster_pdf("2026-04-28     Morning Van     Card     -8.00     467.50"))
    final = _pdf_page(
        _ACCOUNT
        + _table(_LAST_ROW, balance_heading, asymmetric=asymmetric)
        + "<p>Total money in: EUR 89.75</p><p>Total money out: EUR 22.25</p>"
        + "<p>Closing balance: EUR 467.50</p><p>Number of transactions: 3</p>"
        + "<p>Page 2 of 2</p>"
    )
    return _join(first, final)


def raster_pdf(*texts: str) -> bytes:
    pages = []
    for text in texts:
        buffer = io.BytesIO()
        font = ImageFont.truetype("DejaVuSansMono.ttf", size=26)
        lines = text.splitlines()
        width = max(850, int(max(map(font.getlength, lines))) + 80)
        height = max(260, len(lines) * 44 + 64)
        with Image.new("RGB", (width, height), "white") as image:
            draw = ImageDraw.Draw(image)
            for i, line in enumerate(lines):
                draw.text((40, 32 + i * 44), line, fill="black", font=font)
            image.save(buffer, format="PDF")
        pages.append(buffer.getvalue())
    return _join(*pages)


def annual_pdf(*, letterhead: bool = False, unreadable_body: bool = False) -> bytes:
    logo = (
        _raster_markup("Invented Bank", (430, 78), "width:145px;height:26px") if letterhead else ""
    )
    seal = (
        _raster_markup("Annual report seal", (680, 90), "width:100%;height:36px")
        if unreadable_body
        else ""
    )
    return _pdf_page(
        logo + _ACCOUNT + "<p>Reporting year: 2026</p>"
        "<p>Opening balance: EUR 400.00</p><p>Total credits: EUR 90.00</p>"
        "<p>Total debits: EUR 20.00</p><p>Closing balance: EUR 470.00</p>" + seal,
        heading="Annual balance summary",
    )


def annual_pdf_with_continuation(*, detailed: bool) -> bytes:
    if detailed:
        continuation = _pdf_page(
            _table(
                "<tr><td>2026-03-31</td><td>Canal Studio</td><td>Transfer</td>"
                "<td>90.00</td><td></td><td>490.00</td></tr>"
            )
            + _raster_markup(
                "2026-06-30        North Depot        Card           -20.00        470.00",
                (680, 35),
                "width:100%;height:24px",
            ),
        )
    else:
        continuation = raster_pdf(
            "Annual balance summary continued: Credits EUR 90.00; Debits EUR 20.00"
        )
    return _join(annual_pdf(letterhead=True), continuation)


def empty_statement_pdf(
    *, with_seal: bool, claim: str = "No transactions", footer: str = ""
) -> bytes:
    seal = (
        _raster_markup("Bank statement seal", (680, 90), "width:100%;height:36px")
        if with_seal
        else ""
    )
    return _pdf_page(
        _ACCOUNT
        + _PERIOD
        + f"<p>Opening balance: EUR 400.00</p><p>{claim}</p>"
        + seal
        + "<p>Closing balance: EUR 400.00</p>" + footer
    )


def complete_text_pdf(
    *,
    footer: str,
    transaction_count: int | None = 2,
    closing: str = "475.50",
) -> bytes:
    count = (
        f"<p>Number of transactions: {transaction_count}</p>"
        if transaction_count is not None
        else ""
    )
    return _pdf_page(
        _ACCOUNT
        + _PERIOD
        + "<p>Opening balance: EUR 400.00</p>"
        + _table(_CREDIT_DEBIT)
        + "<p>Total money in: EUR 89.75</p><p>Total money out: EUR 14.25</p>"
        + f"<p>Closing balance: EUR {closing}</p>"
        + count
        + f"<p>{footer}</p>"
    )


def reordered_payment_pdf(
    iban: str, *, dutch: bool, total_pages: int, unused_amount: str = "",
    first_name_line: str = "", malformed_date: bool = False, close_footer: str = "",
) -> bytes:
    name = f"{first_name_line}<br>" if first_name_line else ""
    if dutch:
        heading = ("Soort", "Tegenpartij", "Boekdatum", "Bij", "Af", "Saldo", "Kenmerk")
        date_raw = "08-02-XXXX" if malformed_date else "08-02-2026"
        payment = (
            "Transfer", name + "Pagina 4 van 9", date_raw, unused_amount, "27,00", "63,00",
            "SYN-123",
        )
        pagination = ("Pagina 1", f"Pagina 1 van {total_pages}")
        widths = (13, 23, 16, 9, 9, 15, 15)
        closing, credit, debit = "63.00", "0.00", "27.00"
    else:
        heading = ("Counterparty", "Date", "Type", "Money in", "Money out", "Balance", "Reference")
        date_raw = "2026-02-XX" if malformed_date else "2026-02-08"
        payment = (
            name + "Page 4 of 9", date_raw, "Transfer", "27.00", unused_amount, "117.00", "SYN-123",
        )
        pagination = ("Page 1", f"Page 1 of {total_pages}")
        widths = (20, 17, 12, 12, 15, 12, 12)
        closing, credit, debit = "117.00", "27.00", "0.00"
    columns = "".join(f'<col style="width:{width}%">' for width in widths)
    headers = "".join(f'<th style="white-space:nowrap">{label}</th>' for label in heading)
    values = "".join(
        f'<td style="white-space:nowrap;text-align:left">{value}</td>' for value in payment
    )
    footer = (
        f'<footer style="text-align:{close_footer};border-top:1px solid #555">'
        f"{pagination[1]}</footer>"
        if close_footer else f'<p style="text-align:right">{pagination[1]}</p>'
    )
    return _pdf_page(
        '<div style="display:flex;justify-content:space-between">'
        f'<span>Harborlight Bank</span><span>{pagination[0]}</span></div>'
        '<div style="display:flex;justify-content:space-between">'
        '<span>Statement number: SYN-009</span><span>Generated on: 2026-03-01</span></div>'
        f"<p>IBAN: {iban}</p><p>Currency: EUR</p>"
        "<p>Statement period: 2026-02-01 to 2026-02-28</p>"
        f"<p>Opening balance: EUR 90.00</p><p>Closing balance: EUR {closing}</p>"
        f"<p>Total money in: EUR {credit}</p><p>Total money out: EUR {debit}</p>"
        "<p>Number of transactions: 1</p>"
        f"<table>{columns}<tr>{headers}</tr><tr>{values}</tr></table>"
        + footer,
        heading="",
    )


def _raster_markup(text: str, native_size: tuple[int, int], displayed_size: str) -> str:
    with Image.new("RGB", native_size, "white") as image:
        ImageDraw.Draw(image).text((10, 5), text, fill="black")
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
    encoded = b64encode(buffer.getvalue()).decode()
    return f'<img src="data:image/png;base64,{encoded}" style="{displayed_size}">'


def hybrid_pdf(*, with_text_rows: bool = False, in_bottom_margin: bool = False) -> bytes:
    closing = "467.50" if with_text_rows else "392.00"
    return _pdf_page(
        (_logo() if in_bottom_margin else "")
        + _ACCOUNT
        + _PERIOD
        + "<p>Currency: EUR</p><p>Opening balance: EUR 400.00</p>"
        + (_table(_CREDIT_DEBIT) if with_text_rows else "")
        + _raster_markup(
            f"2026-04-28        Morning Van        Card            -8.00         {closing}",
            (680, 27),
            "position:absolute;bottom:2mm;left:0;width:115px;height:14px"
            if in_bottom_margin
            else "width:100%;height:24px",
        )
        + f"<p>Closing balance: EUR {closing}</p>"
    )


@pytest.mark.parametrize(
    ("balance_heading", "asymmetric"),
    [
        (None, False),
        ("Running<br>balance", False),
        ("Balance<br>after", False),
        ("<br>Balance", False),
        ("Running<br>balance", True),
        ("Balance<br>after", True),
    ],
)
def test_text_pages_extract_with_original_anchors_and_separate_date_meanings(
    balance_heading: str | None,
    asymmetric: bool,
) -> None:
    parsed = bank_pdf.extract(sample_pdf(balance_heading=balance_heading, asymmetric=asymmetric))
    assert parsed.preview.total_pages == parsed.preview.completed_pages == 2
    assert [page.status for page in parsed.preview.pages] == ["TEXT_EXTRACTED", "TEXT_EXTRACTED"]
    (statement,) = parsed.statements
    assert statement.extraction_complete and not statement.diagnostics
    assert statement.account_identifier == "NL69TEST0000000001"
    assert statement.coverage_start == date(2026, 2, 1)
    assert statement.coverage_end == date(2026, 4, 30)
    assert statement.opening_balance == Decimal("400.00")
    assert statement.closing_balance == Decimal("467.50")
    assert statement.currency == "EUR"
    assert [row.amount for row in statement.candidates] == [
        Decimal("89.75"),
        Decimal("-14.25"),
        Decimal("-8.00"),
    ]
    assert [row.balance_after for row in statement.candidates] == [
        Decimal("489.75"),
        Decimal("475.50"),
        Decimal("467.50"),
    ]
    assert [row.source_location.page for row in statement.candidates] == [1, 1, 2]
    assert statement.candidates[1].description == "Evening Workshop\nNorth Dock"
    assert statement.candidates[1].pdf.money_out == "-14.25"
    latest = statement.candidates[-1]
    assert latest.transaction_date == date(2026, 4, 28)
    assert latest.booking_date is None and latest.value_date is None
    assert latest.date_observations[0].source_label == "Date"


def test_bare_pdf_empty_page_and_missing_physical_page_are_unresolved() -> None:
    rendered = bank_pdf.extract(sample_pdf(scanned_last=True))
    assert rendered.preview.total_pages == 2
    assert rendered.preview.completed_pages == 1
    assert rendered.preview.pages[-1].status == "PENDING"
    assert rendered.preview.pages[-1].source_location.page == 2
    assert not rendered.statements[0].extraction_complete
    assert len(rendered.statements[0].candidates) == 2
    omitted = bank_pdf.extract(sample_pdf(missing_last=True))
    assert omitted.preview.total_pages == 1
    assert omitted.statements[0].extraction_complete is False
    assert [issue.code for issue in omitted.statements[0].diagnostics] == ["BANK_PDF_PAGE_COUNT"]


@pytest.mark.parametrize("letterhead", [False, True])
def test_annual_summary_retains_only_printed_evidence(letterhead: bool) -> None:
    parsed = bank_pdf.extract(annual_pdf(letterhead=letterhead))
    assert parsed.preview.summary_only
    (page,) = parsed.preview.pages
    assert page.status == "SUMMARY_ONLY"
    assert {(item.source_label, item.raw_value) for item in page.observations} >= {
        ("Document title", "Annual balance summary"),
        ("Total credits", "EUR 90.00"),
        ("Total debits", "EUR 20.00"),
    }
    (statement,) = parsed.statements
    assert not statement.candidates
    assert statement.extraction_complete
    assert statement.coverage_end == date(2026, 12, 31)
    assert statement.opening_balance == Decimal("400.00")
    assert statement.closing_balance == Decimal("470.00")


@pytest.mark.parametrize("with_seal", [False, True])
def test_explicit_empty_statement_retains_anchored_text(with_seal: bool) -> None:
    parsed = bank_pdf.extract(empty_statement_pdf(with_seal=with_seal))
    (page,) = parsed.preview.pages
    assert page.status == ("PENDING" if with_seal else "EMPTY")
    (anchor,) = [item for item in page.observations if item.source_label == "No transactions"]
    assert anchor.raw_value == "No transactions"
    assert anchor.source_location.page == 1 and anchor.source_location.row is not None
    (statement,) = parsed.statements
    assert statement.candidates == []
    assert statement.opening_balance == statement.closing_balance == Decimal("400.00")
    assert statement.extraction_complete is not with_seal


def test_summary_continuation_cannot_borrow_printed_detail_from_another_page() -> None:
    parsed = bank_pdf.extract(_join(
        annual_pdf(letterhead=True),
        _pdf_page(_table(_CREDIT_DEBIT)),
        raster_pdf("Annual balance summary continued: Total debits EUR 20.00"),
    ))
    cover, detail, continuation = parsed.preview.pages
    assert [cover.status, detail.status, continuation.status] == [
        "SUMMARY_ONLY", "TEXT_EXTRACTED", "PENDING",
    ]
    rows = parsed.statements[0].candidates
    assert len(rows) == 2 and all(row.source_location.page == 2 for row in rows)
    assert not bank_pdf.allows_suggested_rows(parsed.preview, continuation, rows)


def test_annual_summary_scope_carries_until_a_printed_transaction_section() -> None:
    category = _table(
        "<tr><td>2026-12-31</td><td>Card settlements</td><td>Annual</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
    )
    late_total = _table(
        "<tr><td>2026-12-31</td><td>Miscellaneous charges</td><td>Annual</td>"
        "<td></td><td>20.00</td><td>470.00</td></tr>"
    )
    detail = _table(
        "<tr><td>2026-03-31</td><td>Canal Studio</td><td>Transfer</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
        "<tr><td>2026-06-30</td><td>Total</td><td>Card</td>"
        "<td></td><td>20.00</td><td>470.00</td></tr>"
    )
    result = bank_pdf.extract(_join(
        annual_pdf(),
        _pdf_page(category, heading="Continuation of annual totals"),
        _pdf_page(late_total, heading=""),
        _pdf_page(detail, heading="Transaction appendix"),
    ))
    (statement,) = result.statements
    assert len(statement.candidates) == 2 and not statement.extraction_complete
    assert [(row.description, row.source_location.page) for row in statement.candidates] == [
        ("Canal Studio", 4), ("Total", 4),
    ]
    assert [page.status for page in result.preview.pages] == [
        "SUMMARY_ONLY", "SUMMARY_ONLY", "PENDING", "TEXT_EXTRACTED",
    ]
    (unplaced,) = [
        item for item in result.preview.pages[2].observations
        if item.source_label == "Unresolved annual-summary continuation row"
    ]
    assert unplaced.raw_value == "Miscellaneous charges"
    assert unplaced.source_location.page == 3 and unplaced.source_location.row


def test_annual_scope_requires_detail_evidence_before_a_local_appendix_heading() -> None:
    categories = _table(
        "<tr><td>2026-12-30</td><td>Merchant rebates</td><td>Credit</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
    )
    detail = _table(
        "<tr><td>2026-03-31</td><td>Canal Studio</td><td>Credit</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
        "<tr><td>2026-06-30</td><td>North Depot</td><td>Debit</td>"
        "<td></td><td>20.00</td><td>470.00</td></tr>"
    )
    result = bank_pdf.extract(_join(
        annual_pdf(),
        _pdf_page(
            categories + "<h2>Transaction appendix (continued)</h2>" + detail
            + "<h2>2026 Annual totals (continued)</h2>" + categories,
        ),
    ))
    (statement,) = result.statements
    assert [row.description for row in statement.candidates] == ["Canal Studio", "North Depot"]
    assert not statement.extraction_complete and result.preview.pages[1].status == "PENDING"
    before, appendix, after, category = [
        item for item in sorted(
            result.preview.pages[1].observations, key=lambda item: item.source_location.row or 0,
        )
        if item.source_label in {
            "Unresolved annual-summary continuation row", "Transaction section",
            "Totals section", "Reported aggregate row",
        }
    ]
    assert before.raw_value == "Merchant rebates"
    assert appendix.raw_value == "Transaction appendix (continued)"
    assert after.raw_value == "2026 Annual totals (continued)"
    assert "Merchant rebates" in category.raw_value


@pytest.mark.parametrize(
    ("heading", "scanned"),
    [
        ("Transactions grouped by merchant category", False),
        ("Transactions grouped\nby merchant category", False),
        ("Mutaties uitgesplitst naar betaalmethode", True),
        ("Mutaties uitgesplitst\nnaar betaalmethode", True),
    ],
)
async def test_qualified_scope_without_a_printed_measure_keeps_rows_unresolved(
    monkeypatch: pytest.MonkeyPatch, heading: str, scanned: bool,
) -> None:
    grouped = _table(
        "<tr><td>2026-12-31</td><td>Supplier credits</td><td>Transfer</td>"
        "<td>90.00</td><td></td><td>490.00</td></tr>"
        "<tr><td>2026-12-31</td><td>Retail payments</td><td>Card</td>"
        "<td></td><td>20.00</td><td>470.00</td></tr>"
    )
    visible = (
        f"Bank statement\n{heading}\n"
        "2026-12-31    Supplier credits   Transfer    +90.00    490.00\n"
        "2026-12-31    Retail payments    Card        -20.00    470.00"
    )

    async def recognize(_content: bytes, page: int, _deadline: float) -> str:
        assert page == 2
        return visible

    html_heading = heading.replace("\n", "<br>")
    content = _join(
        annual_pdf(),
        raster_pdf(visible) if scanned else _pdf_page(f"<h2>{html_heading}</h2>" + grouped),
        _pdf_page(_table(
            "<tr><td>2026-03-31</td><td>Canal Studio</td><td>Transfer</td>"
            "<td>90.00</td><td></td><td>490.00</td></tr>"
            "<tr><td>2026-06-30</td><td>Total</td><td>Card</td>"
            "<td></td><td>20.00</td><td>470.00</td></tr>"
        ), heading="2026 Transaction details"),
    )
    result = bank_pdf.extract(content)
    if scanned:
        monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
        result = await bank_pdf.inspect_scans(content, result)
    assert [page.status for page in result.preview.pages] == [
        "SUMMARY_ONLY", "PENDING", "TEXT_EXTRACTED",
    ]
    (statement,) = result.statements
    assert not statement.extraction_complete
    assert [
        (row.description, row.amount, row.source_location.page) for row in statement.candidates
    ] == [("Canal Studio", Decimal("90"), 3), ("Total", Decimal("-20"), 3)]
    labels = {
        "Unresolved grouped section", "Unresolved annual-summary continuation row",
        "Unresolved transaction-shaped line",
    }
    section, *rows = [
        item for item in result.preview.pages[1].observations if item.source_label in labels
    ]
    assert section.raw_value == heading and section.source_location.page == 2
    assert section.source_location.row is not None
    assert len(rows) == 2
    for row, name, kind, balance in zip(
        rows, ("Supplier credits", "Retail payments"), ("Transfer", "Card"),
        ("490.00", "470.00"), strict=True,
    ):
        assert all(token in row.raw_value for token in ("2026-12-31", name, kind, balance))
        assert row.source_location.page == 2 and row.source_location.row is not None
        assert section.source_location.row < row.source_location.row


@pytest.mark.parametrize("scanned", [False, True])
async def test_unfinished_totals_heading_keeps_metadata_rows_and_next_section_separate(
    monkeypatch: pytest.MonkeyPatch, scanned: bool,
) -> None:
    totals = "2026 Annual totals by"
    detail = "Transaction\ndetails (continued)"
    columns = "Date        Counterparty       Type        Money in   Money out   Balance"
    visible = "\n".join((
        "Bank statement", totals, "Currency: EUR", columns,
        "2026-12-31  Sales category     Transfer    90.00                  490.00",
        detail, columns,
        "2026-06-30  Total              Card                   20.00       470.00",
        "Page 2 of 2",
    ))

    async def recognize(_content: bytes, page: int, _deadline: float) -> str:
        assert page == 2
        return visible

    content = _join(annual_pdf(), raster_pdf(visible) if scanned else _pdf_page(
        f"<h2>{totals}</h2><p>Currency: EUR</p>"
        + _table("<tr><td>2026-12-31</td><td>Sales category</td><td>Transfer</td>"
                 "<td>90.00</td><td></td><td>490.00</td></tr>")
        + "<h2>Transaction<br>details (continued)</h2>"
        + _table("<tr><td>2026-06-30</td><td>Total</td><td>Card</td>"
                 "<td></td><td>20.00</td><td>470.00</td></tr>")
        + "<p>Page 2 of 2</p>",
    ))
    result = bank_pdf.extract(content)
    if scanned:
        monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
        result = await bank_pdf.inspect_scans(content, result)
    page = result.preview.pages[1]
    assert page.status == ("PENDING" if scanned else "TEXT_EXTRACTED")
    observations = {item.source_label: item for item in page.observations}
    assert observations["Totals section"].raw_value == totals
    assert observations["Transaction section"].raw_value == detail
    assert observations["Scanned currency" if scanned else "Currency"].raw_value == "EUR"
    assert observations["Page"].raw_value == "Page 2 of 2"
    assert "Sales category" in observations["Reported aggregate row"].raw_value
    printed = visible if scanned else PdfReader(io.BytesIO(content)).pages[1].extract_text(
        extraction_mode="layout",
    )
    raw_lines = printed.splitlines()
    for label in ("Totals section", "Transaction section", "Reported aggregate row", "Page"):
        item = observations[label]
        assert item.source_location.page == 2 and item.source_location.row is not None
        assert raw_lines[item.source_location.row - 1].strip() == item.raw_value.splitlines()[0]

    (statement,) = result.statements
    if scanned:
        assert not statement.candidates
        assert "Total" in observations["Scanned transaction row"].raw_value
        readings = bank_pdf._scan_rows(page.observations)
        assert readings is not None
        assert [(row.description, row.amount) for row in readings] == [("Total", Decimal("-20"))]
    else:
        assert [(row.description, row.amount) for row in statement.candidates] == [
            ("Total", Decimal("-20")),
        ]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_local_ocr_reads_image_only_currency_summary_and_detail() -> None:
    content = raster_pdf(
        "Annual balance summary 2026\nCurrency: EUR\n"
        "Opening balance: EUR 400.00\nTotal credits: EUR 90.00\n"
        "Total debits: EUR 20.00\nClosing balance: EUR 470.00\nPage 1 of 2",
        "Bank statement\n2026-03-31    Canal Studio    Transfer    +90.00    490.00\n"
        "2026-06-30    North Depot     Card        -20.00    470.00\nPage 2 of 2",
    )
    initial = bank_pdf.extract(content)
    assert [page.status for page in initial.preview.pages] == ["PENDING", "PENDING"]
    scanned = await bank_pdf.inspect_scans(content, initial)
    first, second = scanned.preview.pages
    assert first.status == "SUMMARY_ONLY" and second.status == "PENDING"
    (statement,) = scanned.statements
    assert statement.currency == "EUR"
    assert statement.opening_balance == Decimal("400.00")
    assert statement.closing_balance == Decimal("470.00")
    assert statement.candidates == []
    model = bank_pdf.PdfModelPage.model_validate({"rows": [
        {"transaction_date": "2026-03-31", "money_in": "90.00", "balance_after": "490.00"},
        {"transaction_date": "2026-06-30", "money_out": "20.00", "balance_after": "470.00"},
    ]})
    assert bank_pdf.allows_suggested_rows(scanned.preview, second, [], model.candidates(2))


@pytest.mark.parametrize("reference_column", [False, True])
async def test_scan_coverage_keeps_rows_with_trailing_reference_or_unresolved_tail(
    monkeypatch: pytest.MonkeyPatch, reference_column: bool,
) -> None:
    heading = "Date        Description       Money in    Money out   Balance"
    visible = (
        f"{heading}{'     Reference' if reference_column else ''}\n"
        "2026-02-02  Oak Library       90.00                   490.00\n"
        "2026-03-03  Canal Studio      20.00                   510.00     Studio invoice\n"
        "2026-03-04  North Depot                   20.00       490.00     Depot invoice"
    )

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return visible

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    content = raster_pdf(visible)
    result = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = result.preview.pages
    rows = bank_pdf.PdfModelPage.model_validate({"rows": [
        {"transaction_date": "2026-02-02", "money_in": "90.00", "balance_after": "490.00"},
        {"transaction_date": "2026-03-03", "money_in": "20.00", "balance_after": "510.00"},
        {"transaction_date": "2026-03-04", "money_out": "20.00", "balance_after": "490.00"},
    ]}).candidates(1)
    assert bank_pdf.allows_suggested_rows(result.preview, page, [], rows) is reference_column
    assert not bank_pdf.allows_suggested_rows(result.preview, page, [], rows[:1])
    anchored = [item for item in page.observations if "invoice" in item.raw_value]
    assert [item.source_location.row for item in anchored] == [3, 4]
    assert all(item.source_location.page == 1 for item in anchored)
    assert [item.source_label for item in anchored] == [
        "Scanned transaction row" if reference_column else "Unresolved transaction-shaped line"
    ] * 2


@pytest.mark.parametrize("scanned", [False, True])
@pytest.mark.parametrize(("heading", "credit", "debit"), [
    ("Annual balance summary 2026", "Aggregate credits", "Aggregate debits"),
    ("Annual balance summary for 2026", "Payments received", "Payments sent"),
    ("Jaaroverzicht over 2026", "Ontvangen betalingen", "Betalingen verzonden"),
])
async def test_dated_summary_aggregate_table_yields_only_totals(
    monkeypatch: pytest.MonkeyPatch, scanned: bool, heading: str, credit: str, debit: str,
) -> None:
    totals = [
        "Opening balance: EUR 400.00", "Total credits: EUR 90.00",
        "Total debits: EUR 20.00", "Closing balance: EUR 470.00",
    ]
    table = (
        "Date        Description             Type       Money in    Money out   Balance\n"
        f"2026-12-31  {credit:24}Credit     90.00                   490.00\n"
        f"2026-12-31  {debit:24}Debit                  20.00       470.00"
    )
    if scanned:
        visible = "\n".join([heading, *totals, table])

        async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
            return visible

        monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
        content = raster_pdf(visible)
        result = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    else:
        content = _pdf_page(
            "".join(f"<p>{total}</p>" for total in totals)
            + _table(
                f"<tr><td>2026-12-31</td><td>{credit}</td><td>Credit</td>"
                "<td>90.00</td><td></td><td>490.00</td></tr>"
                f"<tr><td>2026-12-31</td><td>{debit}</td><td>Debit</td>"
                "<td></td><td>20.00</td><td>470.00</td></tr>"
            ),
            heading=heading,
        )
        result = bank_pdf.extract(content)
    (page,) = result.preview.pages
    (statement,) = result.statements
    assert page.status == "SUMMARY_ONLY" and result.preview.summary_only
    assert not statement.candidates and statement.extraction_complete
    assert statement.currency == "EUR"
    assert statement.opening_balance == Decimal("400.00")
    assert statement.closing_balance == Decimal("470.00")
    aggregates = [
        item for item in page.observations if item.source_label == "Reported aggregate row"
    ]
    assert len(aggregates) == 2 and all(item.source_location.row for item in aggregates)
    title = next(item for item in page.observations if item.source_label == "Document title")
    assert title.raw_value == heading and title.source_location.row == 1


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_retry_reclassifies_scanned_rows_when_it_recovers_the_annual_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_ocr = bank_pdf.bank_pdf_ocr.recognize_page
    content = raster_pdf(
        "Annual balance summary for 2026\nCurrency: EUR\nOpening balance: 400.00\n"
        "Date          Description          Type        Money in      Money out      Balance\n"
        "2026-12-31    Payments received    Credit         90.00                      490.00\n"
        "2026-12-31    Payments sent        Debit                        20.00       470.00\n"
        "Total credits: 90.00\nTotal debits: 20.00\nClosing balance: 470.00"
    )

    async def partial(original: bytes, page: int, deadline: float) -> str:
        visible = await real_ocr(original, page, deadline)
        assert visible is not None
        return "\n".join(
            line for line in visible.text.splitlines() if line.startswith(("Date", "2026-"))
        )

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", partial)
    initial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = initial.preview.pages
    assert sum(item.source_label == "Scanned transaction row" for item in page.observations) == 2
    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", real_ocr)
    recovered = await bank_pdf.inspect_scan(content, page, has_printed_rows=False)
    assert recovered.status == "SUMMARY_ONLY"
    assert all(item.source_label != "Scanned transaction row" for item in recovered.observations)
    aggregate_rows = [
        item for item in recovered.observations if item.source_label == "Reported aggregate row"
    ]
    assert len(aggregate_rows) == 2


async def test_retried_ocr_adds_missing_scope_without_repeating_selectable_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = "2026-04-28    Morning Van    Card    -8.00    392.00"
    content = _pdf_page(
        _ACCOUNT + "<p>Currency: EUR</p><p>Opening balance: 400.00</p>"
        + _raster_markup(row, (680, 45), "width:100%;height:34px")
    )
    calls = 0

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        nonlocal calls
        calls += 1
        return row if calls == 1 else (
            "Valuta: USD\nBeginsaldo: 420.00\n"
            "Statement period: 2026-02-01 to 2026-04-30\n"
            f"{row}\nClosing balance: 392.00"
        )

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    partial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (previous,) = partial.preview.pages
    page = await bank_pdf.inspect_scan(content, previous, has_printed_rows=False)
    context = bank_pdf.reported_statement([page], [])
    assert context.currency == "EUR" and context.opening_balance == Decimal("400.00")
    assert context.closing_balance == Decimal("392.00")
    assert context.coverage_end == date(2026, 4, 30)
    labels = [item.source_label for item in page.observations]
    assert "Valuta" not in labels and "Beginsaldo" not in labels
    assert labels.count("Currency") == labels.count("Scanned transaction row") == 1


@pytest.mark.parametrize("missing_detail", [False, True])
async def test_retried_totals_scope_keeps_unmatched_older_detail_unresolved(
    monkeypatch: pytest.MonkeyPatch, missing_detail: bool,
) -> None:
    detail = "2026-02-02   Oak Library       Transfer   +90.00   490.00"
    total = "2026-04-30   Payments received     +90 .00   490.00"
    detail_scope = "Transaction details"
    visible = f"{detail_scope}\n{detail}\nStatement totals\n{total}"
    content = raster_pdf(visible)
    first = f"{detail_scope}\n{detail.replace('Library', 'Librarv')}\n{total}"
    second = f"{detail_scope}\nStatement totals\n{total}" if missing_detail else visible
    transcripts = iter((first, second))

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return next(transcripts)

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    initial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (previous,) = initial.preview.pages
    first_detail = detail.replace("Library", "Librarv")
    assert [item.raw_value for item in previous.observations
            if item.source_label == "Scanned transaction row"] == [first_detail, total]
    recovered = await bank_pdf.inspect_scan(content, previous, has_printed_rows=False)
    aggregates = [(item.raw_value, item.source_location.row) for item in recovered.observations
                  if item.source_label == "Reported aggregate row"]
    assert aggregates == [(total, 3 if missing_detail else 4)]
    details = [item.raw_value for item in recovered.observations
               if item.source_label == "Scanned transaction row"]
    assert details == ([] if missing_detail else [detail])
    unresolved = [item.raw_value for item in recovered.observations
                  if item.source_label == "Unresolved transaction-shaped line"]
    assert unresolved == ([first_detail] if missing_detail else [])


@pytest.mark.parametrize("header", ["Summary of transactions", "Statement totals"])
async def test_retry_preserves_a_separate_footer_boundary(
    monkeypatch: pytest.MonkeyPatch, header: str,
) -> None:
    detail = [
        "2026-02-02    Birch Books           +90.00    490.00",
        "2026-02-03    North Depot           -90.00    400.00",
    ]
    totals = [
        "2026-04-30    Payments received     +90.00    490.00",
        "2026-04-30    Payments sent         -90.00    400.00",
    ]
    prefix = [header, "Transaction details", *detail]
    visible = "\n".join([*prefix, "Statement totals", *totals])
    transcripts = iter((visible, "\n".join([*prefix, *totals])))

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return next(transcripts)

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    content = raster_pdf(visible)
    initial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (previous,) = initial.preview.pages
    recovered = await bank_pdf.inspect_scan(content, previous, has_printed_rows=False)
    assert recovered.observations == previous.observations
    assert [item.raw_value for item in recovered.observations
            if item.source_label == "Totals section"] == [header, "Statement totals"]
    assert [item.raw_value for item in recovered.observations
            if item.source_label == "Scanned transaction row"] == detail
    assert [item.raw_value for item in recovered.observations
            if item.source_label == "Reported aggregate row"] == totals


@pytest.mark.parametrize("unplaced_match", ["missing", "ambiguous", "direction", "aggregate"])
async def test_retry_keeps_detail_without_a_unique_current_position_unresolved(
    monkeypatch: pytest.MonkeyPatch, unplaced_match: str,
) -> None:
    first = "2026-02-02    Birch Books           +90.00    490.00"
    unplaced = "2026-02-03    North Dep0t           -90.00    400.00"
    total = "2026-04-30    Payments received     +90.00    490.00"
    prefix = ["Summary of transactions", "Transaction details", first]
    footer = ["Statement totals", total]
    visible = "\n".join([*prefix, unplaced, *footer])
    latest_details = {
        "missing": [],
        "ambiguous": [unplaced.replace("Dep0t", name) for name in ("Depot", "Depat")],
        "direction": [unplaced.replace("Dep0t", "Depot").replace("-90.00", "+90.00")],
        "aggregate": [],
    }[unplaced_match]
    latest_footer = [*footer, unplaced.replace("North Dep0t", "Payments sent")] if (
        unplaced_match == "aggregate"
    ) else footer
    transcripts = iter((
        "\n".join([*prefix, *footer]),
        "\n".join([*prefix, unplaced, total]),
        "\n".join([*prefix, *latest_details, *latest_footer]),
    ))

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return next(transcripts)

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    content = raster_pdf(visible)
    initial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = initial.preview.pages
    weaker = await bank_pdf.inspect_scan(content, page, has_printed_rows=False)
    recovered = await bank_pdf.inspect_scan(content, weaker, has_printed_rows=False)
    (unresolved,) = [
        item for item in weaker.observations
        if item.source_label == "Unresolved transaction-shaped line"
    ]
    assert unresolved.raw_value == unplaced and unresolved.source_location.row == 4
    assert unresolved in recovered.observations
    model = bank_pdf.PdfModelPage.model_validate({"rows": [
        {"transaction_date": "2026-02-02", "money_in": "90.00", "balance_after": "490.00"},
        *[{"transaction_date": "2026-02-03", "money_out": "90.00", "balance_after": "400.00"}
          for _ in latest_details],
    ]}).candidates(1)
    assert not bank_pdf.allows_suggested_rows(initial.preview, recovered, [], model)
    reviewed = bank_pdf.progress([recovered], has_rows=False)
    statement = bank_pdf.review_pages(reviewed, bank_pdf.reported_statement([recovered], []))
    assert any(
        item.code == "BANK_PDF_PAGE_UNRESOLVED_ROW" and item.location == unresolved.source_location
        for item in statement.diagnostics
    )


@pytest.mark.parametrize(
    "reading", ["full", "full-provider", "identical-provider", "ambiguous", "descending"],
)
def test_mixed_source_plan_validates_distinct_occurrences_in_statement_order(reading: str) -> None:
    credit = "2026-02-02    First credit     +90.00    490.00"
    debit = "2026-02-02    Debit receipt    -90.00    400.00"
    repeat = "2026-02-02    Other credit     +90.00    490.00"
    final = "2026-02-02    Final credit     +20.00    420.00"
    cash_in = "2026-02-02    Cash payment     +50.00    450.00"
    cash_out = "2026-02-02    Cash refund      -50.00    400.00"

    def candidates(*lines: str) -> list[bank_pdf.BankCandidateRead]:
        rows = []
        for line in lines:
            day, description, amount, balance = line.split("    ")
            amount = amount.strip()
            direction = "money_out" if amount.startswith("-") else "money_in"
            rows.append({
                "transaction_date": day,
                "description": description.strip(),
                direction: amount[1:],
                "balance_after": balance,
            })
        return bank_pdf.PdfModelPage.model_validate({"rows": rows}).candidates(1)

    if reading == "full":
        printed, suggested = candidates(credit, debit), candidates(repeat)
        lines = [credit, debit, repeat]
        expected = [*printed, *suggested]
    elif reading in {"full-provider", "identical-provider"}:
        printed = candidates(debit, credit)
        lines = [repeat if reading == "full-provider" else credit, debit, credit]
        transcribed = candidates(*lines)
        suggested = bank_pdf.additional_rows(printed, transcribed)
        assert suggested == [transcribed[0 if reading == "full-provider" else 2]]
        expected = [*suggested, *printed]
    elif reading == "ambiguous":
        # Two placements return to the same balance. The incomplete read has
        # no selectable anchors to show which occurrence surrounds the pair.
        printed, suggested = candidates(credit, debit, final), candidates(cash_in, cash_out)
        lines = [cash_in, cash_out]
        expected = None
    else:
        printed, suggested = candidates(final, credit), candidates(debit)
        lines = [debit, credit]
        expected = [printed[0], *suggested, printed[1]]

    original = bank_pdf.BankPdfPageRead(
        page_number=1, source_location=bank_pdf.location(1), status="PENDING", failure=None,
        observations=[], suggestions=[], attempt=None,
    )
    page = bank_pdf._scan_reading(original, "\n".join(lines), has_printed_rows=True)
    preview = bank_pdf.progress([page], has_rows=True)
    assert bank_pdf.suggested_page_rows(preview, page, printed, suggested) == expected


@pytest.mark.parametrize("repeat_totals_row", [False, True])
async def test_retry_recovers_a_distinct_printed_transaction_section(
    monkeypatch: pytest.MonkeyPatch, repeat_totals_row: bool,
) -> None:
    detail = "2026-04-30    Payments received     +90.00    490.00"
    total = detail if repeat_totals_row else "2026-04-30    Payments sent    -10.00   480.00"
    prefix = ["Summary of transactions", total]
    visible = "\n".join([*prefix, "Transaction details", detail])
    # A partial reading can hide the detail heading, or the whole detail
    # section. Even the same row text in two sections has separate anchors.
    partial = "\n".join(prefix if repeat_totals_row else [*prefix, detail])
    transcripts = iter((partial, visible))

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return next(transcripts)

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    content = raster_pdf(visible)
    initial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (previous,) = initial.preview.pages
    recovered = await bank_pdf.inspect_scan(content, previous, has_printed_rows=False)
    assert [item.raw_value for item in recovered.observations
            if item.source_label == "Scanned transaction row"] == [detail]
    assert [item.raw_value for item in recovered.observations
            if item.source_label == "Reported aggregate row"] == [total]


async def test_recovered_currency_preserves_a_conflicting_readable_currency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = raster_pdf("Currency: EUR\nValuta: USD")
    transcripts = iter(("Currency: E UR\nValuta: USD", "Currency: EUR\nValuta: USD"))

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return next(transcripts)

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    initial = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (previous,) = initial.preview.pages
    recovered = await bank_pdf.inspect_scan(content, previous, has_printed_rows=False)
    assert [item.raw_value for item in recovered.observations] == ["USD", "EUR"]
    reported = bank_pdf.reported_statement([recovered], [])
    assert reported.currency is None
    assert [item.code for item in reported.diagnostics] == ["BANK_PDF_REPORTED_CURRENCY"]


def test_explicit_currency_conflicts_with_euro_amount_evidence() -> None:
    content = _pdf_page("<p>Opening balance: EUR 400.00</p><p>Currency: USD</p>")
    (reported,) = bank_pdf.extract(content).statements
    assert reported.currency is None
    assert "BANK_PDF_REPORTED_CURRENCY" in {item.code for item in reported.diagnostics}


def test_statement_keeps_dated_total_counterparties_and_observes_totals_section() -> None:
    content = _pdf_page(
        _ACCOUNT + _PERIOD + "<p>Opening balance: EUR 400.00</p>"
        + _table(
            "<tr><td>2026-02-02</td><td>Oak Library</td><td></td>"
            "<td>90.00</td><td></td><td>490.00</td></tr>"
            "<tr><td>2026-03-03</td><td>Total</td><td></td>"
            "<td>20.00</td><td></td><td>510.00</td></tr>"
            "<tr><td>2026-03-04</td><td>Total</td><td></td>"
            "<td></td><td>20.00</td><td>490.00</td></tr>"
        )
        + "<h2>Statement totals</h2>"
        + _table(
            "<tr><td>2026-04-30</td><td>Payments received</td><td></td>"
            "<td>110.00</td><td></td><td>510.00</td></tr>"
        )
        + "<p>Closing balance: EUR 490.00</p>"
    )
    parsed = bank_pdf.extract(content)
    (page,) = parsed.preview.pages
    (statement,) = parsed.statements
    assert page.status == "TEXT_EXTRACTED" and statement.extraction_complete
    assert [(row.description, row.amount) for row in statement.candidates] == [
        ("Oak Library", Decimal("90")), ("Total", Decimal("20")), ("Total", Decimal("-20")),
    ]
    assert [item.raw_value.split()[0] for item in page.observations
            if item.source_label == "Reported aggregate row"] == ["2026-04-30"]


@pytest.mark.parametrize("heading", [True, False])
async def test_scanned_date_evidence_preserves_each_printed_meaning(
    monkeypatch: pytest.MonkeyPatch, heading: bool
) -> None:
    if heading:
        visible = (
            "Booking date  Value date  Date         Description          "
            "Money in  Money out  Balance\n"
            "2026-05-03    2026-05-02  2026-05-01   Willow Studio        "
            "25.00                425.00"
        )
        printed_dates = {
            "booking_date": "2026-05-03",
            "value_date": "2026-05-02",
            "transaction_date": "2026-05-01",
        }
    else:
        visible = "2026-05-01   Willow Studio   +25.00   425.00"
        printed_dates = {"transaction_date": "2026-05-01"}

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return visible

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    content = raster_pdf(visible)
    result = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = result.preview.pages
    model_row = {**printed_dates, "money_in": "25.00", "balance_after": "425.00"}
    faithful = bank_pdf.PdfModelPage.model_validate({"rows": [model_row]}).candidates(1)
    assert bank_pdf.allows_suggested_rows(result.preview, page, [], faithful)
    model_row["booking_date"] = model_row.pop("transaction_date")
    relabelled = bank_pdf.PdfModelPage.model_validate({"rows": [model_row]}).candidates(1)
    assert not bank_pdf.allows_suggested_rows(result.preview, page, [], relabelled)


@pytest.mark.parametrize(("footer", "complete"), [("Page 1", True), ("Pagina 2", False)])
def test_standalone_printed_page_index_is_checked_without_requiring_total(
    footer: str, complete: bool
) -> None:
    parsed = bank_pdf.extract(complete_text_pdf(footer=footer))
    (page,) = parsed.preview.pages
    assert page.status == "TEXT_EXTRACTED"
    (anchor,) = [item for item in page.observations if item.source_label == "Page"]
    assert anchor.raw_value == footer
    assert anchor.source_location.page == 1 and anchor.source_location.row is not None
    (statement,) = parsed.statements
    assert statement.extraction_complete is complete
    if not complete:
        (diagnostic,) = statement.diagnostics
        assert diagnostic.code == "BANK_PDF_PAGE_COUNT"
        assert diagnostic.location == anchor.source_location


@pytest.mark.parametrize(("footer", "complete"), [("Page 1 of 1", True), ("Page 1 of 2", False)])
def test_left_footer_aligned_by_layout_text_stays_outside_transaction(
    footer: str, complete: bool,
) -> None:
    content = _pdf_page(
        """<style>@page { margin:20mm; }
          th, td { padding:6pt 4pt; white-space:nowrap; }
          td:nth-child(n+4), th:nth-child(n+4) { text-align:right; }
        </style>"""
        + _ACCOUNT + _PERIOD
        + """<table><col style="width:30%"><col style="width:16%"><col style="width:14%">
          <col style="width:12%"><col style="width:13%"><col style="width:15%">
          <tr><th>Counterparty</th><th>Date</th><th>Type</th><th>Money in</th>
          <th>Money out</th><th>Balance</th></tr>
          <tr><td>Harbor Books</td><td>2026-02-08</td><td>Transfer</td>
          <td>27.00</td><td></td><td>117.00</td></tr></table>"""
        + f'<footer style="border-top:1px solid #555">{footer}</footer>',
    )
    original = PdfReader(io.BytesIO(content)).pages[0]
    printed_lines = original.extract_text(extraction_mode="layout").splitlines()
    assert printed_lines[-2].startswith("Harbor Books") and printed_lines[-1] == footer
    parsed = bank_pdf.extract(content)
    (statement,) = parsed.statements
    (payment,) = statement.candidates
    assert payment.description == "Harbor Books" and payment.amount == Decimal(27)
    assert statement.extraction_complete is complete
    (declaration,) = [
        item for item in parsed.preview.pages[0].observations if item.source_label == "Page"
    ]
    assert declaration.raw_value == footer
    assert declaration.source_location.row == len(printed_lines)
    assert [
        item.location for item in statement.diagnostics if item.code == "BANK_PDF_PAGE_COUNT"
    ] == ([] if complete else [declaration.source_location])


def compact_pagination_pdf(
    footer: str, *, rule: str = "border-top:1px solid #555", separator: str = "",
    repeated_name: str = "",
) -> bytes:
    rows = (
        f"<tr><td>Harbor Books{repeated_name}</td><td>2026-02-08</td><td>Transfer</td>"
        "<td>27.00</td><td>—</td><td>117.00</td><td>T-001</td></tr>"
    )
    if repeated_name:
        rows += (
            f"<tr><td>Harbor Books{repeated_name}</td><td>2026-02-09</td><td>Transfer</td>"
            "<td>4.00</td><td>—</td><td>121.00</td><td>T-002</td></tr>"
        )
    return _pdf_page(
        """<style>
          @page { margin:20mm; }
          th, td { padding:0; line-height:1.1; white-space:nowrap; text-align:left; }
          th:nth-child(n+4) { font-size:8pt; }
          footer { line-height:1.1; }
        </style>
        <div style="display:flex;justify-content:space-between">
          <span>North Star Cooperative</span><span>Page 1</span>
        </div>"""
        + _ACCOUNT + _PERIOD
        + "<p>Currency: EUR</p><p>Opening balance: EUR 90.00</p><p>Total money out: EUR 0.00</p>"
        + ("<p>Closing balance: EUR 121.00</p><p>Total money in: EUR 31.00</p>"
           "<p>Number of transactions: 2</p>" if repeated_name else
           "<p>Closing balance: EUR 117.00</p><p>Total money in: EUR 27.00</p>"
           "<p>Number of transactions: 1</p>")
        + """<table><col style="width:22%"><col style="width:16%"><col style="width:14%">
          <col style="width:12%"><col style="width:13%"><col style="width:12%">
          <col style="width:11%"><tr><th>Counterparty</th><th>Date</th><th>Type</th>
          <th>Money in</th><th>Money out</th><th>Balance</th><th>Reference</th></tr>"""
        + rows + f'</table><footer style="{rule}">{separator}{footer}</footer>',
        heading="",
    )


@pytest.mark.parametrize(("page_total", "last_page", "complete"), [
    (1, False, True), (2, False, False), (2, True, True),
])
@pytest.mark.parametrize("paint", ["clipped fill", "stroke"])
def test_compact_painted_separator_keeps_page_count_outside_transaction(
    page_total: int, last_page: bool, complete: bool, paint: str,
) -> None:
    footer = f"Page 1 of {page_total}"
    if paint == "stroke":
        content = compact_pagination_pdf(footer, rule="", separator="""
            <svg style="display:block;height:1px;width:100%;overflow:visible"
                 viewBox="0 0 100 1" preserveAspectRatio="none">
              <path d="M 0 .5 H 100" fill="none" stroke="#555" stroke-width="1"/>
            </svg>""")
    else:
        content = compact_pagination_pdf(footer)
    if last_page:
        content = _join(content, _pdf_page(
            "<p>No transactions on this page</p><p>Page 2 of 2</p>", heading="",
        ))
    first = PdfReader(io.BytesIO(content)).pages[0]
    original = first.extract_text(extraction_mode="layout").splitlines()
    assert original[-2].startswith("Harbor Books") and original[-1] == footer
    operations = first.get_contents()
    assert operations is not None
    assert {b"m", b"l", *([b"W*", b"f*"] if paint == "clipped fill" else [b"S"])} <= {
        operator for _, operator in operations.operations
    }
    parsed = bank_pdf.extract(content)
    (statement,) = parsed.statements
    page = parsed.preview.pages[0]
    assert page.status == "TEXT_EXTRACTED" and statement.extraction_complete is complete
    (payment,) = statement.candidates
    assert payment.description == "Harbor Books" and payment.amount == Decimal(27)
    assert payment.reference == "T-001" and payment.transaction_date == date(2026, 2, 8)
    assert payment.source_location.row == len(original) - 1
    declarations = [item for item in page.observations if item.source_label == "Page"]
    assert [item.raw_value for item in declarations] == ["Page 1", footer]
    anchor = declarations[-1].source_location
    assert anchor.page == 1 and anchor.row == len(original)
    assert [item.location for item in statement.diagnostics
            if item.code == "BANK_PDF_PAGE_COUNT"] == ([] if complete else [anchor])


@pytest.mark.parametrize("footer", ["Page 1 of 2", "Page 2 of 3"])
def test_compact_footer_without_ownership_evidence_is_preserved_for_review(footer: str) -> None:
    content = compact_pagination_pdf(footer, rule="border-top:1px solid transparent")
    parsed = bank_pdf.extract(content)
    (page,) = parsed.preview.pages
    (statement,) = parsed.statements
    (payment,) = statement.candidates
    assert page.status == "PENDING" and not statement.extraction_complete
    assert payment.description == "Harbor Books"
    (unresolved,) = [item for item in page.observations if item.raw_value == footer]
    assert unresolved.source_label == "Unresolved printed transaction-shaped line"
    assert unresolved.source_location.page == 1
    assert unresolved.source_location.row == (payment.source_location.row or 0) + 1


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
async def test_scan_preserves_the_independently_separated_pagination_anchor() -> None:
    selectable = compact_pagination_pdf("Page 1 of 2", rule="margin-top:22px;font-size:12pt")
    (rendered,) = ai.rasterize_pdf_pages(selectable, [0], max_pixels=4_000_000, render_scale=3.0)
    buffer = io.BytesIO()
    with Image.open(io.BytesIO(rendered)) as image:
        image.convert("RGB").save(buffer, format="PDF", resolution=216.0)
    content = buffer.getvalue()
    parsed = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = parsed.preview.pages
    (statement,) = parsed.statements
    assert not statement.extraction_complete and not statement.candidates
    (footer,) = [item for item in page.observations if item.raw_value == "Page 1 of 2"]
    assert footer.source_label == "Page"
    assert footer.source_location.page == 1 and footer.source_location.row is not None
    assert [item.location for item in statement.diagnostics
            if item.code == "BANK_PDF_PAGE_COUNT"] == [footer.source_location]


@pytest.mark.parametrize(("footer", "complete"), [
    ("Page 1 of 1", True), ("Page 1 of 2", False), ("", True),
])
def test_repeated_page_shaped_continuation_is_matched_to_each_transaction(
    footer: str, complete: bool,
) -> None:
    content = compact_pagination_pdf(
        footer, rule="margin-top:18px", repeated_name="<br>Page 4 of 9",
    )
    original = PdfReader(io.BytesIO(content)).pages[0].extract_text(
        extraction_mode="layout",
    ).splitlines()
    parsed = bank_pdf.extract(content)
    (page,) = parsed.preview.pages
    (statement,) = parsed.statements
    assert page.status == "TEXT_EXTRACTED" and statement.extraction_complete is complete
    assert [(row.description, row.amount, row.reference) for row in statement.candidates] == [
        ("Harbor Books\nPage 4 of 9", Decimal(27), "T-001"),
        ("Harbor Books\nPage 4 of 9", Decimal(4), "T-002"),
    ]
    for payment in statement.candidates:
        row = payment.source_location.row
        assert row is not None and original[row - 1].startswith("Harbor Books")
        assert original[row] == "Page 4 of 9"
        assert payment.date_observations[0].source_location == payment.source_location
    declarations = [item for item in page.observations if item.source_label == "Page"]
    assert [item.raw_value for item in declarations] == ["Page 1", *([footer] if footer else [])]
    count_issues = [item.location for item in statement.diagnostics
                    if item.code == "BANK_PDF_PAGE_COUNT"]
    assert count_issues == ([] if complete else [declarations[-1].source_location])


def test_field_delimiters_do_not_change_narrative_or_date_led_table_rows() -> None:
    lines = [
        "      2026-05-01    Page 4 of 9    +25.00    425.00    Page 6 of 9",
        "Turn to   Page 4 of 9",
        "Turn to     Page 4 of 9",
        "Page 4 of 9   has further information",
        "Page 4 of 9 Holdings",
        "Account holder: Turn to Page 4 of 9",
        "Statement number:     2026  02      Page  1 of 2      BIC: TESTNL2A",
        "First cell          Page 1 of 2   contains information",
        "Generated on: 2026-06-01      Page 1 of 2      Opening balance: EUR 425.00",
        "Type      Page 6 of 9      2026-05-XX    25.00    425.00",
    ]
    assert bank_pdf._statement_lines("\n\n".join(lines)).lines == [
        (1, lines[0]), (3, lines[1]), (5, lines[2]), (7, lines[3]), (9, lines[4]),
        (11, lines[5]), (13, "Statement number:     2026  02"), (13, "Page  1 of 2"),
        (13, "BIC: TESTNL2A"), (15, lines[7]), (17, "Generated on: 2026-06-01"),
        (17, "Page 1 of 2"), (17, "Opening balance: EUR 425.00"), (19, lines[9]),
    ]


def test_missing_ocr_line_positions_keep_overlapping_page_text_unresolved() -> None:
    text = (
        "Counterparty      Date          Type        Money in    Money out    Balance\n"
        "Harbor Books      2026-02-08    Transfer    27.00                    117.00\n"
        "Page 4 of 9\n"
        "Page 1 of 2"
    )
    (page,) = bank_pdf.extract(raster_pdf(text)).preview.pages
    reading = bank_pdf.bank_pdf_ocr.OcrPage(text, {
        1: bank_pdf.bank_pdf_ocr.OcrLine(10, 20, (50, 140, 220, 300, 350, 400, 450, 500)),
        4: bank_pdf.bank_pdf_ocr.OcrLine(100, 20, (500, 540, 565, 595)),
    })
    scanned = bank_pdf._scan_reading(page, reading, has_printed_rows=False)
    assert scanned.status == "PENDING"
    assert [
        (item.source_label, item.raw_value, item.source_location.row)
        for item in scanned.observations if item.raw_value.startswith("Page")
    ] == [
        ("Page", "Page 1 of 2", 4),
        ("Unresolved transaction-shaped line", "Page 4 of 9", 3),
    ]


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize(("dutch", "total_pages", "unused_amount", "name_prefix", "footer"), [
    (False, 1, "", "", ""),
    (False, 2, "", "", ""),
    (False, 1, "-", "", "right"),
    (False, 2, "—", "", "left"),
    (False, 2, "", "Harbor Books", "right"),
    (True, 1, "", "Noorderhaven", "left"),
])
async def test_real_scan_pagination_ignores_page_like_counterparty(
    dutch: bool, total_pages: int, unused_amount: str, name_prefix: str, footer: str,
) -> None:
    selectable = reordered_payment_pdf(
        "NL69TEST0000000001", dutch=dutch, total_pages=total_pages, unused_amount=unused_amount,
        first_name_line=name_prefix, close_footer=footer,
    )
    (rendered,) = ai.rasterize_pdf_pages(
        selectable, [0], max_pixels=4_000_000, render_scale=3.0,
    )
    buffer = io.BytesIO()
    with Image.open(io.BytesIO(rendered)) as image:
        image.convert("RGB").save(buffer, format="PDF", resolution=216.0)
    content = buffer.getvalue()
    initial = bank_pdf.extract(content)
    assert initial.preview.pages[0].status == "PENDING"
    extraction = await bank_pdf.inspect_scans(content, initial)
    (page,) = extraction.preview.pages
    (statement,) = extraction.statements
    assert not statement.extraction_complete and not statement.candidates
    declarations = [item for item in page.observations if item.source_label == "Page"]
    header, last, merchant = (
        ("Pagina 1", f"Pagina 1 van {total_pages}", "Pagina 4 van 9")
        if dutch else ("Page 1", f"Page 1 of {total_pages}", "Page 4 of 9")
    )
    assert [item.raw_value for item in declarations] == [header, last]
    assert all(item.source_location.page == 1 and item.source_location.row for item in declarations)
    (brand,) = [
        item for item in page.observations if item.source_label == "Text beside page number"
    ]
    assert brand.raw_value == "Harborlight Bank"
    assert brand.source_location == declarations[0].source_location
    unresolved = [
        item for item in page.observations
        if item.source_label == "Unresolved transaction-shaped line"
    ]
    assert len(unresolved) == (2 if name_prefix else 1)
    printed_facts = (
        ("08-02-2026", "27,00", "63,00") if dutch else ("2026-02-08", "27.00", "117.00")
    )
    assert all(
        part in unresolved[0].raw_value for part in (name_prefix or merchant, *printed_facts)
    )
    assert merchant in unresolved[-1].raw_value
    pagination_rows = {item.source_location.row for item in declarations}
    assert all(
        item.source_location.row not in pagination_rows for item in unresolved
    )
    assert [
        item.location for item in statement.diagnostics if item.code == "BANK_PDF_PAGE_COUNT"
    ] == ([] if total_pages == 1 else [declarations[1].source_location])


@pytest.mark.parametrize("scanned", [False, True])
@pytest.mark.parametrize("printed_total", [2, 3])
async def test_annual_pdf_keeps_scope_and_pagination_fields_on_the_same_line(
    monkeypatch: pytest.MonkeyPatch, scanned: bool, printed_total: int,
) -> None:
    summary = "Reporting year: 2026 | Annual balance summary | Page 1 of 2"
    detail = f"Page 2 of {printed_total} | 2026 Transaction details | Statement number: SYN-032"
    row = "2026-03-31    Page 4 of 9    Transfer    90.00              490.00"
    visible = (
        f"{summary}\nIBAN: NL69TEST0000000001\nOpening balance: EUR 400.00\n"
        "Total credits: EUR 90.00\nTotal debits: EUR 0.00\nClosing balance: EUR 490.00",
        f"{detail}\n\n"
        f"Date       Counterparty     Type        Money in   Money out   Balance\n{row}",
    )

    async def recognize(_content: bytes, page: int, _deadline: float) -> str:
        return visible[page - 1]

    if scanned:
        monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
        content = raster_pdf(*visible)
        result = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    else:
        content = _join(
            _pdf_page("".join(f"<p>{line}</p>" for line in visible[0].splitlines()), heading=""),
            _pdf_page(f"<p>{detail}</p>" + _table(
                "<tr><td>2026-03-31</td><td>Page 4 of 9</td><td>Transfer</td>"
                "<td>90.00</td><td></td><td>490.00</td></tr>"
            ), heading=""),
        )
        result = bank_pdf.extract(content)

    summary_page, detail_page = result.preview.pages
    assert summary_page.status == "SUMMARY_ONLY"
    assert detail_page.status == ("PENDING" if scanned else "TEXT_EXTRACTED")
    (statement,) = result.statements
    if scanned:
        assert not statement.candidates
        assert any(
            item.source_label == "Scanned transaction row" and item.raw_value == row
            for item in detail_page.observations
        )
    else:
        (candidate,) = statement.candidates
        assert candidate.description == "Page 4 of 9" and candidate.amount == Decimal("90.00")
        assert candidate.source_location.page == 2
    for page, expected in (
        (summary_page, {"Document title": "Annual balance summary", "Page": "Page 1 of 2"}),
        (detail_page, {"Transaction section": "2026 Transaction details",
                       "Page": f"Page 2 of {printed_total}", "Statement number": "SYN-032"}),
    ):
        observed = {item.source_label: item for item in page.observations}
        anchor = observed["Page"].source_location
        assert anchor.page == page.page_number and anchor.row
        for label, raw in expected.items():
            assert observed[label].raw_value == raw and observed[label].source_location == anchor
    count_issues = [item for item in statement.diagnostics if item.code == "BANK_PDF_PAGE_COUNT"]
    assert bool(count_issues) is (printed_total == 3)
    if count_issues:
        assert count_issues[0].location == anchor


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="Local OCR engine is unavailable")
@pytest.mark.parametrize(("banner", "declaration", "brand", "complete"), [
    ("Page 1 of 2             Willows Mutual", "Page 1 of 2", "Willows Mutual", False),
    ("Orchard Ledger | Page 1 of 1", "Page 1 of 1", "Orchard Ledger", True),
    ("Asterhaven Groep           Pagina 1 van 2", "Pagina 1 van 2", "Asterhaven Groep", False),
    ("Pagina 1 van 1 | Eikendal", "Pagina 1 van 1", "Eikendal", True),
])
async def test_real_scan_preserves_page_cell_beside_unlabelled_brand(
    banner: str, declaration: str, brand: str, complete: bool,
) -> None:
    content = raster_pdf(
        "Annual balance summary\nIBAN: NL42TEST1234567890\nReporting year: 2026\n"
        "Opening balance: EUR 400.00\nTotal credits: EUR 90.00\n"
        f"Total debits: EUR 0.00\nClosing balance: EUR 490.00\n{banner}"
    )
    extraction = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = extraction.preview.pages
    (statement,) = extraction.statements
    assert page.status == "SUMMARY_ONLY" and not statement.candidates
    assert statement.extraction_complete is complete
    observed = {item.source_label: item for item in page.observations}
    pagination = observed["Page"]
    assert pagination.raw_value == declaration and pagination.source_location.page == 1
    branded = observed["Text beside page number"]
    assert branded.raw_value == brand and branded.source_location == pagination.source_location
    assert pagination.source_location.row is not None
    assert [
        item.location for item in statement.diagnostics if item.code == "BANK_PDF_PAGE_COUNT"
    ] == ([] if complete else [pagination.source_location])


@pytest.mark.parametrize(("selectable", "reads", "anchors", "contradictions"), [
    (None, ("Page 1", "Page 1 of 2", "Pagina 1"), ("Page 1", "Page 1 of 2"), (1,)),
    (None, ("Page 1 of 2", "Page 1 of 1"), ("Page 1 of 2", "Page 1 of 1"), (0,)),
    (None, ("Page 1", "Page 2"), ("Page 1", "Page 2"), (1,)),
    ("Page 1", ("Pagina 1", "Pagina 1 van 2"), ("Page 1", "Pagina 1 van 2"), (1,)),
    ("Page 1 of 2", ("Page 1", "Page 1 of 1"), ("Page 1 of 2", "Page 1 of 1"), (0,)),
    ("Page 1 of 1", ("Pagina 1", "Pagina 1 van 1"), ("Page 1 of 1",), ()),
    (None, ("Page 1 of 1 | Statement number: SYN-032 | Pagina 1 van 2",),
     ("Page 1 of 1", "Pagina 1 van 2"), (1,)),
    (None, ("Page 1 of 1 | Statement number: SYN-032 | Pagina 1 van 1",),
     ("Page 1 of 1", "Pagina 1 van 1"), ()),
])
async def test_scan_page_numbers_merge_by_index_and_declared_total(
    monkeypatch: pytest.MonkeyPatch,
    selectable: str | None,
    reads: tuple[str, ...],
    anchors: tuple[str, ...],
    contradictions: tuple[int, ...],
) -> None:
    content = (
        _pdf_page(f"<p>{selectable}</p>" + _raster_markup("Unreadable", (680, 45), "width:100%"))
        if selectable else raster_pdf("\n".join(reads))
    )
    transcripts = iter(reads)

    async def recognize(_content: bytes, _page: int, _deadline: float) -> str:
        return next(transcripts)

    monkeypatch.setattr(bank_pdf.bank_pdf_ocr, "recognize_page", recognize)
    extraction = await bank_pdf.inspect_scans(content, bank_pdf.extract(content))
    (page,) = extraction.preview.pages
    for _ in reads[1:]:
        page = await bank_pdf.inspect_scan(content, page, has_printed_rows=False)
    observed = [item for item in page.observations if item.source_label == "Page"]
    assert tuple(item.raw_value for item in observed) == anchors
    assert all(item.source_location.page == 1 and item.source_location.row for item in observed)
    page = page.model_copy(update={"status": "REVIEWED"})
    preview = bank_pdf.progress([page], has_rows=False)
    statement = bank_pdf.review_pages(preview, bank_pdf.reported_statement([page], []))
    assert statement.extraction_complete is not bool(contradictions)
    assert [
        item.location for item in statement.diagnostics if item.code == "BANK_PDF_PAGE_COUNT"
    ] == [observed[index].source_location for index in contradictions]


@pytest.mark.parametrize(
    ("with_text_rows", "in_bottom_margin"), [(False, False), (True, False), (True, True)]
)
def test_image_transaction_keeps_mixed_page_incomplete(
    with_text_rows: bool, in_bottom_margin: bool
) -> None:
    content = hybrid_pdf(with_text_rows=with_text_rows, in_bottom_margin=in_bottom_margin)
    assert "Morning Van" not in PdfReader(io.BytesIO(content)).pages[0].extract_text()
    parsed = bank_pdf.extract(content)
    assert not parsed.preview.summary_only
    assert parsed.preview.completed_pages == 0
    (page,) = parsed.preview.pages
    assert page.status == "PENDING"
    (statement,) = parsed.statements
    assert not statement.extraction_complete
    assert statement.closing_balance == Decimal("467.50" if with_text_rows else "392.00")
    assert [row.description for row in statement.candidates] == (
        ["Birch Books", "Evening Workshop\nNorth Dock"] if with_text_rows else []
    )
    assert all(
        row.source_location.page == 1 and row.source_location.row for row in statement.candidates
    )


def _logo() -> str:
    return _raster_markup("Invented Bank", (300, 150), "width:54px;height:29px")


def test_decorative_raster_logo_allows_selectable_detail_table() -> None:
    content = _pdf_page(
        _logo()
        + _ACCOUNT
        + _PERIOD
        + "<p>Opening balance: EUR 400.00</p>"
        + _table(_CREDIT_DEBIT)
        + "<p>Closing balance: EUR 475.50</p>"
    )
    parsed = bank_pdf.extract(content)
    assert parsed.preview.pages[0].status == "TEXT_EXTRACTED"
    assert parsed.statements[0].extraction_complete
    assert [row.amount for row in parsed.statements[0].candidates] == [
        Decimal("89.75"),
        Decimal("-14.25"),
    ]


def test_missing_rows_with_printed_count_do_not_become_a_summary() -> None:
    parsed = bank_pdf.extract(
        _pdf_page(
            _ACCOUNT + _PERIOD + "<p>Opening balance: EUR 400.00</p>"
            "<p>Closing balance: EUR 400.00</p><p>Number of transactions: 3</p>"
        )
    )
    assert not parsed.preview.summary_only
    assert parsed.preview.pages[0].status == "PENDING"
    (statement,) = parsed.statements
    assert not statement.extraction_complete and not statement.candidates
    assert {issue.code for issue in statement.diagnostics} == {
        "BANK_PDF_PAGE_UNRESOLVED",
        "BANK_PDF_PAGE_ROW_COUNT",
    }


def test_explicit_no_transactions_is_distinct_from_a_blank_page() -> None:
    parsed = bank_pdf.extract(
        _pdf_page(
            _PERIOD + "<p>Opening balance: EUR 400.00</p><p>Closing balance: EUR 400.00</p>"
            "<p>No transactions in this period</p>"
        )
    )
    assert not parsed.preview.summary_only
    assert parsed.preview.pages[0].status == "EMPTY"
    assert parsed.statements[0].candidates == []


def test_explicit_booking_value_and_transaction_dates_remain_distinct() -> None:
    parsed = bank_pdf.extract(
        _pdf_page(
            '<pre style="font-size:7pt">'
            "Booking date   Value date   Transaction date   Description      "
            "Money in   Money out   Balance\n"
            "2026-02-08     2026-02-09   2026-02-07         Birch Books         "
            "17.20                   417.20</pre>"
        )
    )
    (row,) = parsed.statements[0].candidates
    assert row.booking_date == date(2026, 2, 8)
    assert row.value_date == date(2026, 2, 9)
    assert row.transaction_date == date(2026, 2, 7)
    assert [observation.meaning for observation in row.date_observations] == [
        "BOOKING",
        "VALUE",
        "TRANSACTION",
    ]
