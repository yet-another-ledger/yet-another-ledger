<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'

const props = withDefaults(defineProps<{ value: string; timezone?: 'Europe/Amsterdam' }>(), {
  timezone: 'Europe/Amsterdam',
})
const { locale } = useI18n()
const display = computed(() => new Intl.DateTimeFormat(locale.value, {
  timeZone: props.timezone,
  year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
}).format(new Date(props.value)))
</script>

<template>
  <time :datetime="value">{{ display }}</time> <span>{{ timezone }}</span>
</template>
