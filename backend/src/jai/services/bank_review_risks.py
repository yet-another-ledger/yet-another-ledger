"""Identify review relationships without assigning or merging movements."""

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from jai.schemas.bank import BankEntryRead, BankOpeningRead
from jai.schemas.bank_review import (
    BankReviewEvidenceField,
    BankReviewReason,
    BankReviewRiskGroup,
)
from jai.services.bank_evidence_text import display_text
from jai.services.bank_owner_history import (
    EntryFacts,
    manual_link_dates,
    read_unlinked_manual_candidates,
)
from jai.services.bank_posting_match import ExistingEntry
from jai.services.bank_review_evidence import search_key

_TRANSFER = re.compile(r"\b(?:transfer|overboeking|eigen rekening|test payment|testbetaling)\b")
_TAX = re.compile(r"\b(?:belastingdienst|btw|omzetbelasting|vat|tax authority)\b")
_PRIVATE = re.compile(r"\b(?:privé|privéopname|privéstorting|private|owner drawing)\b")
_PLATFORM = re.compile(r"\b(?:platform|payout|uitbetaling|marketplace settlement)\b")
_REVERSAL = re.compile(r"\b(?:storno|stornering|reversal|terugboeking|chargeback)\b")
_PARTY = {"party", "debtor", "creditor"}
_WORD_FIELDS = _PARTY | {"description", "reference", "remittance"}


def _day(entry: BankEntryRead) -> int:
    day = entry.booking_date or entry.transaction_date
    return day.toordinal() if day else 0


class ReviewRiskIndex:
    def __init__(
        self, entries: dict[UUID, BankEntryRead],
        fields: dict[UUID, list[list[BankReviewEvidenceField]]],
        reversals: set[UUID],
        source_ibans: dict[UUID, str] | None = None,
    ) -> None:
        self.entries = entries
        self.reversals = reversals.copy()
        self.source_ibans = source_ibans or {}
        self.identifiers: dict[UUID, str] = {}
        self.parties: dict[UUID, set[str]] = {}
        self.references: dict[UUID, set[str]] = {}
        self.words: dict[UUID, str] = {}
        by_amount: dict[Decimal, list[tuple[int, UUID]]] = defaultdict(list)
        by_party_amount: dict[tuple[str, Decimal], list[tuple[int, UUID]]] = defaultdict(list)
        for key, entry in entries.items():
            flattened = [field for observation in fields[key] for field in observation]
            party_kinds = {"party", "debtor" if entry.amount > 0 else "creditor"}
            self.parties[key] = {
                search_key(field.value) for field in flattened if field.kind in party_kinds
            } - {""}
            self.references[key] = {
                search_key(field.value) for field in flattened if field.kind == "reference"
            } - {"", "notprovided", "nonref", "n/a", "unknown", "-"}
            self.words[key] = " ".join(
                [search_key(entry.description or ""), *(
                    search_key(display_text(field.value) or "") for field in flattened
                    if field.kind in _WORD_FIELDS
                )]
            )
            if _REVERSAL.search(self.words[key]):
                self.reversals.add(key)
            self.identifiers[key] = re.sub(r"\s+", "", " ".join(
                [search_key(entry.description or ""), *(
                    search_key(field.value) for field in flattened
                )],
            ))
            if entry.amount and (day := _day(entry)):
                by_amount[entry.amount].append((day, key))
                for party in self.parties[key]:
                    by_party_amount[party, abs(entry.amount)].append((day, key))
        self.by_amount = {key: sorted(values) for key, values in by_amount.items()}
        self.by_party_amount = {key: sorted(values) for key, values in by_party_amount.items()}

    def _group(
        self, ids: set[UUID], reason: BankReviewReason, entry: BankEntryRead,
    ) -> BankReviewRiskGroup:
        return BankReviewRiskGroup(
            reason=reason,
            related_entry_ids=sorted(ids),
            signed_total=entry.amount + sum((self.entries[key].amount for key in ids), Decimal(0)),
        )

    def _mentions_source(self, entry_id: UUID, source_id: UUID) -> bool:
        iban = re.sub(r"\s+", "", self.source_ibans.get(source_id, "")).casefold()
        return bool(iban and iban in self.identifiers[entry_id])

    def groups(
        self, entry_id: UUID, confirmed_reversals: set[UUID] | None = None,
    ) -> list[BankReviewRiskGroup]:
        entry = self.entries[entry_id]
        words = self.words[entry_id]
        groups = [
            BankReviewRiskGroup(reason=reason)
            for reason, pattern in _KEYWORDS
            if pattern.search(words)
        ]
        reversal = entry_id in self.reversals
        if reversal:
            groups.append(BankReviewRiskGroup(reason="reversal_indicator"))
        if confirmed_reversals:
            groups.append(self._group(confirmed_reversals, "confirmed_reversal", entry))
        if not entry.amount or not (day := _day(entry)):
            return groups
        parties = self.parties[entry_id]
        cross_account = {
            key for key in _within(self.by_amount.get(-entry.amount, []), day, 3)
            if self.entries[key].source_id != entry.source_id
        }
        likely = {
            key for key in cross_account if (
                _TRANSFER.search(words) or _TRANSFER.search(self.words[key])
                or self.references[entry_id] & self.references[key]
                or self._mentions_source(entry_id, self.entries[key].source_id)
                or self._mentions_source(key, entry.source_id)
            )
        }
        if likely:
            groups.append(self._group(likely, "possible_own_transfer", entry))
        weak = cross_account - likely
        if self.reversals:
            weak.update(
                key for key in _within(self.by_amount.get(-entry.amount, []), day, 7)
                if self.entries[key].source_id == entry.source_id and (
                    (reversal and _day(self.entries[key]) <= day)
                    or (key in self.reversals and _day(self.entries[key]) >= day)
                )
            )
        if confirmed_reversals:
            weak.difference_update(confirmed_reversals)
        if weak:
            groups.append(self._group(weak, "possible_counter_entry", entry))

        party_matches = {
            key for party in parties
            for key in _within(self.by_party_amount.get((party, abs(entry.amount)), []), day, 7)
        } - {entry_id}
        repeats = {key for key in party_matches if self.entries[key].amount == entry.amount}
        if repeats:
            groups.append(self._group(repeats, "duplicate_charge", entry))
        if any(self.entries[key].amount == -entry.amount for key in party_matches):
            groups.append(self._group(party_matches, "opposing_supplier_movement", entry))
        return groups


_KEYWORDS: tuple[tuple[BankReviewReason, re.Pattern[str]], ...] = (
    ("tax_indicator", _TAX), ("private_indicator", _PRIVATE), ("platform_indicator", _PLATFORM),
)


def _within(index: list[tuple[int, UUID]], day: int, distance: int) -> list[UUID]:
    start = bisect_left(index, day - distance, key=lambda item: item[0])
    stop = bisect_right(index, day + distance, key=lambda item: item[0])
    return [key for _, key in index[start:stop]]


async def manual_risk_index(
    session: AsyncSession,
) -> dict[tuple[Decimal, date], list[UUID]]:
    index: dict[tuple[Decimal, date], list[UUID]] = defaultdict(list)
    for row in await read_unlinked_manual_candidates(session):
        amount = row.amount if row.direction == "CONTRIBUTION" else -row.amount
        index[amount, row.movement_date].append(row.movement_id)
    return index


def manual_risk_group(
    entry: BankEntryRead, opening: BankOpeningRead | None, evidence: ExistingEntry,
    index: dict[tuple[Decimal, date], list[UUID]],
) -> BankReviewRiskGroup | None:
    matching = {
        key for day in manual_link_dates(EntryFacts(entry, opening, evidence, []))
        for key in index.get((entry.amount, day.date), [])
    }
    if matching:
        return BankReviewRiskGroup(
            reason="manual_owner_candidate", related_movement_ids=sorted(matching),
        )
    return None
