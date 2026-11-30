import type {
  BankPostingDecision,
  BankPostingGroup,
  BankPostingObservation,
  BankPostingOverlap,
} from '../../api/bank'

export interface PostingDraft {
  choice: string
  reason: string
  evidence: string
  filename: string
  location: BankPostingObservation['location']
}

export const keepBoth = 'KEEP_BOTH'

export function overlapChoices(overlap: BankPostingOverlap): string[] {
  const matches = overlap.matches.filter(match => match.can_link).map(match => match.entry_id)
  return overlap.can_keep_both ? [keepBoth, ...matches] : matches
}

function observationKey(observation: BankPostingObservation): string {
  const { location } = observation
  // A new review version alone does not change the facts the user compared.
  return JSON.stringify([
    observation.import_id, observation.statement_id, observation.candidate_id,
    observation.filename, observation.format, location.kind, location.page, location.row, location.xml_path,
    observation.amount, observation.booking_date, observation.value_date, observation.transaction_date,
    observation.balance_before, observation.balance_after, observation.description, observation.reference,
  ])
}

export function overlapEvidence(group: BankPostingGroup, overlap: BankPostingOverlap): string {
  const matches = overlap.matches.map(match => JSON.stringify([
    match.entry_id, match.can_link, match.observations.map(observationKey).sort(),
  ])).sort()
  return JSON.stringify([
    group.statement_id, group.source_id, group.account_identifier, group.currency,
    group.coverage_start, group.coverage_end, group.opening_balance, group.closing_balance,
    observationKey(overlap.incoming), overlap.can_keep_both, matches,
  ])
}

export function selectedChoice(
  group: BankPostingGroup,
  overlap: BankPostingOverlap,
  draft: PostingDraft | undefined,
): string {
  return draft?.choice && overlapChoices(overlap).includes(draft.choice) &&
    draft.evidence === overlapEvidence(group, overlap) ? draft.choice : ''
}

export function postingDecision(
  group: BankPostingGroup,
  overlap: BankPostingOverlap,
  draft: PostingDraft | undefined,
): BankPostingDecision | null {
  const choice = selectedChoice(group, overlap, draft)
  const reason = draft?.reason.trim()
  if (!choice || !reason) return null
  const candidate_id = overlap.incoming.candidate_id
  return choice === keepBoth
    ? { action: 'KEEP_BOTH', candidate_id, reason }
    : { action: 'LINK_EXISTING', candidate_id, entry_id: choice, reason }
}
