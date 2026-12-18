"""Deterministic observation of bank PDF pages and validation of advisory model rows."""

from __future__ import annotations

import io
import re
from bisect import bisect
from collections import Counter, defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from time import monotonic
from typing import Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pypdf import PageObject, PdfReader, Transformation
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, ContentStream, DictionaryObject, StreamObject

from jai.schemas.bank_import import (
    BankCandidateRead,
    BankDateObservation,
    BankEvidenceLocation,
    BankPdfCandidateRead,
    BankPdfObservation,
    BankPdfPageRead,
    BankPdfPageStatus,
    BankPdfPreviewRead,
    BankReviewDiagnostic,
    BankStatementGroupRead,
    ReviewAmount,
    ReviewDate,
    ReviewText,
)
from jai.schemas.company import _validate_currency
from jai.schemas.iban import normalize_iban
from jai.services import bank_pdf_ocr

_DATE = r"(?:\d{4}-\d{2}-\d{2}|\d{2}[./-]\d{2}[./-]\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
_MONEY = re.compile(
    r"(?<![\w.,+−-])(?:[+−-]?(?:EUR|€)[ \u00a0]?|(?:EUR|€)[ \u00a0]?[+−-]?|[+−-]?)"
    r"(?:\d{1,3}(?:[.,'’\u00a0 ]\d{3})+|\d+)[.,]\d{2,3}"
    r"(?:[ \u00a0]?(?:EUR|€))?(?![\w.,])",
    re.I,
)
_PAGE_NUMBER = re.compile(r"(?:page|pagina)\s+(\d{1,9})(?:\s*(?:of|van|/)\s*(\d{1,9}))?", re.I)
_EMPTY_CELL = {"-", "—"}
_FIELD_SEPARATOR = re.compile(r"(?<=\S)(?:\s*+[|;·•]\s*+|[^\S\r\n]{2,}+)")
# A column-sized gap or a printed divider can delimit a page number even
# when the other cells have no recognized label. Short word gaps cannot.
_PAGE_CELL_SEPARATOR = re.compile(r"[|;·•]|[^\S\r\n]{6}")
_OBSERVATION = re.compile(
    r"(?P<label>"
    r"statement period|reporting period|period|periode|reporting year|jaar|"
    r"opening balance|starting balance|beginbalans|beginsaldo|"
    r"closing balance|ending balance|eindbalans|eindsaldo|"
    r"total money in|total money out|total credits|total debits|total incoming|total outgoing|"
    r"totaal bij|totaal af|total transactions|number of transactions|aantal transacties|"
    r"iban|account number|account holder|account(?=\s*:)|rekeningnummer|currency|valuta|"
    r"statement number|afschriftnummer|bic|generated on"
    r")(?:\s*:\s*|\s+)(?P<value>\S.*)",
    re.I,
)
_EMPTY = re.compile(
    r"(?:no (?:booked )?transactions(?: in this (?:statement|period)| on this page)?"
    r"|geen (?:geboekte )?transacties(?: (?:in|op) (?:dit afschrift|deze periode|deze pagina))?)"
    r"[.!]?",
    re.I,
)
_STATEMENT_EMPTY = re.compile(r"this (?:statement|period)|dit afschrift|deze periode", re.I)
_DOCUMENT_LABEL = re.compile(
    r"^(?:\w+\s+){0,4}(?:bank statement|account statement|rekeningafschrift"
    r"|statement of transactions)(?:\s+\d{4})?$",
    re.I,
)
# A heading gives a measure or a grouping rule. The dimension itself is free
# text because banks can group statements by their own products or categories.
_GROUPING = (
    "by", "per", "according to", "for each", "grouped by", "split by", "broken down by",
    "segmented by", "classified by", "naar", "volgens", "voor elk", "voor elke",
    "gegroepeerd per", "gegroepeerd naar", "gegroepeerd op",
    "uitgesplitst per", "uitgesplitst naar", "uitgesplitst op",
    "onderverdeeld per", "onderverdeeld naar", "onderverdeeld op",
)
_HEADING_PREPOSITIONS = (*_GROUPING, "of", "for", "in", "van", "voor", "over")
_QUALIFIER_TEXT = r"[\w(][\w .,'’/&()–—-]*"
_HEADING_QUALIFIER = (
    rf"(?:\s*[:–—]\s*| - | (?=\()| (?:{'|'.join(_HEADING_PREPOSITIONS)}) ){_QUALIFIER_TEXT}"
)
_HEADING_MODIFIERS = r"(?:[\w'’-]+ ){0,4}"
_SUMMARY_MEASURE = (
    rf"{_HEADING_MODIFIERS}(?:annual (?:balance )?summary|jaaroverzicht"
    r"|jaarlijks (?:saldo[- ]?overzicht|balansoverzicht))"
)
_TOTALS_MEASURE = (
    rf"{_HEADING_MODIFIERS}(?:totals|sub[- ]?totals?|summary|summaries|breakdowns?|"
    r"aggregates?|roll[- ]?ups?|(?:jaar|kwartaal|maand|periode|transactie|rekening)?[- ]?"
    r"(?:totalen|sub[- ]?totalen|totaaloverzicht|samenvatting|uitsplitsing))"
)
_QUALIFIED_TOTALS_MEASURE = (
    rf"(?:{_HEADING_MODIFIERS}(?:total|(?:jaar|kwartaal|maand)?totaal)|"
    rf"total (?:credits?|debits?|transactions?|payments?|money in|money out)|"
    r"totaal (?:bij|af|bijschrijvingen|afschrijvingen))"
)
_GROUPABLE_SUBJECT = (
    rf"{_HEADING_MODIFIERS}(?:transactions|payments|movements|credits|debits|activity|"
    r"transacties|betalingen|mutaties|bijschrijvingen|afschrijvingen|(?:transactie)?overzicht)"
)
_SUMMARY_SUBJECT = re.compile(rf"{_SUMMARY_MEASURE}(?:{_HEADING_QUALIFIER})?")
_TOTALS_SUBJECT = re.compile(
    rf"{_TOTALS_MEASURE}(?:{_HEADING_QUALIFIER})?|{_QUALIFIED_TOTALS_MEASURE}{_HEADING_QUALIFIER}"
)
_GROUP_SCOPE_LABEL = r"scope|group|category|selectie|categorie|groep"
_GROUPED_SUBJECT = re.compile(
    rf"(?:{_GROUPABLE_SUBJECT} )?(?:{'|'.join(_GROUPING)}) {_QUALIFIER_TEXT}|"
    rf"(?:{_GROUP_SCOPE_LABEL})\s*:\s*{_QUALIFIER_TEXT}"
)
_GROUPING_PREFIXES = {
    phrase[:match.start()]
    for phrase in _GROUPING
    for match in re.finditer(r" |$", phrase)
}
_QUALIFIER_PREFIXES = _GROUPING_PREFIXES | set(_HEADING_PREPOSITIONS)
_OPEN_QUALIFIER = re.compile(
    r" (" + "|".join(sorted(_QUALIFIER_PREFIXES, key=len, reverse=True)) + r")$"
)
_QUALIFIER_START = re.compile(
    r"^(?:[(:–—-]|(?:" + "|".join(sorted(_QUALIFIER_PREFIXES)) + r"|continued|vervolg)\b)"
)
_HEADING_FRAGMENT = re.compile(
    r"\d{4}|continuation of(?: the)?|vervolg(?: van(?: de| het)?)?|"
    r"annual(?: balance)?|year[- ]end|yearly|quarterly|monthly|period|"
    r"statement of|summary of|transaction|individual|individuele|"
    r"jaarlijks(?: saldo| balans)?|jaar|specificatie van"
)
_HEADING_PREFIX = re.compile(
    r"^(?:\d{4}|continuation of(?: the)?|vervolg(?: van(?: de| het)?)?)(?=[ :()\[\]–—-])"
)
_HEADING_SUFFIX = re.compile(
    r"(?<=[ :()\[\]–—-])(?:(?:(?:for|over|voor|van) )?\d{4}|continued|vervolg)$"
)
_HEADING_PUNCTUATION = " :()[]–—-"
_ANNUAL_TOTALS = re.compile(r"\b(?:annual|year[- ]end|yearly|jaar)")
_AMBIGUOUS_TOTAL_NAMES = {"aggregate", "total", "subtotal", "totaal"}
_DETAIL_LABEL = re.compile(
    r"statement of transactions|transaction appendix|transactieoverzicht|transactiebijlage|"
    r"specificatie van transacties|(?:transaction details|individual transactions|"
    rf"transactiedetails|individuele transacties)(?:{_HEADING_QUALIFIER})?"
)
_TRANSACTION_TYPE = (
    r"(?:(?:bank|sepa) )?transfer|(?:card|direct debit|cash) payment|card|direct debit|"
    r"card purchase|cash withdrawal|overschrijving|incasso|kaartbetaling|pinbetaling"
)
_PRINTED_TRANSACTION_TYPE = re.compile(_TRANSACTION_TYPE, re.I)
_SCAN_TRANSACTION_TYPE = re.compile(r"\s+(?:" + _TRANSACTION_TYPE + r")$", re.I)
_DOCUMENT_TITLE = "Document title"
_SUMMARY_SECTION = "Totals section"
_DETAIL_SECTION = "Transaction section"
_GROUPED_SECTION = "Unresolved grouped section"
_STATEMENT_TITLE = "Statement title"
_PAGE_ADJACENT_TEXT = "Text beside page number"
_EMPTY_LABEL = "No transactions"
_SCAN_HEADING = "Scanned transaction columns"
_SCAN_ROW = "Scanned transaction row"
_UNRESOLVED_ROW = "Unresolved transaction-shaped line"
_SELECTABLE_UNRESOLVED_ROW = "Unresolved printed transaction-shaped line"
_AGGREGATE_ROW = "Reported aggregate row"
_DATED_MOVEMENT_LABEL = "Printed dated movement label"
_PRINTED_GROUPED_ROW = "Printed row in grouped section"
_ANNUAL_AGGREGATE_ROW = "Reported annual aggregate row"
_ANNUAL_CONTINUATION_ROW = "Unresolved annual-summary continuation row"
_CONFLICTING_SCAN_ROW = "Conflicting scanned transaction columns"
_UNPLACED_AGGREGATE_ROW = "Unresolved placement of reported aggregate row"
_UNPLACED_ROWS = {_UNRESOLVED_ROW, _UNPLACED_AGGREGATE_ROW}
_BLOCKING_ROWS = _UNPLACED_ROWS | {
    _ANNUAL_CONTINUATION_ROW, _CONFLICTING_SCAN_ROW, _SELECTABLE_UNRESOLVED_ROW,
}
_SCAN_ROW_LABELS = {_SCAN_ROW, _AGGREGATE_ROW} | _UNPLACED_ROWS
_SUMMARY_SCOPES = {_DOCUMENT_TITLE, _SUMMARY_SECTION}
_SCAN_SCOPES = _SUMMARY_SCOPES | {_DETAIL_SECTION, _GROUPED_SECTION}
_SCAN_TABLE = _SCAN_ROW_LABELS | _SCAN_SCOPES | {_SCAN_HEADING}
_SCANNED_CURRENCY = "Scanned currency"
_SCANNED_PREFIX = "Scanned "
_SCAN_SECONDS = 45.0
_RETRY_SCAN_SECONDS = 8.0
_COLUMNS = (
    ("booking", r"booking date|booked date|boekdatum"),
    ("value", r"value date|valutadatum"),
    ("transaction", r"transaction date|transactiedatum|date|datum"),
    ("description", r"counterparty(?: name)?|description|tegenpartij|omschrijving|name"),
    ("type", r"transaction type|type|soort"),
    ("in", r"money in|amount in|paid in|credit(?: amount)?|bij"),
    ("out", r"money out|amount out|paid out|debit(?: amount)?|af"),
    ("balance", r"balance after|running balance|balance|saldo"),
    ("reference", r"(?:payment )?reference|kenmerk|referentie"),
)
_COLUMN_HEADER = re.compile(
    r"\b(?:" + "|".join(f"(?P<{key}>{labels})" for key, labels in _COLUMNS) + r")\b", re.I
)
_DONE: frozenset[BankPdfPageStatus] = frozenset(
    {"TEXT_EXTRACTED", "SUMMARY_ONLY", "EMPTY", "REVIEWED"}
)
_OPENING = {"opening balance", "starting balance", "beginbalans", "beginsaldo"}
_CLOSING = {"closing balance", "ending balance", "eindbalans", "eindsaldo"}
_PERIOD = {"statement period", "reporting period", "period", "periode", "reporting year", "jaar"}
_IN = {"total money in", "total credits", "total incoming", "totaal bij"}
_OUT = {"total money out", "total debits", "total outgoing", "totaal af"}
_COUNT = {"total transactions", "number of transactions", "aantal transacties"}
_ACCOUNT = {"iban", "account", "account number", "rekeningnummer"}
_CURRENCY = {"currency", "valuta"}
_CONTEXT_LABELS = {
    "account": _ACCOUNT, "currency": _CURRENCY, "period": _PERIOD, "opening": _OPENING,
    "closing": _CLOSING, "in": _IN, "out": _OUT, "count": _COUNT,
}
_CONTEXT_ROLES = {label: role for role, labels in _CONTEXT_LABELS.items() for label in labels}
_REPORTED_CONTEXT_CODES = {
    f"BANK_PDF_REPORTED_{role.upper()}"
    for role in ("account", "currency", "period", "opening", "closing")
}
_AGGREGATE_DESCRIPTION = re.compile(
    r"(?:aggregate|total|subtotal)(?:\s+(?:credits?|debits?|money in|money out|"
    r"incoming|outgoing|deposits?|withdrawals?))?|"
    r"totaal(?:\s+(?:bij|af|bijschrijvingen|afschrijvingen))?|"
    r"(?:(?:annual|period) )?(?:balance )?summary|jaaroverzicht|"
    r"opening balance|closing balance|beginsaldo|eindsaldo",
    re.I,
)
_SUMMARY_MOVEMENT = re.compile(
    r"credits?|debits?|money (?:in|out)|payments (?:received|sent)|"
    r"bij|af|bijschrijvingen|afschrijvingen|(?:ontvangen|verzonden|inkomende|uitgaande) betalingen|"
    r"betalingen (?:ontvangen|verzonden)",
    re.I,
)
_NAMED_AMOUNT = re.compile(r"[^\W\d_][\w .'’&()/–-]*\s*:?\s*")
_ROW_DATE_SHAPE = r"(?:" + _DATE + r"\b|\d{1,4}[-./]\d{1,2}[-./]\S+)"
_ROW_DATE_HINT = re.compile(r"^\s*" + _ROW_DATE_SHAPE)
_ROW_DATE_CELL = re.compile(r"(?<!\S)" + _ROW_DATE_SHAPE + r"(?=\s)")
_SCAN_DECIMAL_SPACE = re.compile(r"(?<=\d) (?=[.,]\d{2,3}\b)|(?<=\d[.,]) (?=\d{2,3}\b)")
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "maa": 3,
    "mrt": 3,
    "apr": 4,
    "may": 5,
    "mei": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "okt": 10,
    "nov": 11,
    "dec": 12,
}
_TEXT_ERRORS = (PyPdfError, ValueError, TypeError, KeyError, IndexError, OverflowError, OSError)
type _DateMeaning = Literal["BOOKING", "VALUE", "TRANSACTION"]
_DATE_MEANINGS: dict[str, _DateMeaning] = {
    "booking": "BOOKING", "value": "VALUE", "transaction": "TRANSACTION",
}


@dataclass(frozen=True)
class PdfExtraction:
    preview: BankPdfPreviewRead
    statements: list[BankStatementGroupRead]
    diagnostics: list[BankReviewDiagnostic]
    scanned_pages: frozenset[int] = frozenset()


@dataclass(frozen=True)
class _Column:
    key: str
    label: str
    start: int
    end: int


@dataclass(frozen=True)
class _ScanRow:
    dates: frozenset[tuple[_DateMeaning, date]]
    amount: Decimal
    balance: Decimal
    signed: bool
    explicit_dates: bool
    description: str
    detailed: bool

    def supports(self, row: BankCandidateRead) -> bool:
        dates = {(item.meaning, item.observed_date) for item in row.date_observations}
        return (
            dates == self.dates
            and row.amount is not None
            and (row.amount if self.signed else abs(row.amount)) == self.amount
            and row.balance_after == self.balance
        )


def location(page: int, row: int | None = None) -> BankEvidenceLocation:
    return BankEvidenceLocation(kind="PAGE", page=page, row=row)


def issue(
    code: str, message: str, source_location: BankEvidenceLocation | None = None
) -> BankReviewDiagnostic:
    return BankReviewDiagnostic(
        code=code, severity="BLOCKING", message=message, location=source_location
    )


def _safe_value(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in value).strip()


def _is_statement_field(line: str, start: int, end: int) -> bool:
    if (
        _PAGE_NUMBER.fullmatch(line, start, end)
        or _OBSERVATION.fullmatch(line, start, end)
        or _EMPTY.fullmatch(line, start, end)
    ):
        return True
    if end - start > 1000:
        return False
    raw = line[start:end]
    if _heading_data(raw):
        return False
    subject = _heading_subject(raw)
    return (_section_label(subject) or _unfinished_scope(subject, raw)) is not None


def _has_dated_balance_fields(field: str) -> bool:
    # A row can place its description (or another column) before its date.
    # Require an unlabelled date followed by adjacent movement and balance
    # figures. Labelled metadata, including dates, remains independently split.
    if _OBSERVATION.fullmatch(field):
        return False
    reading = _SCAN_DECIMAL_SPACE.sub("", field)
    if (printed_date := _ROW_DATE_CELL.search(reading)) is None:
        return False
    figures = list(_MONEY.finditer(reading, printed_date.end()))
    return any(
        reading[movement.end():balance.start()].isspace()
        and _printed_amount(movement.group()) is not None
        and _printed_amount(balance.group()) is not None
        for movement, balance in zip(figures, figures[1:], strict=False)
    )


def _statement_fields(line: str) -> Sequence[str]:
    plain = _safe_value(line.replace("\t", "  "))
    if _ROW_DATE_HINT.match(plain):
        return (line,)
    gaps = [(0, 0), *(gap.span() for gap in _FIELD_SEPARATOR.finditer(plain))]
    if len(gaps) == 1:
        return (line,)
    page_boundaries = {
        start for start, end in gaps[1:] if _PAGE_CELL_SEPARATOR.search(plain, start, end)
    }
    fields: deque[str] = deque()
    end = len(plain)
    next_gap = (end, end)
    known_count = 0
    has_page = False
    has_page_cell = False
    has_unrecognized = False
    # Treat each gap as a possible boundary. Working back from the right
    # keeps gaps within a field's label or value unless the suffix itself
    # forms a field. An unfamiliar cell can adjoin recognizable pagination
    # and header fields. Leave its content available to the usual parser.
    for gap_start, field_start in reversed(gaps):
        cell_end, next_cell_start = next_gap
        next_gap = (gap_start, field_start)
        field_end = end
        if not _is_statement_field(plain, field_start, end):
            if cell_end >= end or not _is_statement_field(plain, field_start, cell_end):
                continue
            field_end = cell_end
            fields.appendleft(plain[next_cell_start:end])
            has_unrecognized = True
        raw = plain[field_start:field_end]
        fields.appendleft(raw)
        end = gap_start
        known_count += 1
        if _PAGE_NUMBER.fullmatch(raw):
            has_page = True
            has_page_cell |= (
                (gap_start == 0 or gap_start in page_boundaries)
                and (field_end == len(plain) or field_end in page_boundaries)
            )
    if end:
        fields.appendleft(plain[:end])
        has_unrecognized = True
    if has_page_cell or (known_count > 1 and (not has_unrecognized or has_page)):
        # Preserve the original columns when a page-like cell belongs to a
        # transaction. OCR uses the same rule even when the row needs review.
        if has_page and has_unrecognized and any(
            _has_dated_balance_fields(field) for field in fields
        ):
            return (line,)
        return tuple(fields)
    return (line,)


@dataclass
class _StatementLayout:
    lines: list[tuple[int, str]]
    # Physical lines whose page-like text belongs to a transaction, keyed to
    # the first physical line of that transaction. Uncertain ownership keeps
    # the original line unresolved.
    table_rows: dict[int, int | None]


@dataclass(frozen=True)
class _PrintedSpan:
    text: str
    left: float
    baseline: float
    size: float


@dataclass(frozen=True)
class _PrintedPosition:
    order: int
    left: float
    baseline: float
    size: float


def _printed_positions(
    page: PageObject, physical: Sequence[tuple[int, str]],
) -> dict[int, _PrintedPosition]:
    spans: list[_PrintedSpan] = []

    def visit(
        text: str, transform: list[float], matrix: list[float],
        _font: DictionaryObject | None, size: float,
    ) -> None:
        raw = " ".join(text.split())
        if raw and size > 0:
            x, y = matrix[4:6]
            a, b, c, d, e, f = transform
            span = _PrintedSpan(raw, a*x + c*y + e, b*x + d*y + f, abs(d) * size)
            if all(map(isfinite, (span.left, span.baseline, span.size))) and span.size > 0:
                spans.append(span)

    try:
        page.extract_text(orientations=(0,), visitor_text=visit)
    except (*_TEXT_ERRORS, RecursionError):
        return {}
    coordinate_lines: list[list[_PrintedSpan]] = []
    for span in sorted(spans, key=lambda span: (-span.baseline, span.left)):
        # Different fonts in the same row can sit on slightly different baselines.
        if coordinate_lines and coordinate_lines[-1][0].baseline - span.baseline <= 1:
            coordinate_lines[-1].append(span)
        else:
            coordinate_lines.append([span])
    positions: dict[str, list[_PrintedPosition]] = defaultdict(list)
    for order, group in enumerate(coordinate_lines):
        group.sort(key=lambda span: span.left)
        first = group[0]
        key = "".join(word for span in group for word in span.text.split())
        positions[key].append(_PrintedPosition(order, first.left, first.baseline, first.size))
    occurrences: dict[str, list[int]] = defaultdict(list)
    for number, line in physical:
        occurrences["".join(line.split())].append(number)
    # Match repeated lines in reading order. A missing coordinate for one of
    # the occurrences would make the mapping ambiguous for every copy.
    return {
        number: position
        for key, numbers in occurrences.items() if len(numbers) == len(positions.get(key, ()))
        for number, position in zip(numbers, positions[key], strict=True)
    }


@dataclass(frozen=True)
class _PrintedRule:
    left: float
    bottom: float
    right: float
    top: float

    def intersection(self, other: _PrintedRule) -> _PrintedRule | None:
        left, right = max(self.left, other.left), min(self.right, other.right)
        bottom, top = max(self.bottom, other.bottom), min(self.top, other.top)
        return _PrintedRule(left, bottom, right, top) if left < right and bottom <= top else None


def _rectangular_path(points: Sequence[tuple[float, float]]) -> _PrintedRule | None:
    if len(points) in {3, 5} and points[0] == points[-1]:
        points = points[:-1]
    if len(points) not in {2, 4}:
        return None
    x, y = zip(*points, strict=True)
    left, right, bottom, top = min(x), max(x), min(y), max(y)
    if left == right or not all(map(isfinite, (left, bottom, right, top))):
        return None
    if (len(points) == 2 and bottom == top) or (
        len(set(points)) == 4 and all(x in {left, right} and y in {bottom, top} for x, y in points)
        and all(
            a[0] == b[0] or a[1] == b[1]
            for a, b in zip(points, (*points[1:], points[0]), strict=True)
        )
    ):
        return _PrintedRule(left, bottom, right, top)
    return None


@dataclass(frozen=True)
class _RuleGraphics:
    clip: _PrintedRule
    transform: Transformation = Transformation()
    # Darkness here only identifies visibly painted, non-white paths.
    fill: bool = True
    stroke: bool = True
    fill_alpha: float = 1.0
    stroke_alpha: float = 1.0


def _printed_rules(page: PageObject) -> list[_PrintedRule] | None:
    """Read simple horizontal paint and intersect it with rectangular clips."""
    rules: list[_PrintedRule] = []
    try:
        stream = page.get_contents()
        if stream is None:
            return rules
        operations = stream.operations
        if len(operations) > 50_000:
            return None
        resources = page.get("/Resources", DictionaryObject()).get_object()
        state = _RuleGraphics(_PrintedRule(*map(float, page.cropbox)))
        stack: list[_RuleGraphics] = []
        path: list[list[tuple[float, float]] | None] = []
        clipping = False
        for operands, operator in operations:
            match operator:
                case b"q":
                    stack.append(state)
                case b"Q":
                    state = stack.pop()
                case b"cm":
                    a, b, c, d, e, f = map(float, operands)
                    transform = Transformation((a, b, c, d, e, f)).transform(state.transform)
                    state = replace(state, transform=transform)
                case b"Do":
                    # A form can apply its own clip and paint a rule.
                    if resources["/XObject"][operands[0]].get("/Subtype") == "/Form":
                        return None
                case b"gs":
                    parameters = resources["/ExtGState"][operands[0]]
                    if "/SMask" in parameters and parameters["/SMask"] != "/None":
                        return None
                    state = replace(
                        state,
                        fill_alpha=float(parameters.get("/ca", state.fill_alpha)),
                        stroke_alpha=float(parameters.get("/CA", state.stroke_alpha)),
                    )
                case b"g" | b"rg" | b"k" | b"cs" | b"sc" | b"scn":
                    state = replace(state, fill=_dark_rule_color(operator, operands))
                case b"G" | b"RG" | b"K" | b"CS" | b"SC" | b"SCN":
                    state = replace(state, stroke=_dark_rule_color(operator, operands))
                case b"m" | b"l":
                    x, y = map(float, operands)
                    point = state.transform.apply_on((x, y))
                    if operator == b"m":
                        path.append([point])
                    elif (subpath := path[-1]) is not None:
                        subpath.append(point)
                case b"re":
                    x, y, width, height = map(float, operands)
                    path.append([state.transform.apply_on(point) for point in (
                        (x, y), (x + width, y), (x + width, y + height), (x, y + height),
                    )])
                case b"c" | b"v" | b"y":
                    path[-1] = None
                case b"h":
                    if (closed := path[-1]) is not None and closed[-1] != closed[0]:
                        closed.append(closed[0])
                case b"W" | b"W*":
                    clipping = True
                case b"S" | b"s" | b"f" | b"F" | b"f*" | b"B" | b"B*" | b"b" | b"b*" | b"n":
                    bounds = [
                        None if points is None else _rectangular_path(points) for points in path
                    ]
                    if clipping:
                        if len(bounds) != 1 or bounds[0] is None:
                            return None
                        clip = bounds[0].intersection(state.clip)
                        state = replace(state, clip=clip or _PrintedRule(0, 0, 0, 0))
                    if operator != b"n":
                        _painted_rules(rules, bounds, state, operator)
                    path.clear()
                    clipping = False
        return rules
    except (*_TEXT_ERRORS, AttributeError, RecursionError):
        return None


def _dark_rule_color(operator: bytes, operands: Sequence[object]) -> bool:
    if operator.lower() in {b"g", b"rg"}:
        return any(float(str(value)) < 0.9 for value in operands)
    if operator.lower() == b"k":
        return any(float(str(value)) > 0.1 for value in operands)
    return False


def _painted_rules(
    rules: list[_PrintedRule], bounds: Sequence[_PrintedRule | None],
    state: _RuleGraphics, operator: bytes,
) -> None:
    if operator.lower() in {b"s", b"b", b"b*"} and state.stroke and state.stroke_alpha >= 0.5:
        for shape in bounds:
            if shape is not None and shape.top == shape.bottom:
                if visible := shape.intersection(state.clip):
                    rules.append(visible)
    if operator.lower() == b"s" or not state.fill or state.fill_alpha < 0.5:
        return
    shapes = [shape for shape in bounds if shape is not None and shape.top > shape.bottom]
    if len(shapes) != len(bounds) or len(shapes) not in {1, 2}:
        return
    # A rectangular border can be painted as an even-odd ring clipped to a
    # single side. That side is visible when the clip misses the hollow centre.
    outer = max(shapes, key=lambda shape: (shape.right - shape.left) * (shape.top - shape.bottom))
    painted = outer.intersection(state.clip)
    if painted is None:
        return
    if len(shapes) == 2:
        inner = next(shape for shape in shapes if shape is not outer)
        hole = inner.intersection(painted)
        if not operator.endswith(b"*") or inner.intersection(outer) != inner or (
            hole is not None and hole.top > hole.bottom
        ):
            return
    rules.append(painted)


def _same_printed_cell(
    line: str, page: int, previous: _PrintedPosition | None, current: _PrintedPosition | None,
    rules: Sequence[_PrintedRule] | None, *, description_first: bool,
) -> bool | None:
    if previous is None or current is None or current.order != previous.order + 1:
        return None
    size = max(current.size, previous.size)
    if description_first and abs(current.left - previous.left) > size / 4:
        return False
    distance = previous.baseline - current.baseline
    if distance <= 0:
        return None
    if distance > 1.35 * size:
        return False
    if rules is None:
        return None
    if any(
        current.baseline < rule.bottom <= rule.top < previous.baseline
        and rule.left <= previous.left + size
        and rule.right >= current.left + size * 4
        and rule.top - rule.bottom < size / 2
        for rule in rules
    ):
        return False
    # A declaration for this page can be typeset exactly like a cell wrap.
    # Without a separating mark, keep that evidence open for review.
    printed = _printed_page_number(_safe_value(line))
    return None if printed is None or printed[0] == page else True


def _statement_lines(
    text: str, previous_heading: list[_Column] | None = None, *,
    original: PageObject | None = None, page: int = 0,
    ocr_positions: dict[int, bank_pdf_ocr.OcrLine] | None = None,
) -> _StatementLayout:
    physical = [(number, line) for number, line in enumerate(text.splitlines(), 1) if line.strip()]
    lines: list[tuple[int, str]] = []
    table_rows: dict[int, int | None] = {}
    positioned_wraps: dict[int, str] = {}
    positions: dict[int, _PrintedPosition] | None = None
    rules: list[_PrintedRule] | None = None
    heading = previous_heading or []
    heading_number = 0
    heading_line = ""
    heading_tail = 0
    row_start = 0
    row_end = 0
    for index, (number, line) in enumerate(physical):
        fields = _statement_fields(line)
        has_page = any(_PAGE_NUMBER.fullmatch(_safe_value(field)) for field in fields)
        if number == heading_tail:
            pass
        elif found := _table_heading(_columns(line)):
            heading = found
            heading_number, heading_line = number, line
            row_end = 0
        elif index + 1 < len(physical) and (
            found := _wrapped_heading(line, physical[index + 1][1])
        ):
            heading = found
            heading_number, heading_line = number, line
            heading_tail = physical[index + 1][0]
            row_end = 0
        elif heading and _aligned_transaction(line, heading):
            row_start = row_end = number
            if has_page:
                fields = (line,)
                table_rows[number] = row_start
        elif heading and row_end and number == row_end + 1 and has_page and len(fields) == 1:
            in_description: bool | None
            if ocr_positions is None:
                in_description = bool(_description_continuation(line, heading))
                if in_description and original is not None:
                    if positions is None:
                        positions = _printed_positions(original, physical)
                        rules = _printed_rules(original)
                    in_description = _same_printed_cell(
                        line, page, positions.get(row_end), positions.get(number), rules,
                        description_first=heading[0].key == "description",
                    )
                    if in_description:
                        positioned_wraps[number] = " ".join(line.casefold().split())
            else:
                in_description = _same_ocr_cell(
                    heading, heading_line, ocr_positions.get(heading_number),
                    ocr_positions.get(row_end), ocr_positions.get(number),
                )
            if in_description is None:
                row_start = 0
            if in_description is not False:
                table_rows[number] = row_start or None
                row_end = number
            else:
                row_end = 0
        elif heading and row_end and number == row_end + 1 and not has_page and (
            _description_continuation(line, heading)
        ):
            row_end = number
        else:
            row_end = 0
            if heading and any(
                _section_label(_heading_subject(field)) in _SCAN_SCOPES
                or _unfinished_scope(_heading_subject(field), _safe_value(field))
                for field in fields
            ):
                heading = []
        lines.extend((number, field) for field in fields)
    if positioned_wraps and not any(
        number not in table_rows
        and (printed := _printed_page_number(_safe_value(line))) is not None
        and printed[0] == page and printed[1] is not None and printed[1] >= page
        for number, line in lines
    ):
        # Proximity alone cannot rule out a misnumbered, separately printed
        # declaration. In the absence of independent pagination, require the
        # same continuation pattern on distinct transaction anchors.
        repeated: dict[str, set[int | None]] = defaultdict(set)
        for number, value in positioned_wraps.items():
            repeated[value].add(table_rows[number])
        unresolved: set[int] = set()
        for number, value in positioned_wraps.items():
            anchor = table_rows[number]
            if anchor is not None and (anchor in unresolved or len(repeated[value] - {None}) < 2):
                unresolved.add(anchor)
                table_rows[number] = None
    return _StatementLayout(lines, table_rows)


def _page_cell_rows(lines: Sequence[tuple[int, str]]) -> set[int]:
    counts = Counter(number for number, _ in lines)
    return {
        number for number, field in lines if counts[number] > 1 and _PAGE_NUMBER.fullmatch(field)
    }


def _is_page_adjacent_text(line: str, *, same_row: bool) -> bool:
    return same_row and not (_heading_data(line) or re.search(_DATE, line))


def _printed_page_number(value: str) -> tuple[int, int | None] | None:
    if match := _PAGE_NUMBER.fullmatch(value):
        return int(match[1]), int(match[2]) if match[2] is not None else None
    return None


def _printed_date(value: str) -> date | None:
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        if re.fullmatch(r"\d{2}[./-]\d{2}[./-]\d{4}", value):
            return datetime.strptime(re.sub(r"[./]", "-", value), "%d-%m-%Y").date()
        day, month, year = value.split()
        return date(int(year), _MONTHS[month[:3].casefold()], int(day))
    except (ValueError, KeyError):
        return None


def _printed_amount(value: str) -> Decimal | None:
    match = _MONEY.fullmatch(value.strip())
    if match is None:
        return None
    number = re.sub(r"EUR|€|[ '\u00a0’]", "", match.group(), flags=re.I).replace("−", "-")
    decimal_separator = "." if number.rfind(".") > number.rfind(",") else ","
    whole, fraction = number.rsplit(decimal_separator, 1)
    grouping = {".", ","} - {decimal_separator}
    for separator in grouping:
        if separator in whole:
            if re.fullmatch(r"[+\-]?\d{1,3}(?:" + re.escape(separator) + r"\d{3})+", whole) is None:
                return None
            whole = whole.replace(separator, "")
    if not re.fullmatch(r"[+\-]?\d{1,15}", whole):
        return None
    return Decimal(f"{whole}.{fraction}")


def _columns(line: str) -> list[_Column]:
    return [
        _Column(match.lastgroup, match.group(), match.start(), match.end())
        for match in _COLUMN_HEADER.finditer(line)
        if match.lastgroup is not None
    ]


def _table_heading(found: list[_Column]) -> list[_Column]:
    keys = {column.key for column in found}
    numeric = _numeric_columns(found)
    if (
        {"description", "in", "out", "balance"} <= keys
        and keys.intersection({"booking", "value", "transaction"})
        and len(keys) == len(found)
        and "reference" not in {column.key for column in found[:-1]}
        and numeric[-1].key == "balance"
        and {column.key for column in numeric[:-1]} == {"in", "out"}
    ):
        return found
    return []


def _numeric_columns(heading: list[_Column]) -> list[_Column]:
    return heading[-4:-1] if heading and heading[-1].key == "reference" else heading[-3:]


def _text_columns(heading: list[_Column]) -> list[_Column]:
    return heading[:-4] if heading[-1].key == "reference" else heading[:-3]


def _split_reference(line: str, heading: list[_Column]) -> tuple[str, str | None]:
    if not heading or heading[-1].key != "reference":
        return line, None
    credit, debit, balance = _numeric_columns(heading)
    figures = list(_MONEY.finditer(line, max(0, min(credit.start, debit.start) - 10)))
    for index, figure in enumerate(figures[1:3], 1):
        tail = line[figure.end():].strip()
        if not tail:
            break
        following = figures[index + 1] if index + 1 < len(figures) else None
        if following is None or line[figure.end():following.start()].strip() or (
            figure.start() <= balance.end and following.start() >= heading[-1].start
        ):
            return line[:figure.end()], _safe_value(tail)
    return line, None


def _wrapped_heading(line: str, tail: str) -> list[_Column]:
    # Each numeric column can wrap independently of its neighbors.
    words = list(re.finditer(r"\S+", tail))
    directions = [word for word in words if word.group().casefold() in {"in", "out"}]
    balance_words = [word for word in words if word.group().casefold() in {"balance", "after"}]
    prefixes = list(re.finditer(r"\b(?:money|amount|paid)(?= {2,}|$)", line, re.I))
    if (
        len(prefixes) != len(directions)
        or len(balance_words) > 1
        or len(directions) + len(balance_words) != len(words)
    ):
        return []
    columns = _columns(line)
    for prefix, word in zip(prefixes, directions, strict=True):
        columns.append(
            _Column(
                word.group().casefold(),
                f"{prefix.group()} {word.group()}",
                min(prefix.start(), word.start()),
                max(prefix.end(), word.end()),
            )
        )
    if not balance_words:
        return _table_heading(sorted(columns, key=lambda column: column.start))
    (word,) = balance_words
    if word.group().casefold() == "balance":
        running = re.search(r"\brunning\s*$", line, re.I)
        columns.append(
            _Column(
                "balance",
                f"{running.group().strip()} {word.group()}" if running else word.group(),
                min(running.start(), word.start()) if running else word.start(),
                max(running.end(), word.end()) if running else word.end(),
            )
        )
    else:
        balance = next((column for column in columns if column.key == "balance"), None)
        if balance is None or balance.label.casefold() != "balance":
            return []
        columns.remove(balance)
        columns.append(
            _Column(
                "balance",
                f"{balance.label} {word.group()}",
                balance.start,
                max(balance.end, word.end()),
            )
        )
    return _table_heading(sorted(columns, key=lambda column: column.start))


def _numeric_cells(line: str, columns: list[_Column]) -> tuple[dict[str, str], int] | None:
    """Use balance as the right edge for each row of a proportional-font table."""
    credit, debit, balance = columns
    cells = list(_MONEY.finditer(line, max(0, min(credit.start, debit.start) - 10)))
    if len(cells) not in {2, 3}:
        return None
    if line[cells[-1].end() :].strip():
        return None
    result = {"balance": cells[-1].group().strip()}
    directions = sorted((credit, debit), key=lambda column: column.start)
    numeric_start = cells[0].start()
    if len(cells) == 3:
        result.update(
            {col.key: cell.group().strip() for col, cell in zip(directions, cells[:2], strict=True)}
        )
    else:
        direction, after = cells
        distances = {
            col.key: min(
                abs((after.end() - direction.end()) - (balance.end - col.end)),
                abs((after.start() - direction.start()) - (balance.start - col.start)),
            )
            for col in directions
        }
        if len(set(distances.values())) == 1:
            # Left-aligned headings and right-aligned amounts can make the
            # distance tie when the first monetary column is wider. Align to
            # the final value and use the second monetary column's start.
            aligned_end = direction.end() - after.end() + balance.end
            if aligned_end == directions[1].start:
                return None
            key = directions[int(aligned_end > directions[1].start)].key
        else:
            key = min(distances, key=distances.__getitem__)
        result[key] = direction.group().strip()
        if key == directions[1].key:
            # A placeholder in the earlier, inactive column is still
            # monetary table content. Keep it out of the preceding date/name.
            preceding = re.search(r"(?<=\s\s)\S+(?=\s*$)", line[:numeric_start])
            inactive = directions[0]
            if (
                preceding and preceding.group() in _EMPTY_CELL
                and inactive.start - 3 <= preceding.start() <= inactive.end + 3
            ):
                numeric_start = preceding.start()
    return result, numeric_start


def _text_cells(line: str, columns: list[_Column]) -> dict[str, str]:
    cells = dict.fromkeys((column.key for column in columns), "")
    for chunk in re.finditer(r"\S(?:.*?\S)?(?= {2,}|\s*$)", line):
        column = min(columns, key=lambda item: abs(chunk.start() - item.start))
        cells[column.key] = " ".join(filter(None, (cells[column.key], _safe_value(chunk.group()))))
    return cells


def _aligned_transaction(line: str, heading: list[_Column]) -> bool:
    if not _ROW_DATE_CELL.search(line):
        return False
    line, _ = _split_reference(_SCAN_DECIMAL_SPACE.sub("", line), heading)
    if (numeric := _numeric_cells(line, _numeric_columns(heading))) is None:
        return False
    cells = _text_cells(line[:numeric[1]], _text_columns(heading))
    return any(_ROW_DATE_HINT.match(cells[key]) for key in cells.keys() & _DATE_MEANINGS.keys())


def _description_continuation(line: str, heading: list[_Column]) -> str | None:
    numeric_start = _numeric_columns(heading)[0].start
    if line[numeric_start:].strip():
        return None
    cells = _text_cells(line, _text_columns(heading))
    description = cells.pop("description")
    return description if description and not any(cells.values()) else None


def _same_ocr_cell(
    heading: list[_Column], header_text: str, header: bank_pdf_ocr.OcrLine | None,
    previous: bank_pdf_ocr.OcrLine | None, current: bank_pdf_ocr.OcrLine | None,
) -> bool | None:
    if not (header and current and current.word_lefts):
        return None
    description = next(column for column in heading if column.key == "description")
    for word, left in zip(re.finditer(r"\S+", header_text), header.word_lefts, strict=True):
        if word.start() <= description.start < word.end():
            # Unlike txt, the boxes preserve margins on standalone lines.
            # A name wrap starts under its column and stays within one line
            # of text. A detached footer can be on the next recognized line.
            if abs(current.word_lefts[0] - left) > current.height / 3:
                return False
            if previous is None:
                return None
            return 0 < current.top - previous.top <= 1.6 * max(current.height, previous.height)
    return None


def _candidate(
    line: str, columns: list[_Column], page: int, row_number: int
) -> BankCandidateRead | None:
    line, reference = _split_reference(line, columns)
    numeric_columns = _numeric_columns(columns)
    text_columns = _text_columns(columns)
    numeric_cells = _numeric_cells(line, numeric_columns)
    if numeric_cells is None:
        return None
    numeric, numeric_start = numeric_cells
    cells = _text_cells(line[:numeric_start], text_columns)
    observations = []
    for column in text_columns:
        if column.key not in _DATE_MEANINGS:
            continue
        raw = cells[column.key]
        if not raw or raw in _EMPTY_CELL:
            continue
        observed = _printed_date(raw)
        if observed is None:
            return None
        observations.append(
            BankDateObservation(
                source_label=column.label,
                raw_value=raw,
                meaning=_DATE_MEANINGS[column.key],
                observed_date=observed,
                source_location=location(page, row_number),
            )
        )
    dates = {observation.meaning: observation.observed_date for observation in observations}
    credit = _printed_amount(numeric.get("in", ""))
    debit = _printed_amount(numeric.get("out", ""))
    after = _printed_amount(numeric.get("balance", ""))
    if (
        not observations
        or (credit is not None and credit < 0)
        or (credit is None and debit is None)
        or (bool(credit) and bool(debit))
        or after is None
    ):
        return None
    amount = (credit or Decimal(0)) - abs(debit or Decimal(0))
    return BankCandidateRead(
        id=uuid4(),
        source_location=location(page, row_number),
        date_observations=observations,
        booking_date=dates.get("BOOKING"),
        value_date=dates.get("VALUE"),
        transaction_date=dates.get("TRANSACTION"),
        amount=amount,
        balance_before=None,
        balance_after=after,
        description=cells.get("description") or None,
        reference=reference,
        pdf=BankPdfCandidateRead(
            transaction_type=cells.get("type") or None,
            money_in=numeric.get("in"),
            money_out=numeric.get("out"),
            balance_after=numeric.get("balance"),
        ),
    )


def _image_may_contain_rows(
    page: PageObject, transform: Transformation, *, summary_letterhead: bool
) -> bool:
    # PDF images paint a transformed unit square. Use its visible footprint,
    # not the image's native resolution, so a high-DPI corner logo stays local.
    corners = ((0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.0, 1.0))
    x, y = zip(*(transform.apply_on(point) for point in corners), strict=True)
    crop = page.cropbox
    width, height = float(crop.width), float(crop.height)
    left, right = max(min(x), float(crop.left)), min(max(x), float(crop.right))
    bottom, top = max(min(y), float(crop.bottom)), min(max(y), float(crop.top))
    if right <= left or top <= bottom:
        return False
    mark_width, mark_height = right - left, top - bottom
    # Allow wider letterhead on a page whose selectable content is entirely a
    # balance summary. On transaction pages an equally thin mark can be a row.
    header_mark = (
        mark_width <= width / 5
        and mark_height <= height / 10
        and mark_width <= (7 if summary_letterhead else 3) * mark_height
        and bottom >= float(crop.top) - height / 5
    )
    return not header_mark


def _has_body_image(
    page: PageObject,
    stream: ContentStream,
    resources: DictionaryObject,
    transform: Transformation,
    *,
    summary_letterhead: bool,
    depth: int = 0,
) -> bool:
    # PDF Form XObjects can contain images of their own. Stop conservatively
    # if appearance cannot be verified within the supported nesting depth.
    if depth > 20:
        return True
    transforms: list[Transformation] = []
    for operands, operator in stream.operations:
        match operator:
            case b"q":
                transforms.append(transform)
            case b"Q":
                if not transforms:
                    return True
                transform = transforms.pop()
            case b"cm":
                a, b, c, d, e, f = map(float, operands)
                transform = Transformation((a, b, c, d, e, f)).transform(transform)
            case b"INLINE IMAGE":
                if _image_may_contain_rows(page, transform, summary_letterhead=summary_letterhead):
                    return True
            case b"Do":
                objects = resources["/XObject"]
                if not isinstance(objects, DictionaryObject):
                    return True
                obj = objects[operands[0]]
                if not isinstance(obj, StreamObject):
                    return True
                subtype = obj.get("/Subtype")
                if subtype == "/Image" and _image_may_contain_rows(
                    page, transform, summary_letterhead=summary_letterhead
                ):
                    return True
                if subtype == "/Form":
                    matrix = obj["/Matrix"] if "/Matrix" in obj else None
                    form = transform
                    if isinstance(matrix, ArrayObject):
                        a, b, c, d, e, f = map(float, matrix)
                        form = Transformation((a, b, c, d, e, f)).transform(transform)
                    form_resources = obj["/Resources"] if "/Resources" in obj else resources
                    if not isinstance(form_resources, DictionaryObject) or _has_body_image(
                        page,
                        ContentStream(obj, stream.pdf),
                        form_resources,
                        form,
                        summary_letterhead=summary_letterhead,
                        depth=depth + 1,
                    ):
                        return True
    return False


def _page_has_body_image(page: PageObject | None, *, summary_letterhead: bool) -> bool:
    if page is None:
        return True
    try:
        stream = page.get_contents()
        if stream is None:
            return False
        resources = page["/Resources"]
        return not isinstance(resources, DictionaryObject) or _has_body_image(
            page, stream, resources, Transformation(), summary_letterhead=summary_letterhead
        )
    except (*_TEXT_ERRORS, RecursionError):
        return True


def _page_text(
    text: str, page: int, previous_heading: list[_Column], original: PageObject | None
) -> tuple[BankPdfPageRead, list[BankCandidateRead], list[_Column]]:
    columns = previous_heading
    rows: list[BankCandidateRead] = []
    observations: list[BankPdfObservation] = []
    empty = False
    uncertain = False
    outside_lines = False
    has_table_header = False
    current_section = None
    layout = _statement_lines(text, previous_heading, original=original, page=page)
    nonblank = layout.lines
    page_cell_rows = _page_cell_rows(nonblank)
    in_summary = False
    header_tail = 0
    next_section_line = 0
    for index, (line_number, line) in enumerate(nonblank):
        if index < next_section_line or line_number == header_tail:
            continue
        plain = _safe_value(line)
        if not plain:
            continue
        if (page_label := _PAGE_NUMBER.fullmatch(plain)) and line_number not in layout.table_rows:
            observations.append(
                BankPdfObservation(
                    source_label="Page",
                    raw_value=page_label.group(),
                    source_location=location(page, line_number),
                )
            )
            continue
        if parsed_section := _section_heading(nonblank, index):
            section, plain, next_section_line = parsed_section
            if section in _SCAN_SCOPES:
                if (
                    current_section in _SUMMARY_SCOPES | {_GROUPED_SECTION}
                    or section != _DETAIL_SECTION
                ):
                    columns = []
                current_section = section
                in_summary = section in _SUMMARY_SCOPES
            observations.append(BankPdfObservation(
                source_label=section, raw_value=plain,
                source_location=location(page, line_number),
            ))
            continue
        if observation := _OBSERVATION.fullmatch(plain):
            observations.append(
                BankPdfObservation(
                    source_label=observation["label"],
                    raw_value=observation["value"],
                    source_location=location(page, line_number),
                )
            )
            continue
        if _EMPTY.fullmatch(plain):
            empty = True
            observations.append(
                BankPdfObservation(
                    source_label=_EMPTY_LABEL,
                    raw_value=plain,
                    source_location=location(page, line_number),
                )
            )
            continue
        if index + 1 < len(nonblank):
            next_line, tail = nonblank[index + 1]
            if heading := _wrapped_heading(line, tail):
                columns = heading
                header_tail = next_line
                has_table_header = True
                continue
        if heading := _table_heading(_columns(line)):
            columns = heading
            has_table_header = True
            continue
        if _aggregate_row(line, columns, in_summary=in_summary):
            observations.append(BankPdfObservation(
                source_label=_AGGREGATE_ROW, raw_value=plain,
                source_location=location(page, line_number),
            ))
            continue
        if columns and not in_summary and (
            row := _candidate(line, columns, page, line_number)
        ):
            rows.append(row)
            if current_section == _GROUPED_SECTION:
                observations.append(BankPdfObservation(
                    source_label=_PRINTED_GROUPED_ROW, raw_value=plain,
                    source_location=row.source_location,
                ))
            elif current_section != _DETAIL_SECTION and row.description and (
                _movement_label(row.description)
            ):
                observations.append(BankPdfObservation(
                    source_label=_DATED_MOVEMENT_LABEL, raw_value=plain,
                    source_location=row.source_location,
                ))
        elif (
            (row_start := layout.table_rows.get(line_number)) is not None
            and row_start < line_number
            and rows and rows[-1].source_location.row == row_start
            and not in_summary
        ):
            previous = rows[-1]
            previous.description = "\n".join(filter(None, (previous.description, plain)))
        elif line_number in layout.table_rows or _transaction_shaped(
            plain, has_heading=bool(columns),
        ):
            observations.append(BankPdfObservation(
                source_label=_SELECTABLE_UNRESOLVED_ROW, raw_value=plain,
                source_location=location(page, line_number),
            ))
            uncertain = True
        elif _is_page_adjacent_text(plain, same_row=line_number in page_cell_rows):
            observations.append(BankPdfObservation(
                source_label=_PAGE_ADJACENT_TEXT, raw_value=plain,
                source_location=location(page, line_number),
            ))
        elif rows and columns and not in_summary:
            if continuation := _description_continuation(line, columns):
                previous = rows[-1]
                previous.description = "\n".join(filter(None, (previous.description, continuation)))
            else:
                uncertain = True
        elif has_table_header or re.search(_DATE, plain) or _MONEY.search(plain):
            uncertain = True
        else:
            outside_lines = True

    summary = (
        in_summary
        and not (rows or uncertain or outside_lines)
        and _complete_summary_page(observations, has_table_header=has_table_header)
    )
    uncertain |= _page_has_body_image(original, summary_letterhead=summary)
    status: BankPdfPageStatus = "PENDING"
    if rows and not uncertain and not empty:
        status = "TEXT_EXTRACTED"
    elif (
        empty
        and not rows
        and not uncertain
        and all(_matches_row_count(item, 0) for item in _collected(observations, _COUNT))
    ):
        status = "EMPTY"
    elif summary and not uncertain:
        status = "SUMMARY_ONLY"
    return (
        BankPdfPageRead(
            page_number=page,
            source_location=location(page),
            status=status,
            failure=None,
            observations=observations,
            suggestions=[],
            attempt=None,
        ),
        rows,
        previous_heading if in_summary else columns,
    )


def progress(pages: list[BankPdfPageRead], *, has_rows: bool) -> BankPdfPreviewRead:
    completed = sum(page.status in _DONE for page in pages)
    return BankPdfPreviewRead(
        total_pages=len(pages),
        completed_pages=completed,
        summary_only=(
            bool(pages)
            and completed == len(pages)
            and not has_rows
            and any(page.status == "SUMMARY_ONLY" for page in pages)
        ),
        pages=pages,
    )


def _collected(
    observations: list[BankPdfObservation], labels: set[str]
) -> list[BankPdfObservation]:
    return [item for item in observations if _printed_label(item) in labels]


def _printed_label(item: BankPdfObservation) -> str:
    return item.source_label.removeprefix(_SCANNED_PREFIX).casefold()


def _is_scanned(item: BankPdfObservation) -> bool:
    return item.source_label.startswith(_SCANNED_PREFIX)


def _printed_count(raw: str) -> int | None:
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 9 else None


def _matches_row_count(item: BankPdfObservation, count: int) -> bool:
    return _printed_count(item.raw_value) == count


def _one_value[T](
    values: Sequence[T | None], code: str, diagnostics: list[BankReviewDiagnostic]
) -> T | None:
    if not values:
        return None
    if len(set(values)) == 1 and values[0] is not None:
        return values[0]
    diagnostics.append(issue(code, "The PDF reports conflicting or unreadable values."))
    return None


def _boundaries(value: str) -> tuple[date, date] | None:
    if re.fullmatch(r"\d{4}", value):
        year = int(value)
        return (date(year, 1, 1), date(year, 12, 31)) if year > 0 else None
    dates = [_printed_date(item) for item in re.findall(_DATE, value)]
    if len(dates) == 2 and dates[0] is not None and dates[1] is not None and dates[0] <= dates[1]:
        return dates[0], dates[1]
    return None


def _has_printed_summary(observations: list[BankPdfObservation]) -> bool:
    return all(
        len(values) == 1 and None not in values
        for values in (
            set(_observed_periods(observations)),
            {_printed_amount(item.raw_value) for item in _collected(observations, _OPENING)},
            {_printed_amount(item.raw_value) for item in _collected(observations, _CLOSING)},
        )
    )


def _heading_subject(line: str) -> str:
    """Read heading qualifiers independently of their order around the subject."""
    subject = " ".join(line.casefold().split()).strip(_HEADING_PUNCTUATION)
    # Either the year or the continuation wrapper can be the outer qualifier.
    for _ in range(2):
        unwrapped = _HEADING_PREFIX.sub("", subject).strip(_HEADING_PUNCTUATION)
        unwrapped = _HEADING_SUFFIX.sub("", unwrapped, count=1).strip(_HEADING_PUNCTUATION)
        if unwrapped == subject:
            break
        subject = unwrapped
    return subject


def _section_label(subject: str) -> str | None:
    if _SUMMARY_SUBJECT.fullmatch(subject):
        return _DOCUMENT_TITLE
    if _TOTALS_SUBJECT.fullmatch(subject):
        return _SUMMARY_SECTION
    if _DETAIL_LABEL.fullmatch(subject):
        return _DETAIL_SECTION
    if _GROUPED_SUBJECT.fullmatch(subject):
        return _GROUPED_SECTION
    if _DOCUMENT_LABEL.fullmatch(subject):
        return _STATEMENT_TITLE
    return None


def _unfinished_scope(subject: str, raw: str) -> str | None:
    qualifier = _OPEN_QUALIFIER.search(subject)
    delimiter = raw.endswith((":", "–", "—", "-", "("))
    if not (qualifier or delimiter):
        return None
    stem = subject[:qualifier.start()] if qualifier else subject
    if re.fullmatch(_SUMMARY_MEASURE, stem):
        return _DOCUMENT_TITLE
    if re.fullmatch(rf"{_TOTALS_MEASURE}|{_QUALIFIED_TOTALS_MEASURE}", stem):
        return _SUMMARY_SECTION
    if qualifier and qualifier[1] in _GROUPING_PREFIXES and re.fullmatch(_GROUPABLE_SUBJECT, stem):
        return _GROUPED_SECTION
    if delimiter and re.fullmatch(_GROUP_SCOPE_LABEL, stem):
        return _GROUPED_SECTION
    return None


def _heading_data(line: str) -> bool:
    return bool(
        not line
        or _ROW_DATE_HINT.match(line)
        or _MONEY.search(_SCAN_DECIMAL_SPACE.sub("", line))
        or _PAGE_NUMBER.fullmatch(line) or _EMPTY.fullmatch(line)
    )


def _section_heading(
    lines: Sequence[tuple[int, str]], index: int,
) -> tuple[str, str, int] | None:
    raw = _safe_value(lines[index][1])
    if _heading_data(raw):
        return None
    subject = _heading_subject(raw)
    section = _section_label(subject) or _unfinished_scope(subject, raw)
    fragment = bool(_HEADING_FRAGMENT.fullmatch(subject))
    qualified_stem = re.fullmatch(rf"{_QUALIFIED_TOTALS_MEASURE}|{_GROUPABLE_SUBJECT}", subject)
    if section is None and (not (fragment or qualified_stem) or _OBSERVATION.fullmatch(raw)):
        return None
    result = (section, raw, index + 1) if section else None

    # A layout reader may insert a blank line between heading fragments.
    # Join only nearby nonblank lines with a continuation cue, and keep the
    # first source anchor. An incomplete measure still establishes scope.
    for end in range(index + 1, min(index + 4, len(lines))):
        number, line = lines[end]
        previous = lines[end - 1][0]
        tail = _safe_value(line)
        if number == previous or number > previous + 2 or len(tail) > 1000 or _heading_data(tail):
            break
        continuation = _QUALIFIER_START.match(tail.casefold())
        following = _section_label(_heading_subject(tail))
        if following and not fragment and (following != _GROUPED_SECTION or not continuation):
            break
        if not following and (_OBSERVATION.fullmatch(tail) or re.search(_DATE, tail)):
            break
        # Individual column labels such as "transaction type" can be the
        # dimension. A line of column labels is a table boundary.
        if len(_columns(tail)) > 1 and not _COLUMN_HEADER.sub("", tail).strip(" :|/–—-"):
            break
        if not (
            fragment or continuation or _OPEN_QUALIFIER.search(subject)
            or raw.endswith((":", "–", "—", "-")) or raw.count("(") > raw.count(")")
        ):
            break
        raw = f"{raw}\n{tail}"
        if len(raw) > 1000:
            break
        previous_subject = subject
        subject = _heading_subject(raw)
        fragment = bool(_HEADING_FRAGMENT.fullmatch(subject))
        joined = _section_label(subject) or _unfinished_scope(subject, raw)
        if not (joined or fragment) and continuation:
            # The first line can already carry a year or "continued" after
            # the measure. The next line can still add the grouping rule.
            subject = _heading_subject(f"{previous_subject} {tail}")
            joined = _section_label(subject) or _unfinished_scope(subject, raw)
        if joined:
            result = (joined, raw, end + 1)
        elif not fragment:
            break
    return result


def _complete_summary_page(
    observations: list[BankPdfObservation], *, has_table_header: bool,
) -> bool:
    labels = {item.source_label for item in observations}
    has_aggregates = _AGGREGATE_ROW in labels
    if has_table_header and not has_aggregates:
        return False
    if has_aggregates and labels & _SUMMARY_SCOPES:
        return True
    if _DOCUMENT_TITLE in labels and _has_printed_summary(observations):
        return True
    return _SUMMARY_SECTION in labels and any(
        _printed_amount(item.raw_value) is not None
        for item in _collected(observations, _IN | _OUT | _OPENING | _CLOSING)
    )


def _observed_periods(observations: list[BankPdfObservation]) -> list[tuple[date, date] | None]:
    periods = [_boundaries(item.raw_value) for item in _collected(observations, _PERIOD)]
    if periods:
        return periods
    return [
        _boundaries(match.group())
        for item in observations
        if item.source_label == _DOCUMENT_TITLE
        and (match := re.search(r"\b\d{4}\b", item.raw_value))
    ]


def _aggregate_row(line: str, heading: list[_Column], *, in_summary: bool) -> bool:
    if (figure := _MONEY.search(line)) is None:
        return False
    prefix = line[:figure.start()]
    dated = bool(_ROW_DATE_HINT.match(prefix))
    if dated:
        # A dated row populates the transaction's description field on detail
        # tables. The same printed words can label movements in a totals section.
        if not in_summary:
            return False
        # OCR can collapse the gap between a date and a category. In a
        # positively identified totals section their visual column is immaterial.
        prefix = re.sub(r"^(?:\s*" + _DATE + r"\s+)+", "", prefix)
    label = prefix.strip(" :")
    if _AGGREGATE_DESCRIPTION.fullmatch(label):
        return True
    if not in_summary:
        return False
    return bool(_SUMMARY_MOVEMENT.fullmatch(label)) or (
        bool(_NAMED_AMOUNT.fullmatch(label)) and (
            dated or _transaction_shaped(line, has_heading=bool(heading))
            or not line[figure.end():].strip()
        )
    )


def _movement_label(description: str) -> str | None:
    label = " ".join(description.casefold().split()).strip(" :")
    # A scan with no columns can still retain a distinct printed direction.
    without_type = re.sub(r"\s+(?:credit|debit|transfer|payment|card)$", "", label)
    return next((value for value in (label, without_type) if (
        _AGGREGATE_DESCRIPTION.fullmatch(value) or _SUMMARY_MOVEMENT.fullmatch(value)
    )), None)


def _transaction_shaped(line: str, *, has_heading: bool) -> bool:
    if _ROW_DATE_HINT.match(line):
        return has_heading or bool(_MONEY.search(line))
    if not has_heading:
        return False
    return len(list(_MONEY.finditer(line))) >= 2


def _scan_row(line: str, heading: list[_Column]) -> _ScanRow | None:
    # A row starts with displayed dates and has its own description, movement
    # and running balance. Date ranges and aggregate lines supply no row proof.
    # Join decimal fragments when recognition inserts a single interword space.
    line, reference = _split_reference(_SCAN_DECIMAL_SPACE.sub("", line), heading)
    rest = line.lstrip()
    dates = []
    while match := re.match(_DATE + r"(?=\s)", rest):
        parsed = _printed_date(match.group())
        if parsed is None:
            return None
        dates.append(parsed)
        rest = rest[match.end():].lstrip()
    figures = list(_MONEY.finditer(rest))
    if not dates or len(figures) not in {2, 3} or rest[figures[-1].end():].strip():
        return None
    description = rest[:figures[0].start()].strip()
    if not any(char.isalpha() for char in description):
        return None
    trailing_type = _SCAN_TRANSACTION_TYPE.search(description)
    meanings = [_DATE_MEANINGS[col.key] for col in heading if col.key in _DATE_MEANINGS]
    explicit_dates = bool(meanings)
    if not meanings:
        meanings = ["TRANSACTION"]
    if len(meanings) != len(dates):
        return None
    dated = frozenset(zip(meanings, dates, strict=True))
    has_entry_date = any(meaning != "TRANSACTION" for meaning in meanings)
    values = [_printed_amount(figure.group()) for figure in figures]
    if any(value is None for value in values) or not all(
        rest[first.end():second.start()].isspace()
        for first, second in zip(figures, figures[1:], strict=False)
    ):
        return None
    balance = values[-1]
    assert balance is not None
    if heading and (parsed_cells := _numeric_cells(line, _numeric_columns(heading))):
        (numeric, numeric_start) = parsed_cells
        credit = _printed_amount(numeric.get("in", ""))
        debit = _printed_amount(numeric.get("out", ""))
        if (credit is not None or debit is not None) and not (credit and debit):
            cells = _text_cells(line[:numeric_start], _text_columns(heading))
            return _ScanRow(
                dated, (credit or Decimal(0)) - abs(debit or Decimal(0)), balance, True,
                explicit_dates, cells["description"] or description,
                bool(
                    has_entry_date or reference
                    or _PRINTED_TRANSACTION_TYPE.fullmatch(cells.get("type", ""))
                    # OCR often shifts the printed type into the adjacent cell.
                    or ("type" in cells and trailing_type)
                ),
            )
    if len(figures) != 2 or (movement := values[0]) is None:
        return None
    explicit_sign = re.sub(r"EUR|€\s*|\s", "", figures[0].group(), flags=re.I).startswith(
        ("+", "-", "−")
    )
    return _ScanRow(
        dated, movement, balance, explicit_sign, explicit_dates, description,
        bool(explicit_sign and (has_entry_date or reference or trailing_type)),
    )


def _scan_rows(observations: list[BankPdfObservation]) -> list[_ScanRow] | None:
    heading: list[_Column] = []
    rows = []
    for item in observations:
        if item.source_label in _SCAN_SCOPES:
            heading = []
        elif item.source_label == _SCAN_HEADING:
            heading = _table_heading(_columns(item.raw_value))
        elif item.source_label == _SCAN_ROW:
            reading = _scan_row(item.raw_value, heading)
            if reading is None:
                return None
            rows.append(reading)
    return rows


def guard_annual_continuations(
    pages: list[BankPdfPageRead], candidates: list[BankCandidateRead],
    *, original_candidates: list[BankCandidateRead] | None = None,
) -> tuple[list[BankPdfPageRead], list[BankCandidateRead]]:
    """Reconcile document-level annual context with each page's own row evidence."""
    reported = [item for page in pages for item in page.observations]
    if not any(_annual_section(item) for item in reported):
        return pages, candidates
    totals = {
        direction: {_printed_amount(item.raw_value) for item in _collected(reported, labels)}
        for direction, labels in ((1, _IN), (-1, _OUT))
    }
    original_by_page: dict[int | None, list[BankCandidateRead]] = defaultdict(list)
    for row in candidates if original_candidates is None else original_candidates:
        original_by_page[row.source_location.page].append(row)
    original_by_id = {row.id: row for rows in original_by_page.values() for row in rows}
    suppressed = set()
    updated = []
    annual = False
    previous_section: str | None = None

    for page in pages:
        observations = list(page.observations)
        # A statement masthead identifies the document, even when it repeats
        # over totals. Only explicit sections can set a scope across rows.
        sections = sorted(
            (item for item in observations if item.source_label in _SCAN_SCOPES),
            key=lambda item: item.source_location.row or 0,
        )
        annual |= any(_annual_section(item) for item in sections)
        if not annual:
            updated.append(page)
            continue
        hints = {
            item.source_location.row: index for index, item in enumerate(observations)
            if item.source_label in {_DATED_MOVEMENT_LABEL, _PRINTED_GROUPED_ROW}
        }
        held_rows = {
            item.source_location.row for item in observations
            if item.source_label in {_ANNUAL_CONTINUATION_ROW, _ANNUAL_AGGREGATE_ROW}
        }

        for row in original_by_page[page.page_number]:
            number = row.source_location.row
            if number in held_rows:
                suppressed.add(row.id)
                continue
            section = _section_at(number, sections)
            movement = _movement_label(row.description or "")
            if _annual_detail(section, previous_section, movement, _printed_entry_fields(row)):
                continue
            suppressed.add(row.id)
            label = _ANNUAL_AGGREGATE_ROW if (
                _GROUPED_SECTION not in {section, previous_section}
                and _matches_annual_total(movement, row.amount, totals)
            ) else _ANNUAL_CONTINUATION_ROW
            if (index := hints.get(number)) is not None:
                observations[index] = observations[index].model_copy(update={"source_label": label})
            else:
                observations.append(BankPdfObservation(
                    source_label=label,
                    raw_value=row.description or str(row.amount),
                    source_location=row.source_location,
                ))
        scopes = _row_scopes(observations)
        for index, reading in _scoped_rows(observations).items():
            if reading is None or observations[index].source_label != _SCAN_ROW:
                continue
            scope = scopes[index]
            section = observations[scope].source_label if scope is not None else None
            movement = _movement_label(reading.description)
            if _annual_detail(section, previous_section, movement, reading.detailed):
                continue
            label = _AGGREGATE_ROW if (
                reading.signed and _GROUPED_SECTION not in {section, previous_section}
                and _matches_annual_total(movement, reading.amount, totals)
            ) else _UNRESOLVED_ROW
            observations[index] = observations[index].model_copy(update={"source_label": label})
        if sections:
            previous_section = sections[-1].source_label
        if observations != page.observations:
            # A title-less continuation requires review of its scope. Do not
            # infer complete page coverage from amounts reported on the cover.
            page = page.model_copy(update={
                "observations": observations, "suggestions": [],
                "status": "PENDING" if page.status in _DONE | {"SUGGESTED"} else page.status,
            })
        updated.append(page)

    # Keep explicit owner edits available when newly recovered context calls
    # earlier extraction into question. The affected page remains incomplete.
    return updated, [
        row for row in candidates if row.id not in suppressed or row != original_by_id[row.id]
    ]


def _annual_section(item: BankPdfObservation) -> bool:
    return item.source_label == _DOCUMENT_TITLE or (
        item.source_label == _SUMMARY_SECTION
        and bool(_ANNUAL_TOTALS.search(_heading_subject(item.raw_value)))
    )


def _section_at(row: int | None, sections: list[BankPdfObservation]) -> str | None:
    for section in reversed(sections):
        if (section.source_location.row or 0) <= (row or 0):
            return section.source_label
    return None


def _printed_entry_fields(row: BankCandidateRead) -> bool:
    transaction_type = row.pdf.transaction_type if row.pdf else None
    return bool(
        row.booking_date or row.value_date or row.reference
        or transaction_type and _PRINTED_TRANSACTION_TYPE.fullmatch(transaction_type)
    )


def _annual_detail(
    section: str | None, previous_section: str | None, movement: str | None, entry_fields: bool,
) -> bool:
    if section is not None:
        return section == _DETAIL_SECTION
    if previous_section == _GROUPED_SECTION:
        return False
    # Outside an explicit local section, a date, an amount and an arbitrary
    # description can describe either a category total or an entry. Require
    # additional printed entry evidence even on the next page of an appendix.
    return entry_fields and (
        movement is None
        or (previous_section == _DETAIL_SECTION and movement in _AMBIGUOUS_TOTAL_NAMES)
    )


def _matches_annual_total(
    movement: str | None, amount: Decimal | None, totals: dict[int, set[Decimal | None]],
) -> bool:
    return bool(
        movement and movement not in _AMBIGUOUS_TOTAL_NAMES and amount
        and totals[1 if amount > 0 else -1] in ({abs(amount)}, {-abs(amount)})
    )


def _merge_unscoped_tables(
    prior: list[BankPdfObservation], fresh: list[BankPdfObservation],
    *, transaction_count: int | None,
) -> list[BankPdfObservation]:
    if not prior:
        return fresh
    matches = _match_scoped_rows(prior, fresh, None)
    aligned = _same_scope_boundaries({}, matches)
    _match_unplaced_rows(prior, fresh, matches, aligned=aligned)
    if aligned and transaction_count is not None:
        _match_malformed_scan_dates(prior, fresh, matches, transaction_count)
        aligned = _same_scope_boundaries({}, matches)

    retained, stronger, conflicts = _retained_scan_evidence(prior, fresh, matches)
    previous_rows, current_rows = _scan_rows(prior), _scan_rows(fresh)
    recovered = any(
        prior[old].source_label in _UNPLACED_ROWS and fresh[new].source_label == _SCAN_ROW
        for old, new in matches.items()
    )
    if aligned and not retained and (
        stronger or recovered or len(current_rows or []) > len(previous_rows or [])
    ):
        return _reconcile_scoped_rows(fresh, prior, matches)
    return _reconcile_scoped_rows(
        prior, fresh, {new: old for old, new in matches.items()}
    ) + conflicts


def _match_malformed_scan_dates(
    prior: list[BankPdfObservation], fresh: list[BankPdfObservation],
    matches: dict[int, int], transaction_count: int,
) -> None:
    # The original's printed count corroborates a complete current transcript.
    # Require identical counterparty, movement, balance and any reference, and
    # just one corrupted character in the date. Compare the literal date; the
    # recovered digits come exclusively from the new read.
    fresh_rows = _scoped_rows(fresh)
    if len(fresh_rows) != transaction_count or any(
        fresh[index].source_label != _SCAN_ROW or row is None
        for index, row in fresh_rows.items()
    ):
        return
    prior_rows = _scoped_rows(prior)
    if len(prior_rows) > transaction_count:
        return
    old_by_tail: dict[str, list[tuple[int, str]]] = defaultdict(list)
    new_by_tail: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for readings, table, index_by_tail in (
        (prior_rows, prior, old_by_tail), (fresh_rows, fresh, new_by_tail),
    ):
        for index in readings:
            token, _, tail = _scan_line_key(table[index].raw_value).partition(" ")
            if tail:
                index_by_tail[tail].append((index, token))
    paired_fresh = set(matches.values())
    for tail, old in old_by_tail.items():
        new = new_by_tail[tail]
        if len(old) != 1 or len(new) != 1:
            continue
        (old_index, first), (new_index, second) = old[0], new[0]
        if (
            prior[old_index].source_label != _UNRESOLVED_ROW
            or old_index in matches or new_index in paired_fresh
            or _printed_date(first) is not None or _printed_date(second) is None
            or len(first) != len(second)
        ):
            continue
        changed = [(was, now) for was, now in zip(first, second, strict=True) if was != now]
        if len(changed) == 1 and re.fullmatch(r"[a-z][0-9]", "".join(changed[0])):
            matches[old_index] = new_index
            paired_fresh.add(new_index)


def _retained_scan_evidence(
    prior: list[BankPdfObservation], fresh: list[BankPdfObservation], matches: dict[int, int],
    *, allow_missing: bool = False,
) -> tuple[bool, bool, list[BankPdfObservation]]:
    old_rows = _scoped_rows(prior)
    new_rows = _scoped_rows(fresh)

    def financial_identity(row: _ScanRow) -> tuple[frozenset[date], Decimal, Decimal]:
        return frozenset(value for _, value in row.dates), abs(row.amount), row.balance

    old_counts = Counter(financial_identity(row) for row in old_rows.values() if row is not None)
    new_counts = Counter(financial_identity(row) for row in new_rows.values() if row is not None)
    retained = False
    stronger = False
    conflicts = []
    for index, old in old_rows.items():
        if old is None or prior[index].source_label != _SCAN_ROW:
            continue
        new_index = matches.get(index)
        if new_index is None:
            retained |= not allow_missing
            continue
        if fresh[new_index].source_label != _SCAN_ROW:
            retained |= fresh[new_index].source_label in _UNPLACED_ROWS or not allow_missing
            continue
        new = new_rows[new_index]
        if new is None or (old.explicit_dates and not new.explicit_dates):
            retained = True
            continue
        same_direction = not old.signed or (new.signed and new.amount == old.amount)
        if old.dates == new.dates and same_direction:
            stronger |= (new.explicit_dates and not old.explicit_dates) or (
                new.signed and not old.signed
            )
            continue
        same_line = (
            _scan_line_key(prior[index].raw_value) == _scan_line_key(fresh[new_index].raw_value)
        )
        identity = financial_identity(old)
        if (
            same_direction and not old.explicit_dates and new.explicit_dates and same_line
            and identity == financial_identity(new)
            and old_counts[identity] == new_counts[identity] == 1
        ):
            stronger = True
            continue
        retained = True
        if old.dates != new.dates or (old.signed and new.signed and new.amount != old.amount):
            heading = next((
                item for item in reversed(fresh[:new_index])
                if item.source_label in _SCAN_SCOPES | {_SCAN_HEADING}
            ), None)
            source = fresh[new_index]
            if heading is not None and heading.source_label == _SCAN_HEADING:
                source = heading
            conflicts.append(source.model_copy(update={"source_label": _CONFLICTING_SCAN_ROW}))
    return retained, stronger, conflicts


def _match_scoped_rows(
    prior: list[BankPdfObservation],
    fresh: list[BankPdfObservation],
    scope_links: dict[int, int] | None,
) -> dict[int, int]:
    # Match the same printed content once, in occurrence order. OCR can omit
    # preceding lines and shift their line numbers between readings.
    prior_rows = {
        index: row for index, row in _scoped_rows(prior).items()
        if prior[index].source_label not in _UNPLACED_ROWS
    }
    fresh_rows = _scoped_rows(fresh)
    matches: dict[int, int] = {}
    if scope_links:
        # The same row text can occur both in a summary and in actual detail.
        # Pair repeated text within the same printed section first.
        prior_scopes, fresh_scopes = _row_scopes(prior), _row_scopes(fresh)
        by_scope: dict[tuple[int | None, str], deque[int]] = defaultdict(deque)
        for index in fresh_rows:
            by_scope[fresh_scopes[index], _scan_line_key(fresh[index].raw_value)].append(index)
        for index in prior_rows:
            scope = prior_scopes[index]
            if positions := by_scope.get((
                scope_links[scope] if scope is not None else None,
                _scan_line_key(prior[index].raw_value),
            )):
                matches[index] = positions.popleft()
    by_text: dict[str, deque[int]] = defaultdict(deque)
    paired_fresh = set(matches.values())
    for index in fresh_rows:
        if index not in paired_fresh:
            by_text[_scan_line_key(fresh[index].raw_value)].append(index)
    for index in prior_rows:
        key = _scan_line_key(prior[index].raw_value)
        if index not in matches and (positions := by_text.get(key)):
            matches[index] = positions.popleft()
    _match_scan_anchors(prior_rows, fresh_rows, matches)
    return matches


def _match_unplaced_rows(
    prior: list[BankPdfObservation],
    fresh: list[BankPdfObservation],
    matches: dict[int, int],
    *,
    aligned: bool,
) -> None:
    old_rows: dict[str, list[int]] = defaultdict(list)
    new_rows: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(prior):
        if item.source_label in _UNPLACED_ROWS:
            old_rows[_scan_line_key(item.raw_value)].append(index)
    if not old_rows:
        return
    paired_fresh = set(matches.values())
    for index, item in enumerate(fresh):
        if index not in paired_fresh and item.source_label in _SCAN_ROW_LABELS:
            new_rows[_scan_line_key(item.raw_value)].append(index)
    for key, old in old_rows.items():
        new = new_rows[key]
        # Unplaced rows have no reliable earlier scope or relative order.
        # Only a unique remaining match can place one in the new transcript.
        # When retaining the old transcript, matching only avoids accumulating
        # another copy of the same unresolved evidence on each weak reread.
        if not aligned or len(old) == len(new) == 1:
            matches.update(zip(old, new, strict=False))

    # An unplaced line is carried outside its original transcript. Use only
    # financial evidence whose interpretation is unique across its headings.
    headings = [
        _table_heading(_columns(item.raw_value))
        for item in prior if item.source_label == _SCAN_HEADING
    ]
    prior_rows: dict[int, _ScanRow | None] = {}
    for indexes in old_rows.values():
        for index in indexes:
            if index in matches:
                continue
            readings = {
                reading for heading in headings or [[]]
                if (reading := _scan_row(prior[index].raw_value, heading)) is not None
            }
            if len(readings) == 1:
                prior_rows[index] = readings.pop()
    if not prior_rows:
        return
    candidates = matches.copy()
    _match_scan_anchors(prior_rows, _scoped_rows(fresh), candidates)
    for index in prior_rows:
        if (matched := candidates.get(index)) is not None:
            aggregate = prior[index].source_label == _UNPLACED_AGGREGATE_ROW
            if aggregate == (fresh[matched].source_label in {
                _AGGREGATE_ROW, _UNPLACED_AGGREGATE_ROW,
            }):
                matches[index] = matched


def _scope_links(
    prior: list[BankPdfObservation], fresh: list[BankPdfObservation],
) -> dict[int, int] | None:
    fresh_markers = iter(
        (index, item) for index, item in enumerate(fresh) if item.source_label in _SCAN_SCOPES
    )
    links = {}
    for index, item in enumerate(prior):
        if item.source_label not in _SCAN_SCOPES:
            continue
        key = _scan_line_key(item.raw_value).rstrip(":")
        for fresh_index, candidate in fresh_markers:
            if (
                item.source_label == candidate.source_label
                and key == _scan_line_key(candidate.raw_value).rstrip(":")
            ):
                links[index] = fresh_index
                break
        else:
            return None
    return links


def _row_scopes(table: list[BankPdfObservation]) -> dict[int, int | None]:
    scope = None
    scopes = {}
    for index, item in enumerate(table):
        if item.source_label in _SCAN_SCOPES:
            scope = index
        elif item.source_label in _SCAN_ROW_LABELS:
            scopes[index] = scope
    return scopes


def _same_scope_boundaries(links: dict[int, int], matches: dict[int, int]) -> bool:
    paired = sorted(matches.items())
    old_rows = [old for old, _ in paired]
    new_rows = [new for _, new in paired]
    return new_rows == sorted(new_rows) and all(
        bisect(old_rows, old) == bisect(new_rows, new) for old, new in links.items()
    )


def _reconcile_scoped_rows(
    primary: list[BankPdfObservation],
    other: list[BankPdfObservation],
    matches: dict[int, int],
    *,
    new_detail: set[int] | None = None,
) -> list[BankPdfObservation]:
    new_detail = new_detail or set()
    result = list(primary)
    for other_index, item in enumerate(other):
        if item.source_label not in _SCAN_ROW_LABELS:
            continue
        aggregate = item.source_label in {_AGGREGATE_ROW, _UNPLACED_AGGREGATE_ROW}
        unplaced_label = _UNPLACED_AGGREGATE_ROW if aggregate else _UNRESOLVED_ROW
        if (matched_index := matches.get(other_index)) is not None:
            matched = result[matched_index]
            if (
                aggregate
                and matched.source_label != _AGGREGATE_ROW
                and matched_index not in new_detail
            ):
                # Preserve the total's own anchor. It cannot corroborate a
                # transaction or establish a boundary in this transcript.
                result[matched_index] = item.model_copy(update={"source_label": unplaced_label})
        else:
            # A partial OCR pass cannot establish that an earlier line is gone.
            result.append(item.model_copy(update={"source_label": unplaced_label}))
    return result


def _merge_scoped_tables(
    prior: list[BankPdfObservation], fresh: list[BankPdfObservation],
) -> list[BankPdfObservation]:
    links = _scope_links(prior, fresh)
    matches = _match_scoped_rows(prior, fresh, links)
    aligned = links is not None and _same_scope_boundaries(links, matches)
    _match_unplaced_rows(prior, fresh, matches, aligned=aligned)
    retained, _, conflicts = _retained_scan_evidence(prior, fresh, matches, allow_missing=True)
    if links is None or not aligned or retained:
        # A reading that omits or moves an established section boundary
        # cannot replace its rows. Unmatched rows still need corroboration.
        return _reconcile_scoped_rows(
            prior, fresh, {new: old for old, new in matches.items()}
        ) + conflicts

    # If the same earlier summary marker is still present, a newly observed
    # explicit detail section after that marker can prove the row's real scope.
    prior_scopes, fresh_scopes = _row_scopes(prior), _row_scopes(fresh)
    aligned_markers = set(links.values())
    new_detail = set()
    for old, new in matches.items():
        old_scope, new_scope = prior_scopes[old], fresh_scopes[new]
        if (
            old_scope is not None
            and new_scope is not None
            and prior[old].source_label == _AGGREGATE_ROW
            and new_scope not in aligned_markers
            and fresh[new_scope].source_label == _DETAIL_SECTION
            and links[old_scope] < new_scope
        ):
            new_detail.add(new)
    return _reconcile_scoped_rows(fresh, prior, matches, new_detail=new_detail)


def _scan_line_key(raw: str) -> str:
    return " ".join(_SCAN_DECIMAL_SPACE.sub("", raw).casefold().split())


type _ScanAnchor = tuple[frozenset[tuple[str, date]], Decimal, Decimal]


def _scan_anchor(reading: _ScanRow) -> _ScanAnchor:
    return reading.dates, abs(reading.amount), reading.balance


def _scoped_rows(table: list[BankPdfObservation]) -> dict[int, _ScanRow | None]:
    heading: list[_Column] = []
    rows = {}
    for index, item in enumerate(table):
        if item.source_label in _SCAN_SCOPES:
            heading = []
        elif item.source_label == _SCAN_HEADING:
            heading = _table_heading(_columns(item.raw_value))
        elif item.source_label in _SCAN_ROW_LABELS:
            rows[index] = _scan_row(item.raw_value, heading)
    return rows


def _scan_anchors(
    rows: dict[int, _ScanRow | None], indexes: set[int]
) -> dict[_ScanAnchor, list[int]]:
    anchors: dict[_ScanAnchor, list[int]] = defaultdict(list)
    for index in indexes:
        if (reading := rows[index]) is not None:
            anchors[_scan_anchor(reading)].append(index)
    return anchors


def _match_scan_anchors(
    prior: dict[int, _ScanRow | None],
    fresh: dict[int, _ScanRow | None],
    matches: dict[int, int],
) -> None:
    # A reread may change or wrap the description. Pair remaining rows only
    # when the date, movement and balance identify one observation in each read.
    prior_anchors = _scan_anchors(prior, prior.keys() - matches.keys())
    fresh_anchors = _scan_anchors(fresh, fresh.keys() - matches.values())
    for anchor, old in prior_anchors.items():
        new = fresh_anchors.get(anchor, [])
        if len(old) == len(new) == 1:
            previous, reading = prior[old[0]], fresh[new[0]]
            assert previous is not None and reading is not None
            if previous.amount == reading.amount or not (previous.signed and reading.signed):
                matches[old[0]] = new[0]


def _observed_account(item: BankPdfObservation) -> str | None:
    raw = item.raw_value
    if _printed_label(item) == "iban":
        return _scanned_iban(raw) if _is_scanned(item) else reported_iban(raw)
    return re.sub(r"\s+", "", raw).upper() or None


def _context_value(item: BankPdfObservation, role: str) -> object | None:
    match role:
        case "account":
            return _observed_account(item)
        case "currency":
            return reported_currency(item.raw_value)
        case "period":
            return _boundaries(item.raw_value)
        case "count":
            return _printed_count(item.raw_value)
        case _:
            return _printed_amount(item.raw_value)


def _merge_scan_context(
    prior: list[BankPdfObservation], fresh: list[BankPdfObservation],
) -> list[BankPdfObservation]:
    selectable_roles = set()
    prior_roles = set()
    previous_values: dict[str, set[object]] = defaultdict(set)
    for item in prior:
        if role := _CONTEXT_ROLES.get(_printed_label(item)):
            prior_roles.add(role)
            if not _is_scanned(item):
                selectable_roles.add(role)
            elif (value := _context_value(item, role)) is not None:
                previous_values[role].add(value)

    readings = [
        (item, role, _context_value(item, role))
        for item in fresh
        if (role := _CONTEXT_ROLES.get(_printed_label(item))) and role not in selectable_roles
    ]
    recovered_roles = {role for _, role, value in readings if value is not None}
    # An unreadable OCR value can be superseded by readable evidence for the
    # same role. Each previous review still keeps the exact earlier observations.
    observations = [
        item for item in prior
        if not (
            _is_scanned(item)
            and (role := _CONTEXT_ROLES.get(_printed_label(item))) in recovered_roles
            and _context_value(item, role) is None
        )
    ]
    for item, role, value in readings:
        if role not in prior_roles:
            observations.append(item)
        elif value is not None and value not in previous_values[role]:
            observations.append(item)
            previous_values[role].add(value)
    return observations


def _scan_reading(
    page: BankPdfPageRead, reading: bank_pdf_ocr.OcrPage | str, *,
    has_printed_rows: bool, single_page: bool = True,
) -> BankPdfPageRead:
    layout = (
        _statement_lines(reading.text, ocr_positions=reading.positions)
        if isinstance(reading, bank_pdf_ocr.OcrPage) else _statement_lines(reading)
    )
    lines = [(number, _safe_value(line)) for number, line in layout.lines]
    page_cell_rows = _page_cell_rows(lines)
    observations = [item for item in page.observations if item.source_label not in _SCAN_TABLE]
    prior_table = [item for item in page.observations if item.source_label in _SCAN_TABLE]
    supplied_labels = {item.source_label.casefold() for item in observations}
    supplied_values = {(item.source_label, item.raw_value) for item in observations}
    page_numbers = {
        declaration for item in observations
        if item.source_label == "Page" and (declaration := _printed_page_number(item.raw_value))
    }
    numbered_totals = {index for index, total in page_numbers if total is not None}
    in_summary = False
    # Scope follows the fresh title and section markers in line order.
    heading: list[_Column] = []
    unclassified = False
    found_empty = False
    table: list[BankPdfObservation] = []
    fresh_context: list[BankPdfObservation] = []
    next_section_line = 0
    for index, (number, line) in enumerate(lines):
        if index < next_section_line:
            continue
        if not line:
            unclassified = True
            continue
        raw = line
        if len(line) > 1000:
            unclassified = True
            if not _transaction_shaped(line[:1000], has_heading=bool(heading)):
                continue
            label = _UNRESOLVED_ROW
        elif (page_number := _printed_page_number(line)) and number not in layout.table_rows:
            label = "Page"
            page_index, total = page_number
            if page_number in page_numbers or (total is None and page_index in numbered_totals):
                continue
            observations.append(BankPdfObservation(
                source_label=label, raw_value=raw,
                source_location=location(page.page_number, number),
            ))
            continue
        elif parsed_section := _section_heading(lines, index):
            label, raw, next_section_line = parsed_section
            if label in _SCAN_SCOPES:
                in_summary, heading = label in _SUMMARY_SCOPES, []
        elif _EMPTY.fullmatch(line):
            label = _EMPTY_LABEL
            found_empty = True
        elif observation := _OBSERVATION.fullmatch(line):
            label, raw = observation["label"], observation["value"]
            if role := _CONTEXT_ROLES.get(label.casefold()):
                label = _SCANNED_CURRENCY if role == "currency" else _SCANNED_PREFIX + label
                fresh_context.append(BankPdfObservation(
                    source_label=label, raw_value=raw,
                    source_location=location(page.page_number, number),
                ))
                continue
        elif columns := _table_heading(_columns(line)):
            label, heading = _SCAN_HEADING, columns
        elif _aggregate_row(_SCAN_DECIMAL_SPACE.sub("", line), heading, in_summary=in_summary):
            label = _AGGREGATE_ROW
        elif not in_summary and _scan_row(line, heading) is not None:
            label = _SCAN_ROW
        elif number in layout.table_rows or _transaction_shaped(line, has_heading=bool(heading)):
            label = _UNRESOLVED_ROW
            unclassified = True
        elif _is_page_adjacent_text(line, same_row=number in page_cell_rows):
            label = _PAGE_ADJACENT_TEXT
        else:
            unclassified = True
            continue
        item = BankPdfObservation(
            source_label=label, raw_value=raw, source_location=location(page.page_number, number),
        )
        if label in _SCAN_TABLE:
            table.append(item)
            continue
        is_new_scope = label == _EMPTY_LABEL and _STATEMENT_EMPTY.search(raw) and not any(
            item.raw_value == raw for item in page.observations
        )
        if label.casefold() not in supplied_labels or is_new_scope:
            if (label, raw) not in supplied_values:
                observations.append(item)
                supplied_values.add((label, raw))
    observations = _merge_scan_context(observations, fresh_context)
    if any(
        item.source_label in _SCAN_SCOPES | {_AGGREGATE_ROW, _UNPLACED_AGGREGATE_ROW}
        for item in (*prior_table, *table)
    ):
        table = _merge_scoped_tables(prior_table, table)
    else:
        counts = {_printed_count(item.raw_value) for item in _collected(observations, _COUNT)}
        complete_count = single_page and not has_printed_rows and len(counts) == 1
        count = next(iter(counts)) if complete_count else None
        table = _merge_unscoped_tables(prior_table, table, transaction_count=count)
    for item in table:
        if item.source_label != _CONFLICTING_SCAN_ROW or item not in observations:
            observations.append(item)
    status = page.status
    found_rows = any(item.source_label == _SCAN_ROW for item in table)
    unresolved = any(item.source_label in _BLOCKING_ROWS for item in observations)
    if not (has_printed_rows or unclassified or found_rows or unresolved):
        if found_empty and not heading and all(
            _matches_row_count(item, 0) for item in _collected(observations, _COUNT)
        ):
            status = "EMPTY"
        elif in_summary and _complete_summary_page(observations, has_table_header=bool(heading)):
            status = "SUMMARY_ONLY"
    return page.model_copy(update={"observations": observations, "status": status})


def _empty_statement_claim(preview: BankPdfPreviewRead) -> BankPdfObservation | None:
    return next((
        item
        for page in preview.pages
        for item in page.observations
        if item.source_label == _EMPTY_LABEL and _STATEMENT_EMPTY.search(item.raw_value)
    ), None)


def allows_suggested_rows(
    preview: BankPdfPreviewRead,
    page: BankPdfPageRead,
    printed_rows: Sequence[BankCandidateRead],
    suggestions: Sequence[BankCandidateRead] = (),
) -> bool:
    return suggested_page_rows(preview, page, printed_rows, suggestions) is not None


def suggested_page_rows(
    preview: BankPdfPreviewRead,
    page: BankPdfPageRead,
    printed_rows: Sequence[BankCandidateRead],
    suggestions: Sequence[BankCandidateRead],
) -> list[BankCandidateRead] | None:
    """Build the verified page order using the original selectable candidates."""
    if page.status in {"EMPTY", "SUMMARY_ONLY"} or _empty_statement_claim(preview) or any(
        item.source_label in _BLOCKING_ROWS | {_EMPTY_LABEL, _ANNUAL_AGGREGATE_ROW}
        for item in page.observations
    ):
        return None
    known = [row for row in printed_rows if row.source_location.page == page.page_number]
    readings = _scan_rows(page.observations)
    if readings is None or not (known or suggestions):
        return None
    if not suggestions:
        available = iter(known)
        for reading in readings:
            if not any(reading.supports(row) for row in available):
                return None
        return known
    if not known:
        if len(suggestions) == len(readings) and all(
            reading.supports(row) for reading, row in zip(readings, suggestions, strict=True)
        ):
            return list(suggestions)
        return None

    if not len(suggestions) <= len(readings) <= len(known) + len(suggestions):
        return None
    positions = _possible_suggestion_positions(known, suggestions, readings, reverse=False)
    if len(readings) < len(known) + len(suggestions):
        positions.update(_possible_suggestion_positions(known, suggestions, readings, reverse=True))
    if len(positions) != 1:
        return None

    rows = known.copy()
    for offset, (index, row) in enumerate(zip(positions.pop(), suggestions, strict=True)):
        rows.insert(index + offset, row)
    return rows


type _PageState = tuple[int, int, bool]
type _SuggestionPositions = tuple[int, ...]


def _balance_follows(
    previous: BankCandidateRead, following: BankCandidateRead, *, reverse: bool
) -> bool:
    if reverse:
        previous, following = following, previous
    return (
        previous.balance_after is not None
        and following.balance_after is not None
        and following.amount is not None
        and previous.balance_after + following.amount == following.balance_after
    )


def _possible_suggestion_positions(
    printed: list[BankCandidateRead],
    suggestions: Sequence[BankCandidateRead],
    readings: list[_ScanRow],
    *,
    reverse: bool,
) -> set[_SuggestionPositions]:
    total = len(printed) + len(suggestions)
    partial = len(readings) < total

    # Walk the two source sequences while consuming each OCR reading once.
    # Complete OCR supplies the order directly. Where OCR missed selectable
    # rows, infer a placement only from a continuous original balance chain.
    states: dict[_PageState, tuple[_SuggestionPositions, _SuggestionPositions]] = {
        (0, 0, False): ((), ()),
    }
    for placed in range(total):
        next_states: dict[_PageState, tuple[_SuggestionPositions, _SuggestionPositions]] = {}
        for (known, read, previous_suggested), (first, last) in states.items():
            suggested = placed - known
            if len(readings) - read < len(suggestions) - suggested:
                continue
            reading = readings[read] if read < len(readings) else None
            previous = None
            if partial and placed:
                previous = suggestions[suggested - 1] if previous_suggested else printed[known - 1]
            moves: list[tuple[_PageState, _SuggestionPositions, _SuggestionPositions]] = []
            if known < len(printed):
                row = printed[known]
                if previous is None or _balance_follows(previous, row, reverse=reverse):
                    if reading is not None and reading.supports(row):
                        moves.append(((known + 1, read + 1, False), first, last))
                    if len(readings) - read < total - placed:
                        moves.append(((known + 1, read, False), first, last))
            if suggested < len(suggestions) and reading is not None:
                row = suggestions[suggested]
                if reading.supports(row) and (
                    previous is None or _balance_follows(previous, row, reverse=reverse)
                ):
                    moves.append(((known, read + 1, True), (*first, known), (*last, known)))

            # Several OCR matches may describe the same final order. Track
            # both extremes to detect genuinely different row placements.
            for state, earliest, latest in moves:
                if state in next_states:
                    old_earliest, old_latest = next_states[state]
                    earliest, latest = min(earliest, old_earliest), max(latest, old_latest)
                next_states[state] = (earliest, latest)
        if not next_states:
            return set()
        states = next_states

    return {
        positions
        for (known, read, _), extremes in states.items()
        if known == len(printed) and read == len(readings)
        for positions in extremes
    }


def reported_statement(
    pages: list[BankPdfPageRead], candidates: list[BankCandidateRead]
) -> BankStatementGroupRead:
    observations = [observation for page in pages for observation in page.observations]
    diagnostics: list[BankReviewDiagnostic] = []
    coverage = _one_value(
        _observed_periods(observations),
        "BANK_PDF_REPORTED_PERIOD",
        diagnostics,
    )
    opening = _one_value(
        [_printed_amount(item.raw_value) for item in _collected(observations, _OPENING)],
        "BANK_PDF_REPORTED_OPENING",
        diagnostics,
    )
    closing = _one_value(
        [_printed_amount(item.raw_value) for item in _collected(observations, _CLOSING)],
        "BANK_PDF_REPORTED_CLOSING",
        diagnostics,
    )
    identifier = _one_value(
        [
            value
            for item in _collected(observations, _ACCOUNT)
            if (value := _observed_account(item)) is not None or not _is_scanned(item)
        ],
        "BANK_PDF_REPORTED_ACCOUNT",
        diagnostics,
    )
    money = [item.raw_value for item in _collected(observations, _OPENING | _CLOSING | _IN | _OUT)]
    currency_values = [
        reported_currency(item.raw_value) for item in _collected(observations, _CURRENCY)
    ]
    if any("€" in value or re.search(r"\bEUR\b", value, re.I) for value in money):
        currency_values.append("EUR")
    currency = _one_value(currency_values, "BANK_PDF_REPORTED_CURRENCY", diagnostics)
    return BankStatementGroupRead(
        id=uuid4(),
        source_id=None,
        account_identifier=identifier,
        currency=currency,
        coverage_start=coverage[0] if coverage else None,
        coverage_end=coverage[1] if coverage else None,
        opening_balance=opening,
        closing_balance=closing,
        source_location=location(1),
        completeness="INCOMPLETE",
        extraction_complete=False,
        diagnostics=diagnostics,
        candidates=candidates,
    )


def reported_currency(raw: str | None) -> str | None:
    if raw is None:
        return None
    value = raw.upper().strip()
    if value in {"€", "EURO", "EUROS"}:
        return "EUR"
    try:
        return _validate_currency(value)
    except ValueError:
        return None


def _scanned_iban(raw: str) -> str | None:
    iban = reported_iban(raw)
    if iban is not None:
        return iban
    # Resolve common OCR letter/digit confusions only in the numeric spans
    # of a Dutch IBAN and only when the corrected value passes its checksum.
    match = re.fullmatch(
        r"NL([0-9OIL]{2})([A-Z]{4})([0-9OIL]{10})", re.sub(r"\s+", "", raw.upper())
    )
    if match is None:
        return None
    digits = str.maketrans({"O": "0", "I": "1", "L": "1"})
    return reported_iban("NL" + match[1].translate(digits) + match[2] + match[3].translate(digits))


def reported_iban(identifier: str | None) -> str | None:
    if identifier is None:
        return None
    try:
        return normalize_iban(identifier)
    except ValueError:
        return None


def additional_rows(
    existing: list[BankCandidateRead], suggestions: list[BankCandidateRead]
) -> list[BankCandidateRead]:
    """Consume each matching printed row once when the model transcribes the whole page."""
    available = suggestions.copy()
    for row in existing:
        dates = {item.observed_date for item in row.date_observations}
        matches = []
        names = []
        for index, suggestion in enumerate(available):
            if suggestion.amount != row.amount or dates.isdisjoint(
                item.observed_date for item in suggestion.date_observations
            ):
                continue
            same_description = bool(
                row.description and suggestion.description
                and row.description.casefold().split() == suggestion.description.casefold().split()
            )
            if (same_description if suggestion.balance_after is None
                else row.balance_after == suggestion.balance_after):
                matches.append(index)
                if same_description:
                    names.append(index)
        if len(matches) > 1:
            # Equal financial anchors can occur in both sources. The original
            # selectable text can identify the provider's copy when unique.
            if len(names) == 1:
                matches = names
            else:
                first = available[matches[0]]
                if any(available[index].model_copy(update={"id": first.id}) != first
                       for index in matches[1:]):
                    return suggestions
        if matches:
            available.pop(matches[0])
    return available


def _coverage_totals(
    observations: list[BankPdfObservation], candidates: list[BankCandidateRead]
) -> list[BankReviewDiagnostic]:
    amounts = [row.amount for row in candidates if row.amount is not None]
    if len(amounts) != len(candidates):
        return []
    return _reported_totals(observations, amounts)


def _closing_total_issues(
    closing: list[BankPdfObservation], expected: Decimal,
) -> list[BankReviewDiagnostic]:
    return [
        issue("BANK_PDF_PAGE_TOTALS", _TOTALS_MESSAGE, item.source_location)
        for item in closing
        if (reported := _printed_amount(item.raw_value)) is not None and reported != expected
    ]


_TOTALS_MESSAGE = (
    "The extracted transaction amounts disagree with the balances or totals printed in the PDF."
)


def statement_closing_diagnostics(
    preview: BankPdfPreviewRead, group: BankStatementGroupRead, movement: Decimal,
) -> list[BankReviewDiagnostic]:
    """Find printed closing discrepancies for the same boundaries used by the posting check."""
    opening, closing = group.opening_balance, group.closing_balance
    if opening is None or closing is None:
        return []
    observations = [item for page in preview.pages for item in page.observations]
    printed_closing = _collected(observations, _CLOSING)
    if (
        {_printed_amount(item.raw_value) for item in _collected(observations, _OPENING)}
        != {opening}
        or {_printed_amount(item.raw_value) for item in printed_closing} != {closing}
    ):
        return []
    matches = _closing_total_issues(printed_closing, opening + movement)
    # Older snapshots also use this code for inflows and outflows. A collision
    # at the same source location cannot identify a closing occurrence.
    return [
        item for item in matches if group.diagnostics.count(item) == matches.count(item)
    ]


def _reported_totals(
    observations: list[BankPdfObservation], amounts: list[Decimal],
) -> list[BankReviewDiagnostic]:
    diagnostics: list[BankReviewDiagnostic] = []
    credits = sum((amount for amount in amounts if amount > 0), Decimal(0))
    debits = -sum((amount for amount in amounts if amount < 0), Decimal(0))
    closing = _collected(observations, _CLOSING)
    opening = {_printed_amount(item.raw_value) for item in _collected(observations, _OPENING)}
    if len(opening) == 1 and (initial := next(iter(opening))) is not None:
        diagnostics.extend(_closing_total_issues(closing, initial + credits - debits))
    for labels, expected in ((_IN, credits), (_OUT, debits)):
        for item in _collected(observations, labels):
            if (reported := _printed_amount(item.raw_value)) is not None and abs(
                reported
            ) != expected:
                diagnostics.append(
                    issue("BANK_PDF_PAGE_TOTALS", _TOTALS_MESSAGE, item.source_location)
                )
    return diagnostics


def summary_totals_reconcile(preview: BankPdfPreviewRead, amounts: list[Decimal]) -> bool:
    """Compare only quantities the annual summary reports with recognized movements."""
    observations = [item for page in preview.pages for item in page.observations]
    return all(
        _matches_row_count(item, len(amounts)) for item in _collected(observations, _COUNT)
    ) and not _reported_totals(observations, amounts)


def supports_coverage_confirmation(
    preview: BankPdfPreviewRead, candidates: list[BankCandidateRead]
) -> bool:
    observations = [observation for page in preview.pages for observation in page.observations]
    counts = _collected(observations, _COUNT)
    return (
        bool(counts)
        and all(_matches_row_count(item, len(candidates)) for item in counts)
        and all(row.amount is not None for row in candidates)
        and all(
            _printed_amount(item.raw_value) is not None
            for item in _collected(observations, _OPENING | _CLOSING | _IN | _OUT)
        )
        and not _coverage_totals(observations, candidates)
    )


def review_pages(
    preview: BankPdfPreviewRead, statement: BankStatementGroupRead,
    *, reviewed_fields: set[str] | None = None,
) -> BankStatementGroupRead:
    pages = preview.pages
    observations = [item for page in pages for item in page.observations]
    diagnostics = [
        item for item in statement.diagnostics
        if not item.code.startswith("BANK_PDF_PAGE_") and item.code not in _REPORTED_CONTEXT_CODES
    ] + reported_statement(pages, []).diagnostics
    if reviewed_fields:
        # A typed owner revision can resolve a field that OCR could not read.
        # Keep selectable or readable conflicting evidence and the raw trace.
        for role, fields in (
            ("opening", {"opening_balance"}),
            ("closing", {"closing_balance"}),
            ("period", {"coverage_start", "coverage_end"}),
        ):
            if fields <= reviewed_fields and all(
                getattr(statement, field) is not None for field in fields
            ):
                readings = _collected(observations, _CONTEXT_LABELS[role])
                if readings and all(
                    _is_scanned(item) and _context_value(item, role) is None for item in readings
                ):
                    code = f"BANK_PDF_REPORTED_{role.upper()}"
                    diagnostics = [item for item in diagnostics if item.code != code]
    if statement.candidates and (empty := _empty_statement_claim(preview)):
        diagnostics.append(issue(
            "BANK_PDF_PAGE_EMPTY_STATEMENT",
            "Transaction rows disagree with the statement's no-transactions declaration.",
            empty.source_location,
        ))
    for page in pages:
        if page.status not in _DONE:
            diagnostics.append(
                issue(
                    "BANK_PDF_PAGE_UNRESOLVED",
                    "Review is incomplete for this PDF page.",
                    page.source_location,
                )
            )
        for observation in page.observations:
            if observation.source_label not in _BLOCKING_ROWS:
                continue
            diagnostics.append(issue(
                "BANK_PDF_PAGE_UNRESOLVED_ROW",
                "An original transaction-shaped line could not be verified.",
                observation.source_location,
            ))
        for observation in _collected(page.observations, {"page"}):
            number = _printed_page_number(observation.raw_value)
            if number and (
                number[0] != page.page_number
                or number[1] is not None and number[1] != preview.total_pages
            ):
                diagnostics.append(
                    issue(
                        "BANK_PDF_PAGE_COUNT",
                        "The printed page number or total disagrees with the original PDF.",
                        observation.source_location,
                    )
                )
    complete = preview.total_pages > 0 and preview.completed_pages == preview.total_pages
    if (complete or not statement.candidates) and not preview.summary_only:
        for item in _collected(observations, _COUNT):
            if not _matches_row_count(item, len(statement.candidates)):
                diagnostics.append(
                    issue(
                        "BANK_PDF_PAGE_ROW_COUNT",
                        "The printed transaction count disagrees with the extracted rows.",
                        item.source_location,
                    )
                )
        if complete:
            diagnostics.extend(_coverage_totals(observations, statement.candidates))
    complete = complete and not any(
        diagnostic.code
        in {
            "BANK_PDF_PAGE_COUNT", "BANK_PDF_PAGE_ROW_COUNT", "BANK_PDF_PAGE_TOTALS",
            "BANK_PDF_PAGE_EMPTY_STATEMENT", "BANK_PDF_PAGE_UNRESOLVED_ROW",
        }
        for diagnostic in diagnostics
    )
    return statement.model_copy(
        update={"extraction_complete": complete, "diagnostics": diagnostics}
    )


def extract(content: bytes) -> PdfExtraction:
    pages: list[BankPdfPageRead] = []
    candidates: list[BankCandidateRead] = []
    columns: list[_Column] = []
    try:
        reader = PdfReader(io.BytesIO(content))
        page_count = len(reader.pages)
        for index in range(page_count):
            try:
                original = reader.pages[index]
                text = original.extract_text(extraction_mode="layout")
            except (*_TEXT_ERRORS, RecursionError):
                original, text = None, ""
            page, rows, columns = _page_text(text, index + 1, columns, original)
            pages.append(page)
            candidates.extend(rows)
    except _TEXT_ERRORS:
        pages.clear()
    if not pages:
        return PdfExtraction(
            progress([], has_rows=False),
            [],
            [issue("BANK_PDF_UNREADABLE_DOCUMENT", "The PDF page count could not be read.")],
        )
    pages, candidates = guard_annual_continuations(pages, candidates)
    pdf = progress(pages, has_rows=bool(candidates))
    return PdfExtraction(pdf, [review_pages(pdf, reported_statement(pages, candidates))], [])


async def inspect_scan(
    content: bytes, page: BankPdfPageRead, *, has_printed_rows: bool,
    single_page: bool = True, deadline: float | None = None,
) -> BankPdfPageRead:
    if deadline is None:
        deadline = monotonic() + _RETRY_SCAN_SECONDS
    text = await bank_pdf_ocr.recognize_page(content, page.page_number, deadline)
    return _scan_reading(
        page, text, has_printed_rows=has_printed_rows, single_page=single_page,
    ) if text else page


async def inspect_scans(content: bytes, extraction: PdfExtraction) -> PdfExtraction:
    if not extraction.statements or not any(
        page.status == "PENDING" for page in extraction.preview.pages
    ):
        return extraction
    (statement,) = extraction.statements
    candidates = statement.candidates
    printed_pages = {row.source_location.page for row in candidates}
    pages = []
    scanned_pages = set()
    deadline = monotonic() + _SCAN_SECONDS
    for page in extraction.preview.pages:
        if page.status == "PENDING" and monotonic() < deadline:
            inspected = await inspect_scan(
                content, page, has_printed_rows=page.page_number in printed_pages,
                single_page=extraction.preview.total_pages == 1, deadline=deadline,
            )
            # An empty result at the overall deadline could have timed out
            # waiting for an OCR worker. Background processing gets a fresh
            # per-page budget in that case, just as for pages never visited.
            if inspected is not page or monotonic() < deadline:
                scanned_pages.add(page.page_number)
            page = inspected
        pages.append(page)
    pages, candidates = guard_annual_continuations(pages, candidates)
    pdf = progress(pages, has_rows=bool(candidates))
    return PdfExtraction(
        pdf, [review_pages(pdf, reported_statement(pages, candidates))], extraction.diagnostics,
        frozenset(scanned_pages),
    )


class PdfModelRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    booking_date: ReviewDate | None = None
    value_date: ReviewDate | None = None
    transaction_date: ReviewDate | None = None
    description: ReviewText | None = Field(default=None, max_length=500)
    transaction_type: ReviewText | None = Field(default=None, max_length=150)
    money_in: ReviewAmount | None = Field(default=None, ge=0)
    money_out: ReviewAmount | None = Field(default=None, ge=0)
    balance_after: ReviewAmount | None = None

    @model_validator(mode="after")
    def sufficient_evidence(self) -> Self:
        if (
            not any((self.booking_date, self.value_date, self.transaction_date))
            or self.money_in is None
            and self.money_out is None
            or self.money_in
            and self.money_out
        ):
            raise ValueError("A PDF suggestion must include an observed date and one direction.")
        return self


class PdfModelPage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[PdfModelRow] = Field(min_length=1, max_length=200)

    def candidates(self, page: int) -> list[BankCandidateRead]:
        result = []
        for row in self.rows:
            # The model supplies no physical row coordinate. Preserve its order
            # while each suggestion anchors to exactly the imaged original page.
            source_location = location(page)
            date_fields: tuple[
                tuple[str, Literal["BOOKING", "VALUE", "TRANSACTION"], date | None], ...
            ] = (
                ("Booking date", "BOOKING", row.booking_date),
                ("Value date", "VALUE", row.value_date),
                ("Transaction date", "TRANSACTION", row.transaction_date),
            )
            dates = [
                BankDateObservation(
                    source_label=label,
                    raw_value=value.isoformat(),
                    meaning=meaning,
                    observed_date=value,
                    source_location=source_location,
                )
                for label, meaning, value in date_fields
                if value is not None
            ]
            result.append(
                BankCandidateRead(
                    id=uuid4(),
                    source_location=source_location,
                    date_observations=dates,
                    booking_date=row.booking_date,
                    value_date=row.value_date,
                    transaction_date=row.transaction_date,
                    amount=(row.money_in or Decimal(0)) - (row.money_out or Decimal(0)),
                    balance_before=None,
                    balance_after=row.balance_after,
                    description=_safe_value(row.description) if row.description else None,
                    reference=None,
                    pdf=BankPdfCandidateRead(
                        transaction_type=_safe_value(row.transaction_type)
                        if row.transaction_type
                        else None,
                        money_in=str(row.money_in) if row.money_in is not None else None,
                        money_out=str(row.money_out) if row.money_out is not None else None,
                        balance_after=str(row.balance_after)
                        if row.balance_after is not None
                        else None,
                    ),
                )
            )
        return result
