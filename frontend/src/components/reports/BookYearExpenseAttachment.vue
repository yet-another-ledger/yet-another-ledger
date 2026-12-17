<script setup lang="ts">
import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { NButton } from 'naive-ui'
import { downloadBookCloseAttachment, type BookCloseExpenseAttachment } from '../../api/bookYears'
import BookYearTime from './BookYearTime.vue'

const props = defineProps<{ attachment: BookCloseExpenseAttachment; year: number; version: number }>()
const { t, n } = useI18n()
const downloading = ref(false)
const downloadFailed = ref(false)

async function download() {
  downloading.value = true
  downloadFailed.value = false
  try {
    await downloadBookCloseAttachment(props.year, props.version, props.attachment)
  } catch {
    downloadFailed.value = true
  } finally {
    downloading.value = false
  }
}
</script>

<template>
  <NButton
    size="small"
    :loading="downloading"
    :disabled="downloading"
    :data-close-attachment="attachment.id"
    @click="download"
  >
    {{ t('bookYear.downloadAttachment', { filename: attachment.filename ?? attachment.id }) }}
  </NButton>
  <div>
    {{ t(`bookYear.attachmentSource.${attachment.source}`) }}
    <code v-if="attachment.receipt_inbox_id">{{ attachment.receipt_inbox_id }}</code>
    · {{ t('bookYear.attachmentExpense') }} <code>{{ attachment.expense_id }}</code>
    · {{ t('bookYear.attachmentFileDetails', { mime: attachment.mime_type, bytes: n(attachment.byte_size) }) }}
  </div>
  <div>
    <BookYearTime :value="attachment.added_at" />
    <span v-if="attachment.actor_id"> · {{ t('bookYear.actor') }} <code>{{ attachment.actor_id }}</code></span>
  </div>
  <p v-if="downloadFailed" role="alert">{{ t('bookYear.attachmentDownloadFailed') }}</p>
</template>

<style scoped>
code { overflow-wrap: anywhere; }
</style>
