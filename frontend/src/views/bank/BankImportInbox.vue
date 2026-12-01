<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NAlert, NButton, NCard, NFormItem, NSelect, NTag } from 'naive-ui'
import { listBankImports, uploadBankImport, type BankImportSummary } from '../../api/bank'
import { bankImportErrorKey, statusTag, useBankImportPresentation } from './bankImportPresentation'

const { t, locale } = useI18n()
const { sourcesLoading, sourcesFailed, sourceOptions, loadSources, sourceName } = useBankImportPresentation()
const items = ref<BankImportSummary[] | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const file = ref<File | null>(null)
const sourceId = ref<string | null>(null)
const loading = ref(false)
const uploading = ref(false)
const loadError = ref('')
const uploadError = ref('')
const uploaded = ref<{ id: string; filename: string; duplicate: boolean } | null>(null)

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    items.value = await listBankImports()
  } catch (error) {
    loadError.value = bankImportErrorKey(error) ?? 'bankImport.inboxFailed'
  } finally {
    loading.value = false
  }
}

function chooseFile(event: Event) {
  file.value = (event.currentTarget as HTMLInputElement).files?.[0] ?? null
  uploadError.value = ''
  uploaded.value = null
}

async function upload() {
  if (!file.value || uploading.value || loading.value) return
  uploading.value = true
  uploadError.value = ''
  uploaded.value = null
  try {
    const result = await uploadBankImport(file.value, sourceId.value)
    uploaded.value = { id: result.item.id, filename: result.item.file.filename, duplicate: result.duplicate }
    file.value = null
    if (fileInput.value) fileInput.value.value = ''
    sourceId.value = null
    await load()
  } catch (error) {
    uploadError.value = bankImportErrorKey(error) ?? 'bankImport.uploadFailed'
  } finally {
    uploading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="bank-import">
    <header class="import-header">
      <RouterLink :to="{ name: 'bank-ledger' }">{{ t('nav.bankLedger') }}</RouterLink>
      <h1>{{ t('bankImport.inbox') }}</h1>
    </header>

    <n-card size="small" :title="t('bankImport.uploadTitle')">
      <form class="import-form" @submit.prevent="upload">
        <p class="import-form-feedback">{{ t('bankImport.uploadEvidenceHelp') }}</p>
        <n-form-item :label="t('bankImport.file')" :label-props="{ for: 'bank-import-file' }" required>
          <input
            id="bank-import-file"
            ref="fileInput"
            type="file"
            accept=".xml,.csv,.pdf"
            :disabled="uploading"
            @change="chooseFile"
          />
        </n-form-item>
        <n-form-item :label="t('bankImport.optionalSource')" :label-props="{ for: 'bank-import-source' }">
          <n-select
            v-model:value="sourceId"
            :input-props="{ id: 'bank-import-source' }"
            :options="sourceOptions"
            :loading="sourcesLoading"
            :disabled="uploading || sourcesLoading || sourcesFailed"
            :placeholder="t('bankImport.sourceUnassigned')"
            filterable
            clearable
          />
        </n-form-item>
        <n-alert v-if="sourcesFailed" type="warning" class="import-form-feedback">
          {{ t('bankImport.sourcesFailed') }}
          <n-button text @click="loadSources">{{ t('common.retry') }}</n-button>
        </n-alert>
        <n-alert v-if="uploadError" type="error" class="import-form-feedback">{{ t(uploadError) }}</n-alert>
        <n-button id="bank-import-upload" type="primary" attr-type="submit" :loading="uploading" :disabled="!file || loading">
          {{ t('bankImport.upload') }}
        </n-button>
      </form>
    </n-card>

    <n-alert v-if="uploaded" :type="uploaded.duplicate ? 'info' : 'success'">
      {{ t(uploaded.duplicate ? 'bankImport.alreadyUploaded' : 'bankImport.uploaded') }}
      <RouterLink :to="{ name: 'bank-import-preview', params: { id: uploaded.id } }">{{ uploaded.filename }}</RouterLink>
    </n-alert>
    <p v-if="loading" role="status">{{ t('bankImport.loadingInbox') }}</p>
    <n-alert v-if="loadError" type="error">
      {{ t(loadError) }}
      <n-button text :disabled="uploading" @click="load">{{ t('common.retry') }}</n-button>
    </n-alert>

    <section v-if="items" class="import-list" :aria-label="t('bankImport.inbox')">
      <p v-if="!items.length && !loading && !loadError">{{ t('bankImport.emptyInbox') }}</p>
      <n-card v-for="item in items" :key="item.id" size="small" :data-import-id="item.id">
        <template #header>
          <RouterLink :to="{ name: 'bank-import-preview', params: { id: item.id } }">{{ item.file.filename }}</RouterLink>
        </template>
        <template #header-extra>
          <n-tag size="small" :type="statusTag[item.status]">{{ t(`bankImport.status.${item.status}`) }}</n-tag>
        </template>
        <dl class="import-facts">
          <div>
            <dt>{{ t('bankImport.uploadSource') }}</dt><dd>{{ sourceName(item.source_id) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.format') }}</dt><dd>{{ item.file.format }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.uploadedAt') }}</dt>
            <dd><time :datetime="item.created_at">{{ new Date(item.created_at).toLocaleString(locale) }}</time></dd>
          </div>
          <div>
            <dt>{{ t('bankImport.completenessLabel') }}</dt>
            <dd>{{ t(`bankImport.completeness.${item.completeness}`) }}</dd>
          </div>
          <div>
            <dt>{{ t('bankImport.reviewVersion') }}</dt><dd>{{ item.review_version }}</dd>
          </div>
        </dl>
      </n-card>
    </section>
  </div>
</template>

<style scoped src="./bankImport.css"></style>
