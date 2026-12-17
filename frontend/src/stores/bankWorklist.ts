import { defineStore } from 'pinia'
import { ref, shallowRef } from 'vue'
import { ApiError } from '../api/http'
import { readBankWorklist, type BankReviewList, type BankReviewSearch } from '../api/bank'

export const useBankWorklistStore = defineStore('bankWorklist', () => {
  const result = shallowRef<BankReviewList | null>(null)
  const error = ref<'invalidFilters' | 'loadFailed' | null>(null)
  const loading = ref(false)
  const selected = ref<string[]>([])
  let generation = 0

  function invalidate() {
    generation++
    loading.value = true
    error.value = null
  }

  async function load(filters: BankReviewSearch) {
    invalidate()
    const request = generation
    try {
      const response = await readBankWorklist(filters)
      if (request === generation) {
        result.value = response
        return response
      }
    } catch (failure) {
      if (request === generation) {
        error.value = failure instanceof ApiError && failure.status === 422 ? 'invalidFilters' : 'loadFailed'
      }
    } finally {
      if (request === generation) loading.value = false
    }
  }

  function reset() {
    invalidate()
    result.value = null
    selected.value = []
    loading.value = false
  }

  return { result, error, loading, selected, invalidate, load, reset }
})
