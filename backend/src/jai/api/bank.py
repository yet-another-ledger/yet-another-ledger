"""Owner endpoints for company bank sources and ledger reads."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from jai.auth.deps import current_mfa_user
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
from jai.services import bank

router = APIRouter(prefix="/api/v1/bank", tags=["bank"])


def _owner(user: User = Depends(current_mfa_user)) -> User:
    if user.role != "owner" or user.company_id is None:
        raise HTTPException(status_code=403, detail="Owner access required.")
    return user


def _company(user: User) -> UUID:
    assert user.company_id is not None  # Verified by _owner.
    return user.company_id


@router.get("/sources", response_model=BankSourceListRead)
async def list_bank_sources(
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankSourceListRead:
    return await bank.list_sources(session, _company(user))


@router.post(
    "/sources",
    response_model=BankSourceRead,
    responses={409: {"model": BankSourceConflictResponse}},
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
    responses={409: {"model": BankOpeningConflictResponse}},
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
            ).model_dump(),
        ) from exc


@router.get("/entries", response_model=BankLedgerRead)
async def list_bank_entries(
    source_id: UUID | None = None,
    user: User = Depends(_owner),
    session: AsyncSession = Depends(get_session),
) -> BankLedgerRead:
    try:
        return await bank.read_ledger(session, _company(user), source_id)
    except bank.BankSourceNotFound as exc:
        raise HTTPException(status_code=404, detail="Bank source not found.") from exc
