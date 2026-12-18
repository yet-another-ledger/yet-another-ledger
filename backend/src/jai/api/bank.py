"""Owner endpoints for company bank sources and ledger reads."""

from __future__ import annotations

from typing import Any, NoReturn
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Response,
    UploadFile,
)
from sqlalchemy.ext.asyncio import AsyncSession

from jai.auth.deps import current_mfa_user
from jai.config import get_settings
from jai.db import get_session
from jai.models.user import User
from jai.schemas.bank import (
    BankLedgerRead,
    BankOpeningConfirm,
    BankOpeningConflictDetail,
    BankOpeningConflictResponse,
    BankSourceConflictDetail,
    BankSourceConflictResponse,
    BankSourceCreate,
    BankSourceListRead,
    BankSourceRead,
)
from jai.schemas.bank_batches import (
    BankBatchActionPlan,
    BankBatchClosedYearConflictResponse,
    BankBatchCommit,
    BankBatchConflictResponse,
    BankBatchHistory,
    BankBatchNotFoundResponse,
    BankBatchPreview,
    BankBatchReceipt,
    BankBatchSelection,
    BankBatchSelectionRequest,
    BankReviewedCommit,
    BankReviewedPlan,
)
from jai.schemas.bank_import import (
    BankCsvConfirmationRead,
    BankCsvConfirmationRequest,
    BankCsvConflictResponse,
    BankCsvDelimiter,
    BankCsvErrorResponse,
    BankCsvInspectionRead,
    BankCsvMappingRead,
    BankCsvPreviewRequest,
    BankCsvSuggestionRead,
    BankCsvSuggestionRequest,
    BankImportConflictResponse,
    BankImportListRead,
    BankImportPreviewRead,
    BankImportRevisionError,
    BankImportRevisionRequest,
    BankImportUploadError,
    BankImportUploadRead,
    BankImportVersionRequest,
    BankPdfRetryError,
)
from jai.schemas.bank_links import (
    BankBusinessLinkCommand,
    BankBusinessLinkConfirm,
    BankBusinessLinkConflictResponse,
    BankBusinessLinkKind,
    BankBusinessLinkNotFoundResponse,
    BankBusinessLinksRead,
)
from jai.schemas.bank_owner import (
    BankDecisionConflictResponse,
    BankDecisionVersionRequest,
    BankEntryClassificationRead,
    BankEntryClassify,
    BankOwnerHistoryLink,
    BankOwnerHistoryUnlink,
    BankOwnerMovementCreate,
    BankOwnerMovementDetail,
    BankOwnerMovementList,
    BankOwnerMovementRevise,
)
from jai.schemas.bank_posting import (
    BankPostingConflictResponse,
    BankPostingPlan,
    BankPostingRequest,
    BankPostingResult,
    BankPostingReviewRequest,
)
from jai.schemas.bank_review import (
    BankReviewCommand,
    BankReviewConflictResponse,
    BankReviewDetail,
    BankReviewEntryNotFound,
    BankReviewFilters,
    BankReviewHistory,
    BankReviewLinkSearch,
    BankReviewList,
    BankReviewSearch,
    BankReviewSourceNotFound,
)
from jai.schemas.book_guard import ClosedBookYearConflictResponse
from jai.services import (
    bank,
    bank_batches,
    bank_import,
    bank_links,
    bank_owner,
    bank_posting,
    bank_review,
    bank_review_history,
)
from jai.services.pdf import build_content_disposition
from jai.services.storage import get_storage

router = APIRouter(prefix="/api/v1/bank", tags=["bank"])


def _owner(user: User = Depends(current_mfa_user)) -> User:
    if user.role != "owner" or user.company_id is None:
        raise HTTPException(status_code=403, detail="Owner access required.")
    return user


def _company(user: User) -> UUID:
    assert user.company_id is not None  # Verified by _owner.
    return user.company_id


@router.get("/imports/{import_id}/confirmation-plan", response_model=BankPostingPlan)
async def plan_bank_import_confirmation(
    import_id: UUID,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankPostingPlan:
    try:
        return await bank_posting.confirmation_plan(
            session, _company(user), import_id, get_storage(),
        )
    except bank_import.BankImportNotFound as exc:
        _raise_import_error(exc)


@router.post(
    "/imports/{import_id}/confirmation-plan", response_model=BankPostingPlan,
    responses={409: {"model": BankPostingConflictResponse}},
)
async def preview_bank_import_confirmation(
    import_id: UUID,
    body: BankPostingReviewRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankPostingPlan:
    """Validate proposed overlap decisions without confirming the file."""
    try:
        return await bank_posting.confirmation_plan(
            session, _company(user), import_id, get_storage(), body,
        )
    except bank_posting.BankPostingConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail.model_dump(mode="json")) from exc
    except bank_import.BankImportNotFound as exc:
        _raise_import_error(exc)


@router.post(
    "/imports/{import_id}/confirm",
    response_model=BankPostingResult,
    responses={409: {"model": BankPostingConflictResponse | ClosedBookYearConflictResponse}},
)
async def confirm_bank_import(
    import_id: UUID,
    body: BankPostingRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankPostingResult:
    try:
        return await bank_posting.confirm(
            session, _company(user), user.id, import_id, body, get_storage(),
        )
    except bank_posting.BankPostingConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail.model_dump(mode="json")) from exc
    except bank_import.BankImportNotFound as exc:
        _raise_import_error(exc)


@router.get("/sources", response_model=BankSourceListRead)
async def list_bank_sources(
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankSourceListRead:
    return await bank.list_sources(session, _company(user))


@router.post(
    "/sources",
    response_model=BankSourceRead,
    responses={409: {"model": BankSourceConflictResponse | ClosedBookYearConflictResponse}},
)
async def register_bank_source(
    body: BankSourceCreate,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankSourceRead:
    try:
        return await bank.register_source(session, _company(user), user.id, body)
    except bank.BankSourceNotFound as exc:
        raise HTTPException(status_code=404, detail="Bank source not found.") from exc
    except bank.BankSourceReplacementConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=BankSourceConflictDetail(code="BANK_SOURCE_REPLACEMENT_CONFLICT").model_dump(),
        ) from exc


@router.post(
    "/sources/{source_id}/opening/confirm",
    response_model=BankSourceRead,
    responses={409: {"model": BankOpeningConflictResponse | ClosedBookYearConflictResponse}},
)
async def confirm_bank_opening(
    source_id: UUID,
    body: BankOpeningConfirm,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankSourceRead:
    try:
        return await bank.confirm_opening(session, _company(user), user.id, source_id, body)
    except bank.BankSourceNotFound as exc:
        raise HTTPException(status_code=404, detail="Bank source not found.") from exc
    except bank.BankOpeningVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=BankOpeningConflictDetail(
                code="BANK_OPENING_VERSION_CONFLICT", current_version=exc.current_version
            ).model_dump(exclude_none=True),
        ) from exc
    except bank.BankOpeningEvidenceConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=BankOpeningConflictDetail(
                code="BANK_ACCOUNT_CLOSURE_EVIDENCE_CONFLICT"
                if exc.closure_issue is not None else "BANK_OPENING_EVIDENCE_CONFLICT",
                current_version=exc.current_version,
                closure_issue=exc.closure_issue,
            ).model_dump(exclude_none=True),
        ) from exc


@router.get("/entries", response_model=BankLedgerRead)
async def list_bank_entries(
    source_id: UUID | None = None,
    include_entries: bool = True,
    user: User = Depends(_owner),
    # Authentication has already queried its session. The ledger sets its read
    # isolation before issuing any queries on a separate transaction.
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankLedgerRead:
    try:
        return await bank.read_ledger(
            session, _company(user), source_id, include_entries=include_entries,
        )
    except bank.BankSourceNotFound as exc:
        raise HTTPException(status_code=404, detail="Bank source not found.") from exc


@router.get("/review", responses={404: {"model": BankReviewSourceNotFound}})
async def list_bank_review(
    filters: BankReviewFilters = Query(),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankReviewList:
    return await _bank_review(session, user, BankReviewSearch(**filters.model_dump()))


@router.post("/review/search", responses={404: {"model": BankReviewSourceNotFound}})
async def search_bank_review(
    filters: BankReviewSearch,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankReviewList:
    response.headers["Cache-Control"] = "private, no-store"
    return await _bank_review(session, user, filters)


_BATCH_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": BankBatchNotFoundResponse},
    409: {"model": BankBatchConflictResponse},
}


@router.post("/review/selection", responses=_BATCH_ERRORS)
async def select_bank_batch(
    body: BankBatchSelectionRequest,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBatchSelection:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await bank_batches.select_entries(
            session, _company(user), user.id, body.selection, get_storage(),
        )
    except (bank_batches.BatchConflict, bank_batches.BatchNotFound) as exc:
        _raise_batch_error(exc)


@router.post("/batches/preview", responses=_BATCH_ERRORS)
async def preview_bank_batch(
    body: BankBatchActionPlan,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBatchPreview:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await bank_batches.preview(session, _company(user), user.id, body, get_storage())
    except (bank_batches.BatchConflict, bank_batches.BatchNotFound) as exc:
        _raise_batch_error(exc)


@router.post("/batches", responses={
    **_BATCH_ERRORS,
    409: {"model": BankBatchConflictResponse | BankBatchClosedYearConflictResponse},
})
async def commit_bank_batch(
    body: BankBatchCommit,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankBatchReceipt:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await bank_batches.commit(session, _company(user), user.id, body, get_storage())
    except (bank_batches.BatchConflict, bank_batches.BatchNotFound) as exc:
        _raise_batch_error(exc)


@router.post("/batches/reviewed/preview", responses=_BATCH_ERRORS)
async def preview_reviewed_bank_decision(
    body: BankReviewedPlan,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBatchPreview:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await bank_batches.preview(session, _company(user), user.id, body, get_storage())
    except (bank_batches.BatchConflict, bank_batches.BatchNotFound) as exc:
        _raise_batch_error(exc)


@router.post("/batches/reviewed", responses={
    **_BATCH_ERRORS,
    409: {"model": BankBatchConflictResponse | BankBatchClosedYearConflictResponse},
})
async def commit_reviewed_bank_decision(
    body: BankReviewedCommit,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankBatchReceipt:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await bank_batches.commit(session, _company(user), user.id, body, get_storage())
    except (bank_batches.BatchConflict, bank_batches.BatchNotFound) as exc:
        _raise_batch_error(exc)


@router.get("/batches")
async def list_bank_batches(
    response: Response,
    page: int = Query(default=1, ge=1, le=100_000),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBatchHistory:
    response.headers["Cache-Control"] = "private, no-store"
    return await bank_batches.list_receipts(session, _company(user), page)


@router.get("/batches/{batch_id}", responses={404: {"model": BankBatchNotFoundResponse}})
async def get_bank_batch(
    batch_id: UUID,
    response: Response,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBatchReceipt:
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await bank_batches.read_receipt(session, _company(user), batch_id)
    except bank_batches.BatchNotFound as exc:
        _raise_batch_error(exc)


def _raise_batch_error(exc: bank_batches.BatchConflict | bank_batches.BatchNotFound) -> NoReturn:
    if isinstance(exc, bank_batches.BatchConflict):
        raise HTTPException(status_code=409, detail=exc.detail.model_dump(mode="json")) from exc
    raise HTTPException(status_code=404, detail=exc.code) from exc


@router.get("/review/{entry_id}", responses={404: {"model": BankReviewEntryNotFound}})
async def get_bank_review(
    entry_id: UUID,
    response: Response,
    year: int | None = Query(default=None, ge=2000, le=2100),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankReviewDetail:
    response.headers["Cache-Control"] = "private, no-store"
    result = await bank_review.read_detail(
        session, _company(user), entry_id, get_storage(), year=year,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="BANK_ENTRY_NOT_FOUND")
    return result


@router.put(
    "/entries/{entry_id}/review",
    responses={
        404: {"model": BankReviewEntryNotFound},
        409: {"model": BankReviewConflictResponse | ClosedBookYearConflictResponse},
    },
)
async def change_bank_entry_review(
    entry_id: UUID,
    body: BankReviewCommand,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankReviewHistory:
    try:
        return await bank_review_history.change_review(
            session, _company(user), user.id, entry_id, body,
        )
    except bank_review_history.BankReviewConflict as exc:
        raise HTTPException(status_code=409, detail=exc.detail.model_dump(mode="json")) from exc
    except bank_owner.BankDecisionNotFound as exc:
        raise HTTPException(status_code=404, detail="BANK_ENTRY_NOT_FOUND") from exc


async def _bank_review(
    session: AsyncSession, user: User, filters: BankReviewSearch,
) -> BankReviewList:
    try:
        return await bank_review.read_worklist(session, _company(user), filters, get_storage())
    except bank.BankSourceNotFound as exc:
        raise HTTPException(status_code=404, detail="BANK_SOURCE_NOT_FOUND") from exc


def _raise_bank_business_link_error(
    exc: bank_links.BankBusinessLinkNotFound | bank_links.BankBusinessLinkConflict,
) -> NoReturn:
    if isinstance(exc, bank_links.BankBusinessLinkConflict):
        raise HTTPException(status_code=409, detail=exc.detail.model_dump()) from exc
    raise HTTPException(status_code=404, detail=exc.code) from exc


@router.get(
    "/entries/{entry_id}/links",
    response_model=BankBusinessLinksRead,
    response_model_exclude_unset=True,
    responses={404: {"model": BankBusinessLinkNotFoundResponse}},
)
async def read_bank_business_links(
    entry_id: UUID,
    kind: BankBusinessLinkKind | None = None,
    search: str | None = Query(default=None, min_length=1, max_length=200),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBusinessLinksRead:
    try:
        return await bank_links.read_links(session, _company(user), entry_id, kind, search)
    except bank_links.BankBusinessLinkNotFound as exc:
        _raise_bank_business_link_error(exc)


@router.post(
    "/entries/{entry_id}/links/search",
    responses={404: {"model": BankBusinessLinkNotFoundResponse}},
)
async def search_bank_business_links(
    entry_id: UUID,
    filters: BankReviewLinkSearch,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankBusinessLinksRead:
    try:
        return await bank_links.read_links(
            session, _company(user), entry_id, filters.kind, filters.text, storage=get_storage(),
        )
    except bank_links.BankBusinessLinkNotFound as exc:
        _raise_bank_business_link_error(exc)


@router.post(
    "/entries/{entry_id}/links",
    response_model=BankBusinessLinksRead,
    response_model_exclude_unset=True,
    responses={
        404: {"model": BankBusinessLinkNotFoundResponse},
        409: {"model": BankBusinessLinkConflictResponse | ClosedBookYearConflictResponse},
    },
)
async def confirm_bank_business_links(
    entry_id: UUID,
    body: BankBusinessLinkConfirm,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankBusinessLinksRead:
    try:
        return await bank_links.confirm_links(session, _company(user), user.id, entry_id, body)
    except (bank_links.BankBusinessLinkNotFound, bank_links.BankBusinessLinkConflict) as exc:
        _raise_bank_business_link_error(exc)


@router.post(
    "/entries/{entry_id}/links/remove",
    response_model=BankBusinessLinksRead,
    response_model_exclude_unset=True,
    responses={
        404: {"model": BankBusinessLinkNotFoundResponse},
        409: {"model": BankBusinessLinkConflictResponse | ClosedBookYearConflictResponse},
    },
)
async def remove_bank_business_links(
    entry_id: UUID,
    body: BankBusinessLinkCommand,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankBusinessLinksRead:
    try:
        return await bank_links.remove_links(session, _company(user), user.id, entry_id, body)
    except (bank_links.BankBusinessLinkNotFound, bank_links.BankBusinessLinkConflict) as exc:
        _raise_bank_business_link_error(exc)


def _raise_bank_decision_error(
    exc: bank_owner.BankDecisionNotFound | bank_owner.BankDecisionConflict,
) -> NoReturn:
    if isinstance(exc, bank_owner.BankDecisionConflict):
        detail = exc.detail.model_dump(mode="json", exclude_unset=True)
        raise HTTPException(status_code=409, detail=detail) from exc
    raise HTTPException(status_code=404, detail="Bank entry or owner movement not found.") from exc


@router.get("/owner-movements", response_model=BankOwnerMovementList)
async def list_bank_owner_movements(
    year: int | None = Query(default=None, ge=1, le=9999),
    include_voided: bool = Query(default=False, description="Include voided manual history."),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankOwnerMovementList:
    return await bank_owner.list_movements(session, _company(user), year, include_voided)


@router.post(
    "/owner-movements",
    response_model=BankOwnerMovementDetail,
    status_code=201,
    responses={409: {"model": BankDecisionConflictResponse | ClosedBookYearConflictResponse}},
)
async def create_bank_owner_movement(
    body: BankOwnerMovementCreate,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankOwnerMovementDetail:
    try:
        return await bank_owner.create_movement(session, _company(user), user.id, body)
    except bank_owner.BankDecisionConflict as exc:
        _raise_bank_decision_error(exc)


@router.get("/owner-movements/{movement_id}", response_model=BankOwnerMovementDetail)
async def read_bank_owner_movement(
    movement_id: UUID,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankOwnerMovementDetail:
    try:
        return await bank_owner.read_movement(session, _company(user), movement_id)
    except bank_owner.BankDecisionNotFound as exc:
        _raise_bank_decision_error(exc)


@router.patch(
    "/owner-movements/{movement_id}",
    response_model=BankOwnerMovementDetail,
    responses={409: {"model": BankDecisionConflictResponse | ClosedBookYearConflictResponse}},
)
async def revise_bank_owner_movement(
    movement_id: UUID,
    body: BankOwnerMovementRevise,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankOwnerMovementDetail:
    try:
        return await bank_owner.revise_movement(session, _company(user), user.id, movement_id, body)
    except (bank_owner.BankDecisionNotFound, bank_owner.BankDecisionConflict) as exc:
        _raise_bank_decision_error(exc)


@router.post(
    "/owner-movements/{movement_id}/void",
    response_model=BankOwnerMovementDetail,
    responses={409: {"model": BankDecisionConflictResponse | ClosedBookYearConflictResponse}},
)
async def void_bank_owner_movement(
    movement_id: UUID,
    body: BankDecisionVersionRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankOwnerMovementDetail:
    try:
        return await bank_owner.void_movement(session, _company(user), user.id, movement_id, body)
    except (bank_owner.BankDecisionNotFound, bank_owner.BankDecisionConflict) as exc:
        _raise_bank_decision_error(exc)


@router.get("/entries/{entry_id}/classification", response_model=BankEntryClassificationRead)
async def read_bank_entry_classification(
    entry_id: UUID,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session, use_cache=False),
) -> BankEntryClassificationRead:
    try:
        return await bank_owner.read_classification(session, _company(user), entry_id)
    except bank_owner.BankDecisionNotFound as exc:
        _raise_bank_decision_error(exc)


@router.put(
    "/entries/{entry_id}/classification",
    response_model=BankEntryClassificationRead,
    responses={409: {"model": BankDecisionConflictResponse | ClosedBookYearConflictResponse}},
)
async def classify_bank_entry(
    entry_id: UUID,
    body: BankEntryClassify,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankEntryClassificationRead:
    try:
        return await bank_owner.classify(session, _company(user), user.id, entry_id, body)
    except (bank_owner.BankDecisionNotFound, bank_owner.BankDecisionConflict) as exc:
        _raise_bank_decision_error(exc)


@router.post(
    "/entries/{entry_id}/owner-history/link",
    response_model=BankEntryClassificationRead,
    responses={409: {"model": BankDecisionConflictResponse | ClosedBookYearConflictResponse}},
)
async def link_bank_owner_history(
    entry_id: UUID,
    body: BankOwnerHistoryLink,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankEntryClassificationRead:
    try:
        return await bank_owner.link_manual(session, _company(user), user.id, entry_id, body)
    except (bank_owner.BankDecisionNotFound, bank_owner.BankDecisionConflict) as exc:
        _raise_bank_decision_error(exc)


@router.post(
    "/entries/{entry_id}/owner-history/unlink",
    response_model=BankEntryClassificationRead,
    responses={409: {"model": BankDecisionConflictResponse | ClosedBookYearConflictResponse}},
)
async def unlink_bank_owner_history(
    entry_id: UUID,
    body: BankOwnerHistoryUnlink,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankEntryClassificationRead:
    try:
        return await bank_owner.unlink_manual(session, _company(user), user.id, entry_id, body)
    except (bank_owner.BankDecisionNotFound, bank_owner.BankDecisionConflict) as exc:
        _raise_bank_decision_error(exc)


def _raise_import_error(
    exc: bank_import.BankImportNotFound
    | bank_import.BankImportUploadRejected
    | bank_import.BankImportConflict
    | bank_import.BankImportCoverageOrder
    | bank_import.BankCamtSourceMismatch
    | bank_import.BankCsvSourceMismatch
    | bank_import.BankCsvConflict
    | bank_import.BankCsvReviewError,
) -> NoReturn:
    if isinstance(exc, bank_import.BankImportNotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, bank_import.BankImportUploadRejected):
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc
    if isinstance(exc, (bank_import.BankImportConflict, bank_import.BankCsvConflict)):
        raise HTTPException(status_code=409, detail=exc.detail.model_dump()) from exc
    if isinstance(exc, bank_import.BankCsvReviewError):
        raise HTTPException(status_code=400, detail=exc.detail.model_dump(mode="json")) from exc
    if isinstance(exc, bank_import.BankCamtSourceMismatch):
        raise HTTPException(status_code=400, detail="BANK_CAMT_SOURCE_MISMATCH") from exc
    if isinstance(exc, bank_import.BankCsvSourceMismatch):
        raise HTTPException(status_code=400, detail="BANK_CSV_SOURCE_MISMATCH") from exc
    raise HTTPException(status_code=400, detail="BANK_IMPORT_COVERAGE_ORDER") from exc


@router.post(
    "/imports",
    response_model=BankImportUploadRead,
    responses={
        400: {"model": BankImportUploadError},
        413: {"model": BankImportUploadError},
        415: {"model": BankImportUploadError},
    },
)
async def upload_bank_import(
    background: BackgroundTasks,
    file: UploadFile = File(),
    source_id: UUID | None = Form(None),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportUploadRead:
    max_bytes = get_settings().max_bank_statement_bytes
    upload = bank_import.BankStatementUpload(
        content=await file.read(max_bytes + 1),
        filename=file.filename or "",
        content_type=file.content_type or "",
    )
    try:
        storage = get_storage()
        company_id = _company(user)
        result, run_fallback = await bank_import.upload_statement(
            session, company_id, user.id, source_id, upload, max_bytes, storage
        )
        if run_fallback:
            background.add_task(
                bank_import.process_pending_pdf, company_id, user.id, result.item.id, storage
            )
        return result
    except (bank_import.BankImportNotFound, bank_import.BankImportUploadRejected) as exc:
        _raise_import_error(exc)


@router.get("/imports", response_model=BankImportListRead)
async def list_bank_imports(
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportListRead:
    return await bank_import.list_imports(session, _company(user))


@router.get("/imports/{import_id}/preview", response_model=BankImportPreviewRead)
async def preview_bank_import(
    import_id: UUID,
    background: BackgroundTasks,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportPreviewRead:
    try:
        storage = get_storage()
        company_id = _company(user)
        preview, run_fallback = await bank_import.get_preview(
            session, company_id, import_id, storage
        )
        if run_fallback:
            background.add_task(
                bank_import.process_pending_pdf, company_id, user.id, import_id, storage
            )
        return preview
    except bank_import.BankImportNotFound as exc:
        _raise_import_error(exc)


@router.get("/sources/{source_id}/csv-mapping", response_model=BankCsvMappingRead)
async def read_bank_csv_mapping(
    source_id: UUID,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankCsvMappingRead:
    try:
        return await bank_import.read_csv_mapping(session, _company(user), source_id)
    except bank_import.BankImportNotFound as exc:
        _raise_import_error(exc)


@router.post(
    "/imports/{import_id}/pdf/pages/{page_number}/retry",
    response_model=BankImportPreviewRead,
    responses={
        400: {"model": BankPdfRetryError},
        404: {"model": BankPdfRetryError},
        409: {"model": BankImportConflictResponse},
    },
)
async def retry_bank_pdf_page(
    import_id: UUID,
    body: BankImportVersionRequest,
    page_number: int = Path(ge=1),
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportPreviewRead:
    try:
        return await bank_import.retry_pdf_page(
            session,
            _company(user),
            user.id,
            import_id,
            page_number,
            body.expected_review_version,
            get_storage(),
        )
    except bank_import.BankImportConflict as exc:
        _raise_import_error(exc)
    except bank_import.BankImportNotFound as exc:
        raise HTTPException(status_code=404, detail="BANK_PDF_PAGE_NOT_FOUND") from exc
    except bank_import.BankPdfPageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc


@router.get(
    "/imports/{import_id}/csv",
    response_model=BankCsvInspectionRead,
    responses={400: {"model": BankCsvErrorResponse}},
)
async def inspect_bank_csv(
    import_id: UUID,
    delimiter: BankCsvDelimiter | None = None,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankCsvInspectionRead:
    try:
        return await bank_import.inspect_csv(
            session, _company(user), import_id, delimiter, get_storage()
        )
    except (bank_import.BankImportNotFound, bank_import.BankCsvReviewError) as exc:
        _raise_import_error(exc)


@router.post(
    "/imports/{import_id}/csv/suggest",
    response_model=BankCsvSuggestionRead,
    responses={400: {"model": BankCsvErrorResponse}, 409: {"model": BankCsvConflictResponse}},
)
async def suggest_bank_csv_mapping(
    import_id: UUID,
    body: BankCsvSuggestionRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankCsvSuggestionRead:
    try:
        return await bank_import.suggest_csv_mapping(
            session, _company(user), import_id, body, get_storage()
        )
    except (
        bank_import.BankImportNotFound,
        bank_import.BankImportConflict,
        bank_import.BankCsvReviewError,
    ) as exc:
        _raise_import_error(exc)


@router.post(
    "/imports/{import_id}/csv/preview",
    response_model=BankImportPreviewRead,
    responses={400: {"model": BankCsvErrorResponse}, 409: {"model": BankCsvConflictResponse}},
)
async def preview_bank_csv_mapping(
    import_id: UUID,
    body: BankCsvPreviewRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportPreviewRead:
    try:
        return await bank_import.preview_csv(
            session, _company(user), import_id, body, get_storage()
        )
    except (
        bank_import.BankImportNotFound,
        bank_import.BankImportConflict,
        bank_import.BankCsvReviewError,
    ) as exc:
        _raise_import_error(exc)


@router.put(
    "/imports/{import_id}/csv-mapping",
    response_model=BankCsvConfirmationRead,
    responses={400: {"model": BankCsvErrorResponse}, 409: {"model": BankCsvConflictResponse}},
)
async def confirm_bank_csv_mapping(
    import_id: UUID,
    body: BankCsvConfirmationRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankCsvConfirmationRead:
    try:
        return await bank_import.confirm_csv_mapping(
            session, _company(user), user.id, import_id, body, get_storage()
        )
    except (
        bank_import.BankImportNotFound,
        bank_import.BankImportConflict,
        bank_import.BankCsvConflict,
        bank_import.BankCsvReviewError,
    ) as exc:
        _raise_import_error(exc)


@router.get(
    "/imports/{import_id}/original",
    response_class=Response,
    responses={
        200: {
            "content": {
                "application/octet-stream": {
                    "schema": {
                        "type": "string",
                        "format": "binary",
                    }
                }
            }
        }
    },
)
async def download_bank_import_original(
    import_id: UUID,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        filename, content = await bank_import.open_original(
            session, _company(user), import_id, get_storage()
        )
    except bank_import.BankImportNotFound as exc:
        _raise_import_error(exc)
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": build_content_disposition(filename),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.patch(
    "/imports/{import_id}/review",
    response_model=BankImportPreviewRead,
    responses={409: {"model": BankImportConflictResponse}, 400: {"model": BankImportRevisionError}},
)
async def revise_bank_import(
    import_id: UUID,
    body: BankImportRevisionRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportPreviewRead:
    try:
        return await bank_import.revise_import(session, _company(user), user.id, import_id, body)
    except (
        bank_import.BankImportNotFound,
        bank_import.BankImportConflict,
        bank_import.BankImportCoverageOrder,
        bank_import.BankCamtSourceMismatch,
        bank_import.BankCsvSourceMismatch,
    ) as exc:
        _raise_import_error(exc)
    except bank_import.BankPdfPageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc


@router.post(
    "/imports/{import_id}/discard",
    response_model=BankImportPreviewRead,
    responses={409: {"model": BankImportConflictResponse}},
)
async def discard_bank_import(
    import_id: UUID,
    body: BankImportVersionRequest,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankImportPreviewRead:
    try:
        return await bank_import.discard_import(
            session, _company(user), user.id, import_id, body.expected_review_version
        )
    except (bank_import.BankImportNotFound, bank_import.BankImportConflict) as exc:
        _raise_import_error(exc)
