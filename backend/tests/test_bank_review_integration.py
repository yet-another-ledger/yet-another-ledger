"""Worklist filters over accepted bank postings, using the runtime RLS role."""

from dataclasses import replace
from datetime import date
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import text, update
from test_bank_posting_integration import (
    ALPHA,
    BRAVO,
    FEB,
    JAN,
    JAN_ROW,
    Movement,
    Statement,
    _camt,
    _csv,
    _get,
    _new_import,
    _pdf,
    _ready,
    _source,
    _upload,
)
from test_bank_posting_integration import statement_storage as statement_storage
from test_book_balance_integration import _setup

from jai.db import set_rls_company
from jai.models.bank_posting import BankPostedStatement
from jai.services.reporting.book_close_bank import read_entry_revisions

pytestmark = pytest.mark.integration
REVIEW = "/api/v1/bank/review"


async def test_worklist_pages_filters_and_annual_scope(
    db_client: AsyncClient, statement_storage, runtime_session_maker,
):
    await _setup(db_client)
    # January belongs in the worklist even though the book baseline is February.
    alpha = await _source(db_client, ALPHA, 115, date=FEB[0])
    bravo = await _source(db_client, BRAVO, 0)
    debit = replace(JAN_ROW, ref="synthetic-withdrawal", amount=-5, before=120, description="Debit")
    zero = replace(JAN_ROW, ref="synthetic-zero", amount=0, before=115, description="Zero")
    accepted = await _new_import(
        db_client,
        "xml",
        _camt(Statement("Pre-opening January", ALPHA, JAN, 100, (JAN_ROW, debit, zero))),
    )
    await _ready(db_client, accepted)
    unknown = Movement(
        "synthetic-pdf", "2026-02-02", "2026-02-02", "2026-02-01", 8, 0, "PDF activity"
    )
    await _ready(
        db_client,
        await _new_import(
            db_client,
            "pdf",
            _pdf(Statement("Unknown booking date", BRAVO, FEB, 0, (unknown,))),
        ),
    )
    future = Movement(
        "synthetic-next-year", "2027-01-01", "2027-01-01", "2026-12-31", 1, 115, "Next year"
    )
    await _ready(
        db_client,
        await _new_import(
            db_client,
            "xml",
            _camt(Statement("Next year", ALPHA, ("2027-01-01", "2027-01-31"), 115, (future,))),
        ),
    )

    all_rows = (await _get(db_client, REVIEW))["items"]
    assert len(all_rows) == 5
    assert [row["booking_date"] for row in all_rows] == [
        "2027-01-01",
        "2026-01-02",
        "2026-01-02",
        "2026-01-02",
        None,
    ]
    assert [row["id"] for row in all_rows[1:4]] == sorted(row["id"] for row in all_rows[1:4])
    for page in range(1, 5):
        snapshot = await _get(db_client, f"{REVIEW}?year=2026&page_size=1&page={page}")
        assert snapshot["counts"]["all"] == snapshot["total"] == 4
        assert snapshot["signed_total"] == "23.00"
        assert [row["id"] for row in snapshot["items"]] == [all_rows[page]["id"]]

    annual_ids = {
        row["id"]
        for row in (await _get(db_client, f"{REVIEW}?year=2026&view=unclassified"))["items"]
    }
    preview = await _get(db_client, "/api/v1/book-years/2026/preview")
    expected = {
        issue["source"]["id"]
        for issue in preview["issues"]
        if issue["code"] == "classification_unresolved"
    }
    assert annual_ids == expected
    assert len(expected) == 3
    grouped_indices = [
        index for group in preview["issue_groups"] for item in group["sources"]
        for index in item["issue_indices"]
    ]
    assert sorted(grouped_indices) == list(range(len(preview["issues"])))
    groups = {
        group["scope"]["bank_source_id"]: group
        for group in preview["issue_groups"] if group["kind"] == "classification"
    }
    assert {account: group["count"] for account, group in groups.items()} == {alpha: 2, bravo: 1}
    for account, group in groups.items():
        assert group["key"] == f"classification-{account}"
        assert group["blocker_count"] == group["count"]
        assert group["notice_count"] == 0
        assert group["scope"] == {
            "year": 2026, "starts_on": "2026-01-01", "ends_on": "2026-12-31",
            "bank_source_id": account,
        }
        account_entries = await _get(
            db_client, f"{REVIEW}?year=2026&view=unclassified&source_id={account}",
        )
        assert {
            preview["issues"][index]["source"]["id"]
            for item in group["sources"] for index in item["issue_indices"]
        } == {item["id"] for item in account_entries["items"]}
    assert (await _get(db_client, f"{REVIEW}?year=2026&view=unclassified"))["items"][0][
        "close_severity"
    ] == "blocker"
    assert (await _get(db_client, f"{REVIEW}?direction=zero"))["items"][0]["reasons"] == []
    assert (await _get(db_client, f"{REVIEW}?source_id={bravo}"))["items"] == [all_rows[-1]]

    result = await db_client.post(
        f"{REVIEW}/search",
        json={
            "year": 2026,
            "booking_from": JAN[0],
            "booking_to": JAN[1],
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["unknown_booking_dates_excluded"] == 1
    assert [row["id"] for row in result.json()["items"]] == [
        row["id"] for row in all_rows[1:4]
    ]

    result = await db_client.post(
        f"{REVIEW}/search",
        json={
            "source_id": alpha,
            "direction": "outflow",
            "text": " SYNTHETIC-WITHDRAWAL ",
            "amount_min": "5.00",
            "amount_max": "5.00",
        },
    )
    assert result.status_code == 200, result.text
    debit_row, = result.json()["items"]
    assert debit_row["description"] == "Debit"

    classification = await db_client.put(
        f"/api/v1/bank/entries/{debit_row['id']}/classification",
        json={"classification": "BUSINESS_PAYMENT", "expected_version": 0, "reason": "Synthetic"},
    )
    assert classification.status_code == 200, classification.text
    classified, = (await _get(db_client, f"{REVIEW}?year=2026&view=classified"))["items"]
    assert classified["id"] == debit_row["id"]
    assert classified["classification_version"] == 1
    assert classified["close_severity"] == "notice"
    assert classified["link_status"] == "unlinked"

    company = await _get(db_client, "/api/v1/company")
    entry_id = UUID(debit_row["id"])
    # asyncpg rejects more than 32767 bind parameters in a single statement.
    async with runtime_session_maker() as session:
        await set_rls_company(session, UUID(company["id"]))
        decisions, links = await read_entry_revisions(
            session, {UUID(int=index) for index in range(32768)} | {entry_id},
        )
    assert set(decisions) == {entry_id}
    assert decisions[entry_id].version == 1
    assert not links

    for field in ({"amount_min": "50", "amount_max": "49"}, {"amount_min": "-0.01"}, {"page": 0}):
        assert (await db_client.post(f"{REVIEW}/search", json=field)).status_code == 422
    assert (await db_client.get(REVIEW, params={"text": "private"})).status_code == 422


async def test_worklist_cross_year_unknown_booking_date(
    db_client: AsyncClient, statement_storage, admin_session_maker,
):
    await _setup(db_client)
    start, end = "2026-12-20", "2027-01-10"
    await _source(db_client, ALPHA, 100, date=start)
    movement = Movement("cross-year", "2026-12-27", "2026-12-27", "2026-12-27", 10, 100, "Payment")
    path = await _new_import(
        db_client, "pdf",
        _pdf(Statement("December PDF", ALPHA, (start, "2026-12-31"), 100, (movement,))),
    )
    await _ready(db_client, path)
    # Current intake rejects this ambiguity. Simulate an existing posted
    # coverage span in the disposable test database to exercise both readers.
    async with admin_session_maker() as session:
        await session.execute(text(
            "ALTER TABLE bank_posted_statement DISABLE TRIGGER trg_bank_posted_statement_immutable"
        ))
        await session.execute(update(BankPostedStatement).where(
            BankPostedStatement.import_id == UUID(path.rsplit("/", 1)[-1]),
        ).values(coverage_end=date.fromisoformat(end)))
        await session.execute(text(
            "ALTER TABLE bank_posted_statement ENABLE TRIGGER trg_bank_posted_statement_immutable"
        ))
        await session.commit()

    all_rows = await _get(db_client, REVIEW)
    entry, = all_rows["items"]
    assert entry["booking_date"] is None
    for year in (2026, 2027):
        annual = await _get(db_client, f"{REVIEW}?year={year}&view=unclassified")
        row, = annual["items"]
        assert row["id"] == entry["id"]
        assert row["close_severity"] == "blocker"
        assert set(row["reasons"]) == {
            "classification_unresolved", "bank_cutoff_unresolved", "booking_date_unknown",
        }
        assert annual["counts"]["unclassified"] == annual["total"] == 1
        assert annual["signed_total"] == "10.00"

        preview = await _get(db_client, f"/api/v1/book-years/{year}/preview")
        for code in ("classification_unresolved", "bank_cutoff_unresolved"):
            issue, = [issue for issue in preview["issues"] if issue["code"] == code]
            assert issue["source"]["id"] == row["id"]
            assert issue["severity"] == "blocker"

        group, = (group for group in preview["issue_groups"] if group["kind"] == "classification")
        assert group["count"] == group["blocker_count"] == 1
        source, = group["sources"]
        assert {preview["issues"][index]["code"] for index in source["issue_indices"]} == {
            "classification_unresolved", "bank_cutoff_unresolved",
        }

        ranged = await db_client.post(f"{REVIEW}/search", json={
            "year": year, "view": "unclassified", "booking_from": start, "booking_to": end,
        })
        assert ranged.status_code == 200, ranged.text
        assert ranged.json()["unknown_booking_dates_excluded"] == 1
        assert ranged.json()["total"] == 0
        assert ranged.json()["items"] == []


@pytest.mark.parametrize("version", ["02", "08"])
async def test_camt_search_retains_detail_locations_and_one_booked_entry(
    db_client: AsyncClient, statement_storage, monkeypatch, version: str,
):
    from jai.services import bank_camt

    await _setup(db_client)
    await _source(db_client, ALPHA, 100)
    row = replace(JAN_ROW, detail_count=2, description="Batch receipt")
    next_row = replace(JAN_ROW, ref="synthetic-without-parties", before=120, description="Solo")
    party = (
        "<Dbtr><Nm>Harbor Studio</Nm></Dbtr>"
        if version == "02"
        else "<Dbtr><Pty><Nm>Harbor Studio</Nm></Pty></Dbtr>"
    )
    synthetic = _camt(Statement("Batch", ALPHA, JAN, 100, (row, next_row)), version=version)
    start = synthetic.index(b"<TxDtls>")
    end = synthetic.index(b"</NtryDtls>", start)
    copied = synthetic[start:end].replace(
        b"<TxId>bay-1</TxId>", b"<EndToEndId>SYNTH-SECOND-LINE</EndToEndId>",
    ).replace(b"Batch receipt", b"Supplemental remittance")
    copied = copied.replace(b"<RmtInf>", f"<RltdPties>{party}</RltdPties><RmtInf>".encode())
    synthetic = synthetic[:end] + copied + synthetic[end:]
    extract = bank_camt.extract

    def before_step_two(content: bytes):
        extraction = extract(content)
        for group in extraction.statements:
            for candidate in group.candidates:
                candidate.camt.remittance_fields = None
                for item in candidate.camt.transaction_details:
                    item.remittance_fields = None
                    item.party_names = None
        return extraction

    if version == "02":
        monkeypatch.setattr(bank_camt, "extract", before_step_two)
    path = await _new_import(db_client, "xml", synthetic)
    confirmed = await _ready(db_client, path)
    assert confirmed["new_entries"] == 2

    duplicate = await _upload(
        db_client, filename="duplicate.xml", content=synthetic, content_type="application/xml",
    )
    assert duplicate.json()["duplicate"]

    reads = []

    def track_extract(content: bytes):
        reads.append(len(content))
        return extract(content)

    monkeypatch.setattr(bank_camt, "extract", track_extract)
    ledger_before = await _get(db_client, "/api/v1/bank/entries")
    for term, kind in [
        ("Harbor Studio", "debtor"), ("SYNTH-SECOND-LINE", "reference"),
        ("supplemental remittance", "remittance"),
    ]:
        reads.clear()
        audit = await db_client.post(f"{REVIEW}/search", json={"text": term})
        assert audit.status_code == 200 and audit.headers["cache-control"] == "private, no-store"
        assert len(reads) == (1 if version == "02" else 0)
        data = audit.json()
        match, = data["items"]
        assert data["total"] == 1 and data["signed_total"] == "20.00"
        assert data["counts"]["needs_review"] == 1
        assert "bank_evidence_batch" in match["reasons"]
        evidence, = match["evidence_matches"]
        field, = [field for field in evidence["fields"] if field["kind"] == kind]
        assert "/TxDtls[2]/" in field["location"]["xml_path"]

    detail = await _get(db_client, f"{REVIEW}/{match['id']}")
    observation, = detail["observations"]
    assert detail["booking_date"] == "2026-01-02"
    assert {date["meaning"] for date in observation["dates"]} == {"BOOKING", "VALUE", "TRANSACTION"}
    assert (await db_client.get(f"{path}/original")).content == synthetic

    solo = next(item for item in ledger_before["entries"] if item["id"] != match["id"])
    solo_evidence = (await _get(db_client, f"{REVIEW}/{solo['id']}"))["observations"][0]
    assert not any(field["kind"] in {"debtor", "creditor"} for field in solo_evidence["fields"])
    assert await _get(db_client, "/api/v1/bank/entries") == ledger_before

    if version == "02":
        open_file = statement_storage.open
        wrong = synthetic.replace(b"Batch receipt", b"Wrong payment")
        assert len(wrong) == len(synthetic) and wrong != synthetic
        for content in (wrong, wrong + b"\n"):
            monkeypatch.setattr(statement_storage, "open", lambda key, data=content: data)
            reads.clear()
            rejected = await db_client.post(f"{REVIEW}/search", json={"text": "Wrong payment"})
            assert rejected.status_code == 200 and rejected.json()["total"] == 0
            retained = await db_client.post(f"{REVIEW}/search", json={"text": "Batch receipt"})
            assert retained.status_code == 200
            assert [item["id"] for item in retained.json()["items"]] == [match["id"]]
            assert reads == []
        monkeypatch.setattr(statement_storage, "open", open_file)


async def test_camt_compares_references_between_observations_at_the_same_level(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    await _source(db_client, ALPHA, 100)
    for label, e2e, has_conflict in (
        ("initial", "REF&amp;copy2026", False),
        ("placeholder", "NOTPROVIDED", False),
        ("same", "REF&amp;copy2026", False),
        ("display collision", "REF&amp;copy‮2026", True),
        ("conflict", "B1000", True),
    ):
        synthetic = _camt(Statement(label, ALPHA, JAN, 100, (JAN_ROW,))).replace(
            b"</Refs>",
            f"<AcctSvcrRef>detail-id</AcctSvcrRef><EndToEndId>{e2e}</EndToEndId></Refs>".encode(),
        )
        await _ready(db_client, await _new_import(db_client, "xml", synthetic))
        response = await db_client.post(f"{REVIEW}/search", json={"text": "REF&copy2026"})
        assert response.status_code == 200, response.text
        row, = response.json()["items"]
        assert ("bank_evidence_conflict" in row["reasons"]) == has_conflict
        assert response.json()["counts"]["needs_review"] == int(has_conflict)
        assert all(
            field["value"] == "REF&copy2026"
            for hit in row["evidence_matches"] for field in hit["fields"]
        )

        detail = await _get(db_client, f"{REVIEW}/{row['id']}")
        assert detail["reasons"] == row["reasons"]
        fields = detail["observations"][0]["fields"]
        assert {
            field["value"] for field in fields if field["source_label"] == "AcctSvcrRef"
        } == {"bay-1-book", "detail-id"}


@pytest.mark.parametrize("version", ["02", "08"])
@pytest.mark.parametrize("kind", ["document", "creditor"])
async def test_camt_compares_structured_remittance_references(
    db_client: AsyncClient, statement_storage, version: str, kind: str,
):
    await _setup(db_client)
    await _source(db_client, ALPHA, 100)

    def reference(value: str, code: str | None = "CINV") -> str:
        if kind == "creditor":
            return f"<CdtrRefInf><Ref>{value}</Ref></CdtrRefInf>"
        document_type = f"<Tp><CdOrPrtry><Cd>{code}</Cd></CdOrPrtry></Tp>" if code else ""
        return f"<RfrdDocInf>{document_type}<Nb>{value}</Nb></RfrdDocInf>"

    different_semantics = (
        reference("SYNTH-OTHER", "CREN") + reference("SYNTH-UNTYPED", None)
        if kind == "document" else "<AddtlRmtInf>SYNTH-OTHER</AddtlRmtInf>"
    )
    for label, structured, entry_level, has_conflict in (
        ("initial", reference("SYNTH-001") + reference("SYNTH-002"), "", False),
        ("same", reference("SYNTH-002"), "", False),
        ("missing", "", "", False),
        ("placeholder", reference("NOTPROVIDED"), "", False),
        ("different", different_semantics, "", False),
        ("entry-level", "", "<CdtrRefInf><Ref>SYNTH-ENTRY</Ref></CdtrRefInf>", False),
        ("conflict", reference("SYNTH-003"), "", True),
    ):
        synthetic = _camt(
            Statement(label, ALPHA, JAN, 100, (JAN_ROW,)), version=version,
        ).replace(
            b"</RmtInf>", f"<Strd>{structured}</Strd></RmtInf>".encode(),
        )
        if entry_level:
            synthetic = synthetic.replace(
                b"</Ntry>", f"<RmtInf><Strd>{entry_level}</Strd></RmtInf></Ntry>".encode(),
            )
        await _ready(db_client, await _new_import(db_client, "xml", synthetic))

        worklist = await _get(db_client, REVIEW)
        row, = worklist["items"]
        assert row["amount"] == "20.00"
        assert ("bank_evidence_conflict" in row["reasons"]) == has_conflict
        assert worklist["counts"]["needs_review"] == int(has_conflict)
        detail = await _get(db_client, f"{REVIEW}/{row['id']}")
        assert detail["reasons"] == row["reasons"]
        if label == "initial":
            observation, = detail["observations"]
            values = {
                field["value"] for field in observation["fields"]
                if field["source_label"] == ("RfrdDocInf/Nb" if kind == "document" else "Ref")
            }
            assert values == {"SYNTH-001", "SYNTH-002"}


async def test_classification_and_review_clean_display_without_rewriting_observations(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    await _source(db_client, ALPHA, 100)
    original_description = "<b>Original &copy bank</b><script>hidden</script>\u202e"
    original_reference = "original\u202eref"
    synthetic = _camt(
        Statement("Original source", ALPHA, JAN, 100, (
            replace(JAN_ROW, description=original_description),
        )),
    ).replace(
        b"<AcctSvcrRef>bay-1-book</AcctSvcrRef>",
        f"<AcctSvcrRef>{original_reference}</AcctSvcrRef>".encode(),
    )
    path = await _new_import(db_client, "xml", synthetic)
    preview = await _get(db_client, f"{path}/preview")
    statement, = preview["statements"]
    candidate, = statement["candidates"]
    assert (candidate["description"], candidate["reference"]) == (
        original_description, original_reference,
    )
    edited = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"], "reason": "Synthetic correction",
        "statements": [{"id": statement["id"], "candidates": [{
            "id": candidate["id"], "description": "Reviewed<em> bank</em>\u202e",
            "reference": "Reviewed\u202eref",
        }]}],
    })
    assert edited.status_code == 200, edited.text
    await _ready(db_client, path)

    row, = (await _get(db_client, REVIEW))["items"]
    response = await _get(db_client, f"/api/v1/bank/entries/{row['id']}/classification")
    observation, = response["observations"]
    assert response["entry"]["description"] == "Reviewed bank"
    assert observation["original"]["description"] == "Original &copy bank"
    assert observation["original"]["reference"] == "originalref"
    assert observation["reviewed"]["description"] == "Reviewed bank"
    assert observation["reviewed"]["reference"] == "Reviewedref"
    rich = await _get(db_client, f"{REVIEW}/{row['id']}")
    assert rich["description"] == response["entry"]["description"]
    assert rich["observations"][0]["original"] == observation["original"]
    assert rich["observations"][0]["reviewed"] == observation["reviewed"]
    assert (await db_client.get(f"{path}/original")).content == synthetic
    raw, = (await _get(db_client, "/api/v1/bank/entries"))["entries"]
    assert raw["description"] == "Reviewed<em> bank</em>\u202e"

    await _source(db_client, BRAVO, 100)
    counterpart = replace(JAN_ROW, amount=-20, description="<b>Synthetic transfer</b>\u202e")
    await _ready(db_client, await _new_import(
        db_client, "xml", _camt(Statement("Counterpart", BRAVO, JAN, 100, (counterpart,))),
    ))
    response = await _get(db_client, f"/api/v1/bank/entries/{row['id']}/classification")
    transfer, = response["transfer_candidates"]
    assert transfer["entry"]["description"] == "Synthetic transfer"


async def test_csv_compares_only_meaningful_references_from_the_same_mapped_column(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    source = await _source(db_client, ALPHA, 100)
    headers, values = _csv((JAN_ROW,)).splitlines()
    for header, reference, has_conflict in (
        ("Reference", "A&notable<em>2026</em><script>hidden</script>", False),
        ("Different", "OTHER", False),
        ("Reference", "", False),
        ("Reference", "B1000", True),
    ):
        data = headers + f",{header}\n".encode() + values + f",{reference}\n".encode()
        path = await _new_import(db_client, "csv", data)
        preview = await _get(db_client, f"{path}/preview")
        mapped = await db_client.put(f"{path}/csv-mapping", json={
            "expected_review_version": preview["review_version"], "source_id": source,
            "coverage_start": JAN[0], "coverage_end": JAN[1],
            "mapping": {"columns": {
                "booking_date": "Booked", "value_date": "Value", "transaction_date": "Activity",
                "amount": "Amount", "currency": "Currency", "balance_before": "Before",
                "balance_after": "After", "description": "Description", "reference": header,
            }},
        })
        assert mapped.status_code == 200, mapped.text
        await _ready(db_client, path)
        response = await db_client.post(f"{REVIEW}/search", json={"text": "A&notable2026"})
        assert response.status_code == 200, response.text
        row, = response.json()["items"]
        assert ("bank_evidence_conflict" in row["reasons"]) == has_conflict
        hit, = row["evidence_matches"]
        field, = hit["fields"]
        assert field["value"] == "A&notable2026"


async def test_csv_search_preserves_mapping_and_reviewed_revisions_alongside_pdf(
    db_client: AsyncClient, statement_storage,
):
    await _setup(db_client)
    source = await _source(db_client, ALPHA, 100)
    data = (
        b"Booked,Value,Activity,Amount,Currency,Before,After,Description,"
        b"Empty reference,Name,Note,Unmapped\n"
        b"2026-01-02,2026-01-01,2025-12-31,20.00,EUR,100.00,120.00,Paper shop,,"
        b"<script>bad-script</script>Fir Supplies,Original note,UNMAPPED-SECRET\n"
    )
    path = await _new_import(db_client, "csv", data)
    preview = await _get(db_client, f"{path}/preview")
    approved = await db_client.put(f"{path}/csv-mapping", json={
        "expected_review_version": preview["review_version"], "source_id": source,
        "coverage_start": JAN[0], "coverage_end": JAN[1],
        "mapping": {"columns": {
            "booking_date": "Booked", "value_date": "Value", "transaction_date": "Activity",
            "amount": "Amount", "currency": "Currency",
            "balance_before": "Before", "balance_after": "After", "description": "Description",
            "reference": "Empty reference", "party": "Name", "remittance": "Note",
        }},
    })
    assert approved.status_code == 200, approved.text
    preview = approved.json()["preview"]
    statement, = preview["statements"]
    edited = await db_client.patch(f"{path}/review", json={
        "expected_review_version": preview["review_version"], "reason": "Synthetic correction",
        "statements": [{"id": statement["id"], "candidates": [{
            "id": statement["candidates"][0]["id"], "reference": "Reviewed-Reference",
        }]}],
    })
    assert edited.status_code == 200, edited.text
    await _ready(db_client, path)
    ledger = await _get(db_client, "/api/v1/bank/entries")
    pdf = await _new_import(
        db_client, "pdf", _pdf(Statement("Corroboration", ALPHA, JAN, 100, (JAN_ROW,))),
    )
    await _ready(db_client, pdf)
    camt = _camt(Statement("Conflicting party", ALPHA, JAN, 100, (JAN_ROW,))).replace(
        b"<RmtInf>",
        b"<RltdPties><Dbtr><Pty><Nm>Orchard Books</Nm></Pty></Dbtr></RltdPties><RmtInf>",
    )
    await _ready(db_client, await _new_import(db_client, "xml", camt))

    for term, kind, is_reviewed in [
        ("Fir Supplies", "party", False), ("Original note", "remittance", False),
        ("Reviewed-Reference", "reference", True),
    ]:
        response = await db_client.post(f"{REVIEW}/search", json={"text": term})
        item, = response.json()["items"]
        assert item["id"] == ledger["entries"][0]["id"] and item["evidence_count"] == 3
        assert "bank_evidence_conflict" in item["reasons"]
        evidence, = item["evidence_matches"]
        field, = evidence["fields"]
        assert field["kind"] == kind and field["reviewed"] == is_reviewed
        assert field["location"]["row"] == 2

    for trap in ("bad-script", "UNMAPPED-SECRET"):
        response = await db_client.post(f"{REVIEW}/search", json={"text": trap})
        assert response.json()["items"] == []
    detail = await _get(db_client, f"{REVIEW}/{item['id']}")
    csv, pdf_observation, _ = detail["observations"]
    assert csv["original"]["reference"] is None
    assert csv["reviewed"]["reference"] == "Reviewed-Reference"
    assert pdf_observation["original"]["booking_date"] is None
    assert pdf_observation["dates"][0]["source_location"]["page"] == 1
    assert "<script>" not in str(detail)
    latest = await _get(db_client, "/api/v1/bank/entries")
    assert [row["id"] for row in latest["entries"]] == [row["id"] for row in ledger["entries"]]
    assert latest["balances"][0]["balance"] == ledger["balances"][0]["balance"] == "120.00"
    missing = await db_client.get(f"{REVIEW}/00000000-0000-0000-0000-000000000001")
    assert missing.status_code == 404 and missing.json()["detail"] == "BANK_ENTRY_NOT_FOUND"
