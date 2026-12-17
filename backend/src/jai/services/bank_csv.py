"""Read retained CSV bank observations using an explicit column map."""

from __future__ import annotations

import csv
import re
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from itertools import islice, pairwise
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

from pydantic import TypeAdapter, ValidationError

from jai.schemas.bank import BankAmountInput
from jai.schemas.bank_import import (
    BankCandidateRead,
    BankCsvCandidateRead,
    BankCsvColumns,
    BankCsvDateFormat,
    BankCsvDelimiter,
    BankCsvMapping,
    BankCsvPreviewRequest,
    BankCsvStatementRead,
    BankDateObservation,
    BankEvidenceLocation,
    BankMissingReviewField,
    BankReviewDiagnostic,
    BankStatementGroupRead,
)
from jai.schemas.iban import normalize_iban

if TYPE_CHECKING:
    from _csv import _reader

type _Order = Literal["ASCENDING", "DESCENDING"]

_DELIMITERS: tuple[BankCsvDelimiter, ...] = (",", ";", "\t", "|")
_DATE_FORMATS = {
    "YYYY-MM-DD": "%Y-%m-%d",
    "DD-MM-YYYY": "%d-%m-%Y",
    "DD/MM/YYYY": "%d/%m/%Y",
    "MM/DD/YYYY": "%m/%d/%Y",
    "YYYY/MM/DD": "%Y/%m/%d",
}
_DATE_MEANINGS: tuple[tuple[str, Literal["BOOKING", "VALUE", "TRANSACTION"]], ...] = (
    ("booking_date", "BOOKING"),
    ("value_date", "VALUE"),
    ("transaction_date", "TRANSACTION"),
)
_TEXT_COLUMNS: tuple[Literal["description", "reference", "party", "remittance"], ...] = (
    "description", "reference", "party", "remittance",
)
_AMOUNT: TypeAdapter[Decimal] = TypeAdapter(BankAmountInput)
_MOLLIE_HEADERS = {
    "TRANSACTION_DATE",
    "VALUE_DATE",
    "PAYMENT_TYPE",
    "ENTRY_TYPE",
    "COUNTERPARTY",
    "COUNTERPARTY_IBAN",
    "STATUS",
    "DESCRIPTION",
    "REFERENCE",
    "AMOUNT",
    "CURRENCY",
    "BEFORE_BALANCE",
    "AFTER_BALANCE",
}
_ALIASES = {
    "amount": ("amount", "signed_amount", "bedrag"),
    "currency": ("currency", "ccy", "valuta"),
    "direction": ("entry_type", "direction", "debit_credit"),
    "booking_date": ("booking_date", "book_date", "booked_date", "boekdatum"),
    "value_date": ("value_date", "valutadatum"),
    "transaction_date": ("transaction_date", "txn_date", "transactiedatum"),
    "balance_before": ("before_balance", "balance_before"),
    "balance_after": ("after_balance", "balance_after"),
    "description": ("description", "memo", "omschrijving"),
    "reference": ("reference", "payment_reference", "referentie"),
    "party": ("counterparty", "counterparty_name", "tegenpartij"),
    "remittance": ("remittance", "remittance_information"),
    "account_identifier": ("account_iban", "own_iban"),
}
_MODEL_AMOUNTS = {*_ALIASES["amount"], "gross", "gross_amount", "net_amount"}
_MODEL_CURRENCIES = {*_ALIASES["currency"], "currency_code"}
_MODEL_DATES = {
    *(alias for field, _ in _DATE_MEANINGS for alias in _ALIASES[field]),
    "date",
    "booked",
    "booking",
    "transaction",
    "value",
    "datum",
}
_MODEL_HEADERS = {
    *_MODEL_AMOUNTS,
    *_MODEL_CURRENCIES,
    *_MODEL_DATES,
    *(alias for aliases in _ALIASES.values() for alias in aliases),
    *(header.lower() for header in _MOLLIE_HEADERS),
}
_REVIEWABLE_CODES = {
    "BANK_CSV_SOURCE_REQUIRED",
    "BANK_CSV_COVERAGE_REQUIRED",
    "BANK_CSV_BOOKING_DATE_REQUIRED",
    "BANK_CSV_BOUNDARY_REQUIRED",
}


def _location(row: int) -> BankEvidenceLocation:
    return BankEvidenceLocation(kind="ROW", row=row)


def issue(code: str, message: str, row: int | None = None) -> BankReviewDiagnostic:
    return BankReviewDiagnostic(
        code=code,
        severity="BLOCKING",
        message=message,
        location=_location(row) if row is not None else None,
    )


def _open_csv(
    content: bytes, delimiter: BankCsvDelimiter
) -> tuple[_reader | None, int, list[str], list[BankReviewDiagnostic]]:
    try:
        decoded = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, 1, [], [issue("BANK_CSV_ENCODING", "Use a UTF-8 CSV export.", 1)]
    reader = csv.reader(StringIO(decoded, newline=""), delimiter=delimiter, strict=True)
    try:
        for cells in reader:
            if any(cell.strip() for cell in cells):
                headers = [cell.strip() for cell in cells]
                break
        else:
            return None, 1, [], [issue("BANK_CSV_HEADER", "A CSV header is required.", 1)]
    except csv.Error:
        return None, 1, [], [issue("BANK_CSV_HEADER", "The CSV header cannot be parsed.", 1)]
    header_line = reader.line_num
    if not all(headers) or len(set(headers)) != len(headers):
        return (
            None,
            header_line,
            headers,
            [issue("BANK_CSV_HEADER", "CSV headers must be nonempty and unique.", header_line)],
        )
    return reader, header_line, headers, []


def inspect_header(
    content: bytes, delimiter: BankCsvDelimiter | None, *, sample_rows: int = 0
) -> tuple[BankCsvDelimiter, list[str], list[list[str]], list[BankReviewDiagnostic]]:
    detected = _detect_delimiter(content) if delimiter is None else delimiter
    reader, _, headers, diagnostics = _open_csv(content, detected)
    examples = []
    if reader is not None and sample_rows:
        try:
            examples = [row for row in islice(reader, sample_rows) if len(row) == len(headers)]
        except csv.Error:
            pass  # Inspection is header-only. Preview supplies the exact bad row.
    return detected, headers, examples, diagnostics


def _detect_delimiter(content: bytes) -> BankCsvDelimiter:
    try:
        lines = StringIO(content.decode("utf-8-sig"), newline=None)
    except UnicodeDecodeError:
        return ","
    # Sniff only the header, avoiding ambiguous decimal commas in data.
    first_line = next((line for line in lines if line.strip()), "")
    return max(_DELIMITERS, key=lambda candidate: _header_width(first_line, candidate))


def _header_width(line: str, delimiter: BankCsvDelimiter) -> int:
    try:
        return len(next(csv.reader([line], delimiter=delimiter, strict=True), []))
    except csv.Error:
        return 0


def mapped_headers(mapping: BankCsvMapping) -> set[str]:
    return set(mapping.columns.model_dump(exclude_none=True).values())


def _header_key(header: str) -> str:
    return re.sub(r"[\s-]+", "_", header.lower())


def model_headers(headers: list[str]) -> list[str]:
    # A complete set of banking headings is positive evidence of a header row.
    # Arbitrary labels stay available for local mapping and never enter the prompt.
    labels = {
        _header_key(header): header
        for header in headers
        if len(header) <= 80 and header.isprintable() and _header_key(header) in _MODEL_HEADERS
    }
    if not all(
        labels.keys() & required for required in (_MODEL_AMOUNTS, _MODEL_CURRENCIES, _MODEL_DATES)
    ):
        return []
    if any(re.fullmatch(r"[+\-]?[0-9][0-9.,/ :T+\-]*", header) for header in headers):
        return []
    return [header for header in headers if header in labels.values()]


def _sample_date_format(examples: list[str]) -> BankCsvDateFormat:
    for value in examples:
        if re.fullmatch(r"[0-9]{1,2}-[0-9]{1,2}-[0-9]{4}", value):
            return "DD-MM-YYYY"
        if re.fullmatch(r"[0-9]{4}/[0-9]{1,2}/[0-9]{1,2}", value):
            return "YYYY/MM/DD"
        if match := re.fullmatch(r"([0-9]{1,2})/([0-9]{1,2})/[0-9]{4}", value):
            return "MM/DD/YYYY" if int(match[2]) > 12 else "DD/MM/YYYY"
    return "YYYY-MM-DD"


def suggest_mapping(
    delimiter: BankCsvDelimiter, headers: list[str], examples: list[list[str]]
) -> BankCsvMapping | None:
    normalized: dict[str, list[str]] = {}
    for header in headers:
        key = _header_key(header)
        normalized.setdefault(key, []).append(header)
    columns = {}
    for field, aliases in _ALIASES.items():
        matches = [column for alias in aliases for column in normalized.get(alias, ())]
        if len(matches) == 1:
            columns[field] = matches[0]
    mollie = set(headers) == _MOLLIE_HEADERS
    if mollie:
        # The observed Mollie format uses VALUE_DATE for both meanings.
        columns["booking_date"] = "VALUE_DATE"
    try:
        column_map = BankCsvColumns.model_validate(columns)
    except ValidationError:
        return None

    date_values = [
        row[headers.index(columns[field])].strip()
        for field, _ in _DATE_MEANINGS
        if field in columns
        for row in examples
    ]
    amount_values = [
        row[headers.index(columns[field])].strip()
        for field in ("amount", "balance_before", "balance_after")
        if field in columns
        for row in examples
    ]
    decimal_separator: Literal[".", ","] = (
        "," if any(re.search(r",[0-9]{1,2}$", value) for value in amount_values) else "."
    )
    other: Literal[".", ","] = "." if decimal_separator == "," else ","
    grouping_separator: Literal[".", ",", " "] | None = None
    if mollie or any(re.search(re.escape(other) + r"[0-9]{3}(?:$|[.,])", v) for v in amount_values):
        grouping_separator = other
    elif any(re.search(r" [0-9]{3}(?:$|[.,])", v) for v in amount_values):
        grouping_separator = " "
    return BankCsvMapping(
        columns=column_map,
        delimiter=delimiter,
        decimal_separator=decimal_separator,
        grouping_separator=grouping_separator,
        date_format=_sample_date_format(date_values)
        if date_values
        else ("DD-MM-YYYY" if mollie else "YYYY-MM-DD"),
    )


def _parse_money(value: str, mapping: BankCsvMapping) -> Decimal:
    separator = re.escape(mapping.decimal_separator)
    group = mapping.grouping_separator
    whole = r"[0-9]+"
    if group is not None:
        whole = rf"(?:{whole}|[0-9]{{1,3}}(?:{re.escape(group)}[0-9]{{3}})+)"
    if re.fullmatch(rf"[+-]?{whole}(?:{separator}[0-9]+)?", value) is None:
        raise ValueError("Invalid CSV amount.")
    if group is not None:
        value = value.replace(group, "")
    return _AMOUNT.validate_python(value.replace(mapping.decimal_separator, "."))


def _candidate(
    group_id: UUID,
    row: int,
    values: dict[str, str],
    mapping: BankCsvMapping,
) -> tuple[BankCandidateRead, str | None, list[BankReviewDiagnostic]]:
    location = _location(row)
    columns = mapping.columns
    diagnostics: list[BankReviewDiagnostic] = []

    def cell(column: str | None) -> str | None:
        return values[column].strip() or None if column is not None else None

    def money(column: str | None, code: str, *, allow_blank: bool = False) -> Decimal | None:
        if column is None:
            return None
        raw = cell(column)
        if raw is None and allow_blank:
            return None
        try:
            return _parse_money(raw or "", mapping)
        except ValueError:
            diagnostics.append(issue(code, f"Invalid decimal in column {column}.", row))
            return None

    dates: dict[str, date | None] = {}
    observations = []
    for field, meaning in _DATE_MEANINGS:
        header: str | None = getattr(columns, field)
        observed = None
        if header is not None:
            raw = values[header]
            if raw.strip():
                try:
                    observed = datetime.strptime(
                        raw.strip(), _DATE_FORMATS[mapping.date_format]
                    ).date()
                except ValueError:
                    diagnostics.append(
                        issue("BANK_CSV_DATE_INVALID", f"Invalid date in column {header}.", row)
                    )
            observations.append(
                BankDateObservation(
                    source_label=header,
                    raw_value=raw,
                    meaning=meaning,
                    observed_date=observed,
                    source_location=location,
                )
            )
        dates[field] = observed

    raw_currency = cell(columns.currency)
    currency = raw_currency.upper() if raw_currency else None
    if currency != "EUR":
        diagnostics.append(issue("BANK_CSV_CURRENCY", "The row must report EUR.", row))

    direction: Literal["CREDIT", "DEBIT"] | None = None
    if columns.direction is not None:
        token = (cell(columns.direction) or "").casefold()
        if token in {value.casefold() for value in mapping.credit_values}:
            direction = "CREDIT"
        elif token in {value.casefold() for value in mapping.debit_values}:
            direction = "DEBIT"
        else:
            diagnostics.append(issue("BANK_CSV_DIRECTION", "The row direction is unknown.", row))

    amount = money(columns.amount, "BANK_CSV_AMOUNT_INVALID")
    if amount is not None:
        if mapping.amount_mode == "DIRECTION":
            if amount < 0:
                diagnostics.append(
                    issue("BANK_CSV_AMOUNT_SIGN", "Unsigned amount has a negative sign.", row)
                )
            if direction is None or amount < 0:
                amount = None
            elif direction == "DEBIT":
                amount = amount.copy_negate()

    account = None
    if columns.account_identifier is not None:
        try:
            account = normalize_iban(cell(columns.account_identifier) or "")
        except ValueError:
            diagnostics.append(issue("BANK_CSV_ACCOUNT", "The reported IBAN is invalid.", row))
    return (
        BankCandidateRead(
            id=uuid5(group_id, str(row)),
            source_location=location,
            date_observations=observations,
            booking_date=dates["booking_date"],
            value_date=dates["value_date"],
            transaction_date=dates["transaction_date"],
            amount=amount,
            balance_before=money(
                columns.balance_before, "BANK_CSV_BALANCE_INVALID", allow_blank=True
            ),
            balance_after=money(
                columns.balance_after, "BANK_CSV_BALANCE_INVALID", allow_blank=True
            ),
            description=cell(columns.description),
            reference=cell(columns.reference),
            csv=BankCsvCandidateRead(
                currency=currency,
                direction=direction,
                fields=values,
                text_columns={
                    key: header
                    for key in _TEXT_COLUMNS
                    if (header := getattr(columns, key)) is not None
                },
            ),
        ),
        account,
        diagnostics,
    )


def _balance_issues(
    rows: list[BankCandidateRead],
    opening: Decimal | None = None,
    closing: Decimal | None = None,
) -> list[BankReviewDiagnostic]:
    issues = []
    expected = opening
    has_checkpoint = False
    for row in rows:
        location = row.source_location.row
        if row.balance_before is not None:
            if expected is not None and expected != row.balance_before:
                issues.append(_checkpoint_issue(has_checkpoint, location))
            expected = row.balance_before

        expected = (
            expected + row.amount if expected is not None and row.amount is not None else None
        )
        if row.balance_after is not None:
            if expected is not None and expected != row.balance_after:
                issues.append(
                    _checkpoint_issue(has_checkpoint, location)
                    if row.balance_before is None
                    else issue(
                        "BANK_CSV_ROW_BALANCE",
                        "Before balance plus amount differs from after balance.",
                        location,
                    )
                )
            expected = row.balance_after
        has_checkpoint = (
            has_checkpoint or row.balance_before is not None or row.balance_after is not None
        )

    if has_checkpoint and expected is not None and closing is not None and expected != closing:
        issues.append(
            issue(
                "BANK_CSV_BOUNDARY_BALANCE",
                "Closing balance contradicts the running balance.",
                rows[-1].source_location.row,
            )
        )
    return issues


def _checkpoint_issue(has_checkpoint: bool, row: int | None) -> BankReviewDiagnostic:
    if has_checkpoint:
        return issue("BANK_CSV_BALANCE_CHAIN", "Reported balances do not reconcile.", row)
    return issue(
        "BANK_CSV_BOUNDARY_BALANCE", "Opening balance contradicts the running balance.", row
    )


def _booking_order_issues(rows: list[BankCandidateRead]) -> list[BankReviewDiagnostic]:
    issues = []
    dated_rows = [row for row in rows if row.booking_date is not None]
    for before, after in pairwise(dated_rows):
        assert before.booking_date is not None and after.booking_date is not None
        if before.booking_date > after.booking_date:
            issues.append(
                issue(
                    "BANK_CSV_BOOKING_ORDER",
                    "Reported booking dates contradict the selected row order.",
                    after.source_location.row,
                )
            )
    return issues


def _opening(row: BankCandidateRead) -> Decimal | None:
    if row.balance_before is not None:
        return row.balance_before
    if row.balance_after is not None and row.amount is not None:
        return row.balance_after - row.amount
    return None


def _closing(row: BankCandidateRead) -> Decimal | None:
    if row.balance_after is not None:
        return row.balance_after
    if row.balance_before is not None and row.amount is not None:
        return row.balance_before + row.amount
    return None


def _resolve_order(
    rows: list[BankCandidateRead], mapping: BankCsvMapping
) -> tuple[_Order | None, list[BankCandidateRead], list[BankReviewDiagnostic]]:
    if mapping.row_order == "ASCENDING":
        return "ASCENDING", rows, _booking_order_issues(rows)
    reverse = list(reversed(rows))
    if mapping.row_order == "DESCENDING":
        return "DESCENDING", reverse, _booking_order_issues(reverse)
    if len(rows) < 2:
        return "ASCENDING", rows, []
    ascending = _booking_order_issues(rows)
    descending = _booking_order_issues(reverse)
    if ascending and not descending:
        return "DESCENDING", reverse, []
    if descending and not ascending:
        return "ASCENDING", rows, []
    asc_breaks = sum(problem.code != "BANK_CSV_ROW_BALANCE" for problem in _balance_issues(rows))
    desc_breaks = sum(
        problem.code != "BANK_CSV_ROW_BALANCE" for problem in _balance_issues(reverse)
    )
    if not ascending and not descending and asc_breaks == desc_breaks == 0:
        location = rows[0].source_location.row
        return (
            None,
            rows,
            [issue("BANK_CSV_ORDER_AMBIGUOUS", "Select the original CSV row order.", location)],
        )
    if (len(descending), desc_breaks) < (len(ascending), asc_breaks):
        return ("DESCENDING" if not descending and not desc_breaks else None), reverse, descending
    return ("ASCENDING" if not ascending and not asc_breaks else None), rows, ascending


def extract(
    content: bytes, import_id: UUID, body: BankCsvPreviewRequest, source_iban: str | None
) -> BankStatementGroupRead:
    mapping = body.mapping
    group_id = uuid5(import_id, "csv-statement")
    reader, header_line, headers, diagnostics = _open_csv(content, mapping.delimiter)
    candidates = []
    accounts: set[str] = set()
    if reader is not None:
        missing = mapped_headers(mapping).difference(headers)
        if missing:
            diagnostics.append(
                issue(
                    "BANK_CSV_COLUMN_MISSING",
                    f"Mapped columns are missing: {', '.join(sorted(missing))}.",
                    header_line,
                )
            )
        else:
            while True:
                row = reader.line_num + 1
                try:
                    cells = next(reader, None)
                except csv.Error:
                    diagnostics.append(issue("BANK_CSV_ROW_SYNTAX", "Invalid CSV row.", row))
                    break
                if cells is None:
                    break
                if not cells:
                    continue
                if len(cells) != len(headers):
                    diagnostics.append(
                        issue("BANK_CSV_ROW_WIDTH", "The row width differs from the header.", row)
                    )
                    continue
                values = dict(zip(headers, cells, strict=True))
                candidate, account, errors = _candidate(group_id, row, values, mapping)
                candidates.append(candidate)
                diagnostics.extend(errors)
                if account is not None:
                    accounts.add(account)
                    if len(accounts) > 1 or (source_iban is not None and account != source_iban):
                        diagnostics.append(
                            issue(
                                "BANK_CSV_ACCOUNT_MISMATCH",
                                "The reported IBAN conflicts with the statement source.",
                                row,
                            )
                        )
    complete = not diagnostics
    order, rows, _ = _resolve_order(candidates, mapping)
    currencies = {row.csv.currency for row in candidates if row.csv is not None}
    currency = next(iter(currencies)) if len(currencies) == 1 else None
    if not candidates and body.source_id is not None:
        currency = "EUR"
    return BankStatementGroupRead(
        id=group_id,
        source_id=body.source_id,
        account_identifier=next(iter(accounts)) if len(accounts) == 1 else None,
        currency=currency,
        coverage_start=body.coverage_start,
        coverage_end=body.coverage_end,
        opening_balance=_opening(rows[0]) if rows and order else None,
        closing_balance=_closing(rows[-1]) if rows and order else None,
        source_location=_location(header_line),
        completeness="INCOMPLETE",
        diagnostics=diagnostics,
        candidates=candidates,
        extraction_complete=complete,
        csv=BankCsvStatementRead(
            mapping=mapping,
            mapping_confirmed=False,
            mapping_source_id=None,
            mapping_version=None,
            resolved_order=order,
        ),
    )


def review_group(group: BankStatementGroupRead) -> BankStatementGroupRead:
    if group.csv is None:
        return group
    order, rows, order_issues = _resolve_order(group.candidates, group.csv.mapping)
    balance_issues = _balance_issues(
        rows,
        group.opening_balance if order is not None else None,
        group.closing_balance if order is not None else None,
    )
    issues = [*group.diagnostics, *balance_issues, *order_issues]
    missing_targets: tuple[
        tuple[
            Literal[
                "source_id", "coverage_start", "coverage_end", "opening_balance", "closing_balance"
            ],
            UUID | date | Decimal | None,
            str,
        ],
        ...,
    ] = (
        ("source_id", group.source_id, "BANK_CSV_SOURCE_REQUIRED"),
        ("coverage_start", group.coverage_start, "BANK_CSV_COVERAGE_REQUIRED"),
        ("coverage_end", group.coverage_end, "BANK_CSV_COVERAGE_REQUIRED"),
        ("opening_balance", group.opening_balance, "BANK_CSV_BOUNDARY_REQUIRED"),
        ("closing_balance", group.closing_balance, "BANK_CSV_BOUNDARY_REQUIRED"),
    )
    for name, target, code in missing_targets:
        if target is None:
            issues.append(
                BankReviewDiagnostic(
                    code=code,
                    severity="BLOCKING",
                    message=f"Confirm the statement {name}.",
                    location=group.source_location,
                    missing_field=BankMissingReviewField(statement_id=group.id, field=name),
                )
            )
    for balance, edge in (
        (group.opening_balance, rows[0] if rows else None),
        (group.closing_balance, rows[-1] if rows else None),
    ):
        if balance is None:
            continue
        try:
            _AMOUNT.validate_python(balance)
        except ValueError:
            problem = issue(
                "BANK_CSV_BOUNDARY_RANGE",
                "The statement boundary is outside the supported EUR balance range.",
                edge.source_location.row if edge is not None else None,
            )
            issues.append(problem)
            balance_issues.append(problem)

    unknown_amounts = []
    for row in rows:
        location = row.source_location.row
        direction = row.csv.direction if row.csv is not None else None
        if row.amount is not None and (
            (direction == "DEBIT" and row.amount > 0) or (direction == "CREDIT" and row.amount < 0)
        ):
            issues.append(
                issue(
                    "BANK_CSV_AMOUNT_SIGN", "Amount sign contradicts reported direction.", location
                )
            )
        if row.booking_date is None:
            issues.append(
                issue("BANK_CSV_BOOKING_DATE_REQUIRED", "Confirm the row's booking date.", location)
            )
        elif (group.coverage_start is not None and row.booking_date < group.coverage_start) or (
            group.coverage_end is not None and row.booking_date > group.coverage_end
        ):
            issues.append(
                issue(
                    "BANK_CSV_BOOKING_OUTSIDE_COVERAGE",
                    "The booking date is outside the confirmed coverage.",
                    location,
                )
            )
        if row.amount is None:
            unknown_amounts.append(row.source_location)

    has_running_balances = any(
        row.balance_before is not None or row.balance_after is not None for row in rows
    )
    if (
        order is not None
        and group.opening_balance is not None
        and group.closing_balance is not None
        and not unknown_amounts
    ):
        movement = sum((row.amount for row in rows if row.amount is not None), Decimal(0))
        if group.opening_balance + movement != group.closing_balance:
            problem = issue(
                "BANK_CSV_STATEMENT_BALANCE",
                "Opening plus movement differs from closing.",
                group.source_location.row if group.source_location else None,
            )
            issues.append(problem)
            balance_issues.append(problem)

    has_balance_evidence = (
        has_running_balances
        or group.opening_balance is not None
        or group.closing_balance is not None
    )
    if has_balance_evidence:
        issues.extend(
            BankReviewDiagnostic(
                code="BANK_CSV_BALANCE_UNVERIFIED",
                severity="WARNING",
                message="The running balance cannot be verified across this unknown amount.",
                location=location,
            )
            for location in unknown_amounts
        )
    balance_check: Literal["MATCHED", "MISMATCH", "UNVERIFIED"] = "UNVERIFIED"
    if balance_issues:
        balance_check = "MISMATCH"
    elif (
        has_running_balances
        and group.extraction_complete
        and order is not None
        and not order_issues
        and not unknown_amounts
        and group.opening_balance is not None
        and group.closing_balance is not None
    ):
        balance_check = "MATCHED"

    currency = "EUR" if not group.candidates and group.source_id is not None else group.currency
    return group.model_copy(
        update={
            "currency": currency,
            "diagnostics": issues,
            "csv": group.csv.model_copy(
                update={"resolved_order": order, "balance_check": balance_check}
            ),
        }
    )


def confirmation_issues(preview: BankStatementGroupRead) -> list[BankReviewDiagnostic]:
    return [
        problem
        for problem in preview.diagnostics
        if problem.severity == "BLOCKING" and problem.code not in _REVIEWABLE_CODES
    ]


def original_candidate(
    group_id: UUID, row: BankCandidateRead, mapping: BankCsvMapping,
) -> BankCandidateRead:
    assert row.csv is not None and row.source_location.row is not None
    original, _, _ = _candidate(group_id, row.source_location.row, row.csv.fields, mapping)
    return original
