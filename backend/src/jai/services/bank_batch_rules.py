"""Shared eligibility projection for the ledger and batch revalidation."""

import json
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from jai.schemas.bank_batches import BatchExclusion
from jai.schemas.bank_links import BankBusinessLinkRead, BankBusinessLinkRevisionRead
from jai.schemas.bank_owner import BankClassificationRevisionRead
from jai.schemas.bank_review import BankReviewRow, BankReviewSearch
from jai.services.bank_business_matching import EntryMatch, EntryMatchFacts
from jai.services.bank_link_allocations import AllocationIndex
from jai.services.bank_link_candidates import BusinessKey
from jai.services.bank_owner_history import EntryFacts, classification_observation


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def digest(value: object) -> str:
    return sha256(canonical(value)).hexdigest()


def scope_filters(filters: BankReviewSearch) -> BankReviewSearch:
    return filters.model_copy(update={"page": 1, "page_size": 25, "anchor_entry_id": None})


def scope_version(filters: BankReviewSearch, rows: list[BankReviewRow]) -> str:
    return digest([scope_filters(filters).model_dump(mode="json"),
                   [(str(row.id), row.batch_version) for row in rows]])


@dataclass
class BatchAssessment:
    facts: EntryFacts
    current: BankClassificationRevisionRead | None
    link: BankBusinessLinkRead | None
    reasons: list[BatchExclusion]
    platform: bool
    version: str


def assess(
    facts: EntryFacts,
    row: BankReviewRow,
    current: BankClassificationRevisionRead | None,
    link: BankBusinessLinkRevisionRead | None,
    match: EntryMatch,
    match_facts: EntryMatchFacts,
    allocations: AllocationIndex,
    closed: dict[int, int],
) -> BatchAssessment:
    reasons: list[BatchExclusion] = [
        reason for reason in row.reasons if reason not in {
            "classification_unresolved", "platform_indicator", "optional_business_link_missing",
        }
    ]
    if row.classification != "UNCLASSIFIED":
        reasons.append("already_classified")
    if row.amount == 0:
        reasons.append("zero_amount")
    if closed.keys() & facts.effective_years():
        reasons.append("closed_year")
    kept = link.link if link is not None and link.action == "CONFIRM" else None
    reasons.extend(reason for reason in match.match.reasons if reason != "conflicting_decision")
    if match_facts.conflicting_decision and (kept is None or (
        current is not None and (current.manual_movement_id or current.counterpart_entry_id)
    ) or any(r.reason == "confirmed_reversal" for r in row.risk_groups)):
        reasons.append("conflicting_decision")
    kept_keys = {(part.target.kind, part.target.id) for part in kept.targets} if kept else set()
    if kept is not None and (
        not _compatible_link(row.id, row.amount, kept, allocations)
        or any(
            (item.kind, item.id) in kept_keys and bool(set(item.reasons) & {
                "party_mismatch", "reference_conflict", "ambiguous_reference",
            })
            for item in match.candidates
        )
    ):
        reasons.append("link_conflict")
    if match.match.status == "needs_review":
        # An existing exact, sole-use link can explain the only otherwise
        # eligible candidate, even without reference text on the bank row.
        context = {("INVOICE", record.invoice_id) for key in kept_keys
                   if (record := allocations.records.get(key)) is not None}
        if kept is None or any(
            (item.kind, item.id) not in kept_keys | context for item in match.candidates
        ):
            reasons.append("individual_match_review")
    relevant_targets = {(c.kind, c.id) for c in match.candidates}
    if kept:
        relevant_targets.update((part.target.kind, part.target.id) for part in kept.targets)
    # Bind the live settlement and active allocations even where the immutable
    # link snapshot and displayed suggestion would stay identical.
    version = digest([
        row.model_dump(mode="json", exclude={"batch_version", "batch_classifiable",
            "evidence_matches", "close_severity"}),
        sorted(facts.effective_years()), sorted(facts.booking_days),
        facts.opening.version if facts.opening else None,
        [classification_observation(item).model_dump(mode="json")
         for item in facts.evidence.observations],
        [field.model_dump(mode="json") for field in match_facts.fields],
        [item.model_dump(mode="json") for item in match.candidates],
        link_basis(relevant_targets, allocations),
        link.model_dump(mode="json") if link else None, reasons,
    ])
    return BatchAssessment(facts, current, kept, list(dict.fromkeys(reasons)),
                           "platform_indicator" in row.reasons, version)


def link_basis(keys: set[BusinessKey], allocations: AllocationIndex) -> list[object]:
    target_basis: list[object] = []
    for key in sorted(keys):
        live = allocations.records.get(key)
        if live is not None:
            parent = (allocations.records.get(("INVOICE", live.invoice_id))
                      if live.invoice_id else None)
            target_basis.append([
                live.target.model_dump(mode="json"),
                parent.target.model_dump(mode="json") if parent else None,
                sorted((str(entry_id), part.target.kind, str(part.target.id),
                        str(part.allocated_amount)) for entry_id, part in allocations.usage(live)),
            ])
    return target_basis


def _compatible_link(
    entry_id: UUID, amount: Decimal, link: BankBusinessLinkRead, allocations: AllocationIndex,
) -> bool:
    if len(link.targets) != 1 or link.difference != 0:
        return False
    part = link.targets[0]
    target = part.target
    record = allocations.records.get((target.kind, target.id))
    if record is None or target.kind == "REFUND" or record.private_purchase:
        return False
    live = record.target.comparable_amount
    if live is None or live * amount <= 0 or (
        (part.allocated_amount is None and live != amount)
        or (part.allocated_amount is not None and
            (abs(amount) != part.allocated_amount or abs(live) < part.allocated_amount))
    ):
        return False
    return (not allocations.historical_overlap(record) and
            all(other == entry_id for other, _ in allocations.usage(record)))


def individual_reasons(assessment: BatchAssessment) -> list[BatchExclusion]:
    return [reason for reason in assessment.reasons if reason in {
        "already_classified", "zero_amount", "closed_year", "manual_owner_candidate",
        "confirmed_reversal", "possible_own_transfer", "tax_indicator", "private_indicator",
        "bank_cutoff_unresolved", "deferred",
    }]
