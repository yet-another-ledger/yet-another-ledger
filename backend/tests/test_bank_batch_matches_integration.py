"""Joint decisions and guarded inverses through the owner API and Postgres RLS."""

import asyncio
from dataclasses import replace
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from test_bank_batches_integration import (
    BATCHES,
    REVIEW,
    _command,
    _plan,
    _post_rows,
    _preview,
    _selection,
    _set_synthetic_close,
)
from test_bank_posting_integration import ALPHA, FEB, JAN, JAN_ROW, _get, _source
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _setup
from test_expense_bookkeeping_integration import _create_category, _create_expense
from test_m12_credit_integration import _issued_standard
from test_m12_refund_integration import _pay

from jai.db import set_rls_company
from jai.models.bank_batches import BankBatchCommandRecord, BankBatchItemRecord
from jai.models.bank_links import BankBusinessLinkRevision
from jai.models.bank_owner import BankClassificationRevision
from jai.models.company import Company
from jai.models.user import User
from jai.services import book_guard

pytestmark = pytest.mark.integration
ENTRIES = "/api/v1/bank/entries"
REVIEWED = f"{BATCHES}/reviewed"


async def _receipt_rows(client: AsyncClient, amounts: tuple[int, ...], *, later: bool = False):
    settings = await _setup(client)
    await _source(client, ALPHA, 0)
    rows, payments = [], []
    running = 0
    for index, value in enumerate(amounts):
        year, month = (2026, 2) if later and index else (2026, 1)
        day = f"{year}-{month:02}-10"
        invoice = await _issued_standard(client, settings["rates"]["NL standard (21%)"]["id"])
        payment, = (await _pay(client, invoice["id"], "120", payment_date=day))["items"]
        payments.append(payment)
        rows.append(replace(
            JAN_ROW, ref=f"receipt-{index}", amount=value, before=running,
            booking=day, value=day, activity=day,
            description=f"Receipt {invoice['invoice_number']}",
        ))
        running += value
    if later:
        await _post_rows(client, "Synthetic January receipt", (rows[0],), JAN)
        await _post_rows(client, "Synthetic February receipt", tuple(rows[1:]), FEB)
    else:
        await _post_rows(client, "Synthetic receipt group", tuple(rows))
    return UUID(settings["company_id"]), (await _get(client, REVIEW))["items"], payments


async def _match_plan(client, *rows):
    snapshot = await _selection(client, *rows)
    return {
        "action": "confirm_matches", "selection_token": snapshot["token"],
        "reason": "Verified original statement and business record",
    }


def _correction(receipt, **extra):
    return {"action": "correct", "original_batch_id": receipt["id"],
            "reason": "Corrected the original batch after review", **extra}


async def _reviewed_plan(client: AsyncClient, row: dict, *targets: dict) -> dict:
    detail = await _get(client, f"{REVIEW}/{row['id']}")
    return {
        "action": "confirm_reviewed", "entry_id": row["id"],
        "entry_version": detail["batch_version"], "expected_version": 0,
        "classification": "BUSINESS_PAYMENT", "purpose_verified": True,
        "reason": "Verified synthetic receipt and its business record",
        "targets": list(targets),
    }


async def _reviewed_preview(client: AsyncClient, plan: dict) -> dict:
    response = await client.post(f"{REVIEWED}/preview", json=plan)
    assert response.status_code == 200, response.text
    return response.json()


async def test_joint_confirmation_races_and_replays_then_corrects_only_unchanged_rows(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    company, rows, payments = await _receipt_rows(db_client, (120, 120))
    plan = await _match_plan(db_client, *rows)
    preview = await _preview(db_client, plan)
    assert (preview["included"], preview["skipped"]) == (2, 0), preview
    assert {item["added_link"]["targets"][0]["target"]["id"] for item in preview["items"]} == {
        payment["id"] for payment in payments
    }
    assert {Decimal(item["added_link"]["difference"]) for item in preview["items"]} == {0}
    assert all(item["after"] == "BUSINESS_PAYMENT" for item in preview["items"])

    commands = [_command(plan, preview) for _ in range(2)]
    replies = await asyncio.gather(*(db_client.post(BATCHES, json=command) for command in commands))
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    receipt = next(reply.json() for reply in replies if reply.status_code == 200)
    winning = next(command for command in commands if command["command_id"] == receipt["id"])
    assert (await db_client.post(BATCHES, json=winning)).json() == receipt
    assert await _get(db_client, f"{BATCHES}/{receipt['id']}") == receipt
    assert (await _get(db_client, BATCHES))["total"] == 1

    preserved, changed = rows
    removed = await db_client.post(f"{ENTRIES}/{changed['id']}/links/remove", json={
        "expected_version": 1, "reason": "Later individual correction",
    })
    assert removed.status_code == 200, removed.text
    correction = _correction(receipt)
    inverse = await _preview(db_client, correction)
    assert (inverse["included"], inverse["skipped"]) == (1, 1)
    by_entry = {part["entry_id"]: part for part in inverse["items"]}
    assert by_entry[changed["id"]]["reasons"] == ["decision_changed"]
    assert by_entry[preserved["id"]]["after"] == "UNCLASSIFIED"
    assert by_entry[preserved["id"]]["removed_link"] is not None

    invalid = await db_client.post(f"{BATCHES}/preview", json={
        **correction, "exclusions": [str(uuid4())],
    })
    assert invalid.status_code == 409, invalid.text
    invalid = await db_client.post(f"{BATCHES}/preview", json={
        **correction, "classification": "UNCLASSIFIED",
    })
    assert invalid.status_code == 422, invalid.text

    result = await db_client.post(BATCHES, json=_command(correction, inverse))
    assert result.status_code == 200, result.text
    corrected = result.json()
    assert corrected["original_batch_id"] == receipt["id"]
    assert corrected["remaining_unclassified"] == 1
    inverse_of_inverse = await db_client.post(f"{BATCHES}/preview", json=_correction(corrected))
    assert inverse_of_inverse.status_code == 409
    assert (await _preview(db_client, correction))["included"] == 0

    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        commands_saved = list(await session.scalars(select(BankBatchCommandRecord)))
        assert len(commands_saved) == 2
        items = list(await session.scalars(select(BankBatchItemRecord)))
        assert sorted(item.link_revision_version for item in items) == [1, 1, 2]
        link_revisions = list(await session.scalars(select(BankBusinessLinkRevision)))
        assert sorted(link.action for link in link_revisions) == [
            "CONFIRM", "CONFIRM", "REMOVE", "REMOVE",
        ]
        classification = list(await session.scalars(select(BankClassificationRevision)))
        assert sorted(revision.classification for revision in classification) == [
            "BUSINESS_PAYMENT", "BUSINESS_PAYMENT", "UNCLASSIFIED",
        ]


@pytest.mark.parametrize("after_forward", [False, True])
async def test_target_deleted_after_preview_invalidates_entire_transaction(
    db_client: AsyncClient, statement_storage, runtime_session_maker, after_forward,
):
    company, rows, payments = await _receipt_rows(db_client, (120, 120))
    plan = await _match_plan(db_client, *rows)
    preview = await _preview(db_client, plan)
    assert preview["included"] == 2
    deleted_id = payments[-1]["id"]
    affected = next(item["entry_id"] for item in preview["items"]
                    if item["added_link"]["targets"][0]["target"]["id"] == deleted_id)
    if after_forward:
        saved = await db_client.post(BATCHES, json=_command(plan, preview))
        assert saved.status_code == 200, saved.text
        plan = _correction(saved.json())
        preview = await _preview(db_client, plan)
        assert preview["included"] == 2
    deleted = await db_client.delete(f"/api/v1/payments/{deleted_id}")
    assert deleted.status_code == 200 and deleted.json()["deleted"], deleted.text
    stale = await db_client.post(BATCHES, json=_command(plan, preview))
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "BANK_BATCH_PREVIEW_STALE"
    changed_ids = {change["entry_id"] for change in stale.json()["detail"]["changes"]}
    assert affected in changed_ids
    if after_forward:
        assert changed_ids == {affected}
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        expected = 2 if after_forward else 0
        assert len(list(await session.scalars(select(BankClassificationRevision)))) == expected
        assert len(list(await session.scalars(select(BankBusinessLinkRevision)))) == expected


async def test_only_single_review_can_confirm_an_explicit_difference_and_target_is_bound(
    db_client: AsyncClient, statement_storage,
):
    _, rows, payments = await _receipt_rows(db_client, (118,))
    row, = rows
    payment, = payments
    assert row["match"]["status"] == "needs_review"
    bulk = await _match_plan(db_client, row)
    assert (await _preview(db_client, bulk))["included"] == 0

    detail = await _get(db_client, f"{REVIEW}/{row['id']}")
    individual = {
        "action": "confirm_reviewed", "entry_id": row["id"],
        "entry_version": detail["batch_version"],
        "expected_version": 0, "classification": "BUSINESS_PAYMENT", "purpose_verified": True,
        "reason": "Reviewed the settlement difference",
        "targets": [{"kind": "PAYMENT", "id": payment["id"]}],
    }
    path = f"{BATCHES}/reviewed"
    invalid_bulk = await db_client.post(f"{BATCHES}/preview", json=individual)
    assert invalid_bulk.status_code == 422, invalid_bulk.text
    response = await db_client.post(f"{path}/preview", json=individual)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["included"] == 1, preview
    assert Decimal(preview["items"][0]["added_link"]["difference"]) == Decimal("-2")
    command = _command(individual, preview)
    changed = await db_client.post(path, json={
        **command, "plan": {**individual, "targets": [{
            "kind": "PAYMENT", "id": payment["id"], "allocated_amount": "118",
        }]},
    })
    assert changed.status_code == 409, changed.text
    assert (await _get(db_client, f"{REVIEW}/{row['id']}"))["classification"] == "UNCLASSIFIED"
    saved = await db_client.post(path, json=command)
    assert saved.status_code == 200, saved.text
    assert (await db_client.post(path, json=command)).json() == saved.json()
    assert (await _get(db_client, f"{REVIEW}/{row['id']}"))["classification"] == "BUSINESS_PAYMENT"
    link = await _get(db_client, f"{ENTRIES}/{row['id']}/links")
    assert Decimal(link["confirmed"]["difference"]) == Decimal("-2")


async def test_reviewed_invoice_can_be_linked_without_its_recorded_payment(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    company, (row,), (payment,) = await _receipt_rows(db_client, (120,))
    invoice = {"kind": "INVOICE", "id": payment["invoice_id"]}
    settlement = {"kind": "PAYMENT", "id": payment["id"]}

    plan = await _reviewed_plan(db_client, row, invoice)
    preview = await _reviewed_preview(db_client, plan)
    assert (preview["included"], preview["skipped"]) == (1, 0), preview
    added = preview["items"][0]["added_link"]
    target, = (part["target"] for part in added["targets"])
    assert (target["kind"], target["id"]) == ("INVOICE", invoice["id"])
    assert Decimal(added["business_amount"]) == Decimal("121")
    assert Decimal(added["difference"]) == Decimal("-1")

    for targets in ((invoice, settlement), (settlement, invoice)):
        overlapping = {**plan, "targets": list(targets)}
        blocked = await _reviewed_preview(db_client, overlapping)
        assert (blocked["included"], blocked["skipped"]) == (0, 1), blocked
        assert blocked["items"][0]["reasons"] == ["allocation_conflict"]
        assert blocked["digest"] is None
        rejected = await db_client.post(REVIEWED, json=_command(overlapping, preview))
        assert rejected.status_code == 409, rejected.text

    response = await db_client.post(REVIEWED, json=_command(plan, preview))
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["added_link"] == added

    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        revision, = (await session.scalars(select(BankClassificationRevision))).all()
        assert revision.classification == "BUSINESS_PAYMENT"
        link, = (await session.scalars(select(BankBusinessLinkRevision))).all()
        assert link.link == added


@pytest.mark.parametrize("second_kind", ["INVOICE", "PAYMENT"])
async def test_reviewed_rows_recheck_competing_settlement_allocations_at_commit(
    db_client: AsyncClient, statement_storage, runtime_session_maker, second_kind,
):
    company, (first, second), (payment, _) = await _receipt_rows(db_client, (120, 120))
    paid = {"kind": "PAYMENT", "id": payment["id"], "allocated_amount": "75"}
    other_target = (
        {"kind": "INVOICE", "id": payment["invoice_id"], "allocated_amount": "10"}
        if second_kind == "INVOICE" else paid
    )
    first_plan = await _reviewed_plan(db_client, first, paid)
    second_plan = await _reviewed_plan(db_client, second, other_target)
    first_preview = await _reviewed_preview(db_client, first_plan)
    second_preview = await _reviewed_preview(db_client, second_plan)
    assert first_preview["included"] == 1, first_preview
    assert second_preview["included"] == 1, second_preview

    winner = await db_client.post(REVIEWED, json=_command(first_plan, first_preview))
    assert winner.status_code == 200, winner.text
    loser = await db_client.post(REVIEWED, json=_command(second_plan, second_preview))
    assert loser.status_code == 409, loser.text
    assert loser.json()["detail"]["code"] == "BANK_BATCH_PREVIEW_STALE"

    refreshed = await _reviewed_plan(db_client, second, other_target)
    preview = await _reviewed_preview(db_client, refreshed)
    assert (preview["included"], preview["skipped"]) == (0, 1), preview
    assert preview["items"][0]["reasons"] == ["allocation_conflict"]
    async with runtime_session_maker() as session:
        await set_rls_company(session, company)
        revision, = (await session.scalars(select(BankClassificationRevision))).all()
        link, = (await session.scalars(select(BankBusinessLinkRevision))).all()
        assert str(revision.entry_id) == str(link.entry_id) == first["id"]


async def test_classification_correction_preserves_old_link_and_checks_years(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    company, rows, payments = await _receipt_rows(db_client, (120, 120), later=True)
    actor = UUID((await _get(db_client, "/api/v1/users/me"))["id"])
    path = f"{ENTRIES}/{rows[0]['id']}/links"
    linked = await db_client.post(path, json={
        "expected_version": 0, "reason": "Existing confirmed trace",
        "targets": [{"kind": "PAYMENT", "id": payments[-1]["id"]}],
    })
    assert linked.status_code == 200, linked.text
    rows = (await _get(db_client, REVIEW))["items"]
    plan = _plan(await _selection(db_client, *rows))
    command = _command(plan, await _preview(db_client, plan))
    saved = await db_client.post(BATCHES, json=command)
    assert saved.status_code == 200, saved.text
    correction = _correction(saved.json())
    inverse = await _preview(db_client, correction)
    assert inverse["included"] == 2
    assert any(item["preserved_link"] is not None for item in inverse["items"])
    assert all(item["removed_link"] is None for item in inverse["items"])
    close = await _get(db_client, "/api/v1/book-years/2026/preview")
    async with runtime_session_maker() as session:
        await book_guard.begin_write(session, company)
        await _set_synthetic_close(session, company, actor, 2026, close)
        await session.commit()
    assert (await db_client.post(BATCHES, json=command)).json() == saved.json()
    stale = await db_client.post(BATCHES, json=_command(correction, inverse))
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "BOOK_YEAR_CLOSED"
    protected = await _preview(db_client, correction)
    assert protected["included"] == 0
    assert all(item["reasons"] == ["closed_year"] for item in protected["items"])
    assert (await _get(db_client, path))["confirmed"] == linked.json()["confirmed"]


async def test_classification_correction_applies_while_retaining_preexisting_link(
    db_client: AsyncClient, statement_storage,
):
    _, rows, payments = await _receipt_rows(db_client, (120,))
    row, = rows
    payment, = payments
    path = f"{ENTRIES}/{row['id']}/links"
    linked = await db_client.post(path, json={
        "expected_version": 0, "reason": "Existing confirmed trace",
        "targets": [{"kind": "PAYMENT", "id": payment["id"]}],
    })
    assert linked.status_code == 200, linked.text
    row, = (await _get(db_client, REVIEW))["items"]
    plan = _plan(await _selection(db_client, row))
    result = await db_client.post(BATCHES, json=_command(plan, await _preview(db_client, plan)))
    assert result.status_code == 200, result.text
    correction = _correction(result.json())
    result = await db_client.post(
        BATCHES, json=_command(correction, await _preview(db_client, correction)),
    )
    assert result.status_code == 200, result.text
    assert await _get(db_client, path) == linked.json()
    assert (await _get(db_client, f"{REVIEW}/{row['id']}"))["classification"] == "UNCLASSIFIED"


async def test_purchase_match_and_correction_predecessor_cannot_cross_companies(
    db_client: AsyncClient, statement_storage, runtime_session_maker, admin_session_maker,
):
    settings = await _setup(db_client)
    category = await _create_category(db_client)
    treatments = (await _get(db_client, "/api/v1/vat-treatments?side=PURCHASE"))["items"]
    treatment = next(item for item in treatments if item["code"] == "NL_DOMESTIC_PURCH")
    day = "2026-01-10"
    purchase = await _create_expense(
        db_client, category_id=category["id"], vat_treatment_id=treatment["id"],
        vat_rate_id=settings["rates"]["NL standard (21%)"]["id"],
        expense_date=day, reference="PUR-121", supplier_name="Synthetic supplier",
        paid_by="BUSINESS",
    )
    await _source(db_client, ALPHA, 200)
    await _post_rows(db_client, "Synthetic business purchase", (replace(
        JAN_ROW, booking=day, value=day, activity=day, amount=-121, before=200,
        description="Paid PUR-121",
    ),))
    row, = (await _get(db_client, REVIEW))["items"]
    plan = await _match_plan(db_client, row)
    preview = await _preview(db_client, plan)
    assert preview["included"] == 1, preview
    target = preview["items"][0]["added_link"]["targets"][0]["target"]
    assert (target["kind"], target["id"]) == ("PURCHASE", purchase["id"])
    reply = await db_client.post(BATCHES, json=_command(plan, preview))
    assert reply.status_code == 200, reply.text
    original = UUID(reply.json()["id"])

    async with admin_session_maker() as session:
        other = Company(name="Another synthetic company", base_currency="EUR")
        session.add(other)
        await session.flush()
        owner = User(email="owner-step6@example.test", hashed_password="synthetic",
                     company_id=other.id, role="owner")
        session.add(owner)
        await session.flush()
        other_id, other_actor = other.id, owner.id
        await session.commit()
    async with runtime_session_maker() as session:
        await set_rls_company(session, other_id)
        assert not list(await session.scalars(select(BankBusinessLinkRevision)))
        assert not list(await session.scalars(select(BankBatchCommandRecord)))
        session.add(BankBatchCommandRecord(
            company_id=other_id, actor_id=other_actor, command_id=uuid4(), action="correct",
            original_batch_id=original, reason="Synthetic", payload_digest="d" * 64,
            recorded_at=book_guard.current_time(), receipt={},
        ))
        with pytest.raises(IntegrityError, match="fk_bank_batch_original"):
            await session.flush()
