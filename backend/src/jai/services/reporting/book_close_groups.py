"""Navigation projection of the existing pre-close issues."""

from collections import defaultdict
from datetime import date
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from jai.schemas.book_year import (
    BookCloseGroupKind,
    BookCloseGroupScope,
    BookCloseGroupSource,
    BookCloseIssue,
    BookCloseIssueCode,
    BookCloseIssueGroup,
)
from jai.services.bank_review_history import latest_reviews

_GROUPS: dict[BookCloseGroupKind, tuple[BookCloseIssueCode, ...]] = {
    "eligibility": ("too_early", "already_closed"),
    "classification": ("classification_unresolved",),
    "book_inputs": (
        "book_amount_unknown", "book_input_needs_review",
        "accounting_basis_unavailable", "profit_loss_input_needs_review",
    ),
    "balances": ("opening_balance_difference", "closing_balance_difference", "equity_difference"),
    "coverage": (
        "bank_boundary_missing", "bank_coverage_gap", "bank_cutoff_unresolved",
        "bank_allocation_discrepancy", "import_conflicts_with_books",
        "import_needed_for_books", "pending_import",
    ),
    "opening": ("opening_undocumented", "predecessor_not_closed"),
    "assets": ("asset_use_missing",),
    "funding": ("private_funding_basis_missing", "private_funding_overlap"),
    "vat": ("vat_balance_reconfirmation",),
    "filing": ("filing_edition_unavailable", "filing_inputs_pending"),
    "optional_links": ("optional_business_link_missing",),
}
_GROUP_BY_CODE = {code: kind for kind, codes in _GROUPS.items() for code in codes}
_GROUP_ORDER = {kind: index for index, kind in enumerate(_GROUPS)}


async def project_issue_groups(
    session: AsyncSession, year: int, issues: list[BookCloseIssue],
) -> list[BookCloseIssueGroup]:
    entry_ids = {
        UUID(issue.source.id) for issue in issues if issue.source.kind == "bank_entry"
    }
    deferred = {
        str(entry_id) for entry_id, review in (await latest_reviews(session, entry_ids)).items()
        if review.deferred
    } if entry_ids else set()
    unclassified = {
        issue.source.id for issue in issues if issue.code == "classification_unresolved"
    }
    by_group: dict[tuple[BookCloseGroupKind, UUID | None], list[int]] = defaultdict(list)
    for index, issue in enumerate(issues):
        kind = _GROUP_BY_CODE[issue.code]
        # An unknown cutoff is a second reason on this same classification row.
        # Cutoff issues on classified entries and imports stay under coverage.
        if (issue.code == "bank_cutoff_unresolved" and issue.source.kind == "bank_entry"
                and issue.source.id in unclassified):
            kind = "classification"
        account = issue.source.bank_source_id if kind == "classification" else None
        by_group[kind, account].append(index)

    groups = []
    ordered_groups = sorted(by_group, key=lambda group: (_GROUP_ORDER[group[0]], str(group[1])))
    for kind, account in ordered_groups:
        by_source: dict[tuple[str, str, str | None], list[int]] = defaultdict(list)
        for index in by_group[kind, account]:
            source = issues[index].source
            # The opening, closing and period cells of a book row are different inputs.
            position = source.position if source.kind == "book_row" else None
            by_source[source.kind, source.id, position].append(index)
        sources = [
            BookCloseGroupSource(
                issue_indices=indices,
                deferred=source_kind == "bank_entry" and source_id in deferred,
            )
            for (source_kind, source_id, _), indices in by_source.items()
        ]
        groups.append(BookCloseIssueGroup(
            key=f"{kind}-{account}" if account else kind,
            kind=kind,
            scope=BookCloseGroupScope(
                year=year, starts_on=date(year, 1, 1), ends_on=date(year, 12, 31),
                bank_source_id=account,
            ),
            count=len(sources),
            blocker_count=sum(
                any(issues[index].severity == "blocker" for index in source.issue_indices)
                for source in sources
            ),
            notice_count=sum(
                any(issues[index].severity == "notice" for index in source.issue_indices)
                for source in sources
            ),
            sources=sources,
        ))
    return groups
