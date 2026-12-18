"""Selection token bounds and validation without a database."""

from datetime import timedelta
from uuid import uuid4

import pytest

from jai.schemas.bank_batches import BATCH_LIMIT, BankBatchPlan
from jai.schemas.bank_review import BankReviewSearch
from jai.services import book_guard
from jai.services.bank_batches import (
    BatchConflict,
    _SelectedEntry,
    _Snapshot,
    _snapshot,
    _token,
)


def test_largest_selection_snapshot_fits_preview_request_and_round_trips() -> None:
    company, actor = uuid4(), uuid4()
    snapshot = _Snapshot(
        company_id=company, actor_id=actor,
        expires_at=book_guard.current_time() + timedelta(minutes=5),
        entries=[_SelectedEntry(id=uuid4(), version=uuid4().hex + uuid4().hex, eligible=False)
                 for _ in range(BATCH_LIMIT)],
        filters=BankReviewSearch(source_id=uuid4(), year=2026, text="😀" * 200),
        excluded_scope_ids=[uuid4() for _ in range(BATCH_LIMIT)],
    )
    plan = BankBatchPlan(
        action="classify_only", selection_token=_token(snapshot), classification="BUSINESS_PAYMENT",
        purpose_verified=True, reason="Verified synthetic batch",
    )
    assert _snapshot(plan.selection_token, company, actor) == snapshot
    with pytest.raises(BatchConflict) as other_actor:
        _snapshot(plan.selection_token, company, uuid4())
    assert other_actor.value.detail.code == "BANK_BATCH_SELECTION_INVALID"

    expired = snapshot.model_copy(update={"expires_at": book_guard.current_time()})
    with pytest.raises(BatchConflict) as stale:
        _snapshot(_token(expired), company, actor)
    assert stale.value.detail.code == "BANK_BATCH_SELECTION_STALE"
    assert stale.value.detail.changes[0].reasons == ["selection_expired"]
