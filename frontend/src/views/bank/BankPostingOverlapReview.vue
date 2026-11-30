<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { NInput } from 'naive-ui'
import type { BankEvidenceLocation, BankPostingOverlap } from '../../api/bank'
import BankPostingObservation from './BankPostingObservation.vue'
import { keepBoth } from './bankPostingReview'

defineProps<{
  overlap: BankPostingOverlap
  choice: string
  reason: string
  changed: boolean
  disabled: boolean
  currency: string | null
  evidenceLocation: (location: BankEvidenceLocation | null) => string
  showValue: (value: string | null) => string
}>()
const emit = defineEmits<{ choice: [value: string]; reason: [value: string] }>()
const { t } = useI18n()
</script>

<template>
  <fieldset class="posting-overlap" :data-overlap-id="overlap.incoming.candidate_id">
    <legend>{{ t('bankImport.posting.compareAt', { location: evidenceLocation(overlap.incoming.location) }) }}</legend>
    <div class="posting-evidence">
      <section :aria-label="t('bankImport.posting.incoming')">
        <h4>{{ t('bankImport.posting.incoming') }}</h4>
        <BankPostingObservation
          :observation="overlap.incoming"
          :currency="currency"
          :evidence-location="evidenceLocation"
          :show-value="showValue"
        />
      </section>
      <section :aria-label="t('bankImport.posting.existing')">
        <h4>{{ t('bankImport.posting.existing') }}</h4>
        <div v-for="(match, index) in overlap.matches" :key="match.entry_id" class="posting-match">
          <h5 v-if="overlap.matches.length > 1">
            {{ t('bankImport.posting.existingOption', { number: index + 1 }) }}
          </h5>
          <BankPostingObservation
            v-for="observation in match.observations"
            :key="`${observation.import_id}:${observation.statement_id}:${observation.candidate_id}:${observation.review_version}`"
            :observation="observation"
            :currency="currency"
            :evidence-location="evidenceLocation"
            :show-value="showValue"
          />
          <label v-if="match.can_link" class="posting-choice">
            <input
              :name="`posting-${overlap.incoming.candidate_id}`"
              type="radio"
              :value="match.entry_id"
              :checked="choice === match.entry_id"
              :disabled="disabled"
              @change="emit('choice', match.entry_id)"
            />
            {{ overlap.matches.length === 1 ? t('bankImport.posting.linkExisting')
              : t('bankImport.posting.linkOption', { number: index + 1 }) }}
          </label>
        </div>
      </section>
    </div>
    <label v-if="overlap.can_keep_both" class="posting-choice">
      <input
        :name="`posting-${overlap.incoming.candidate_id}`"
        type="radio"
        :value="keepBoth"
        :checked="choice === keepBoth"
        :disabled="disabled"
        @change="emit('choice', keepBoth)"
      />
      {{ t('bankImport.posting.keepBoth') }}
    </label>
    <div v-if="overlap.can_keep_both || overlap.matches.some(match => match.can_link) || reason" class="posting-reason">
      <p v-if="changed" role="status">{{ t('bankImport.posting.choiceChanged') }}</p>
      <label :for="`posting-reason-${overlap.incoming.candidate_id}`">{{ t('bankImport.posting.reason') }}</label>
      <n-input
        :value="reason"
        type="textarea"
        :input-props="{ id: `posting-reason-${overlap.incoming.candidate_id}`, 'aria-required': 'true' }"
        :disabled="disabled"
        @update:value="emit('reason', $event)"
      />
    </div>
  </fieldset>
</template>

<style scoped>
.posting-overlap {
  min-width: 0;
  margin: 0;
  padding: 0.75rem;
  border: 1px solid var(--n-border-color);
  border-radius: 4px;
}
.posting-overlap legend {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.posting-evidence {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(16rem, 100%), 1fr));
  gap: 0.75rem;
}
.posting-evidence section,
.posting-match {
  min-width: 0;
  border: 1px solid var(--n-border-color);
  border-radius: 4px;
  padding: 0.75rem;
}
.posting-match + .posting-match,
.posting-match > :deep(.posting-observation + .posting-observation) {
  margin-top: 0.75rem;
}
.posting-evidence :is(h4, h5) {
  margin: 0 0 0.5rem;
}
.posting-choice {
  display: flex;
  align-items: baseline;
  gap: 0.35rem;
  margin-block: 0.5rem;
}
.posting-reason {
  display: grid;
  gap: 0.35rem;
  max-width: 38rem;
  margin-top: 0.75rem;
}
</style>
