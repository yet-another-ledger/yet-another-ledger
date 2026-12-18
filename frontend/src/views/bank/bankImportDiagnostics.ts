import type { BankPostingIssue, BankReviewDiagnostic } from '../../api/bank'

export type LinkedPostingIssues = Map<string, Set<BankPostingIssue>>

export function diagnosticTarget(issue: BankReviewDiagnostic) {
  return issue.missing_field ?? issue.review_target
}

export function diagnosticKey(issue: BankReviewDiagnostic): string {
  const field = diagnosticTarget(issue)
  const location = issue.location
  return JSON.stringify([
    issue.code, issue.severity, issue.message,
    field?.statement_id, field?.candidate_id, field?.field,
    location?.kind, location?.row, location?.page, location?.xml_path,
  ])
}

export function sharedDiagnostics(issues: BankPostingIssue[], diagnostics: BankReviewDiagnostic[]) {
  const previewKeys = new Set(diagnostics.map(diagnosticKey))
  const postingIssues: LinkedPostingIssues = new Map()
  const separateIssues = issues.filter(issue => {
    const keys = issue.review_diagnostics?.map(diagnosticKey) ?? []
    if (!keys.length || keys.some(key => !previewKeys.has(key))) return true
    for (const key of keys) {
      const matches = postingIssues.get(key) ?? new Set()
      matches.add(issue)
      postingIssues.set(key, matches)
    }
    return false
  })
  return { separateIssues, postingIssues }
}
