"""Synthetic whole-file confirmation and posting proofs on PostgreSQL."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from html import escape
from uuid import UUID, uuid4

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_import_integration import IMPORTS, _upload
from test_bank_import_integration import statement_storage as statement_storage
from test_bank_integration import ENTRIES, _authenticate, _confirm_path, _register_source
from test_bank_pdf import _pdf_page, _table

from jai.auth.backends import cookie_backend
from jai.db import set_rls_company
from jai.models.bank_posting import (
    BankEntryIdentity,
    BankImportConfirmation,
    BankPostedEntry,
    BankPostedObservation,
    BankPostedStatement,
)
from jai.models.company import Company
from jai.models.user import User
from jai.services import bank

pytestmark = pytest.mark.integration

ALPHA = "NL69TEST0000000001"
BRAVO = "NL42TEST0000000002"
JAN = ("2026-01-01", "2026-01-31")
FEB = ("2026-02-01", "2026-02-28")
YEAR = ("2026-01-01", "2026-12-31")
Q4 = ("2026-10-01", "2026-12-31")
MODELS = (
    BankImportConfirmation,
    BankPostedStatement,
    BankPostedEntry,
    BankPostedObservation,
    BankEntryIdentity,
)


@dataclass(frozen=True)
class Movement:
    ref: str
    booking: str
    value: str
    activity: str
    amount: int
    before: int
    description: str
    reversed: bool = False
    detail_count: int | None = None

    @property
    def after(self) -> int:
        return self.before + self.amount


@dataclass(frozen=True)
class Statement:
    ref: str
    account: str
    period: tuple[str, str]
    opening: int
    rows: tuple[Movement, ...] = ()
    reported_gross: int | None = None

    @property
    def closing(self) -> int:
        return self.opening + sum(row.amount for row in self.rows)


JAN_ROW = Movement(
    "bay-1",
    "2026-01-02",
    "2026-01-01",
    "2025-12-31",
    20,
    100,
    "Paper shop",
)
NOV_ROWS = (
    Movement("bay-2", "2026-11-16", "2026-11-16", "2026-11-15", 10, 120, "Birch Books"),
    Movement("bay-3", "2026-11-16", "2026-11-16", "2026-11-15", 10, 130, "Ocean Maps"),
)
BRAVO_ROW = Movement(
    "bay-1",
    "2026-01-03",
    "2026-01-02",
    "2026-01-01",
    20,
    200,
    "Market stall",
)


def _money(amount: int) -> str:
    return f"{amount}.00"


def _money_xml(amount: int) -> str:
    direction = "CRDT" if amount >= 0 else "DBIT"
    return f'<Amt Ccy="EUR">{_money(abs(amount))}</Amt><CdtDbtInd>{direction}</CdtDbtInd>'


def _entry_xml(row: Movement, version: str, only_detail: bool) -> str:
    status = "<Cd>BOOK</Cd>" if version == "08" else "BOOK"
    references = "" if only_detail else f"<AcctSvcrRef>{row.ref}-book</AcctSvcrRef>"
    batch = (
        f"<Btch><NbOfTxs>{row.detail_count}</NbOfTxs></Btch>"
        if row.detail_count is not None
        else ""
    )
    reversal = "<RvslInd>true</RvslInd>" if row.reversed else ""
    return (
        f"<Ntry>{_money_xml(row.amount)}{reversal}<Sts>{status}</Sts>"
        f"<BookgDt><Dt>{row.booking}</Dt></BookgDt><ValDt><Dt>{row.value}</Dt></ValDt>"
        f"{references}<NtryDtls>{batch}<TxDtls><Refs><TxId>{row.ref}</TxId></Refs>"
        f"{_money_xml(row.amount)}<RmtInf><Ustrd>{escape(row.description)}</Ustrd></RmtInf>"
        f"<RltdDts><TxDtTm>{row.activity}T11:02:00+01:00</TxDtTm></RltdDts>"
        "</TxDtls></NtryDtls></Ntry>"
    )


def _statement_xml(statement: Statement, version: str, only_detail: bool) -> str:
    start, end = statement.period
    boundaries = "".join(
        f"<Bal><Tp><CdOrPrtry><Cd>{code}</Cd></CdOrPrtry></Tp>"
        f"{_money_xml(value)}<Dt><Dt>{day}</Dt></Dt></Bal>"
        for code, value, day in (
            ("OPBD", statement.opening, start),
            ("CLBD", statement.closing, end),
        )
    )
    gross = (
        statement.reported_gross
        if statement.reported_gross is not None
        else sum(abs(row.amount) for row in statement.rows)
    )
    return (
        f"<Stmt><Id>{statement.ref}</Id><FrToDt>"
        f"<FrDtTm>{start}T00:00:00+01:00</FrDtTm><ToDtTm>{end}T23:59:59+01:00</ToDtTm></FrToDt>"
        f"<Acct><Id><IBAN>{statement.account}</IBAN></Id><Ccy>EUR</Ccy></Acct>{boundaries}"
        f"<TxsSummry><TtlNtries><NbOfNtries>{len(statement.rows)}</NbOfNtries>"
        f"<Sum>{_money(gross)}</Sum></TtlNtries></TxsSummry>"
        f"{''.join(_entry_xml(row, version, only_detail) for row in statement.rows)}</Stmt>"
    )


def _camt(*statements: Statement, version: str = "08", only_detail: bool = False) -> bytes:
    groups = "".join(_statement_xml(stmt, version, only_detail) for stmt in statements)
    return (
        f'<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.{version}">'
        f"<BkToCstmrStmt><GrpHdr><MsgId>Synthetic</MsgId></GrpHdr>{groups}</BkToCstmrStmt>"
        "</Document>"
    ).encode()


def _csv(rows: tuple[Movement, ...]) -> bytes:
    lines = ["Booked,Value,Activity,Amount,Currency,Before,After,Description"]
    for row in reversed(rows):
        lines.append(
            ",".join(
                (
                    row.booking,
                    row.value,
                    row.activity,
                    _money(row.amount),
                    "EUR",
                    _money(row.before),
                    _money(row.after),
                    row.description,
                )
            )
        )
    return ("\n".join(lines) + "\n").encode()


def _pdf(
    statement: Statement, *, closing_offset: int = 0, credits_offset: int = 0,
) -> bytes:
    start, end = statement.period
    credits = sum(max(0, row.amount) for row in statement.rows)
    debits = sum(max(0, -row.amount) for row in statement.rows)
    rows = "".join(
        f"<tr><td>{row.activity}</td><td>{escape(row.description)}</td><td>Transfer</td>"
        f"<td>{_money(row.amount) if row.amount >= 0 else ''}</td>"
        f"<td>{_money(-row.amount) if row.amount < 0 else ''}</td><td>{_money(row.after)}</td></tr>"
        for row in statement.rows
    )
    return _pdf_page(
        f"<p>IBAN: {statement.account}</p><p>Currency: EUR</p>"
        f"<p>Statement period: {start} to {end}</p>"
        f"<p>Opening balance: EUR {_money(statement.opening)}</p>"
        + _table(rows)
        + f"<p>Total money in: EUR {_money(credits + credits_offset)}</p>"
        f"<p>Total money out: EUR {_money(debits)}</p>"
        f"<p>Closing balance: EUR {_money(statement.closing + closing_offset)}</p>"
        f"<p>Number of transactions: {len(statement.rows)}</p><p>Page 1 of 1</p>"
    )


async def _opening(
    client: AsyncClient,
    source_id: str,
    balance: int,
    version: int = 0,
    *,
    date: str = JAN[0],
):
    body = {"expected_version": version, "opening_date": date, "balance": _money(balance)}
    if version:
        body["reason"] = "Reviewed independent source evidence."
    return await client.post(_confirm_path(source_id), json=body)


async def _source(client: AsyncClient, iban: str, opening: int, *, date: str = JAN[0]) -> str:
    source_id = (await _register_source(client, {"label": iban, "iban": iban}))["id"]
    response = await _opening(client, source_id, opening, date=date)
    assert response.status_code == 200, response.text
    return source_id


async def _new_import(client: AsyncClient, extension: str, data: bytes) -> str:
    media = {"xml": "application/xml", "csv": "text/csv", "pdf": "application/pdf"}
    response = await _upload(
        client,
        filename=f"statement.{extension}",
        content=data,
        content_type=media[extension],
    )
    assert response.status_code == 200, response.text
    assert not response.json()["duplicate"]
    return f"{IMPORTS}/{response.json()['item']['id']}"


async def _get(client: AsyncClient, path: str) -> dict:
    response = await client.get(path)
    assert response.status_code == 200, response.text
    return response.json()


async def _approve_csv(
    client: AsyncClient, path: str, source_id: str, *, has_reference: bool = False,
    period: tuple[str, str] = YEAR,
) -> dict:
    preview = await _get(client, f"{path}/preview")
    response = await client.put(
        f"{path}/csv-mapping",
        json={
            "expected_review_version": preview["review_version"],
            "source_id": source_id,
            "coverage_start": period[0],
            "coverage_end": period[1],
            "mapping": {
                "columns": {
                    "booking_date": "Booked",
                    "value_date": "Value",
                    "transaction_date": "Activity",
                    "amount": "Amount",
                    "currency": "Currency",
                    "balance_before": "Before",
                    "balance_after": "After",
                    "description": "Description",
                    **({"reference": "Reference"} if has_reference else {}),
                }
            },
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["preview"]


async def _plan(client: AsyncClient, path: str) -> dict:
    return await _get(client, f"{path}/confirmation-plan")


async def _confirm(
    client: AsyncClient,
    path: str,
    version: int,
    decisions: list[dict] | None = None,
):
    return await client.post(
        f"{path}/confirm",
        json={
            "expected_review_version": version,
            "decisions": decisions or [],
        },
    )


async def _ready(client: AsyncClient, path: str) -> dict:
    plan = await _plan(client, path)
    if plan["state"] == "CONFIRMED":
        assert plan["confirmation"] is not None
    else:
        assert plan["state"] == "READY", plan
    response = await _confirm(client, path, plan["review_version"])
    assert response.status_code == 200, response.text
    return response.json()


async def _counts(maker: async_sessionmaker[AsyncSession]) -> tuple[int, ...]:
    async with maker() as session:
        return tuple(
            [
                (await session.scalar(select(func.count()).select_from(model))) or 0
                for model in MODELS
            ]
        )


@pytest.mark.parametrize("kind", ("xml", "xml_timestamp", "csv"))
async def test_outside_booking_diagnostics_link_each_nonempty_candidate(
    db_client: AsyncClient, statement_storage, admin_session_maker, kind: str,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 120)
    rows = tuple(replace(row, booking=FEB[0]) for row in NOV_ROWS)
    if kind == "csv":
        path = await _new_import(db_client, "csv", _csv(rows))
    else:
        original = _camt(Statement("January", ALPHA, JAN, 120, rows))
        if kind == "xml_timestamp":
            original = original.replace(
                b"<BookgDt><Dt>2026-02-01</Dt></BookgDt>",
                b"<BookgDt><DtTm>2026-02-01T10:00:00+01:00</DtTm></BookgDt>",
            )
        path = await _new_import(db_client, "xml", original)
    if kind == "csv":
        approved = await _approve_csv(db_client, path, source, period=YEAR)
        changed = await db_client.patch(f"{path}/review", json={
            "expected_review_version": approved["review_version"],
            "reason": "Synthetic statement coverage revision",
            "statements": [{
                "id": approved["statements"][0]["id"],
                "coverage_start": JAN[0], "coverage_end": JAN[1],
            }],
        })
        assert changed.status_code == 200, changed.text
    preview = await _get(db_client, f"{path}/preview")
    (group,) = preview["statements"]
    plan = await _plan(db_client, path)
    dates = [item for item in plan["groups"][0]["issues"] if item["code"] == "UNRESOLVED_DATE"]
    assert len(dates) == 2
    locations = []
    for candidate in group["candidates"]:
        (item,) = [item for item in dates if item["candidate_id"] == candidate["id"]]
        (diagnostic,) = item["review_diagnostics"]
        assert diagnostic in group["diagnostics"]
        assert diagnostic["code"] == (
            f"BANK_{'CSV' if kind == 'csv' else 'CAMT'}_BOOKING_OUTSIDE_COVERAGE"
        )
        if kind == "xml_timestamp":
            assert diagnostic["location"]["xml_path"].endswith("/BookgDt/DtTm")
        assert diagnostic["severity"] == "BLOCKING"
        assert diagnostic["missing_field"] is None
        assert diagnostic["review_target"] == {
            "statement_id": group["id"], "candidate_id": candidate["id"], "field": "booking_date",
        }
        locations.append(diagnostic["location"])
    assert locations[0] != locations[1]
    assert (await _confirm(db_client, path, plan["review_version"])).status_code == 409
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)

    changed = await db_client.patch(f"{path}/review", json={
        "expected_review_version": plan["review_version"],
        "reason": "Synthetic conflicting date revision",
        "statements": [{"id": group["id"], "candidates": [{
            "id": group["candidates"][0]["id"], "booking_date": JAN[0],
        }]}],
    })
    assert changed.status_code == 200, changed.text
    updated = await _plan(db_client, path)
    (conflict,) = [
        item for item in updated["groups"][0]["issues"]
        if item["code"] == "UNRESOLVED_DATE"
        and item["candidate_id"] == group["candidates"][0]["id"]
    ]
    assert conflict["review_diagnostics"] == []


@pytest.mark.parametrize(
    ("account_currency", "expected_currency"),
    (("USD", "USD"), ("EUR", "EUR"), (None, None)),
)
async def test_currency_guidance_links_only_the_original_account_currency(
    db_client: AsyncClient, statement_storage, admin_session_maker,
    account_currency: str | None, expected_currency: str | None,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, BRAVO, 200)
    alpha = Statement("January A", ALPHA, JAN, 100, (JAN_ROW,))
    bravo = Statement("January B", BRAVO, JAN, 200, (BRAVO_ROW,))
    statement = _statement_xml(alpha, "08", False).encode()
    if account_currency == "USD":
        first = statement.replace(b"EUR", b"USD")
    else:
        first = statement.replace(b'<Ntry><Amt Ccy="EUR">', b'<Ntry><Amt Ccy="USD">')
        if account_currency is None:
            first = first.replace(b"<Ccy>EUR</Ccy>", b"")
    original = _camt(alpha, bravo).replace(statement, first, 1)
    path = await _new_import(db_client, "xml", original)
    preview = await _get(db_client, f"{path}/preview")
    group, valid_group = preview["statements"]
    assert group["currency"] == expected_currency
    assert group["source_id"] is None
    plan = await _plan(db_client, path)
    by_id = {item["statement_id"]: item for item in plan["groups"]}
    assert by_id[valid_group["id"]]["state"] == "VERIFIED"
    assert plan["state"] == "BLOCKED"
    issues = by_id[group["id"]]["issues"]
    (missing_source,) = [item for item in issues if item["code"] == "SOURCE_REQUIRED"]
    assert missing_source["review_diagnostics"][0]["missing_field"]["field"] == "source_id"
    currency_issues = [item for item in issues if item["code"] == "CURRENCY_MISMATCH"]
    foreign = [
        item for item in group["diagnostics"] if item["code"] == "BANK_CAMT_UNSUPPORTED_CURRENCY"
    ]
    assert all(item["severity"] == "BLOCKING" for item in foreign)
    assert any(item["location"]["xml_path"].endswith("/Ntry[1]") for item in foreign)
    if account_currency == "USD":
        (issue,) = currency_issues
        (account_evidence,) = [
            item for item in foreign if item["location"]["xml_path"].endswith("/Acct/Ccy")
        ]
        assert issue["review_diagnostics"] == [account_evidence]
    elif account_currency is None:
        (issue,) = currency_issues
        assert issue["review_diagnostics"] == []
    else:
        assert currency_issues == []
    assert (await _confirm(db_client, path, plan["review_version"])).status_code == 409
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize(
    ("kind", "diagnostic_code"),
    (
        ("xml", "BANK_CAMT_BALANCE_MISMATCH"),
        ("csv", "BANK_CSV_STATEMENT_BALANCE"),
        ("pdf", "BANK_PDF_PAGE_TOTALS"),
        ("pdf_extra_total", "BANK_PDF_PAGE_TOTALS"),
        ("camt_summary", "BANK_CAMT_SUMMARY_TOTAL"),
    ),
)
async def test_balance_guidance_only_links_equivalent_diagnostics(
    db_client: AsyncClient, statement_storage, kind: str, diagnostic_code: str,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 100)
    statement = Statement("January", ALPHA, JAN, 100, (JAN_ROW,))
    if kind == "camt_summary":
        path = await _new_import(db_client, "xml", _camt(replace(statement, reported_gross=21)))
    elif kind == "xml":
        original = _camt(statement).replace(b'120.00</Amt>', b'121.00</Amt>')
        path = await _new_import(db_client, "xml", original)
    elif kind == "csv":
        path = await _new_import(db_client, "csv", _csv((JAN_ROW,)))
        approved = await _approve_csv(db_client, path, source, period=JAN)
        changed = await db_client.patch(f"{path}/review", json={
            "expected_review_version": approved["review_version"],
            "reason": "Synthetic statement closing balance",
            "statements": [{
                "id": approved["statements"][0]["id"],
                "opening_balance": "100.00", "closing_balance": "121.00",
            }],
        })
        assert changed.status_code == 200, changed.text
    else:
        path = await _new_import(db_client, "pdf", _pdf(
            statement, closing_offset=1, credits_offset=int(kind == "pdf_extra_total"),
        ))

    preview = await _get(db_client, f"{path}/preview")
    (group,) = preview["statements"]
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED"
    (issue,) = [item for item in plan["groups"][0]["issues"] if item["code"] == "BALANCE_MISMATCH"]
    if kind != "camt_summary":
        assert Decimal(issue["expected_balance"]) == 120
        assert Decimal(issue["reported_balance"]) == 121
    (diagnostic,) = issue["review_diagnostics"]
    assert diagnostic in group["diagnostics"] and diagnostic["code"] == diagnostic_code
    assert diagnostic["severity"] == "BLOCKING"
    if kind == "pdf_extra_total":
        (credits, closing) = sorted(
            (item for item in group["diagnostics"] if item["code"] == diagnostic_code),
            key=lambda item: item["location"]["row"],
        )
        assert credits["location"]["page"] == closing["location"]["page"]
        assert diagnostic == closing


@pytest.mark.parametrize("version", ("02", "08"))
async def test_camt_opening_guidance_keeps_identical_causes_scoped_and_confirmation_atomic(
    db_client: AsyncClient, statement_storage, admin_session_maker, version: str,
) -> None:
    await _authenticate(db_client)
    alpha = await _source(db_client, ALPHA, 100)
    bravo = await _source(db_client, BRAVO, 200)
    original = _camt(
        Statement("January A", ALPHA, JAN, 100, (JAN_ROW,)),
        Statement("January B", BRAVO, JAN, 200, (BRAVO_ROW,)),
        version=version,
    )
    without_openings, removed = re.subn(
        rb"<Bal><Tp><CdOrPrtry><Cd>OPBD</Cd>.*?</Bal>", b"", original,
    )
    assert removed == 2
    path = await _new_import(db_client, "xml", without_openings)
    review = await _get(db_client, f"{path}/preview")
    plan = await _plan(db_client, path)
    by_id = {group["statement_id"]: group for group in plan["groups"]}
    locations = []
    for group in review["statements"]:
        (issue,) = [
            issue for issue in group["diagnostics"]
            if (issue["missing_field"] or {}).get("field") == "opening_balance"
        ]
        assert issue["code"] == "BANK_CAMT_MISSING_FIELD" and issue["severity"] == "BLOCKING"
        assert issue["missing_field"]["statement_id"] == group["id"]
        locations.append(issue["location"]["xml_path"])
        posting = by_id[group["id"]]
        assert posting["state"] == "BLOCKED"
        assert any(issue in item["review_diagnostics"] for item in posting["issues"])
        assert all(item["code"] != "OPENING_REQUIRED" for item in posting["issues"])
    assert len(set(locations)) == 2
    group = next(group for group in review["statements"] if group["source_id"] == alpha)
    changed = await db_client.patch(f"{path}/review", json={
        "expected_review_version": review["review_version"],
        "reason": "Synthetic statement evidence",
        "statements": [{"id": group["id"], "opening_balance": "100.00"}],
    })
    assert changed.status_code == 200, changed.text
    updated = await _plan(db_client, path)
    reviewed = {group["source_id"]: group for group in changed.json()["statements"]}
    assert reviewed[alpha]["opening_balance"] == "100.00"
    codes = {issue["code"] for issue in reviewed[alpha]["diagnostics"]}
    assert "BANK_CAMT_UNVERIFIED_BALANCES" in codes
    assert reviewed[bravo]["opening_balance"] is None
    assert {
        group["source_id"]: group["state"] for group in updated["groups"]
    } == {
        alpha: "BLOCKED", bravo: "BLOCKED",
    }
    assert (await _confirm(db_client, path, updated["review_version"])).status_code == 409
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("version", ("02", "08"))
async def test_two_accounts_block_and_retry_whole_file(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
    version: str,
) -> None:
    await _authenticate(db_client)
    alpha = await _source(db_client, ALPHA, 100)
    bravo = await _source(db_client, BRAVO, 205)
    path = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("January A", ALPHA, JAN, 100, (JAN_ROW,)),
            Statement("January B", BRAVO, JAN, 200, (BRAVO_ROW,)),
            version=version,
        ),
    )
    plan = await _plan(db_client, path)
    assert plan["state"] == "BLOCKED"
    groups = {group["source_id"]: group for group in plan["groups"]}
    assert groups[alpha]["state"] == "VERIFIED"
    assert groups[bravo]["state"] == "BLOCKED"
    (issue,) = groups[bravo]["issues"]
    assert (issue["code"], issue["expected_balance"], issue["reported_balance"]) == (
        "BALANCE_CHAIN_CONFLICT",
        "205.00",
        "200.00",
    )
    assert issue["account_opened_on"] is None
    denied = await _confirm(db_client, path, plan["review_version"])
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "BANK_IMPORT_POSTING_BLOCKED"
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)
    assert (await _get(db_client, ENTRIES))["entries"] == []

    assert (await _opening(db_client, bravo, 200, 1)).status_code == 200
    stale = await _confirm(db_client, path, plan["review_version"] + 1)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "BANK_IMPORT_VERSION_CONFLICT"
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)

    result = await _ready(db_client, path)
    assert (result["new_entries"], result["linked_entries"]) == (2, 0)
    assert (await _plan(db_client, path))["confirmation"] == result
    assert await _ready(db_client, path) == result
    assert await _counts(admin_session_maker) == (1, 2, 2, 2, 4)
    assert (await _get(db_client, f"{path}/preview"))["status"] == "CONFIRMED"
    ledger = await _get(db_client, ENTRIES)
    a_entry = next(entry for entry in ledger["entries"] if entry["source_id"] == alpha)
    assert [a_entry[key] for key in ("booking_date", "value_date", "transaction_date")] == [
        "2026-01-02",
        "2026-01-01",
        "2025-12-31",
    ]
    assert {row["source_id"]: row["balance"] for row in ledger["balances"]} == {
        alpha: "120.00",
        bravo: "220.00",
    }
    opening_conflict = await _opening(db_client, bravo, 201, 2)
    assert opening_conflict.status_code == 409
    assert opening_conflict.json()["detail"]["code"] == "BANK_OPENING_EVIDENCE_CONFLICT"

    # Once posted, the old review and evidence cannot be discarded or edited.
    discard = await db_client.post(
        f"{path}/discard",
        json={"expected_review_version": plan["review_version"]},
    )
    assert discard.status_code == 409 and discard.json()["detail"]["status"] == "CONFIRMED"
    assert (await _get(db_client, ENTRIES)) == ledger


@pytest.mark.parametrize("camt_version", ("02", "08"))
async def test_actual_account_opening_blocks_entire_camt_until_corrected(
    db_client: AsyncClient, statement_storage, admin_session_maker, camt_version: str,
) -> None:
    await _authenticate(db_client)
    alpha = (await _register_source(db_client, {"label": ALPHA, "iban": ALPHA}))["id"]
    bravo = await _source(db_client, BRAVO, 200)
    opening = {"opening_date": JAN[0], "account_opened_on": JAN[0], "balance": "100.00"}
    response = await db_client.post(_confirm_path(alpha), json={"expected_version": 0, **opening})
    assert response.status_code == 200, response.text
    assert response.json()["opening"]["account_opened_on"] == JAN[0]

    earlier = ("2025-01-01", "2025-12-31")
    row = Movement("historic", "2025-06-16", "2025-06-16", "2025-06-16", 100, 0, "Deposit")
    original = _camt(
        Statement("Earlier A", ALPHA, earlier, 0, (row,)),
        Statement("January B", BRAVO, JAN, 200, (BRAVO_ROW,)),
        version=camt_version,
    )
    path = await _new_import(db_client, "xml", original)
    plan = await _plan(db_client, path)
    groups = {group["source_id"]: group for group in plan["groups"]}
    assert plan["state"] == groups[alpha]["state"] == "BLOCKED"
    assert groups[bravo]["state"] == "VERIFIED"
    (issue,) = groups[alpha]["issues"]
    assert (issue["code"], issue["account_opened_on"]) == (
        "ACCOUNT_OPENING_DATE_CONFLICT", JAN[0],
    )
    assert issue["expected_balance"] is issue["reported_balance"] is None

    version = plan["review_version"]
    denied = await _confirm(db_client, path, version)
    assert denied.status_code == 409, denied.text
    assert denied.json()["detail"] == {
        "code": "BANK_IMPORT_POSTING_BLOCKED", "current_review_version": version, "plan": plan,
    }
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)
    assert (await _get(db_client, ENTRIES))["entries"] == []
    retained = await db_client.get(f"{path}/original")
    assert retained.status_code == 200 and retained.content == original

    corrected = await db_client.post(
        _confirm_path(alpha),
        json={
            **opening, "expected_version": 1, "account_opened_on": earlier[0],
            "reason": "Checked the original account opening record.",
        },
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["opening"]["account_opened_on"] == earlier[0]
    ready = await _plan(db_client, path)
    assert ready["state"] == "READY" and ready["review_version"] == version
    assert all(group["state"] == "VERIFIED" for group in ready["groups"])
    result = await _ready(db_client, path)
    assert (result["new_entries"], result["linked_entries"]) == (2, 0)
    assert await _counts(admin_session_maker) == (1, 2, 2, 2, 4)

    inverse = await db_client.post(
        _confirm_path(alpha),
        json={
            **opening, "expected_version": 2, "account_opened_on": "2025-01-02",
            "reason": "Check an inconsistent actual opening date.",
        },
    )
    assert inverse.status_code == 409, inverse.text
    assert inverse.json()["detail"]["code"] == "BANK_OPENING_EVIDENCE_CONFLICT"
    assert await _ready(db_client, path) == result
    assert await _counts(admin_session_maker) == (1, 2, 2, 2, 4)


async def test_actual_account_opening_rechecks_a_ready_csv_at_confirmation(
    db_client: AsyncClient, statement_storage, admin_session_maker,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 100)
    period = ("2025-01-01", "2025-12-31")
    row = Movement("historic", "2025-06-16", "2025-06-16", "2025-06-16", 100, 0, "Deposit")
    path = await _new_import(db_client, "csv", _csv((row,)))
    await _approve_csv(db_client, path, source, period=period)
    ready = await _plan(db_client, path)
    assert ready["state"] == "READY"

    opening = await db_client.post(
        _confirm_path(source),
        json={
            "expected_version": 1, "opening_date": JAN[0], "account_opened_on": JAN[0],
            "balance": "100.00", "reason": "Confirmed the actual opening date.",
        },
    )
    assert opening.status_code == 200, opening.text
    denied = await _confirm(db_client, path, ready["review_version"])
    assert denied.status_code == 409, denied.text
    detail = denied.json()["detail"]
    assert detail["code"] == "BANK_IMPORT_POSTING_BLOCKED"
    (group,) = detail["plan"]["groups"]
    assert group["source_id"] == source and group["state"] == "BLOCKED"
    (issue,) = group["issues"]
    assert (issue["code"], issue["account_opened_on"]) == (
        "ACCOUNT_OPENING_DATE_CONFLICT", JAN[0],
    )
    assert detail["plan"] == await _plan(db_client, path)
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)

    cleared = await db_client.post(
        _confirm_path(source),
        json={
            "expected_version": 2, "opening_date": JAN[0], "account_opened_on": None,
            "balance": "100.00", "reason": "The exact opening date lacks evidence.",
        },
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["opening"]["account_opened_on"] is None
    result = await _ready(db_client, path)
    assert result["review_version"] == ready["review_version"]
    assert result["new_entries"] == 1
    [entry] = (await _get(db_client, ENTRIES))["entries"]
    assert (entry["booking_date"], entry["amount"]) == (row.booking, "100.00")


@pytest.mark.parametrize("order", (("pdf", "csv", "xml"), ("xml", "csv", "pdf")))
async def test_filled_annual_and_quarterly_statement_in_both_orders(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
    order: tuple[str, ...],
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 100)
    annual = Statement("Annual", ALPHA, YEAR, 100, (JAN_ROW, *NOV_ROWS))
    quarterly = Statement("Quarter four", ALPHA, Q4, 120, NOV_ROWS)
    formats = {"pdf": _pdf(quarterly), "csv": _csv(annual.rows), "xml": _camt(annual)}
    for index, kind in enumerate(order):
        path = await _new_import(db_client, kind, formats[kind])
        if kind == "csv":
            await _approve_csv(db_client, path, source)
        plan = await _plan(db_client, path)
        assert plan["state"] == "READY", plan
        current = await _ready(db_client, path)
        if kind == "pdf" and index == 0:
            assert any(issue["code"] == "COVERAGE_GAP" for issue in plan["groups"][0]["issues"])
            ledger = await _get(db_client, ENTRIES)
            assert ledger["balances"][0]["balance"] == "100.00"
            assert all(entry["booking_date"] is None for entry in ledger["entries"])
        if kind == "xml":
            assert current["linked_entries"] == (3 if index else 0)

    ledger = await _get(db_client, ENTRIES)
    two = [entry for entry in ledger["entries"] if entry["booking_date"] == NOV_ROWS[0].booking]
    assert sorted((entry["description"], entry["evidence_count"]) for entry in two) == [
        ("Birch Books", 3),
        ("Ocean Maps", 3),
    ]
    assert len({row["id"] for row in two}) == 2 and all(row["amount"] == "10.00" for row in two)
    assert ledger["balances"][0]["coverage_end"] == YEAR[1]
    assert ledger["balances"][0]["balance"] == "140.00"
    assert ledger["balances"][0]["verification_state"] == "VERIFIED"
    assert await _counts(admin_session_maker) == (3, 3, 3, 8, 6)
    review = await _get(db_client, "/api/v1/bank/review")
    assert review["counts"]["all"] == 3
    assert sorted(row["evidence_count"] for row in review["items"]) == [2, 3, 3]



async def test_simultaneous_overlapping_account_orders_and_exact_replays(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    await _source(db_client, BRAVO, 200)
    a = Statement("Overlap one A", ALPHA, JAN, 100, (JAN_ROW,))
    b = Statement("Overlap one B", BRAVO, JAN, 200, (BRAVO_ROW,))
    first = await _new_import(db_client, "xml", _camt(a, b))
    second = await _new_import(
        db_client,
        "xml",
        _camt(
            replace(b, ref="Overlap two B"),
            replace(a, ref="Overlap two A"),
        ),
    )
    v1 = (await _plan(db_client, first))["review_version"]
    v2 = (await _plan(db_client, second))["review_version"]
    left, right = await asyncio.wait_for(
        asyncio.gather(
            _confirm(db_client, first, v1),
            _confirm(db_client, second, v2),
        ),
        timeout=10,
    )
    assert left.status_code == right.status_code == 200, (left.text, right.text)
    first_receipt, second_receipt = left.json(), right.json()
    assert {
        (item["new_entries"], item["linked_entries"]) for item in (first_receipt, second_receipt)
    } == {(2, 0), (0, 2)}
    assert first_receipt["confirmation_id"] != second_receipt["confirmation_id"]
    copies = await asyncio.gather(
        _confirm(db_client, first, v1),
        _confirm(db_client, first, v1),
    )
    assert all(copy.json() == first_receipt for copy in copies)
    assert await _counts(admin_session_maker) == (2, 4, 2, 4, 4)


async def test_storage_failure_on_second_group_rolls_back_the_batch(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    bravo = await _source(db_client, BRAVO, 200)
    path = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("Failure A", ALPHA, JAN, 100, (JAN_ROW,)),
            Statement("Failure B", BRAVO, JAN, 200, (BRAVO_ROW,)),
        ),
    )
    async with admin_session_maker() as session:
        # bravo is the UUID returned by source registration in this disposable database.
        valid_id = str(UUID(bravo))
        await session.execute(
            text(f"""
            CREATE FUNCTION synthetic_observation_failure() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.source_id = '{valid_id}'::uuid THEN
                    RAISE EXCEPTION 'Synthetic second group observation failure'
                      USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        )
        await session.execute(
            text("""
            CREATE TRIGGER synthetic_observation_failure
            BEFORE INSERT ON bank_posted_observation
            FOR EACH ROW EXECUTE FUNCTION synthetic_observation_failure()
        """)
        )
        await session.commit()

    plan = await _plan(db_client, path)
    assert plan["state"] == "READY"
    with pytest.raises(IntegrityError, match="Synthetic second group observation failure"):
        await _confirm(db_client, path, plan["review_version"])
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)
    assert (await _plan(db_client, path))["confirmation"] is None
    async with admin_session_maker() as session:
        await session.execute(
            text("""
            DROP TRIGGER synthetic_observation_failure ON bank_posted_observation
        """)
        )
        await session.commit()
    assert (await _ready(db_client, path))["new_entries"] == 2


async def test_detail_identity_contradiction_and_reversal_are_distinct(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    jan = Statement("Stable transfer", ALPHA, JAN, 100, (JAN_ROW,))
    first = await _new_import(db_client, "xml", _camt(jan, only_detail=True))
    await _ready(db_client, first)

    amended = await _new_import(
        db_client,
        "xml",
        _camt(
            replace(jan, ref="Conflicting transfer", rows=(replace(JAN_ROW, amount=29),)),
            only_detail=True,
        ),
    )
    plan = await _plan(db_client, amended)
    conflict = await _confirm(db_client, amended, plan["review_version"])
    assert conflict.status_code == 409
    detail = conflict.json()["detail"]
    assert detail["code"] == "BANK_IMPORT_IDENTITY_CONFLICT"
    (overlap,) = detail["plan"]["groups"][0]["overlaps"]
    (match,) = overlap["matches"]
    (established,) = match["observations"]
    assert tuple(Decimal(row["amount"]) for row in (overlap["incoming"], established)) == (29, 20)
    assert overlap["incoming"]["location"]["kind"] == established["location"]["kind"] == "XML"
    assert not overlap["can_keep_both"] and not match["can_link"]
    assert await _counts(admin_session_maker) == (1, 1, 1, 1, 1)

    reversal = replace(
        JAN_ROW,
        booking="2026-02-01",
        value="2026-02-01",
        activity="2026-02-01",
        amount=-20,
        before=120,
        reversed=True,
    )
    reverse_file = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("Reversal", ALPHA, FEB, 120, (reversal,)),
            only_detail=True,
        ),
    )
    assert (await _ready(db_client, reverse_file))["new_entries"] == 1
    ledger = await _get(db_client, ENTRIES)
    assert [row["amount"] for row in ledger["entries"]] == ["20.00", "-20.00"]
    assert ledger["balances"][0]["balance"] == "100.00"
    async with admin_session_maker() as session:
        keys = (await session.scalars(select(BankEntryIdentity))).all()
        assert {(key.kind, key.value, key.reversal) for key in keys} == {
            ("TX_ID", JAN_ROW.ref, False),
            ("TX_ID", JAN_ROW.ref, True),
        }


async def test_one_visible_detail_in_a_reported_batch_does_not_supply_identity(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    first = replace(JAN_ROW, detail_count=2)
    second = replace(
        first,
        booking="2026-02-01",
        value="2026-02-01",
        activity="2026-02-01",
        before=120,
    )
    for ref, row, period in (("Batch A", first, JAN), ("Batch B", second, FEB)):
        path = await _new_import(
            db_client,
            "xml",
            _camt(
                Statement(ref, ALPHA, period, row.before, (row,)),
                only_detail=True,
            ),
        )
        assert (await _ready(db_client, path))["new_entries"] == 1
    assert await _counts(admin_session_maker) == (2, 2, 2, 2, 0)


async def test_owner_overlap_links_are_audited_and_replay_checks_the_command(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    identity = await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 120)
    rows = (NOV_ROWS[0], replace(NOV_ROWS[1], description=NOV_ROWS[0].description))
    csv_path = await _new_import(db_client, "csv", _csv(rows))
    reviewed_csv = await _approve_csv(db_client, csv_path, source)
    (statement,) = reviewed_csv["statements"]
    first_csv_row = next(row for row in statement["candidates"] if row["balance_after"] == "130.00")
    edit = await db_client.patch(
        f"{csv_path}/review",
        json={
            "expected_review_version": reviewed_csv["review_version"],
            "reason": "Remove a synthetic private description from the ledger.",
            "statements": [
                {
                    "id": statement["id"],
                    "candidates": [{"id": first_csv_row["id"], "description": None}],
                }
            ],
        },
    )
    assert edit.status_code == 200, edit.text
    await _ready(db_client, csv_path)
    camt_path = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("Ambiguous same day", ALPHA, YEAR, 120, rows),
        ),
    )
    review = await _plan(db_client, camt_path)
    assert review["state"] == "REVIEW_REQUIRED"
    overlapping = review["groups"][0]["overlaps"]
    assert len(overlapping) == 2
    unresolved = await _confirm(db_client, camt_path, review["review_version"])
    assert unresolved.status_code == 409
    assert unresolved.json()["detail"]["code"] == "BANK_IMPORT_OVERLAP_CONFLICT"
    choices = []
    for index, choice in enumerate(overlapping):
        (match,) = [
            match
            for match in choice["matches"]
            if Decimal(match["observations"][0]["balance_after"]) == rows[index].after
        ]
        assert match["can_link"]
        choices.append(
            {
                "action": "LINK_EXISTING",
                "candidate_id": choice["incoming"]["candidate_id"],
                "entry_id": match["entry_id"],
                "reason": f"Reviewed synthetic receipt {index + 1}.",
            }
        )
    conflict = await _confirm(
        db_client,
        camt_path,
        review["review_version"],
        [
            choices[0],
            {**choices[1], "entry_id": choices[0]["entry_id"]},
        ],
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "BANK_IMPORT_OVERLAP_CONFLICT"
    assert await _counts(admin_session_maker) == (1, 1, 2, 2, 0)

    accepted = await _confirm(db_client, camt_path, review["review_version"], choices)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["linked_entries"] == 2
    posted = await _get(db_client, ENTRIES)
    first_entry = next(row for row in posted["entries"] if row["id"] == choices[0]["entry_id"])
    assert first_entry["description"] is None and first_entry["evidence_count"] == 2
    replay = await _confirm(db_client, camt_path, review["review_version"], choices[::-1])
    assert replay.json() == accepted.json()
    changed = await _confirm(
        db_client,
        camt_path,
        review["review_version"],
        [
            choices[0],
            {**choices[1], "reason": "Different command."},
        ],
    )
    assert changed.status_code == 409
    assert changed.json()["detail"]["code"] == "BANK_IMPORT_ALREADY_CONFIRMED"
    async with admin_session_maker() as session:
        audits = (
            await session.scalars(
                select(BankPostedObservation).where(
                    BankPostedObservation.action == "LINK_EXISTING",
                )
            )
        ).all()
        assert {audit.reason for audit in audits} == {choice["reason"] for choice in choices}
        confirmation = (
            await session.scalars(
                select(BankImportConfirmation).where(
                    BankImportConfirmation.id == UUID(accepted.json()["confirmation_id"]),
                )
            )
        ).one()
        assert confirmation.actor_id == identity[1]


@pytest.mark.parametrize("kind", ("csv", "pdf"))
@pytest.mark.parametrize("other_first", (True, False))
async def test_original_descriptions_assign_aliases_in_either_posting_order(
    db_client: AsyncClient, statement_storage, admin_session_maker, kind: str, other_first: bool,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 100)
    camt = await _new_import(
        db_client, "xml", _camt(Statement("Annual", ALPHA, YEAR, 100, (JAN_ROW, *NOV_ROWS)))
    )
    if kind == "csv":
        other = await _new_import(db_client, "csv", _csv((JAN_ROW, *NOV_ROWS)))
        reviewed = await _approve_csv(db_client, other, source)
    else:
        other = await _new_import(
            db_client, "pdf", _pdf(Statement("Quarter", ALPHA, Q4, 120, NOV_ROWS))
        )
        reviewed = await _get(db_client, f"{other}/preview")
    (group,) = reviewed["statements"]
    original_rows = {row["description"]: row["id"] for row in group["candidates"]}
    first, second = NOV_ROWS
    edited = await db_client.patch(
        f"{other}/review",
        json={
            "expected_review_version": reviewed["review_version"],
            "reason": "Swap synthetic display descriptions for the matching regression.",
            "statements": [{
                "id": group["id"],
                "candidates": [
                    {"id": original_rows[first.description], "description": second.description},
                    {"id": original_rows[second.description], "description": first.description},
                ],
            }],
        },
    )
    assert edited.status_code == 200, edited.text
    for path in (other, camt) if other_first else (camt, other):
        await _ready(db_client, path)

    async with admin_session_maker() as session:
        aliases = dict((await session.execute(
            select(BankEntryIdentity.value, BankEntryIdentity.entry_id)
            .where(BankEntryIdentity.kind == "TX_ID")
        )).all())
        assignments = dict((await session.execute(
            select(BankPostedObservation.candidate_id, BankPostedObservation.entry_id)
            .where(BankPostedObservation.import_id == UUID(other.rsplit("/", 1)[1]))
        )).all())
    ledger = await _get(db_client, ENTRIES)
    descriptions = {row["id"]: row["description"] for row in ledger["entries"]}
    assert len(ledger["entries"]) == 3
    for original, swapped in ((first, second), (second, first)):
        entry_id = assignments[UUID(original_rows[original.description])]
        assert aliases[original.ref] == entry_id
        assert descriptions[str(entry_id)] == (swapped if other_first else original).description


async def test_missing_original_text_cannot_be_replaced_by_reviewed_text_for_matching(
    db_client: AsyncClient, statement_storage, admin_session_maker,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 120)
    csv = await _new_import(
        db_client, "csv", _csv(tuple(replace(row, description="") for row in NOV_ROWS))
    )
    reviewed = await _approve_csv(db_client, csv, source)
    (group,) = reviewed["statements"]
    descriptions = {_money(row.after): row.description for row in NOV_ROWS}
    edited = await db_client.patch(
        f"{csv}/review",
        json={
            "expected_review_version": reviewed["review_version"],
            "reason": "Supply synthetic descriptions for display.",
            "statements": [{
                "id": group["id"],
                "candidates": [
                    {"id": row["id"], "description": descriptions[row["balance_after"]]}
                    for row in group["candidates"]
                ],
            }],
        },
    )
    assert edited.status_code == 200, edited.text
    await _ready(db_client, csv)
    camt = await _new_import(
        db_client, "xml", _camt(Statement("Independent", ALPHA, YEAR, 120, NOV_ROWS))
    )
    preview = await _get(db_client, f"{camt}/preview")
    (camt_group,) = preview["statements"]
    changed = await db_client.patch(
        f"{camt}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Add illustrative review-side checkpoints absent from the XML.",
            "statements": [{
                "id": camt_group["id"],
                "candidates": [
                    {
                        "id": reviewed_row["id"],
                        "balance_before": _money(other.before),
                        "balance_after": _money(other.after),
                    }
                    for reviewed_row, other in zip(
                        camt_group["candidates"], reversed(NOV_ROWS), strict=True
                    )
                ],
            }],
        },
    )
    assert changed.status_code == 200, changed.text
    plan = await _plan(db_client, camt)
    assert plan["state"] == "REVIEW_REQUIRED"
    for overlap in plan["groups"][0]["overlaps"]:
        assert all(match["can_link"] for match in overlap["matches"])
        assert {match["observations"][0]["description"] for match in overlap["matches"]} == {
            row.description for row in NOV_ROWS
        }
    assert (await _confirm(db_client, camt, plan["review_version"])).status_code == 409
    assert await _counts(admin_session_maker) == (1, 1, 2, 2, 0)


async def test_original_reference_can_corroborate_without_a_description(
    db_client: AsyncClient, statement_storage, admin_session_maker,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 120)
    rows = tuple(replace(row, description="") for row in NOV_ROWS)
    header, *original_lines = _csv(rows).splitlines()
    csv_data = [header + b",Reference"]
    csv_data.extend(
        line + b"," + row.ref.encode() for line, row in zip(
            original_lines, reversed(rows), strict=True
        )
    )
    csv = await _new_import(db_client, "csv", b"\n".join(csv_data) + b"\n")
    approved = await _approve_csv(db_client, csv, source, has_reference=True)
    (group,) = approved["statements"]
    originals = {row["reference"]: row["id"] for row in group["candidates"]}
    edited = await db_client.patch(
        f"{csv}/review",
        json={
            "expected_review_version": approved["review_version"],
            "reason": "Change both display references.",
            "statements": [{
                "id": group["id"],
                "candidates": [
                    {"id": row["id"], "reference": "Reviewed reference"}
                    for row in group["candidates"]
                ],
            }],
        },
    )
    assert edited.status_code == 200, edited.text
    await _ready(db_client, csv)
    camt = await _new_import(
        db_client, "xml", _camt(Statement("References", ALPHA, YEAR, 120, rows), only_detail=True)
    )
    assert (await _ready(db_client, camt))["linked_entries"] == 2
    async with admin_session_maker() as session:
        aliases = dict((await session.execute(
            select(BankEntryIdentity.value, BankEntryIdentity.entry_id)
            .where(BankEntryIdentity.kind == "TX_ID")
        )).all())
    assert aliases == {value: UUID(row_id) for value, row_id in originals.items()}


async def test_keep_both_can_preserve_independent_bookings_outside_the_overlap(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    earlier = replace(JAN_ROW, booking="2026-01-13", activity="2026-01-12")
    one = await _new_import(
        db_client,
        "pdf",
        _pdf(
            Statement("Earlier booking", ALPHA, JAN, 100, (earlier,)),
        ),
    )
    await _ready(db_client, one)
    later_row = replace(earlier, ref="bay-7", booking="2026-02-03", before=120)
    two = await _new_import(
        db_client,
        "pdf",
        _pdf(
            Statement("Later booking", ALPHA, ("2026-01-15", "2026-02-28"), 120, (later_row,)),
        ),
    )
    plan = await _plan(db_client, two)
    (overlap,) = plan["groups"][0]["overlaps"]
    assert plan["state"] == "REVIEW_REQUIRED" and overlap["can_keep_both"]
    assert all(not match["can_link"] for match in overlap["matches"])
    choices = [
        {
            "action": "KEEP_BOTH",
            "candidate_id": overlap["incoming"]["candidate_id"],
            "reason": "Two distinct booked movements outside the overlap.",
        }
    ]
    confirmed = await _confirm(db_client, two, plan["review_version"], choices)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["new_entries"] == 1
    ledger = await _get(db_client, ENTRIES)
    assert len(ledger["entries"]) == 2 and ledger["balances"][0]["balance"] == "140.00"
    async with admin_session_maker() as session:
        action = (
            await session.scalars(
                select(BankPostedObservation).where(
                    BankPostedObservation.action == "KEEP_BOTH",
                )
            )
        ).one()
        assert action.reason == choices[0]["reason"]


async def test_financial_summary_does_not_fill_gap_but_explicit_empty_camt_does(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    summary = _pdf_page(
        f"<p>IBAN: {ALPHA}</p><p>Reporting year: 2026</p>"
        "<p>Opening balance: EUR 100.00</p><p>Closing balance: EUR 100.00</p>",
        heading="Annual balance summary",
    )
    summary_path = await _new_import(db_client, "pdf", summary)
    plan = await _plan(db_client, summary_path)
    assert plan["state"] == "BLOCKED"
    assert any(
        issue["code"] == "SUMMARY_ONLY" for group in plan["groups"] for issue in group["issues"]
    )
    assert (await _confirm(db_client, summary_path, plan["review_version"])).status_code == 409
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)

    feb_row = replace(JAN_ROW, booking="2026-02-02", value="2026-02-02", activity="2026-02-02")
    feb = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("February", ALPHA, FEB, 100, (feb_row,)),
        ),
    )
    later_plan = await _plan(db_client, feb)
    assert later_plan["state"] == "READY"
    assert later_plan["groups"][0]["issues"][0]["code"] == "COVERAGE_GAP"
    posted_february = await _confirm(db_client, feb, later_plan["review_version"])
    assert posted_february.status_code == 200, posted_february.text
    april_period = ("2026-04-01", "2026-04-30")
    april = await _new_import(
        db_client, "xml", _camt(Statement("April empty", ALPHA, april_period, 120))
    )
    await _ready(db_client, april)
    [balance] = (await _get(db_client, ENTRIES))["balances"]
    assert balance["coverage_end"] is None
    assert balance["verification_state"] == "OPENING_CONFIRMED"
    assert balance["coverage_gaps"] == [
        {"start": JAN[0], "end": JAN[1]},
        {"start": "2026-03-01", "end": "2026-03-31"},
    ]
    for label, period, expected_end, expected_gaps in (
        (
            "First January period", (JAN[0], "2026-01-10"), "2026-01-10",
            [{"start": "2026-01-11", "end": JAN[1]},
             {"start": "2026-03-01", "end": "2026-03-31"}],
        ),
        (
            "Second January period", ("2026-01-11", JAN[1]), FEB[1],
            [{"start": "2026-03-01", "end": "2026-03-31"}],
        ),
        ("March empty", ("2026-03-01", "2026-03-31"), april_period[1], []),
    ):
        proof = await _new_import(
            db_client, "xml", _camt(Statement(label, ALPHA, period, 120 if label == "March empty"
                                               else 100))
        )
        result = await _ready(db_client, proof)
        assert result["new_entries"] == result["linked_entries"] == 0
        [balance] = (await _get(db_client, ENTRIES))["balances"]
        assert balance["coverage_end"] == expected_end
        assert balance["coverage_gaps"] == expected_gaps
        assert balance["verification_state"] == "VERIFIED"
    ledger = await _get(db_client, ENTRIES)
    assert ledger["balances"][0]["balance"] == "120.00"
    assert len(ledger["entries"]) == 1
    replay = await _confirm(db_client, feb, later_plan["review_version"])
    assert replay.status_code == 200
    assert replay.content == posted_february.content


@pytest.mark.parametrize("version", ("02", "08"))
@pytest.mark.parametrize("mode", ("valid", "wrong_direction", "missing_direction", "scoped_date"))
async def test_camt_signed_net_totals_use_original_entries_and_block_the_entire_file(
    db_client: AsyncClient, statement_storage, admin_session_maker, version: str, mode: str,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    await _source(db_client, BRAVO, 200)
    debit = replace(
        JAN_ROW, ref="debit", amount=-25, booking="2026-01-03", value="2026-01-03",
    )
    good = Statement("Good group", BRAVO, JAN, 200, (BRAVO_ROW,))
    checked = Statement("Net check", ALPHA, JAN, 100, (JAN_ROW, debit))
    direction = {
        "valid": b"<CdtDbtInd>DBIT</CdtDbtInd>",
        "wrong_direction": b"<CdtDbtInd>CRDT</CdtDbtInd>",
        "missing_direction": b"",
        "scoped_date": b"<CdtDbtInd>DBIT</CdtDbtInd>",
    }[mode]
    if version == "02":
        net = b"<TtlNetNtryAmt>5.00</TtlNetNtryAmt>" + direction
    else:
        net = b"<TtlNetNtry><Amt>5.00</Amt>" + direction + b"</TtlNetNtry>"
    entries_code = b"<BkTxCd><Prtry><Cd>SYNTHETIC</Cd></Prtry></BkTxCd>"
    date_scope = b"<Dt><Dt>2026-01-02</Dt></Dt>" if mode == "scoped_date" else b""
    scoped_total = (
        b"<TtlNtriesPerBkTxCd><NbOfNtries>2</NbOfNtries><Sum>45.00</Sum>"
        + net + entries_code + date_scope + b"</TtlNtriesPerBkTxCd>"
    )
    data = _camt(good, checked, version=version).replace(
        b"<Sum>45.00</Sum></TtlNtries>",
        b"<Sum>45.00</Sum>" + net + b"</TtlNtries>"
        b"<TtlCdtNtries><NbOfNtries>1</NbOfNtries><Sum>20.00</Sum></TtlCdtNtries>"
        b"<TtlDbtNtries><NbOfNtries>1</NbOfNtries><Sum>25.00</Sum></TtlDbtNtries>" + scoped_total,
    ).replace(b"<NtryDtls>", entries_code + b"<NtryDtls>")
    path = await _new_import(db_client, "xml", data)
    plan = await _plan(db_client, path)
    assert plan["groups"][0]["state"] == "VERIFIED"
    submitted = await _confirm(db_client, path, plan["review_version"])
    if mode == "valid":
        assert plan["state"] == "READY", plan
        assert submitted.status_code == 200, submitted.text
        assert await _counts(admin_session_maker) == (1, 2, 3, 3, 6)
    else:
        assert plan["state"] == "BLOCKED", plan
        [first, second] = plan["groups"]
        assert first["state"] == "VERIFIED"
        assert any(issue["code"] == "BALANCE_MISMATCH" for issue in second["issues"])
        assert submitted.status_code == 409, submitted.text
        assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize(
    ("start", "end", "full_day"),
    [
        (b"T00:00:00+01:00", b"T12:00:00+01:00", False),
        (b"T10:00:00+01:00", b"T23:59:59+01:00", False),
        (b"T00:00:00.000000001+01:00", b"T23:59:59+01:00", False),
        (b"T00:00:00+01:00", b"T23:59:59.999+01:00", True),
        (b"", b"", True),
    ],
)
async def test_explicit_camt_day_boundaries_gate_ledger_coverage(
    db_client: AsyncClient, statement_storage, admin_session_maker,
    start: bytes, end: bytes, full_day: bool,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    same_day = (JAN[0], JAN[0])
    row = replace(JAN_ROW, booking=JAN[0])
    content = _camt(Statement("Day", ALPHA, same_day, 100, (row,))).replace(
        b"T00:00:00+01:00</FrDtTm>", start + b"</FrDtTm>"
    ).replace(
        b"T23:59:59+01:00</ToDtTm>", end + b"</ToDtTm>"
    ).replace(
        b"<BookgDt><Dt>2026-01-01</Dt></BookgDt>",
        b"<BookgDt><DtTm>2026-01-01T11:00:00+01:00</DtTm></BookgDt>",
    )
    path = await _new_import(db_client, "xml", content)
    plan = await _plan(db_client, path)
    posted = await _confirm(db_client, path, plan["review_version"])
    [balance] = (await _get(db_client, ENTRIES))["balances"]
    if full_day:
        assert posted.status_code == 200, posted.text
        assert balance["coverage_end"] == JAN[0]
        assert balance["balance"] == "120.00"
        assert balance["verification_state"] == "VERIFIED"
    else:
        assert plan["state"] == "BLOCKED", plan
        assert any(issue["code"] == "UNRESOLVED_DATE" for issue in plan["groups"][0]["issues"])
        assert posted.status_code == 409, posted.text
        assert balance["coverage_end"] is None
        assert balance["balance"] == "100.00"
        assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)


@pytest.mark.parametrize("version", ("02", "08"))
@pytest.mark.parametrize(
    ("opening", "closing", "full_day"),
    [
        pytest.param("2026-01-01T00:00:00+01:00", "2026-01-01T12:00:00+01:00", False,
                     id="partial-closing"),
        pytest.param("2026-01-01T10:00:00+01:00", "2026-01-01T23:59:59+01:00", False,
                     id="partial-opening"),
        pytest.param("2025-12-31T12:00:00+01:00", "2026-01-01T23:59:59+01:00", False,
                     id="partial-prior-balance"),
        pytest.param("2026-01-01T00:00:00+01:00", "2026-01-01T23:59:59+01:00", True,
                     id="whole-day"),
        pytest.param("2025-12-31T23:59:59+01:00", "2026-01-01T23:59:59+01:00", True,
                     id="prior-close"),
        pytest.param("2025-12-31", "2026-01-01", True, id="date-only"),
    ],
)
async def test_original_camt_booked_balances_gate_reviewed_day_coverage(
    db_client: AsyncClient, statement_storage, admin_session_maker,
    version: str, opening: str, closing: str, full_day: bool,
) -> None:
    await _authenticate(db_client)
    await _source(db_client, ALPHA, 100)
    same_day = (JAN[0], JAN[0])
    row = replace(JAN_ROW, booking=JAN[0])
    content = _camt(Statement("Day", ALPHA, same_day, 100, (row,)), version=version).replace(
        b"<FrToDt><FrDtTm>2026-01-01T00:00:00+01:00</FrDtTm>"
        b"<ToDtTm>2026-01-01T23:59:59+01:00</ToDtTm></FrToDt>",
        b"",
    ).replace(
        b"<BookgDt><Dt>2026-01-01</Dt></BookgDt>",
        b"<BookgDt><DtTm>2026-01-01T11:00:00+01:00</DtTm></BookgDt>",
    )
    before, between, after = content.split(b"<Dt><Dt>2026-01-01</Dt></Dt>")
    boundaries = []
    for reading in (opening, closing):
        tag = "DtTm" if "T" in reading else "Dt"
        boundaries.append(f"<Dt><{tag}>{reading}</{tag}></Dt>".encode())
    content = (before + boundaries[0] + between + boundaries[1] + after).replace(
        b"<Ntry>",
        b"<Bal><Tp><CdOrPrtry><Cd>ITBD</Cd></CdOrPrtry></Tp>"
        b'<Amt Ccy="EUR">120.00</Amt><CdtDbtInd>CRDT</CdtDbtInd>'
        b"<Dt><DtTm>2026-01-01T11:30:00+01:00</DtTm></Dt></Bal><Ntry>",
    )
    path = await _new_import(db_client, "xml", content)
    preview = await _get(db_client, f"{path}/preview")
    [group] = preview["statements"]
    assert group["coverage_start"] is group["coverage_end"] is None
    reviewed = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": preview["review_version"],
            "reason": "Supply the statement days for the synthetic import.",
            "statements": [{
                "id": group["id"],
                "coverage_start": same_day[0],
                "coverage_end": same_day[1],
            }],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["statements"][0]["camt"]["balance_check"] == "MATCHED"

    plan = await _plan(db_client, path)
    posted = await _confirm(db_client, path, plan["review_version"])
    [balance] = (await _get(db_client, ENTRIES))["balances"]
    if full_day:
        assert plan["state"] == "READY", plan
        assert posted.status_code == 200, posted.text
        assert balance["coverage_end"] == JAN[0]
        assert balance["balance"] == "120.00"
        assert balance["verification_state"] == "VERIFIED"
        assert await _counts(admin_session_maker) == (1, 1, 1, 1, 2)
    else:
        assert plan["state"] == "BLOCKED", plan
        assert [issue["code"] for issue in plan["groups"][0]["issues"]] == ["UNRESOLVED_DATE"]
        assert posted.status_code == 409, posted.text
        assert posted.json()["detail"]["code"] == "BANK_IMPORT_POSTING_BLOCKED"
        assert balance["coverage_end"] is None
        assert balance["balance"] == "100.00"
        assert (await db_client.get(f"{path}/original")).content == content
        assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)


async def test_ledger_view_stays_consistent_during_opening_correction_and_posting(
    db_client: AsyncClient, statement_storage, monkeypatch,
) -> None:
    await _authenticate(db_client)
    source_id = await _source(db_client, ALPHA, 90)
    path = await _new_import(
        db_client, "xml", _camt(Statement("January proof", ALPHA, JAN, 100, (JAN_ROW,)))
    )
    reader_ready = asyncio.Event()
    allow_read = asyncio.Event()
    read_accounts = bank.read_accounts

    async def pause_read(session, source_ids):
        if asyncio.current_task() == reader:
            reader_ready.set()
            await allow_read.wait()
        return await read_accounts(session, source_ids)

    monkeypatch.setattr(bank, "read_accounts", pause_read)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        reader = tasks.create_task(_get(db_client, ENTRIES))
        try:
            await reader_ready.wait()
            corrected = await _opening(db_client, source_id, 100, 1)
            assert corrected.status_code == 200, corrected.text
            await _ready(db_client, path)
        finally:
            allow_read.set()

    ledger = reader.result()
    [balance] = ledger["balances"]
    [source] = ledger["sources"]
    assert source["opening"]["balance"] == balance["balance"] == "90.00"
    assert ledger["entries"] == []
    current = await _get(db_client, ENTRIES)
    assert current["sources"][0]["opening"]["balance"] == "100.00"
    assert current["balances"][0]["balance"] == "120.00"
    assert current["entries"][0]["amount"] == "20.00"


async def test_camt_reported_totals_and_csv_original_amounts_are_posting_proofs(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
) -> None:
    await _authenticate(db_client)
    source = await _source(db_client, ALPHA, 100)
    camt_path = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("Wrong gross total", ALPHA, JAN, 100, (JAN_ROW,), reported_gross=21),
        ),
    )
    xml_plan = await _plan(db_client, camt_path)
    assert xml_plan["state"] == "BLOCKED"
    assert any(issue["code"] == "BALANCE_MISMATCH" for issue in xml_plan["groups"][0]["issues"])

    csv_path = await _new_import(db_client, "csv", _csv((JAN_ROW,)))
    approved = await _approve_csv(db_client, csv_path, source)
    (group,) = approved["statements"]
    (row,) = group["candidates"]
    edited = await db_client.patch(
        f"{csv_path}/review",
        json={
            "reason": "Synthetic contradictory review edits.",
            "expected_review_version": approved["review_version"],
            "statements": [
                {
                    "id": group["id"],
                    "closing_balance": "125.00",
                    "candidates": [{"id": row["id"], "amount": "25.00", "balance_after": "125.00"}],
                }
            ],
        },
    )
    assert edited.status_code == 200, edited.text
    csv_plan = await _plan(db_client, csv_path)
    assert csv_plan["state"] == "BLOCKED"
    assert any(issue["code"] == "BALANCE_MISMATCH" for issue in csv_plan["groups"][0]["issues"])
    assert (await _confirm(db_client, csv_path, csv_plan["review_version"])).status_code == 409
    assert await _counts(admin_session_maker) == (0, 0, 0, 0, 0)


async def test_company_rls_and_composite_posting_relationships(
    db_client: AsyncClient,
    statement_storage,
    admin_session_maker,
    runtime_session_maker,
) -> None:
    first_company, _ = await _authenticate(db_client)
    first_source = await _source(db_client, ALPHA, 100)
    path = await _new_import(
        db_client,
        "xml",
        _camt(
            Statement("Own statement", ALPHA, JAN, 100, (JAN_ROW,)),
        ),
    )
    accepted = await _ready(db_client, path)

    async with admin_session_maker() as session:
        other = Company(name="Posting test tenant", base_currency="EUR")
        session.add(other)
        await session.flush()
        owner = User(
            email="other-posting-owner@example.test",
            hashed_password="synthetic",
            company_id=other.id,
            role="owner",
            mfa_enabled=True,
            totp_secret=pyotp.random_base32(),
        )
        session.add(owner)
        await session.commit()
        token = await cookie_backend.get_strategy().write_token(owner)
        other_id = other.id
        with pytest.raises(DBAPIError, match="bank_posted_observation is append-only"):
            await session.execute(text("UPDATE bank_posted_observation SET action = action"))
        await session.rollback()

    entry, = (await _get(db_client, ENTRIES))["entries"]
    own_review_path = f"{ENTRIES}/{entry['id']}/review"
    own_review = await db_client.put(own_review_path, json={
        "action": "defer", "expected_version": 0, "reason": "Synthetic private audit note",
    })
    assert own_review.status_code == 200, own_review.text
    db_client.cookies.clear()
    db_client.cookies.set("jai_session", token)
    assert (await db_client.get(f"{path}/confirmation-plan")).status_code == 404
    assert (await _confirm(db_client, path, accepted["review_version"])).status_code == 404
    assert (await db_client.get(ENTRIES, params={"source_id": first_source})).status_code == 404
    assert (await _get(db_client, ENTRIES))["entries"] == []
    review_path = "/api/v1/bank/review"
    assert (await db_client.get(f"{review_path}/{entry['id']}")).status_code == 404
    assert (await db_client.put(own_review_path, json={
        "action": "resume", "expected_version": 1, "reason": "Cross-tenant attempt",
    })).status_code == 404
    assert (await _get(db_client, f"{review_path}?view=deferred"))["counts"]["deferred"] == 0
    assert (await db_client.get(f"{path}/original")).status_code == 404
    assert (await db_client.get(review_path, params={"source_id": first_source})).json() == {
        "detail": "BANK_SOURCE_NOT_FOUND",
    }
    assert (await _get(db_client, review_path))["items"] == []
    searched = await db_client.post(f"{review_path}/search", json={"text": JAN_ROW.description})
    assert searched.status_code == 200 and searched.json()["total"] == 0
    second_source = await _source(db_client, ALPHA, 100)

    async with runtime_session_maker() as session:
        await set_rls_company(session, other_id)
        for model in MODELS:
            assert (await session.scalars(select(model))).all() == []
        with pytest.raises(IntegrityError, match="fk_bank_posted_entry_source"):
            session.add(
                BankPostedEntry(
                    company_id=other_id,
                    source_id=UUID(first_source),
                    id=uuid4(),
                    amount=Decimal("1.00"),
                )
            )
            await session.flush()
        await session.rollback()
        await set_rls_company(session, first_company)
        with pytest.raises(IntegrityError, match="fk_bank_posted_entry_source"):
            session.add(
                BankPostedEntry(
                    company_id=first_company,
                    source_id=UUID(second_source),
                    id=uuid4(),
                    amount=Decimal("1.00"),
                )
            )
            await session.flush()
        await session.rollback()
