<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { NFormItem, NInput, NRadio, NRadioGroup } from 'naive-ui'
import type { BankEvidenceLocation, BankPostingOverlap } from '../../api/bank'
import BankPostingObservation from './BankPostingObservation.vue'
import { keepBoth } from './bankPostingReview'

const props = defineProps<{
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
const hasChoices = computed(() => props.overlap.can_keep_both || props.overlap.matches.some(match => match.can_link))
</script>

<template>
  <fieldset class="posting-overlap" :data-overlap-id="overlap.incoming.candidate_id">
    <legend :id="`posting-overlap-label-${overlap.incoming.candidate_id}`">
      {{ t('bankImport.posting.compareAt', { location: evidenceLocation(overlap.incoming.location) }) }}
    </legend>
    <div v-if="hasChoices || reason" class="posting-decision">
      <p v-if="changed" role="status">{{ t('bankImport.posting.choiceChanged') }}</p>
      <n-radio-group
        v-if="hasChoices"
        class="posting-choices"
        role="radiogroup"
        :aria-labelledby="`posting-overlap-label-${overlap.incoming.candidate_id}`"
        :name="`posting-${overlap.incoming.candidate_id}`"
        :value="choice"
        :disabled="disabled"
        @update:value="emit('choice', String($event))"
      >
        <template v-for="(match, index) in overlap.matches" :key="match.entry_id">
          <n-radio v-if="match.can_link" :value="match.entry_id">
            {{ overlap.matches.length === 1 ? t('bankImport.posting.linkExisting')
              : t('bankImport.posting.linkOption', { number: index + 1 }) }}
          </n-radio>
        </template>
        <n-radio v-if="overlap.can_keep_both" :value="keepBoth">
          {{ t('bankImport.posting.keepBoth') }}
        </n-radio>
      </n-radio-group>
      <n-form-item :label="t('bankImport.posting.reason')" :show-feedback="false"
        :label-props="{ for: `posting-reason-${overlap.incoming.candidate_id}` }" required>
        <n-input
          :value="reason"
          type="textarea"
          :input-props="{ id: `posting-reason-${overlap.incoming.candidate_id}`, 'aria-required': 'true' }"
          :disabled="disabled"
          @update:value="emit('reason', $event)"
        />
      </n-form-item>
    </div>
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
        </div>
      </section>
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
  align-items: start;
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
.posting-decision {
  display: grid;
  gap: 0.75rem;
  max-width: 38rem;
  margin-bottom: 1rem;
}
.posting-choices {
  display: grid;
  justify-items: start;
  gap: 0.5rem;
}
</style>
