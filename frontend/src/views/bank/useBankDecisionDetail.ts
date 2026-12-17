import { computed, ref, shallowRef } from 'vue'
import { readBankDecisionConflict } from '../../api/bank'
import { readClosedBookYearConflict, type ClosedBookYearConflict } from '../../api/bookYears'
import { ApiError } from '../../api/http'

type DecisionConflict = ReturnType<typeof readBankDecisionConflict>

export function useBankDecisionDetail<T extends { current: { version: number } }>(
  read: (conflict: DecisionConflict) => Promise<T>,
  changed: () => void,
  shouldReviewRefresh: (previous: T, next: T) => boolean,
  onRead?: (next: T, conflictRead: boolean) => void,
  minimumVersion?: () => number,
) {
  const detail = shallowRef<T | null>(null)
  const loading = ref(false)
  const loadFailed = ref(false)
  const saving = ref(false)
  const errorKey = ref<string | null>(null)
  const conflict = shallowRef<ReturnType<typeof readBankDecisionConflict>>(null)
  const closedYearConflict = shallowRef<ClosedBookYearConflict | null>(null)
  const busy = computed(() => loading.value || saving.value)
  const needsReview = ref(false)
  const canReviewLatest = computed(() => needsReview.value && !busy.value && !loadFailed.value)
  let refreshPending = false
  let conflictReadPending = false

  async function reload() {
    if (loading.value) return
    refreshPending = false
    loading.value = true
    loadFailed.value = false
    const currentConflict = conflict.value
    try {
      const next = await read(currentConflict)
      if (next.current.version < Math.max(
        currentConflict?.current_version ?? 0, minimumVersion?.() ?? 0,
      )) {
        loadFailed.value = true
        return
      }
      const previous = detail.value
      if (!currentConflict && previous && shouldReviewRefresh(previous, next)) needsReview.value = true
      detail.value = next
      const conflictRead = conflictReadPending
      conflictReadPending = false
      if (onRead) onRead(next, conflictRead)
      else if (conflictRead) changed()
    } catch {
      loadFailed.value = true
    } finally {
      loading.value = false
      refreshIfPending()
    }
  }

  function refreshIfPending() {
    if (refreshPending && !busy.value) void reload()
  }

  function refresh() {
    refreshPending = true
    refreshIfPending()
  }

  function clearFeedback() {
    errorKey.value = null
    conflict.value = null
    closedYearConflict.value = null
    needsReview.value = false
    conflictReadPending = false
  }

  function acceptLatest() {
    if (canReviewLatest.value) clearFeedback()
  }

  async function save(
    write: () => Promise<T>,
    handleInlineConflict?: (conflict: NonNullable<DecisionConflict>) => boolean,
  ): Promise<boolean> {
    if (busy.value || needsReview.value || loadFailed.value) return false
    saving.value = true
    clearFeedback()
    try {
      detail.value = await write()
      changed()
      return true
    } catch (error) {
      closedYearConflict.value = readClosedBookYearConflict(error)
      if (closedYearConflict.value) return false
      const currentConflict = readBankDecisionConflict(error)
      if (currentConflict && handleInlineConflict?.(currentConflict)) return false
      conflict.value = currentConflict
      if (currentConflict) {
        needsReview.value = true
        conflictReadPending = true
        await reload()
      } else {
        errorKey.value = error instanceof ApiError && error.status === 422
          ? 'bankDecision.invalidInput'
          : 'bankDecision.saveFailed'
      }
      return false
    } finally {
      saving.value = false
      refreshIfPending()
    }
  }

  return { detail, loading, loadFailed, saving, busy, errorKey, conflict, closedYearConflict, needsReview,
    canReviewLatest, reload, refresh, clearFeedback, acceptLatest, save }
}
