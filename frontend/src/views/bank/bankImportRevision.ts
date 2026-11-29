import type { BankCandidate, BankImportRevision, BankStatementGroup } from '../../api/bank'

export const statementFields = [
  'source_id', 'coverage_start', 'coverage_end', 'opening_balance', 'closing_balance',
] as const
export const candidateFields = [
  'booking_date', 'value_date', 'transaction_date', 'amount',
  'balance_before', 'balance_after', 'description', 'reference',
] as const
type StatementField = typeof statementFields[number]
type CandidateField = typeof candidateFields[number]
export type RevisionField = StatementField | CandidateField

function fieldValues<T extends RevisionField>(fields: readonly T[], item: Record<T, string | null>) {
  return Object.fromEntries(fields.map(key => [key, item[key] ?? ''])) as Record<T, string>
}

interface Draft<T extends RevisionField> {
  statementId: string
  original: Record<T, string>
  values: Record<T, string>
  reason: string
}

export type RevisionDraft =
  | (Draft<StatementField> & { kind: 'statement' })
  | (Draft<CandidateField> & { kind: 'candidate'; candidateId: string })

export function startRevision(statement: BankStatementGroup, candidate?: BankCandidate): RevisionDraft {
  if (candidate) {
    const original = fieldValues(candidateFields, candidate)
    return { kind: 'candidate', statementId: statement.id, candidateId: candidate.id, original, values: { ...original }, reason: '' }
  }
  const original = fieldValues(statementFields, statement)
  return { kind: 'statement', statementId: statement.id, original, values: { ...original }, reason: '' }
}

function changedFields<T extends RevisionField>(fields: readonly T[], draft: Draft<T>) {
  const changes: Partial<Record<T, string | null>> = {}
  for (const key of fields) {
    if (draft.values[key] !== draft.original[key]) changes[key] = draft.values[key] || null
  }
  return changes
}

function rebaseFields<T extends RevisionField>(fields: readonly T[], draft: Draft<T>, latest: Draft<T>) {
  latest.reason = draft.reason
  for (const key of fields) {
    if (draft.values[key] !== draft.original[key]) latest.values[key] = draft.values[key]
  }
}

export function rebaseRevision(draft: RevisionDraft, latest: RevisionDraft): RevisionDraft {
  if (draft.kind === 'candidate' && latest.kind === 'candidate') {
    rebaseFields(candidateFields, draft, latest)
  } else if (draft.kind === 'statement' && latest.kind === 'statement') {
    rebaseFields(statementFields, draft, latest)
  }
  return latest
}

export function revisionRequest(draft: RevisionDraft, version: number): BankImportRevision | null {
  if (!draft.reason.trim()) return null
  if (draft.kind === 'candidate') {
    const changes = changedFields(candidateFields, draft)
    if (!Object.keys(changes).length) return null
    return {
      expected_review_version: version,
      reason: draft.reason,
      statements: [{ id: draft.statementId, candidates: [{ id: draft.candidateId, ...changes }] }],
    }
  }
  const changes = changedFields(statementFields, draft)
  if (!Object.keys(changes).length) return null
  return {
    expected_review_version: version,
    reason: draft.reason,
    statements: [{ id: draft.statementId, ...changes }],
  }
}
