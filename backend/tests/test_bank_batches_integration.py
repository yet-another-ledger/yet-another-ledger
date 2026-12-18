"""Classify posted bank rows with immutable, replayable batches over actual RLS."""

import asyncio
from dataclasses import replace
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.exc import DBAPIError, IntegrityError
from test_bank_posting_integration import (
    ALPHA,
    FEB,
    JAN,
    JAN_ROW,
    Movement,
    Statement,
    _camt,
    _get,
    _new_import,
    _ready,
    _source,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _setup
from test_m12_credit_integration import _issued_standard
from test_m12_refund_integration import _pay

from jai.config import get_settings
from jai.db import set_rls_company
from jai.models.bank_batches import BankBatchCommandRecord, BankBatchItemRecord
from jai.models.bank_owner import BankClassificationRevision
from jai.models.book_year import BookCloseVersionRecord, BookYear
from jai.models.company import Company
from jai.models.user import User
from jai.services import book_guard
from jai.services.reporting import book_balance

pytestmark = pytest.mark.integration
REVIEW = "/api/v1/bank/review"
BATCHES = "/api/v1/bank/batches"


async def _post_rows(client: AsyncClient, source: str, rows: tuple[Movement, ...], period=JAN):
    statement = Statement(source, ALPHA, period, rows[0].before, rows)
    path = await _new_import(client, "xml", _camt(statement))
    return await _ready(client, path)


async def _selection(client: AsyncClient, *rows: dict) -> dict:
    response = await client.post(f"{REVIEW}/selection", json={"selection": {
        "kind": "explicit", "entries": [
            {"entry_id": row["id"], "version": row["batch_version"]} for row in rows
        ],
    }})
    assert response.status_code == 200, response.text
    return response.json()


def _plan(snapshot: dict, **fields) -> dict:
    return {"selection_token": snapshot["token"], "action": "classify_only",
            "classification": "BUSINESS_PAYMENT", "purpose_verified": True,
            "reason": "Synthetic purposes verified", **fields}


async def _preview(client: AsyncClient, plan: dict) -> dict:
    response = await client.post(f"{BATCHES}/preview", json=plan)
    assert response.status_code == 200, response.text
    return response.json()


def _command(plan: dict, preview: dict) -> dict:
    return {"command_id": str(uuid4()), "digest": preview["digest"], "plan": plan}


async def _set_synthetic_close(session, company: UUID, actor: UUID, year: int, preview: dict):
    identity = book_balance.identify_book_year(company, year)
    await book_balance.ensure_book_year(session, identity, "EUR")
    worksheet = preview["worksheet"]
    session.add(BookCloseVersionRecord(
        company_id=company, book_year_id=identity.id, version=1, id=uuid4(), actor_id=actor,
        closed_at=book_guard.current_time(), country_code="NL",
        availability=worksheet["availability"], availability_key=worksheet["availability_key"],
        edition_version=worksheet["edition"]["version"] if worksheet["edition"] else None,
        basis_version=preview["basis_version"],
        payload={"worksheet": worksheet},
    ))
    await session.flush()
    await session.execute(update(BookYear).where(BookYear.id == identity.id).values(
        active_close_version=1, close_version_counter=1,
    ))


async def test_scope_snapshot_includes_exceptions_and_freezes_new_imports(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    company = UUID((await _setup(db_client))["company_id"])
    source = await _source(db_client, ALPHA, 100)
    rows = []
    running = 100
    for index in range(120):
        amount = index + 1
        description = "VAT Belastingdienst" if index < 8 else f"Synthetic purchase {index}"
        rows.append(replace(JAN_ROW, ref=f"movement-{index}", amount=amount,
                            before=running, description=description))
        running += amount
    await _post_rows(db_client, "January group", tuple(rows))
    filters = {"year": 2026, "source_id": source, "page_size": 5}
    response = await db_client.post(f"{REVIEW}/search", json=filters)
    state = response.json()
    assert state["total"] == 120
    assert state["batch_eligible_count"] == 112
    selection = {"kind": "scope", "filters": {**filters, "page": 2},
                 "scope_version": state["batch_scope_version"]}
    snapshot = (await db_client.post(f"{REVIEW}/selection", json={"selection": selection})).json()
    assert snapshot["matching_count"] == 120
    assert len(snapshot["entry_ids"]) == 112
    all_preview = await _preview(db_client, _plan(snapshot))
    assert (all_preview["included"], all_preview["skipped"]) == (112, 8)
    plan = _plan(snapshot, exclusions=[snapshot["entry_ids"][0]])
    preview = await _preview(db_client, plan)
    assert (preview["included"], preview["skipped"]) == (111, 8)
    assert sum("tax_indicator" in item["reasons"] for item in preview["items"]) == 8
    assert preview["totals"][0]["outgoing"] == "0.00"
    assert Decimal(preview["totals"][0]["incoming"]) == sum(
        Decimal(item["amount"]) for item in preview["items"] if not item["reasons"]
    )

    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        assert not list(await session.scalars(select(BankBatchCommandRecord)))
        assert not list(await session.scalars(select(BankClassificationRevision)))

    new = replace(JAN_ROW, ref="feb-new", booking=FEB[0], activity=FEB[0], value=FEB[0],
                  before=running, description="New activity")
    await _post_rows(db_client, "February group", (new,), FEB)
    new_scope = await db_client.post(f"{REVIEW}/search", json={
        "booking_from": FEB[0], "booking_to": FEB[1],
    })
    assert new_scope.status_code == 200, new_scope.text
    new_row, = new_scope.json()["items"]
    stale = await db_client.post(BATCHES, json=_command(plan, preview))
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"] == {
        "code": "BANK_BATCH_PREVIEW_STALE",
        "changes": [{"entry_id": new_row["id"], "reasons": ["scope_changed"]}],
        "resolution": "refresh_preview",
    }
    assert (await _get(db_client, f"{REVIEW}?view=classified"))["items"] == []
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        assert not list(await session.scalars(select(BankBatchCommandRecord)))
        assert not list(await session.scalars(select(BankClassificationRevision)))

    # Refresh the intended January scope after the concurrent February import.
    refreshed_filters = {**filters, "booking_from": JAN[0], "booking_to": JAN[1]}
    refreshed = await db_client.post(f"{REVIEW}/search", json=refreshed_filters)
    assert refreshed.is_success, refreshed.text
    refreshed_scope = {
        "kind": "scope", "filters": {**refreshed_filters, "page": 2},
        "scope_version": refreshed.json()["batch_scope_version"],
    }
    fresh = await db_client.post(f"{REVIEW}/selection", json={"selection": refreshed_scope})
    assert fresh.is_success, fresh.text
    assert set(fresh.json()["entry_ids"]) == set(snapshot["entry_ids"])
    fresh_plan = _plan(fresh.json())
    fresh_preview = await _preview(db_client, fresh_plan)
    assert (fresh_preview["included"], fresh_preview["skipped"]) == (112, 8)
    commit = _command(fresh_plan, fresh_preview)
    confirmed = await db_client.post(BATCHES, json=commit)
    assert confirmed.is_success, confirmed.text
    receipt = confirmed.json()
    assert {item["entry_id"] for item in receipt["items"]} == set(snapshot["entry_ids"])
    assert (await db_client.post(BATCHES, json=commit)).json() == receipt
    assert (await _get(db_client, BATCHES))["total"] == 1

    changed = snapshot["entry_ids"][0]
    changed_path = f"/api/v1/bank/entries/{changed}/classification"
    edit = await db_client.put(changed_path, json={
        "expected_version": 1, "classification": "PLATFORM_SETTLEMENT",
        "reason": "Synthetic processor statement subsequently received",
    })
    assert edit.is_success, edit.text
    correction = {
        "action": "correct", "original_batch_id": receipt["id"],
        "reason": "Correct the still unchanged decisions",
    }
    inverse = await _preview(db_client, correction)
    assert (inverse["included"], inverse["skipped"]) == (111, 1)
    excluded = next(item for item in inverse["items"] if item["entry_id"] == changed)
    assert excluded["reasons"] == ["decision_changed"]
    corrected = await db_client.post(BATCHES, json=_command(correction, inverse))
    assert corrected.is_success, corrected.text
    classified = await _get(db_client, f"{REVIEW}?view=classified")
    assert [(row["id"], row["classification"]) for row in classified["items"]] == [
        (changed, "PLATFORM_SETTLEMENT"),
    ]


async def test_scope_reports_later_plan_exclusion_changes_but_ignores_initial_exclusions(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    company = UUID((await _setup(db_client))["company_id"])
    await _source(db_client, ALPHA, 100)
    rows = (JAN_ROW, replace(JAN_ROW, ref="excluded", amount=-7, before=120,
                            description="Independent office charge"))
    await _post_rows(db_client, "Synthetic scope exclusions", rows)
    state = await _get(db_client, REVIEW)
    kept, excluded = state["items"]
    scope = {"kind": "scope", "filters": {}, "scope_version": state["batch_scope_version"]}

    async def scoped_plan(*, exclude_at_selection: bool) -> dict:
        selection = {**scope, "exclusions": [excluded["id"]] if exclude_at_selection else []}
        response = await db_client.post(f"{REVIEW}/selection", json={"selection": selection})
        assert response.status_code == 200, response.text
        return _plan(response.json(), exclusions=[] if exclude_at_selection else [excluded["id"]])

    initial_plan = await scoped_plan(exclude_at_selection=True)
    later_plan = await scoped_plan(exclude_at_selection=False)
    initial_preview = await _preview(db_client, initial_plan)
    later_preview = await _preview(db_client, later_plan)
    assert [item["entry_id"] for item in initial_preview["items"]] == [kept["id"]]
    assert later_preview["items"] == initial_preview["items"]

    independent_plan = _plan(await _selection(db_client, excluded))
    decision = await db_client.post(
        BATCHES, json=_command(independent_plan, await _preview(db_client, independent_plan)),
    )
    assert decision.status_code == 200, decision.text

    stale = await db_client.post(BATCHES, json=_command(later_plan, later_preview))
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["changes"] == [
        {"entry_id": excluded["id"], "reasons": ["already_classified"]},
    ]
    assert (await _preview(db_client, initial_plan)) == initial_preview
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        assert [str(row.entry_id) for row in await session.scalars(
            select(BankClassificationRevision),
        )] == [excluded["id"]]


async def test_classify_preserves_link_and_replays_after_close(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    setup = await _setup(db_client)
    company = UUID(setup["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    invoice = await _issued_standard(db_client, setup["rates"]["NL standard (21%)"]["id"])
    payment = (await _pay(db_client, invoice["id"], "120"))["items"][0]
    await _source(db_client, ALPHA, 0)
    rows = (
        replace(JAN_ROW, ref="receipt", amount=120, before=0,
                description=f"Payment {invoice['invoice_number']}"),
        replace(JAN_ROW, ref="ordinary-debit", amount=-7, before=120, description="Office charge"),
    )
    await _post_rows(db_client, "Two directions", rows)
    inbound = (await _get(db_client, f"{REVIEW}?direction=inflow"))["items"][0]
    path = f"/api/v1/bank/entries/{inbound['id']}/links"
    linked = await db_client.post(path, json={
        "expected_version": 0, "reason": "Verified source",
        "targets": [{"kind": "PAYMENT", "id": payment["id"]}],
    })
    assert linked.status_code == 200, linked.text
    rows_read = (await _get(db_client, REVIEW))["items"]
    plan = _plan(await _selection(db_client, *rows_read))
    preview = await _preview(db_client, plan)
    assert (preview["included"], preview["skipped"]) == (2, 0), preview
    assert preview["totals"] == [{
        "source_id": inbound["source_id"], "incoming": "120.00", "outgoing": "-7.00",
    }]
    command = _command(plan, preview)
    substitutions = [
        {"classification": "OWNER_CONTRIBUTION"}, {"purpose_verified": False},
        {"purpose_verified": 1}, {"targets": []}, {"action": "confirm_matches"},
    ]
    for override in substitutions:
        invalid = await db_client.post(BATCHES, json={**command, "plan": {**plan, **override}})
        assert invalid.status_code == 422, invalid.text
    missing = {key: value for key, value in plan.items() if key != "purpose_verified"}
    assert (await db_client.post(BATCHES, json={**command, "plan": missing})).status_code == 422
    substituted = await db_client.post(BATCHES, json={**command, "plan": {
        **plan, "reason": "A different reason",
    }})
    assert substituted.status_code == 409, substituted.text
    assert substituted.json()["detail"]["code"] == "BANK_BATCH_PREVIEW_STALE"
    replies = await asyncio.gather(*(db_client.post(BATCHES, json=command) for _ in range(2)))
    assert all(reply.status_code == 200 for reply in replies), [reply.text for reply in replies]
    receipt = replies[0].json()
    assert replies[1].json() == receipt
    assert receipt["remaining_unclassified"] == 0
    assert receipt["actor_id"] == str(actor)
    assert await _get(db_client, path) == linked.json()
    assert await _get(db_client, f"{BATCHES}/{receipt['id']}") == receipt
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        items = list(await session.scalars(select(BankBatchItemRecord)))
        assert {str(item.entry_id) for item in items} == {row["id"] for row in rows_read}
        assert {item.classification_version for item in items} == {1}
        decisions = list(await session.scalars(select(BankClassificationRevision)))
        assert {row.reason for row in decisions} == {receipt["reason"]}
    close_preview = await _get(db_client, "/api/v1/book-years/2026/preview")
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company)
        await _set_synthetic_close(session, company, actor, 2026, close_preview)
        await session.commit()
    assert (await db_client.post(BATCHES, json=command)).json() == receipt
    reused = await db_client.post(BATCHES, json={**command, "plan": {**plan, "reason": "Reused"}})
    assert reused.status_code == 409
    assert reused.json()["detail"]["code"] == "BANK_BATCH_COMMAND_REUSED"


async def test_competing_classification_and_last_row_failure_are_atomic(
    db_client: AsyncClient, statement_storage, runtime_session_maker, admin_session_maker,
):
    company = UUID((await _setup(db_client))["company_id"])
    await _source(db_client, ALPHA, 100)
    debit = replace(JAN_ROW, ref="debit", amount=-7, before=120, description="Office charge")
    await _post_rows(db_client, "Synthetic atomicity", (JAN_ROW, debit))
    rows = (await _get(db_client, REVIEW))["items"]
    plan = _plan(await _selection(db_client, *rows))
    preview = await _preview(db_client, plan)
    command = _command(plan, preview)
    # Force the second history INSERT to fail after the first row was written.
    async with admin_session_maker() as session:
        await session.execute(text(f"""
            CREATE FUNCTION synthetic_fail_last_bank_classification() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.entry_id = '{UUID(rows[-1]['id'])}' THEN
                    RAISE EXCEPTION 'synthetic last row failure';
                END IF;
                RETURN NEW;
            END $$
        """))
        await session.execute(text("""
            CREATE TRIGGER synthetic_bank_classification_failure
            BEFORE INSERT ON bank_classification_revision FOR EACH ROW
            EXECUTE FUNCTION synthetic_fail_last_bank_classification()
        """))
        await session.commit()
    with pytest.raises(DBAPIError, match="synthetic last row failure"):
        await db_client.post(BATCHES, json=command)
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        assert not list(await session.scalars(select(BankClassificationRevision)))
        assert not list(await session.scalars(select(BankBatchCommandRecord)))
        assert not list(await session.scalars(select(BankBatchItemRecord)))
    async with admin_session_maker() as session:
        await session.execute(text(
            "DROP TRIGGER synthetic_bank_classification_failure ON bank_classification_revision",
        ))
        await session.commit()

    async with runtime_session_maker() as writer, asyncio.TaskGroup() as tasks:
        await book_guard.begin_write(writer, company)
        stale = tasks.create_task(db_client.post(BATCHES, json=command))
        await _wait_for_company_lock(writer)
        writer.add(BankClassificationRevision(
            company_id=company, entry_id=UUID(rows[-1]["id"]), version=1,
            classification="BUSINESS_PAYMENT", action="CLASSIFY",
            actor_id=UUID((await _get(db_client, "/api/v1/users/me"))["id"]),
            reason="Concurrent synthetic classification", changed_at=book_guard.current_time(),
        ))
        await writer.commit()
    assert stale.result().status_code == 409, stale.result().text
    assert stale.result().json()["detail"]["changes"][0]["entry_id"] == rows[-1]["id"]
    classified = (await _get(db_client, f"{REVIEW}?view=classified"))["items"]
    assert [row["id"] for row in classified] == [rows[-1]["id"]]


async def _wait_for_company_lock(session):
    async with asyncio.timeout(10):
        while not await session.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted
                AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
            )
        """)):  # noqa: ASYNC110
            await asyncio.sleep(.01)


@pytest.mark.parametrize("concurrent_decisions", [False, True])
async def test_close_in_another_batch_year_wins_without_partial_writes(
    db_client: AsyncClient, statement_storage, runtime_session_maker, concurrent_decisions,
):
    company = UUID((await _setup(db_client))["company_id"])
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    await _source(db_client, ALPHA, 100)
    await _post_rows(db_client, "January 2026", (
        JAN_ROW, replace(JAN_ROW, ref="changed", before=120, amount=40),
    ))
    later = "2027-01-03"
    await _post_rows(db_client, "January 2027", (
        replace(JAN_ROW, ref="next", before=160, booking=later, value=later, activity=later),
    ), ("2027-01-01", "2027-01-31"))
    filters = {"classification": "UNCLASSIFIED"}
    state = (await db_client.post(f"{REVIEW}/search", json=filters)).json()
    closed_row, open_row, untouched = state["items"]
    assert closed_row["booking_date"] == later
    snapshot = (await db_client.post(f"{REVIEW}/selection", json={"selection": {
        "kind": "scope", "filters": filters, "scope_version": state["batch_scope_version"],
    }})).json()
    plan = _plan(snapshot)
    before = await _preview(db_client, plan)
    assert before["included"] == 3, before
    blank = await _get(db_client, "/api/v1/book-years/2027/preview")
    async with runtime_session_maker() as closing, asyncio.TaskGroup() as tasks:
        await book_guard.begin_write(closing, company)
        stale = tasks.create_task(db_client.post(BATCHES, json=_command(plan, before)))
        await _wait_for_company_lock(closing)
        if concurrent_decisions:
            closing.add_all([
                BankClassificationRevision(
                    company_id=company, entry_id=UUID(row["id"]), version=1,
                    classification="BUSINESS_PAYMENT", action="CLASSIFY",
                    actor_id=actor, reason="Concurrent synthetic classification",
                    changed_at=book_guard.current_time(),
                )
                for row in (closed_row, open_row)
            ])
        await _set_synthetic_close(closing, company, actor, 2027, blank)
        await closing.commit()
    assert stale.result().status_code == 409, stale.result().text
    detail = stale.result().json()["detail"]
    assert detail["code"] == "BOOK_YEAR_CLOSED"
    assert detail["affected_years"] == [2027]
    assert detail["resolution"] == {"kind": "reopen_book_year", "year": 2027}
    changes = {change["entry_id"]: set(change["reasons"]) for change in detail["changes"]}
    assert changes == ({
        closed_row["id"]: {"scope_changed", "closed_year"},
        open_row["id"]: {"scope_changed"},
    } if concurrent_decisions else {closed_row["id"]: {"closed_year"}})
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        assert not list(await session.scalars(select(BankBatchCommandRecord)))
        assert not list(await session.scalars(select(BankBatchItemRecord)))
        revisions = list(await session.scalars(select(BankClassificationRevision)))
        assert all(revision.version == 1 for revision in revisions)
        assert {str(revision.entry_id) for revision in revisions} == (
            {closed_row["id"], open_row["id"]} if concurrent_decisions else set()
        )
        assert untouched["id"] not in changes


async def test_crafted_risk_lists_and_empty_previews(db_client: AsyncClient, statement_storage):
    await _setup(db_client)
    await _source(db_client, ALPHA, 100)
    risky = replace(JAN_ROW, description="Private test transfer", detail_count=2)
    zero = replace(JAN_ROW, ref="zero-no-op", amount=0, before=120)
    await _post_rows(db_client, "Synthetic risky group", (risky, zero))
    rows = (await _get(db_client, REVIEW))["items"]
    assert not any(row["batch_classifiable"] for row in rows)
    snapshot = await _selection(db_client, *rows)
    plan = _plan(snapshot)
    preview = await _preview(db_client, plan)
    assert (preview["included"], preview["skipped"], preview["digest"]) == (0, 2, None)
    assert {reason for item in preview["items"] for reason in item["reasons"]} >= {
        "bank_evidence_batch", "zero_amount", "private_indicator",
    }
    empty = await _preview(db_client, {**plan, "exclusions": [row["id"] for row in rows]})
    assert empty == {"items": [], "included": 0, "skipped": 0, "totals": [], "digest": None}
    empty_selection = await db_client.post(f"{REVIEW}/selection", json={
        "selection": {"kind": "explicit", "entries": []},
    })
    assert empty_selection.status_code == 422
    for token in ("bad", "🚫.wrong", snapshot["token"].split(".")[0] + ".é",
                  "!" + snapshot["token"]):
        invalid = await db_client.post(
            f"{BATCHES}/preview", json={**plan, "selection_token": token},
        )
        assert invalid.status_code == 409, invalid.text
        assert invalid.json()["detail"]["code"] == "BANK_BATCH_SELECTION_INVALID"


async def test_batch_audit_is_company_scoped_and_immutable_after_deploy_grants(
    db_client: AsyncClient, statement_storage, runtime_session_maker, admin_session_maker,
):
    company = UUID((await _setup(db_client))["company_id"])
    await _source(db_client, ALPHA, 100)
    await _post_rows(db_client, "January RLS", (JAN_ROW,))
    row, = (await _get(db_client, REVIEW))["items"]
    plan = _plan(await _selection(db_client, row))
    command = _command(plan, await _preview(db_client, plan))
    result = await db_client.post(BATCHES, json=command)
    assert result.status_code == 200, result.text
    command_id = UUID(command["command_id"])
    role = dialect().identifier_preparer.quote_identifier(get_settings().postgres_app_user)
    async with admin_session_maker() as session:
        other = Company(name="Synthetic second tenant", base_currency="EUR")
        session.add(other)
        await session.flush()
        owner = User(email="other-batch@example.test", hashed_password="synthetic",
                     company_id=other.id, role="owner")
        session.add(owner)
        await session.flush()
        other_id, other_actor = other.id, owner.id
        await session.execute(text(f"""
            GRANT UPDATE, DELETE, TRUNCATE ON bank_batch_command, bank_batch_item TO {role}
        """))
        await session.commit()

    async with runtime_session_maker() as session:
        await set_rls_company(session, other_id)
        assert not list(await session.scalars(select(BankBatchCommandRecord)))
        assert not list(await session.scalars(select(BankBatchItemRecord)))
        session.add(BankBatchCommandRecord(
            company_id=other_id, command_id=command_id, actor_id=other_actor,
            action="classify_only", reason="Synthetic", payload_digest="a" * 64,
            recorded_at=book_guard.current_time(), receipt={},
        ))
        await session.flush()
        with pytest.raises(IntegrityError, match="fk_bank_batch_item_classification"):
            session.add(BankBatchItemRecord(
                company_id=other_id, command_id=command_id, entry_id=UUID(row["id"]),
                classification_version=1, basis_digest="a" * 64,
            ))
            await session.flush()
        await session.rollback()

        for sql in (
            "UPDATE bank_batch_command SET reason = 'changed'",
            "DELETE FROM bank_batch_item",
            "TRUNCATE bank_batch_item",
        ):
            await set_rls_company(session, company)
            with pytest.raises(DBAPIError, match="append-only"):
                await session.execute(text(sql))
            await session.rollback()
        await set_rls_company(session, company)
        with pytest.raises(IntegrityError, match="bank batch item requires a new command"):
            session.add(BankBatchItemRecord(
                company_id=company, command_id=command_id, entry_id=UUID(row["id"]),
                classification_version=1, basis_digest="a" * 64,
            ))
            await session.flush()
        await session.rollback()


async def test_manual_owner_and_own_transfer_checks_ignore_selection_filters(
    db_client: AsyncClient, statement_storage,
):
    from test_bank_owner_integration import _manual
    from test_bank_posting_integration import BRAVO

    await _setup(db_client)
    source = await _source(db_client, ALPHA, 20, date=FEB[0])
    await _source(db_client, BRAVO, 20, date=FEB[0])
    await _manual(db_client, movement_date="2026-02-14", amount="20.00")
    debit = Movement("transfer-debit", "2026-02-14", "2026-02-14", "2026-02-14",
                     -20, 20, "Transfer")
    credit = replace(debit, ref="transfer-credit", amount=20)
    other = replace(credit, ref="manual-candidate", booking="2026-02-10", value="2026-02-10",
                    activity="2026-02-14", before=0, description="Synthetic associate")
    await _post_rows(db_client, "ALPHA entries", (debit, other), FEB)
    path = await _new_import(db_client, "xml", _camt(Statement(
        "Other account", BRAVO, FEB, 20, (credit,),
    )))
    await _ready(db_client, path)
    rows = (await _get(db_client, f"{REVIEW}?source_id={source}"))["items"]
    plan = _plan(await _selection(db_client, *rows))
    preview = await _preview(db_client, plan)
    assert preview["included"] == 0
    assert {reason for item in preview["items"] for reason in item["reasons"]} >= {
        "possible_own_transfer", "manual_owner_candidate",
    }
