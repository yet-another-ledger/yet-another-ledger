"""M21 CSV mapping, review and reuse through the runtime role and owner API."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pyotp
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_import_integration import (
    IMPORTS,
    TestBankFileStorage,
    _upload,
)
from test_bank_import_integration import (
    statement_storage as statement_storage,
)
from test_bank_integration import (
    ENTRIES,
    OPENING,
    SECOND,
    SOURCES,
    _authenticate,
    _confirm_path,
    _register_source,
)

from jai.auth.backends import cookie_backend
from jai.db import set_rls_company
from jai.models.bank_import import BankCsvMappingRevision, BankImportRevision
from jai.models.company import Company
from jai.models.user import User
from jai.schemas.setting import AiSettings
from jai.services import ai

pytestmark = pytest.mark.integration

CSV = (Path(__file__).parent / "fixtures" / "bank_csv" / "cedar-april.csv").read_bytes()
PERIOD = {"coverage_start": "2026-04-01", "coverage_end": "2026-04-30"}


async def _csv_path(
    client: httpx.AsyncClient, content: bytes = CSV, source_id: str | None = None
) -> str:
    response = await _upload(client, source_id, content=content)
    assert response.status_code == 200, response.text
    assert response.json()["item"]["status"] == "PENDING_EXTRACTION"
    assert response.json()["item"]["review_version"] == 1
    return f"{IMPORTS}/{response.json()['item']['id']}"


async def _suggestion(client: httpx.AsyncClient, path: str) -> dict[str, Any]:
    response = await client.get(f"{path}/csv")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["suggestion"] is not None
    return result["suggestion"]


def _mapping_path(source_id: str) -> str:
    return f"{SOURCES}/{source_id}/csv-mapping"


async def test_csv_posting_diagnostics_reference_missing_boundaries_and_each_row(
    db_client: httpx.AsyncClient, statement_storage: TestBankFileStorage
) -> None:
    await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    assert (await db_client.post(_confirm_path(source_id), json=OPENING)).status_code == 200
    path = await _csv_path(
        db_client,
        b"VALUE_DATE,AMOUNT,CURRENCY\n2026-03-29,3.00,EUR\n2026-10-25,3.00,EUR\n",
    )
    body = {
        "expected_review_version": 1,
        "mapping": {
            "columns": {"value_date": "VALUE_DATE", "amount": "AMOUNT", "currency": "CURRENCY"},
            "row_order": "ASCENDING",
        },
        "source_id": source_id,
    }
    dry = await db_client.post(f"{path}/csv/preview", json=body)
    assert dry.status_code == 200, dry.text
    saved = await db_client.put(f"{path}/csv-mapping", json=body)
    assert saved.status_code == 200, saved.text
    preview = (await db_client.get(f"{path}/preview")).json()
    (statement,) = preview["statements"]
    assert dry.json()["statements"][0]["diagnostics"] == statement["diagnostics"]
    targets = [
        (
            issue["missing_field"]["field"], issue["missing_field"]["candidate_id"],
            issue["location"]["row"],
        )
        for issue in statement["diagnostics"] if issue["missing_field"] is not None
    ]
    assert {field for field, _, _ in targets} == {
        "coverage_start", "coverage_end", "opening_balance", "closing_balance", "booking_date",
    }
    bookings = [
        (candidate_id, row) for field, candidate_id, row in targets if field == "booking_date"
    ]
    assert bookings == [
        (candidate["id"], row) for row, candidate in enumerate(statement["candidates"], 2)
    ]
    plan = (await db_client.get(f"{path}/confirmation-plan")).json()
    assert plan["state"] == "BLOCKED"
    (group,) = plan["groups"]
    dates = [issue for issue in group["issues"] if issue["code"] == "UNRESOLVED_DATE"]
    assert [issue["location"]["row"] for issue in dates] == [2, 3]
    for issue in dates:
        (occurrence,) = issue["review_diagnostics"]
        assert occurrence in statement["diagnostics"]
        assert occurrence["missing_field"]["candidate_id"] == issue["candidate_id"]
    denied = await db_client.post(
        f"{path}/confirm", json={"expected_review_version": plan["review_version"]}
    )
    assert denied.status_code == 409, denied.text
    assert (await db_client.get(ENTRIES)).json()["entries"] == []


async def test_reverse_mollie_preview_requires_explicit_source_and_coverage_and_replays(
    db_client: httpx.AsyncClient, statement_storage: TestBankFileStorage
) -> None:
    await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    mapping_path = _mapping_path(source_id)
    assert (await db_client.get(mapping_path)).json() == {
        "source_id": source_id,
        "version": 0,
        "mapping": None,
        "approved_at": None,
    }
    assert (await db_client.post(_confirm_path(source_id), json=OPENING)).status_code == 200
    ledger_before = (await db_client.get(ENTRIES)).json()
    path = await _csv_path(db_client, source_id=source_id)
    pending = (await db_client.get(f"{path}/preview")).json()
    assert pending["status"] == "PENDING_EXTRACTION"
    assert pending["source_id"] == source_id and pending["statements"] == []
    inspection = (await db_client.get(f"{path}/csv")).json()
    assert inspection["delimiter"] == ";"
    assert len(inspection["headers"]) == 13
    mapping = inspection["suggestion"]
    assert mapping["columns"]["booking_date"] == mapping["columns"]["value_date"] == "VALUE_DATE"
    assert mapping["columns"]["account_identifier"] is None
    assert mapping["decimal_separator"] == "," and mapping["grouping_separator"] == "."
    assert mapping["date_format"] == "DD-MM-YYYY"

    body = {"expected_review_version": 1, "mapping": mapping}
    response = await db_client.post(f"{path}/csv/preview", json=body)
    assert response.status_code == 200, response.text
    missing = response.json()
    assert missing["status"] == "NEEDS_REVIEW"
    assert missing["review_version"] == 1 and missing["source_id"] == source_id
    (group,) = missing["statements"]
    assert group["source_id"] is group["account_identifier"] is None
    assert group["coverage_start"] is group["coverage_end"] is None
    assert group["csv"]["resolved_order"] == "DESCENDING"
    assert {diagnostic["missing_field"]["field"] for diagnostic in group["diagnostics"]} == {
        "source_id",
        "coverage_start",
        "coverage_end",
    }
    assert [
        (row["source_location"]["row"], row["amount"], row["balance_before"], row["balance_after"])
        for row in group["candidates"]
    ] == [(2, "7.20", "1037.50", "1044.70"), (3, "-12.50", "1050.00", "1037.50")]
    purchase = group["candidates"][1]
    assert (purchase["transaction_date"], purchase["booking_date"], purchase["value_date"]) == (
        "2026-03-31",
        "2026-04-01",
        "2026-04-01",
    )
    assert [(d["meaning"], d["raw_value"]) for d in purchase["date_observations"]] == [
        ("BOOKING", "01-04-2026"),
        ("VALUE", "01-04-2026"),
        ("TRANSACTION", "31-03-2026"),
    ]
    assert purchase["reference"] is None
    assert purchase["description"] == "Alder supplies; TEST-PURCHASE"
    assert purchase["csv"]["fields"]["REFERENCE"] == ""
    assert purchase["csv"]["fields"]["COUNTERPARTY_IBAN"] == "DEMO-COUNTERPARTY"
    assert (group["opening_balance"], group["closing_balance"]) == ("1050.00", "1044.70")
    assert (await db_client.get(f"{path}/preview")).json() == pending

    no_period = await db_client.put(
        f"{path}/csv-mapping",
        json={
            **body,
            "source_id": source_id,
            "save_for_source": True,
            "expected_mapping_version": 0,
        },
    )
    assert no_period.status_code == 200, no_period.text
    assert no_period.json()["preview"]["status"] == "NEEDS_REVIEW"
    assert no_period.json()["saved_mapping"]["version"] == 1

    body |= {"expected_review_version": 2, "source_id": source_id, **PERIOD}
    first = (await db_client.post(f"{path}/csv/preview", json=body)).json()
    assert first["status"] == "READY"
    assert first["review_version"] == 2
    assert first["statements"][0]["csv"]["mapping_confirmed"] is False
    assert first == (await db_client.post(f"{path}/csv/preview", json=body)).json()
    assert first["statements"][0]["candidates"] == group["candidates"]

    result = await db_client.put(
        f"{path}/csv-mapping", json={**body, "expected_mapping_version": 1}
    )
    assert result.status_code == 200, result.text
    confirmed = result.json()["preview"]
    assert confirmed["review_version"] == 3
    assert confirmed["statements"][0]["csv"]["mapping_confirmed"] is True
    assert confirmed["statements"][0]["csv"]["mapping_version"] == 1
    assert result.json()["saved_mapping"] == (await db_client.get(mapping_path)).json()
    assert confirmed["statements"][0]["candidates"] == first["statements"][0]["candidates"]
    assert (await db_client.get(f"{path}/preview")).json() == confirmed
    assert (await db_client.get(f"{path}/original")).content == CSV
    assert (await db_client.get(ENTRIES)).json() == ledger_before

    duplicate = await _upload(db_client, content=CSV)
    assert duplicate.json()["duplicate"] and duplicate.json()["item"]["review_version"] == 3
    stale = await db_client.put(f"{path}/csv-mapping", json=body)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "BANK_IMPORT_VERSION_CONFLICT"


@pytest.mark.parametrize(
    ("original", "bad", "code", "location_row"),
    [
        (b"Cedar refund;", b"Cedar refund;EXTRA;", "BANK_CSV_ROW_WIDTH", 2),
        (b";7,20;", b";7,21;", "BANK_CSV_ROW_BALANCE", 2),
        (b"1.037,50;1.044,70", b"1.027,50;1.034,70", "BANK_CSV_BALANCE_CHAIN", 2),
        (b";-12,50;", b";-0,001;", "BANK_CSV_AMOUNT_INVALID", 3),
        (b";-12,50;", b";12,50;", "BANK_CSV_AMOUNT_SIGN", 3),
        (b";-12,50;EUR;", b";-12,50;USD;", "BANK_CSV_CURRENCY", 3),
        (b"31-03-2026;", b"31-02-2026;", "BANK_CSV_DATE_INVALID", 3),
    ],
)
async def test_bad_rows_report_original_location_without_saving_any_version(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    original: bytes,
    bad: bytes,
    code: str,
    location_row: int,
) -> None:
    await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    path = await _csv_path(db_client, CSV.replace(original, bad), source_id)
    mapping = await _suggestion(db_client, path)
    body = {"expected_review_version": 1, "mapping": mapping, "source_id": source_id, **PERIOD}
    response = await db_client.post(f"{path}/csv/preview", json=body)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["status"] == "NEEDS_REVIEW"
    diagnostics = preview["statements"][0]["diagnostics"]
    assert any(d["code"] == code and d["location"]["row"] == location_row for d in diagnostics)
    response = await db_client.put(
        f"{path}/csv-mapping",
        json={
            **body,
            "save_for_source": True,
            "expected_mapping_version": 0,
        },
    )
    assert response.status_code == 400, response.text
    error = response.json()["detail"]
    assert error["code"] == "BANK_CSV_MAPPING_INVALID"
    assert any(d["code"] == code for d in error["diagnostics"])
    assert (await db_client.get(f"{path}/preview")).json()["review_version"] == 1
    assert (await db_client.get(_mapping_path(source_id))).json()["version"] == 0


async def test_review_edits_survive_reapproval_and_cannot_be_erased_by_remapping(
    db_client: httpx.AsyncClient, statement_storage: TestBankFileStorage
) -> None:
    await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    path = await _csv_path(db_client)
    mapping = await _suggestion(db_client, path)
    body = {"expected_review_version": 1, "mapping": mapping, "source_id": source_id, **PERIOD}
    approved = await db_client.put(f"{path}/csv-mapping", json=body)
    assert approved.status_code == 200, approved.text
    (group,) = approved.json()["preview"]["statements"]
    candidate = group["candidates"][0]
    change = {
        "expected_review_version": 2,
        "reason": "Verified from a synthetic receipt",
        "statements": [
            {
                "id": group["id"],
                "candidates": [
                    {"id": candidate["id"], "description": "Owner's note"},
                ],
            }
        ],
    }
    revised = await db_client.patch(f"{path}/review", json=change)
    assert revised.status_code == 200, revised.text
    assert revised.json()["status"] == "READY"
    applied_again = await db_client.put(
        f"{path}/csv-mapping",
        json={
            **body,
            "expected_review_version": 3,
        },
    )
    assert applied_again.status_code == 200, applied_again.text
    retained = applied_again.json()["preview"]["statements"][0]["candidates"][0]
    assert retained["description"] == "Owner's note"
    assert retained["csv"]["fields"]["DESCRIPTION"] == "Cedar refund"

    columns = {**mapping["columns"], "description": "COUNTERPARTY"}
    rejected = await db_client.post(
        f"{path}/csv/preview",
        json={**body, "expected_review_version": 4, "mapping": {**mapping, "columns": columns}},
    )
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"][0]["loc"] == ["body", "mapping", "columns"]

    remap = {**mapping, "columns": {**columns, "party": None}}
    proposed = {**body, "expected_review_version": 4, "mapping": remap}
    preview = await db_client.post(f"{path}/csv/preview", json=proposed)
    assert preview.status_code == 200, preview.text
    assert preview.json()["statements"][0]["diagnostics"][0]["code"] == "BANK_CSV_REVIEW_REVISED"
    assert (await db_client.put(f"{path}/csv-mapping", json=proposed)).status_code == 400
    assert (await db_client.get(f"{path}/preview")).json()["statements"][0]["candidates"][
        0
    ] == retained


async def test_csv_replay_keeps_reviewed_context_unless_explicitly_changed(
    db_client: httpx.AsyncClient, statement_storage: TestBankFileStorage
) -> None:
    await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    replacement_id = (await _register_source(db_client, SECOND))["id"]
    path = await _csv_path(db_client)
    body = {"expected_review_version": 1, "mapping": await _suggestion(db_client, path)}
    first = await db_client.put(f"{path}/csv-mapping", json=body)
    assert first.status_code == 200, first.text
    (group,) = first.json()["preview"]["statements"]
    assert group["source_id"] is group["coverage_start"] is group["coverage_end"] is None
    updated = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": 2,
            "reason": "Matched the source and dates to synthetic statement evidence",
            "statements": [{"id": group["id"], "source_id": source_id, **PERIOD}],
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "READY"

    body["expected_review_version"] = 3
    dry = await db_client.post(f"{path}/csv/preview", json={**body, "coverage_end": "2026-04-29"})
    assert dry.status_code == 200, dry.text
    (dry_group,) = dry.json()["statements"]
    assert dry_group["source_id"] == source_id
    assert dry_group["coverage_start"] == PERIOD["coverage_start"]
    assert dry_group["coverage_end"] == "2026-04-29"
    bad = await db_client.post(f"{path}/csv/preview", json={**body, "coverage_start": "2026-05-01"})
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "BANK_IMPORT_COVERAGE_ORDER"

    replay = await db_client.put(
        f"{path}/csv-mapping",
        json={
            **body,
            "save_for_source": True,
            "expected_mapping_version": 0,
        },
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["saved_mapping"]["source_id"] == source_id
    assert replay.json()["preview"]["status"] == "READY"
    (replayed,) = replay.json()["preview"]["statements"]
    assert {key: replayed[key] for key in PERIOD} == PERIOD
    assert replayed["source_id"] == source_id and replayed["candidates"] == group["candidates"]
    intentional = await db_client.put(
        f"{path}/csv-mapping",
        json={
            **body,
            "expected_review_version": 4,
            "source_id": replacement_id,
            "coverage_end": None,
        },
    )
    assert intentional.status_code == 200, intentional.text
    (changed,) = intentional.json()["preview"]["statements"]
    assert changed["source_id"] == replacement_id
    assert changed["coverage_start"] == PERIOD["coverage_start"] and changed["coverage_end"] is None
    assert intentional.json()["preview"]["status"] == "NEEDS_REVIEW"
    second = await db_client.put(
        f"{path}/csv-mapping", json={**body, "expected_review_version": 5, "source_id": None}
    )
    assert second.status_code == 200, second.text
    assert second.json()["preview"]["statements"][0]["source_id"] is None


@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("sparse_original", [False, True])
async def test_csv_review_rechecks_offsetting_movements_across_blank_checkpoints(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    descending: bool,
    sparse_original: bool,
) -> None:
    await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    records = [
        "2026-04-01,10.00,EUR,110.00",
        "2026-04-02,10.00,EUR," + ("" if sparse_original else "120.00"),
        "2026-04-03,10.00,EUR,130.00",
        "2026-04-04,10.00,EUR," + ("" if sparse_original else "140.00"),
        "2026-04-05,10.00,EUR,150.00",
    ]
    if descending:
        records.reverse()
    path = await _csv_path(
        db_client, ("booking_date,amount,currency,after_balance\n" + "\n".join(records)).encode()
    )
    body = {
        "expected_review_version": 1,
        "mapping": await _suggestion(db_client, path),
        "source_id": source_id,
        **PERIOD,
    }
    approved = await db_client.put(f"{path}/csv-mapping", json=body)
    assert approved.status_code == 200, approved.text
    assert approved.json()["preview"]["status"] == "READY"
    (group,) = approved.json()["preview"]["statements"]
    assert group["csv"]["resolved_order"] == ("DESCENDING" if descending else "ASCENDING")
    assert group["csv"]["balance_check"] == "MATCHED"
    candidates = {row["booking_date"]: row for row in group["candidates"]}
    second = candidates["2026-04-02"]
    fourth = candidates["2026-04-04"]
    edited = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": 2,
            "reason": "Changed two amounts by offsetting amounts",
            "statements": [
                {
                    "id": group["id"],
                    "candidates": [
                        {"id": second["id"], "amount": "11.00", "balance_after": None},
                        {"id": fourth["id"], "amount": "9.00", "balance_after": None},
                    ],
                }
            ],
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "NEEDS_REVIEW"
    (edited_group,) = edited.json()["statements"]
    assert edited_group["csv"]["balance_check"] == "MISMATCH"
    assert [(d["code"], d["location"]["row"]) for d in edited_group["diagnostics"]] == [
        ("BANK_CSV_BALANCE_CHAIN", candidates[date]["source_location"]["row"])
        for date in ("2026-04-03", "2026-04-05")
    ]
    assert (await db_client.get(f"{path}/preview")).json() == edited.json()
    replay = await db_client.put(f"{path}/csv-mapping", json={**body, "expected_review_version": 3})
    assert replay.status_code == 400, replay.text
    assert replay.json()["detail"]["code"] == "BANK_CSV_MAPPING_INVALID"


async def test_reuse_with_expected_version_is_atomic_and_only_one_concurrent_mapping_wins(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company, owner = await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    first, second = await asyncio.gather(
        _csv_path(db_client), _csv_path(db_client, CSV.replace(b"Cedar", b"Ironwood"))
    )
    paths = [first, second]
    original = await _suggestion(db_client, first)
    alternate = {**original, "row_order": "DESCENDING"}
    common = {"source_id": source_id, "expected_review_version": 1, **PERIOD}
    initial = {"save_for_source": True, "expected_mapping_version": 0}
    results = await asyncio.gather(
        *(
            db_client.put(f"{path}/csv-mapping", json={**common, **initial, "mapping": mapping})
            for path, mapping in zip(paths, [original, alternate], strict=True)
        )
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = next(index for index, result in enumerate(results) if result.status_code == 200)
    loser = 1 - winner
    assert results[loser].json() == {
        "detail": {
            "code": "BANK_CSV_MAPPING_VERSION_CONFLICT",
            "current_mapping_version": 1,
        }
    }
    assert (await db_client.get(f"{paths[loser]}/preview")).json()["review_version"] == 1
    saved = (await db_client.get(_mapping_path(source_id))).json()
    assert saved["version"] == 1
    assert saved["mapping"] == [original, alternate][winner]

    reused = await db_client.put(
        f"{paths[loser]}/csv-mapping",
        json={
            **common,
            "mapping": saved["mapping"],
            "expected_mapping_version": 1,
        },
    )
    assert reused.status_code == 200, reused.text
    assert reused.json()["saved_mapping"] == saved
    assert reused.json()["preview"]["statements"][0]["csv"]["mapping_source_id"] == source_id

    second_mapping = [original, alternate][loser]
    new_version = await db_client.put(
        f"{paths[winner]}/csv-mapping",
        json={
            **common,
            "expected_review_version": 2,
            "mapping": second_mapping,
            "save_for_source": True,
            "expected_mapping_version": 1,
        },
    )
    assert new_version.status_code == 200, new_version.text
    assert new_version.json()["saved_mapping"]["version"] == 2
    replayed = await db_client.put(
        f"{paths[winner]}/csv-mapping",
        json={
            **common,
            "expected_review_version": 3,
            "mapping": second_mapping,
            "save_for_source": True,
            "expected_mapping_version": 2,
        },
    )
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["saved_mapping"] == new_version.json()["saved_mapping"]
    assert (await db_client.get(f"{paths[loser]}/preview")).json() == reused.json()["preview"]

    async with admin_session_maker() as session:
        records = (
            await session.scalars(
                select(BankCsvMappingRevision).order_by(BankCsvMappingRevision.version)
            )
        ).all()
        assert [
            (row.company_id, row.source_id, row.approved_by, row.version) for row in records
        ] == [
            (company, UUID(source_id), owner, 1),
            (company, UUID(source_id), owner, 2),
        ]
        revisions = (
            await session.scalars(
                select(BankImportRevision)
                .where(BankImportRevision.import_id == UUID(paths[winner].rsplit("/", 1)[1]))
                .order_by(BankImportRevision.version)
            )
        ).all()
        assert [(revision.version, revision.operation) for revision in revisions] == [
            (1, "UPLOAD"),
            (2, "OWNER_REVISION"),
            (3, "OWNER_REVISION"),
            (4, "OWNER_REVISION"),
        ]


async def test_mapping_routes_and_table_isolate_owners(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, owner_id = await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    path = await _csv_path(db_client)
    mapping = await _suggestion(db_client, path)
    body = {"expected_review_version": 1, "mapping": mapping, "source_id": source_id, **PERIOD}
    created = await db_client.put(
        f"{path}/csv-mapping",
        json={
            **body,
            "save_for_source": True,
            "expected_mapping_version": 0,
        },
    )
    assert created.status_code == 200

    async with admin_session_maker() as session:
        other = Company(name="Other synthetic enterprise", base_currency="EUR")
        session.add(other)
        await session.flush()
        other_owner = User(
            email="mapping-owner@example.com",
            hashed_password="synthetic-unused",
            company_id=other.id,
            role="owner",
            mfa_enabled=True,
            totp_secret=pyotp.random_base32(),
        )
        session.add(other_owner)
        await session.commit()
    db_client.cookies.clear()
    db_client.cookies.set(
        "jai_session", await cookie_backend.get_strategy().write_token(other_owner)
    )
    opened_before = statement_storage.open_count
    assert (await db_client.get(_mapping_path(source_id))).status_code == 404
    assert (await db_client.get(f"{path}/csv")).status_code == 404
    assert (await db_client.post(f"{path}/csv/preview", json=body)).status_code == 404
    assert (await db_client.put(f"{path}/csv-mapping", json=body)).status_code == 404
    assert statement_storage.open_count == opened_before
    own_path = await _csv_path(db_client)
    assert (await db_client.post(f"{own_path}/csv/preview", json=body)).status_code == 404
    assert (await db_client.put(f"{own_path}/csv-mapping", json=body)).status_code == 404

    async with runtime_session_maker() as session:
        await set_rls_company(session, other.id)
        assert list(await session.scalars(select(BankCsvMappingRevision))) == []
        with pytest.raises(DBAPIError, match="row-level security"):
            session.add(
                BankCsvMappingRevision(
                    company_id=company_id,
                    source_id=UUID(source_id),
                    version=2,
                    mapping=mapping,
                    approved_by=owner_id,
                )
            )
            await session.flush()
        await session.rollback()
        await set_rls_company(session, other.id)
        with pytest.raises(IntegrityError, match="fk_bank_csv_mapping_source"):
            session.add(
                BankCsvMappingRevision(
                    company_id=other.id,
                    source_id=UUID(source_id),
                    version=1,
                    mapping=mapping,
                    approved_by=other_owner.id,
                )
            )
            await session.flush()
        await session.rollback()
        await set_rls_company(session, company_id)
        with pytest.raises(DBAPIError, match="permission denied"):
            await session.execute(text("UPDATE bank_csv_mapping_revision SET version = 3"))


async def test_reported_iban_matches_review_source_and_invalid_coverage_is_rejected(
    db_client: httpx.AsyncClient, statement_storage: TestBankFileStorage
) -> None:
    await _authenticate(db_client)
    own_id = (await _register_source(db_client))["id"]
    other_id = (await _register_source(db_client, SECOND))["id"]
    path = await _csv_path(
        db_client,
        (
            b"booking_date,amount,currency,account_iban,after_balance\n"
            b"2026-04-02,1.20,EUR,nl69 test 0000 0000 01,10.20\n"
        ),
    )
    mapping = await _suggestion(db_client, path)
    body = {"expected_review_version": 1, "mapping": mapping, "source_id": own_id, **PERIOD}
    out_of_period = await db_client.post(
        f"{path}/csv/preview",
        json={
            **body,
            "coverage_start": "2026-04-03",
        },
    )
    issues = out_of_period.json()["statements"][0]["diagnostics"]
    assert any(i["code"] == "BANK_CSV_BOOKING_OUTSIDE_COVERAGE" for i in issues)
    invalid_period = await db_client.post(
        f"{path}/csv/preview",
        json={
            **body,
            "coverage_start": "2026-05-01",
        },
    )
    assert invalid_period.status_code == 400
    assert invalid_period.json()["detail"]["code"] == "BANK_IMPORT_COVERAGE_ORDER"
    incorrect = await db_client.post(f"{path}/csv/preview", json={**body, "source_id": other_id})
    (group,) = incorrect.json()["statements"]
    assert group["diagnostics"][0]["code"] == "BANK_CSV_ACCOUNT_MISMATCH"
    assert group["account_identifier"] == "NL69TEST0000000001"

    approved = await db_client.put(f"{path}/csv-mapping", json=body)
    assert approved.status_code == 200, approved.text
    (group,) = approved.json()["preview"]["statements"]
    assert (group["opening_balance"], group["closing_balance"]) == ("9.00", "10.20")
    assert group["candidates"][0]["balance_before"] is None
    amended = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": 2,
            "reason": "Wrong synthetic account",
            "statements": [{"id": group["id"], "source_id": other_id}],
        },
    )
    assert amended.status_code == 400
    assert amended.json()["detail"] == "BANK_CSV_SOURCE_MISMATCH"
    discarded = await db_client.post(f"{path}/discard", json={"expected_review_version": 2})
    assert discarded.status_code == 200
    stale = await db_client.post(f"{path}/csv/preview", json={**body, "expected_review_version": 3})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "BANK_IMPORT_NOT_EDITABLE"


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_suggestion_uses_configured_m20_provider_and_only_shares_headers(
    db_client: httpx.AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    protocol: str,
) -> None:
    await _authenticate(db_client)
    path = await _csv_path(db_client)
    assert not (await db_client.get(f"{path}/csv")).json()["ai_available"]
    body = {"expected_review_version": 1, "delimiter": ";"}
    disabled = await db_client.post(f"{path}/csv/suggest", json=body)
    assert disabled.json() == {"status": "UNAVAILABLE", "mapping": None}
    calls: list[httpx.Request] = []
    invented_result = {
        "columns": {"amount": "AMOUNT", "currency": "CURRENCY", "booking_date": "VALUE_DATE"},
        "delimiter": ",",
        "date_format": "DD-MM-YYYY",
    }
    returned_mapping = json.dumps(invented_result)

    async def configured(_: AsyncSession) -> AiSettings:
        return AiSettings(
            base_url="https://mock-ai.example/v1",
            api_key="mock-token",
            enabled=True,
            model="mock-model",
            api_protocol=protocol,
        )

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if protocol == "responses":
            assert request.url.path == "/v1/responses"
            assert json.loads(request.content)["store"] is False
            return httpx.Response(
                200,
                json={
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {"type": "output_text", "text": returned_mapping},
                            ],
                        }
                    ],
                },
            )
        assert request.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": returned_mapping}}]})

    monkeypatch.setattr(ai, "_get_ai_config", configured)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as mock_client:
        original = ai.suggest_bank_csv_mapping
        monkeypatch.setattr(ai, "suggest_bank_csv_mapping", partial(original, client=mock_client))
        inspection = (await db_client.get(f"{path}/csv")).json()
        assert inspection["ai_available"] and inspection["ai_headers"] == inspection["headers"]
        headerless = await _csv_path(
            db_client,
            b"2026-04-02;24.50;EUR;Fictional Customer 31;DEMO-INVOICE-134\n"
            b"2026-04-03;8.10;EUR;Fictional Customer 32;DEMO-INVOICE-135\n",
        )
        rejected = (await db_client.get(f"{headerless}/csv")).json()
        assert not rejected["ai_available"] and rejected["ai_headers"] == []
        assert rejected["headers"][3] == "Fictional Customer 31"
        unsafe_input = await db_client.post(f"{headerless}/csv/suggest", json=body)
        assert unsafe_input.status_code == 200, unsafe_input.text
        assert unsafe_input.json() == {"status": "UNAVAILABLE", "mapping": None}
        assert calls == []
        suggested = await db_client.post(f"{path}/csv/suggest", json=body)
        assert suggested.status_code == 200, suggested.text
        assert suggested.json()["status"] == "SUGGESTED"
        assert suggested.json()["mapping"]["delimiter"] == ";"
        assert len(calls) == 1
        prompt = calls[0].content
        assert b"COUNTERPARTY" in prompt and b"AMOUNT" in prompt
        for private_cell in (b"Cedar refund", b"TEST-PURCHASE", b"1.044,70", b"31-03-2026"):
            assert private_cell not in prompt
        returned_mapping = json.dumps(
            {
                **invented_result,
                "columns": {**invented_result["columns"], "amount": "NOT_A_HEADER"},
            }
        )
        unsafe = await db_client.post(f"{path}/csv/suggest", json=body)
        assert unsafe.json() == {"status": "FAILED", "mapping": None}
    assert (await db_client.get(f"{path}/preview")).json()["review_version"] == 1
