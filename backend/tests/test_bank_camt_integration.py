"""CAMT upload and review through owner APIs, isolated storage and PostgreSQL."""

from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID

import pyotp
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from test_bank_camt import (
    CAMT_02,
    CAMT_08,
    CODE_COUNT_CASES,
    COVERAGE_ORDER_CASES,
    FIRST_DETAIL_PATH,
    FIRST_IBAN,
    FIRST_STMT_PATH,
    ITBD_CASES,
    MATCHING_CODE,
    MATCHING_PENDING,
    MULTICURRENCY_02,
    MULTICURRENCY_CAMT,
    PAGED_CAMT,
    SECOND_IBAN,
    SECOND_STMT_PATH,
    camt_batch_count,
    camt_detail_references,
    camt_external_details,
    camt_remittance_documents,
    orchard_code_count,
    orchard_coverage_booking,
    orchard_daily_balance,
    orchard_interim_balance,
    orchard_reserve_period,
)
from test_bank_import_integration import IMPORTS
from test_bank_integration import ENTRIES, OPENING, _authenticate, _confirm_path, _register_source

from jai.api import bank as bank_api
from jai.auth.backends import cookie_backend
from jai.models.bank_import import BankImportRevision, BankImportStatementRevision
from jai.models.company import Company
from jai.models.user import User
from jai.schemas.bank_import import BankImportSummaryRead
from jai.services import bank_camt, bank_import
from jai.services.storage import LocalStorage

pytestmark = pytest.mark.integration


@pytest.fixture
def camt_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(bank_api, "get_storage", lambda: LocalStorage(str(tmp_path)))
    return tmp_path


async def _upload(client: AsyncClient, content: bytes, source_id: str | None = None) -> Response:
    data = {"source_id": source_id} if source_id is not None else {}
    return await client.post(
        IMPORTS, files={"file": ("synthetic-1900-01-01.xml", content, "text/xml")}, data=data
    )


async def _sources(client: AsyncClient) -> tuple[str, str]:
    first = await _register_source(client, {"label": "Harbor account", "iban": FIRST_IBAN})
    second = await _register_source(client, {"label": "Orchard reserve", "iban": SECOND_IBAN})
    return first["id"], second["id"]


def _stored_files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


def _reported_balance(
    fixture: bytes,
    *,
    amount: str,
    date: str,
    code: str = "PRCD",
    currency: str = "EUR",
    direction: str = "DBIT",
    date_tag: str = "Dt",
) -> bytes:
    prefix = "c:" if fixture == CAMT_02 else ""
    return (
        f"<{prefix}Bal><{prefix}Tp><{prefix}CdOrPrtry><{prefix}Cd>{code}</{prefix}Cd>"
        f'</{prefix}CdOrPrtry></{prefix}Tp><{prefix}Amt Ccy="{currency}">'
        f"{amount}</{prefix}Amt><{prefix}CdtDbtInd>{direction}</{prefix}CdtDbtInd><{prefix}Dt>"
        f"<{prefix}{date_tag}>{date}</{prefix}{date_tag}></{prefix}Dt></{prefix}Bal>"
    ).encode()


@pytest.mark.parametrize(
    ("fixture", "opening", "prior_date", "movement", "closing_after_edit"),
    [
        (CAMT_02, "25.15", "2026-01-30", "-5.30", "-82.30"),
        (CAMT_08, "9.30", "2026-02-27", "100.00", "23.00"),
    ],
    ids=[".02", ".08"],
)
@pytest.mark.parametrize("matches", [True, False], ids=["matches", "conflicts"])
async def test_previous_booked_close_matches_the_original_opening_over_a_weekend_gap(
    db_client: AsyncClient,
    camt_storage: Path,
    fixture: bytes,
    opening: str,
    prior_date: str,
    movement: str,
    closing_after_edit: str,
    matches: bool,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    amount = opening if matches else "77.00"
    first_tag = b"<c:Bal>" if fixture == CAMT_02 else b"<Bal>"
    balance = _reported_balance(fixture, amount=amount, date=prior_date)
    content = fixture.replace(first_tag, balance + first_tag, 1)
    uploaded = await _upload(db_client, content)
    assert uploaded.status_code == 200, uploaded.text
    item = uploaded.json()["item"]
    status = "READY" if matches else "NEEDS_REVIEW"
    assert item["status"] == status
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == status
    group, *other_groups = preview["statements"]
    opening_evidence = group["camt"]["opening_boundary"]
    balances = group["camt"]["balance_observations"]
    prior = balances[0]
    balance_path = f"{FIRST_STMT_PATH}/Bal[1]"
    assert (prior["code"], prior["amount"], prior["raw_amount"]) == ("PRCD", f"-{amount}", amount)
    assert (prior["raw_date"], prior["source_location"]["xml_path"]) == (prior_date, balance_path)
    assert opening_evidence["amount"] == f"-{opening}"
    assert group["camt"]["booked_movement"] == movement
    assert all(other["camt"]["balance_check"] == "MATCHED" for other in other_groups)
    assert (await db_client.get(f"{path}/original")).content == content
    if matches:
        assert group["completeness"] == "COMPLETE" and group["camt"]["balance_check"] == "MATCHED"
        assert all(issue["severity"] == "INFO" for issue in group["diagnostics"])
        return

    for changes in (
        {"opening_balance": f"-{opening}"},
        {"opening_balance": "-77.00", "closing_balance": closing_after_edit},
    ):
        assert group["completeness"] == "INCOMPLETE"
        assert group["camt"]["balance_check"] == "UNVERIFIED"
        [issue] = [
            item
            for item in group["diagnostics"]
            if item["code"] == "BANK_CAMT_PREVIOUS_CLOSE_MISMATCH"
        ]
        assert issue["severity"] == "BLOCKING"
        assert issue["location"]["xml_path"] == f"{balance_path}/Amt"
        amended = await db_client.patch(
            f"{path}/review",
            json={
                "expected_review_version": preview["review_version"],
                "reason": "Review a synthetic opening balance",
                "statements": [{"id": group["id"], **changes}],
            },
        )
        assert amended.status_code == 200, amended.text
        preview = amended.json()
        assert preview["status"] == "NEEDS_REVIEW"
        group = preview["statements"][0]
        assert group["camt"]["opening_boundary"] == opening_evidence
        assert group["camt"]["balance_observations"] == balances
        assert group["camt"]["booked_movement"] == movement
        assert group["diagnostics"].count(issue) == 1
    assert (await db_client.get(f"{path}/preview")).json() == preview
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize(
    ("fields", "code", "location"),
    [
        ({"currency": "USD"}, "MISMATCH", "Amt/@Ccy"),
        ({"currency": ""}, "UNVERIFIED", "Amt/@Ccy"),
        ({"amount": "9,30"}, "UNVERIFIED", "Amt"),
        ({"direction": "DEBIT"}, "UNVERIFIED", "CdtDbtInd"),
        ({"date": "2026-02-30"}, "UNVERIFIED", "Dt/Dt"),
        ({"date": "2026-03-02"}, "MISMATCH", "Dt/Dt"),
        ({"date": "2026-02-27", "date_tag": "DtTm"}, "UNVERIFIED", "Dt/DtTm"),
    ],
)
async def test_previous_close_reports_the_conflicting_or_malformed_xml_field(
    db_client: AsyncClient,
    camt_storage: Path,
    fields: dict[str, str],
    code: str,
    location: str,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    balance = _reported_balance(CAMT_08, **({"amount": "9.30", "date": "2026-02-27"} | fields))
    content = CAMT_08.replace(b"<Bal>", balance + b"<Bal>", 1)
    response = await _upload(db_client, content)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["status"] == "NEEDS_REVIEW"
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    group, other = response.json()["statements"]
    assert group["camt"]["balance_check"] == "UNVERIFIED"
    assert other["camt"]["balance_check"] == "MATCHED"
    diagnostic_code = f"BANK_CAMT_PREVIOUS_CLOSE_{code}"
    [issue] = [issue for issue in group["diagnostics"] if issue["code"] == diagnostic_code]
    assert issue["location"]["xml_path"] == f"{FIRST_STMT_PATH}/Bal[1]/{location}"
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("case", ["duplicate", "two-closes", "two-openings", "daily-opening"])
async def test_previous_close_requires_unique_original_statement_scope(
    db_client: AsyncClient, camt_storage: Path, case: str
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    prior = _reported_balance(CAMT_08, amount="9.30", date="2026-02-27")
    extra = {
        "duplicate": prior,
        "two-closes": _reported_balance(CAMT_08, amount="9.30", date="2026-02-26"),
        "two-openings": _reported_balance(CAMT_08, amount="9.30", date="2026-02-28", code="OPBD"),
        "daily-opening": _reported_balance(
            CAMT_08, amount="90.70", date="2026-03-19", code="OPBD", direction="CRDT"
        ),
    }[case]
    content = CAMT_08.replace(b"<Bal>", prior + b"<Bal>", 1)
    content = content.replace(b"<Ntry>", extra + b"<Ntry>", 1)
    response = await _upload(db_client, content)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    resolved = case in {"duplicate", "daily-opening"}
    assert item["status"] == ("READY" if resolved else "NEEDS_REVIEW")
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    group = response.json()["statements"][0]
    assert len(group["camt"]["balance_observations"]) == 4
    assert group["camt"]["balance_check"] == ("MATCHED" if resolved else "UNVERIFIED")
    if not resolved:
        [issue] = [
            issue
            for issue in group["diagnostics"]
            if issue["code"] == "BANK_CAMT_PREVIOUS_CLOSE_UNVERIFIED"
        ]
        assert issue["location"]["xml_path"] == f"{FIRST_STMT_PATH}/Bal[4]"


async def test_previous_close_cannot_use_another_accounts_opening_or_an_available_balance(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    prior = _reported_balance(CAMT_08, amount="9.30", date="2026-02-27")
    available = _reported_balance(CAMT_08, amount="9.30", date="2026-03-12", code="OPAV")
    second_statement = b"<Id>ORCHARD-RESERVE</Id>"
    first, rest = CAMT_08.split(second_statement)
    rest = rest.replace(b"<Cd>OPBD</Cd>", b"<Cd>INFO</Cd>", 1)
    content = first + second_statement + rest.replace(b"<Bal>", prior + available + b"<Bal>", 1)
    response = await _upload(db_client, content)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["status"] == "NEEDS_REVIEW"
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    group, reserve = response.json()["statements"]
    assert group["camt"]["balance_check"] == "MATCHED"
    assert reserve["camt"]["balance_check"] == "UNVERIFIED"
    assert [balance["code"] for balance in reserve["camt"]["balance_observations"]] == [
        "PRCD",
        "OPAV",
        "INFO",
        "CLBD",
    ]
    [issue] = [
        issue
        for issue in reserve["diagnostics"]
        if issue["code"] == "BANK_CAMT_PREVIOUS_CLOSE_UNVERIFIED"
    ]
    assert issue["location"]["xml_path"] == f"{SECOND_STMT_PATH}/Bal[1]"


async def test_camt_upload_publishes_every_group_at_once_and_preserves_only_one_booked_entry(
    db_client: AsyncClient, camt_storage: Path, admin_session_maker
) -> None:
    await _authenticate(db_client)
    first, second = await _sources(db_client)
    opening = await db_client.post(_confirm_path(first), json={**OPENING, "balance": "4.90"})
    assert opening.status_code == 200

    responses = await asyncio.gather(
        _upload(db_client, CAMT_08, first), _upload(db_client, CAMT_08)
    )
    assert {resp.status_code for resp in responses} == {200}
    assert sorted(resp.json()["duplicate"] for resp in responses) == [False, True]
    item = responses[0].json()["item"]
    assert responses[1].json()["item"] == item
    assert item["review_version"] == 2 and item["status"] == "READY"
    path = f"{IMPORTS}/{item['id']}"
    preview = (await db_client.get(f"{path}/preview")).json()
    batch, empty = preview["statements"]
    assert (batch["source_id"], empty["source_id"]) == (first, second)
    assert batch["camt"]["booked_movement"] == "100.00"
    assert batch["camt"]["balance_check"] == "MATCHED"
    [entry] = batch["candidates"]
    assert entry["amount"] == "100.00"
    assert [detail["amount"] for detail in entry["camt"]["transaction_details"]] == [
        "60.00",
        "40.00",
    ]
    assert empty["candidates"] == []
    assert empty["camt"]["booked_movement"] == "0"
    assert empty["coverage_start"] == "2026-03-12"
    assert (await db_client.get(f"{path}/original")).content == CAMT_08

    async with admin_session_maker() as session:
        revisions = list(
            await session.scalars(select(BankImportRevision).order_by(BankImportRevision.version))
        )
        assert [(item.version, item.operation, item.statement_count) for item in revisions] == [
            (1, "UPLOAD", 0),
            (2, "EXTRACTION", 2),
        ]
        groups = list(await session.scalars(select(BankImportStatementRevision)))
        assert {(row.version, row.statement_id) for row in groups} == {
            (2, UUID(batch["id"])),
            (2, UUID(empty["id"])),
        }
    ledger = (await db_client.get(ENTRIES, params={"source_id": first})).json()
    assert ledger["entries"] == []
    assert ledger["balances"][0]["balance"] == "4.90"
    assert len(_stored_files(camt_storage)) == 1


async def test_review_recomputes_preview_balance_and_preserves_original_camt_observations(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    response = await _upload(db_client, CAMT_08)
    path = f"{IMPORTS}/{response.json()['item']['id']}"
    original = (await db_client.get(f"{path}/preview")).json()
    batch = original["statements"][0]
    [entry] = batch["candidates"]
    changed = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": 2,
            "reason": "Review synthetic correction",
            "statements": [
                {"id": batch["id"], "candidates": [{"id": entry["id"], "amount": "99.00"}]}
            ],
        },
    )
    assert changed.status_code == 200, changed.text
    preview = changed.json()
    assert preview["status"] == "NEEDS_REVIEW" and preview["review_version"] == 3
    assert preview == (await db_client.get(f"{path}/preview")).json()
    new_batch = preview["statements"][0]
    assert new_batch["camt"]["balance_check"] == "MISMATCH"
    assert new_batch["camt"]["booked_movement"] == "99.00"
    assert new_batch["camt"]["opening_boundary"] == batch["camt"]["opening_boundary"]
    assert new_batch["camt"]["closing_boundary"] == batch["camt"]["closing_boundary"]
    assert new_batch["candidates"][0]["camt"] == entry["camt"]
    assert new_batch["candidates"][0]["date_observations"] == entry["date_observations"]
    assert new_batch["diagnostics"][0]["code"] == "BANK_CAMT_BALANCE_MISMATCH"
    assert preview["statements"][1]["camt"]["balance_check"] == "MATCHED"

    changes = {
        "reason": "Provide synthetic closing amount",
        "statements": [{"id": batch["id"], "closing_balance": "89.70"}],
    }
    stale = await db_client.patch(f"{path}/review", json={**changes, "expected_review_version": 2})
    assert stale.status_code == 409
    changed = await db_client.patch(
        f"{path}/review", json={**changes, "expected_review_version": 3}
    )
    assert changed.status_code == 200, changed.text
    current = changed.json()
    new_batch = current["statements"][0]
    assert current["status"] == "READY" and current["review_version"] == 4
    assert new_batch["camt"]["balance_check"] == "MATCHED"
    assert new_batch["camt"]["closing_boundary"]["amount"] == "90.70"
    assert new_batch["closing_balance"] == "89.70"
    assert new_batch["diagnostics"] == []
    reread = await db_client.get(f"{path}/preview")
    assert reread.status_code == 200, reread.text
    assert reread.json() == current
    [revised] = reread.json()["statements"][0]["candidates"]
    assert revised["amount"] == "99.00"
    assert revised["camt"]["direction"] == "CRDT"
    assert revised["camt"]["reported_amount"] == {
        "amount": "100.00",
        "raw_value": "100.00",
        "currency": "EUR",
        "source_location": {
            "kind": "XML", "page": None, "row": None, "xml_path": f"{FIRST_STMT_PATH}/Ntry[1]/Amt",
        },
    }
    assert (await db_client.get(f"{path}/original")).content == CAMT_08


@pytest.mark.parametrize(("raw_amount", "signed_amount"), [("5.30", "-5.30"), ("-5,30", None)])
async def test_original_debit_amount_is_located_even_if_malformed(
    db_client: AsyncClient, camt_storage: Path, raw_amount: str, signed_amount: str | None
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = CAMT_02.replace(
        b">5.30</c:Amt><c:CdtDbtInd>DBIT",
        f">{raw_amount}</c:Amt><c:CdtDbtInd>DBIT".encode(),
        1,
    )
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    assert item["status"] == ("READY" if signed_amount else "NEEDS_REVIEW")
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    [group] = response.json()["statements"]
    [entry] = group["candidates"]
    assert entry["amount"] == group["camt"]["booked_movement"] == signed_amount
    assert entry["camt"]["direction"] == "DBIT"
    amount = entry["camt"]["reported_amount"]
    assert amount["amount"] == signed_amount
    assert amount["raw_value"] == raw_amount
    assert amount["currency"] == "EUR"
    assert amount["source_location"]["xml_path"] == f"{FIRST_STMT_PATH}/Ntry[1]/Amt"
    assert (await db_client.get(f"{path}/original")).content == content


async def test_partial_statement_keeps_entire_file_in_review_after_manual_correction(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = CAMT_08.replace(b">true<", b">false<")
    item = (await _upload(db_client, content)).json()["item"]
    path = f"{IMPORTS}/{item['id']}"
    assert item["status"] == "NEEDS_REVIEW"
    initial = (await db_client.get(f"{path}/preview")).json()
    [partial, complete] = initial["statements"]
    assert complete["camt"]["balance_check"] == "MATCHED"
    assert partial["camt"]["balance_check"] == "UNVERIFIED"
    assert partial["extraction_complete"] is False
    edited = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": item["review_version"],
            "reason": "Check an available page",
            "statements": [{"id": partial["id"], "opening_balance": "-9.30"}],
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "NEEDS_REVIEW"
    partial = edited.json()["statements"][0]
    assert partial["camt"]["balance_check"] == "UNVERIFIED"
    assert {issue["code"] for issue in partial["diagnostics"]} == {
        "BANK_CAMT_MISSING_PAGES",
        "BANK_CAMT_UNVERIFIED_BALANCES",
    }


async def test_camt_cannot_be_bound_to_a_contradictory_source(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    first, other = await _sources(db_client)
    item = (await _upload(db_client, CAMT_02, other)).json()["item"]
    assert item["source_id"] == other
    path = f"{IMPORTS}/{item['id']}"
    initial = (await db_client.get(f"{path}/preview")).json()
    [group] = initial["statements"]
    assert group["source_id"] == first
    assert initial["diagnostics"][0]["code"] == "BANK_CAMT_SOURCE_SELECTION_MISMATCH"

    def changes(version: int, source_id: str | None) -> dict:
        return {
            "expected_review_version": version,
            "reason": "Review account assignment",
            "statements": [{"id": group["id"], "source_id": source_id}],
        }

    contradiction = await db_client.patch(f"{path}/review", json=changes(2, other))
    assert contradiction.status_code == 400
    assert contradiction.json() == {"detail": "BANK_CAMT_SOURCE_MISMATCH"}
    assert (await db_client.get(f"{path}/preview")).json() == initial

    unassign = await db_client.patch(f"{path}/review", json=changes(2, None))
    assert unassign.status_code == 200 and unassign.json()["status"] == "NEEDS_REVIEW"
    assert "BANK_CAMT_SOURCE_REQUIRED" in {
        item["code"] for item in unassign.json()["statements"][0]["diagnostics"]
    }
    assign = await db_client.patch(f"{path}/review", json=changes(3, first))
    assert assign.status_code == 200 and assign.json()["status"] == "READY"


async def test_camt_source_auto_match_respects_rls(
    db_client: AsyncClient, camt_storage: Path, admin_session_maker
) -> None:
    await _authenticate(db_client)
    first, _ = await _sources(db_client)
    original = (await _upload(db_client, CAMT_02)).json()["item"]
    async with admin_session_maker() as session:
        company = Company(name="Unrelated synthetic company", base_currency="EUR")
        session.add(company)
        await session.flush()
        owner = User(
            email="unrelated-camt-owner@example.com",
            hashed_password="synthetic-unused",
            company_id=company.id,
            role="owner",
            mfa_enabled=True,
            totp_secret=pyotp.random_base32(),
        )
        session.add(owner)
        await session.commit()
    db_client.cookies.clear()
    db_client.cookies.set("jai_session", await cookie_backend.get_strategy().write_token(owner))

    foreign = f"{IMPORTS}/{original['id']}"
    assert (await db_client.get(f"{foreign}/original")).status_code == 404
    assert (await db_client.get(f"{foreign}/preview")).status_code == 404
    assert (await _upload(db_client, CAMT_02, first)).status_code == 404
    upload = (await _upload(db_client, CAMT_02)).json()
    assert upload["duplicate"] is False and upload["item"]["status"] == "NEEDS_REVIEW"
    item = upload["item"]
    path = f"{IMPORTS}/{item['id']}"
    preview = (await db_client.get(f"{path}/preview")).json()
    [group] = preview["statements"]
    assert group["account_identifier"] == FIRST_IBAN
    assert group["source_id"] is None


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"<Document>", "BANK_CAMT_INVALID_XML"),
        (CAMT_08.replace(b".001.08", b".001.09"), "BANK_CAMT_UNSUPPORTED_VERSION"),
    ],
)
async def test_unreadable_camt_retains_original_and_one_file_diagnostic(
    db_client: AsyncClient, camt_storage: Path, content: bytes, code: str
) -> None:
    await _authenticate(db_client)
    response = await _upload(db_client, content)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["review_version"] == 2 and item["status"] == "NEEDS_REVIEW"
    path = f"{IMPORTS}/{item['id']}"
    preview = (await db_client.get(f"{path}/preview")).json()
    assert preview["statements"] == []
    assert [issue["code"] for issue in preview["diagnostics"]] == [code]
    assert (await db_client.get(f"{path}/original")).content == content


async def test_camt_extraction_failure_rolls_back_original_and_review_and_can_retry(
    db_client: AsyncClient, camt_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)

    def fail(_: bytes) -> bank_camt.CamtExtraction:
        raise RuntimeError("synthetic extraction error")

    with monkeypatch.context() as patch:
        patch.setattr(bank_camt, "extract", fail)
        with pytest.raises(RuntimeError, match="synthetic extraction error"):
            await _upload(db_client, CAMT_08)
    assert _stored_files(camt_storage) == []
    assert (await db_client.get(IMPORTS)).json() == {"items": []}
    response = await _upload(db_client, CAMT_08)
    assert response.status_code == 200, response.text
    assert response.json()["item"]["status"] == "READY"


async def test_resubmitting_legacy_pending_camt_publishes_one_extraction(
    db_client: AsyncClient, camt_storage: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)

    async def legacy_upload(session, record, content: bytes) -> BankImportSummaryRead:
        return bank_import._summary(record)

    with monkeypatch.context() as patch:
        patch.setattr(bank_import, "_publish_camt_upload", legacy_upload)
        response = await _upload(db_client, CAMT_08)
    assert response.json()["item"]["status"] == "PENDING_EXTRACTION"
    pending = response.json()["item"]
    assert pending["review_version"] == 1
    responses = await asyncio.gather(_upload(db_client, CAMT_08), _upload(db_client, CAMT_08))
    for response in responses:
        assert response.status_code == 200, response.text
        assert response.json()["duplicate"]
        assert response.json()["item"]["id"] == pending["id"]
        assert response.json()["item"]["review_version"] == 2
        assert response.json()["item"]["status"] == "READY"


async def test_paged_camt_preview_persists_page_and_batch_provenance(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    first, second = await _sources(db_client)
    response = await _upload(db_client, PAGED_CAMT)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["status"] == "READY"
    path = f"{IMPORTS}/{item['id']}"
    read = await db_client.get(f"{path}/preview")
    assert read.status_code == 200
    paged, reserve = read.json()["statements"]
    assert (paged["source_id"], reserve["source_id"]) == (first, second)
    camt = paged["camt"]
    assert camt["balance_check"] == "MATCHED" and camt["booked_movement"] == "90.00"
    assert camt["opening_boundary"]["raw_date"] == "2026-03-28"
    assert camt["closing_boundary"]["source_location"]["xml_path"].endswith("/Stmt[3]/Bal[2]")
    assert [page["page_number"] for page in camt["pages"]] == [1, 2]
    assert camt["pages"][1]["pagination_location"]["xml_path"].endswith("/Stmt[3]/StmtPgntn[1]")
    assert len(camt["balance_observations"]) == 4
    assert {entry["kind"]: entry["observed_count"] for entry in camt["entry_counts"]} == {
        "TOTAL": 3,
        "CRDT": 1,
        "DBIT": 2,
    }
    credit, _, zero = paged["candidates"]
    assert credit["amount"] == "100.00"
    assert zero["amount"] == "0.00" and zero["camt"]["direction"] == "DBIT"
    explicit, summary = credit["camt"]["entry_details"]
    assert explicit["batch"]["amount"] == "80.00"
    assert explicit["transaction_details"][1]["amount"] == "30.00"
    assert summary["batch"]["references"][1]["value"] == "LANTERN-B-PAID"
    assert summary["batch"]["source_location"]["xml_path"].endswith("/NtryDtls[2]/Btch")
    assert summary["transaction_details"] == []
    assert (await db_client.get(f"{path}/original")).content == PAGED_CAMT

    reviewed = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": item["review_version"],
            "reason": "The reviewed interval excludes the original closing day.",
            "statements": [{"id": paged["id"], "coverage_end": "2026-04-29"}],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    preview = reviewed.json()
    assert preview["status"] == "NEEDS_REVIEW"
    changed = preview["statements"][0]["camt"]
    assert changed["balance_check"] == "UNVERIFIED"
    for field in (
        "pages",
        "balance_observations",
        "entry_counts",
        "opening_boundary",
        "closing_boundary",
    ):
        assert changed[field] == camt[field]
    assert (await db_client.get(ENTRIES, params={"source_id": first})).json()["entries"] == []


async def test_reported_direction_and_interim_conflicts_block_through_http(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = PAGED_CAMT.replace(b'<Amt Ccy="EUR">85.00', b'<Amt Ccy="EUR">86.00', 2)
    content = content.replace(b">0.00</Amt><CdtDbtInd>DBIT", b">0.00</Amt><CdtDbtInd>CRDT")
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    assert item["status"] == "NEEDS_REVIEW"
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200
    incomplete, complete = response.json()["statements"]
    assert incomplete["camt"]["balance_check"] == "UNVERIFIED"
    assert incomplete["camt"]["booked_movement"] == "90.00"
    assert [
        issue["location"]["xml_path"].rsplit("/", 2)[-2]
        for issue in incomplete["diagnostics"]
        if issue["code"] == "BANK_CAMT_ENTRY_COUNT_MISMATCH"
    ] == ["TtlCdtNtries", "TtlDbtNtries"]
    assert [
        issue
        for issue in incomplete["diagnostics"]
        if issue["code"] == "BANK_CAMT_INTERIM_BALANCE_MISMATCH"
    ]
    assert complete["camt"]["balance_check"] == "MATCHED"


@pytest.mark.parametrize(
    ("side", "boundary", "booking", "blocked"),
    [
        ("start", b"2026-03-01T09:00:00Z", b"2026-03-01T08:00:00Z", True),
        ("end", b"2026-03-31T15:00:00Z", b"2026-03-31T16:00:00Z", True),
        ("end", b"2026-03-31T15:00:00Z", b"2026-03-31T16:00:00+01:00", False),
    ],
)
async def test_booking_outside_explicit_time_window_remains_visible_during_review(
    db_client: AsyncClient,
    camt_storage: Path,
    side: str,
    boundary: bytes,
    booking: bytes,
    blocked: bool,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = orchard_coverage_booking(side, boundary, booking)
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    status = "NEEDS_REVIEW" if blocked else "READY"
    assert item["status"] == status
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == status
    batch, empty = preview["statements"]
    assert empty["completeness"] == "COMPLETE"
    assert batch["camt"]["balance_check"] == ("UNVERIFIED" if blocked else "MATCHED")
    if not blocked:
        return

    [entry] = batch["candidates"]
    reviewed = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": item["review_version"],
            "reason": "Review the candidate date without changing the statement evidence.",
            "statements": [
                {
                    "id": batch["id"],
                    "candidates": [{"id": entry["id"], "booking_date": "2026-03-15"}],
                }
            ],
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["status"] == "NEEDS_REVIEW"
    assert reviewed.json() == (await db_client.get(f"{path}/preview")).json()
    revised = reviewed.json()["statements"][0]
    assert revised["completeness"] == "INCOMPLETE"
    assert revised["camt"]["balance_check"] == "UNVERIFIED"
    assert revised["candidates"][0]["booking_date"] == "2026-03-15"
    assert revised["candidates"][0]["date_observations"] == entry["date_observations"]
    for group in (batch, revised):
        [issue] = [
            issue
            for issue in group["diagnostics"]
            if issue["code"] == "BANK_CAMT_BOOKING_OUTSIDE_COVERAGE"
        ]
        assert issue["severity"] == "BLOCKING"
        assert issue["location"]["xml_path"].endswith("/Stmt[1]/Ntry[1]/BookgDt/DtTm")


@pytest.mark.parametrize(
    ("balance_date", "amount", "booking", "expected"),
    [
        (b"<DtTm>2026-03-15T23:59:59Z</DtTm>", b"90.70", None, None),
        (b"<DtTm>2026-03-15T23:59:59Z</DtTm>", b"777.00", None, "MISMATCH"),
        (b"<Dt>2026-03-15</Dt>", b"9.00123", None, "UNVERIFIED"),
        (
            b"<DtTm>2026-03-15T12:00:00Z</DtTm>",
            b"90.70",
            b"<DtTm>2026-03-15T13:00:00+01:00</DtTm>",
            None,
        ),
        (
            b"<DtTm>2026-03-15T12:00:00Z</DtTm>",
            b"90.70",
            b"<DtTm>2026-03-15T13:00:00Z</DtTm>",
            "MISMATCH",
        ),
        (
            b"<DtTm>2026-03-15T12:00:00Z</DtTm>",
            b"90.70",
            b"<Dt>2026-03-15</Dt>",
            "UNVERIFIED",
        ),
    ],
)
async def test_intermediate_balance_verification_persists_in_the_preview(
    db_client: AsyncClient,
    camt_storage: Path,
    balance_date: bytes,
    amount: bytes,
    booking: bytes | None,
    expected: str | None,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = (
        orchard_daily_balance(balance_date, amount, booking=booking)
        if booking is not None
        else orchard_daily_balance(balance_date, amount)
    )
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    status = "NEEDS_REVIEW" if expected else "READY"
    assert item["status"] == status
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == status
    batch, empty = preview["statements"]
    assert empty["completeness"] == "COMPLETE"
    assert batch["completeness"] == ("INCOMPLETE" if expected else "COMPLETE")
    assert batch["camt"]["balance_check"] == ("UNVERIFIED" if expected else "MATCHED")
    evidence = batch["camt"]["balance_observations"][2]
    assert evidence["raw_amount"] == amount.decode()
    if expected:
        [issue] = [
            issue
            for issue in batch["diagnostics"]
            if issue["code"] == f"BANK_CAMT_DAILY_BALANCE_{expected}"
        ]
        assert issue["severity"] == "BLOCKING"
        assert issue["location"] == evidence["source_location"]
    if expected == "MISMATCH" and booking is not None:
        [entry] = batch["candidates"]
        reviewed = await db_client.patch(
            f"{IMPORTS}/{item['id']}/review",
            json={
                "expected_review_version": item["review_version"],
                "reason": "Review the posting date without changing the original timestamp.",
                "statements": [
                    {
                        "id": batch["id"],
                        "candidates": [{"id": entry["id"], "booking_date": "2026-03-14"}],
                    }
                ],
            },
        )
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["status"] == "NEEDS_REVIEW"
        revised = reviewed.json()["statements"][0]
        assert revised["candidates"][0]["date_observations"] == entry["date_observations"]
        assert revised["diagnostics"] == batch["diagnostics"]


@pytest.mark.parametrize(("start", "end", "matched"), COVERAGE_ORDER_CASES)
async def test_empty_statement_coverage_order_controls_file_readiness(
    db_client: AsyncClient, camt_storage: Path, start: bytes, end: bytes, matched: bool
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = orchard_reserve_period(start, end)
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    status = "READY" if matched else "NEEDS_REVIEW"
    assert item["status"] == status
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == status
    batch, reserve = preview["statements"]
    assert batch["completeness"] == "COMPLETE"
    assert reserve["completeness"] == ("COMPLETE" if matched else "INCOMPLETE")
    assert reserve["camt"]["balance_check"] == ("MATCHED" if matched else "UNVERIFIED")
    assert reserve["candidates"] == []
    [page] = reserve["camt"]["pages"]
    assert page["pagination_location"] is None
    assert [
        (obs["raw_value"], obs["source_location"]["xml_path"])
        for obs in page["coverage_observations"]
    ] == [
        (start.decode(), f"{SECOND_STMT_PATH}/FrToDt/FrDtTm"),
        (end.decode(), f"{SECOND_STMT_PATH}/FrToDt/ToDtTm"),
    ]
    assert [
        issue["location"]["xml_path"]
        for issue in reserve["diagnostics"]
        if issue["code"] == "BANK_CAMT_COVERAGE_ORDER"
    ] == ([] if matched else [f"{SECOND_STMT_PATH}/FrToDt"])


@pytest.mark.parametrize(("code", "when", "amount", "currency", "check", "diagnostic"), ITBD_CASES)
async def test_interim_booked_balance_verification_controls_file_readiness(
    db_client: AsyncClient,
    camt_storage: Path,
    code: bytes,
    when: bytes,
    amount: bytes,
    currency: bytes,
    check: str,
    diagnostic: str | None,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = orchard_interim_balance(code, when, amount, currency)
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    status = "NEEDS_REVIEW" if diagnostic else "READY"
    assert item["status"] == status
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == status
    batch, reserve = preview["statements"]
    assert reserve["completeness"] == "COMPLETE"
    assert batch["completeness"] == ("INCOMPLETE" if diagnostic else "COMPLETE")
    assert batch["camt"]["balance_check"] == check
    assert batch["camt"]["booked_movement"] == "100.00"
    observation = batch["camt"]["balance_observations"][2]
    assert (
        observation["code"],
        observation["raw_date"],
        observation["raw_amount"],
        observation["currency"],
    ) == (code.decode(), when.decode(), amount.lstrip(b"-").decode(), currency.decode() or None)
    assert observation["source_location"]["xml_path"] == f"{FIRST_STMT_PATH}/Bal[3]"
    if diagnostic:
        [issue] = [row for row in batch["diagnostics"] if row["code"] == diagnostic]
        assert issue["location"] == observation["source_location"]


@pytest.mark.parametrize(("report", "extra_entry", "observed", "diagnostic"), CODE_COUNT_CASES)
async def test_transaction_code_counts_and_basis_survive_upload_and_reread(
    db_client: AsyncClient,
    camt_storage: Path,
    report: bytes,
    extra_entry: bytes,
    observed: int | None,
    diagnostic: str | None,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = orchard_code_count(report, extra_entry=extra_entry)
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    status = "NEEDS_REVIEW" if diagnostic else "READY"
    assert item["status"] == status
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == status
    batch, reserve = preview["statements"]
    assert reserve["completeness"] == "COMPLETE"
    assert batch["completeness"] == ("INCOMPLETE" if diagnostic else "COMPLETE")
    [count] = batch["camt"]["entry_counts"]
    path = f"{FIRST_STMT_PATH}/TxsSummry/TtlNtriesPerBkTxCd[1]"
    assert count["source_location"]["xml_path"] == f"{path}/NbOfNtries"
    assert count["observed_count"] == observed
    scope = count["transaction_code_scope"]
    assert scope["source_location"]["xml_path"] == path
    if b"<Dt>" in report:
        [when] = scope["date_observations"]
        assert when["raw_value"] == "2026-03-05"
        assert when["source_location"]["xml_path"] == f"{path}/Dt/Dt"
    if diagnostic:
        [issue] = [row for row in batch["diagnostics"] if row["code"] == diagnostic]
        assert issue["location"] == count["source_location"]


async def test_code_subcount_uses_parent_direction_and_locates_conflicting_debits(
    db_client: AsyncClient, camt_storage: Path
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = orchard_code_count(
        b"<CdtNtries><NbOfNtries>1</NbOfNtries></CdtNtries>"
        b"<DbtNtries><NbOfNtries>2</NbOfNtries></DbtNtries>" + MATCHING_CODE,
        extra_entry=MATCHING_PENDING,
    )
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    assert item["status"] == "NEEDS_REVIEW"
    response = await db_client.get(f"{IMPORTS}/{item['id']}/preview")
    assert response.status_code == 200, response.text
    batch = response.json()["statements"][0]
    credit, debit = batch["camt"]["entry_counts"]
    assert (credit["kind"], credit["observed_count"]) == ("CRDT", 1)
    assert (debit["kind"], debit["observed_count"]) == ("DBIT", 1)
    [issue] = [
        row for row in batch["diagnostics"] if row["code"] == "BANK_CAMT_ENTRY_COUNT_MISMATCH"
    ]
    assert issue["location"] == debit["source_location"]
    assert issue["location"]["xml_path"] == (
        f"{FIRST_STMT_PATH}/TxsSummry/TtlNtriesPerBkTxCd[1]/DbtNtries/NbOfNtries"
    )


@pytest.mark.parametrize("version", ["02", "08"])
@pytest.mark.parametrize(
    ("raw_count", "count", "detail_count", "summary_sibling", "direct_parent", "promote", "issue"),
    [
        pytest.param("1", 1, 1, False, False, True, None, id="one-reported-and-seen"),
        pytest.param("2", 2, 1, False, False, False, None, id="partial-sample"),
        pytest.param("1", 1, 1, True, False, False, None, id="one-detail-and-summary-sibling"),
        pytest.param(None, None, 1, False, False, False, None, id="optional-count-absent"),
        pytest.param(
            None, None, 2, False, False, False, None, id="optional-count-with-two-details"
        ),
        pytest.param(
            "two", None, 1, False, False, False, "BANK_CAMT_INVALID_BATCH_COUNT", id="malformed"
        ),
        pytest.param(
            "", None, 1, False, False, False, "BANK_CAMT_INVALID_BATCH_COUNT", id="present-empty"
        ),
        pytest.param(
            " 1 ", None, 1, False, False, False, "BANK_CAMT_INVALID_BATCH_COUNT", id="padded-count"
        ),
        pytest.param(
            "1", 1, 2, False, False, False, "BANK_CAMT_BATCH_COUNT_MISMATCH", id="too-many-details"
        ),
        pytest.param("2", 2, 2, False, False, False, None, id="all-details"),
        pytest.param("2", 2, 0, False, False, False, None, id="summary-only"),
        pytest.param(
            "0", 0, 1, False, False, False, "BANK_CAMT_BATCH_COUNT_MISMATCH", id="zero-with-detail"
        ),
        pytest.param("1", 1, 1, False, True, False, None, id="direct-parent-with-eligible-child"),
        pytest.param("2", 2, 1, False, True, False, None, id="direct-parent-with-partial-child"),
    ],
)
async def test_batch_cardinality_controls_parent_observations_and_group_readiness(
    db_client: AsyncClient,
    camt_storage: Path,
    version: str,
    raw_count: str | None,
    count: int | None,
    detail_count: int,
    summary_sibling: bool,
    direct_parent: bool,
    promote: bool,
    issue: str | None,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = camt_batch_count(
        version, raw_count, detail_count, summary_sibling=summary_sibling,
        direct_parent=direct_parent,
    )
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    expected_status = "NEEDS_REVIEW" if issue else "READY"
    assert item["status"] == expected_status
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == expected_status
    statement = preview["statements"][0]
    [entry] = statement["candidates"]
    assert statement["completeness"] == ("INCOMPLETE" if issue else "COMPLETE")
    assert statement["camt"]["balance_check"] == ("UNVERIFIED" if issue else "MATCHED")
    assert statement["camt"]["booked_movement"] == entry["amount"] == (
        "-5.30" if version == "02" else "100.00"
    )
    blocks = entry["camt"]["entry_details"]
    batch = blocks[0]["batch"]
    count_path = f"{FIRST_STMT_PATH}/Ntry[1]/NtryDtls[1]/Btch/NbOfTxs"
    assert batch["transaction_count"] == count
    assert batch["raw_transaction_count"] == raw_count
    assert (batch["transaction_count_location"] or {}).get("xml_path") == (
        count_path if raw_count is not None else None
    )
    if summary_sibling:
        _, summary = blocks
        assert summary["transaction_details"] == []
        assert summary["batch"]["references"][0]["value"] == "DEMO-SUMMARY"
        assert summary["batch"]["transaction_count_location"]["xml_path"] == (
            f"{FIRST_STMT_PATH}/Ntry[1]/NtryDtls[2]/Btch/NbOfTxs"
        )
    else:
        assert len(blocks) == 1
    details = entry["camt"]["transaction_details"]
    assert blocks[0]["transaction_details"] == details
    assert len(details) == detail_count
    tx_observations = [obs for obs in entry["date_observations"] if obs["meaning"] == "TRANSACTION"]
    expected_ref = "HARBOR-CARD-31" if version == "02" else "ORCHARD-DETAIL-PLUM"
    expected_desc = (
        ["Harbor bookstore", "Fictional card receipt"] if version == "02" else ["PLUM-05"]
    )
    expected_date = "2026-01-31" if version == "02" else "2026-03-03"
    if detail_count:
        first = details[0]
        [date_evidence] = first["date_observations"]
        assert first["references"][0]["value"] == expected_ref
        assert first["references"][0]["location"]["xml_path"] == f"{FIRST_DETAIL_PATH}/Refs/TxId"
        assert first["remittance"] == expected_desc
        assert date_evidence["observed_date"] == expected_date
        assert date_evidence["source_location"]["xml_path"] == f"{FIRST_DETAIL_PATH}/RltdDts/TxDtTm"
    if promote:
        assert (entry["reference"], entry["description"], entry["transaction_date"]) == (
            expected_ref, "\n".join(expected_desc), expected_date
        )
        assert tx_observations == details[0]["date_observations"]
    elif direct_parent:
        assert (entry["reference"], entry["description"], entry["transaction_date"]) == (
            "HARBOR-SERVICE-55" if version == "02" else "ORCHARD-LOCKER-7",
            "Parent remittance" if version == "02" else "Orchard stall receipts",
            "2026-02-01",
        )
        assert entry["camt"]["remittance"] == ["Parent remittance"]
        [direct_date] = tx_observations
        assert direct_date["source_location"]["xml_path"] == (
            f"{FIRST_STMT_PATH}/Ntry[1]/RltdDts/TxDtTm"
        )
    else:
        assert entry["reference"] is entry["description"] is entry["transaction_date"] is None
        assert tx_observations == []
    issues = [
        diagnostic
        for diagnostic in statement["diagnostics"]
        if diagnostic["code"] in {"BANK_CAMT_BATCH_COUNT_MISMATCH", "BANK_CAMT_INVALID_BATCH_COUNT"}
    ]
    if issue:
        [diagnostic] = issues
        assert diagnostic["code"] == issue
        assert diagnostic["severity"] == "BLOCKING"
        assert diagnostic["location"]["xml_path"] == count_path
    else:
        assert issues == []
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("version", ["02", "08"])
@pytest.mark.parametrize(
    ("batch", "raw_count", "marker", "direct_parent", "promote"),
    [
        pytest.param(False, None, None, False, True, id="standalone-local"),
        pytest.param(False, None, ("name", "id"), False, False, id="standalone-with-marker"),
        pytest.param(True, None, ("name", "id"), False, False, id="unknown-count-with-marker"),
        pytest.param(True, "1", ("name", "id"), False, False, id="one-count-with-marker"),
        pytest.param(True, "1", ("name", None), False, False, id="marker-name-only"),
        pytest.param(True, "1", (None, "id"), False, False, id="marker-id-only"),
        pytest.param(True, "1", (None, None), False, False, id="marker-without-identifiers"),
        pytest.param(True, "1", ("name", "id"), True, False, id="marker-with-direct-parent"),
    ],
)
async def test_external_details_marker_and_transaction_evidence(
    db_client: AsyncClient,
    camt_storage: Path,
    version: str,
    batch: bool,
    raw_count: str | None,
    marker: tuple[str | None, str | None] | None,
    direct_parent: bool,
    promote: bool,
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = camt_batch_count(version, raw_count, 1, batch_reported=batch)
    if not batch and version == "08":
        content = content.replace(b'>60.00</Amt>', b'>100.00</Amt>', 1)
    if direct_parent:
        prefix = "c:" if version == "02" else ""
        code = f"<{prefix}BkTxCd>".encode()
        end = f"</{prefix}NtryDtls>".encode()
        content = content.replace(
            code, f"<{prefix}AcctSvcrRef>DEMO-POSTING</{prefix}AcctSvcrRef>".encode() + code, 1,
        ).replace(
            end, end + f"<{prefix}AddtlNtryInf>Posting note</{prefix}AddtlNtryInf>".encode(), 1,
        )
    expected_fields = {}
    if marker is not None:
        name = f"camt.054.001.{version}" if marker[0] is not None else None
        message_id = "DEMO-EXTERNAL-DETAILS" if marker[1] is not None else None
        content = camt_external_details(content, version, name, message_id)
        expected_fields = {
            key: value
            for key, value in (("MsgNmId", name), ("MsgId", message_id))
            if value is not None
        }

    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    assert item["status"] == "READY"
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == "READY"
    statement = preview["statements"][0]
    assert statement["completeness"] == "COMPLETE"
    assert statement["camt"]["balance_check"] == "MATCHED"
    [entry] = statement["candidates"]
    assert statement["camt"]["booked_movement"] == entry["amount"] == (
        "-5.30" if version == "02" else "100.00"
    )

    [block] = entry["camt"]["entry_details"]
    assert (block["batch"] is not None) == batch
    if batch:
        assert block["batch"]["raw_transaction_count"] == raw_count
    [detail] = block["transaction_details"]
    assert entry["camt"]["transaction_details"] == [detail]
    tx_ref = "HARBOR-CARD-31" if version == "02" else "ORCHARD-DETAIL-PLUM"
    tx_notes = ["Harbor bookstore", "Fictional card receipt"] if version == "02" else ["PLUM-05"]
    tx_date = "2026-01-31" if version == "02" else "2026-03-03"
    assert detail["references"][0]["value"] == tx_ref
    assert detail["references"][0]["location"]["xml_path"] == f"{FIRST_DETAIL_PATH}/Refs/TxId"
    assert detail["remittance"] == tx_notes
    [detail_date] = detail["date_observations"]
    assert detail_date["observed_date"] == tx_date
    assert detail_date["source_location"]["xml_path"] == f"{FIRST_DETAIL_PATH}/RltdDts/TxDtTm"
    if promote:
        assert (entry["reference"], entry["description"], entry["transaction_date"]) == (
            tx_ref, "\n".join(tx_notes), tx_date,
        )
    elif direct_parent:
        assert (entry["reference"], entry["description"], entry["transaction_date"]) == (
            "DEMO-POSTING", "Posting note", None,
        )
    else:
        assert entry["reference"] is entry["description"] is entry["transaction_date"] is None

    external = entry["camt"]["external_details"]
    if marker is None:
        assert external is None
    else:
        external_path = f"{FIRST_STMT_PATH}/Ntry[1]/AddtlInfInd"
        assert external["source_location"]["xml_path"] == external_path
        assert [
            (field["kind"], field["value"], field["location"]["xml_path"])
            for field in external["message_fields"]
        ] == [(key, value, f"{external_path}/{key}") for key, value in expected_fields.items()]
    assert [ref["value"] for ref in entry["camt"]["references"]] == (
        ["DEMO-POSTING"] if direct_parent else []
    )
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("version", ["02", "08"])
@pytest.mark.parametrize("mixed", [False, True])
async def test_structured_remittance_document_numbers_keep_source_order_and_type(
    db_client: AsyncClient, camt_storage: Path, version: str, mixed: bool
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = camt_remittance_documents(version, mixed=mixed)
    uploaded = await _upload(db_client, content)
    assert uploaded.status_code == 200, uploaded.text
    item = uploaded.json()["item"]
    assert item["status"] == "READY"
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    statement = response.json()["statements"][0]
    assert statement["camt"]["balance_check"] == "MATCHED"
    [parent] = statement["candidates"]
    assert statement["camt"]["booked_movement"] == parent["amount"] == (
        "-5.30" if version == "02" else "100.00"
    )
    assert parent["reference"] is parent["description"] is None
    detail, other = parent["camt"]["transaction_details"]
    assert parent["camt"]["entry_details"][0]["transaction_details"] == [detail, other]
    assert detail["references"][0]["value"] == (
        "HARBOR-CARD-31" if version == "02" else "ORCHARD-DETAIL-PLUM"
    )
    expected_notes = ["Free text", "DEMO-CREDITOR", "Reference note"] if mixed else []
    assert detail["remittance"] == expected_notes
    assert other["remittance_documents"] == []

    first = f"{FIRST_DETAIL_PATH}/RmtInf/Strd[1]/RfrdDocInf[1]"
    third = f"{FIRST_DETAIL_PATH}/RmtInf/Strd[1]/RfrdDocInf[3]"
    next_section = f"{FIRST_DETAIL_PATH}/RmtInf/Strd[2]/RfrdDocInf[1]"
    assert [
        (
            doc["number"],
            doc["source_location"]["xml_path"],
            [(f["kind"], f["value"], f["location"]["xml_path"]) for f in doc["type_fields"]],
        )
        for doc in detail["remittance_documents"]
    ] == [
        ("DEMO-INVOICE-01", f"{first}/Nb", [("Cd", "CINV", f"{first}/Tp/CdOrPrtry/Cd")]),
        ("DEMO-INVOICE-02", f"{third}/Nb", [
            ("Prtry", "Bill", f"{third}/Tp/CdOrPrtry/Prtry"),
            ("Issr", "Demo supplier", f"{third}/Tp/Issr"),
        ]),
        ("DEMO-INVOICE-01", f"{next_section}/Nb", []),
    ]
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("version", ["02", "08"])
@pytest.mark.parametrize("proprietary_only", [False, True])
async def test_proprietary_references_keep_their_namespace_and_order_in_preview(
    db_client: AsyncClient, camt_storage: Path, version: str, proprietary_only: bool
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = camt_detail_references(version, proprietary_only=proprietary_only)
    uploaded = await _upload(db_client, content)
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["item"]["status"] == "READY"
    response = await db_client.get(f"{IMPORTS}/{uploaded.json()['item']['id']}/preview")
    assert response.status_code == 200, response.text
    statement = response.json()["statements"][0]
    [parent] = statement["candidates"]
    assert statement["camt"]["booked_movement"] == parent["amount"] == (
        "-5.30" if version == "02" else "100.00"
    )
    assert parent["reference"] == (None if proprietary_only else "DEMO-ISO-ID")
    [detail] = parent["camt"]["transaction_details"]
    assert parent["camt"]["entry_details"][0]["transaction_details"] == [detail]
    expected = []
    if not proprietary_only:
        expected.extend([
            ("TxId", None, "DEMO-ISO-ID", "TxId"),
            ("ChqNb", None, "DEMO-CHEQUE", "ChqNb"),
        ])
        if version == "08":
            expected.extend(
                (kind, None, f"DEMO-{kind}", kind)
                for kind in ("AcctOwnrTxId", "AcctSvcrTxId", "MktInfrstrctrTxId", "PrcgId")
            )
    expected.append(("Prtry", "TxId", "DEMO-LOCAL-ID", "Prtry[1]/Ref"))
    if version == "08":
        expected.append(("Prtry", "TxId", "DEMO-LOCAL-ID-2", "Prtry[2]/Ref"))
    assert [
        (ref["kind"], ref["proprietary_type"], ref["value"], ref["location"]["xml_path"])
        for ref in detail["references"]
    ] == [
        (kind, bank_type, value, f"{FIRST_DETAIL_PATH}/Refs/{suffix}")
        for kind, bank_type, value, suffix in expected
    ]


@pytest.mark.parametrize("version", ["02", "08"])
async def test_detail_currency_and_references_persist_without_affecting_parent_movement(
    db_client: AsyncClient, camt_storage: Path, version: str
) -> None:
    await _authenticate(db_client)
    await _sources(db_client)
    content = MULTICURRENCY_02 if version == "02" else MULTICURRENCY_CAMT
    upload = await _upload(db_client, content)
    assert upload.status_code == 200, upload.text
    item = upload.json()["item"]
    assert item["status"] == "READY"
    path = f"{IMPORTS}/{item['id']}"
    response = await db_client.get(f"{path}/preview")
    assert response.status_code == 200, response.text
    statement = response.json()["statements"][0]
    [entry] = statement["candidates"]
    assert statement["camt"]["booked_movement"] == entry["amount"] == (
        "-5.30" if version == "02" else "100.00"
    )
    assert statement["camt"]["balance_check"] == "MATCHED"
    detail = entry["camt"]["entry_details"][0]["transaction_details"][0]
    assert detail == entry["camt"]["transaction_details"][0]
    if version == "08":
        details = [
            ("DETAIL_AMOUNT", "60.00", "EUR", "/Amt"),
            ("INSTRUCTED_AMOUNT", "+051.23", "GBP", "/AmtDtls/InstdAmt/Amt"),
            ("TRANSACTION_AMOUNT", "64.52", "USD", "/AmtDtls/TxAmt/Amt"),
            ("COUNTER_VALUE_AMOUNT", "61.79", "EUR", "/AmtDtls/CntrValAmt/Amt"),
            ("ANNOUNCED_POSTING_AMOUNT", "59.40", "EUR", "/AmtDtls/AnncdPstngAmt/Amt"),
            ("PROPRIETARY_AMOUNT", "62.35", "CHF", "/AmtDtls/PrtryAmt[1]/Amt"),
            ("PROPRIETARY_AMOUNT", "88.15", "CAD", "/AmtDtls/PrtryAmt[2]/Amt"),
        ]
        assert (detail["amount"], detail["currency"]) == ("60.00", "EUR")
        assert [obs["proprietary_type"] for obs in detail["amount_observations"][-2:]] == [
            "AOS", "DEMO-GROSS",
        ]
        assert entry["camt"]["amount_observations"] == []
        assert [
            (ref["kind"], ref["value"], ref["location"]["xml_path"]) for ref in detail["references"]
        ] == [
            ("MsgId", "ORCHARD-ORIGINAL-MESSAGE", f"{FIRST_DETAIL_PATH}/Refs/MsgId"),
            ("ClrSysRef", "ORCHARD-CLEARING-REF", f"{FIRST_DETAIL_PATH}/Refs/ClrSysRef"),
        ]
    else:
        details = [
            ("INSTRUCTED_AMOUNT", "4.43", "GBP", "/AmtDtls/InstdAmt/Amt"),
            ("TRANSACTION_AMOUNT", "5.66", "USD", "/AmtDtls/TxAmt/Amt"),
            ("COUNTER_VALUE_AMOUNT", "5.48", "EUR", "/AmtDtls/CntrValAmt/Amt"),
        ]
        assert (detail["amount"], detail["currency"]) == ("5.66", "USD")
        entry_amount_path = f"{FIRST_STMT_PATH}/Ntry[1]/AmtDtls"
        assert [
            (obs["kind"], obs["raw_value"], obs["currency"], obs["source_location"]["xml_path"])
            for obs in entry["camt"]["amount_observations"]
        ] == [
            ("INSTRUCTED_AMOUNT", "4.42", "GBP", f"{entry_amount_path}/InstdAmt/Amt"),
            ("TRANSACTION_AMOUNT", "5.65", "USD", f"{entry_amount_path}/TxAmt/Amt"),
            ("COUNTER_VALUE_AMOUNT", "5.49", "EUR", f"{entry_amount_path}/CntrValAmt/Amt"),
        ]
    assert [
        (obs["kind"], obs["raw_value"], obs["currency"], obs["source_location"]["xml_path"])
        for obs in detail["amount_observations"]
    ] == [
        (kind, raw, currency, FIRST_DETAIL_PATH + suffix) for kind, raw, currency, suffix in details
    ]
    assert (await db_client.get(f"{path}/original")).content == content
