"""Read searchable evidence without modifying a posted movement or its snapshots."""

import asyncio
from collections import defaultdict
from itertools import combinations

from jai.schemas.bank_import import (
    BankCamtEntryRead,
    BankCamtReference,
    BankCamtRemittanceDocumentRead,
    BankCandidateRead,
    BankDateObservation,
)
from jai.schemas.bank_review import (
    BankEvidenceKind,
    BankReviewEvidenceField,
    BankReviewObservation,
    BankReviewReason,
)
from jai.services import bank_camt
from jai.services.bank_evidence_text import display_text
from jai.services.bank_import import original_matches
from jai.services.bank_owner_history import display_observation
from jai.services.bank_posting_evidence import Candidate, OriginalBankFile, meaningful_reference
from jai.services.storage import Storage

_CORE_FIELDS: tuple[BankEvidenceKind, ...] = ("description", "reference")
type ComparableValues = dict[tuple[str, ...], set[str]]


def search_key(text: str) -> str:
    return " ".join(text.casefold().split())


class OriginalCamt:
    """Per-read cache keyed by immutable, RLS-authorized original storage keys."""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.files: dict[OriginalBankFile, dict[str, BankCamtEntryRead]] = {}

    def _read(self, original: OriginalBankFile) -> dict[str, BankCamtEntryRead]:
        try:
            content = self.storage.open(original.storage_key)
        except FileNotFoundError:
            return {}
        if not original_matches(content, original.size_bytes, original.sha256):
            return {}
        return {
            row.source_location.xml_path: row.camt
            for group in bank_camt.extract(content).statements
            for row in group.candidates
            if row.source_location.xml_path is not None and row.camt is not None
        }

    async def resolve(self, candidate: Candidate) -> BankCamtEntryRead | None:
        raw = candidate.original
        if raw is None or raw.camt is None:
            return None
        camt = raw.camt
        original = candidate.original_file
        path = raw.source_location.xml_path
        if camt.remittance_fields is not None or original is None or path is None:
            return camt
        if original not in self.files:
            self.files[original] = await asyncio.to_thread(self._read, original)
        return self.files[original].get(path, camt)


def _camt_fields(raw: BankCandidateRead, camt: BankCamtEntryRead) -> list[BankReviewEvidenceField]:
    fields: list[BankReviewEvidenceField] = []
    references = [*camt.references]
    for block in camt.entry_details:
        if block.batch is not None:
            references.extend(block.batch.references)
    if camt.external_details:
        references.extend(camt.external_details.message_fields)
    remittances = camt.remittance_fields
    if remittances is None:
        fields.extend(
            BankReviewEvidenceField(kind="remittance", location=raw.source_location, value=value)
            for value in camt.remittance
        )
    for detail in camt.transaction_details:
        references.extend(detail.references)
        fields.extend(
            BankReviewEvidenceField(
                kind="reference", location=doc.source_location, source_label="RfrdDocInf/Nb",
                value=doc.number,
            )
            for doc in detail.remittance_documents
        )
        fields.extend(
            BankReviewEvidenceField(
                kind="remittance", location=item.location, source_label=item.kind, value=item.value,
            )
            for item in detail.remittance_fields or ()
        )
        if detail.remittance_fields is None:
            fields.extend(
                BankReviewEvidenceField(kind="remittance", location=detail.source_location, value=v)
                for v in detail.remittance
            )
        fields.extend(
            BankReviewEvidenceField(
                kind="debtor" if item.kind == "Dbtr" else "creditor",
                location=item.location, value=item.value,
            )
            for item in detail.party_names or ()
        )
    fields.extend(
        BankReviewEvidenceField(
            kind="remittance", location=item.location, source_label=item.kind, value=item.value,
        )
        for item in remittances or ()
    )
    fields.extend(
        BankReviewEvidenceField(
            kind="reference", location=item.location, source_label=item.kind, value=item.value,
        )
        for item in references
    )
    return fields


def raw_evidence_fields(
    candidate: Candidate, camt: BankCamtEntryRead | None
) -> list[BankReviewEvidenceField]:
    reviewed = candidate.observation
    raw = candidate.original
    fields = _camt_fields(raw, camt) if raw is not None and camt is not None else []
    if raw is not None:
        if raw.csv is not None:
            fields.extend(
                BankReviewEvidenceField(
                    kind=kind, source_label=header, location=raw.source_location,
                    value=raw.csv.fields[header],
                )
                for kind, header in raw.csv.text_columns.items()
                if header in raw.csv.fields
            )
        for kind in _CORE_FIELDS:
            original = getattr(raw, kind)
            if original and not any(
                field.kind == kind and field.value.strip() == original.strip() for field in fields
            ):
                fields.append(
                    BankReviewEvidenceField(kind=kind, location=raw.source_location, value=original)
                )
    for kind in _CORE_FIELDS:
        value = getattr(reviewed, kind)
        if value and (raw is None or value != getattr(raw, kind)):
            fields.append(BankReviewEvidenceField(
                kind=kind, location=reviewed.location, value=value, reviewed=True,
            ))

    return [
        field for field in fields
        if field.kind != "reference" or meaningful_reference(field.value.strip())
    ]


def display_evidence_fields(fields: list[BankReviewEvidenceField]) -> list[BankReviewEvidenceField]:
    result = []
    for field in fields:
        value = display_text(field.value)
        if value and (field.kind != "reference" or meaningful_reference(value)):
            result.append(field.model_copy(update={
                "value": value, "source_label": display_text(field.source_label),
            }))
    return result


def _dates(candidate: Candidate, camt: BankCamtEntryRead | None) -> list[BankDateObservation]:
    raw = candidate.original
    if raw is None:
        return []
    dates = list(raw.date_observations)
    if camt is not None:
        dates.extend(date for item in camt.transaction_details for date in item.date_observations)
    unique = {item.model_dump_json(): item for item in dates}
    return [
        item.model_copy(update={
            "raw_value": display_text(item.raw_value) or "",
            "source_label": display_text(item.source_label) or "",
        })
        for item in unique.values()
    ]


def _is_batch(camt: BankCamtEntryRead | None) -> bool:
    return camt is not None and (
        len(camt.entry_details) > 1
        or len(camt.transaction_details) > 1
        or camt.external_details is not None
        or any(block.batch is not None for block in camt.entry_details)
    )


def evidence_reasons(
    candidates: list[Candidate],
    camt_entries: list[BankCamtEntryRead | None],
    all_fields: list[list[BankReviewEvidenceField]],
) -> list[BankReviewReason]:
    reasons: list[BankReviewReason] = []
    if any(_is_batch(camt) for camt in camt_entries):
        reasons.append("bank_evidence_batch")

    known: dict[tuple[str, ...], set[frozenset[str]]] = defaultdict(set)
    for candidate, camt, fields in zip(candidates, camt_entries, all_fields, strict=True):
        for key, values in _comparable_values(candidate, camt, fields).items():
            known[key].add(frozenset(values))

    if any(
        left.isdisjoint(right)
        for observations in known.values()
        for left, right in combinations(observations, 2)
    ) or any(
        len({value for fact in candidates if (value := getattr(fact.observation, kind))}) > 1
        for kind in ("booking_date", "value_date", "transaction_date")
    ):
        reasons.append("bank_evidence_conflict")
    return reasons


def _add_reference(values: ComparableValues, key: tuple[str, ...], raw: str | None) -> None:
    value = search_key(raw or "")
    if meaningful_reference(value):
        values[key].add(value)


def _creditor_references(
    values: ComparableValues, level: str, fields: list[BankCamtReference] | None,
) -> None:
    for field in fields or ():
        # Within remittance_fields, only CdtrRefInf/Ref has kind Ref.
        if field.kind == "Ref":
            _add_reference(values, (level, "creditor_reference"), field.value)


def _document_reference(values: ComparableValues, doc: BankCamtRemittanceDocumentRead) -> None:
    # Scope the comparison to a uniquely reported standard document type and issuer.
    # Untyped and proprietary numbers remain available as evidence.
    codes = [item.value for item in doc.type_fields if item.kind == "Cd"]
    issuers = [item.value for item in doc.type_fields if item.kind == "Issr"]
    if len(codes) != 1 or len(issuers) > 1 or any(
        item.kind == "Prtry" for item in doc.type_fields
    ):
        return
    code = search_key(codes[0])
    issuer = search_key(issuers[0]) if issuers else ""
    if meaningful_reference(code) and (issuer or not issuers):
        _add_reference(
            values, ("transaction", "document_number", code, issuer), doc.number,
        )


def _comparable_values(
    candidate: Candidate,
    camt: BankCamtEntryRead | None,
    fields: list[BankReviewEvidenceField],
) -> ComparableValues:
    values: ComparableValues = defaultdict(set)
    batch = _is_batch(camt)
    if camt is not None:
        for ref in camt.references:
            _add_reference(values, ("entry", ref.kind), ref.value)
        _creditor_references(values, "entry", camt.remittance_fields)
        if not batch:
            for detail in camt.transaction_details:
                for ref in detail.references:
                    # Proprietary labels can represent different bank-defined identifiers.
                    if ref.kind != "Prtry":
                        _add_reference(values, ("transaction", ref.kind), ref.value)
                _creditor_references(values, "transaction", detail.remittance_fields)
                for doc in detail.remittance_documents:
                    _document_reference(values, doc)

    raw = candidate.original
    if raw is not None and raw.csv is not None:
        header = raw.csv.text_columns.get("reference")
        if header is not None:
            _add_reference(values, ("csv", header), candidate.observation.reference)

    if not batch:
        for field in fields:
            if field.kind in {"party", "debtor", "creditor"}:
                role = field.kind
                amount = candidate.observation.amount
                if role == "party" and amount:
                    role = "debtor" if amount > 0 else "creditor"
                if name := search_key(field.value):
                    values["party", role].add(name)
    return values


def review_observation(
    candidate: Candidate, camt: BankCamtEntryRead | None, fields: list[BankReviewEvidenceField]
) -> BankReviewObservation:
    fact = display_observation(candidate)
    return BankReviewObservation(
        original=fact.original, reviewed=fact.reviewed, fields=display_evidence_fields(fields),
        dates=_dates(candidate, camt),
    )
