"""Tax-only revision workflows through the owner API and PostgreSQL runtime role."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_book_balance_integration import _annual, _book, _command, _edit, _setup
from test_book_close_integration import _complete_common
from test_book_close_integration import clock as clock
from test_book_close_integration import statement_storage as statement_storage
from test_income_tax_integration import _ALLOCATIONS, _M10, _read

from jai.db import set_rls_company
from jai.models.book_year import BookYear
from jai.models.company import Company
from jai.models.filing import FilingRevisionRecord
from jai.schemas.book_year import BookCloseVersionSummary
from jai.services.reporting import book_close, filing, income_tax_catalogue

pytestmark = pytest.mark.integration
_FILING = "/api/v1/reports/income-tax/2026/filing"
_HISTORY = f"{_FILING}/revisions"
_DEDUCTION = "investment_deduction"
_CLOSE_PREVIEW = "/api/v1/book-years/2026/preview"
_FILING_PENDING = "filing_inputs_pending"


def _amount(row: str, amount: str) -> dict:
    return {"row_id": row, "decision": {
        "kind": "amount", "amount": amount, "applicability_basis": "Reviewed business eligibility",
        "source_reference": f"2026 synthetic amount evidence {row}",
        "applicability_source_reference": f"2026 synthetic eligibility evidence {row}",
        "note": "Synthetic fiscal schedule",
    }}


def _assessment(row: str, kind: str = "not_applicable") -> dict:
    return {"row_id": row, "decision": {
        "kind": kind, "applicability_basis": "Reviewed applicability",
        "source_reference": f"2026 synthetic applicability evidence {row}",
    }}


def _request(workspace: dict, *edits: dict) -> dict:
    basis = workspace["basis"]
    return {
        "mode": "revise" if basis["work_state"] == "closed" else "draft",
        "expected_version": workspace["current_version"], "expected_basis": basis["basis_version"],
        "edits": list(edits),
    }


async def _preview_command(client: AsyncClient, command: dict, path: str = _FILING) -> dict:
    candidate = _read(await client.post(f"{path}/preview", json=command))
    return {**command, "preview_token": candidate["preview_token"], "reason": "Document tax review"}


def _rows(data: dict) -> dict:
    return {row["id"]: row for row in data["projection"]["rows"]}


async def _close(
    factory: async_sessionmaker[AsyncSession], company: UUID, actor: UUID, stamp: datetime,
) -> BookCloseVersionSummary:
    async with factory() as session:
        sealed = await book_close.capture_book_close(session, company, 2026, actor, now=stamp)
        await session.commit()
    return sealed


async def _reopen_fixture(factory: async_sessionmaker[AsyncSession], company: UUID) -> None:
    # This isolated test sets up the next version before formal reopen exists.
    async with factory() as session:
        await set_rls_company(session, company)
        await session.execute(update(BookYear).where(BookYear.year == 2026).values(
            active_close_version=None,
        ))
        await session.commit()


async def _vat(client: AsyncClient) -> list[dict]:
    return [
        _read(await client.get("/api/v1/reports/vat-return", params={"year": 2026, "quarter": q}))
        for q in range(1, 5)
    ]


async def test_close_notice_uses_saved_current_draft_without_changing_books(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    company = UUID(common["company_id"])
    actor = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    worksheet = await _annual(db_client)
    unassigned = worksheet["unassigned_source_ids"]
    assert len(unassigned) == 2
    edits = [
        {"source_id": source["id"], "splits": [
            {"row_id": "other_operating_costs", "amount": source["amount"]},
        ]}
        for source in worksheet["sources"] if source["id"] in unassigned
    ]
    _read(await db_client.put(_ALLOCATIONS, json={
        "expected_version": worksheet["allocation_version"],
        "expected_basis": worksheet["basis_version"],
        "reason": "Classify the two reviewed synthetic supplier expenses",
        "edits": edits,
    }))
    before = _read(await db_client.get(_CLOSE_PREVIEW))
    assert before["ready"] and before["worksheet"]["unassigned_source_ids"] == []
    assert {issue["code"] for issue in before["issues"]} == {
        _FILING_PENDING, "optional_business_link_missing",
    }
    optional_issues = [issue for issue in before["issues"] if issue["code"] != _FILING_PENDING]
    assert [issue["code"] for issue in optional_issues] == ["optional_business_link_missing"]
    assert {group["key"] for group in before["issue_groups"]} == {"filing", "optional_links"}
    optional_group = next(
        group for group in before["issue_groups"] if group["key"] == "optional_links"
    )
    assert len(optional_group["sources"]) == 1
    assert optional_group["sources"][0]["issue_indices"] == [
        before["issues"].index(optional_issues[0])
    ]
    optional_groups = [{
        **optional_group,
        "sources": [{**optional_group["sources"][0], "issue_indices": [0]}],
    }]
    original_annual = await _annual(db_client)
    profit_loss = _read(await db_client.get(_M10))
    vat = await _vat(db_client)

    clean = _read(await db_client.get(_FILING))
    partial_edits = _request(
        clean, _amount(_DEDUCTION, "5"), _assessment("investment_recapture", "applicable"),
    )
    _read(await db_client.put(_FILING, json=await _preview_command(db_client, partial_edits)))
    partial = _read(await db_client.get(_FILING))
    unknown = partial["projection"]["totals"]["unknown_row_ids"]
    assert "investment_recapture" in unknown and _DEDUCTION not in unknown
    assert _rows(partial)["investment_recapture"]["decision"]["kind"] == "applicable"
    assert _read(await db_client.get(_CLOSE_PREVIEW)) == before

    finish = _request(partial, *(_assessment(row) for row in unknown))
    candidate = _read(await db_client.post(f"{_FILING}/preview", json=finish))
    assert candidate["projection"]["totals"]["unknown_row_ids"] == []
    assert candidate["projection"]["totals"]["complete_fiscal_profit"] == "83.00"
    assert _read(await db_client.get(_CLOSE_PREVIEW)) == before
    assert _read(await db_client.get(_FILING)) == partial
    save = {**finish, "preview_token": candidate["preview_token"], "reason": "Finish fiscal review"}
    completed = _read(await db_client.put(_FILING, json=save))
    workspace = _read(await db_client.get(_FILING))
    assert completed["version"] == workspace["applied_version"] == 2
    assert workspace["projection"] == candidate["projection"]
    assert _read(await db_client.get(_CLOSE_PREVIEW)) == {
        **before,
        "issues": optional_issues,
        "issue_groups": optional_groups,
    }
    assert await _annual(db_client) == original_annual
    assert _read(await db_client.get(_M10)) == profit_loss
    assert await _vat(db_client) == vat

    sealed = await _close(runtime_session_maker, company, actor, clock[0])
    assert sealed.basis_version == before["basis_version"]
    frozen_path = "/api/v1/book-years/2026/versions/1"
    frozen = _read(await db_client.get(frozen_path))
    assert frozen["worksheet"]["profit_loss"]["profit"] == "88.00"
    assert frozen["worksheet"]["balance_sheet"]["closing_totals"]["assets"] == "1798.00"
    closed = _read(await db_client.get(_FILING))
    assert closed["state"] == "revision_required" and closed["applied_version"] is None
    closed_saved = _read(await db_client.put(
        _FILING, json=await _preview_command(db_client, _request(closed, _amount(_DEDUCTION, "8"))),
    ))
    assert closed_saved["projection"]["totals"]["complete_fiscal_profit"] == "80.00"
    await _reopen_fixture(runtime_session_maker, company)
    reopened = _read(await db_client.get(_FILING))
    assert reopened["state"] == "draft" and reopened["applied_version"] is None
    assert reopened["reference_revision"]["version"] == closed_saved["version"]
    assert reopened["projection"]["totals"]["complete_fiscal_profit"] is None
    reopened_preview = {**before, "latest_version": sealed.version}
    assert _read(await db_client.get(_CLOSE_PREVIEW)) == reopened_preview

    carry = _request(reopened)
    carried_preview = _read(await db_client.post(f"{_FILING}/preview", json=carry))
    assert carried_preview["previous_basis"] == closed_saved["basis"]
    assert carried_preview["changes"] == []
    assert carried_preview["candidate_inputs"] == closed_saved["after_inputs"]
    assert carried_preview["projection"]["totals"]["complete_fiscal_profit"] == "80.00"
    assert carried_preview["projection"]["totals"]["unknown_row_ids"] == []
    assert _read(await db_client.get(_FILING)) == reopened
    assert _read(await db_client.get(_CLOSE_PREVIEW)) == reopened_preview

    reason = "Rechecked the prior filing evidence on the reopened books"
    carried = _read(await db_client.put(_FILING, json={
        **carry, "preview_token": carried_preview["preview_token"], "reason": reason,
    }))
    current = _read(await db_client.get(_FILING))
    assert current["applied_version"] == carried["version"] == closed_saved["version"] + 1
    assert carried["previous_version"] == closed_saved["version"]
    assert carried["basis"] == reopened["basis"] and carried["basis"]["book_version"] is None
    assert carried["before_inputs"] == carried["after_inputs"] == closed_saved["after_inputs"]
    assert carried["changes"] == [] and carried["reason"] == reason
    assert _read(await db_client.get(f"{_HISTORY}/{carried['version']}")) == carried
    assert _read(await db_client.get(f"{_HISTORY}/{closed_saved['version']}")) == closed_saved
    assert _read(await db_client.get(_CLOSE_PREVIEW)) == {
        **reopened_preview,
        "issues": optional_issues,
        "issue_groups": optional_groups,
    }
    no_change = _read(await db_client.post(f"{_FILING}/preview", json=_request(current)), 400)
    assert no_change["detail"]["issues"] == [{"code": "no_change", "row_id": None}]

    next_draft = _request(current, _amount(_DEDUCTION, "6"))
    _read(await db_client.put(_FILING, json=await _preview_command(db_client, next_draft)))
    classified = _read(await db_client.get(_CLOSE_PREVIEW))
    assert _FILING_PENDING not in {issue["code"] for issue in classified["issues"]}
    source_id = unassigned[0]
    removed = _read(await db_client.put(_ALLOCATIONS, json={
        "expected_version": original_annual["allocation_version"],
        "expected_basis": original_annual["basis_version"],
        "reason": "Reopen one expense classification for review",
        "edits": [{"source_id": source_id, "splits": None}],
    }))
    assert removed["unassigned_source_ids"] == [source_id]
    reclassified_workspace = _read(await db_client.get(_FILING))
    assert reclassified_workspace["projection"]["totals"]["complete_fiscal_profit"] == "82.00"
    pending = _read(await db_client.get(_CLOSE_PREVIEW))
    assert pending["ready"] and _FILING_PENDING in {issue["code"] for issue in pending["issues"]}
    assert _read(await db_client.get(frozen_path)) == frozen
    assert _read(await db_client.get(_M10)) == profit_loss
    assert await _vat(db_client) == vat


async def test_close_notice_requires_draft_on_current_edition(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _setup(db_client)
    clean = _read(await db_client.get(_FILING))
    finish = _request(clean, *(
        _assessment(row) for row in clean["projection"]["totals"]["unknown_row_ids"]
    ))
    draft = _read(await db_client.put(
        _FILING, json=await _preview_command(db_client, finish),
    ))
    preview = _read(await db_client.get(_CLOSE_PREVIEW))
    assert not preview["worksheet"]["unassigned_source_ids"]
    assert _FILING_PENDING not in {issue["code"] for issue in preview["issues"]}

    edition = income_tax_catalogue.NL_2026
    alternate_identity = edition.identity.model_copy(update={"version": "test-v2"})
    alternate = replace(edition, identity=alternate_identity)
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (alternate,))
    current = _read(await db_client.get(_FILING))
    assert current["applied_version"] is None
    assert current["reference_revision"]["version"] == draft["version"]
    assert current["projection"]["totals"]["unknown_row_ids"]
    no_carry = _read(await db_client.post(f"{_FILING}/preview", json=_request(current)), 400)
    assert no_carry["detail"]["issues"] == [{"code": "no_change", "row_id": None}]
    preview = _read(await db_client.get(_CLOSE_PREVIEW))
    assert not preview["worksheet"]["unassigned_source_ids"]
    assert {issue["code"] for issue in preview["issues"]} & {
        _FILING_PENDING, "filing_edition_unavailable",
    } == {_FILING_PENDING}


async def test_empty_draft_inputs_preview_validation_and_fiscal_subtotals(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    assert (await db_client.get(_FILING)).status_code == 401
    company_id = UUID((await _setup(db_client))["company_id"])
    clean = _read(await db_client.get(_FILING))
    assert clean["state"] == "draft" and clean["current_version"] == 0
    assert clean["basis"]["book_version"] is clean["applied_version"] is None
    assert clean["previous_closed_revision"] is None
    assert _read(await db_client.get(_HISTORY)) == {
        "book_year": clean["basis"]["book_year"], "current_version": 0, "versions": [],
    }
    assert _read(await db_client.get(f"{_HISTORY}/1"), 404)["detail"]["current_version"] == 0
    assert _rows(clean)[_DEDUCTION]["status"] == "unknown"
    assert _rows(clean)[_DEDUCTION]["amount"] is None
    assert _rows(clean)[_DEDUCTION]["label"] == "Investeringsaftrek"

    unsupported_url = _FILING.replace("2026", "2027")
    unsupported = _read(await db_client.get(unsupported_url))
    assert unsupported["state"] == "unavailable" and unsupported["basis"]["edition"] is None
    assert unsupported["worksheet"]["availability"] == "unavailable_year"
    assert unsupported["worksheet"]["profit_loss"]["profit"] == "0.00"
    assert _rows(unsupported) == {}
    assert _read(await db_client.post(
        f"{unsupported_url}/preview", json=_request(unsupported),
    ), 400)["detail"]["code"] == "edition_unavailable"

    for bad_edits, expected_issue in (
        ([_amount("sales", "5")], "invalid_row"),
        ([_amount("entrepreneur_deductions", "5")], "invalid_row"),
        ([_amount(_DEDUCTION, "-5")], "invalid_sign"),
        ([_amount(_DEDUCTION, "5"), _amount(_DEDUCTION, "6")], "duplicate_row"),
        ([], "no_change"),
    ):
        error = _read(await db_client.post(
            f"{_FILING}/preview", json=_request(clean, *bad_edits),
        ), 400)["detail"]
        assert error["code"] == "invalid_filing" and error["current_version"] == 0
        assert [issue["code"] for issue in error["issues"]] == [expected_issue]

    edits = (
        _amount(_DEDUCTION, "-0.00"), _assessment("private_use"),
        _assessment("investment_recapture", "applicable"),
        _amount("reserve_adjustment", "-3"), _amount("self_employed_deduction", "4"),
    )
    command = _request(clean, *edits)
    preview = _read(await db_client.post(f"{_FILING}/preview", json=command))
    rows = _rows(preview)
    assert rows[_DEDUCTION]["status"] == "confirmed_zero"
    assert rows[_DEDUCTION]["amount"] == rows[_DEDUCTION]["signed_effect"] == "0.00"
    assert rows["private_use"]["status"] == "not_applicable"
    assert rows["private_use"]["amount"] is None
    assert rows["investment_recapture"]["status"] == "unknown"
    assert rows["investment_recapture"]["decision"]["kind"] == "applicable"
    parent = rows["entrepreneur_deductions"]
    assert parent["status"] == "unknown" and parent["known_amount"] == "4.00"
    assert parent["source_references"] == rows["self_employed_deduction"]["source_references"]
    assert preview["projection"]["totals"]["known_adjustments"] == "-7.00"
    assert preview["projection"]["totals"]["complete_fiscal_profit"] is None
    assert "investment_recapture" in preview["projection"]["totals"]["unknown_row_ids"]
    assert "entrepreneur_deductions" not in preview["projection"]["totals"]["unknown_row_ids"]
    assert {item["code"]: item["status"] for item in preview["projection"]["checks"]} == {
        "opening_balance": "incomplete", "closing_balance": "incomplete",
        "equity_reconciliation": "incomplete", "fiscal_inputs": "incomplete",
    }
    first_save = {**command, "preview_token": preview["preview_token"], "reason": "Record inputs"}
    tampered = {**first_save, "edits": [_amount(_DEDUCTION, "8")]}
    error = _read(await db_client.put(_FILING, json=tampered), 409)["detail"]
    assert error["code"] == "preview_conflict" and error["current_basis"] == clean["basis"]
    assert _read(await db_client.get(_FILING)) == clean
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        assert (await session.scalars(select(BookYear))).all() == []
        assert (await session.scalars(select(FilingRevisionRecord))).all() == []

    results = await asyncio.gather(*(db_client.put(_FILING, json=first_save) for _ in range(2)))
    assert sorted(result.status_code for result in results) == [200, 409]
    saved = next(result.json() for result in results if result.status_code == 200)
    conflict = next(result.json()["detail"] for result in results if result.status_code == 409)
    assert saved["version"] == 1 and saved["previous_version"] == 0 and saved["mode"] == "draft"
    assert saved["before_inputs"] == [] and saved["projection"] == preview["projection"]
    assert _read(await db_client.get(f"{_HISTORY}/1")) == saved
    current = _read(await db_client.get(_FILING))
    assert current["applied_version"] == current["current_version"] == 1
    assert conflict["code"] == "version_conflict" and conflict["current_version"] == 1
    assert conflict["current_basis"] == current["basis"]

    finish = [
        _assessment(row) for row in current["projection"]["totals"]["unknown_row_ids"]
    ]
    finish.append({"row_id": _DEDUCTION, "decision": None})
    removed = _read(await db_client.put(
        _FILING, json=await _preview_command(db_client, _request(current, *finish)),
    ))
    assert _rows(removed)[_DEDUCTION]["status"] == "unknown"
    assert removed["before_inputs"] == saved["after_inputs"]
    current = _read(await db_client.get(_FILING))
    final = _read(await db_client.put(
        _FILING, json=await _preview_command(
            db_client, _request(current, _assessment(_DEDUCTION)),
        ),
    ))
    assert final["projection"]["totals"]["unknown_row_ids"] == []
    assert final["projection"]["totals"]["complete_fiscal_profit"] == "-7.00"
    assert _rows(final)["entrepreneur_deductions"]["signed_effect"] == "-4.00"
    assert [row["version"] for row in _read(await db_client.get(_HISTORY))["versions"]] == [3, 2, 1]

    async with admin_session_maker() as session:
        other = Company(name="Other synthetic company", base_currency="EUR", country_code="NL")
        session.add(other)
        await session.flush()
        other_id = other.id
        await session.commit()
    async with runtime_session_maker() as session:
        query = select(FilingRevisionRecord.version)
        assert (await session.scalars(query)).all() == []
        await set_rls_company(session, other_id)
        assert (await session.scalars(query)).all() == []
        await set_rls_company(session, company_id)
        assert sorted((await session.scalars(query)).all()) == [1, 2, 3]
        with pytest.raises(DBAPIError):
            await session.execute(text("UPDATE income_tax_filing_revision SET reason = 'edited'"))


async def test_closed_revise_re_attest_and_original_accounting_and_edition(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    company, actor = UUID(common["company_id"]), UUID(
        _read(await db_client.get("/api/v1/users/me"))["id"],
    )
    open_basis = _read(await db_client.get(_FILING))
    draft_edit = _request(open_basis, _amount(_DEDUCTION, "5"))
    draft = _read(await db_client.put(_FILING, json=await _preview_command(db_client, draft_edit)))
    still_open = _read(await db_client.get(_FILING))
    stale_draft = await _preview_command(db_client, _request(still_open, _amount(_DEDUCTION, "6")))
    book_one = await _close(runtime_session_maker, company, actor, clock[0])
    book_path = "/api/v1/book-years/2026/versions"
    frozen_one = _read(await db_client.get(f"{book_path}/1"))
    vat = await _vat(db_client)
    first_closed = _read(await db_client.get(_FILING))
    assert first_closed["state"] == "revision_required" and first_closed["applied_version"] is None
    assert first_closed["reference_revision"]["version"] == draft["version"] == 1
    assert first_closed["previous_closed_revision"] is None
    assert first_closed["worksheet"] == frozen_one["worksheet"]
    assert first_closed["basis"]["book_version"] == {"id": str(book_one.id), "version": 1}
    assert _rows(first_closed)[_DEDUCTION]["status"] == "unknown"
    stale_error = _read(await db_client.put(_FILING, json=stale_draft), 409)["detail"]
    assert stale_error["code"] == "basis_conflict" and stale_error["current_version"] == 1
    assert stale_error["current_basis"] == first_closed["basis"]

    closed_edit = _request(first_closed)
    closed_preview = _read(await db_client.post(f"{_FILING}/preview", json=closed_edit))
    assert closed_preview["changes"] == []
    assert closed_preview["candidate_inputs"] == draft["after_inputs"]
    assert _rows(closed_preview)[_DEDUCTION]["signed_effect"] == "-5.00"
    assert closed_preview["projection"]["totals"]["indicative_fiscal_profit"] == "83.00"
    saved_five = _read(await db_client.put(_FILING, json={
        **closed_edit, "preview_token": closed_preview["preview_token"],
        "reason": "First close review",
    }))
    assert saved_five["previous_basis"] == draft["basis"]
    assert saved_five["version"] == 2 and saved_five["actor_id"] == str(actor)
    assert datetime.fromisoformat(saved_five["saved_at"]).utcoffset() == timedelta(0)
    assert saved_five["worksheet"] == frozen_one["worksheet"]
    assert _read(await db_client.get(f"{_HISTORY}/2")) == saved_five

    five = _read(await db_client.get(_FILING))
    assert five["state"] == "revised" and five["applied_version"] == 2
    eight_edit = _request(five, _amount(_DEDUCTION, "8.00"))
    eight_save = await _preview_command(db_client, eight_edit)
    responses = await asyncio.gather(*(db_client.put(_FILING, json=eight_save) for _ in range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    saved_eight = next(response.json() for response in responses if response.status_code == 200)
    error = next(response.json()["detail"] for response in responses if response.status_code == 409)
    assert error["code"] == "version_conflict" and error["current_version"] == 3
    assert error["current_basis"] == five["basis"]
    assert saved_eight["before_inputs"] == saved_five["after_inputs"]
    changed, = saved_eight["changes"]
    assert changed["before"]["amount"] == "5.00" and changed["after"]["amount"] == "8.00"
    assert changed["before"]["source_reference"] == changed["after"]["source_reference"]
    assert saved_eight["reason"] == eight_save["reason"]
    assert saved_eight["projection"]["totals"]["indicative_fiscal_profit"] == "80.00"
    assert _read(await db_client.get(f"{book_path}/1")) == frozen_one
    assert await _vat(db_client) == vat

    eight = _read(await db_client.get(_FILING))
    stale_closed = await _preview_command(db_client, _request(eight, _amount(_DEDUCTION, "9")))
    await _reopen_fixture(runtime_session_maker, company)
    book_two = await _close(runtime_session_maker, company, actor, clock[0] + timedelta(days=1))
    assert book_two.basis_version == book_one.basis_version and book_two.id != book_one.id
    pending = _read(await db_client.get(_FILING))
    assert pending["state"] == "pending_basis_review" and pending["current_version"] == 3
    assert pending["reference_revision"]["version"] == 3 and pending["applied_version"] is None
    assert pending["previous_closed_revision"] is None
    assert pending["reference_revision"]["basis"] == saved_eight["basis"]
    assert pending["basis"]["basis_version"] != eight["basis"]["basis_version"]
    conflict = _read(await db_client.put(_FILING, json=stale_closed), 409)["detail"]
    assert conflict == {
        "code": "basis_conflict", "current_version": 3,
        "current_basis": pending["basis"], "issues": [],
    }
    unchanged = _request(pending)
    unchanged_preview = _read(await db_client.post(f"{_FILING}/preview", json=unchanged))
    assert unchanged_preview["previous_closed_revision"] is None
    assert unchanged_preview["previous_basis"] == saved_eight["basis"]
    reattested = _read(await db_client.put(_FILING, json={
        **unchanged, "preview_token": unchanged_preview["preview_token"],
        "reason": "New book basis",
    }))
    assert reattested["version"] == 4 and reattested["previous_version"] == 3
    assert reattested["previous_closed_revision"] is None
    assert reattested["changes"] == []
    assert reattested["before_inputs"] == reattested["after_inputs"] == saved_eight["after_inputs"]
    assert reattested["previous_basis"]["book_version"]["id"] == str(book_one.id)
    assert reattested["basis"]["book_version"]["id"] == str(book_two.id)
    assert _read(await db_client.get(f"{_HISTORY}/3")) == saved_eight

    # Correct the real business fixture and install a new edition before the next simulated close.
    await _reopen_fixture(runtime_session_maker, company)
    old_edition = income_tax_catalogue.NL_2026
    new_edition = replace(
        old_edition,
        identity=old_edition.identity.model_copy(update={"version": "nl-2026-v2-test"}),
        rows=tuple(row.model_copy(update={"label": "Synthetic later label"})
                   if row.id == _DEDUCTION else row for row in old_edition.rows),
    )
    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", (new_edition,))
    supplier = common["supplier"]
    fields = {key: supplier[key] for key in (
        "category_id", "vat_treatment_id", "vat_rate_id", "vat_amount",
    )}
    _read(await db_client.put(f"/api/v1/expenses/{supplier['id']}", json={
        **fields, "expense_date": supplier["expense_date"], "net_amount": "40.00",
    }))
    sheet = await _book(db_client)
    edits = [
        _edit("capital", "closing", "1758", "SYNTH-CORRECTED-EQUITY"),
        _edit("trade_creditors", "closing", "40", supplier["id"]),
    ]
    _read(await db_client.put("/api/v1/reports/income-tax/2026/book-supplements", json=_command(
        sheet, edits,
    )))
    book_three = await _close(runtime_session_maker, company, actor, clock[0] + timedelta(days=2))
    updated = _read(await db_client.get(_FILING))
    assert updated["state"] == "pending_basis_review" and updated["applied_version"] is None
    assert updated["basis"]["book_version"]["id"] == str(book_three.id)
    updated_sheet = updated["worksheet"]["balance_sheet"]
    assert updated_sheet["closing_totals"]["liabilities"] == "40.00"
    assert updated_sheet["closing_totals"]["equity"] == "1758.00"
    assert updated_sheet["closing_totals"]["assets"] == "1798.00"
    assert updated_sheet["equity_check"]["book_profit"] == "78.00"
    new_rules = _read(await db_client.post(f"{_FILING}/preview", json=_request(updated)))
    assert new_rules["candidate_inputs"] == [] and new_rules["changes"][0]["after"] is None
    assert _rows(new_rules)[_DEDUCTION]["label"] == "Synthetic later label"
    assert _read(await db_client.get(f"{_HISTORY}/3")) == saved_eight
    assert _rows(saved_eight)[_DEDUCTION]["label"] == "Investeringsaftrek"
    assert _read(await db_client.get(f"{book_path}/1")) == frozen_one

    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic registered country change", "base_currency": "EUR", "country_code": "US",
    }))
    assert _read(await db_client.get(_FILING))["basis"]["edition"] == updated["basis"]["edition"]
    assert _read(await db_client.get(f"{_HISTORY}/2")) == saved_five
    assert _read(await db_client.get(f"{_HISTORY}/1")) == draft
    unsupported = _read(await db_client.get(_FILING.replace("2026", "2027")))
    assert unsupported["state"] == "unavailable"
    assert unsupported["worksheet"]["availability"] == "unsupported_country"
    timeline = _read(await db_client.get(_HISTORY))
    assert [row["version"] for row in timeline["versions"]] == [4, 3, 2, 1]


async def test_reopened_draft_keeps_distinct_closed_reference_on_reclose(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = await _complete_common(db_client)
    company = UUID(common["company_id"])
    actor = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    book_path = "/api/v1/book-years/2026/versions"
    book_one = await _close(runtime_session_maker, company, actor, clock[0])
    frozen_one = _read(await db_client.get(f"{book_path}/1"))
    vat = await _vat(db_client)
    closed = _read(await db_client.get(_FILING))
    filed = _read(await db_client.put(_FILING, json=await _preview_command(
        db_client, _request(closed, _amount(_DEDUCTION, "8")),
    )))
    assert filed["version"] == 1 and filed["basis"]["book_version"]["id"] == str(book_one.id)
    assert _rows(filed)[_DEDUCTION]["amount"] == "8.00"
    closed_reference, = _read(await db_client.get(_HISTORY))["versions"]

    await _reopen_fixture(runtime_session_maker, company)
    reopened = _read(await db_client.get(_FILING))
    assert reopened["state"] == "draft" and reopened["previous_closed_revision"] is None
    enriched_amount = _amount(_DEDUCTION, "9")
    enriched_amount["decision"]["source_reference"] = "Synthetic evidence from the reopened year"
    draft = _read(await db_client.put(_FILING, json=await _preview_command(
        db_client, _request(reopened, enriched_amount),
    )))
    assert draft["version"] == 2 and draft["basis"]["book_version"] is None
    assert draft["previous_closed_revision"] is None

    book_two = await _close(runtime_session_maker, company, actor, clock[0] + timedelta(days=1))
    frozen_two = _read(await db_client.get(f"{book_path}/2"))
    pending = _read(await db_client.get(_FILING))
    assert pending["state"] == "pending_basis_review" and pending["applied_version"] is None
    assert pending["current_version"] == pending["reference_revision"]["version"] == 2
    assert pending["reference_revision"]["basis"] == draft["basis"]
    assert pending["previous_closed_revision"] == closed_reference
    assert pending["basis"]["book_version"] == {"id": str(book_two.id), "version": 2}
    assert _rows(pending)[_DEDUCTION]["status"] == "unknown"

    no_edit = _request(pending)
    preview = _read(await db_client.post(f"{_FILING}/preview", json=no_edit))
    assert preview["expected_version"] == 2 and preview["previous_basis"] == draft["basis"]
    assert preview["previous_closed_revision"] == closed_reference
    assert preview["previous_closed_revision"]["basis"]["edition"] == filed["basis"]["edition"]
    assert preview["previous_closed_revision"]["basis"]["book_version"] == {
        "id": str(book_one.id), "version": 1,
    }
    assert preview["changes"] == [] and preview["candidate_inputs"] == draft["after_inputs"]
    assert _rows(preview)[_DEDUCTION]["amount"] == "9.00"
    assert _read(await db_client.get(_FILING)) == pending

    save = {**no_edit, "preview_token": preview["preview_token"], "reason": "Review the new book"}
    results = await asyncio.gather(*(db_client.put(_FILING, json=save) for _ in range(2)))
    assert sorted(result.status_code for result in results) == [200, 409]
    saved = next(result.json() for result in results if result.status_code == 200)
    conflict = next(result.json() for result in results if result.status_code == 409)
    assert conflict["detail"]["code"] == "version_conflict"
    assert conflict["detail"]["current_version"] == saved["version"] == 3
    assert _read(await db_client.put(_FILING, json=save), 409) == conflict
    assert saved["basis"]["book_version"]["id"] == str(book_two.id)
    assert saved["previous_version"] == 2 and saved["previous_basis"] == draft["basis"]
    assert saved["before_inputs"] == saved["after_inputs"] == draft["after_inputs"]
    assert saved["previous_closed_revision"] == closed_reference
    revised = _read(await db_client.get(_FILING))
    assert revised["state"] == "revised" and revised["applied_version"] == 3
    assert revised["previous_closed_revision"] is None
    assert _read(await db_client.get(f"{_HISTORY}/3")) == saved
    assert _read(await db_client.get(f"{_HISTORY}/1")) == filed
    assert [row["version"] for row in _read(await db_client.get(_HISTORY))["versions"]] == [3, 2, 1]
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        stored = await session.scalar(select(FilingRevisionRecord.snapshot).where(
            FilingRevisionRecord.version == saved["version"],
        ))
        assert stored is not None and stored["previous_closed_revision"] == closed_reference

    await _reopen_fixture(runtime_session_maker, company)
    later_open = _read(await db_client.get(_FILING))
    carry = _request(later_open)
    later_draft = _read(await db_client.put(_FILING, json=await _preview_command(db_client, carry)))
    assert later_draft["changes"] == [] and later_draft["after_inputs"] == saved["after_inputs"]
    await _close(runtime_session_maker, company, actor, clock[0] + timedelta(days=2))
    later_pending = _read(await db_client.get(_FILING))
    assert later_pending["state"] == "pending_basis_review"
    assert later_pending["applied_version"] is None
    assert later_pending["reference_revision"]["version"] == 4
    assert later_pending["previous_closed_revision"]["version"] == 3

    # Simulate the prior snapshot shape through the same append-only save path.
    dump_snapshot = filing._SavedSnapshot.model_dump

    def legacy_snapshot(snapshot: filing._SavedSnapshot, **kwargs: object) -> dict:
        result = dump_snapshot(snapshot, **kwargs)
        del result["previous_closed_revision"]
        return result

    with monkeypatch.context() as legacy:
        legacy.setattr(filing._SavedSnapshot, "model_dump", legacy_snapshot)
        later_saved = _read(await db_client.put(_FILING, json=await _preview_command(
            db_client, _request(later_pending),
        )))
    assert later_saved["previous_closed_revision"]["version"] == 3
    assert later_saved["previous_version"] == later_draft["version"] == 4
    assert later_saved["changes"] == []
    assert later_saved["after_inputs"] == later_draft["after_inputs"]
    assert _read(await db_client.get(f"{_HISTORY}/5")) == later_saved
    assert _read(await db_client.get(f"{book_path}/1")) == frozen_one
    assert _read(await db_client.get(f"{book_path}/2")) == frozen_two
    assert await _vat(db_client) == vat

    monkeypatch.setattr(income_tax_catalogue, "EDITION_REGISTRY", ())
    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic registered country change", "base_currency": "EUR", "country_code": "US",
    }))
    assert _read(await db_client.get(f"{_HISTORY}/5")) == later_saved
    assert _read(await db_client.get(f"{_HISTORY}/3")) == saved
    assert _read(await db_client.get(f"{_HISTORY}/1")) == filed


async def test_unavailable_reclose_keeps_draft_and_original_closed_reference(
    db_client: AsyncClient,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    clock: list[datetime],
) -> None:
    common = await _complete_common(db_client)
    company = UUID(common["company_id"])
    actor = UUID(_read(await db_client.get("/api/v1/users/me"))["id"])
    book_path = "/api/v1/book-years/2026/versions"
    book_one = await _close(runtime_session_maker, company, actor, clock[0])
    frozen_one = _read(await db_client.get(f"{book_path}/1"))
    first_closed = _read(await db_client.get(_FILING))
    filed = _read(await db_client.put(_FILING, json=await _preview_command(
        db_client, _request(first_closed, _amount(_DEDUCTION, "5")),
    )))
    assert _rows(filed)[_DEDUCTION]["amount"] == "5.00"

    await _reopen_fixture(runtime_session_maker, company)
    reopened = _read(await db_client.get(_FILING))
    draft_command = await _preview_command(db_client, _request(reopened, _amount(_DEDUCTION, "8")))
    draft = _read(await db_client.put(_FILING, json=draft_command))
    assert _rows(draft)[_DEDUCTION]["amount"] == "8.00"
    history = _read(await db_client.get(_HISTORY))
    draft_reference, closed_reference = history["versions"]
    assert draft_reference["version"] == 2 and closed_reference["version"] == 1

    _read(await db_client.put("/api/v1/company", json={
        "name": "Synthetic registered country change", "base_currency": "EUR", "country_code": "US",
    }))
    book_two = await _close(runtime_session_maker, company, actor, clock[0] + timedelta(days=1))
    frozen_two = _read(await db_client.get(f"{book_path}/2"))
    unavailable = _read(await db_client.get(_FILING))
    assert unavailable["state"] == "unavailable" and unavailable["applied_version"] is None
    assert unavailable["worksheet"]["availability"] == "unsupported_country"
    assert unavailable["worksheet"]["country_code"] == "US"
    assert unavailable["basis"]["book_version"] == {"id": str(book_two.id), "version": 2}
    assert unavailable["basis"]["edition"] is None and _rows(unavailable) == {}
    assert unavailable["current_version"] == 2
    assert unavailable["reference_revision"] == draft_reference
    assert unavailable["previous_closed_revision"] == closed_reference
    assert closed_reference["basis"]["edition"] == first_closed["basis"]["edition"]
    assert closed_reference["basis"]["edition"]["country_code"] == "NL"
    assert closed_reference["basis"]["book_version"] == {"id": str(book_one.id), "version": 1}

    revised_command = _request(unavailable, _amount(_DEDUCTION, "9"))
    preview_error = _read(await db_client.post(f"{_FILING}/preview", json=revised_command), 400)
    assert preview_error["detail"]["code"] == "edition_unavailable"
    save_error = _read(await db_client.put(_FILING, json={
        **revised_command, "preview_token": draft_command["preview_token"], "reason": "Edit test",
    }), 400)
    assert save_error == preview_error
    assert _read(await db_client.get(_FILING)) == unavailable
    assert _read(await db_client.get(_HISTORY)) == history
    assert _read(await db_client.get(f"{_HISTORY}/1")) == filed
    assert _read(await db_client.get(f"{_HISTORY}/2")) == draft
    assert _read(await db_client.get(f"{book_path}/1")) == frozen_one
    assert _read(await db_client.get(f"{book_path}/2")) == frozen_two
