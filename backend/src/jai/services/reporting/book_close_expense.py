"""Retain original expense attachments along with the book version they substantiate."""

from datetime import date
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from jai.models.battery import BatteryAnnualUse, BatteryAsset
from jai.models.book_year import BookCloseExpenseAttachmentRecord, BookCloseVersionRecord, BookYear
from jai.models.expense import Expense
from jai.models.expense_attachment import ExpenseAttachment
from jai.models.receipt_inbox import ReceiptInbox
from jai.schemas.book_year import BookCloseEvidence, BookCloseExpenseAttachment
from jai.services.storage import MIME_TO_EXT, Storage

_EXPENSE_SOURCE_KINDS = ("expense", "mileage")


async def resolve_receipt_expense_ids(
    session: AsyncSession, company_id: UUID, year: int, evidence: BookCloseEvidence,
) -> list[UUID]:
    """Resolve receipt sources on the same locked facts as the book close."""
    accrual_expense_ids = {asset.acquisition_expense_id for asset in evidence.fixed_assets}
    accrual_expense_ids.update(
        item.document_id for item in evidence.accrual_sources if item.kind in _EXPENSE_SOURCE_KINDS
    )
    accrual_expense_ids.update(
        item.related_document_id for item in evidence.accrual_sources
        if item.kind == "fixed_asset_depreciation" and item.related_document_id is not None
    )
    year_end = date(year, 12, 31)
    # Q4 VAT uses the confirmed input for the current asset version within its
    # five-year private-use period, even when the acquisition was in an earlier year.
    battery_acquisitions = (
        select(BatteryAsset.acquisition_expense_id)
        .join(BatteryAnnualUse, and_(
            BatteryAnnualUse.company_id == BatteryAsset.company_id,
            BatteryAnnualUse.asset_id == BatteryAsset.id,
        ))
        .where(
            BatteryAsset.in_service_date.between(date(year - 4, 1, 1), year_end),
            BatteryAnnualUse.year == year,
            BatteryAnnualUse.private_use_percentage.is_not(None),
            BatteryAnnualUse.confirmed.is_(True),
            BatteryAnnualUse.calculation_base.is_not(None),
            BatteryAnnualUse.calculation_vat.is_not(None),
            BatteryAnnualUse.asset_version_used == BatteryAsset.version,
        )
    )
    return list(await session.scalars(
        select(Expense.id)
        .where(
            Expense.company_id == company_id,
            Expense.is_draft.is_(False),
            or_(
                Expense.expense_date.between(date(year, 1, 1), year_end),
                Expense.id.in_(accrual_expense_ids),
                Expense.id.in_(battery_acquisitions),
            ),
        )
        .order_by(Expense.id)
    ))


def _attachment_reference(
    attachment: ExpenseAttachment,
    book_year_id: UUID,
    version: int,
    *,
    captured_at_close: bool,
    receipt_inbox_id: UUID | None = None,
) -> BookCloseExpenseAttachmentRecord:
    assert attachment.expense_id is not None
    return BookCloseExpenseAttachmentRecord(
        company_id=attachment.company_id,
        book_year_id=book_year_id,
        version=version,
        attachment_id=attachment.id,
        captured_at_close=captured_at_close,
        expense_id=attachment.expense_id,
        receipt_inbox_id=receipt_inbox_id,
        storage_key=attachment.storage_key,
        filename=attachment.filename,
        mime_type=attachment.mime_type,
        byte_size=attachment.byte_size,
        actor_id=attachment.creator_id,
        added_at=attachment.created_at,
    )


async def capture_expense_attachments(
    session: AsyncSession, record: BookCloseVersionRecord, expense_ids: list[UUID],
) -> None:
    """Pin existing originals for the expense IDs saved in this version."""
    if not expense_ids:
        return
    files = (await session.execute(
        select(ExpenseAttachment, ReceiptInbox.id)
        .outerjoin(ReceiptInbox, and_(
            ReceiptInbox.company_id == ExpenseAttachment.company_id,
            ReceiptInbox.expense_id == ExpenseAttachment.expense_id,
            ReceiptInbox.status == "CONFIRMED",
        ))
        .where(
            ExpenseAttachment.company_id == record.company_id,
            ExpenseAttachment.expense_id.in_(expense_ids),
        ),
    )).tuples()
    for attachment, inbox_id in files:
        # Confirmation transfers metadata without moving its original inbox file.
        # A later direct upload to the same expense has the expense's own prefix.
        from_inbox = inbox_id is not None and attachment.storage_key.startswith(
            f"receipts/{attachment.company_id}/{inbox_id}/",
        )
        session.add(_attachment_reference(
            attachment, record.book_year_id, record.version, captured_at_close=True,
            receipt_inbox_id=inbox_id if from_inbox else None,
        ))
    await session.flush()


async def append_expense_attachment(session: AsyncSession, attachment: ExpenseAttachment) -> None:
    """Attach the uploaded original to its active, frozen book versions."""
    close = BookCloseVersionRecord
    expense_ids = close.payload["receipt_expense_ids"]
    captured = close.payload["at_close_evidence"]
    expense_id = str(attachment.expense_id)
    # A legacy version has only its frozen P&L and register links to establish ownership.
    legacy_membership = or_(
        *(captured["accrual_sources"].contains([
            {"kind": kind, "document_id": expense_id},
        ]) for kind in _EXPENSE_SOURCE_KINDS),
        captured["accrual_sources"].contains([
            {"kind": "fixed_asset_depreciation", "related_document_id": expense_id},
        ]),
        captured["fixed_assets"].contains([{"acquisition_expense_id": expense_id}]),
    )
    records = (await session.execute(
        select(close.book_year_id, close.version)
        .join(BookYear, and_(
            BookYear.company_id == close.company_id,
            BookYear.id == close.book_year_id,
            BookYear.active_close_version == close.version,
        ))
        .where(or_(
            expense_ids.contains([expense_id]),
            and_(expense_ids.astext.is_(None), legacy_membership),
        )),
    )).tuples()
    session.add_all(
        _attachment_reference(attachment, book_year_id, version, captured_at_close=False)
        for book_year_id, version in records
    )


async def unarchived_attachment_keys(session: AsyncSession, keys: list[str]) -> list[str]:
    """Get files safe to clean up while still holding the company book write lock."""
    if not keys:
        return keys
    record = BookCloseExpenseAttachmentRecord
    archived = set(await session.scalars(
        select(record.storage_key).where(record.storage_key.in_(keys)),
    ))
    return [key for key in keys if key not in archived]


async def read_attachment_references(
    session: AsyncSession, book_year_id: UUID, version: int,
) -> list[BookCloseExpenseAttachmentRecord]:
    record = BookCloseExpenseAttachmentRecord
    return list(await session.scalars(
        select(record).where(record.book_year_id == book_year_id, record.version == version)
        .order_by(record.added_at, record.attachment_id)
    ))


def read_attachment_metadata(
    record: BookCloseExpenseAttachmentRecord,
) -> BookCloseExpenseAttachment:
    return BookCloseExpenseAttachment(
        id=record.attachment_id, expense_id=record.expense_id, filename=record.filename,
        mime_type=record.mime_type, byte_size=record.byte_size, actor_id=record.actor_id,
        added_at=record.added_at,
        source="receipt_inbox" if record.receipt_inbox_id else "expense_upload",
        receipt_inbox_id=record.receipt_inbox_id,
    )


async def open_expense_attachment(
    session: AsyncSession, book_year_id: UUID, version: int, attachment_id: UUID, storage: Storage,
) -> tuple[bytes, str, str]:
    record = BookCloseExpenseAttachmentRecord
    attachment = await session.scalar(select(record).where(
        record.book_year_id == book_year_id, record.version == version,
        record.attachment_id == attachment_id,
    ))
    if attachment is None:
        raise LookupError("No matching expense attachment in this book close version.")
    filename = attachment.filename or f"receipt-{attachment_id}.{MIME_TO_EXT[attachment.mime_type]}"
    return storage.open(attachment.storage_key), attachment.mime_type, filename
