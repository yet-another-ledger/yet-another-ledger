"""M21 bank sources and baseline through owner APIs on PostgreSQL."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID

import pyotp
import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jai.auth.backends import cookie_backend
from jai.db import set_rls_company
from jai.models.bank import BankOpening, BankOpeningRevision, BankSource
from jai.models.company import Company
from jai.models.user import User

pytestmark = pytest.mark.integration

SOURCES = "/api/v1/bank/sources"
ENTRIES = "/api/v1/bank/entries"
FIRST = {"label": "Synthetic account", "iban": "nl69 test 0000 0000 01"}
SECOND = {"label": "Replacement account", "iban": "NL42TEST0000000002"}
OPENING = {"expected_version": 0, "opening_date": "2026-01-01", "balance": "-0.00"}


def _confirm_path(source_id: str) -> str:
    return f"{SOURCES}/{source_id}/opening/confirm"


async def _authenticate(client: AsyncClient) -> tuple[UUID, UUID]:
    credentials = {"email": "bank-owner@example.com", "password": "testpassword1"}
    registration = await client.post("/api/v1/auth/register", json=credentials)
    assert registration.status_code == 201, registration.text
    assert (await client.post("/api/v1/auth/login", json=credentials)).status_code == 200
    setup = await client.post("/api/v1/auth/mfa/setup")
    code = pyotp.TOTP(setup.json()["secret"]).now()
    assert (await client.post("/api/v1/auth/mfa/verify", json={"code": code})).status_code == 204
    assert (await client.get(SOURCES)).status_code == 403
    company = await client.put("/api/v1/company", json={"name": "Test Co", "base_currency": "EUR"})
    assert company.status_code == 200, company.text
    return UUID(company.json()["id"]), UUID(registration.json()["id"])


async def _register_source(client: AsyncClient, body: dict[str, str] = FIRST) -> dict:
    response = await client.post(SOURCES, json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def test_opening_is_a_dated_baseline_and_replacement_retains_history(
    db_client: AsyncClient, admin_session_maker: async_sessionmaker[AsyncSession]
) -> None:
    assert (await db_client.get(SOURCES)).status_code == 401
    company_id, actor_id = await _authenticate(db_client)
    assert (await db_client.get(SOURCES)).json() == {"items": []}
    assert (await db_client.get(ENTRIES)).json() == {"entries": [], "balances": [], "sources": []}

    first = await _register_source(db_client)
    source_id = first["id"]
    assert first["iban"] == "NL69TEST0000000001"
    assert first["opening"] is None
    missing = await db_client.get(ENTRIES, params={"source_id": source_id})
    assert missing.status_code == 200
    missing_balance = {
        "source_id": source_id,
        "currency": "EUR",
        "balance": None,
        "balance_as_of": None,
        "verification_state": "MISSING_OPENING",
        "coverage_start": None,
        "coverage_end": None,
        "coverage_gaps": [],
    }
    assert missing.json() == {"entries": [], "balances": [missing_balance], "sources": [first]}

    wrong_version = await db_client.post(
        _confirm_path(source_id),
        json={**OPENING, "expected_version": 1, "reason": "Stale setup"},
    )
    assert wrong_version.status_code == 409
    assert wrong_version.json()["detail"]["current_version"] == 0

    assert (await db_client.get(SOURCES)).json() == {"items": [first]}
    confirmed = await db_client.post(_confirm_path(source_id), json=OPENING)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["opening"]["version"] == 1
    assert confirmed.json()["opening"]["balance"] == "0.00"
    zero_balance = {
        **missing_balance,
        "balance": "0.00",
        "balance_as_of": "2026-01-01",
        "verification_state": "OPENING_CONFIRMED",
    }
    assert (await db_client.get(ENTRIES)).json() == {
        "entries": [],
        "balances": [zero_balance],
        "sources": [confirmed.json()],
    }

    correction = {
        "expected_version": 1,
        "opening_date": "2026-01-02",
        "balance": "-12.34",
        "reason": "Confirmed from corrected synthetic statement",
    }
    revised = await db_client.post(_confirm_path(source_id), json=correction)
    assert revised.status_code == 200, revised.text
    assert revised.json()["opening"]["version"] == 2
    duplicate = await _register_source(
        db_client, {"label": "Card replacement", "iban": first["iban"]}
    )
    assert duplicate == revised.json()

    second = await _register_source(db_client, {**SECOND, "replaces_source_id": source_id})
    assert second["id"] != source_id
    assert second["replaces_source_id"] == source_id
    assert second["opening"] is None
    assert await _register_source(db_client, SECOND) == second
    self_replacement = await db_client.post(
        SOURCES, json={**FIRST, "replaces_source_id": source_id}
    )
    assert self_replacement.status_code == 409
    assert self_replacement.json() == {"detail": {"code": "BANK_SOURCE_REPLACEMENT_CONFLICT"}}
    assert (await db_client.get(SOURCES)).json()["items"] == [revised.json(), second]
    latest_balance = {**zero_balance, "balance": "-12.34", "balance_as_of": "2026-01-02"}
    assert (await db_client.get(ENTRIES, params={"source_id": source_id})).json() == {
        "entries": [],
        "balances": [latest_balance],
        "sources": [revised.json()],
    }
    assert (await db_client.get(ENTRIES)).json() == {
        "entries": [],
        "balances": [latest_balance, {**missing_balance, "source_id": second["id"]}],
        "sources": [revised.json(), second],
    }

    report_response = await db_client.get(
        "/api/v1/reports/profit-loss", params={"from": "2026-01-01", "to": "2026-12-31"}
    )
    assert report_response.status_code == 200, report_response.text
    assert Decimal(report_response.json()["profit"]) == 0
    async with admin_session_maker() as session:
        original = (await session.scalars(select(BankOpening))).one()
        audit = (await session.scalars(select(BankOpeningRevision))).one()
        assert original.company_id == audit.company_id == company_id
        assert original.source_id == audit.source_id == UUID(source_id)
        assert original.opening_date == date(2026, 1, 1)
        assert original.balance == 0
        assert audit.opening_date == date(2026, 1, 2)
        assert audit.balance == Decimal("-12.34")
        assert audit.version == 2
        assert audit.reason == correction["reason"]
        assert original.confirmed_by == audit.confirmed_by == actor_id
        assert original.confirmed_at <= audit.confirmed_at
        for table in ("invoice", "expense", "payment", "external_sale"):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0


async def test_iban_check_digit_alias_cannot_create_another_balance_chain(
    db_client: AsyncClient, admin_session_maker: async_sessionmaker[AsyncSession]
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client, {**FIRST, "iban": "NL98TEST0000000061"})
    confirmation = await db_client.post(
        _confirm_path(source["id"]), json={**OPENING, "balance": "11.00"}
    )
    assert confirmation.status_code == 200, confirmation.text
    before = await db_client.get(ENTRIES)
    assert before.status_code == 200, before.text
    assert len(before.json()["balances"]) == 1
    assert before.json()["balances"][0]["balance"] == "11.00"

    alias = await db_client.post(SOURCES, json={**FIRST, "iban": "NL01TEST0000000061"})
    assert alias.status_code == 422, alias.text
    assert alias.json()["detail"][0]["loc"] == ["body", "iban"]
    same = await _register_source(db_client, {**FIRST, "iban": "nl98 test 0000 0000 61"})
    assert same == confirmation.json()
    assert (await db_client.get(SOURCES)).json() == {"items": [same]}
    assert (await db_client.get(ENTRIES)).json() == before.json()

    async with admin_session_maker() as session:
        original = (await session.scalars(select(BankSource))).one()
        opening = (await session.scalars(select(BankOpening))).one()
        assert original.id == opening.source_id == UUID(source["id"])
        assert original.iban == "NL98TEST0000000061"
        assert opening.balance == Decimal("11.00")
        assert (await session.scalars(select(BankOpeningRevision))).all() == []


async def test_source_requires_registered_iban_structure_for_each_country(
    db_client: AsyncClient, admin_session_maker: async_sessionmaker[AsyncSession]
) -> None:
    await _authenticate(db_client)
    dutch = await _register_source(db_client, {**FIRST, "iban": "NL92TEST3800000001"})
    opening = await db_client.post(_confirm_path(dutch["id"]), json={**OPENING, "balance": "11.00"})
    assert opening.status_code == 200, opening.text

    # All these synthetic values have canonical check digits for their spelling.
    for invalid_iban in (
        "NL92TEST38000000001",  # Extra digit.
        "NL62TES10000000001",  # Digit in the bank code.
        "NL07TEST000000000A",  # Letter in the account number.
        "DE3601234567890123456A",  # Letter in the German BBAN.
        "CA30TEST3800000001",  # Unregistered prefix.
    ):
        response = await db_client.post(SOURCES, json={**FIRST, "iban": invalid_iban})
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "iban"]

    same = await _register_source(db_client, {**FIRST, "iban": "nl92 test 3800 0000 01"})
    assert same == opening.json()
    german = await _register_source(db_client, {**SECOND, "iban": "de68 0123 4567 8901 2345 67"})
    assert german["iban"] == "DE68012345678901234567"
    assert german["currency"] == "EUR"
    assert german["id"] != dutch["id"]
    german_opening = await db_client.post(
        _confirm_path(german["id"]), json={**OPENING, "balance": "22.00"}
    )
    assert german_opening.status_code == 200, german_opening.text
    ledger = (await db_client.get(ENTRIES)).json()
    assert ledger["entries"] == []
    assert {row["source_id"]: row["balance"] for row in ledger["balances"]} == {
        dutch["id"]: "11.00",
        german["id"]: "22.00",
    }

    async with admin_session_maker() as session:
        assert set(await session.scalars(select(BankSource.iban))) == {
            dutch["iban"],
            german["iban"],
        }
        assert dict(
            (await session.execute(select(BankOpening.source_id, BankOpening.balance))).all()
        ) == {
            UUID(dutch["id"]): Decimal("11.00"),
            UUID(german["id"]): Decimal("22.00"),
        }


async def test_opening_rejects_timestamps_without_writing_dates_or_history(
    db_client: AsyncClient, admin_session_maker: async_sessionmaker[AsyncSession]
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    confirm = _confirm_path(source["id"])
    invalid_dates = (
        0,
        0.0,
        "0",
        "2026-01-01T00:00:00",
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00.000+05:00",  # Still 2025-12-31 in Amsterdam.
        "2026-02-30",
    )

    for opening_date in invalid_dates:
        response = await db_client.post(confirm, json={**OPENING, "opening_date": opening_date})
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "opening_date"]

    assert (await db_client.get(SOURCES)).json() == {"items": [source]}
    async with admin_session_maker() as session:
        assert (await session.scalars(select(BankOpening))).all() == []
        assert (await session.scalars(select(BankOpeningRevision))).all() == []

    initial = await db_client.post(confirm, json={**OPENING, "opening_date": "2025-12-31"})
    assert initial.status_code == 200, initial.text
    assert initial.json()["opening"]["opening_date"] == "2025-12-31"
    assert initial.json()["opening"]["balance"] == "0.00"

    correction = {
        "expected_version": 1,
        "balance": "-12.34",
        "reason": "Corrected synthetic opening",
    }
    for opening_date in invalid_dates:
        response = await db_client.post(confirm, json={**correction, "opening_date": opening_date})
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "opening_date"]

    assert (await db_client.get(SOURCES)).json() == {"items": [initial.json()]}
    balance = (await db_client.get(ENTRIES)).json()["balances"][0]
    assert balance["balance_as_of"] == "2025-12-31"
    assert balance["balance"] == "0.00"
    async with admin_session_maker() as session:
        original = (await session.scalars(select(BankOpening))).one()
        assert original.opening_date == date(2025, 12, 31)
        assert original.balance == 0
        assert (await session.scalars(select(BankOpeningRevision))).all() == []

    corrected = await db_client.post(confirm, json={**correction, "opening_date": "2026-01-01"})
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["opening"]["opening_date"] == "2026-01-01"
    assert corrected.json()["opening"]["version"] == 2


async def test_opening_requires_raw_json_strings_to_preserve_cents(
    db_client: AsyncClient, admin_session_maker: async_sessionmaker[AsyncSession]
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    confirm = _confirm_path(source["id"])
    numeric = await db_client.post(
        confirm,
        content=b'{"expected_version":0,"opening_date":"2026-01-01","balance":900719925474099.01}',
        headers={"Content-Type": "application/json"},
    )
    assert numeric.status_code == 422, numeric.text
    error = numeric.json()["detail"][0]
    assert error["loc"] == ["body", "balance"]
    assert "decimal string" in error["msg"]
    assert (await db_client.get(SOURCES)).json() == {"items": [source]}
    async with admin_session_maker() as session:
        assert (await session.scalars(select(BankOpening))).all() == []
        assert (await session.scalars(select(BankOpeningRevision))).all() == []

    exact_amount = "900719925474099.01"
    initial = await db_client.post(confirm, json={**OPENING, "balance": exact_amount})
    assert initial.status_code == 200, initial.text
    assert initial.json()["opening"]["balance"] == exact_amount
    assert (await db_client.get(ENTRIES)).json()["balances"][0]["balance"] == exact_amount

    lower_limit = "-999999999999999.99"
    correction = await db_client.post(
        confirm,
        json={
            **OPENING,
            "expected_version": 1,
            "balance": lower_limit,
            "reason": "Corrected synthetic balance",
        },
    )
    assert correction.status_code == 200, correction.text
    assert correction.json()["opening"]["balance"] == lower_limit
    assert (await db_client.get(ENTRIES)).json()["balances"][0]["balance"] == lower_limit

    async with admin_session_maker() as session:
        original = (await session.scalars(select(BankOpening))).one()
        revision = (await session.scalars(select(BankOpeningRevision))).one()
        assert original.balance == Decimal(exact_amount)
        assert revision.balance == Decimal(lower_limit)


async def test_opening_rejects_long_nonzero_tails_without_rounding_or_writing(
    db_client: AsyncClient, admin_session_maker: async_sessionmaker[AsyncSession]
) -> None:
    await _authenticate(db_client)
    source = await _register_source(db_client)
    confirm = _confirm_path(source["id"])
    lossy_balance = "0.010000000000000000000000000000000001"
    overflowing_balance = "999999999999999.999999999999999999999999999999999999"
    for invalid_balance in (lossy_balance, overflowing_balance, "-1000000000000000.00"):
        response = await db_client.post(confirm, json={**OPENING, "balance": invalid_balance})
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "balance"]

    assert (await db_client.get(SOURCES)).json() == {"items": [source]}
    async with admin_session_maker() as session:
        assert (await session.scalars(select(BankOpening))).all() == []
        assert (await session.scalars(select(BankOpeningRevision))).all() == []

    maximum = "999999999999999.99"
    confirmed = await db_client.post(confirm, json={**OPENING, "balance": maximum + "0" * 32})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["opening"]["balance"] == maximum
    assert confirmed.json()["opening"]["version"] == 1
    correction = {**OPENING, "expected_version": 1, "reason": "Corrected synthetic balance"}
    for invalid_balance in (lossy_balance, overflowing_balance):
        response = await db_client.post(confirm, json={**correction, "balance": invalid_balance})
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "balance"]

    assert (await db_client.get(SOURCES)).json() == {"items": [confirmed.json()]}
    assert (await db_client.get(ENTRIES)).json()["balances"][0]["balance"] == maximum
    async with admin_session_maker() as session:
        assert (await session.scalars(select(BankOpening.balance))).one() == Decimal(maximum)
        assert (await session.scalars(select(BankOpeningRevision))).all() == []


async def test_company_isolation_and_immutable_same_company_history(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    first_company_id, _ = await _authenticate(db_client)
    first = await _register_source(db_client)
    source_id = first["id"]
    assert (await db_client.post(_confirm_path(source_id), json=OPENING)).status_code == 200
    correction = {**OPENING, "expected_version": 1, "balance": "12.34", "reason": "Test evidence"}
    assert (await db_client.post(_confirm_path(source_id), json=correction)).status_code == 200

    async with admin_session_maker() as session:
        company = Company(name="Other Test Co", base_currency="EUR")
        session.add(company)
        await session.flush()
        owner = User(
            email="other-owner@example.com",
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
    assert (await db_client.get(SOURCES)).json() == {"items": []}
    assert (await db_client.get(ENTRIES)).json() == {"entries": [], "balances": [], "sources": []}
    assert (await db_client.get(ENTRIES, params={"source_id": source_id})).status_code == 404
    assert (await db_client.post(_confirm_path(source_id), json=OPENING)).status_code == 404
    denied = await db_client.post(SOURCES, json={**SECOND, "replaces_source_id": source_id})
    assert denied.status_code == 404
    other_source = await _register_source(db_client)
    assert other_source["id"] != source_id
    assert [row["id"] for row in (await db_client.get(SOURCES)).json()["items"]] == [
        other_source["id"]
    ]

    async with runtime_session_maker() as session:
        await set_rls_company(session, company.id)
        assert (await session.scalars(select(BankOpening))).all() == []
        assert (await session.scalars(select(BankOpeningRevision))).all() == []
        session.add(
            BankSource(
                company_id=company.id,
                label=SECOND["label"],
                iban=SECOND["iban"],
                currency="EUR",
                replaces_source_id=UUID(source_id),
                created_by=owner.id,
            )
        )
        with pytest.raises(IntegrityError, match="fk_bank_source_predecessor"):
            await session.commit()
        await session.rollback()
        assert (await session.scalars(select(BankSource))).all() == []
        await set_rls_company(session, first_company_id)
        assert (await session.scalars(select(BankOpeningRevision))).one().version == 2

    # The trigger continues to enforce immutability even for a role granted table-wide UPDATE.
    async with admin_session_maker() as session:
        with pytest.raises(DBAPIError, match="bank_opening_revision is append-only"):
            await session.execute(text("UPDATE bank_opening_revision SET balance = 0"))

    async with admin_session_maker() as session:
        owner.role = "member"
        session.add(owner)
        await session.commit()
    assert (await db_client.get(SOURCES)).status_code == 403
    assert (await db_client.get(ENTRIES)).status_code == 403


async def test_concurrent_registrations_and_openings_return_current_version(
    db_client: AsyncClient,
    admin_session_maker: async_sessionmaker[AsyncSession],
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, _ = await _authenticate(db_client)
    first, same = await asyncio.gather(
        _register_source(db_client),
        _register_source(db_client, {**FIRST, "iban": "NL69TEST0000000001"}),
    )
    assert first == same
    source_id = first["id"]

    for expected in (0, 1):
        body = {**OPENING, "expected_version": expected, "reason": "Confirm competing source"}
        async with asyncio.TaskGroup() as tasks:
            async with runtime_session_maker() as holder:
                await set_rls_company(holder, company_id)
                locked = await holder.scalar(select(BankSource.id).with_for_update())
                assert locked == UUID(source_id)
                requests = [
                    tasks.create_task(
                        db_client.post(_confirm_path(source_id), json={**body, "balance": amount})
                    )
                    for amount in ("11.11", "22.22")
                ]
                # Both HTTP handlers must actually be waiting on a PostgreSQL lock.
                async with asyncio.timeout(10), admin_session_maker() as observer:
                    while True:
                        await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                        waiting = (await observer.execute(
                            text("""
                            SELECT
                              count(*) FILTER (WHERE query LIKE '%FROM bank_source%FOR UPDATE%'),
                              count(*) FILTER (WHERE query LIKE '%pg_advisory_xact_lock%')
                            FROM pg_stat_activity
                            WHERE datname = current_database() AND wait_event_type = 'Lock'
                        """)
                        )).one()
                        if waiting == (1, 1):
                            break
                        await asyncio.sleep(0.01)
                await holder.commit()

        won, lost = sorted((request.result() for request in requests), key=lambda r: r.status_code)
        assert won.status_code == 200 and lost.status_code == 409
        assert won.json()["opening"]["version"] == expected + 1
        assert lost.json() == {
            "detail": {"code": "BANK_OPENING_VERSION_CONFLICT", "current_version": expected + 1}
        }
        assert (await db_client.get(SOURCES)).json()["items"] == [won.json()]

    async with admin_session_maker() as session:
        assert (await session.scalars(select(BankSource))).one().id == UUID(source_id)
        assert (await session.scalars(select(BankOpening))).one().source_id == UUID(source_id)
        assert (await session.scalars(select(BankOpeningRevision))).one().version == 2
