"""Original evidence and candidate validation used by the posting planner."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from jai.schemas.bank_import import (
    BankCamtEntryRead,
    BankCandidateRead,
    BankImportPreviewRead,
    BankReviewDiagnostic,
    BankStatementFormat,
    BankStatementGroupRead,
)
from jai.schemas.bank_posting import BankPostingIssue, BankPostingObservation
from jai.services import bank_camt, bank_csv, bank_pdf

type Identity = tuple[Literal["ACCT_SVCR_REF", "NTRY_REF", "TX_ID"], str, bool]

_NO_REFERENCE = {"NOTPROVIDED", "NONREF", "NOREFFORITEM", "NOTAVAILABLE", "UNKNOWN"}


@dataclass(frozen=True)
class OriginalBankFile:
    storage_key: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class Candidate:
    observation: BankPostingObservation
    identities: frozenset[Identity]
    reversal: bool | None
    original: BankCandidateRead | None
    neighbors: tuple[tuple[Literal["BEFORE", "AFTER"], BankCandidateRead], ...] = ()
    establishes_entry: bool = False
    original_file: OriginalBankFile | None = None


def meaningful_reference(value: str | None) -> bool:
    return bool(value and value.upper() not in _NO_REFERENCE and "\x00" not in value)


def _stable_reference(value: str) -> bool:
    # ISO bank and detail references use Max35Text. Keep placeholders as raw evidence.
    return len(value) <= 35 and meaningful_reference(value)


def source_candidate(
    group: BankStatementGroupRead, reviewed: BankCandidateRead, original: BankCandidateRead | None
) -> BankCandidateRead | None:
    if reviewed.csv is not None and group.csv is not None:
        return bank_csv.original_candidate(group.id, reviewed, group.csv.mapping)
    return original


def _tx_id(entry: BankCamtEntryRead, amount: Decimal | None) -> str | None:
    detail = bank_camt.single_transaction_detail(entry.entry_details, entry.external_details)
    if detail is None:
        return None
    if any(
        observed.kind in {"DETAIL_AMOUNT", "TRANSACTION_AMOUNT"} and observed.amount is None
        for observed in detail.amount_observations
    ):
        return None
    if detail.amount is not None and (
        amount is None or detail.currency != "EUR" or detail.amount != abs(amount)
    ):
        return None
    if detail.direction is not None and entry.direction != detail.direction:
        return None
    ids = [ref.value for ref in detail.references if ref.kind == "TxId"]
    return ids[0] if len(ids) == 1 and _stable_reference(ids[0]) else None


def reversal(row: BankCandidateRead) -> bool | None:
    return (row.camt.reversal or False) if row.camt is not None else None


def identities(row: BankCandidateRead) -> frozenset[Identity]:
    entry = row.camt
    if entry is None:
        return frozenset()
    reversed_entry = entry.reversal or False
    keys: set[Identity] = set()
    kinds: tuple[tuple[Literal["ACCT_SVCR_REF", "NTRY_REF"], str], ...] = (
        ("ACCT_SVCR_REF", "AcctSvcrRef"),
        ("NTRY_REF", "NtryRef"),
    )
    for kind, label in kinds:
        values = [ref.value for ref in entry.references if ref.kind == label]
        if len(values) == 1 and _stable_reference(values[0]):
            keys.add((kind, values[0], reversed_entry))
    if (tx_id := _tx_id(entry, row.amount)) is not None:
        keys.add(("TX_ID", tx_id, reversed_entry))
    return frozenset(keys)


def observation(
    import_id: UUID,
    review_version: int,
    statement_id: UUID,
    filename: str,
    format_name: BankStatementFormat,
    row: BankCandidateRead,
) -> BankPostingObservation:
    return BankPostingObservation(
        import_id=import_id,
        review_version=review_version,
        statement_id=statement_id,
        candidate_id=row.id,
        filename=filename,
        format=format_name,
        location=row.source_location,
        amount=row.amount,
        booking_date=row.booking_date,
        value_date=row.value_date,
        transaction_date=row.transaction_date,
        balance_before=row.balance_before,
        balance_after=row.balance_after,
        description=row.description,
        reference=row.reference,
    )


def _same_reported_dates(row: BankCandidateRead) -> bool:
    reviewed = {
        "BOOKING": row.booking_date,
        "VALUE": row.value_date,
        "TRANSACTION": row.transaction_date,
    }
    return all(
        evidence.observed_date is None
        or evidence.meaning == "UNKNOWN"
        or reviewed[evidence.meaning] == evidence.observed_date
        for evidence in row.date_observations
    )


def _same_reported_money(group: BankStatementGroupRead, row: BankCandidateRead) -> bool:
    if row.camt is not None and row.camt.reported_amount is not None:
        reported = row.camt.reported_amount.amount
        return reported is None or reported == row.amount
    if row.csv is not None and group.csv is not None:
        original = bank_csv.original_candidate(group.id, row, group.csv.mapping)
        observed = original.amount, original.balance_before, original.balance_after
        reviewed = row.amount, row.balance_before, row.balance_after
        return all(
            raw is None or raw == value for raw, value in zip(observed, reviewed, strict=True)
        )
    return True


def _running_agrees(
    rows: list[BankCandidateRead],
    opening: Decimal,
    closing: Decimal,
) -> bool:
    balance = opening
    for row in rows:
        if row.amount is None or row.balance_before not in {None, balance}:
            return False
        balance += row.amount
        if row.balance_after not in {None, balance}:
            return False
    return balance == closing


def _camt_finance(
    group: BankStatementGroupRead,
    raw: BankStatementGroupRead | None,
) -> list[BankPostingIssue]:
    assert group.camt is not None
    if raw is None or raw.camt is None:
        return [
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="The reviewed group cannot be found in the XML.",
            )
        ]
    if (raw.coverage_start is not None and raw.coverage_start != group.coverage_start) or (
        raw.coverage_end is not None and raw.coverage_end != group.coverage_end
    ):
        return [
            BankPostingIssue(
                code="UNRESOLVED_DATE",
                message="The reviewed period contradicts the XML.",
            )
        ]
    if not bank_camt.covers_full_days(raw.camt, group.coverage_start):
        return [
            BankPostingIssue(
                code="UNRESOLVED_DATE",
                message="The original XML reports a partial day. Provide full-day coverage.",
            )
        ]
    boundaries = raw.opening_balance, raw.closing_balance
    reviewed = group.opening_balance, group.closing_balance
    for original, selected in zip(boundaries, reviewed, strict=True):
        if original is not None and original != selected:
            return [
                BankPostingIssue(
                    code="BALANCE_MISMATCH",
                    message="The reviewed balance contradicts the XML.",
                    expected_balance=original,
                    reported_balance=selected,
                )
            ]
    summary = [issue for issue in raw.diagnostics if issue.code == "BANK_CAMT_SUMMARY_TOTAL"]
    if summary:
        return [
            BankPostingIssue(
                code="BALANCE_MISMATCH",
                message="The XML transaction totals do not reconcile.",
                review_diagnostics=summary,
            )
        ]
    if group.camt.balance_check != "MATCHED":
        return [
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="The reviewed XML boundaries are unverified.",
                review_diagnostics=[
                    issue for issue in group.diagnostics
                    if issue.code in {
                        "BANK_CAMT_UNVERIFIED_BALANCES", "BANK_CAMT_BALANCE_MISMATCH",
                    }
                ],
            )
        ]
    return []


def _period_money(
    group: BankStatementGroupRead,
    preview: BankImportPreviewRead,
    movement: Decimal | None,
) -> list[BankPostingIssue]:
    opening, closing = group.opening_balance, group.closing_balance
    if opening is None or closing is None or movement is None:
        return [
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="Verify the opening, movements and closing balance.",
                review_diagnostics=[
                    issue for issue in group.diagnostics
                    if issue.missing_field is not None
                    and issue.missing_field.field in {
                        "opening_balance", "closing_balance", "amount",
                    }
                ],
            )
        ]
    if opening + movement != closing:
        if preview.pdf is not None:
            diagnostics = bank_pdf.statement_closing_diagnostics(preview.pdf, group, movement)
        else:
            balance_code = {
                "CAMT": "BANK_CAMT_BALANCE_MISMATCH",
                "CSV": "BANK_CSV_STATEMENT_BALANCE",
            }.get(preview.file.format)
            diagnostics = [
                issue for issue in group.diagnostics
                if issue.code == balance_code and issue.location == group.source_location
            ]
        return [
            BankPostingIssue(
                code="BALANCE_MISMATCH",
                message="Opening plus signed movements differs from the statement closing.",
                expected_balance=opening + movement,
                reported_balance=closing,
                review_diagnostics=diagnostics,
            )
        ]
    if preview.file.format == "PDF" and not any(
        _running_agrees(rows, opening, closing)
        for rows in (group.candidates, list(reversed(group.candidates)))
    ):
        return [
            BankPostingIssue(
                code="BALANCE_MISMATCH",
                message="The PDF running balances do not reconcile.",
            )
        ]
    if group.csv is not None and (
        not group.csv.mapping_confirmed or group.csv.resolved_order is None
    ):
        return [
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="Confirm the CSV mapping and chronological order.",
            )
        ]
    return []


def validation_issues(
    group: BankStatementGroupRead,
    preview: BankImportPreviewRead,
    movement: Decimal | None,
    raw_camt: BankStatementGroupRead | None,
) -> list[BankPostingIssue]:
    if preview.pdf is not None and preview.pdf.summary_only:
        return [
            BankPostingIssue(
                code="SUMMARY_ONLY",
                message="A financial summary cannot establish booked movements or empty coverage.",
            )
        ]
    issues = _period_money(group, preview, movement)
    if group.camt is not None:
        issues.extend(_camt_finance(group, raw_camt))
    issues.extend(_reviewed_fields_issues(group, preview, raw_camt=raw_camt))
    return issues


def reviewed_bookings_reconcile(
    group: BankStatementGroupRead,
    preview: BankImportPreviewRead,
    movement: Decimal,
) -> bool:
    """Test whether stored review evidence can support a comparison of booked facts."""
    if preview.pdf is not None and preview.pdf.summary_only:
        return False
    if group.camt is not None and (
        group.camt.balance_check != "MATCHED"
        or not bank_camt.covers_full_days(group.camt, group.coverage_start)
    ):
        return False
    return not (
        _period_money(group, preview, movement) or _reviewed_fields_issues(group, preview)
    )


def _reviewed_fields_issues(
    group: BankStatementGroupRead, preview: BankImportPreviewRead,
    *, raw_camt: BankStatementGroupRead | None = None,
) -> list[BankPostingIssue]:
    issues = []
    booking_diagnostics: dict[UUID, list[BankReviewDiagnostic]] = {}
    for issue in group.diagnostics:
        target = issue.missing_field or issue.review_target
        if (
            target is not None and target.field == "booking_date"
            and target.statement_id == group.id and target.candidate_id is not None
        ):
            booking_diagnostics.setdefault(target.candidate_id, []).append(issue)
    if (
        group.completeness != "COMPLETE"
        or group.extraction_complete is False
        or group.coverage_start is None
        or group.coverage_end is None
        or group.coverage_start > group.coverage_end
    ):
        ordered = (
            group.coverage_start is None or group.coverage_end is None
            or group.coverage_start <= group.coverage_end
        )
        diagnostics = [
            issue for issue in group.diagnostics if issue.severity == "BLOCKING"
        ]
        issues.append(
            BankPostingIssue(
                code="REVIEW_INCOMPLETE",
                message="Resolve the findings in this account review.",
                review_diagnostics=diagnostics if (
                    ordered and group.completeness != "PENDING" and (
                        group.extraction_complete is not False
                        or any(issue.missing_field is None for issue in diagnostics)
                    )
                ) else [],
            )
        )
    if group.currency != "EUR":
        account_currency_paths = set()
        if (
            group.currency is not None and raw_camt is not None
            and raw_camt.currency == group.currency and raw_camt.camt is not None
        ):
            # Assembled CAMT pages agree on currency. Row and balance locations
            # do not independently establish the currency stated by the account.
            account_currency_paths = {
                f"{page.source_location.xml_path}/Acct/Ccy"
                for page in raw_camt.camt.pages if page.source_location.xml_path is not None
            }
        issues.append(
            BankPostingIssue(
                code="CURRENCY_MISMATCH",
                message="Check the currency in the original statement. Bank imports require EUR.",
                review_diagnostics=[
                    issue for issue in group.diagnostics
                    if issue.code == "BANK_CAMT_UNSUPPORTED_CURRENCY"
                    and issue.location is not None
                    and issue.location.xml_path in account_currency_paths
                ],
            )
        )
    for row in group.candidates:
        if not _same_reported_money(group, row):
            issues.append(
                BankPostingIssue(
                    code="BALANCE_MISMATCH",
                    message="The reviewed amounts contradict the original row.",
                    candidate_id=row.id,
                )
            )
        dates_agree = _same_reported_dates(row)
        missing_booking = row.booking_date is None and preview.file.format != "PDF"
        outside = _booking_outside(row.booking_date, group.coverage_start, group.coverage_end)
        if not dates_agree or missing_booking or outside:
            issues.append(
                BankPostingIssue(
                    code="UNRESOLVED_DATE",
                    message="Verify the booking date and the separate observed date meanings.",
                    candidate_id=row.id,
                    review_diagnostics=[
                        item for item in booking_diagnostics.get(row.id, [])
                        if dates_agree and (
                            (missing_booking and item.missing_field is not None)
                            or (outside and item.review_target is not None)
                        )
                    ],
                )
            )
    return issues


def _booking_outside(booking: date | None, start: date | None, end: date | None) -> bool:
    return booking is not None and (
        (start is not None and booking < start) or (end is not None and booking > end)
    )


def reported_account_iban(group: BankStatementGroupRead) -> str | None:
    if group.camt is not None:
        return group.camt.account_iban
    if group.csv is not None:
        return group.account_identifier
    return bank_pdf.reported_iban(group.account_identifier)


def matches_account(group: BankStatementGroupRead, iban: str) -> bool:
    reported = reported_account_iban(group)
    return reported is None or reported == iban
