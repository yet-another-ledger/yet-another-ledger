"""Deterministic, explainable matching over the company's posted bank evidence."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from jai.schemas.bank import BankEntryRead
from jai.schemas.bank_links import (
    BankBusinessLinkCandidate,
    BankBusinessLinkMatchSource,
    BankBusinessMatch,
    BankBusinessMatchReason,
)
from jai.schemas.bank_review import BankReviewEvidenceField
from jai.services.bank_evidence_text import display_text
from jai.services.bank_link_allocations import AllocationIndex, signed_link_difference
from jai.services.bank_link_candidates import (
    BusinessKey,
    BusinessRecord,
    _invoice_number_spans,
)
from jai.services.bank_posting_evidence import meaningful_reference
from jai.services.bank_review_evidence import search_key
from jai.services.money import quantize_to_minor_unit

_WORDS = re.compile(r"\w+")
_SOURCES: dict[str, BankBusinessLinkMatchSource] = {
    "reference": "REFERENCE", "description": "DESCRIPTION", "remittance": "REMITTANCE",
}
_NAMESPACE = tuple(_SOURCES.values())
_PARTY = {True: "debtor", False: "creditor"}

type ReferenceMatches = dict[str, set[BankBusinessLinkMatchSource]]


@dataclass
class EntryMatchFacts:
    entry: BankEntryRead
    fields: list[BankReviewEvidenceField]
    transaction_day: date | None
    blocked: bool
    deferred: bool
    conflicting_decision: bool
    historical_overlap: bool = False
    business_link_allowed: bool = True


@dataclass
class EntryMatch:
    match: BankBusinessMatch
    candidates: list[BankBusinessLinkCandidate]


def _order(candidate: BankBusinessLinkCandidate) -> tuple[bool, bool, bool, int, UUID]:
    reasons = candidate.reasons
    return (
        not candidate.match_sources, "exact_party" not in reasons, "exact_amount" not in reasons,
        candidate.date_gap if candidate.date_gap is not None else date.max.toordinal(),
        candidate.id,
    )


def _settlement(key: BusinessKey, records: dict[BusinessKey, BusinessRecord]) -> BusinessKey:
    parent = records[key].invoice_id
    return ("INVOICE", parent) if parent is not None else key


def _words(text: str) -> list[str]:
    return _WORDS.findall(text.lower())


class BusinessMatchIndex:
    def __init__(self, allocations: AllocationIndex) -> None:
        self.allocations = allocations
        self.aliases: dict[str, dict[str, set[BusinessKey]]] = defaultdict(
            lambda: defaultdict(set),
        )
        self.parties: dict[str, set[BusinessKey]] = defaultdict(set)
        self.amounts_by_cent: dict[Decimal, set[BusinessKey]] = defaultdict(set)
        for key, record in allocations.records.items():
            for number in (record.own_reference, record.invoice_number):
                if not number:
                    continue
                words = _words(number)
                # Custom identifiers can start with punctuation or consist of punctuation.
                self.aliases[words[0] if words else ""][number].add(key)
            if key[0] == "PURCHASE" and (name := search_key(record.party_name or "")):
                self.parties[name].add(key)
            if record.target.comparable_amount is not None:
                # Cent buckets retrieve nearby alternatives for individual review.
                cents = quantize_to_minor_unit(record.target.comparable_amount)
                self.amounts_by_cent[cents].add(key)

    def _references(
        self, fields: list[BankReviewEvidenceField], bank_amount: Decimal,
    ) -> dict[str, set[BankBusinessLinkMatchSource]]:
        sources: dict[str, set[BankBusinessLinkMatchSource]] = defaultdict(set)
        for field in fields:
            if (source := _SOURCES.get(field.kind)) is None:
                continue
            spans: dict[tuple[int, int], set[str]] = defaultdict(set)
            for word in {*_words(field.value), ""}:
                for number, keys in self.aliases.get(word, {}).items():
                    if not any(self.allocations.records[key].target.amount * bank_amount > 0
                               for key in keys):
                        continue
                    for span in _invoice_number_spans(field.value, number):
                        spans[span].add(number)
            furthest_end = 0
            for start, end in sorted(spans, key=lambda span: (span[0], -span[1])):
                if end <= furthest_end:
                    continue
                furthest_end = end
                numbers = spans[start, end]
                exact = field.value[start:end]
                for number in ({exact} if exact in numbers else numbers):
                    sources[number].add(source)
        return sources

    def _keys(self, reference: str) -> set[BusinessKey]:
        words = _words(reference)
        return self.aliases[words[0] if words else ""][reference]

    def _compatible_references(
        self, facts: EntryMatchFacts,
    ) -> dict[BusinessKey, ReferenceMatches]:
        compatible: dict[BusinessKey, ReferenceMatches] = defaultdict(dict)
        for number, sources in self._references(facts.fields, facts.entry.amount).items():
            for key in self._keys(number):
                target = self.allocations.records[key].target
                if facts.entry.amount * target.amount > 0:
                    compatible[key][number] = sources
        return compatible

    def _candidate(
        self, facts: EntryMatchFacts, record: BusinessRecord,
        references: dict[str, set[BankBusinessLinkMatchSource]], parties: set[str],
        ambiguous_reference: bool, reference_conflict: bool,
    ) -> BankBusinessLinkCandidate:
        entry, target = facts.entry, record.target
        dates: list[tuple[int, Literal["BOOKING", "TRANSACTION"], date]] = []
        if entry.booking_date is not None:
            day = entry.booking_date
            dates.append((abs((day - target.date).days), "BOOKING", day))
        if facts.transaction_day is not None:
            day = facts.transaction_day
            dates.append((abs((day - target.date).days), "TRANSACTION", day))
        distance, kind, day_used = min(dates) if dates else (None, None, None)
        comparable = target.comparable_amount
        difference = (signed_link_difference(entry.amount, comparable)
                      if comparable is not None else None)
        reasons: list[BankBusinessMatchReason] = []
        if record.own_reference in references:
            reasons.append("complete_reference")
        if record.invoice_number in references and target.kind in {"PAYMENT", "REFUND"}:
            reasons.append("linked_invoice_reference")
        name = search_key(record.party_name or "")
        if name and name in parties:
            reasons.append("exact_party")
        if target.kind == "PURCHASE" and name and parties - {name}:
            reasons.append("party_mismatch")
        if reference_conflict:
            reasons.append("reference_conflict")
        if ambiguous_reference:
            reasons.append("ambiguous_reference")
        reasons.append(
            "currency_not_comparable" if difference is None else
            "exact_amount" if difference == 0 else "amount_difference",
        )
        reasons.append(
            "missing_date" if distance is None else
            "within_seven_days" if distance <= 7 else "outside_seven_days",
        )
        if record.private_purchase:
            reasons.append("private_purchase")
        if target.kind in {"INVOICE", "REFUND"}:
            reasons.append("individual_target")
        if any(other != entry.id for other, _ in self.allocations.usage(record)):
            reasons.append("target_in_use")
        if self.allocations.historical_overlap(record):
            reasons.append("historical_overlap")
        sources = set().union(*references.values()) if references else set()
        return BankBusinessLinkCandidate(
            **target.model_dump(), reasons=reasons,
            match_sources=[source for source in _NAMESPACE if source in sources],
            related_settlement_id=record.invoice_id if target.kind != "INVOICE" else None,
            related_settlement_number=(
                display_text(record.invoice_number) if target.kind != "INVOICE" else None
            ),
            payment_invoice_id=target.id if record.payment_available else None,
            available_amount=self.allocations.available(record, exclude=entry.id),
            difference=difference, bank_date=day_used, bank_date_kind=kind, date_gap=distance,
        )

    def candidates(
        self, facts: EntryMatchFacts, manual_keys: set[BusinessKey] | None = None,
    ) -> list[BankBusinessLinkCandidate]:
        if not facts.business_link_allowed:
            return []
        entry = facts.entry
        parties = {
            search_key(field.value) for field in facts.fields
            if field.kind in {"party", _PARTY[entry.amount > 0]}
        } - {""}
        references = self._compatible_references(facts)
        keys = set(references)
        if entry.amount < 0:
            keys.update(key for party in parties for key in self.parties.get(party, ()))
        if entry.amount:
            keys.update(self.amounts_by_cent.get(entry.amount, ()))
        documented = [field.value for field in facts.fields if field.kind == "reference" and
                      (field.location.kind != "XML" or field.source_label == "RfrdDocInf/Nb")]
        # CAMT CdtrRefInf/Ref is a single identifier. Ustrd is free-form context.
        creditor_references = {
            search_key(field.value) for field in facts.fields
            if field.kind == "remittance" and field.location.kind == "XML"
            and field.source_label == "Ref" and meaningful_reference(field.value)
        }
        result = []
        for key in keys if manual_keys is None else manual_keys:
            record = self.allocations.records[key]
            if entry.amount * record.target.amount <= 0:
                continue
            hits = references.get(key, {})
            number = record.own_reference
            conflicting = record.target.kind == "PURCHASE" and number is not None and (
                bool(creditor_references - {search_key(number)}) or
                any(not any(_invoice_number_spans(value, number)) for value in documented)
            )
            ambiguous = any(
                len({other for other in self._keys(number) if other in references
                     and other[0] == key[0]}) > 1 for number in hits
            )
            candidate = self._candidate(facts, record, hits, parties, ambiguous, conflicting)
            if manual_keys is not None or hits or "within_seven_days" in candidate.reasons:
                result.append(candidate)
        return sorted(result, key=_order)

    def assess(self, rows: list[EntryMatchFacts]) -> dict[UUID, EntryMatch]:
        candidates = {facts.entry.id: self.candidates(facts) for facts in rows}
        plausible = {
            entry: [candidate for candidate in options if _plausible(candidate)]
            for entry, options in candidates.items()
        }
        competitors: dict[BusinessKey, set[UUID]] = defaultdict(set)
        for entry, options in plausible.items():
            for option in options:
                key = _settlement((option.kind, option.id), self.allocations.records)
                competitors[key].add(entry)
        matches = {}
        for facts in rows:
            entry_id = facts.entry.id
            options = candidates[entry_id]
            possible = plausible[entry_id]
            # A document provides context for its receipt, while separate
            # receipts on the same document can still compete with one another.
            context = {option.related_settlement_id for option in possible
                       if option.kind in {"PAYMENT", "REFUND"}}
            independent = [option for option in possible
                           if option.kind != "INVOICE" or option.id not in context]
            target = independent[0] if len(independent) == 1 else None
            competing = {other for option in possible for other in competitors[
                _settlement((option.kind, option.id), self.allocations.records)
            ]} - {entry_id}
            reasons: list[BankBusinessMatchReason] = []
            if len(independent) > 1:
                reasons.append("competing_targets")
            if facts.historical_overlap:
                reasons.append("historical_overlap")
            if competing:
                reasons.append("competing_entries")
            if facts.deferred:
                reasons.append("deferred")
            if facts.conflicting_decision:
                reasons.append("conflicting_decision")
            high = bool(target and _qualifies(target) and not reasons and not facts.blocked
                        and facts.entry.booking_date)
            needs_review = bool(options or facts.historical_overlap)
            status: Literal["high_confidence", "needs_review", "no_match"] = (
                "high_confidence" if high else "needs_review" if needs_review else "no_match"
            )
            matches[entry_id] = EntryMatch(
                BankBusinessMatch(
                    status=status,
                    suggested=target if not facts.conflicting_decision else None,
                    reasons=reasons, competing_entry_ids=sorted(competing),
                ),
                options[:50],
            )
        return matches


def _plausible(candidate: BankBusinessLinkCandidate) -> bool:
    return bool(candidate.match_sources) or (
        candidate.kind == "PURCHASE" and "exact_party" in candidate.reasons
        and "within_seven_days" in candidate.reasons
    )


def _qualifies(candidate: BankBusinessLinkCandidate) -> bool:
    reasons = set(candidate.reasons)
    if not {"exact_amount", "within_seven_days"} <= reasons or reasons & {
        "party_mismatch", "reference_conflict", "private_purchase", "ambiguous_reference",
        "target_in_use", "historical_overlap",
    }:
        return False
    if candidate.kind == "PAYMENT":
        return bool({"complete_reference", "linked_invoice_reference"} & reasons)
    return candidate.kind == "PURCHASE" and bool({"complete_reference", "exact_party"} & reasons)
