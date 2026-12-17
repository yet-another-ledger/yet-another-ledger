"""Extract CAMT.053 statement evidence without creating ledger entries."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from itertools import accumulate
from typing import Literal
from uuid import UUID, uuid4
from xml.etree import ElementTree as ET

from pydantic import TypeAdapter, ValidationError

from jai.schemas.bank import BankAmountInput
from jai.schemas.bank_import import (
    BankCamtBalanceObservation,
    BankCamtBatchRead,
    BankCamtBoundaryRead,
    BankCamtDetailAmountKind,
    BankCamtDetailAmountRead,
    BankCamtEntryCountRead,
    BankCamtEntryCountScopeRead,
    BankCamtEntryDetailsRead,
    BankCamtEntryRead,
    BankCamtExternalDetailsRead,
    BankCamtReference,
    BankCamtRemittanceDocumentRead,
    BankCamtReportedAmountRead,
    BankCamtStatementPageRead,
    BankCamtStatementRead,
    BankCamtTransactionDetail,
    BankCandidateRead,
    BankDateObservation,
    BankEvidenceLocation,
    BankMissingReviewField,
    BankReviewDiagnostic,
    BankStatementGroupRead,
)
from jai.schemas.iban import normalize_iban

type _Version = Literal["camt.053.001.02", "camt.053.001.08"]
type _Direction = Literal["CRDT", "DBIT"]
type _CountKind = Literal["TOTAL", "CRDT", "DBIT"]
type _CountEntry = tuple[tuple[tuple[str, str], ...], str | None, _Direction | None]
type _Timestamp = tuple[datetime, str]

_NAMESPACE = "urn:iso:std:iso:20022:tech:xsd:"
_VERSIONS: dict[str, _Version] = {
    f"{_NAMESPACE}camt.053.001.02": "camt.053.001.02",
    f"{_NAMESPACE}camt.053.001.08": "camt.053.001.08",
}
_ROOT_PATH = "/Document[1]"
_MESSAGE_PATH = f"{_ROOT_PATH}/BkToCstmrStmt[1]"
_EUR_AMOUNT: TypeAdapter[BankAmountInput] = TypeAdapter(BankAmountInput)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:Z|[+-]\d{2}:\d{2})?", re.ASCII)
_DATETIME = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(?P<fraction>\d+))?(?:Z|[+-]\d{2}:\d{2})?",
    re.ASCII,
)
_AMOUNT = re.compile(r"(?:\+)?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_TRANSACTION_DATES = ("RltdDts/TxDtTm", "RltdDts/TxDt", "CardTx/Tx/Indv/TxId/TxDtTm")
_DETAIL_REFERENCES: tuple[str, ...] = (
    "Refs/AcctSvcrRef",
    "Refs/TxId",
    "Refs/EndToEndId",
    "Refs/InstrId",
    "Refs/MndtId",
    "Refs/PmtInfId",
    "Refs/UETR",
    "CardTx/Tx/Indv/TxId/TxRef",
    "Refs/MsgId",
    "Refs/ClrSysRef",
    "Refs/ChqNb",
)
_V08_DETAIL_REFERENCES = (
    "Refs/AcctOwnrTxId",
    "Refs/AcctSvcrTxId",
    "Refs/MktInfrstrctrTxId",
    "Refs/PrcgId",
)
_AMOUNT_DETAIL_ROLES: tuple[tuple[BankCamtDetailAmountKind, str], ...] = (
    ("INSTRUCTED_AMOUNT", "InstdAmt"),
    ("TRANSACTION_AMOUNT", "TxAmt"),
    ("COUNTER_VALUE_AMOUNT", "CntrValAmt"),
    ("ANNOUNCED_POSTING_AMOUNT", "AnncdPstngAmt"),
    ("PROPRIETARY_AMOUNT", "PrtryAmt"),
)
_NON_BOOKED_STATUSES = {"PDNG", "INFO", "FUTR"}
_BOOKED_BALANCE_CODES = {"OPBD", "CLBD", "ITBD"}
_BALANCE_ISSUES = {
    "BANK_CAMT_UNVERIFIED_BALANCES",
    "BANK_CAMT_BALANCE_MISMATCH",
    "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE",
    "BANK_CAMT_BALANCE_DATES",
    "BANK_CAMT_INTERIM_BALANCE_MISMATCH",
    "BANK_CAMT_DAILY_BALANCE_MISMATCH",
    "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
}
_COUNT_TAGS: tuple[tuple[_CountKind, str], ...] = (
    ("TOTAL", "TtlNtries"),
    ("CRDT", "TtlCdtNtries"),
    ("DBIT", "TtlDbtNtries"),
)
_CODE_COUNT_TAGS: tuple[tuple[_CountKind, str], ...] = (
    ("TOTAL", "NbOfNtries"),
    ("CRDT", "CdtNtries/NbOfNtries"),
    ("DBIT", "DbtNtries/NbOfNtries"),
)
_CODE_FIELDS = (
    "Domn/Cd",
    "Domn/Fmly/Cd",
    "Domn/Fmly/SubFmlyCd",
    "Prtry/Cd",
    "Prtry/Issr",
)


class _StatementTree(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        # Reject the entire DTD before it can define entities or expand content.
        raise ET.ParseError("A CAMT statement cannot include a document type definition.")


@dataclass(frozen=True)
class CamtExtraction:
    statements: list[BankStatementGroupRead]
    diagnostics: list[BankReviewDiagnostic]


@dataclass(frozen=True)
class _Page:
    node: ET.Element
    path: str
    evidence: BankCamtStatementPageRead
    pagination_valid: bool
    account: str | None
    account_key: tuple[str | None, ...] | None
    iban: str | None
    currency: str | None
    balances: list[BankCamtBalanceObservation]
    entries: list[ET.Element]
    candidates: list[BankCandidateRead]
    issues: list[BankReviewDiagnostic]


def _location(path: str) -> BankEvidenceLocation:
    return BankEvidenceLocation(kind="XML", xml_path=path)


def _parent_xml_path(location: BankEvidenceLocation) -> str:
    return (location.xml_path or "").rsplit("/", 1)[0]


def _issue(
    code: str,
    message: str,
    path: str | None,
    *,
    severity: Literal["INFO", "WARNING", "BLOCKING"] = "BLOCKING",
    missing_field: BankMissingReviewField | None = None,
) -> BankReviewDiagnostic:
    return BankReviewDiagnostic(
        code=code,
        severity=severity,
        message=message,
        location=_location(path) if path else None,
        missing_field=missing_field,
    )


def _xml_text(element: ET.Element | None) -> str | None:
    if element is not None and not len(element) and element.text:
        return element.text.strip() or None
    return None


def _reported_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    try:
        if _DATETIME.fullmatch(raw):
            # Keep the issuer's calendar date even if the timestamp crosses
            # midnight when viewed in a different time zone.
            return datetime.fromisoformat(raw).date()
        if _DATE.fullmatch(raw):
            return date.fromisoformat(raw[:10])
    except ValueError:
        pass
    return None


def _amount(element: ET.Element | None) -> tuple[Decimal | None, str | None]:
    if element is None:
        return None, None
    currency = element.get("Ccy")
    raw = _xml_text(element)
    if not raw or len(raw) > 32 or not _AMOUNT.fullmatch(raw):
        return None, currency
    amount = Decimal(raw)
    if currency == "EUR":
        try:
            _EUR_AMOUNT.validate_python(amount)
        except ValidationError:
            return None, currency
    return amount, currency


def _signed(amount: Decimal | None, direction: _Direction | None) -> Decimal | None:
    if amount is None or direction is None:
        return None
    return amount.copy_negate() if direction == "DBIT" and amount else amount


def _reported_amount(node: ET.Element, path: str) -> BankCamtReportedAmountRead:
    amount, currency = _amount(node)
    return BankCamtReportedAmountRead(
        source_location=_location(path),
        amount=amount,
        currency=currency,
        raw_value="".join(node.itertext()),
    )


def _reported_count(raw: str | None) -> int | None:
    return int(raw) if raw is not None and re.fullmatch(r"[0-9]{1,15}", raw) else None


def single_transaction_detail(
    blocks: list[BankCamtEntryDetailsRead],
    external_details: BankCamtExternalDetailsRead | None,
) -> BankCamtTransactionDetail | None:
    # One visible transaction proves little if some details are reported separately
    # or there are other blocks that may contain undisclosed transactions.
    if external_details is not None or len(blocks) != 1:
        return None
    [block] = blocks
    # In a batch, require an explicit total of one in addition to the local detail.
    if block.batch is not None and block.batch.transaction_count != 1:
        return None
    return block.transaction_details[0] if len(block.transaction_details) == 1 else None


class _Reader:
    def __init__(self, namespace: str, version: _Version) -> None:
        self.namespace = namespace
        self.namespaces = {"": namespace}
        self.version = version
        self.status_selector = "Sts" if version == "camt.053.001.02" else "Sts/Cd"

    def find(self, node: ET.Element, selector: str) -> ET.Element | None:
        return node.find(selector, self.namespaces)

    def all(self, node: ET.Element, selector: str) -> list[ET.Element]:
        return node.findall(selector, self.namespaces)

    def text(self, node: ET.Element, selector: str) -> str | None:
        return _xml_text(self.find(node, selector))

    def direction(self, node: ET.Element) -> _Direction | None:
        match self.text(node, "CdtDbtInd"):
            case "DBIT":
                return "DBIT"
            case "CRDT":
                return "CRDT"
        return None

    def dates(
        self,
        node: ET.Element,
        path: str,
        selectors: tuple[str, ...],
        meaning: Literal["BOOKING", "VALUE", "TRANSACTION", "UNKNOWN"],
    ) -> list[BankDateObservation]:
        observations: list[BankDateObservation] = []
        for selector in selectors:
            for index, item in enumerate(self.all(node, selector), start=1):
                raw = _xml_text(item) or ""
                observations.append(
                    BankDateObservation(
                        source_label=selector,
                        raw_value=raw,
                        meaning=meaning,
                        observed_date=_reported_date(raw),
                        source_location=_location(
                            f"{path}/{selector}" + (f"[{index}]" if index > 1 else "")
                        ),
                    )
                )
        return observations

    def references(
        self, node: ET.Element, path: str, selectors: tuple[str, ...]
    ) -> list[BankCamtReference]:
        return [
            BankCamtReference(
                kind=selector.rsplit("/", 1)[-1],
                value=value,
                location=_location(f"{path}/{selector}" + (f"[{index}]" if index > 1 else "")),
            )
            for selector in selectors
            for index, item in enumerate(self.all(node, selector), start=1)
            if (value := _xml_text(item)) is not None
        ]

    def detail_references(self, node: ET.Element, path: str) -> list[BankCamtReference]:
        selectors = _DETAIL_REFERENCES
        if self.version == "camt.053.001.08":
            selectors += _V08_DETAIL_REFERENCES
        references = self.references(node, path, selectors)
        for index, item in enumerate(self.all(node, "Refs/Prtry"), start=1):
            value = self.text(item, "Ref")
            if value is not None:
                references.append(
                    BankCamtReference(
                        kind="Prtry",
                        proprietary_type=self.text(item, "Tp"),
                        value=value,
                        location=_location(f"{path}/Refs/Prtry[{index}]/Ref"),
                    )
                )
        return references

    def remittance_fields(self, node: ET.Element, path: str) -> list[BankCamtReference]:
        fields = self.references(node, path, ("RmtInf/Ustrd",))
        sections = self.all(node, "RmtInf/Strd")
        for selector in ("CdtrRefInf/Ref", "AddtlRmtInf"):
            for index, section in enumerate(sections, start=1):
                fields.extend(self.references(section, f"{path}/RmtInf/Strd[{index}]", (selector,)))
        return fields

    def party_names(self, node: ET.Element, path: str) -> list[BankCamtReference]:
        fields = []
        name_path = "Nm" if self.version == "camt.053.001.02" else "Pty/Nm"
        for role in ("Dbtr", "Cdtr"):
            selector = f"RltdPties/{role}/{name_path}"
            names = self.references(node, path, (selector,))
            if len(names) == 1 and len(self.all(node, f"RltdPties/{role}")) == 1:
                fields.append(names[0].model_copy(update={"kind": role}))
        return fields

    def remittance_documents(
        self, node: ET.Element, path: str
    ) -> list[BankCamtRemittanceDocumentRead]:
        documents = []
        for section_index, section in enumerate(self.all(node, "RmtInf/Strd"), start=1):
            for index, document in enumerate(self.all(section, "RfrdDocInf"), start=1):
                number = self.text(document, "Nb")
                if number is None:
                    continue
                location = f"{path}/RmtInf/Strd[{section_index}]/RfrdDocInf[{index}]"
                documents.append(
                    BankCamtRemittanceDocumentRead(
                        number=number,
                        source_location=_location(f"{location}/Nb"),
                        type_fields=self.references(
                            document, location, ("Tp/CdOrPrtry/Cd", "Tp/CdOrPrtry/Prtry", "Tp/Issr")
                        ),
                    )
                )
        return documents

    def external_details(
        self, node: ET.Element, path: str
    ) -> BankCamtExternalDetailsRead | None:
        marker = self.find(node, "AddtlInfInd")
        if marker is None:
            return None
        location = f"{path}/AddtlInfInd"
        return BankCamtExternalDetailsRead(
            source_location=_location(location),
            message_fields=self.references(marker, location, ("MsgNmId", "MsgId")),
        )

    def amount_details(self, node: ET.Element, path: str) -> list[BankCamtDetailAmountRead]:
        observations = []
        for kind, tag in _AMOUNT_DETAIL_ROLES:
            selector = f"AmtDtls/{tag}"
            for index, role in enumerate(self.all(node, selector), start=1):
                proprietary = kind == "PROPRIETARY_AMOUNT"
                suffix = f"[{index}]" if proprietary or index > 1 else ""
                for amount_index, item in enumerate(self.all(role, "Amt"), start=1):
                    amount_suffix = f"[{amount_index}]" if amount_index > 1 else ""
                    location = f"{path}/{selector}{suffix}/Amt{amount_suffix}"
                    evidence = _reported_amount(item, location)
                    observations.append(
                        BankCamtDetailAmountRead(
                            **evidence.model_dump(),
                            kind=kind,
                            proprietary_type=self.text(role, "Tp") if proprietary else None,
                        )
                    )
        return observations

    def detail(self, node: ET.Element, path: str) -> BankCamtTransactionDetail:
        remittance = self.remittance_fields(node, path)
        direct = [
            BankCamtDetailAmountRead(
                **_reported_amount(
                    item, f"{path}/Amt" + (f"[{index}]" if index > 1 else "")
                ).model_dump(),
                kind="DETAIL_AMOUNT",
            )
            for index, item in enumerate(self.all(node, "Amt"), start=1)
        ]
        amounts = direct + self.amount_details(node, path)
        # Keep the existing convenience fields tied to direct Amt, then TxAmt.
        primary = next(
            (item for item in amounts if item.kind in {"DETAIL_AMOUNT", "TRANSACTION_AMOUNT"}),
            None,
        )
        return BankCamtTransactionDetail(
            source_location=_location(path),
            amount=primary.amount if primary else None,
            currency=primary.currency if primary else None,
            amount_observations=amounts,
            direction=self.direction(node),
            remittance=[item.value for item in remittance],
            remittance_fields=remittance,
            party_names=self.party_names(node, path),
            remittance_documents=self.remittance_documents(node, path),
            references=self.detail_references(node, path),
            date_observations=self.dates(
                node,
                path,
                _TRANSACTION_DATES,
                "TRANSACTION",
            ),
        )

    def candidate(
        self, node: ET.Element, path: str, issues: list[BankReviewDiagnostic]
    ) -> BankCandidateRead:
        amount_node = self.find(node, "Amt")
        reported = _reported_amount(amount_node, f"{path}/Amt") if amount_node is not None else None
        direction = self.direction(node)
        reversal = None
        if (indicator := self.find(node, "RvslInd")) is not None:
            reversal = {"true": True, "1": True, "false": False, "0": False}.get(
                _xml_text(indicator) or ""
            )
            if reversal is None or len(self.all(node, "RvslInd")) != 1:
                issues.append(_issue(
                    "BANK_CAMT_REVERSAL_INDICATOR",
                    "The reversal indicator is invalid or repeated.",
                    f"{path}/RvslInd",
                ))
        amount = _signed(reported.amount, direction) if reported else None
        if reported is not None:
            reported = reported.model_copy(update={"amount": amount})
        references = self.references(node, path, ("AcctSvcrRef", "NtryRef"))
        remittance_fields = self.remittance_fields(node, path)
        remittance = [item.value for item in remittance_fields]
        external_details = self.external_details(node, path)
        blocks = [
            self.entry_details(block, f"{path}/NtryDtls[{index}]", issues)
            for index, block in enumerate(self.all(node, "NtryDtls"), start=1)
        ]
        details = [detail for block in blocks for detail in block.transaction_details]
        booking = self.dates(node, path, ("BookgDt/Dt", "BookgDt/DtTm"), "BOOKING")
        value = self.dates(node, path, ("ValDt/Dt", "ValDt/DtTm"), "VALUE")
        transaction = self.dates(node, path, _TRANSACTION_DATES, "TRANSACTION")
        detail_notes: list[str] = []
        detail_refs: list[BankCamtReference] = []
        single = single_transaction_detail(blocks, external_details)
        if single is not None:
            if not transaction:
                transaction = single.date_observations
            detail_notes = single.remittance
            detail_refs = [ref for ref in single.references if ref.kind != "Prtry"]
        return BankCandidateRead(
            id=uuid4(),
            source_location=_location(path),
            date_observations=booking + value + transaction,
            booking_date=_single_date(booking),
            value_date=_single_date(value),
            transaction_date=_single_date(transaction),
            amount=amount,
            balance_before=None,
            balance_after=None,
            description=(
                self.text(node, "AddtlNtryInf") or "\n".join(remittance or detail_notes) or None
            ),
            reference=next((ref.value for ref in references or detail_refs), None),
            camt=BankCamtEntryRead(
                currency=reported.currency if reported else None,
                direction=direction,
                reversal=reversal,
                reported_amount=reported,
                amount_observations=self.amount_details(node, path),
                references=references,
                remittance=remittance,
                remittance_fields=remittance_fields,
                external_details=external_details,
                transaction_details=details,
                entry_details=blocks,
            ),
        )

    def entry_details(
        self, node: ET.Element, path: str, issues: list[BankReviewDiagnostic]
    ) -> BankCamtEntryDetailsRead:
        transactions = self.all(node, "TxDtls")
        batch = self.find(node, "Btch")
        evidence = None
        if batch is not None:
            batch_path = f"{path}/Btch"
            amount_node = self.find(batch, "TtlAmt")
            reported = (
                _reported_amount(amount_node, f"{batch_path}/TtlAmt")
                if amount_node is not None
                else None
            )
            count_node = self.find(batch, "NbOfTxs")
            count_path = f"{batch_path}/NbOfTxs"
            raw_count = "".join(count_node.itertext()) if count_node is not None else None
            count = (
                _reported_count(raw_count)
                if count_node is not None and not len(count_node)
                else None
            )
            count_location = _location(count_path) if count_node is not None else None
            # TxDtls may be omitted. A reported total is an upper bound for the details we see.
            if count_node is not None and count is None:
                issues.append(
                    _issue(
                        "BANK_CAMT_INVALID_BATCH_COUNT",
                        "The batch reports an invalid transaction count.",
                        count_path,
                    )
                )
            elif count is not None and len(transactions) > count:
                issues.append(
                    _issue(
                        "BANK_CAMT_BATCH_COUNT_MISMATCH",
                        "The batch reports fewer transactions than the original contains.",
                        count_path,
                    )
                )
            evidence = BankCamtBatchRead(
                source_location=_location(batch_path),
                references=self.references(batch, batch_path, ("MsgId", "PmtInfId")),
                transaction_count=count,
                raw_transaction_count=raw_count,
                transaction_count_location=count_location,
                amount=reported.amount if reported else None,
                currency=reported.currency if reported else None,
                direction=self.direction(batch),
                reported_amount=reported,
            )
        return BankCamtEntryDetailsRead(
            source_location=_location(path),
            batch=evidence,
            transaction_details=[
                self.detail(detail, f"{path}/TxDtls[{index}]")
                for index, detail in enumerate(transactions, start=1)
            ],
        )

    def pagination(self, parent: ET.Element, selector: str) -> tuple[int | None, bool | None, bool]:
        pages = self.all(parent, selector)
        if not pages:
            return None, None, True
        page = pages[0]
        number = _reported_count(self.text(page, "PgNb"))
        last = {"true": True, "1": True, "false": False, "0": False}.get(
            self.text(page, "LastPgInd") or ""
        )
        valid = len(pages) == 1 and number is not None and number > 0 and last is not None
        return number, last, valid

    def balance(self, node: ET.Element, path: str) -> BankCamtBalanceObservation:
        amount_node = self.find(node, "Amt")
        amount, currency = _amount(amount_node)
        direction = self.direction(node)
        observations = self.dates(node, path, ("Dt/Dt", "Dt/DtTm"), "UNKNOWN")
        observed = observations[0] if len(observations) == 1 else None
        return BankCamtBalanceObservation(
            source_location=_location(path),
            date_location=observed.source_location if observed else None,
            raw_date=observed.raw_value if observed else None,
            observed_date=observed.observed_date if observed else None,
            amount=_signed(amount, direction),
            currency=currency,
            code=self.text(node, "Tp/CdOrPrtry/Cd"),
            subtype=self.text(node, "Tp/SubTp/Cd"),
            proprietary_code=self.text(node, "Tp/CdOrPrtry/Prtry"),
            proprietary_subtype=self.text(node, "Tp/SubTp/Prtry"),
            direction=direction,
            raw_amount=_xml_text(amount_node),
            date_observations=observations,
        )

    def previous_closing_balance(
        self, pages: list[_Page], start: date | None, issues: list[BankReviewDiagnostic]
    ) -> None:
        if not any(_statement_balance(item, "PRCD") for page in pages for item in page.balances):
            return
        previous: list[BankCamtBalanceObservation] = []
        opening: list[BankCamtBalanceObservation] = []
        initial_issues = len(issues)
        for page in pages:
            for item, node in zip(page.balances, self.all(page.node, "Bal"), strict=True):
                if _statement_balance(item, "PRCD"):
                    previous.append(item)
                elif _statement_balance(item, "OPBD") and (
                    start is None or item.observed_date is None or item.observed_date <= start
                ):
                    # Later daily OPBD readings do not open the statement's original period.
                    opening.append(item)
                else:
                    continue
                self.review_previous_close_reading(node, item, issues)

        if not opening:
            issues.append(
                _issue(
                    "BANK_CAMT_PREVIOUS_CLOSE_UNVERIFIED",
                    "No original opening booked balance establishes this previous close.",
                    previous[0].source_location.xml_path,
                )
            )
            return
        if len(issues) == initial_issues:
            _compare_previous_close(previous, opening, issues)

    def review_previous_close_reading(
        self,
        node: ET.Element,
        item: BankCamtBalanceObservation,
        issues: list[BankReviewDiagnostic],
    ) -> None:
        path = item.source_location.xml_path
        dates = item.date_observations
        date_path = f"{path}/Dt"
        if dates and dates[-1].source_location is not None:
            date_path = dates[-1].source_location.xml_path or date_path
        for selector in ("Amt", "CdtDbtInd", "Dt"):
            if len(self.all(node, selector)) > 1:
                issues.append(
                    _issue(
                        "BANK_CAMT_PREVIOUS_CLOSE_UNVERIFIED",
                        "The reported booked balance contains a repeated field.",
                        f"{path}/{selector}[2]",
                    )
                )
        for valid, location, field in (
            (item.direction is not None, f"{path}/CdtDbtInd", "credit/debit direction"),
            (_amount(self.find(node, "Amt"))[0] is not None, f"{path}/Amt", "amount"),
            (
                re.fullmatch(r"[A-Z]{3}", item.currency or "") is not None,
                f"{path}/Amt/@Ccy",
                "currency",
            ),
            (
                len(dates) == 1
                and item.observed_date is not None
                and (dates[0].source_label == "Dt/DtTm") == (_timestamp(item.raw_date) is not None),
                date_path,
                "date",
            ),
        ):
            if not valid:
                issues.append(
                    _issue(
                        "BANK_CAMT_PREVIOUS_CLOSE_UNVERIFIED",
                        f"The reported booked balance has missing or invalid {field} evidence.",
                        location,
                    )
                )

    def entries(
        self, entries: list[ET.Element], path: str, issues: list[BankReviewDiagnostic]
    ) -> list[BankCandidateRead]:
        candidates = []
        for index, entry in enumerate(entries, start=1):
            entry_path = f"{path}/Ntry[{index}]"
            status = self.text(entry, self.status_selector)
            if status == "BOOK":
                candidates.append(self.candidate(entry, entry_path, issues))
                continue
            if status in _NON_BOOKED_STATUSES:
                issues.append(
                    _issue(
                        "BANK_CAMT_PENDING_ENTRY",
                        "An entry that is not booked was excluded from booked movement.",
                        f"{entry_path}/{self.status_selector}",
                        severity="INFO",
                    )
                )
            else:
                issues.append(
                    _issue(
                        "BANK_CAMT_UNKNOWN_ENTRY_STATUS",
                        "The status of this entry could not be established.",
                        f"{entry_path}/Sts",
                    )
                )
        return candidates

    def page(self, node: ET.Element, path: str) -> _Page:
        ib = self.text(node, "Acct/Id/IBAN")
        other = self.text(node, "Acct/Id/Othr/Id")
        account = ib or other
        iban = None
        account_key: tuple[str | None, ...] | None = None
        issues: list[BankReviewDiagnostic] = []
        if ib is not None:
            try:
                iban = normalize_iban(ib)
                account = iban
                account_key = ("IBAN", iban)
            except ValueError:
                issues.append(
                    _issue(
                        "BANK_CAMT_INVALID_IBAN",
                        "The reported IBAN is invalid.",
                        f"{path}/Acct/Id/IBAN",
                    )
                )
        elif other is not None:
            account_key = ("OTHER", other) + tuple(
                self.text(node, selector)
                for selector in (
                    "Acct/Id/Othr/SchmeNm/Cd",
                    "Acct/Id/Othr/SchmeNm/Prtry",
                    "Acct/Id/Othr/Issr",
                    "Acct/Svcr/FinInstnId/BICFI",
                    "Acct/Svcr/FinInstnId/ClrSysMmbId/ClrSysId/Cd",
                    "Acct/Svcr/FinInstnId/ClrSysMmbId/MmbId",
                    "Acct/Svcr/FinInstnId/Othr/Id",
                )
            )

        number, last, valid = self.pagination(node, "StmtPgntn")
        page_evidence = BankCamtStatementPageRead(
            source_location=_location(path),
            statement_reference=self.text(node, "Id"),
            electronic_sequence_number=self.text(node, "ElctrncSeqNb"),
            pagination_location=(
                _location(f"{path}/StmtPgntn[1]")
                if self.find(node, "StmtPgntn") is not None
                else None
            ),
            page_number=number,
            last_page=last,
            coverage_observations=self.dates(
                node, path, ("FrToDt/FrDtTm", "FrToDt/ToDtTm"), "UNKNOWN"
            ),
        )
        entries = self.all(node, "Ntry")
        return _Page(
            node=node,
            path=path,
            evidence=page_evidence,
            pagination_valid=valid,
            account=account,
            account_key=account_key,
            iban=iban,
            currency=self.text(node, "Acct/Ccy"),
            balances=[
                self.balance(balance, f"{path}/Bal[{index}]")
                for index, balance in enumerate(self.all(node, "Bal"), start=1)
            ],
            entries=entries,
            candidates=self.entries(entries, path, issues),
            issues=issues,
        )

    def statement(
        self, pages: list[_Page], *, complete: bool, page_issue: BankReviewDiagnostic | None = None
    ) -> BankStatementGroupRead:
        first = pages[0]
        path = first.path
        issues = ([page_issue] if page_issue is not None else []) + [
            issue for page in pages for issue in page.issues
        ]
        start_evidence, end_evidence = _page_period(pages, issues)
        start = start_evidence.observed_date if start_evidence is not None else None
        end = end_evidence.observed_date if end_evidence is not None else None
        balances = [balance for page in pages for balance in page.balances]
        boundary_evidence = [balance for balance in balances if balance.code in {"OPBD", "CLBD"}]
        opening, closing = _boundaries(boundary_evidence, start, end, issues)
        # Compare the bank's original observations before review amounts can be edited.
        self.previous_closing_balance(pages, start, issues)
        candidates = [candidate for page in pages for candidate in page.candidates]
        currency = _review_currency(pages, issues)
        group_id = uuid4()
        _missing_fields(group_id, start, end, opening, closing, candidates, path, issues)
        counts = self.reported_counts(pages, complete, issues)
        if complete:
            self.reported_totals(pages, issues)
        return BankStatementGroupRead(
            id=group_id,
            source_id=None,
            account_identifier=first.account,
            currency=currency,
            coverage_start=start,
            coverage_end=end,
            opening_balance=opening.amount if opening else None,
            closing_balance=closing.amount if closing else None,
            source_location=_location(path),
            completeness="INCOMPLETE",
            diagnostics=issues,
            candidates=candidates,
            extraction_complete=complete,
            camt=BankCamtStatementRead(
                version=self.version,
                statement_reference=first.evidence.statement_reference,
                account_iban=first.iban,
                opening_boundary=_boundary_view(opening),
                closing_boundary=_boundary_view(closing),
                balance_check="UNVERIFIED",
                booked_movement=None,
                pages=[page.evidence for page in pages],
                balance_observations=balances,
                entry_counts=counts,
            ),
        )

    def reported_counts(
        self, pages: list[_Page], complete: bool, issues: list[BankReviewDiagnostic]
    ) -> list[BankCamtEntryCountRead]:
        # CGI puts statement-wide totals on the first page. Count parent entries
        # across those pages, using the reported direction even for zero amounts.
        observed = Counter(self.direction(entry) for page in pages for entry in page.entries)
        counts: list[BankCamtEntryCountRead] = []
        code_entries: Counter[_CountEntry] | None = None
        for page in pages:
            for kind, tag in _COUNT_TAGS:
                selector = f"TxsSummry/{tag}/NbOfNtries"
                for index, node in enumerate(self.all(page.node, selector), start=1):
                    location = f"{page.path}/{selector}" + (f"[{index}]" if index > 1 else "")
                    minimum = observed.total() if kind == "TOTAL" else observed[kind]
                    maximum = minimum if kind == "TOTAL" else minimum + observed[None]
                    counts.append(
                        _review_count(node, location, kind, (minimum, maximum), complete, issues)
                    )
            selector = "TxsSummry/TtlNtriesPerBkTxCd"
            for index, summary in enumerate(self.all(page.node, selector), start=1):
                if code_entries is None:
                    code_entries = Counter(
                        (
                            tuple(self.transaction_code(entry).items()),
                            self.text(entry, self.status_selector),
                            self.direction(entry),
                        )
                        for report_page in pages
                        for entry in report_page.entries
                    )
                path = f"{page.path}/{selector}[{index}]"
                code = self.transaction_code(summary)
                scope = self.count_scope(summary, path, code)
                bounds = _code_count_bounds(code, scope, code_entries) if complete else {}
                for kind, count_tag in _CODE_COUNT_TAGS:
                    for number, node in enumerate(self.all(summary, count_tag), start=1):
                        suffix = f"[{number}]" if number > 1 else ""
                        counts.append(
                            _review_count(
                                node,
                                f"{path}/{count_tag}{suffix}",
                                kind,
                                bounds.get(kind),
                                complete,
                                issues,
                                scope,
                            )
                        )
        return counts

    def reported_totals(self, pages: list[_Page], issues: list[BankReviewDiagnostic]) -> None:
        entries = [entry for page in pages for entry in page.entries]
        signed_amounts = [self.summary_entry_amount(entry) for entry in entries]
        credit, debit = _summary_amounts(signed_amounts)
        for page in pages:
            summary_path = f"{page.path}/TxsSummry"
            for summary in self.all(page.node, "TxsSummry"):
                for total in self.all(summary, "TtlNtries"):
                    self.check_summary_totals(
                        total, f"{summary_path}/TtlNtries", credit, debit, issues, by_code=False
                    )
                for tag, amount in (("TtlCdtNtries", credit), ("TtlDbtNtries", debit)):
                    for total in self.all(summary, tag):
                        self.check_summary_sum(
                            total, f"{summary_path}/{tag}", "Sum", amount, issues
                        )
                for index, code_total in enumerate(
                    self.all(summary, "TtlNtriesPerBkTxCd"), start=1
                ):
                    if not any(self.find(code_total, field) is not None for field in (
                        "Sum", "TtlNetNtry", "TtlNetNtryAmt", "CdtDbtInd",
                        "CdtNtries/Sum", "DbtNtries/Sum",
                    )):
                        continue
                    path = f"{summary_path}/TtlNtriesPerBkTxCd[{index}]"
                    scoped = self.code_summary_amounts(code_total, path, entries, signed_amounts)
                    self.check_summary_totals(code_total, path, *scoped, issues, by_code=True)

    def summary_entry_amount(self, entry: ET.Element) -> Decimal | None:
        amount, currency = _amount(self.find(entry, "Amt"))
        if currency != "EUR" or len(self.all(entry, "Amt")) != 1:
            return None
        if len(self.all(entry, "CdtDbtInd")) != 1:
            return None
        return _signed(amount, self.direction(entry))

    def code_summary_amounts(
        self, summary: ET.Element, path: str, entries: list[ET.Element],
        amounts: list[Decimal | None],
    ) -> tuple[Decimal | None, Decimal | None]:
        code = self.transaction_code(summary)
        scope = self.count_scope(summary, path, code)
        if not _supported_code_scope(code, scope):
            return None, None
        selected = []
        for entry, amount in zip(entries, amounts, strict=True):
            matches = _in_code_scope(
                code, scope, self.transaction_code(entry), self.text(entry, self.status_selector)
            )
            if matches is None:
                return None, None
            if matches:
                selected.append(amount)
        return _summary_amounts(selected)

    def check_summary_sum(
        self, summary: ET.Element, path: str, selector: str, expected: Decimal | None,
        issues: list[BankReviewDiagnostic],
    ) -> None:
        amounts = self.all(summary, selector)
        if amounts and (
            len(amounts) != 1 or expected is None or _summary_value(amounts[0]) != expected
        ):
            issues.append(_summary_issue(f"{path}/{selector}"))

    def check_summary_totals(
        self, summary: ET.Element, path: str, credit: Decimal | None, debit: Decimal | None,
        issues: list[BankReviewDiagnostic], *, by_code: bool,
    ) -> None:
        gross, net = (
            (credit + debit, credit - debit) if credit is not None and debit is not None
            else (None, None)
        )
        self.check_summary_sum(summary, path, "Sum", gross, issues)
        if by_code:
            self.check_summary_sum(summary, path, "CdtNtries/Sum", credit, issues)
            self.check_summary_sum(summary, path, "DbtNtries/Sum", debit, issues)

        nested = self.all(summary, "TtlNetNtry")
        flat_amounts = self.all(summary, "TtlNetNtryAmt")
        flat_directions = self.all(summary, "CdtDbtInd")
        if not (nested or flat_amounts or flat_directions):
            return
        if self.version == "camt.053.001.02":
            selector = "TtlNetNtryAmt"
            valid_shape = not nested
            amounts, direction_parent = flat_amounts, summary
        else:
            selector = "TtlNetNtry"
            valid_shape = len(nested) == 1 and not (flat_amounts or flat_directions)
            direction_parent = nested[0] if valid_shape else summary
            amounts = self.all(direction_parent, "Amt")
        direction = (
            self.direction(direction_parent)
            if len(self.all(direction_parent, "CdtDbtInd")) == 1 else None
        )
        reported = _signed(_summary_value(amounts[0]), direction) if len(amounts) == 1 else None
        if not valid_shape or net is None or reported != net:
            issues.append(_summary_issue(f"{path}/{selector}"))

    def transaction_code(self, node: ET.Element) -> dict[str, str]:
        return {
            field: value
            for field in _CODE_FIELDS
            if (value := self.text(node, f"BkTxCd/{field}")) is not None
        }

    def count_scope(
        self, summary: ET.Element, path: str, code: dict[str, str]
    ) -> BankCamtEntryCountScopeRead:
        forecast = self.find(summary, "FcstInd")
        return BankCamtEntryCountScopeRead(
            source_location=_location(path),
            code_fields=[
                BankCamtReference(
                    kind=field, value=value, location=_location(f"{path}/BkTxCd/{field}")
                )
                for field, value in code.items()
            ],
            forecast_indicator=(
                BankCamtReference(
                    kind="FcstInd",
                    value=_xml_text(forecast) or "",
                    location=_location(f"{path}/FcstInd"),
                )
                if forecast is not None
                else None
            ),
            summary_date_location=_location(f"{path}/Dt")
            if self.find(summary, "Dt") is not None
            else None,
            date_observations=self.dates(summary, path, ("Dt/Dt", "Dt/DtTm"), "UNKNOWN"),
        )


def _supported_code_scope(
    reported_code: dict[str, str], scope: BankCamtEntryCountScopeRead,
) -> bool:
    forecast = scope.forecast_indicator
    has_domain = all(field in reported_code for field in _CODE_FIELDS[:3])
    # The ISO summary date does not identify a booking cutoff, and a
    # forecast does not map to a parent status.
    return (
        (has_domain or "Prtry/Cd" in reported_code)
        and scope.summary_date_location is None
        and (forecast is None or forecast.value in {"false", "0"})
    )


def _in_code_scope(
    reported_code: dict[str, str], scope: BankCamtEntryCountScopeRead,
    actual_code: dict[str, str], status: str | None,
) -> bool | None:
    if any(actual_code[field] != value
           for field, value in reported_code.items() if field in actual_code):
        return False
    forecast = scope.forecast_indicator
    if forecast is not None and status in _NON_BOOKED_STATUSES:
        return False
    if reported_code.keys() <= actual_code.keys() and (forecast is None or status == "BOOK"):
        return True
    return None


def _summary_amounts(amounts: list[Decimal | None]) -> tuple[Decimal | None, Decimal | None]:
    credit = debit = Decimal(0)
    for amount in amounts:
        if amount is None:
            return None, None
        if amount >= 0:
            credit += amount
        else:
            debit -= amount
    return credit, debit


def _summary_value(node: ET.Element) -> Decimal | None:
    raw = _xml_text(node) or ""
    if len(node) or len(raw) > 32 or not _AMOUNT.fullmatch(raw) or node.get("Ccy", "EUR") != "EUR":
        return None
    return Decimal(raw)


def _summary_issue(path: str) -> BankReviewDiagnostic:
    return _issue(
        "BANK_CAMT_SUMMARY_TOTAL",
        "The reported entry total cannot be reconciled with the original entries.",
        path,
    )


def _code_count_bounds(
    reported_code: dict[str, str],
    scope: BankCamtEntryCountScopeRead,
    entries: Counter[_CountEntry],
) -> dict[_CountKind, tuple[int, int]]:
    if not _supported_code_scope(reported_code, scope):
        return {}
    minimum: Counter[_CountKind] = Counter()
    maximum: Counter[_CountKind] = Counter()
    for (fields, status, direction), count in entries.items():
        definite = _in_code_scope(reported_code, scope, dict(fields), status)
        if definite is False:
            continue
        maximum["TOTAL"] += count
        if definite:
            minimum["TOTAL"] += count
        if direction is None:
            maximum["CRDT"] += count
            maximum["DBIT"] += count
        else:
            maximum[direction] += count
            if definite:
                minimum[direction] += count
    return {kind: (minimum[kind], maximum[kind]) for kind, _ in _CODE_COUNT_TAGS}


def _review_count(
    node: ET.Element,
    path: str,
    kind: _CountKind,
    bounds: tuple[int, int] | None,
    complete: bool,
    issues: list[BankReviewDiagnostic],
    scope: BankCamtEntryCountScopeRead | None = None,
) -> BankCamtEntryCountRead:
    raw = _xml_text(node) or ""
    reported = _reported_count(raw)
    exact = bounds is not None and bounds[0] == bounds[1]
    if reported is None or (
        complete and bounds is not None and not bounds[0] <= reported <= bounds[1]
    ):
        issues.append(
            _issue(
                "BANK_CAMT_ENTRY_COUNT_MISMATCH",
                "The reported entry count is invalid or differs from the entries.",
                path,
            )
        )
    elif complete and not exact:
        issues.append(
            _issue(
                "BANK_CAMT_UNVERIFIED_ENTRY_COUNT",
                "The available entry evidence cannot establish the basis for the reported count.",
                path,
            )
        )
    return BankCamtEntryCountRead(
        source_location=_location(path),
        kind=kind,
        raw_value=raw,
        reported_count=reported,
        observed_count=bounds[0] if complete and bounds is not None and exact else None,
        transaction_code_scope=scope,
    )


def _single_date(observations: list[BankDateObservation]) -> date | None:
    dates = {item.observed_date for item in observations}
    return dates.pop() if len(dates) == 1 else None


def _timestamp(raw: str | None) -> _Timestamp | None:
    match = _DATETIME.fullmatch(raw) if raw is not None else None
    if match is None:
        return None
    try:
        value = datetime.fromisoformat(match[0])
    except ValueError:
        return None
    # datetime keeps six fractional digits. CAMT can report finer instants.
    return value, (match["fraction"] or "")[6:].rstrip("0")


def _timestamp_order(a: _Timestamp | None, b: _Timestamp | None) -> int | None:
    if a is None or b is None or (a[0].tzinfo is None) != (b[0].tzinfo is None):
        return None
    return (a > b) - (a < b)


def _time_order(left: str | None, right: str | None) -> int | None:
    return _timestamp_order(_timestamp(left), _timestamp(right))


def _same_date_evidence(left: BankDateObservation, right: BankDateObservation) -> bool:
    return left.observed_date == right.observed_date and (
        left.raw_value == right.raw_value or _time_order(left.raw_value, right.raw_value) == 0
    )


def _period_observations(pages: list[_Page], tag: str) -> list[BankDateObservation]:
    return [
        item
        for page in pages
        for item in page.evidence.coverage_observations
        if item.source_label == f"FrToDt/{tag}"
    ]


def _page_period(
    pages: list[_Page], issues: list[BankReviewDiagnostic]
) -> tuple[BankDateObservation | None, BankDateObservation | None]:
    start, end = (_period_observations(pages, tag) for tag in ("FrDtTm", "ToDtTm"))
    for group in (start, end):
        if group and any(not _same_date_evidence(group[0], item) for item in group[1:]):
            issues.append(
                _issue(
                    "BANK_CAMT_CONFLICTING_COVERAGE",
                    "The statement reports conflicting coverage boundaries.",
                    group[0].source_location.xml_path
                    if group[0].source_location
                    else pages[0].path,
                )
            )
            return None, None
    first = start[0] if start else None
    last = end[0] if end else None
    if first is not None and last is not None:
        a, b = first.observed_date, last.observed_date
        order = _time_order(first.raw_value, last.raw_value)
        if order == 1 or (a is not None and b is not None and a > b):
            issues.append(
                _issue(
                    "BANK_CAMT_COVERAGE_ORDER",
                    "The reported coverage ends before it starts and must be reviewed.",
                    _parent_xml_path(last.source_location) if last.source_location else None,
                    severity="BLOCKING" if order == 1 else "WARNING",
                )
            )
            return None, None
    return first, last


def _boundary_view(balance: BankCamtBalanceObservation | None) -> BankCamtBoundaryRead | None:
    if balance is None:
        return None
    return BankCamtBoundaryRead.model_validate(balance.model_dump())


def _balance_equivalent(a: BankCamtBoundaryRead, b: BankCamtBoundaryRead) -> bool:
    return (
        a.amount == b.amount
        and a.currency == b.currency
        and a.observed_date == b.observed_date
        and _time_order(a.raw_date, b.raw_date) in {None, 0}
    )


def _statement_balance(item: BankCamtBalanceObservation, code: str) -> bool:
    return item.code == code and item.subtype is None and item.proprietary_subtype is None


def _compare_previous_close(
    previous: list[BankCamtBalanceObservation],
    opening: list[BankCamtBalanceObservation],
    issues: list[BankReviewDiagnostic],
) -> None:
    initial_issues = len(issues)
    for readings in (previous, opening):
        first = readings[0]
        for item in readings[1:]:
            if _balance_equivalent(first, item) and (
                first.raw_date == item.raw_date or _time_order(first.raw_date, item.raw_date) == 0
            ):
                continue
            issues.append(
                _issue(
                    "BANK_CAMT_PREVIOUS_CLOSE_UNVERIFIED",
                    "Several distinct original booked balances could establish this transition.",
                    item.source_location.xml_path,
                )
            )
    if len(issues) != initial_issues:
        return

    prior, current = previous[0], opening[0]
    assert prior.observed_date is not None and current.observed_date is not None
    path = prior.source_location.xml_path
    time_order = _time_order(prior.raw_date, current.raw_date)
    prior_is_late = (
        time_order == 1 if time_order is not None else prior.observed_date > current.observed_date
    )
    for conflict, location, field in (
        (prior.currency != current.currency, f"{path}/Amt/@Ccy", "currencies"),
        (prior.amount != current.amount, f"{path}/Amt", "amounts"),
        (prior_is_late, (prior.date_location or prior.source_location).xml_path, "dates"),
    ):
        if conflict:
            issues.append(
                _issue(
                    "BANK_CAMT_PREVIOUS_CLOSE_MISMATCH",
                    f"The reported previous closing and opening booked {field} conflict.",
                    location,
                )
            )


def _boundaries(
    balances: list[BankCamtBalanceObservation],
    start: date | None,
    end: date | None,
    issues: list[BankReviewDiagnostic],
) -> tuple[BankCamtBalanceObservation | None, BankCamtBalanceObservation | None]:
    by_type: dict[str, dict[date | None, BankCamtBalanceObservation]] = {
        "OPBD": {},
        "CLBD": {},
    }
    for balance in balances:
        if balance.subtype == "INTM" or balance.code not in by_type:
            continue
        values = by_type[balance.code]
        day = balance.observed_date
        previous = values.get(day)
        time_order = _time_order(previous.raw_date, balance.raw_date) if previous else None
        if time_order in {-1, 1}:
            # Keep other timed readings as independent daily checkpoints.
            prefer_later = balance.code == "CLBD" or (
                day is not None and start is not None and day < start
            )
            if time_order == (-1 if prefer_later else 1):
                values[day] = balance
            continue
        if previous is not None and not _balance_equivalent(previous, balance):
            issues.append(
                _issue(
                    "BANK_CAMT_AMBIGUOUS_BALANCE",
                    "The statement reports conflicting booked balances for the same date.",
                    balance.source_location.xml_path,
                )
            )
        elif previous is None or _timestamp(balance.raw_date) is not None:
            values[day] = balance

    opening, closing = by_type["OPBD"], by_type["CLBD"]
    opening_dates = sorted(day for day in opening if day is not None)
    closing_dates = sorted(day for day in closing if day is not None)
    prior = [day for day in opening_dates if start is not None and day <= start]
    first_day = prior[-1] if prior else (opening_dates[0] if opening_dates else None)
    last_day = (
        end
        if end is not None and end in closing
        else (closing_dates[-1] if closing_dates else None)
    )
    return opening.get(first_day), closing.get(last_day)


def _page_money(page: _Page) -> list[tuple[str | None, str | None]]:
    return [
        (balance.currency, balance.source_location.xml_path)
        for balance in page.balances
        if balance.code in {"OPBD", "CLBD"}
    ] + [
        (candidate.camt.currency, candidate.source_location.xml_path)
        for candidate in page.candidates
        if candidate.camt is not None
    ]


def _reported_currencies(pages: list[_Page]) -> set[str]:
    return {
        currency
        for page in pages
        for currency in [page.currency, *(value for value, _ in _page_money(page))]
        if currency is not None
    }


def _review_currency(pages: list[_Page], issues: list[BankReviewDiagnostic]) -> str | None:
    reported = _reported_currencies(pages)
    for page in pages:
        monetary_items = _page_money(page)
        # An interim reading must corroborate the established account currency.
        monetary_items.extend(
            (balance.currency, balance.source_location.xml_path)
            for balance in page.balances
            if balance.code == "ITBD"
        )
        if page.currency is not None:
            monetary_items.append((page.currency, f"{page.path}/Acct/Ccy"))
        for currency, location in monetary_items:
            if currency not in {None, "EUR"}:
                issues.append(
                    _issue(
                        "BANK_CAMT_UNSUPPORTED_CURRENCY",
                        "The account balance or booked entry is not denominated in EUR.",
                        location,
                    )
                )
            elif currency is None:
                issues.append(
                    _issue(
                        "BANK_CAMT_UNKNOWN_CURRENCY",
                        "The currency of this account balance or booked entry is missing.",
                        location,
                    )
                )
    if not reported:
        issues.append(
            _issue(
                "BANK_CAMT_UNKNOWN_CURRENCY",
                "The account currency is unknown.",
                f"{pages[0].path}/Acct",
            )
        )
    return next(iter(reported)) if len(reported) == 1 else pages[0].currency


def _page_issue(page: _Page, conflicting: bool = False) -> BankReviewDiagnostic:
    location = page.evidence.pagination_location
    if conflicting:
        return _issue(
            "BANK_CAMT_CONFLICTING_PAGES",
            "Statement page numbering, coverage or currency is inconsistent.",
            location.xml_path if location else page.path,
        )
    return _issue(
        "BANK_CAMT_MISSING_PAGES",
        "This file does not establish that all CAMT pages are present.",
        location.xml_path if location else page.path,
    )


def _assemble_pages(
    reader: _Reader, pages: list[_Page], *, message_complete: bool
) -> list[BankStatementGroupRead]:
    buckets: dict[tuple[object, ...], list[_Page]] = {}
    for page in pages:
        evidence = page.evidence
        sequence = _reported_count(evidence.electronic_sequence_number)
        identity = (
            ("SEQUENCE", sequence)
            if sequence is not None
            else ("STATEMENT", evidence.statement_reference)
        )
        key: tuple[object, ...] = (page.path,)
        if page.account_key and identity[1] is not None:
            key = (page.account_key, identity)
        buckets.setdefault(key, []).append(page)

    groups: list[BankStatementGroupRead] = []
    for fragments in buckets.values():
        if all(page.evidence.pagination_location is None for page in fragments):
            groups.extend(reader.statement([page], complete=message_complete) for page in fragments)
            continue
        numbered = sorted(fragments, key=lambda page: page.evidence.page_number or 0)
        numbers = [page.evidence.page_number for page in numbered]
        terminals = [page for page in numbered if page.evidence.last_page]
        period_conflict = any(
            series and any(not _same_date_evidence(series[0], item) for item in series[1:])
            for series in (_period_observations(numbered, tag) for tag in ("FrDtTm", "ToDtTm"))
        )
        conflicting = (
            len(numbers) != len(set(numbers))
            or None in numbers
            or len(terminals) > 1
            or (bool(terminals) and terminals[0] is not numbered[-1])
            or (len(numbered) > 1 and (period_conflict or len(_reported_currencies(numbered)) > 1))
            or any(not page.pagination_valid for page in numbered)
        )
        complete = (
            not conflicting and len(terminals) == 1 and numbers == list(range(1, len(numbered) + 1))
        )
        if complete:
            groups.append(reader.statement(numbered, complete=message_complete))
        else:
            for page in fragments:
                groups.append(
                    reader.statement(
                        [page], complete=False, page_issue=_page_issue(page, conflicting)
                    )
                )
    return groups


def _missing_fields(
    group_id: UUID,
    start: date | None,
    end: date | None,
    opening: BankCamtBoundaryRead | None,
    closing: BankCamtBoundaryRead | None,
    candidates: list[BankCandidateRead],
    path: str,
    issues: list[BankReviewDiagnostic],
) -> None:
    fields: tuple[
        tuple[
            Literal["coverage_start", "coverage_end", "opening_balance", "closing_balance"],
            object,
            str,
            str,
        ],
        ...,
    ] = (
        (
            "coverage_start",
            start,
            "Statement coverage start is unverified.",
            f"{path}/FrToDt/FrDtTm",
        ),
        ("coverage_end", end, "Statement coverage end is unverified.", f"{path}/FrToDt/ToDtTm"),
        (
            "opening_balance",
            opening.amount if opening else None,
            "Opening booked balance is missing.",
            (opening.source_location.xml_path or path) if opening else path,
        ),
        (
            "closing_balance",
            closing.amount if closing else None,
            "Closing booked balance is missing.",
            (closing.source_location.xml_path or path) if closing else path,
        ),
    )
    for field, value, message, location in fields:
        if value is None:
            issues.append(
                _issue(
                    "BANK_CAMT_MISSING_FIELD",
                    message,
                    location,
                    missing_field=BankMissingReviewField(statement_id=group_id, field=field),
                )
            )
    for candidate in candidates:
        if candidate.amount is None:
            issues.append(
                _issue(
                    "BANK_CAMT_MISSING_FIELD",
                    "The amount or direction of this booked entry is missing or invalid.",
                    candidate.source_location.xml_path,
                    missing_field=BankMissingReviewField(
                        statement_id=group_id, field="amount", candidate_id=candidate.id
                    ),
                )
            )


def source_required(group: BankStatementGroupRead) -> BankReviewDiagnostic:
    return _issue(
        "BANK_CAMT_SOURCE_REQUIRED",
        "Identify the bank source for this account.",
        group.source_location.xml_path if group.source_location else None,
        missing_field=BankMissingReviewField(statement_id=group.id, field="source_id"),
    )


def _booked_movement(candidates: list[BankCandidateRead]) -> Decimal | None:
    amounts = []
    for candidate in candidates:
        if candidate.amount is None or candidate.camt is None or candidate.camt.currency != "EUR":
            return None
        amounts.append(candidate.amount)
    return sum(amounts, Decimal("0"))


def _booking_outside_times(
    candidate: BankCandidateRead, start: _Timestamp | None, end: _Timestamp | None
) -> BankDateObservation | None:
    if start is None and end is None:
        return None
    for observation in candidate.date_observations:
        if observation.meaning != "BOOKING":
            continue
        booked_at = _timestamp(observation.raw_value)
        if _outside_times(booked_at, start, end):
            return observation
    return None


def _outside_times(
    instant: _Timestamp | None, start: _Timestamp | None, end: _Timestamp | None
) -> bool:
    return _timestamp_order(instant, start) == -1 or _timestamp_order(instant, end) == 1


def _coverage_times(camt: BankCamtStatementRead) -> tuple[_Timestamp | None, _Timestamp | None]:
    coverage = {
        observed.source_label: observed.raw_value
        for page in camt.pages
        for observed in page.coverage_observations
    }
    return _timestamp(coverage.get("FrToDt/FrDtTm")), _timestamp(coverage.get("FrToDt/ToDtTm"))


def _full_day_boundary(raw: str | None, *, at_start: bool) -> bool:
    if raw is not None and _DATE.fullmatch(raw):
        return _reported_date(raw) is not None
    timestamp = _timestamp(raw)
    if timestamp is None:
        return False
    value, precision = timestamp
    clock = value.hour, value.minute, value.second
    if at_start:
        return clock == (0, 0, 0) and value.microsecond == 0 and not precision
    return clock == (23, 59, 59)


def covers_full_days(camt: BankCamtStatementRead, start: date | None) -> bool:
    """Check the original period and the selected external booked balances."""
    for page in camt.pages:
        for boundary in page.coverage_observations:
            if not _full_day_boundary(
                boundary.raw_value, at_start=boundary.source_label == "FrToDt/FrDtTm"
            ):
                return False

    opening, closing = camt.opening_boundary, camt.closing_boundary
    if opening is not None:
        # A prior statement's closing balance can carry into the reviewed opening.
        day = opening.observed_date
        prior_close = start is not None and day is not None and day < start
        if not _full_day_boundary(opening.raw_date, at_start=not prior_close):
            return False
    return closing is None or _full_day_boundary(closing.raw_date, at_start=False)


def _review_temporal_evidence(
    statement: BankStatementGroupRead,
    camt: BankCamtStatementRead,
    issues: list[BankReviewDiagnostic],
    coverage_times: tuple[_Timestamp | None, _Timestamp | None],
) -> bool:
    start, end = statement.coverage_start, statement.coverage_end
    opening, closing = camt.opening_boundary, camt.closing_boundary
    bookings_in_range = True
    for candidate in statement.candidates:
        # A calendar-date correction does not change the timing in the original XML.
        outside = _booking_outside_times(candidate, *coverage_times)
        if outside is not None:
            issues.append(
                _issue(
                    "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE",
                    "A booking timestamp falls outside the period reported in the statement.",
                    (outside.source_location or candidate.source_location).xml_path,
                )
            )
            bookings_in_range = False
            continue
        booking = candidate.booking_date
        if booking is not None and (
            (start is not None and booking < start) or (end is not None and booking > end)
        ):
            issues.append(
                _issue(
                    "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE",
                    "A booking date falls outside the reviewed statement period.",
                    candidate.source_location.xml_path,
                )
            )
            bookings_in_range = False

    if (
        not bookings_in_range
        or start is None
        or end is None
        or start > end
        or opening is None
        or closing is None
    ):
        return False
    first_day, last_day = opening.observed_date, closing.observed_date
    if first_day is None or last_day is None:
        return False

    # OPBD can be the balance from the previous statement date, including a
    # weekend or holiday gap. CLBD must cover the last reviewed booking day.
    if (
        first_day > start
        or last_day != end
        or first_day > last_day
        or _time_order(opening.raw_date, closing.raw_date) == 1
    ):
        conflicting = opening if first_day > start else closing
        issues.append(
            _issue(
                "BANK_CAMT_BALANCE_DATES",
                "The reported booked balance dates do not establish the reviewed period.",
                (conflicting.date_location or conflicting.source_location).xml_path,
            )
        )
        return False

    first_time, last_time = _timestamp(opening.raw_date), _timestamp(closing.raw_date)
    for candidate in statement.candidates:
        outside = _booking_outside_times(candidate, first_time, last_time)
        if outside is not None:
            issues.append(
                _issue(
                    "BANK_CAMT_BALANCE_DATES",
                    "A booking timestamp falls outside the reported balance boundaries.",
                    (outside.source_location or candidate.source_location).xml_path,
                )
            )
            return False

    reported_start, reported_end = coverage_times
    opening_is_late = _timestamp_order(first_time, reported_start) == 1
    if opening_is_late or _timestamp_order(last_time, reported_end) == -1:
        boundary = opening if opening_is_late else closing
        issues.append(
            _issue(
                "BANK_CAMT_BALANCE_DATES",
                "The reported balance timestamp does not cover the reported interval.",
                (boundary.date_location or boundary.source_location).xml_path,
            )
        )
        return False

    return True


def _bridge_agrees(closing: BankCamtBoundaryRead, opening: BankCamtBoundaryRead) -> bool:
    close_day, open_day = closing.observed_date, opening.observed_date
    return (
        closing.amount == opening.amount
        and closing.currency == opening.currency
        and close_day is not None
        and open_day is not None
        and close_day <= open_day
        and _time_order(closing.raw_date, opening.raw_date) != 1
    )


def _review_page_balances(
    statement: BankStatementGroupRead,
    camt: BankCamtStatementRead,
    issues: list[BankReviewDiagnostic],
) -> None:
    if len(camt.pages) < 2:
        return
    first, last = camt.pages[0], camt.pages[-1]
    if (
        camt.opening_boundary is None
        or camt.closing_boundary is None
        or _parent_xml_path(camt.opening_boundary.source_location) != first.source_location.xml_path
        or _parent_xml_path(camt.closing_boundary.source_location) != last.source_location.xml_path
    ):
        issues.append(
            _issue(
                "BANK_CAMT_BALANCE_DATES",
                "The first and last statement pages must establish the booked boundaries.",
                first.source_location.xml_path,
            )
        )
        return

    first_day, last_day = camt.opening_boundary.observed_date, camt.closing_boundary.observed_date
    interim: dict[tuple[str | None, str], BankCamtBalanceObservation] = {}
    for item in camt.balance_observations:
        if item.subtype != "INTM" or item.code not in {"OPBD", "CLBD"}:
            continue
        key = (_parent_xml_path(item.source_location), item.code)
        previous = interim.get(key)
        if (
            item.amount is None
            or item.observed_date is None
            or (first_day is not None and item.observed_date < first_day)
            or (last_day is not None and item.observed_date > last_day)
            or (previous is not None and not _balance_equivalent(previous, item))
        ):
            issues.append(
                _issue(
                    "BANK_CAMT_INTERIM_BALANCE_MISMATCH",
                    "This interim balance is invalid or conflicts with another on its page.",
                    item.source_location.xml_path,
                )
            )
        interim[key] = item

    for page, next_page in zip(camt.pages, camt.pages[1:], strict=False):
        closing = interim.get((page.source_location.xml_path, "CLBD"))
        opening = interim.get((next_page.source_location.xml_path, "OPBD"))
        available = opening or closing
        if available is None:
            continue
        if closing is None or opening is None or not _bridge_agrees(closing, opening):
            location = available.source_location
            issues.append(
                _issue(
                    "BANK_CAMT_INTERIM_BALANCE_MISMATCH",
                    "The interim closing balance conflicts with the next page's opening balance.",
                    location.xml_path,
                )
            )

    rows_by_page: dict[str | None, list[BankCandidateRead]] = {}
    for row in statement.candidates:
        page_path = _parent_xml_path(row.source_location)
        rows_by_page.setdefault(page_path, []).append(row)
    for index, page in enumerate(camt.pages):
        path = page.source_location.xml_path
        op = interim.get((path, "OPBD"))
        cl = interim.get((path, "CLBD"))
        opening_amount = statement.opening_balance if index == 0 else (op.amount if op else None)
        closing_amount = statement.closing_balance if page is last else (cl.amount if cl else None)
        rows = rows_by_page.get(path, [])
        movement = _booked_movement(rows)
        if (
            opening_amount is not None
            and closing_amount is not None
            and movement is not None
            and opening_amount + movement != closing_amount
        ):
            issues.append(
                _issue(
                    "BANK_CAMT_INTERIM_BALANCE_MISMATCH",
                    "Opening balance plus this page's booked movement differs from closing.",
                    cl.source_location.xml_path if cl else path,
                )
            )
        opening_time = _timestamp(op.raw_date) if op else None
        closing_time = _timestamp(cl.raw_date) if cl else None
        for row in rows:
            outside = _booking_outside_times(row, opening_time, closing_time)
            if outside is not None:
                issues.append(
                    _issue(
                        "BANK_CAMT_BALANCE_DATES",
                        "A booking timestamp falls outside this page's interim balances.",
                        (outside.source_location or row.source_location).xml_path,
                    )
                )
                continue
            booking = row.booking_date
            if booking is not None and (
                (op is not None and op.observed_date is not None and booking < op.observed_date)
                or (cl is not None and cl.observed_date is not None and booking > cl.observed_date)
            ):
                issues.append(
                    _issue(
                        "BANK_CAMT_BALANCE_DATES",
                        "The entry's booking date falls outside this page's interim balances.",
                        row.source_location.xml_path,
                    )
                )


def _booking_time(candidate: BankCandidateRead) -> _Timestamp | None:
    times = {
        _timestamp(observed.raw_value)
        for observed in candidate.date_observations
        if observed.meaning == "BOOKING"
    }
    return times.pop() if len(times) == 1 else None


def _review_daily_balances(
    statement: BankStatementGroupRead,
    camt: BankCamtStatementRead,
    issues: list[BankReviewDiagnostic],
    coverage_times: tuple[_Timestamp | None, _Timestamp | None],
) -> None:
    opening, closing = camt.opening_boundary, camt.closing_boundary
    start, end = statement.coverage_start, statement.coverage_end
    running = statement.opening_balance
    if opening is None or closing is None or start is None or end is None or running is None:
        return
    boundary_times = _timestamp(opening.raw_date), _timestamp(closing.raw_date)
    daily: dict[date, list[BankCamtBalanceObservation]] = {}
    for balance in camt.balance_observations:
        interim_booked = balance.code == "ITBD"
        if balance.code not in _BOOKED_BALANCE_CODES or (
            not interim_booked and balance.subtype == "INTM"
        ):
            continue
        if balance.currency != "EUR":
            # Currency evidence already carries a diagnostic at the original balance.
            continue
        if not interim_booked:
            boundary = opening if balance.code == "OPBD" else closing
            if balance.source_location == boundary.source_location or (
                balance.raw_date == boundary.raw_date and _balance_equivalent(balance, boundary)
            ):
                continue
        day = balance.observed_date
        observed_at = _timestamp(balance.raw_date)
        if day is None or balance.amount is None:
            issues.append(
                _issue(
                    "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
                    "The amount or date of a reported daily booked balance is unreadable.",
                    balance.source_location.xml_path,
                )
            )
        elif interim_booked and (
            not start <= day <= end
            or _outside_times(observed_at, *coverage_times)
            or _outside_times(observed_at, *boundary_times)
            or (
                observed_at is None
                and any(item.source_label == "Dt/DtTm" for item in balance.date_observations)
            )
        ):
            issues.append(
                _issue(
                    "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
                    "The interim booked balance has no usable time inside the statement period.",
                    balance.source_location.xml_path,
                )
            )
        elif start <= day <= end:
            daily.setdefault(day, []).append(balance)
    if not daily:
        return

    zero = Decimal("0")
    by_day: dict[date, dict[bool | None, Decimal]] = {}
    timed: dict[bool, list[tuple[_Timestamp, Decimal]]] = {False: [], True: []}
    missing_booking_evidence = False
    for row in statement.candidates:
        if row.amount == zero:
            continue
        if row.booking_date is None or row.amount is None:
            missing_booking_evidence = True
            continue
        booked_at = _booking_time(row)
        has_offset = booked_at[0].tzinfo is not None if booked_at is not None else None
        day_movements = by_day.setdefault(row.booking_date, {})
        day_movements[has_offset] = day_movements.get(has_offset, zero) + row.amount
        if booked_at is not None and has_offset is not None:
            timed[has_offset].append((booked_at, row.amount))

    timestamps: dict[bool, list[_Timestamp]] = {}
    timed_totals: dict[bool, list[Decimal]] = {}
    for has_offset, movements in timed.items():
        movements.sort(key=lambda item: item[0])
        timestamps[has_offset] = [booked_at for booked_at, _ in movements]
        timed_totals[has_offset] = list(
            accumulate((amount for _, amount in movements), initial=zero)
        )

    timed_running = {False: zero, True: zero}
    for day in sorted(by_day.keys() | daily.keys()):
        day_movements = by_day.get(day, {})
        movement = sum(day_movements.values(), zero)
        for balance in daily.get(day, []):
            observed_at = _timestamp(balance.raw_date)
            has_offset = observed_at[0].tzinfo is not None if observed_at is not None else None
            if (
                missing_booking_evidence
                or (observed_at is not None and day_movements.keys() - {has_offset})
                or (balance.code == "ITBD" and observed_at is None and day_movements)
            ):
                issues.append(
                    _issue(
                        "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
                        "The booking evidence cannot establish this daily booked balance.",
                        balance.source_location.xml_path,
                    )
                )
                continue

            includes_cutoff = balance.code in {"CLBD", "ITBD"}
            expected = running + movement if includes_cutoff else running
            if observed_at is not None and has_offset is not None:
                # Replace the calendar-day subtotal of comparable bookings with
                # their exact source chronology, including across offset changes.
                cutoff = bisect_right if includes_cutoff else bisect_left
                index = cutoff(timestamps[has_offset], observed_at)
                expected = running - timed_running[has_offset] + timed_totals[has_offset][index]
            if balance.amount != expected:
                issues.append(
                    _issue(
                        "BANK_CAMT_DAILY_BALANCE_MISMATCH",
                        "A reported daily booked balance conflicts with the booked movement.",
                        balance.source_location.xml_path,
                    )
                )
        running += movement
        for has_offset in timed_running:
            timed_running[has_offset] += day_movements.get(has_offset, zero)


def review_balances(statement: BankStatementGroupRead) -> BankStatementGroupRead:
    """Recompute review arithmetic and date checks while preserving original evidence."""
    camt = statement.camt
    if camt is None:
        return statement
    issues = [issue for issue in statement.diagnostics if issue.code not in _BALANCE_ISSUES]
    path = statement.source_location.xml_path if statement.source_location else None
    movement = _booked_movement(statement.candidates) if statement.currency == "EUR" else None
    check: Literal["MATCHED", "MISMATCH", "UNVERIFIED"] = "UNVERIFIED"
    opening, closing = statement.opening_balance, statement.closing_balance
    coverage_times = _coverage_times(camt)
    dates_match = _review_temporal_evidence(statement, camt, issues, coverage_times)
    if statement.extraction_complete:
        _review_page_balances(statement, camt, issues)
        if dates_match:
            _review_daily_balances(statement, camt, issues, coverage_times)
    if (
        statement.extraction_complete
        and movement is not None
        and opening is not None
        and closing is not None
        and dates_match
        and not any(item.severity == "BLOCKING" for item in issues if item.missing_field is None)
    ):
        if opening + movement == closing:
            check = "MATCHED"
        else:
            check = "MISMATCH"
            issues.append(
                _issue(
                    "BANK_CAMT_BALANCE_MISMATCH",
                    "The opening balance plus booked movement does not equal the closing balance.",
                    path,
                )
            )
    else:
        issues.append(
            _issue(
                "BANK_CAMT_UNVERIFIED_BALANCES",
                "The available statement evidence is insufficient to check the booked balances.",
                path,
            )
        )
    return statement.model_copy(
        update={
            "camt": camt.model_copy(update={"balance_check": check, "booked_movement": movement}),
            "diagnostics": issues,
        }
    )


def extract(content: bytes) -> CamtExtraction:
    try:
        root = ET.fromstring(content, parser=ET.XMLParser(target=_StatementTree()))
    except (ET.ParseError, LookupError, ValueError):
        return CamtExtraction(
            [],
            [_issue("BANK_CAMT_INVALID_XML", "The file could not be parsed as safe XML.", None)],
        )
    namespace, _, local = (
        root.tag[1:].partition("}") if root.tag.startswith("{") else ("", "", root.tag)
    )
    version = _VERSIONS.get(namespace)
    if version is None:
        return CamtExtraction(
            [],
            [
                _issue(
                    "BANK_CAMT_UNSUPPORTED_VERSION",
                    "This CAMT statement version is unsupported.",
                    _ROOT_PATH if local == "Document" else None,
                )
            ],
        )

    reader = _Reader(namespace, version)
    messages = reader.all(root, "BkToCstmrStmt")
    statements = reader.all(messages[0], "Stmt") if len(messages) == 1 else []
    if local != "Document" or not statements:
        return CamtExtraction(
            [],
            [
                _issue(
                    "BANK_CAMT_INVALID_XML",
                    "The CAMT message contains no readable statement.",
                    _ROOT_PATH,
                )
            ],
        )

    header = reader.find(messages[0], "GrpHdr")
    diagnostics = []
    if header is not None:
        number, last, valid = reader.pagination(header, "MsgPgntn")
        if not valid or (number is not None and (number != 1 or last is not True)):
            diagnostics.append(
                _issue(
                    "BANK_CAMT_MISSING_PAGES",
                    "This file does not establish that all CAMT message pages are present.",
                    f"{_MESSAGE_PATH}/GrpHdr[1]/MsgPgntn[1]",
                )
            )
    pages = [
        reader.page(node, f"{_MESSAGE_PATH}/Stmt[{index}]")
        for index, node in enumerate(statements, start=1)
    ]
    return CamtExtraction(
        _assemble_pages(reader, pages, message_complete=not diagnostics), diagnostics
    )
