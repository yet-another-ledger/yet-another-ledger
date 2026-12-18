<script setup lang="ts">
import { NInput } from 'naive-ui'
import { useI18n } from 'vue-i18n'
import VatBalanceField from './VatBalanceField.vue'
import type { VatEvidence } from '../../api/vatBalance'

const evidence = defineModel<VatEvidence>({ required: true })
const props = defineProps<{ prefix: string; name: string }>()
const { t } = useI18n()
</script>

<template>
  <VatBalanceField :label="t('vatBalance.reference')" :prefix="props.prefix" :name="name + '-reference'" v-slot="{ id, aria }">
    <NInput v-model:value="evidence.reference" maxlength="4000"
      :input-props="{ id, ...aria }" />
  </VatBalanceField>
  <VatBalanceField :label="t('vatBalance.explanation')" :prefix="props.prefix" :name="name + '-explanation'" v-slot="{ id, aria }">
    <NInput v-model:value="evidence.explanation" type="textarea" maxlength="4000"
      :autosize="{ minRows: 2, maxRows: 5 }" :input-props="{ id, ...aria }" />
  </VatBalanceField>
</template>
