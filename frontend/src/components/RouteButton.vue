<script setup lang="ts">
import { NButton } from 'naive-ui'
import { RouterLink, type RouteLocationRaw } from 'vue-router'

defineOptions({ inheritAttrs: false })
defineProps<{ to: RouteLocationRaw; wrap?: boolean }>()
</script>

<template>
  <RouterLink :to="to" custom v-slot="{ href, navigate }">
    <n-button v-bind="$attrs" class="route-button" :class="{ 'route-button--wrap': wrap }" tag="a" :href="href" @click="navigate">
      <slot />
    </n-button>
  </RouterLink>
</template>

<style scoped>
.route-button {
  max-width: 100%;
}
.route-button :deep(.n-button__content) {
  display: block;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.route-button--wrap {
  height: auto;
  min-height: var(--n-height);
}
.route-button--wrap :deep(.n-button__content) {
  overflow: visible;
  overflow-wrap: anywhere;
  white-space: normal;
}
</style>
