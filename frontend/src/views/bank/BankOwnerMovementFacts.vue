<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import type { BankOwnerMovement } from '../../api/bank'

defineProps<{ movement: BankOwnerMovement }>()
const { t } = useI18n()
</script>

<template>
  <dl class="bank-decision-facts">
    <div>
      <dt>{{ t('bankDecision.movementDate') }}</dt>
      <dd><time :datetime="movement.movement_date">{{ movement.movement_date }}</time></dd>
    </div>
    <div>
      <dt>{{ t('bankDecision.directionLabel') }}</dt>
      <dd>{{ t(`bankDecision.direction.${movement.direction}`) }}</dd>
    </div>
    <div>
      <dt>{{ t('bankLedger.entryAmount') }}</dt>
      <dd>{{ movement.amount }}</dd>
    </div>
    <div>
      <dt>{{ t('bankDecision.originLabel') }}</dt>
      <dd>{{ t(movement.origin === 'MANUAL' && movement.bank_entry_id
        ? 'bankDecision.linkedOrigin' : `bankDecision.origin.${movement.origin}`) }}</dd>
    </div>
    <div v-if="movement.status === 'VOID'">
      <dt>{{ t('bankDecision.statusLabel') }}</dt>
      <dd>{{ t('bankDecision.voided') }}</dd>
    </div>
    <div>
      <dt>{{ t('bankDecision.explanation') }}</dt>
      <dd>{{ movement.explanation }}</dd>
    </div>
    <div v-if="movement.evidence">
      <dt>{{ t('bankDecision.evidenceLabel') }}</dt>
      <dd>{{ movement.evidence }}</dd>
    </div>
    <div v-if="movement.bank_effect">
      <dt>{{ t('bankDecision.bankEffect') }}</dt>
      <dd>{{ t(`bankDecision.effect.${movement.bank_effect}`) }}</dd>
    </div>
  </dl>
</template>

<style src="./bankLedgerDecisions.css" scoped></style>
