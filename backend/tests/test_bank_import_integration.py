"""M21 Step 2 statement review on real PostgreSQL and isolated file storage."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pyotp
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_bank_integration import ENTRIES, OPENING, _authenticate, _confirm_path, _register_source

from jai.api import bank as bank_api
from jai.auth.backends import cookie_backend
from jai.config import get_settings
from jai.db import set_rls_company
from jai.models.bank_import import (
    BankImport,
    BankImportFile,
    BankImportRevision,
    BankImportStatementRevision,
)
from jai.models.company import Company
from jai.models.user import User
from jai.schemas.bank_import import (
    BankCandidateRead,
    BankDateObservation,
    BankEvidenceLocation,
    BankImportPreviewRead,
    BankMissingReviewField,
    BankReviewDiagnostic,
    BankStatementGroupRead,
)
from jai.services import bank_import
from jai.services.bank_import import BankImportConflict, save_extraction_result
from jai.services.storage import LocalStorage

pytestmark = pytest.mark.integration

IMPORTS = "/api/v1/bank/imports"
CSV = (
    b"booking,value,card_date,amount,balance_after\n"
    b"2026-11-02,2026-11-02,2026-10-31,-4.20,-14.20\n"
    b",,2026-11-10,1.20,-13.00\n"
)
EXACT_AMOUNT = "900719925474099.01"


class TestBankFileStorage(LocalStorage):
    __test__ = False
    fail_after_save = False
    open_count = 0

    def save(self, namespace: str, key: str, content: bytes, content_type: str) -> str:
        if self.fail_after_save:
            super().save(namespace, key, content[: len(content) // 2], content_type)
            raise OSError("synthetic partial file write")
        return super().save(namespace, key, content, content_type)

    def open(self, key: str) -> bytes:
        self.open_count += 1
        return super().open(key)

    def files(self) -> list[Path]:
        return [file for file in self.root.rglob("*") if file.is_file()]


@pytest.fixture
def statement_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestBankFileStorage:
    storage = TestBankFileStorage(str(tmp_path))
    monkeypatch.setattr(bank_api, "get_storage", lambda: storage)
    return storage


async def _upload(
    client: AsyncClient,
    source_id: str | None = None,
    *,
    filename: str = "合成对账单.csv",
    content: bytes = CSV,
    content_type: str = "text/csv",
) -> Response:
    data = {"source_id": source_id} if source_id else {}
    return await client.post(IMPORTS, files={"file": (filename, content, content_type)}, data=data)


def _group(source_id: str | None = None) -> BankStatementGroupRead:
    return BankStatementGroupRead(
        id=uuid4(),
        source_id=UUID(source_id) if source_id else None,
        account_identifier="SYNTHETIC-A",
        currency="EUR",
        coverage_start=date(2026, 11, 1),
        coverage_end=date(2026, 11, 30),
        opening_balance=Decimal("-10.00"),
        closing_balance=Decimal("-13.00"),
        source_location=BankEvidenceLocation(kind="ROW", row=1),
        completeness="COMPLETE",
        diagnostics=[],
        candidates=[
            BankCandidateRead(
                id=uuid4(),
                source_location=BankEvidenceLocation(kind="ROW", row=2),
                date_observations=[
                    BankDateObservation(
                        source_label=label,
                        raw_value=day.isoformat(),
                        meaning=meaning,
                        observed_date=day,
                    )
                    for label, day, meaning in (
                        ("Booking", date(2026, 11, 2), "BOOKING"),
                        ("Value", date(2026, 11, 2), "VALUE"),
                        ("Card date", date(2026, 10, 31), "TRANSACTION"),
                    )
                ],
                booking_date=date(2026, 11, 2),
                value_date=date(2026, 11, 2),
                transaction_date=date(2026, 10, 31),
                amount=Decimal("-4.20"),
                balance_before=Decimal("-10.00"),
                balance_after=Decimal("-14.20"),
                description="Synthetic card payment",
                reference="TEST-A",
            ),
            BankCandidateRead(
                id=uuid4(),
                source_location=BankEvidenceLocation(kind="ROW", row=3),
                date_observations=[
                    BankDateObservation(
                        source_label="Card date",
                        raw_value="2026-11-10",
                        meaning="TRANSACTION",
                        observed_date=date(2026, 11, 10),
                    )
                ],
                booking_date=None,
                value_date=None,
                transaction_date=date(2026, 11, 10),
                amount=Decimal("1.20"),
                balance_before=Decimal("-14.20"),
                balance_after=Decimal("-13.00"),
                description=None,
                reference=None,
            ),
        ],
    )


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    company_id: UUID,
    import_id: str,
    expected_version: int,
    *groups: BankStatementGroupRead,
    diagnostics: list[BankReviewDiagnostic] | None = None,
) -> BankImportPreviewRead:
    async with factory() as session:
        return await save_extraction_result(
            session, company_id, UUID(import_id), expected_version, list(groups), diagnostics or []
        )


def _changes(
    group: BankStatementGroupRead,
    row_changes: dict[str, object],
    expected: int = 2,
    **group_changes: object,
) -> dict[str, object]:
    return {
        "expected_review_version": expected,
        "reason": "Checked the synthetic original",
        "statements": [
            {
                "id": str(group.id),
                **group_changes,
                "candidates": [{"id": str(group.candidates[0].id), **row_changes}],
            }
        ],
    }


async def test_original_review_and_discard_leave_ledger_unchanged(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    assert (await db_client.get(IMPORTS)).status_code == 401
    company_id, actor_id = await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    assert (
        await db_client.post(
            _confirm_path(source_id),
            json={
                **OPENING,
                "balance": "-10.00",
            },
        )
    ).status_code == 200
    before = (await db_client.get(ENTRIES)).json()
    assert before["entries"] == []
    assert before["balances"][0]["balance"] == "-10.00"
    assert (await db_client.get(IMPORTS)).json() == {"items": []}

    upload = await _upload(db_client, source_id)
    assert upload.status_code == 200, upload.text
    assert upload.json()["duplicate"] is False
    item = upload.json()["item"]
    import_id = item["id"]
    path = f"{IMPORTS}/{import_id}"
    assert item["review_version"] == 1
    assert item["status"] == "PENDING_EXTRACTION"
    assert item["completeness"] == "PENDING"
    assert item["file"]["sha256"] == hashlib.sha256(CSV).hexdigest()
    assert item["file"]["size_bytes"] == len(CSV)
    assert item["file"]["filename"] == "合成对账单.csv"
    assert item["file"]["format"] == "CSV"

    original = await db_client.get(f"{path}/original")
    assert original.status_code == 200
    assert original.content == CSV
    assert original.headers["content-type"] == "application/octet-stream"
    assert original.headers["x-content-type-options"] == "nosniff"
    assert original.headers["cache-control"] == "private, no-store"
    assert "filename*=UTF-8''%E5%90%88" in original.headers["content-disposition"]
    assert len(statement_storage.files()) == 1
    assert (await db_client.get(f"{path}/preview")).json() == {
        **item,
        "diagnostics": [],
        "statements": [],
        "pdf": None,
    }
    assert (await db_client.get(ENTRIES)).json() == before

    untouched = _group(source_id)
    group = _group().model_copy(
        update={
            "coverage_start": None,
            "diagnostics": [
                BankReviewDiagnostic(
                    code="SYNTHETIC_DATE",
                    severity="WARNING",
                    message="Check the booking date.",
                    location=BankEvidenceLocation(kind="ROW", row=2),
                )
            ],
        }
    )
    extracted = await _seed(runtime_session_maker, company_id, import_id, 1, group, untouched)
    assert extracted.review_version == 2
    assert extracted.status == "NEEDS_REVIEW"
    assert extracted.statements[0].completeness == "INCOMPLETE"
    assert extracted.statements[1].completeness == "COMPLETE"
    assert (await db_client.get(f"{path}/preview")).json() == extracted.model_dump(mode="json")

    revision = _changes(
        group,
        {"amount": EXACT_AMOUNT, "booking_date": "2026-11-03", "reference": None},
        source_id=source_id,
        coverage_start="2026-11-01",
    )
    correction = await db_client.patch(f"{path}/review", json=revision)
    assert correction.status_code == 200, correction.text
    current = correction.json()
    assert current["review_version"] == 3
    assert current["status"] == "READY"
    first, second = current["statements"]
    assert second == untouched.model_dump(mode="json")
    assert {
        issue.missing_field.field for issue in extracted.statements[0].diagnostics
        if issue.missing_field is not None
    } == {"source_id", "coverage_start"}
    assert first["diagnostics"] == [
        issue.model_dump(mode="json") for issue in group.diagnostics
    ]
    original_row = group.candidates[0].model_dump(mode="json")
    assert first["candidates"][0] == {
        **original_row,
        "amount": EXACT_AMOUNT,
        "booking_date": "2026-11-03",
        "reference": None,
    }
    assert first["candidates"][1]["booking_date"] is None
    assert first["candidates"][1]["value_date"] is None
    assert first["candidates"][1]["transaction_date"] == "2026-11-10"
    expected_conflict = {
        "detail": {
            "code": "BANK_IMPORT_VERSION_CONFLICT",
            "current_review_version": 3,
            "status": "READY",
        }
    }
    stale_revision = await db_client.patch(f"{path}/review", json=revision)
    stale_discard = await db_client.post(f"{path}/discard", json={"expected_review_version": 2})
    assert stale_revision.status_code == stale_discard.status_code == 409
    assert stale_revision.json() == stale_discard.json() == expected_conflict
    assert (await db_client.get(ENTRIES)).json() == before

    discard = await db_client.post(f"{path}/discard", json={"expected_review_version": 3})
    assert discard.status_code == 200, discard.text
    closed = discard.json()
    assert closed == {**current, "review_version": 4, "status": "DISCARDED"}
    discard_again = await db_client.post(f"{path}/discard", json={"expected_review_version": 4})
    assert discard_again.status_code == 409
    assert discard_again.json() == {
        "detail": {
            "code": "BANK_IMPORT_NOT_EDITABLE",
            "current_review_version": 4,
            "status": "DISCARDED",
        }
    }
    duplicate = await _upload(db_client, filename="replacement-name.csv")
    assert duplicate.status_code == 200
    retained_summary = {key: closed[key] for key in item}
    assert duplicate.json() == {"item": retained_summary, "duplicate": True}
    assert (await db_client.get(IMPORTS)).json() == {"items": [retained_summary]}
    assert (await db_client.get(f"{path}/original")).content == CSV
    assert (await db_client.get(f"{path}/preview")).json() == closed
    assert len(statement_storage.files()) == 1
    assert (await db_client.get(ENTRIES)).json() == before
    report = await db_client.get(
        "/api/v1/reports/profit-loss", params={"from": "2026-01-01", "to": "2026-12-31"}
    )
    assert report.status_code == 200
    assert Decimal(report.json()["profit"]) == 0

    async with admin_session_maker() as session:
        review = list(
            await session.scalars(select(BankImportRevision).order_by(BankImportRevision.version))
        )
        assert [(r.version, r.operation, r.actor_id) for r in review] == [
            (1, "UPLOAD", actor_id),
            (2, "EXTRACTION", None),
            (3, "OWNER_REVISION", actor_id),
            (4, "DISCARD", actor_id),
        ]
        assert [r.statement_count for r in review] == [0, 2, 2, 2]
        assert review[2].reason == revision["reason"]
        snapshots = (
            await session.scalars(
                select(BankImportStatementRevision).order_by(
                    BankImportStatementRevision.version, BankImportStatementRevision.position
                )
            )
        ).all()
        assert [
            (row.version, row.position, str(row.statement_id), row.source_id, row.observations)
            for row in snapshots
        ] == [
            (
                version,
                position,
                statement["id"],
                UUID(statement["source_id"]) if statement["source_id"] else None,
                {key: value for key, value in statement.items() if key not in {"id", "source_id"}},
            )
            for version, statements in (
                (2, [group.model_dump(mode="json"), untouched.model_dump(mode="json")]),
                (3, current["statements"]),
                (4, closed["statements"]),
            )
            for position, statement in enumerate(statements)
        ]
        for table in ("invoice", "expense", "payment", "external_sale"):
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0


@pytest.mark.parametrize("group_count", [0, 2])
async def test_published_review_rejects_an_additional_group(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    group_count: int,
) -> None:
    company_id, _ = await _authenticate(db_client)
    uploaded = await _upload(db_client)
    assert uploaded.status_code == 200, uploaded.text
    import_id = uploaded.json()["item"]["id"]
    path = f"{IMPORTS}/{import_id}"
    if group_count:
        extracted = await _seed(
            runtime_session_maker, company_id, import_id, 1, *(_group() for _ in range(group_count))
        )
        discarded = await db_client.post(
            f"{path}/discard", json={"expected_review_version": extracted.review_version}
        )
        assert discarded.status_code == 200, discarded.text
    before = (await db_client.get(f"{path}/preview")).json()
    assert len(before["statements"]) == group_count

    group = _group()
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        session.add(
            BankImportStatementRevision(
                company_id=company_id,
                import_id=UUID(import_id),
                version=before["review_version"],
                statement_id=group.id,
                position=group_count,
                observations=group.model_dump(mode="json", exclude={"id", "source_id"}),
            )
        )
        with pytest.raises(IntegrityError, match="statement position exceeds declared count"):
            await session.commit()

    assert (await db_client.get(f"{path}/preview")).json() == before


async def test_incomplete_review_statement_set_cannot_commit(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, _ = await _authenticate(db_client)
    uploaded = await _upload(db_client)
    assert uploaded.status_code == 200, uploaded.text
    import_id = uploaded.json()["item"]["id"]
    path = f"{IMPORTS}/{import_id}"
    before = (await db_client.get(f"{path}/preview")).json()

    group = _group()
    async with runtime_session_maker() as session:
        await set_rls_company(session, company_id)
        session.add(
            BankImportRevision(
                company_id=company_id,
                import_id=UUID(import_id),
                version=2,
                statement_count=2,
                operation="EXTRACTION",
                status="READY",
                completeness="COMPLETE",
                diagnostics=[],
            )
        )
        await session.flush()
        session.add(
            BankImportStatementRevision(
                company_id=company_id,
                import_id=UUID(import_id),
                version=2,
                statement_id=group.id,
                position=0,
                observations=group.model_dump(mode="json", exclude={"id", "source_id"}),
            )
        )
        await session.flush()
        with pytest.raises(IntegrityError, match="must contain its declared statement count"):
            await session.commit()

    assert (await db_client.get(f"{path}/preview")).json() == before
    extracted = await _seed(runtime_session_maker, company_id, import_id, 1, group, _group())
    assert extracted.review_version == 2
    assert len(extracted.statements) == 2


async def test_upload_rejects_unsupported_empty_and_large_files(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _authenticate(db_client)
    for filename, content, content_type in (
        ("statement.exe", CSV, "application/octet-stream"),
        ("statement.pdf", b"Not actually a PDF", "application/pdf"),
        ("statement.csv", b"%PDF-1.6\n", "text/csv"),
        ("statement.xml", b"<html>not a statement</html>", "text/xml"),
        ("statement.csv", CSV, "image/png"),
    ):
        response = await _upload(
            db_client, filename=filename, content=content, content_type=content_type
        )
        assert response.status_code == 415, response.text
        assert response.json() == {"detail": "BANK_IMPORT_FORMAT"}
    empty = await _upload(db_client, content=b"")
    assert empty.status_code == 400
    assert empty.json() == {"detail": "BANK_IMPORT_EMPTY_FILE"}
    monkeypatch.setattr(get_settings(), "max_bank_statement_bytes", 16)
    large = await _upload(db_client)
    assert large.status_code == 413
    assert large.json() == {"detail": "BANK_IMPORT_FILE_TOO_LARGE"}
    assert (await db_client.get(IMPORTS)).json() == {"items": []}
    assert statement_storage.files() == []


@pytest.mark.parametrize(
    ("filename", "content", "media_type", "format_name"),
    [
        ("synthetic.xml", b"<?xml version='1.0'?><synthetic/>", "text/xml", "CAMT"),
        ("SYNTHETIC.PDF", b"%PDF-1.6\n% only signature for intake\n", "application/pdf", "PDF"),
    ],
)
async def test_supported_originals_are_retained_when_no_candidates_are_available(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    filename: str,
    content: bytes,
    media_type: str,
    format_name: str,
) -> None:
    await _authenticate(db_client)
    response = await _upload(db_client, filename=filename, content=content, content_type=media_type)
    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["file"]["format"] == format_name
    path = f"{IMPORTS}/{item['id']}"
    preview = (await db_client.get(f"{path}/preview")).json()
    assert preview["statements"] == []
    if format_name == "CAMT":
        assert item["status"] == "NEEDS_REVIEW" and item["review_version"] == 2
        assert [issue["code"] for issue in preview["diagnostics"]] == [
            "BANK_CAMT_UNSUPPORTED_VERSION"
        ]
    else:
        assert item["status"] == "NEEDS_REVIEW" and item["review_version"] == 2
        assert preview["pdf"]["total_pages"] == 0
        assert [issue["code"] for issue in preview["diagnostics"]] == [
            "BANK_PDF_UNREADABLE_DOCUMENT"
        ]
    assert (await db_client.get(f"{path}/original")).content == content


@pytest.mark.parametrize("failure", ["storage", "storage-and-rollback", "commit"])
async def test_upload_rolls_back_file_and_database_and_can_retry(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    await _authenticate(db_client)
    rollback = AsyncSession.rollback

    async def fail_commit(_session: AsyncSession) -> None:
        assert len(statement_storage.files()) == 1
        raise RuntimeError("synthetic commit failure")

    async def lose_rollback_acknowledgement(session: AsyncSession) -> None:
        await rollback(session)
        raise OSError("synthetic lost ROLLBACK acknowledgement")

    with monkeypatch.context() as patch:
        if failure == "storage-and-rollback":
            patch.setattr(AsyncSession, "rollback", lose_rollback_acknowledgement)
        if failure in {"storage", "storage-and-rollback"}:
            patch.setattr(statement_storage, "fail_after_save", True)
            with pytest.raises(OSError, match="synthetic partial file write"):
                await _upload(db_client)
        else:
            patch.setattr(AsyncSession, "commit", fail_commit)
            with pytest.raises(RuntimeError, match="synthetic commit failure"):
                await _upload(db_client)

    assert statement_storage.files() == []
    assert (await db_client.get(IMPORTS)).json() == {"items": []}
    async with admin_session_maker() as session:
        for model in (BankImport, BankImportFile, BankImportRevision):
            assert (await session.scalars(select(model))).all() == []
    retry = await _upload(db_client)
    assert retry.status_code == 200, retry.text
    assert retry.json()["duplicate"] is False
    item = retry.json()["item"]
    assert item["file"]["sha256"] == hashlib.sha256(CSV).hexdigest()
    assert (await db_client.get(IMPORTS)).json() == {"items": [item]}
    original = await db_client.get(f"{IMPORTS}/{item['id']}/original")
    assert original.status_code == 200 and original.content == CSV
    assert len(statement_storage.files()) == 1


@pytest.mark.parametrize(
    "retained_content", [CSV, CSV[:40], b"x" * len(CSV)], ids=["intact", "partial", "wrong-bytes"]
)
async def test_upload_can_reuse_unregistered_original_after_verification_outage(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    retained_content: bytes,
) -> None:
    await _authenticate(db_client)
    rollback = AsyncSession.rollback
    failed_session: AsyncSession | None = None
    rolled_back = False
    verification_failed = False

    async def fail_commit(session: AsyncSession) -> None:
        nonlocal failed_session
        assert [file.read_bytes() for file in statement_storage.files()] == [CSV]
        failed_session = session
        raise OSError("synthetic failure before sending COMMIT")

    async def complete_rollback(session: AsyncSession) -> None:
        nonlocal rolled_back
        await rollback(session)
        if session is failed_session:
            rolled_back = True

    async def fail_verification(session: AsyncSession, company_id: UUID) -> None:
        nonlocal verification_failed
        if session is failed_session:
            assert rolled_back
            verification_failed = True
            raise OSError("synthetic verification outage")
        await set_rls_company(session, company_id)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail_commit)
        patch.setattr(AsyncSession, "rollback", complete_rollback)
        patch.setattr(bank_import, "set_rls_company", fail_verification)
        with pytest.raises(OSError, match="synthetic failure before sending COMMIT"):
            await _upload(db_client, filename="failed.csv")

    assert rolled_back and verification_failed
    (retained_file,) = statement_storage.files()
    assert retained_file.read_bytes() == CSV
    assert (await db_client.get(IMPORTS)).json() == {"items": []}
    if retained_content != CSV:
        retained_file.write_bytes(retained_content)

    retry = await _upload(db_client, filename="recovered.csv")
    assert retry.status_code == 200, retry.text
    item = retry.json()["item"]
    assert retry.json()["duplicate"] is False
    assert item["file"]["filename"] == "recovered.csv"
    assert item["file"]["sha256"] == hashlib.sha256(CSV).hexdigest()
    assert (await db_client.get(IMPORTS)).json() == {"items": [item]}
    original = await db_client.get(f"{IMPORTS}/{item['id']}/original")
    assert original.status_code == 200 and original.content == CSV
    assert statement_storage.files() == [retained_file]
    assert retained_file.read_bytes() == CSV
    async with admin_session_maker() as session:
        (file,) = (await session.scalars(select(BankImportFile))).all()
        assert file.storage_key == str(retained_file.relative_to(statement_storage.root))


@pytest.mark.parametrize("failure", ["storage", "commit"])
async def test_upload_verification_preserves_original_claimed_by_concurrent_retry(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    admin_session_maker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    await _authenticate(db_client)
    commit = AsyncSession.commit
    rollback = AsyncSession.rollback
    rollback_finished = asyncio.Event()
    retry_holds_lock = asyncio.Event()
    allow_retry_commit = asyncio.Event()
    verification_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    failed_session: AsyncSession | None = None

    async def coordinate_commit(session: AsyncSession) -> None:
        nonlocal failed_session
        if failed_session is None:
            assert failure == "commit"
            failed_session = session
            raise OSError("synthetic failure before sending COMMIT")
        retry_holds_lock.set()
        await allow_retry_commit.wait()
        await commit(session)

    async def coordinate_rollback(session: AsyncSession) -> None:
        nonlocal failed_session
        await rollback(session)
        if failed_session is None:
            assert failure == "storage"
            failed_session = session
            statement_storage.fail_after_save = False
        if session is failed_session:
            rollback_finished.set()
            await retry_holds_lock.wait()

    async def observe_verification(session: AsyncSession, company_id: UUID) -> None:
        await set_rls_company(session, company_id)
        if session is failed_session:
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert isinstance(pid, int)
            verification_pid.set_result(pid)

    async def upload_that_fails() -> None:
        reason = (
            "synthetic partial file write"
            if failure == "storage"
            else "synthetic failure before sending COMMIT"
        )
        with pytest.raises(OSError, match=reason):
            await _upload(db_client, filename="failed.csv")

    with monkeypatch.context() as patch:
        patch.setattr(statement_storage, "fail_after_save", failure == "storage")
        patch.setattr(AsyncSession, "commit", coordinate_commit)
        patch.setattr(AsyncSession, "rollback", coordinate_rollback)
        patch.setattr(bank_import, "set_rls_company", observe_verification)
        async with asyncio.timeout(10), asyncio.TaskGroup() as uploads:
            initial = uploads.create_task(upload_that_fails())
            await rollback_finished.wait()
            (failed_file,) = statement_storage.files()
            retry_task = uploads.create_task(_upload(db_client, filename="retry.csv"))
            pid = await verification_pid
            assert statement_storage.files() == [failed_file]
            assert failed_file.read_bytes() == CSV
            waited_for_retry = False
            async with admin_session_maker() as session:
                while not initial.done():
                    waited_for_retry = await session.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
                    )
                    if waited_for_retry:
                        break
                    await asyncio.sleep(0.01)
            allow_retry_commit.set()

    retry = retry_task.result()
    assert retry.status_code == 200, retry.text
    item = retry.json()["item"]
    assert retry.json()["duplicate"] is False
    assert item["file"]["filename"] == "retry.csv"
    assert item["file"]["sha256"] == hashlib.sha256(CSV).hexdigest()
    assert (await db_client.get(IMPORTS)).json() == {"items": [item]}
    original = await db_client.get(f"{IMPORTS}/{item['id']}/original")
    assert original.status_code == 200 and original.content == CSV
    assert statement_storage.files() == [failed_file]
    assert waited_for_retry


@pytest.mark.parametrize("verification_available", [True, False])
async def test_upload_keeps_registered_original_when_commit_acknowledgement_is_lost(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    verification_available: bool,
) -> None:
    await _authenticate(db_client)
    commit = AsyncSession.commit
    committed_session = None

    async def lose_acknowledgement(session: AsyncSession) -> None:
        nonlocal committed_session
        await commit(session)
        if committed_session is None:
            committed_session = session
            raise OSError("synthetic lost COMMIT acknowledgement")

    async def set_company(session: AsyncSession, company_id: UUID) -> None:
        if session is committed_session and not verification_available:
            raise OSError("synthetic verification outage")
        await set_rls_company(session, company_id)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", lose_acknowledgement)
        patch.setattr(bank_import, "set_rls_company", set_company)
        with pytest.raises(OSError, match="synthetic lost COMMIT acknowledgement"):
            await _upload(db_client)

    (item,) = (await db_client.get(IMPORTS)).json()["items"]
    assert item["status"] == "PENDING_EXTRACTION"
    assert item["review_version"] == 1
    assert item["file"]["sha256"] == hashlib.sha256(CSV).hexdigest()
    first_retry, second_retry = await asyncio.gather(
        _upload(db_client, filename="first-retry.csv"),
        _upload(db_client, filename="second-retry.csv"),
    )
    for retry in (first_retry, second_retry):
        assert retry.status_code == 200, retry.text
        assert retry.json() == {"item": item, "duplicate": True}
    original = await db_client.get(f"{IMPORTS}/{item['id']}/original")
    assert original.status_code == 200 and original.content == CSV
    assert [file.read_bytes() for file in statement_storage.files()] == [CSV]


async def test_duplicate_preserves_registered_legacy_original_key(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, owner_id = await _authenticate(db_client)
    import_id, file_id = uuid4(), uuid4()
    relative_key = f"{company_id}/{import_id}/{file_id}.csv"
    legacy_key = statement_storage.save("bank-statements", relative_key, CSV, "text/csv")
    async with admin_session_maker() as session:
        session.add(
            BankImport(
                id=import_id,
                company_id=company_id,
                sha256=hashlib.sha256(CSV).hexdigest(),
                created_by=owner_id,
            )
        )
        await session.flush()
        session.add_all(
            [
                BankImportFile(
                    company_id=company_id,
                    import_id=import_id,
                    id=file_id,
                    filename="legacy.csv",
                    format="CSV",
                    content_type="text/csv",
                    size_bytes=len(CSV),
                    storage_key=legacy_key,
                ),
                BankImportRevision(
                    company_id=company_id,
                    import_id=import_id,
                    version=1,
                    statement_count=0,
                    operation="UPLOAD",
                    status="PENDING_EXTRACTION",
                    completeness="PENDING",
                    diagnostics=[],
                    actor_id=owner_id,
                ),
            ]
        )
        await session.commit()

    (item,) = (await db_client.get(IMPORTS)).json()["items"]
    retry = await _upload(db_client, filename="new-name.csv")
    assert retry.status_code == 200, retry.text
    assert retry.json() == {"item": item, "duplicate": True}
    original = await db_client.get(f"{IMPORTS}/{import_id}/original")
    assert original.status_code == 200 and original.content == CSV
    assert statement_storage.files() == [statement_storage.root / legacy_key]
    async with admin_session_maker() as session:
        (file,) = (await session.scalars(select(BankImportFile))).all()
        assert file.storage_key == legacy_key


async def test_concurrent_duplicate_and_expired_extraction(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, _ = await _authenticate(db_client)
    one, two = await asyncio.gather(
        _upload(db_client, filename="first.csv"), _upload(db_client, filename="second.csv")
    )
    assert one.status_code == two.status_code == 200
    assert one.json()["item"] == two.json()["item"]
    assert {one.json()["duplicate"], two.json()["duplicate"]} == {True, False}
    assert len(statement_storage.files()) == 1
    import_id = one.json()["item"]["id"]

    discard = await db_client.post(
        f"{IMPORTS}/{import_id}/discard", json={"expected_review_version": 1}
    )
    assert discard.status_code == 200
    assert discard.json()["status"] == "DISCARDED"
    with pytest.raises(BankImportConflict) as stale:
        await _seed(runtime_session_maker, company_id, import_id, 1, _group())
    assert stale.value.detail.code == "BANK_IMPORT_VERSION_CONFLICT"
    assert stale.value.detail.current_review_version == 2
    assert stale.value.detail.status == "DISCARDED"
    assert (await db_client.get(f"{IMPORTS}/{import_id}/preview")).json() == discard.json()


async def test_revision_validates_exact_money_and_date_only_and_rejects_stale_extraction(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, _ = await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    uploaded = await _upload(db_client)
    assert uploaded.status_code == 200
    import_id = uploaded.json()["item"]["id"]
    path = f"{IMPORTS}/{import_id}"
    group = _group(source_id)
    extracted = await _seed(runtime_session_maker, company_id, import_id, 1, group)

    for invalid in (
        {"amount": 900719925474099.01},
        {"amount": "0.010000000000000000000000000000000001"},
        {"amount": "999999999999999.999999999999999999999999999999"},
        {"amount": "NaN"},
        {"amount": "1e-2"},
        {"booking_date": 0},
        {"booking_date": "2026-11-02T00:00:00Z"},
        {"value_date": "2026-02-30"},
        {"transaction_date": "2026-11-02T00:00:00+05:00"},
        {"description": "bad\x00text"},
    ):
        invalid_revision = await db_client.patch(f"{path}/review", json=_changes(group, invalid))
        assert invalid_revision.status_code == 422, invalid_revision.text
    reversed_coverage = await db_client.patch(
        f"{path}/review",
        json=_changes(group, {"reference": "new"}, coverage_start="2026-12-01"),
    )
    assert reversed_coverage.status_code == 400
    assert reversed_coverage.json() == {"detail": "BANK_IMPORT_COVERAGE_ORDER"}
    unknown_row = await db_client.patch(
        f"{path}/review", json=_changes(group, {"id": str(uuid4()), "amount": "0.00"})
    )
    assert unknown_row.status_code == 404
    assert (await db_client.get(f"{path}/preview")).json() == extracted.model_dump(mode="json")

    revision = _changes(group, {"description": "Reviewed from original"})
    one, two = await asyncio.gather(
        db_client.patch(f"{path}/review", json=revision),
        db_client.patch(f"{path}/review", json=revision),
    )
    assert {one.status_code, two.status_code} == {200, 409}
    successful = one if one.status_code == 200 else two
    stale = two if one.status_code == 200 else one
    assert stale.json()["detail"]["current_review_version"] == 3
    for version, code in ((1, "BANK_IMPORT_VERSION_CONFLICT"), (3, "BANK_IMPORT_NOT_EDITABLE")):
        with pytest.raises(BankImportConflict) as failure:
            await _seed(runtime_session_maker, company_id, import_id, version, group)
        assert failure.value.detail.code == code
        assert failure.value.detail.current_review_version == 3
    assert (await db_client.get(f"{path}/preview")).json() == successful.json()


def _missing_amount(group: BankStatementGroupRead) -> BankReviewDiagnostic:
    candidate = group.candidates[0]
    candidate.amount = None
    return BankReviewDiagnostic(
        code="MISSING_AMOUNT",
        severity="BLOCKING",
        message="Read the missing amount from the original row.",
        location=candidate.source_location,
        missing_field=BankMissingReviewField(
            statement_id=group.id, candidate_id=candidate.id, field="amount"
        ),
    )


@pytest.mark.parametrize("extraction_complete", [None, True])
async def test_revision_resolves_only_the_targeted_missing_value_and_preserves_history(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
    extraction_complete: bool | None,
) -> None:
    company_id, actor_id = await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    upload = await _upload(db_client)
    assert upload.status_code == 200, upload.text
    import_id = upload.json()["item"]["id"]
    path = f"{IMPORTS}/{import_id}"
    group = _group(source_id)
    if extraction_complete:
        group.completeness = "INCOMPLETE"
        group.extraction_complete = True
    missing_amount = _missing_amount(group)
    group.diagnostics = [missing_amount]

    extracted = await _seed(
        runtime_session_maker, company_id, import_id, 1, group, diagnostics=[missing_amount]
    )
    assert extracted.status == "NEEDS_REVIEW"
    assert extracted.statements[0].completeness == "INCOMPLETE"
    assert extracted.diagnostics == extracted.statements[0].diagnostics == [missing_amount]

    wrong_row = await db_client.patch(
        f"{path}/review",
        json=_changes(group, {"id": str(group.candidates[1].id), "amount": "1.20"}),
    )
    assert wrong_row.status_code == 200, wrong_row.text
    assert wrong_row.json()["status"] == "NEEDS_REVIEW"
    assert wrong_row.json()["diagnostics"] == extracted.model_dump(mode="json")["diagnostics"]

    correction = _changes(group, {"amount": "-4.20"}, expected=3)
    corrected = await db_client.patch(f"{path}/review", json=correction)
    assert corrected.status_code == 200, corrected.text
    ready = corrected.json()
    assert ready["review_version"] == 4
    assert ready["status"] == "READY"
    assert ready["completeness"] == ready["statements"][0]["completeness"] == "COMPLETE"
    assert ready["diagnostics"] == ready["statements"][0]["diagnostics"] == []
    assert ready["statements"][0]["candidates"][0] == {
        **group.candidates[0].model_dump(mode="json"),
        "amount": "-4.20",
    }
    assert (await db_client.get(f"{path}/preview")).json() == ready
    assert (await db_client.get(IMPORTS)).json()["items"][0]["status"] == "READY"

    cleared = await db_client.patch(
        f"{path}/review", json=_changes(group, {"amount": None}, expected=4)
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["status"] == "NEEDS_REVIEW"
    assert cleared.json()["diagnostics"] == extracted.model_dump(mode="json")["diagnostics"]

    async with admin_session_maker() as session:
        revisions = await session.scalars(
            select(BankImportRevision)
            .where(BankImportRevision.version.in_([2, 4]))
            .order_by(BankImportRevision.version)
        )
        original, revised = revisions.all()
        expected_diagnostics = [missing_amount.model_dump(mode="json")]
        assert original.diagnostics == revised.diagnostics == expected_diagnostics
        assert revised.actor_id == actor_id and revised.reason == correction["reason"]
        statements = await session.scalars(
            select(BankImportStatementRevision)
            .where(BankImportStatementRevision.version.in_([2, 4]))
            .order_by(BankImportStatementRevision.version)
        )
        initial, amended = statements.all()
        assert initial.observations["diagnostics"] == amended.observations["diagnostics"]
        assert initial.observations["candidates"][0] == group.candidates[0].model_dump(mode="json")
        assert amended.observations["candidates"][0]["amount"] == "-4.20"


async def test_fixing_a_candidate_leaves_unresolved_pages_and_other_account_coverage_blocking(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, _ = await _authenticate(db_client)
    source = (await _register_source(db_client))["id"]
    upload = await _upload(db_client)
    assert upload.status_code == 200, upload.text
    import_id = upload.json()["item"]["id"]
    group = _group(source)
    incomplete_pdf = _group(source)
    incomplete_pdf.extraction_complete = False
    missing_page = BankReviewDiagnostic(
        code="MISSING_PAGE", severity="BLOCKING", message="Page 4 is absent."
    )
    incomplete_pdf.diagnostics = [_missing_amount(incomplete_pdf), missing_page]
    unknown_period = _group()
    unknown_period.coverage_start = None
    unknown_period.coverage_end = None
    unknown_period.diagnostics = [
        BankReviewDiagnostic(
            code="MISSING_COVERAGE_START",
            severity="BLOCKING",
            message="Read the coverage start from the original.",
            missing_field=BankMissingReviewField(
                statement_id=unknown_period.id, field="coverage_start"
            ),
        )
    ]
    group.diagnostics = [_missing_amount(group)]
    await _seed(
        runtime_session_maker, company_id, import_id, 1, group, incomplete_pdf, unknown_period
    )
    path = f"{IMPORTS}/{import_id}"
    revised = await db_client.patch(
        f"{path}/review",
        json={
            "expected_review_version": 2,
            "reason": "Checked amounts and start date",
            "statements": [
                {
                    "id": str(target.id),
                    "candidates": [{"id": str(target.candidates[0].id), "amount": "-4.20"}],
                }
                for target in (group, incomplete_pdf)
            ]
            + [{"id": str(unknown_period.id), "coverage_start": "2026-11-01"}],
        },
    )
    assert revised.status_code == 200, revised.text
    current = revised.json()
    assert current["status"] == "NEEDS_REVIEW"
    corrected, pages, period = current["statements"]
    assert corrected["completeness"] == "COMPLETE" and corrected["diagnostics"] == []
    assert pages["completeness"] == "INCOMPLETE"
    assert pages["diagnostics"] == [missing_page.model_dump(mode="json")]
    assert period["completeness"] == "INCOMPLETE"
    assert {issue["missing_field"]["field"] for issue in period["diagnostics"]} == {
        "source_id", "coverage_end",
    }
    assert period["coverage_end"] is None and period["source_id"] is None
    assert (await db_client.get(f"{path}/preview")).json() == current


async def test_foreign_source_and_file_are_inaccessible_even_for_owner(
    db_client: AsyncClient,
    statement_storage: TestBankFileStorage,
    runtime_session_maker: async_sessionmaker[AsyncSession],
    admin_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    company_id, _ = await _authenticate(db_client)
    source_id = (await _register_source(db_client))["id"]
    original = await _upload(db_client, source_id)
    assert original.status_code == 200
    private_import = original.json()["item"]["id"]
    foreign_path = f"{IMPORTS}/{private_import}"
    await _seed(runtime_session_maker, company_id, private_import, 1, _group(source_id))

    async with admin_session_maker() as session:
        company = Company(name="Other synthetic company", base_currency="EUR")
        session.add(company)
        await session.flush()
        owner = User(
            email="other-bank-owner@example.com",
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

    opened_before = statement_storage.open_count
    assert (await db_client.get(IMPORTS)).json() == {"items": []}
    assert (await db_client.get(f"{foreign_path}/original")).status_code == 404
    assert statement_storage.open_count == opened_before
    assert (await db_client.get(f"{foreign_path}/preview")).status_code == 404
    assert (
        await db_client.post(f"{foreign_path}/discard", json={"expected_review_version": 2})
    ).status_code == 404
    assert (await _upload(db_client, source_id)).status_code == 404
    assert len(statement_storage.files()) == 1

    own = await _upload(db_client)
    assert own.status_code == 200
    assert own.json()["duplicate"] is False
    assert own.json()["item"]["id"] != private_import
    digest = hashlib.sha256(CSV).hexdigest()
    assert set(statement_storage.files()) == {
        statement_storage.root / "bank-statements" / str(tenant) / digest
        for tenant in (company_id, company.id)
    }
    own_id = own.json()["item"]["id"]
    own_group = _group()
    await _seed(runtime_session_maker, company.id, own_id, 1, own_group)
    cross_assignment = await db_client.patch(
        f"{IMPORTS}/{own_id}/review",
        json=_changes(own_group, {"description": "Synthetic"}, source_id=source_id),
    )
    assert cross_assignment.status_code == 404
    assert (
        await db_client.patch(
            f"{foreign_path}/review", json=_changes(own_group, {"description": "Synthetic"})
        )
    ).status_code == 404

    async with runtime_session_maker() as session:
        await set_rls_company(session, company.id)
        assert {row.import_id for row in await session.scalars(select(BankImportFile))} == {
            UUID(own_id),
        }
        assert {row.import_id for row in await session.scalars(select(BankImportRevision))} == {
            UUID(own_id),
        }
        assert {
            row.import_id for row in await session.scalars(select(BankImportStatementRevision))
        } == {UUID(own_id)}
        session.add(
            BankImportRevision(
                company_id=company.id,
                import_id=UUID(own_id),
                version=3,
                statement_count=1,
                operation="OWNER_REVISION",
                status="READY",
                completeness="COMPLETE",
                diagnostics=[],
            )
        )
        await session.flush()
        session.add(
            BankImportStatementRevision(
                company_id=company.id,
                import_id=UUID(own_id),
                version=3,
                statement_id=uuid4(),
                position=0,
                source_id=UUID(source_id),
                observations={},
            )
        )
        with pytest.raises(IntegrityError, match="fk_bank_import_statement_source"):
            await session.commit()

    async with admin_session_maker() as session:
        with pytest.raises(DBAPIError, match="bank_import_file is append-only"):
            await session.execute(text("UPDATE bank_import_file SET filename = 'synthetic'"))
        await session.rollback()
        with pytest.raises(DBAPIError, match="bank_import_revision is append-only"):
            await session.execute(text("UPDATE bank_import_revision SET reason = 'synthetic'"))
        await session.rollback()
        owner.role = "member"
        session.add(owner)
        await session.commit()
    assert (await db_client.get(IMPORTS)).status_code == 403
    assert (await db_client.get(f"{IMPORTS}/{own_id}/original")).status_code == 403
