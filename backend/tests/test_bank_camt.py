"""CAMT preview from independently invented statement examples."""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from jai.services import bank_camt

_FIXTURES = Path(__file__).parent / "fixtures" / "bank_camt"
CAMT_02 = (_FIXTURES / "harbor-february-02.xml").read_bytes()
CAMT_08 = (_FIXTURES / "orchard-march-08.xml").read_bytes()
PAGED_CAMT = (_FIXTURES / "lantern-april-08.xml").read_bytes()
FIRST_IBAN = "NL74SIMU3141592653"
SECOND_IBAN = "NL68MOCK2718281828"


def test_02_uses_signed_booked_entries_and_separate_dates() -> None:
    result = bank_camt.extract(CAMT_02)
    assert result.diagnostics == []
    group = bank_camt.review_balances(result.statements[0])
    assert group.camt is not None
    assert group.camt.version == "camt.053.001.02"
    assert group.camt.account_iban == FIRST_IBAN
    assert group.camt.balance_check == "MATCHED"
    assert group.camt.booked_movement == Decimal("-5.30")
    assert group.coverage_start == date(2026, 2, 1)
    assert group.coverage_end == date(2026, 2, 28)
    assert group.opening_balance == Decimal("-25.15")
    assert group.closing_balance == Decimal("-30.45")
    assert group.camt.opening_boundary is not None
    assert group.camt.opening_boundary.observed_date == date(2026, 1, 31)
    assert group.camt.closing_boundary is not None
    assert group.camt.closing_boundary.raw_date == "2026-02-28T23:59:59+01:00"
    assert {issue.code for issue in group.diagnostics} == {"BANK_CAMT_PENDING_ENTRY"}

    [candidate] = group.candidates
    assert candidate.reference == "HARBOR-SERVICE-55"
    assert candidate.description == "Harbor bookstore\nFictional card receipt"
    assert candidate.amount == Decimal("-5.30")
    assert candidate.booking_date == date(2026, 2, 2)
    assert candidate.value_date == date(2026, 2, 1)
    assert candidate.transaction_date == date(2026, 1, 31)
    assert candidate.camt is not None
    assert candidate.camt.direction == "DBIT"
    original_amount = candidate.camt.reported_amount
    assert original_amount is not None
    assert original_amount.amount == Decimal("-5.30")
    assert original_amount.raw_value == "5.30"
    assert original_amount.source_location.xml_path == f"{FIRST_STMT_PATH}/Ntry[1]/Amt"
    assert candidate.camt.amount_observations == []
    [detail] = candidate.camt.transaction_details
    assert detail.amount == Decimal("5.30")
    [reported_amount] = detail.amount_observations
    assert reported_amount.kind == "TRANSACTION_AMOUNT"
    assert reported_amount.amount == Decimal("5.30")
    assert reported_amount.source_location.xml_path.endswith("/TxDtls[1]/AmtDtls/TxAmt/Amt")
    assert detail.direction is None
    assert {ref.kind: ref.value for ref in detail.references} == {
        "TxId": "HARBOR-CARD-31",
        "EndToEndId": "HARBOR-FEB-ORDER",
    }
    [tx] = detail.date_observations
    assert tx.raw_value == "2026-01-31T23:55:19.321-03:00"
    assert tx.source_location is not None
    assert tx.source_location.xml_path == (
        "/Document[1]/BkToCstmrStmt[1]/Stmt[1]/Ntry[1]/NtryDtls[1]/TxDtls[1]/RltdDts/TxDtTm"
    )


def test_08_multi_account_batch_and_empty_period() -> None:
    [batch, empty] = bank_camt.extract(CAMT_08).statements
    batch, empty = bank_camt.review_balances(batch), bank_camt.review_balances(empty)
    assert batch.camt is not None and empty.camt is not None
    assert batch.camt.version == "camt.053.001.08"
    assert batch.camt.account_iban == FIRST_IBAN
    assert empty.camt.account_iban == SECOND_IBAN
    assert empty.coverage_start == date(2026, 3, 12)
    assert batch.camt.booked_movement == Decimal("100.00")
    assert batch.camt.balance_check == "MATCHED"
    assert empty.camt.balance_check == "MATCHED"
    assert empty.camt.booked_movement == Decimal("0")
    assert empty.candidates == []
    assert empty.opening_balance == empty.closing_balance == Decimal("61.05")
    [candidate] = batch.candidates
    assert candidate.amount == Decimal("100.00")
    assert candidate.transaction_date is None
    assert candidate.booking_date == date(2026, 3, 5)
    assert candidate.value_date == date(2026, 3, 4)
    assert candidate.camt is not None
    assert [detail.amount for detail in candidate.camt.transaction_details] == [
        Decimal("60.00"),
        Decimal("40.00"),
    ]
    assert [detail.remittance for detail in candidate.camt.transaction_details] == [
        ["PLUM-05"],
        ["Orchard pear crate"],
    ]
    assert [
        detail.date_observations[0].observed_date for detail in candidate.camt.transaction_details
    ] == [date(2026, 3, 3), date(2026, 3, 2)]


def test_batch_detail_currency_is_a_separate_observation() -> None:
    content = CAMT_08.replace(b'<Amt Ccy="EUR">60.00', b'<Amt Ccy="USD">64.52')
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt is not None and group.camt.balance_check == "MATCHED"
    [row] = group.candidates
    assert row.camt is not None
    assert row.camt.transaction_details[0].currency == "USD"


def test_08_pending_entry_does_not_contribute_to_the_booked_balance() -> None:
    pending = (
        b'<Ntry><Amt Ccy="EUR">10.02</Amt><CdtDbtInd>DBIT</CdtDbtInd>'
        b"<Sts><Cd>PDNG</Cd></Sts><BkTxCd><Prtry><Cd>DEMO</Cd></Prtry></BkTxCd></Ntry>"
    )
    content = CAMT_08.replace(b"</Stmt>", pending + b"</Stmt>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert len(group.candidates) == 1
    assert group.camt is not None and group.camt.booked_movement == Decimal("100.00")
    assert [issue.code for issue in group.diagnostics] == ["BANK_CAMT_PENDING_ENTRY"]


def test_omitted_optional_entry_fields_are_unknown() -> None:
    content = CAMT_08.replace(b"<BookgDt><DtTm>2026-03-05T00:29:59+02:00</DtTm></BookgDt>", b"")
    content = content.replace(b"<ValDt><DtTm>2026-03-04T14:36:58Z</DtTm></ValDt>", b"")
    content = content.replace(b"<NtryRef>ORCHARD-LOCKER-7</NtryRef>", b"")
    [group, _] = bank_camt.extract(content).statements
    [row] = group.candidates
    assert row.booking_date is row.value_date is row.transaction_date is row.reference is None
    assert row.date_observations == []
    assert bank_camt.review_balances(group).camt.balance_check == "MATCHED"


def test_08_detail_can_report_local_card_transaction_date_and_reference() -> None:
    card = (
        b"<CardTx><Tx><Indv><TxId><TxDtTm>2026-03-03T09:18:00+02:00</TxDtTm>"
        b"<TxRef>SYNTHETIC-CARD-REFERENCE</TxRef></TxId></Indv></Tx></CardTx>"
    )
    content = CAMT_08.replace(
        b"<RltdDts><TxDtTm>2026-03-03T09:18:00+02:00</TxDtTm></RltdDts>", card, 1
    )
    [group, _] = bank_camt.extract(content).statements
    [row] = group.candidates
    assert row.camt is not None
    detail = row.camt.transaction_details[0]
    assert detail.date_observations[0].observed_date == date(2026, 3, 3)
    assert detail.references[-1].kind == "TxRef"
    assert detail.references[-1].value == "SYNTHETIC-CARD-REFERENCE"


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (
            (
                b"<StmtPgntn>",
                b"<StmtPgntn><PgNb>7</PgNb><LastPgInd>true</LastPgInd></StmtPgntn>"
                b"<DiscardedPagination>",
            ),
            "BANK_CAMT_INVALID_XML",
        ),
        (
            (b"<Sts><Cd>BOOK</Cd></Sts>", b"<Sts><Prtry>Unverified</Prtry></Sts>"),
            "BANK_CAMT_UNKNOWN_ENTRY_STATUS",
        ),
        ((b'<Amt Ccy="EUR">100.00', b'<Amt Ccy="USD">100.00'), "BANK_CAMT_UNSUPPORTED_CURRENCY"),
        ((b'<Amt Ccy="EUR">100.00', b"<Amt>100.00"), "BANK_CAMT_UNKNOWN_CURRENCY"),
        ((b'<Amt Ccy="EUR">100.00', b'<Amt Ccy="EUR">100.005'), "BANK_CAMT_MISSING_FIELD"),
        ((b"<Dt>2026-03-01</Dt>", b"<Dt>2026-02-31</Dt>"), "BANK_CAMT_UNVERIFIED_BALANCES"),
        ((b'<Amt Ccy="EUR">90.70', b'<Amt Ccy="EUR">90.71'), "BANK_CAMT_BALANCE_MISMATCH"),
        ((b"2026-03-05T00:29:59", b"2026-02-28T00:29:59"), "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE"),
    ],
)
def test_invalid_or_unverified_group_inputs_diagnosed(
    mutation: tuple[bytes, bytes], expected: str
) -> None:
    result = bank_camt.extract(CAMT_08.replace(*mutation, 1))
    if not result.statements:
        assert [diagnostic.code for diagnostic in result.diagnostics] == [expected]
        return
    group = bank_camt.review_balances(result.statements[0])
    assert group.camt is not None
    assert group.camt.balance_check in {"UNVERIFIED", "MISMATCH"}
    assert expected in {diagnostic.code for diagnostic in group.diagnostics}


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"<Document>", "BANK_CAMT_INVALID_XML"),
        (b'<!DOCTYPE Document SYSTEM "urn:test:camt"><Document/>', "BANK_CAMT_INVALID_XML"),
        (CAMT_08.replace(b"camt.053.001.08", b"camt.053.001.09"), "BANK_CAMT_UNSUPPORTED_VERSION"),
        (CAMT_08.replace(b"urn:iso:std:", b"urn:demo:std:"), "BANK_CAMT_UNSUPPORTED_VERSION"),
    ],
)
def test_invalid_xml_or_unsupported_namespace_is_a_file_diagnostic(
    content: bytes, code: str
) -> None:
    result = bank_camt.extract(content)
    assert result.statements == []
    assert [diagnostic.code for diagnostic in result.diagnostics] == [code]


def test_utf16_xml_uses_the_declared_namespace_and_encoding() -> None:
    utf16 = CAMT_08.decode().replace('encoding="UTF-8"', 'encoding="UTF-16"').encode("utf-16")
    result = bank_camt.extract(utf16)
    assert len(result.statements) == 2
    assert result.diagnostics == []


def test_message_and_statement_pagination_are_diagnosed_separately() -> None:
    partial = bank_camt.extract(CAMT_02.replace(b"00001", b"00003"))
    [diagnostic] = partial.diagnostics
    assert diagnostic.code == "BANK_CAMT_MISSING_PAGES"
    assert diagnostic.location is not None
    assert diagnostic.location.xml_path.endswith("/GrpHdr[1]/MsgPgntn[1]")
    assert not partial.statements[0].extraction_complete

    partial = bank_camt.extract(CAMT_08.replace(b">true<", b">false<"))
    assert partial.diagnostics == []
    [incomplete, complete] = partial.statements
    assert not incomplete.extraction_complete and complete.extraction_complete
    assert incomplete.diagnostics[0].code == "BANK_CAMT_MISSING_PAGES"
    assert incomplete.diagnostics[0].location.xml_path.endswith("/StmtPgntn[1]")


def test_bounded_coverage_is_unknown_without_explicit_period() -> None:
    content = CAMT_08.replace(b"<FrToDt>", b"<NotStatementPeriod>").replace(
        b"</FrToDt>", b"</NotStatementPeriod>"
    )
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.coverage_start is None and group.coverage_end is None
    assert group.candidates[0].booking_date is not None
    assert group.camt is not None and group.camt.opening_boundary is not None
    assert group.camt.opening_boundary.observed_date is not None
    assert group.camt.balance_check == "UNVERIFIED"


def test_reported_entry_count_checks_entries_once_and_excludes_their_details() -> None:
    summary = b"<TxsSummry><TtlNtries><NbOfNtries>2</NbOfNtries></TtlNtries></TxsSummry>"
    content = CAMT_08.replace(b"<Ntry>", summary + b"<Ntry>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert len(group.candidates) == 1
    assert group.camt is not None and group.camt.balance_check == "UNVERIFIED"
    assert "BANK_CAMT_ENTRY_COUNT_MISMATCH" in {issue.code for issue in group.diagnostics}


def test_complete_statement_pages_preserve_counts_balances_batches_and_paths() -> None:
    result = bank_camt.extract(PAGED_CAMT)
    assert result.diagnostics == []
    group, reserve = [bank_camt.review_balances(item) for item in result.statements]
    assert group.extraction_complete and reserve.extraction_complete
    assert group.camt is not None and reserve.camt is not None
    assert (group.camt.account_iban, reserve.camt.account_iban) == (FIRST_IBAN, SECOND_IBAN)
    assert group.camt.balance_check == reserve.camt.balance_check == "MATCHED"
    assert group.diagnostics == reserve.diagnostics == []
    assert group.camt.booked_movement == Decimal("90.00")
    assert group.opening_balance == Decimal("-15.00")
    assert group.closing_balance == Decimal("75.00")
    assert group.camt.opening_boundary.observed_date == date(2026, 3, 28)
    assert group.camt.closing_boundary.observed_date == date(2026, 4, 30)

    assert [
        (
            page.page_number,
            page.last_page,
            page.statement_reference,
            page.electronic_sequence_number,
        )
        for page in group.camt.pages
    ] == [(1, False, "LANTERN-PAGE-ONE", "0096"), (2, True, "LANTERN-PAGE-TWO", "96")]
    assert group.camt.pages[1].source_location.xml_path.endswith("/Stmt[3]")
    assert [row.source_location.xml_path.rsplit("/", 2)[-2] for row in group.candidates] == [
        "Stmt[1]",
        "Stmt[3]",
        "Stmt[3]",
    ]
    assert [(item.code, item.subtype, item.amount) for item in group.camt.balance_observations] == [
        ("OPBD", None, Decimal("-15.00")),
        ("CLBD", "INTM", Decimal("85.00")),
        ("OPBD", "INTM", Decimal("85.00")),
        ("CLBD", None, Decimal("75.00")),
    ]
    assert group.camt.balance_observations[2].date_location.xml_path.endswith(
        "/Stmt[3]/Bal[1]/Dt/Dt"
    )
    assert [
        (item.kind, item.reported_count, item.observed_count) for item in group.camt.entry_counts
    ] == [("TOTAL", 3, 3), ("CRDT", 1, 1), ("DBIT", 2, 2)]
    assert group.camt.entry_counts[2].source_location.xml_path.endswith(
        "/Stmt[1]/TxsSummry/TtlDbtNtries/NbOfNtries"
    )

    entry, _, zero = group.candidates
    assert zero.amount == 0 and zero.camt.direction == "DBIT"
    one, two = entry.camt.entry_details
    assert one.source_location.xml_path.endswith("/Stmt[1]/Ntry[1]/NtryDtls[1]")
    assert [ref.value for ref in one.batch.references] == ["LANTERN-A", "LANTERN-A-PAID"]
    assert one.batch.references[1].location.xml_path.endswith("/NtryDtls[1]/Btch/PmtInfId")
    assert (one.batch.amount, one.batch.currency, one.batch.direction) == (
        Decimal("80"),
        "EUR",
        "CRDT",
    )
    assert one.batch.transaction_count == 2
    assert [row.references[0].value for row in one.transaction_details] == [
        "LANTERN-RIBBON",
        "LANTERN-WIRE",
    ]
    assert two.batch.references[1].value == "LANTERN-B-PAID"
    assert two.batch.amount == Decimal("20")
    assert two.batch.source_location.xml_path.endswith("/NtryDtls[2]/Btch")
    assert two.transaction_details == []


_LAST_STMT = PAGED_CAMT[PAGED_CAMT.rindex(b"    <Stmt>") : PAGED_CAMT.rindex(b"  </BkToCstmrStmt>")]


@pytest.mark.parametrize(
    ("content", "code", "fragments"),
    [
        (PAGED_CAMT.replace(_LAST_STMT, b""), "BANK_CAMT_MISSING_PAGES", 1),
        (PAGED_CAMT.replace(_LAST_STMT, _LAST_STMT * 2), "BANK_CAMT_CONFLICTING_PAGES", 3),
        (
            PAGED_CAMT.replace(_LAST_STMT, _LAST_STMT.replace(b"<PgNb>2", b"<PgNb>3")),
            "BANK_CAMT_MISSING_PAGES",
            2,
        ),
        (
            PAGED_CAMT.replace(
                _LAST_STMT, _LAST_STMT.replace(b"<LastPgInd>true", b"<LastPgInd>false")
            ),
            "BANK_CAMT_MISSING_PAGES",
            2,
        ),
        (
            PAGED_CAMT.replace(b"<LastPgInd>0", b"<LastPgInd>1"),
            "BANK_CAMT_CONFLICTING_PAGES",
            2,
        ),
        (
            PAGED_CAMT.replace(_LAST_STMT, _LAST_STMT.replace(b">EUR<", b">USD<", 1)),
            "BANK_CAMT_CONFLICTING_PAGES",
            2,
        ),
        (
            PAGED_CAMT.replace(
                _LAST_STMT,
                _LAST_STMT.replace(
                    b"<Acct>",
                    b"<FrToDt><FrDtTm>2026-04-01T12:00:00Z</FrDtTm>"
                    b"<ToDtTm>2026-04-30T23:59:59Z</ToDtTm></FrToDt><Acct>",
                    1,
                ),
            ),
            "BANK_CAMT_CONFLICTING_PAGES",
            2,
        ),
        (
            PAGED_CAMT.replace(
                _LAST_STMT, _LAST_STMT.replace(b"<ElctrncSeqNb>96", b"<ElctrncSeqNb>97")
            ),
            "BANK_CAMT_MISSING_PAGES",
            2,
        ),
        (
            PAGED_CAMT.replace(
                _LAST_STMT,
                _LAST_STMT.replace(
                    b"<StmtPgntn><PgNb>2</PgNb><LastPgInd>true</LastPgInd></StmtPgntn>", b""
                ),
            ),
            "BANK_CAMT_CONFLICTING_PAGES",
            2,
        ),
    ],
)
def test_incomplete_or_conflicting_pages_do_not_mix_with_other_accounts(
    content: bytes, code: str, fragments: int
) -> None:
    statements = [bank_camt.review_balances(item) for item in bank_camt.extract(content).statements]
    affected = [item for item in statements if item.account_identifier == FIRST_IBAN]
    assert len(affected) == fragments
    for fragment in affected:
        assert not fragment.extraction_complete
        assert fragment.camt.balance_check == "UNVERIFIED"
        assert len(fragment.camt.pages) == 1
        assert fragment.diagnostics[0].code == code
        assert fragment.diagnostics[0].location == (
            fragment.camt.pages[0].pagination_location or fragment.camt.pages[0].source_location
        )
        assert all(item.observed_count is None for item in fragment.camt.entry_counts)
    [independent] = [item for item in statements if item.account_identifier == SECOND_IBAN]
    assert independent.extraction_complete and independent.camt.balance_check == "MATCHED"


def test_matching_statement_id_also_assembles_pages_when_sequence_is_not_declared() -> None:
    content = PAGED_CAMT.replace(b"<ElctrncSeqNb>0096</ElctrncSeqNb>", b"")
    content = content.replace(b"<ElctrncSeqNb>96</ElctrncSeqNb>", b"")
    content = content.replace(b"LANTERN-PAGE-ONE", b"LANTERN-PAGE").replace(
        b"LANTERN-PAGE-TWO", b"LANTERN-PAGE"
    )
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.extraction_complete and group.camt.balance_check == "MATCHED"


@pytest.mark.parametrize("mutate_both", [False, True])
def test_inconsistent_interim_balances_block_even_when_the_outer_equation_matches(
    mutate_both: bool,
) -> None:
    wrong = b'<Amt Ccy="EUR">86.00'
    right = b'<Amt Ccy="EUR">85.00'
    content = PAGED_CAMT.replace(right, wrong, 2 if mutate_both else 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.extraction_complete
    assert group.opening_balance + group.camt.booked_movement == group.closing_balance
    assert group.camt.balance_check == "UNVERIFIED"
    assert any(
        item.code == "BANK_CAMT_INTERIM_BALANCE_MISMATCH"
        and item.location.xml_path.endswith(("/Stmt[1]/Bal[2]", "/Stmt[3]/Bal[1]"))
        for item in group.diagnostics
    )


@pytest.mark.parametrize(
    ("raw_end", "issue_path"),
    [
        (b"<Dt>2025-12-31</Dt>", "/Bal[2]/Dt/Dt"),
        (b"<Dt>2026-03-28</Dt>", "/Bal[2]/Dt/Dt"),
        (b"<Dt>2026-04-01</Dt>", "/Bal[2]/Dt/Dt"),
        (b"<DtTm>2026-03-31T00:00:00+01:00</DtTm>", "/Ntry[1]/BookgDt/DtTm"),
    ],
)
def test_booked_balance_dates_must_support_coverage_with_original_location(
    raw_end: bytes, issue_path: str
) -> None:
    content = CAMT_08.replace(b"<Dt>2026-03-31</Dt>", raw_end, 1)
    if raw_end.startswith(b"<DtTm>"):
        content = content.replace(b"2026-03-05T00:29:59+02:00", b"2026-03-31T01:29:59+01:00")
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == "UNVERIFIED"
    [issue] = [item for item in group.diagnostics if item.code == "BANK_CAMT_BALANCE_DATES"]
    assert issue.location.xml_path.endswith(issue_path)


def test_empty_period_closing_timestamp_must_reach_the_declared_end() -> None:
    content = CAMT_08.replace(b"<Dt>2026-03-17</Dt>", b"<DtTm>2026-03-17T09:00:00Z</DtTm>")
    group = bank_camt.review_balances(bank_camt.extract(content).statements[1])
    assert group.candidates == []
    assert group.camt.balance_check == "UNVERIFIED"
    [issue] = [item for item in group.diagnostics if item.code == "BANK_CAMT_BALANCE_DATES"]
    assert issue.location.xml_path.endswith("/Stmt[2]/Bal[2]/Dt/DtTm")


@pytest.mark.parametrize(
    ("page_day", "booking", "path", "blocked"),
    [
        (b"10", b"<DtTm>2026-04-10T13:00:00Z</DtTm>", "/Stmt[1]/Ntry[1]/BookgDt/DtTm", True),
        (b"10", b"<DtTm>2026-04-10T14:00:00+02:00</DtTm>", "", False),
        (b"17", b"<DtTm>2026-04-17T11:00:00Z</DtTm>", "/Stmt[3]/Ntry[1]/BookgDt/DtTm", True),
        (b"17", b"<DtTm>2026-04-17T13:00:00+01:00</DtTm>", "", False),
    ],
)
def test_booking_timestamps_obey_explicit_page_balance_boundaries(
    page_day: bytes, booking: bytes, path: str, blocked: bool
) -> None:
    day = b"2026-04-" + page_day
    content = PAGED_CAMT.replace(b"<Dt>2026-04-15</Dt>", b"<DtTm>" + day + b"T12:00:00Z</DtTm>")
    content = content.replace(
        b"<BookgDt><Dt>" + day + b"</Dt></BookgDt>", b"<BookgDt>" + booking + b"</BookgDt>"
    )
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == ("UNVERIFIED" if blocked else "MATCHED")
    if blocked:
        [issue] = [item for item in group.diagnostics if item.code == "BANK_CAMT_BALANCE_DATES"]
        assert issue.severity == "BLOCKING"
        assert issue.location.xml_path.endswith(path)


_DAILY = (
    b"<Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp>"
    b'<Amt Ccy="EUR">90.70</Amt><CdtDbtInd>CRDT</CdtDbtInd>'
    b"<Dt><Dt>2026-03-05</Dt></Dt></Bal>"
    b"<Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp>"
    b'<Amt Ccy="EUR">90.70</Amt><CdtDbtInd>CRDT</CdtDbtInd>'
    b"<Dt><Dt>2026-03-19</Dt></Dt></Bal>"
)


def orchard_coverage_booking(side: str, boundary: bytes, booking: bytes) -> bytes:
    original = {"start": b"2026-03-01T00:00:00Z", "end": b"2026-03-31T23:59:59Z"}[side]
    return CAMT_08.replace(original, boundary, 1).replace(b"2026-03-05T00:29:59+02:00", booking, 1)


def orchard_daily_balance(
    balance_date: bytes,
    amount: bytes,
    *,
    booking: bytes = b"<DtTm>2026-03-05T00:29:59+02:00</DtTm>",
    code: bytes = b"CLBD",
) -> bytes:
    magnitude = amount.lstrip(b"-")
    direction = b"DBIT" if amount.startswith(b"-") else b"CRDT"
    balance = (
        b"<Bal><Tp><CdOrPrtry><Cd>" + code + b"</Cd></CdOrPrtry></Tp>"
        b'<Amt Ccy="EUR">' + magnitude + b"</Amt><CdtDbtInd>" + direction + b"</CdtDbtInd>"
        b"<Dt>" + balance_date + b"</Dt></Bal>"
    )
    return CAMT_08.replace(b"<Ntry>", balance + b"<Ntry>", 1).replace(
        b"<BookgDt><DtTm>2026-03-05T00:29:59+02:00</DtTm></BookgDt>",
        b"<BookgDt>" + booking + b"</BookgDt>" if booking else b"",
        1,
    )


@pytest.mark.parametrize(
    ("side", "boundary", "booking", "within_coverage"),
    [
        ("start", b"2026-03-01T09:00:00Z", b"2026-03-01T08:00:00Z", False),
        ("end", b"2026-03-31T15:00:00Z", b"2026-03-31T16:00:00Z", False),
        ("start", b"2026-03-01T09:00:00Z", b"2026-03-01T10:00:00+01:00", True),
        ("end", b"2026-03-31T15:00:00Z", b"2026-03-31T13:00:00-02:00", True),
        ("start", b"2026-03-01T23:30:00Z", b"2026-03-02T00:00:00+01:00", False),
        ("end", b"2026-03-31T15:00:00.123456789Z", b"2026-03-31T16:00:00.123456790+01:00", False),
    ],
)
def test_booking_timestamps_obey_explicit_coverage_with_date_only_balances(
    side: str, boundary: bytes, booking: bytes, within_coverage: bool
) -> None:
    content = orchard_coverage_booking(side, boundary, booking)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == ("MATCHED" if within_coverage else "UNVERIFIED")
    if not within_coverage:
        [issue] = [
            issue
            for issue in group.diagnostics
            if issue.code == "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE"
        ]
        assert issue.severity == "BLOCKING"
        assert issue.location.xml_path.endswith("/Stmt[1]/Ntry[1]/BookgDt/DtTm")


@pytest.mark.parametrize(
    ("booking", "amount", "code", "diagnostic"),
    [
        (b"<DtTm>2026-03-15T09:00:00Z</DtTm>", b"90.70", b"CLBD", None),
        (b"<DtTm>2026-03-15T14:00:00+02:00</DtTm>", b"90.70", b"CLBD", None),
        (b"<DtTm>2026-03-15T15:00:00+02:00</DtTm>", b"-9.30", b"CLBD", None),
        (b"<DtTm>2026-03-15T15:00:00+02:00</DtTm>", b"90.70", b"CLBD", "MISMATCH"),
        (b"<DtTm>2026-03-15T14:00:00+02:00</DtTm>", b"-9.30", b"OPBD", None),
        (b"<DtTm>2026-03-15T09:00:00Z</DtTm>", b"90.70", b"OPBD", None),
        (b"<DtTm>2026-03-16T00:30:00+14:00</DtTm>", b"90.70", b"CLBD", None),
        (b"<Dt>2026-03-15</Dt>", b"90.70", b"CLBD", "UNVERIFIED"),
        (b"<DtTm>2026-03-15T09:00:00</DtTm>", b"90.70", b"CLBD", "UNVERIFIED"),
        (b"", b"90.70", b"CLBD", "UNVERIFIED"),
    ],
)
def test_timed_daily_balance_uses_precise_booking_order(
    booking: bytes, amount: bytes, code: bytes, diagnostic: str | None
) -> None:
    content = orchard_daily_balance(
        b"<DtTm>2026-03-15T12:00:00Z</DtTm>", amount, booking=booking, code=code
    )
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == ("UNVERIFIED" if diagnostic else "MATCHED")
    if diagnostic:
        [issue] = [
            issue
            for issue in group.diagnostics
            if issue.code == f"BANK_CAMT_DAILY_BALANCE_{diagnostic}"
        ]
        assert issue.severity == "BLOCKING"
        assert issue.location.xml_path.endswith("/Stmt[1]/Bal[3]")


def test_timed_daily_balance_uses_net_movement_in_timestamp_order() -> None:
    content = orchard_daily_balance(
        b"<DtTm>2026-03-15T12:00:00Z</DtTm>",
        b"-29.30",
        booking=b"<DtTm>2026-03-15T13:00:00Z</DtTm>",
    )
    entries = b"".join(
        b'<Ntry><Amt Ccy="EUR">'
        + amount
        + b"</Amt><CdtDbtInd>"
        + direction
        + b"</CdtDbtInd><Sts><Cd>BOOK</Cd></Sts><BookgDt><DtTm>2026-03-15T"
        + time
        + b"</DtTm></BookgDt></Ntry>"
        for amount, direction, time in [
            (b"20.00", b"CRDT", b"13:15:00Z"),
            (b"30.00", b"DBIT", b"14:00:00+02:00"),
            (b"10.00", b"CRDT", b"10:15:00Z"),
        ]
    )
    content = content.replace(b"</Stmt>", entries + b"</Stmt>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert len(group.candidates) == 4
    assert group.camt.booked_movement == Decimal("100.00")
    assert group.camt.balance_check == "MATCHED"


@pytest.mark.parametrize(("last_time", "check"), [(b"12:00", "MATCHED"), (b"11:00", "UNVERIFIED")])
def test_distinct_timed_daily_balances_on_the_same_day_are_checked_individually(
    last_time: bytes, check: str
) -> None:
    content = orchard_daily_balance(
        b"<DtTm>2026-03-15T" + last_time + b":00Z</DtTm>",
        b"90.70",
        booking=b"<DtTm>2026-03-15T11:30:00Z</DtTm>",
    )
    earlier = (
        b"<Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp>"
        b'<Amt Ccy="EUR">9.30</Amt><CdtDbtInd>DBIT</CdtDbtInd>'
        b"<Dt><DtTm>2026-03-15T11:00:00Z</DtTm></Dt></Bal>"
    )
    content = content.replace(b"<Ntry>", earlier + b"<Ntry>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert len(group.camt.balance_observations) == 4
    assert group.camt.balance_check == check


@pytest.mark.parametrize(
    ("balance_date", "amount", "diagnostic"),
    [
        (b"<DtTm>2026-03-15T23:59:59Z</DtTm>", b"90.70", None),
        (b"<DtTm>2026-03-15T23:59:59Z</DtTm>", b"777.00", "MISMATCH"),
        (b"<Dt>2026-03-15</Dt>", b"9.00123", "UNVERIFIED"),
        (b"<DtTm>2026-03-15T25:00:00Z</DtTm>", b"90.70", "UNVERIFIED"),
    ],
)
def test_daily_balance_is_checked_without_same_day_bookings(
    balance_date: bytes, amount: bytes, diagnostic: str | None
) -> None:
    content = orchard_daily_balance(balance_date, amount)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == ("UNVERIFIED" if diagnostic else "MATCHED")
    evidence = group.camt.balance_observations[2]
    assert evidence.raw_amount == amount.decode()
    if amount == b"9.00123":
        assert evidence.amount is None
    if diagnostic:
        [issue] = [
            issue
            for issue in group.diagnostics
            if issue.code == f"BANK_CAMT_DAILY_BALANCE_{diagnostic}"
        ]
        assert issue.severity == "BLOCKING"
        assert issue.location.xml_path.endswith("/Stmt[1]/Bal[3]")


def test_daily_balances_keep_all_readings_and_select_explicit_period_boundaries() -> None:
    content = CAMT_08.replace(b"<Ntry>", _DAILY + b"<Ntry>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == "MATCHED"
    assert group.opening_balance == Decimal("-9.30")
    assert group.closing_balance == Decimal("90.70")
    assert [item.observed_date.day for item in group.camt.balance_observations] == [1, 31, 5, 19]
    assert group.camt.opening_boundary.source_location.xml_path.endswith("/Bal[1]")
    assert group.camt.closing_boundary.source_location.xml_path.endswith("/Bal[2]")


@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (_DAILY.replace(b"90.70", b"91.70", 1), "BANK_CAMT_DAILY_BALANCE_MISMATCH"),
        (
            _DAILY.replace(b"2026-03-05", b"2026-03-31", 1).replace(b"90.70", b"91.70", 1),
            "BANK_CAMT_AMBIGUOUS_BALANCE",
        ),
    ],
)
def test_contradictory_daily_balance_keeps_raw_evidence_and_blocks(
    reported: bytes, expected: str
) -> None:
    content = CAMT_08.replace(b"<Ntry>", reported + b"<Ntry>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == "UNVERIFIED"
    assert len(group.camt.balance_observations) == 4
    assert any(issue.code == expected for issue in group.diagnostics)


def test_zero_booked_entry_direction_is_verified_against_reported_count() -> None:
    content = PAGED_CAMT.replace(b">0.00</Amt><CdtDbtInd>DBIT", b">0.00</Amt><CdtDbtInd>CRDT")
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.booked_movement == Decimal("90.00")
    assert group.camt.balance_check == "UNVERIFIED"
    assert [count.observed_count for count in group.camt.entry_counts] == [3, 2, 1]
    assert [
        issue.location.xml_path.rsplit("/", 2)[-2]
        for issue in group.diagnostics
        if issue.code == "BANK_CAMT_ENTRY_COUNT_MISMATCH"
    ] == ["TtlCdtNtries", "TtlDbtNtries"]


def test_02_direction_counts_include_all_reported_parent_entries() -> None:
    summary = (
        b"<c:TtlCdtNtries><c:NbOfNtries>1</c:NbOfNtries></c:TtlCdtNtries>"
        b"<c:TtlDbtNtries><c:NbOfNtries>1</c:NbOfNtries></c:TtlDbtNtries>"
    )
    content = CAMT_02.replace(b"</c:TxsSummry>", summary + b"</c:TxsSummry>")
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == "MATCHED"
    assert [count.observed_count for count in group.camt.entry_counts] == [2, 1, 1]


def test_proprietary_opbd_label_does_not_supply_a_standard_opening_balance() -> None:
    content = CAMT_08.replace(b"<Cd>OPBD</Cd>", b"<Prtry>OPBD</Prtry>", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == "UNVERIFIED"
    assert group.camt.opening_boundary is None
    assert group.camt.balance_observations[0].proprietary_code == "OPBD"


FIRST_STMT_PATH = "/Document[1]/BkToCstmrStmt[1]/Stmt[1]"
SECOND_STMT_PATH = "/Document[1]/BkToCstmrStmt[1]/Stmt[2]"
FIRST_DETAIL_PATH = f"{FIRST_STMT_PATH}/Ntry[1]/NtryDtls[1]/TxDtls[1]"


def orchard_reserve_period(start: bytes, end: bytes) -> bytes:
    return (
        CAMT_08.replace(b"2026-03-12T00:00:00Z", start)
        .replace(b"2026-03-17T23:59:59Z", end)
        .replace(b"<Dt>2026-03-17</Dt>", b"<Dt>" + end[:10] + b"</Dt>")
    )


COVERAGE_ORDER_CASES = [
    pytest.param(
        b"2026-03-12T23:00:00-02:00",
        b"2026-03-13T00:00:00+02:00",
        False,
        id="cross-midnight-reversed",
    ),
    pytest.param(
        b"2026-03-12T23:00:00-02:00", b"2026-03-13T03:00:00+02:00", True, id="same-instant"
    ),
    pytest.param(
        b"2026-03-12T23:00:00-02:00",
        b"2026-03-13T10:00:00+02:00",
        True,
        id="cross-midnight-ordered",
    ),
    pytest.param(
        b"2026-03-12T23:00:00-02:00", b"2026-03-12T23:59:00Z", False, id="same-day-reversed"
    ),
    pytest.param(
        b"2026-03-12T23:00:00-02:00",
        b"2026-03-13T00:00:00",
        True,
        id="mixed-precision-keeps-calendar-order",
    ),
]


@pytest.mark.parametrize(("start", "end", "matched"), COVERAGE_ORDER_CASES)
def test_empty_coverage_compares_comparable_times_across_calendar_days(
    start: bytes, end: bytes, matched: bool
) -> None:
    _, reserve = bank_camt.extract(orchard_reserve_period(start, end)).statements
    reserve = bank_camt.review_balances(reserve)
    assert reserve.camt.balance_check == ("MATCHED" if matched else "UNVERIFIED")
    [page] = reserve.camt.pages
    assert page.pagination_location is None
    assert [
        (item.raw_value, item.source_location.xml_path) for item in page.coverage_observations
    ] == [
        (start.decode(), f"{SECOND_STMT_PATH}/FrToDt/FrDtTm"),
        (end.decode(), f"{SECOND_STMT_PATH}/FrToDt/ToDtTm"),
    ]
    issues = [issue for issue in reserve.diagnostics if issue.code == "BANK_CAMT_COVERAGE_ORDER"]
    assert [issue.location.xml_path for issue in issues] == (
        [] if matched else [f"{SECOND_STMT_PATH}/FrToDt"]
    )


ITBD_CASES = [
    pytest.param(
        b"ITBD", b"2026-03-15T12:00:00Z", b"90.70", b"EUR", "MATCHED", None, id="booked-matches"
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-15T12:00:00Z",
        b"777.00",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_MISMATCH",
        id="booked-conflicts",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-04T22:30:00Z",
        b"90.70",
        b"EUR",
        "MATCHED",
        None,
        id="offset-crosses-booking-day",
    ),
    pytest.param(
        b"ITBD", b"2026-03-04T22:29:59Z", b"90.70", b"EUR", "MATCHED", None, id="at-booked-instant"
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-04T22:29:58Z",
        b"90.70",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_MISMATCH",
        id="before-booked-instant",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-15",
        b"90.70",
        b"EUR",
        "MATCHED",
        None,
        id="date-without-same-day-booking",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-05",
        b"90.70",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
        id="date-with-same-day-booking",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-05T12:00:00",
        b"90.70",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
        id="incomparable-local-time",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-15T25:00:00Z",
        b"90.70",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
        id="unreadable-time",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-15T12:00:00Z",
        b"bad",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
        id="unreadable-amount",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-15T12:00:00Z",
        b"90.70",
        b"USD",
        "UNVERIFIED",
        "BANK_CAMT_UNSUPPORTED_CURRENCY",
        id="foreign-currency",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-15T12:00:00Z",
        b"90.70",
        b"",
        "UNVERIFIED",
        "BANK_CAMT_UNKNOWN_CURRENCY",
        id="missing-currency",
    ),
    pytest.param(
        b"ITBD",
        b"2026-03-01T00:00:00+02:00",
        b"-9.30",
        b"EUR",
        "UNVERIFIED",
        "BANK_CAMT_DAILY_BALANCE_UNVERIFIED",
        id="before-period-instant",
    ),
    pytest.param(
        b"ITAV", b"2026-03-15T12:00:00Z", b"777.00", b"USD", "MATCHED", None, id="interim-available"
    ),
    pytest.param(
        b"XPCD", b"2026-03-15T12:00:00Z", b"777.00", b"EUR", "MATCHED", None, id="projected"
    ),
]


def orchard_interim_balance(code: bytes, when: bytes, amount: bytes, currency: bytes) -> bytes:
    tag = b"DtTm" if b"T" in when else b"Dt"
    content = orchard_daily_balance(
        b"<" + tag + b">" + when + b"</" + tag + b">", amount, code=code
    )
    original = b'<Amt Ccy="EUR">' + amount.lstrip(b"-") + b"</Amt>"
    replacement = (
        b"<Amt"
        + (b' Ccy="' + currency + b'"' if currency else b"")
        + b">"
        + amount.lstrip(b"-")
        + b"</Amt>"
    )
    balance_start = content.index(b"<Cd>" + code + b"</Cd>")
    return content[:balance_start] + content[balance_start:].replace(original, replacement, 1)


@pytest.mark.parametrize(("code", "when", "amount", "currency", "check", "diagnostic"), ITBD_CASES)
def test_standard_interim_booked_evidence_uses_its_own_time_and_currency(
    code: bytes, when: bytes, amount: bytes, currency: bytes, check: str, diagnostic: str | None
) -> None:
    content = orchard_interim_balance(code, when, amount, currency)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.balance_check == check
    assert group.camt.booked_movement == Decimal("100.00")
    item = group.camt.balance_observations[2]
    assert (item.code, item.raw_date, item.raw_amount, item.currency) == (
        code.decode(),
        when.decode(),
        amount.lstrip(b"-").decode(),
        currency.decode() or None,
    )
    assert item.source_location.xml_path == f"{FIRST_STMT_PATH}/Bal[3]"
    if diagnostic:
        [issue] = [issue for issue in group.diagnostics if issue.code == diagnostic]
        assert issue.location.xml_path == item.source_location.xml_path


def test_interim_currency_mismatch_does_not_replace_the_inferred_account_currency() -> None:
    content = orchard_interim_balance(b"ITBD", b"2026-03-15T12:00:00Z", b"90.70", b"USD")
    content = content.replace(b"<Ccy>EUR</Ccy>", b"", 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.currency == "EUR"
    assert group.camt.booked_movement == Decimal("100.00")
    assert group.camt.balance_check == "UNVERIFIED"
    [unsupported] = [
        issue for issue in group.diagnostics if issue.code == "BANK_CAMT_UNSUPPORTED_CURRENCY"
    ]
    assert unsupported.location.xml_path == f"{FIRST_STMT_PATH}/Bal[3]"


def orchard_code_count(*reports: bytes, extra_entry: bytes = b"") -> bytes:
    items = b"".join(
        b"<TtlNtriesPerBkTxCd>" + report + b"</TtlNtriesPerBkTxCd>" for report in reports
    )
    return CAMT_08.replace(b"<Ntry>", b"<TxsSummry>" + items + b"</TxsSummry><Ntry>", 1).replace(
        b"</Stmt>", extra_entry + b"</Stmt>", 1
    )


MATCHING_CODE = b"<BkTxCd><Prtry><Cd>DEMO-BATCH</Cd></Prtry></BkTxCd>"
MATCHING_PENDING = (
    b'<Ntry><Amt Ccy="EUR">0.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts><Cd>PDNG</Cd></Sts>'
    + MATCHING_CODE
    + b"</Ntry>"
)
CODE_COUNT_CASES = [
    pytest.param(
        b"<NbOfNtries>1</NbOfNtries>" + MATCHING_CODE, b"", 1, None, id="one-parent-two-details"
    ),
    pytest.param(
        b"<NbOfNtries>2</NbOfNtries>" + MATCHING_CODE,
        b"",
        1,
        "BANK_CAMT_ENTRY_COUNT_MISMATCH",
        id="batch-double-count",
    ),
    pytest.param(
        b"<NbOfNtries>2</NbOfNtries>" + MATCHING_CODE,
        MATCHING_PENDING,
        2,
        None,
        id="unqualified-all-parent-entries",
    ),
    pytest.param(
        b"<NbOfNtries>1</NbOfNtries><FcstInd>0</FcstInd>" + MATCHING_CODE,
        MATCHING_PENDING,
        1,
        None,
        id="booked-qualifier",
    ),
    pytest.param(
        b"<NbOfNtries>1</NbOfNtries><FcstInd>true</FcstInd>" + MATCHING_CODE,
        MATCHING_PENDING,
        None,
        "BANK_CAMT_UNVERIFIED_ENTRY_COUNT",
        id="forecast-basis-unknown",
    ),
    pytest.param(
        b"<NbOfNtries>1</NbOfNtries>" + MATCHING_CODE + b"<Dt><Dt>2026-03-05</Dt></Dt>",
        b"",
        None,
        "BANK_CAMT_UNVERIFIED_ENTRY_COUNT",
        id="date-is-of-summary",
    ),
    pytest.param(
        b"<NbOfNtries>1</NbOfNtries><BkTxCd><Prtry><Cd>DEMO-BATCH</Cd><Issr>BANK</Issr></Prtry></BkTxCd>",
        b"",
        None,
        "BANK_CAMT_UNVERIFIED_ENTRY_COUNT",
        id="entry-issuer-unknown",
    ),
    pytest.param(
        b"<NbOfNtries>0</NbOfNtries><BkTxCd><Prtry><Cd>OTHER</Cd></Prtry></BkTxCd>",
        b"",
        0,
        None,
        id="other-proprietary-code",
    ),
    pytest.param(
        b"<NbOfNtries>1</NbOfNtries>",
        b"",
        None,
        "BANK_CAMT_UNVERIFIED_ENTRY_COUNT",
        id="report-code-missing",
    ),
]


@pytest.mark.parametrize(("report", "extra_entry", "observed", "diagnostic"), CODE_COUNT_CASES)
def test_reported_code_counts_use_parent_entry_evidence_and_preserve_scope(
    report: bytes, extra_entry: bytes, observed: int | None, diagnostic: str | None
) -> None:
    group = bank_camt.review_balances(
        bank_camt.extract(orchard_code_count(report, extra_entry=extra_entry)).statements[0]
    )
    [count] = group.camt.entry_counts
    path = f"{FIRST_STMT_PATH}/TxsSummry/TtlNtriesPerBkTxCd[1]"
    assert count.source_location.xml_path == f"{path}/NbOfNtries"
    assert count.observed_count == observed
    scope = count.transaction_code_scope
    assert scope.source_location.xml_path == path
    if b"<BkTxCd>" in report:
        assert scope.code_fields[0].location.xml_path == f"{path}/BkTxCd/Prtry/Cd"
    if b"<FcstInd>" in report:
        assert scope.forecast_indicator.location.xml_path == f"{path}/FcstInd"
        assert scope.forecast_indicator.value.encode() in report
    if b"<Dt>" in report:
        [when] = scope.date_observations
        assert when.raw_value == "2026-03-05"
        assert when.source_location.xml_path == f"{path}/Dt/Dt"
    assert group.camt.balance_check == ("UNVERIFIED" if diagnostic else "MATCHED")
    if diagnostic:
        [issue] = [issue for issue in group.diagnostics if issue.code == diagnostic]
        assert issue.location.xml_path == count.source_location.xml_path


def test_code_credit_and_debit_subcounts_keep_separate_located_evidence() -> None:
    subcounts = (
        b"<CdtNtries><NbOfNtries>1</NbOfNtries></CdtNtries>"
        b"<DbtNtries><NbOfNtries>2</NbOfNtries></DbtNtries>"
    )
    group = bank_camt.review_balances(
        bank_camt.extract(
            orchard_code_count(
                subcounts + MATCHING_CODE,
                b"<NbOfNtries>1</NbOfNtries>" + MATCHING_CODE,
                extra_entry=MATCHING_PENDING,
            )
        ).statements[0]
    )
    credit, debit, total = group.camt.entry_counts
    assert [(count.kind, count.observed_count) for count in (credit, debit, total)] == [
        ("CRDT", 1),
        ("DBIT", 1),
        ("TOTAL", 2),
    ]
    assert (
        debit.source_location.xml_path
        == f"{FIRST_STMT_PATH}/TxsSummry/TtlNtriesPerBkTxCd[1]/DbtNtries/NbOfNtries"
    )
    assert (
        total.source_location.xml_path
        == f"{FIRST_STMT_PATH}/TxsSummry/TtlNtriesPerBkTxCd[2]/NbOfNtries"
    )
    assert group.camt.balance_check == "UNVERIFIED"


def test_02_code_count_with_net_direction_uses_the_reported_booking_scope() -> None:
    summary = (
        b"<c:TtlNtriesPerBkTxCd><c:NbOfNtries>1</c:NbOfNtries>"
        b"<c:TtlNetNtryAmt>5.30</c:TtlNetNtryAmt><c:CdtDbtInd>DBIT</c:CdtDbtInd>"
        b"<c:FcstInd>false</c:FcstInd><c:BkTxCd><c:Prtry><c:Cd>DEMO-CARD</c:Cd>"
        b"</c:Prtry></c:BkTxCd></c:TtlNtriesPerBkTxCd>"
    )
    content = CAMT_02.replace(b"</c:TxsSummry>", summary + b"</c:TxsSummry>")
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    total, code_count = group.camt.entry_counts
    assert total.observed_count == 2
    assert (code_count.kind, code_count.observed_count) == ("TOTAL", 1)
    assert code_count.source_location.xml_path == (
        f"{FIRST_STMT_PATH}/TxsSummry/TtlNtriesPerBkTxCd[1]/NbOfNtries"
    )
    assert group.camt.balance_check == "MATCHED"


MULTICURRENCY_CAMT = CAMT_08.replace(
    b'<Amt Ccy="EUR">60.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>',
    b'<Amt Ccy="EUR">60.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>'
    b'<AmtDtls><InstdAmt><Amt Ccy="GBP">+051.23</Amt></InstdAmt>'
    b'<TxAmt><Amt Ccy="USD">64.52</Amt></TxAmt>'
    b'<CntrValAmt><Amt Ccy="EUR">61.79</Amt></CntrValAmt>'
    b'<AnncdPstngAmt><Amt Ccy="EUR">59.40</Amt></AnncdPstngAmt>'
    b'<PrtryAmt><Tp>AOS</Tp><Amt Ccy="CHF">62.35</Amt></PrtryAmt>'
    b'<PrtryAmt><Tp>DEMO-GROSS</Tp><Amt Ccy="CAD">88.15</Amt></PrtryAmt></AmtDtls>',
    1,
).replace(
    b"<Refs><EndToEndId>ORCHARD-BOX-P</EndToEndId><TxId>ORCHARD-DETAIL-PLUM</TxId></Refs>",
    b"<Refs><MsgId>ORCHARD-ORIGINAL-MESSAGE</MsgId><ClrSysRef>ORCHARD-CLEARING-REF</ClrSysRef></Refs>",
    1,
)
MULTICURRENCY_02 = CAMT_02.replace(
    b"<c:NtryDtls>",
    b'<c:AmtDtls><c:InstdAmt><c:Amt Ccy="GBP">4.42</c:Amt></c:InstdAmt>'
    b'<c:TxAmt><c:Amt Ccy="USD">5.65</c:Amt></c:TxAmt>'
    b'<c:CntrValAmt><c:Amt Ccy="EUR">5.49</c:Amt></c:CntrValAmt></c:AmtDtls><c:NtryDtls>',
    1,
).replace(
    b'<c:AmtDtls><c:TxAmt><c:Amt Ccy="EUR">5.30</c:Amt></c:TxAmt></c:AmtDtls>',
    b'<c:AmtDtls><c:InstdAmt><c:Amt Ccy="GBP">4.43</c:Amt></c:InstdAmt>'
    b'<c:TxAmt><c:Amt Ccy="USD">5.66</c:Amt></c:TxAmt>'
    b'<c:CntrValAmt><c:Amt Ccy="EUR">5.48</c:Amt></c:CntrValAmt></c:AmtDtls>',
    1,
)


def camt_batch_count(
    version: str,
    raw_count: str | None,
    detail_count: int,
    *,
    summary_sibling: bool = False,
    direct_parent: bool = False,
    batch_reported: bool = True,
) -> bytes:
    prefix = "c:" if version == "02" else ""
    count_tag = f"{prefix}NbOfTxs"
    count_xml = (
        b"" if raw_count is None else (
            f"<{count_tag}>{raw_count}</{count_tag}>" if raw_count else f"<{count_tag}/>"
        ).encode()
    )

    if version == "02":
        content = CAMT_02.replace(
            b"<c:NtryDtls>",
            b"<c:NtryDtls><c:Btch>" + count_xml + b"</c:Btch>",
            1,
        ).replace(
            b"</c:NtryDtls>",
            b'<c:TxDtls><c:AmtDtls><c:TxAmt><c:Amt Ccy="EUR">31.48</c:Amt>'
            b"</c:TxAmt></c:AmtDtls></c:TxDtls></c:NtryDtls>",
            1,
        )
        if not direct_parent:
            content = content.replace(b"<c:NtryRef>HARBOR-OUT-35</c:NtryRef>", b"").replace(
                b"<c:AcctSvcrRef>HARBOR-SERVICE-55</c:AcctSvcrRef>", b""
            )
    else:
        content = CAMT_08.replace(b"<NbOfTxs>2</NbOfTxs>", count_xml, 1)
        if not direct_parent:
            content = content.replace(b"<NtryRef>ORCHARD-LOCKER-7</NtryRef>", b"").replace(
                b"<AddtlNtryInf>Orchard stall receipts</AddtlNtryInf>", b""
            )
    if not batch_reported:
        content = re.sub(rf"<{prefix}Btch>.*?</{prefix}Btch>".encode(), b"", content, count=1)
    tag = f"{prefix}TxDtls".encode()
    details = re.findall(rb"<" + tag + rb">.*?</" + tag + rb">", content, re.DOTALL)
    for detail in details[detail_count:]:
        content = content.replace(detail, b"", 1)
    end = f"</{prefix}NtryDtls>".encode()
    if summary_sibling:
        content = content.replace(
            end,
            end + (
                f"<{prefix}NtryDtls><{prefix}Btch><{prefix}PmtInfId>DEMO-SUMMARY</{prefix}PmtInfId>"
                f"<{count_tag}>1</{count_tag}></{prefix}Btch></{prefix}NtryDtls>"
            ).encode(),
            1,
        )
    if direct_parent:
        content = content.replace(
            f"<{prefix}NtryDtls>".encode(),
            (
                f"<{prefix}RltdDts><{prefix}TxDtTm>2026-02-01T09:00:00Z</{prefix}TxDtTm>"
                f"</{prefix}RltdDts><{prefix}RmtInf>"
                f"<{prefix}Ustrd>Parent remittance</{prefix}Ustrd>"
                f"</{prefix}RmtInf><{prefix}NtryDtls>"
            ).encode(),
            1,
        )
    return content


def camt_external_details(
    content: bytes, version: str, message_name: str | None, message_id: str | None
) -> bytes:
    prefix = "c:" if version == "02" else ""
    fields = "".join(
        f"<{prefix}{tag}>{value}</{prefix}{tag}>"
        for tag, value in (("MsgNmId", message_name), ("MsgId", message_id))
        if value is not None
    )
    return content.replace(
        f"</{prefix}BkTxCd>".encode(),
        f"</{prefix}BkTxCd><{prefix}AddtlInfInd>{fields}</{prefix}AddtlInfInd>".encode(),
        1,
    )


def camt_remittance_documents(version: str, *, mixed: bool) -> bytes:
    prefix = "c:" if version == "02" else ""

    def tag(name: str, value: str) -> str:
        return f"<{prefix}{name}>{value}</{prefix}{name}>"

    def document_type(kind: str, value: str, issuer: str = "") -> str:
        return tag("Tp", tag("CdOrPrtry", tag(kind, value)) + issuer)

    documents = (
        tag("RfrdDocInf", document_type("Cd", "CINV") + tag("Nb", "DEMO-INVOICE-01"))
        + tag("RfrdDocInf", document_type("Cd", "CREN"))
        + tag(
            "RfrdDocInf",
            document_type("Prtry", "Bill", tag("Issr", "Demo supplier"))
            + tag("Nb", "DEMO-INVOICE-02"),
        )
    )
    structured = tag("Strd", documents) + tag(
        "Strd",
        tag("RfrdDocInf", tag("Nb", "DEMO-INVOICE-01"))
        + (
            tag("CdtrRefInf", tag("Ref", "DEMO-CREDITOR"))
            + tag("AddtlRmtInf", "Reference note")
            if mixed
            else ""
        ),
    )
    remittance = tag("RmtInf", (tag("Ustrd", "Free text") if mixed else "") + structured)
    # Two local details prevent parent fallback even on a statement with no direct reference.
    content = camt_batch_count(version, "2", 2)
    return re.sub(
        rf"<{prefix}RmtInf>.*?</{prefix}RmtInf>".encode(), remittance.encode(), content, count=1,
    )


def camt_detail_references(version: str, *, proprietary_only: bool) -> bytes:
    prefix = "c:" if version == "02" else ""

    def tag(name: str, value: str) -> str:
        return f"<{prefix}{name}>{value}</{prefix}{name}>"

    def proprietary(kind: str, value: str) -> str:
        return tag("Prtry", tag("Tp", kind) + tag("Ref", value))

    refs = ""
    if not proprietary_only:
        refs = tag("TxId", "DEMO-ISO-ID") + tag("ChqNb", "DEMO-CHEQUE")
        if version == "08":
            refs += "".join(tag(kind, f"DEMO-{kind}") for kind in (
                "AcctOwnrTxId", "AcctSvcrTxId", "MktInfrstrctrTxId", "PrcgId",
            ))
    refs += proprietary("TxId", "DEMO-LOCAL-ID")
    if version == "08":
        refs += proprietary("TxId", "DEMO-LOCAL-ID-2")
    content = camt_batch_count(version, "1", 1)
    return re.sub(
        rf"<{prefix}Refs>.*?</{prefix}Refs>".encode(),
        tag("Refs", refs).encode(),
        content,
        count=1,
    )


def test_parallel_detail_amounts_and_clearing_references_preserve_their_source_paths() -> None:
    group = bank_camt.review_balances(bank_camt.extract(MULTICURRENCY_CAMT).statements[0])
    [parent] = group.candidates
    assert group.camt.booked_movement == parent.amount == Decimal("100.00")
    assert group.camt.balance_check == "MATCHED"
    detail = parent.camt.transaction_details[0]
    amt_details = f"{FIRST_DETAIL_PATH}/AmtDtls"
    assert [
        (item.kind, item.amount, item.raw_value, item.currency, item.source_location.xml_path)
        for item in detail.amount_observations
    ] == [
        ("DETAIL_AMOUNT", Decimal("60.00"), "60.00", "EUR", f"{FIRST_DETAIL_PATH}/Amt"),
        ("INSTRUCTED_AMOUNT", Decimal("51.23"), "+051.23", "GBP", f"{amt_details}/InstdAmt/Amt"),
        ("TRANSACTION_AMOUNT", Decimal("64.52"), "64.52", "USD", f"{amt_details}/TxAmt/Amt"),
        (
            "COUNTER_VALUE_AMOUNT", Decimal("61.79"), "61.79", "EUR",
            f"{amt_details}/CntrValAmt/Amt",
        ),
        (
            "ANNOUNCED_POSTING_AMOUNT", Decimal("59.40"), "59.40", "EUR",
            f"{amt_details}/AnncdPstngAmt/Amt",
        ),
        ("PROPRIETARY_AMOUNT", Decimal("62.35"), "62.35", "CHF", f"{amt_details}/PrtryAmt[1]/Amt"),
        ("PROPRIETARY_AMOUNT", Decimal("88.15"), "88.15", "CAD", f"{amt_details}/PrtryAmt[2]/Amt"),
    ]
    assert detail.amount == Decimal("60.00") and detail.currency == "EUR"
    assert [obs.proprietary_type for obs in detail.amount_observations[-2:]] == [
        "AOS", "DEMO-GROSS",
    ]
    [other_amount] = parent.camt.transaction_details[1].amount_observations
    assert other_amount.kind == "DETAIL_AMOUNT"
    assert [(item.kind, item.value, item.location.xml_path) for item in detail.references] == [
        ("MsgId", "ORCHARD-ORIGINAL-MESSAGE", f"{FIRST_DETAIL_PATH}/Refs/MsgId"),
        ("ClrSysRef", "ORCHARD-CLEARING-REF", f"{FIRST_DETAIL_PATH}/Refs/ClrSysRef"),
    ]
    assert parent.camt.entry_details[0].transaction_details[0] == detail


@pytest.mark.parametrize(
    ("direct", "expected", "currency"),
    [
        (b"", Decimal("64.52"), "USD"),
        (b'<Amt Ccy="EUR">invalid</Amt>', None, "EUR"),
    ],
)
def test_existing_detail_amount_precedence_when_other_roles_are_present(
    direct: bytes, expected: Decimal | None, currency: str
) -> None:
    content = MULTICURRENCY_CAMT.replace(b'<Amt Ccy="EUR">60.00</Amt>', direct, 1)
    group = bank_camt.review_balances(bank_camt.extract(content).statements[0])
    assert group.camt.booked_movement == Decimal("100.00")
    detail = group.candidates[0].camt.transaction_details[0]
    assert detail.amount == expected and detail.currency == currency


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [(b"+0005.30", Decimal("-5.30")), (b"+5,30", None), (b"-5.30", None), (b"", None)],
)
def test_original_posting_amount_preserves_bank_text_and_direction(
    replacement: bytes, expected: Decimal | None
) -> None:
    content = CAMT_02.replace(
        b">5.30</c:Amt><c:CdtDbtInd>DBIT", b">" + replacement + b"</c:Amt><c:CdtDbtInd>DBIT", 1
    )
    [group] = bank_camt.extract(content).statements
    [row] = group.candidates
    assert row.amount == expected
    assert row.camt.direction == "DBIT"
    reported = row.camt.reported_amount
    assert reported.amount == expected
    assert reported.raw_value == replacement.decode()
    assert reported.currency == "EUR"
    assert reported.source_location.xml_path == f"{FIRST_STMT_PATH}/Ntry[1]/Amt"
