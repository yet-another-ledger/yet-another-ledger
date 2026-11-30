"""Pre-close requires a confirmed opening basis across successive book years."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_posting_integration import ALPHA, YEAR, Statement, _source
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import (
    _bank_statement,
    _book,
    _cells,
    _command,
    _edit,
    _not_applicable,
    _setup,
)
from test_income_tax_integration import _read

from jai.api.book_years import book_close_clock
from jai.main import app
from jai.services.reporting import book_close

pytestmark = pytest.mark.integration
_YEARS = "/api/v1/book-years"


async def _document_balances(client: AsyncClient, year: int, *positions: str) -> None:
    sheet = await _book(client, year)
    edits = []
    for position in positions:
        edits.append(_edit("capital", position, "10", f"{year}-{position}-equity"))
        edits.extend(
            _not_applicable(row, position)
            for row, cell in _cells(sheet, position).items()
            if row != "capital" and cell["status"] == "unknown"
        )
    _read(await client.put(
        f"/api/v1/reports/income-tax/{year}/book-supplements", json=_command(sheet, edits),
    ))


async def test_balanced_successor_with_provisional_opening_cannot_close(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2027, 12, 31, 23, tzinfo=UTC)
    monkeypatch.setitem(app.dependency_overrides, book_close_clock, lambda: now)
    company_id = UUID((await _setup(db_client))["company_id"])
    actor_id = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 10)
    await _bank_statement(db_client, Statement("FIRST YEAR", ALPHA, YEAR, 10))
    await _bank_statement(db_client, Statement(
        "NEXT YEAR", ALPHA, ("2027-01-01", "2027-12-31"), 10,
    ))
    await _document_balances(db_client, 2026, "opening", "closing")
    await _document_balances(db_client, 2027, "closing")

    first = _read(await db_client.get(f"{_YEARS}/2026/preview"))
    first_opening = first["worksheet"]["balance_sheet"]["opening_basis"]
    assert first["ready"] and first_opening["kind"] == "documented"
    assert first_opening["previous_book_year"] is None
    predecessor = first["book_year"]
    successor_url = f"{_YEARS}/2027"
    blocked = _read(await db_client.get(f"{successor_url}/preview"))
    sheet = blocked["worksheet"]["balance_sheet"]
    assert sheet["opening_totals"]["difference"] == sheet["closing_totals"]["difference"] == "0.00"
    assert sheet["opening_totals"]["assets"] == sheet["closing_totals"]["assets"] == "10.00"
    assert sheet["equity_check"]["difference"] == "0.00"
    opening = sheet["opening_basis"]
    assert opening["kind"] == "provisional_carry" and opening["provisional"]
    assert opening["previous_book_year"] == predecessor and opening["close_version_id"] is None
    issue, = [issue for issue in blocked["issues"] if issue["severity"] == "blocker"]
    assert not blocked["ready"] and issue["code"] == "predecessor_not_closed"
    assert issue["year"] == 2027
    assert issue["source"]["kind"] == issue["resolution"]["kind"] == "book_year"
    assert issue["source"]["id"] == issue["resolution"]["resource_id"] == predecessor["id"]
    assert issue["source"]["reference"] == "2026" and issue["source"]["position"] == "opening"
    assert issue["resolution"]["year"] == 2026

    async with runtime_session_maker() as session:
        with pytest.raises(book_close.BookCloseNotReady) as rejected:
            await book_close.capture_book_close(session, company_id, 2027, actor_id, now=now)
        assert rejected.value.preview.model_dump(mode="json") == blocked
        await session.commit()
    history = _read(await db_client.get(f"{successor_url}/versions"))
    assert history["state"] == "open" and history["active_version"] is None
    assert history["versions"] == []
    assert (await db_client.get(f"{successor_url}/versions/1")).status_code == 404

    async with runtime_session_maker() as session:
        first_close = await book_close.capture_book_close(
            session, company_id, 2026, actor_id, now=now,
        )
        await session.commit()
    sealed_first = _read(await db_client.get(f"{_YEARS}/2026/versions/1"))
    first_sheet = sealed_first["worksheet"]["balance_sheet"]
    assert first_sheet["opening_basis"]["kind"] == "documented"
    assert not first_sheet["opening_basis"]["provisional"]

    ready = _read(await db_client.get(f"{successor_url}/preview"))
    assert ready["ready"] and ready["basis_version"] != blocked["basis_version"]
    ready_sheet = ready["worksheet"]["balance_sheet"]
    confirmed = ready_sheet["opening_basis"]
    assert confirmed["kind"] == "prior_close" and not confirmed["provisional"]
    assert confirmed["previous_book_year"] == predecessor
    assert confirmed["close_version_id"] == str(first_close.id)
    assert confirmed["close_version"] == first_close.version
    assert ready_sheet["opening_totals"] == first_sheet["closing_totals"]
    async with runtime_session_maker() as session:
        await book_close.capture_book_close(session, company_id, 2027, actor_id, now=now)
        await session.commit()
    sealed = _read(await db_client.get(f"{successor_url}/versions/1"))
    assert sealed["worksheet"]["balance_sheet"]["opening_basis"] == confirmed
