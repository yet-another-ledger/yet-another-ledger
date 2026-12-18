<script setup lang="ts">
import { computed, inject } from 'vue'
import { NFormItem } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import { vatFieldErrors } from './vatBalanceDraft'

const props = defineProps<{ prefix: string; name: string; label: string }>()
const { t } = useI18n()
const errors = inject(vatFieldErrors)
const id = computed(() => props.prefix + '-' + props.name)
const error = computed(() => errors?.value[props.name])
const feedback = computed(() => error.value ? t('vatBalance.fieldError.' + error.value) : undefined)
</script>

<template>
  <NFormItem :label="label" :label-props="{ for: id, id: id + '-label' }"
    :validation-status="error ? 'error' : undefined" role="group" :aria-labelledby="id + '-label'"
    :aria-describedby="error ? id + '-feedback' : undefined"
    :data-invalid-vat-field="error ? name : undefined">
    <slot :id="id" :aria="error ? { 'aria-invalid': true, 'aria-describedby': id + '-feedback' } : {}" />
    <template v-if="feedback" #feedback>
      <span :id="id + '-feedback'">{{ feedback }}</span>
    </template>
  </NFormItem>
</template>
