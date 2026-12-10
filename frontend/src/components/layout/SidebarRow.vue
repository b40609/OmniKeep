<script setup lang="ts">
import { computed } from 'vue'

/**
 * One sidebar row: icon (default slot), label, optional count on the right.
 * In the collapsed rail only the icon shows, and the label moves into the native title tooltip.
 * Extra attributes land on the button, so a menu can use the row as its trigger.
 */
defineOptions({ inheritAttrs: false })
const props = withDefaults(
  defineProps<{
    label: string
    count?: number | null
    /** Leave unset for rows that open something instead of being a selected destination. */
    active?: boolean
    rail?: boolean
    minor?: boolean
    /** A short mark after the name, e.g. 實驗 on a feature that is still being worked on. */
    tag?: string
  }>(),
  { count: null, active: undefined, rail: false, minor: false, tag: '' },
)

const railTip = computed(() => {
  const withTag = props.tag ? `${props.label}（${props.tag}）` : props.label
  return props.count != null ? `${withTag}　${props.count}` : withTag
})
</script>

<template>
  <button
    type="button"
    class="nav-row"
    :class="{ 'nav-row--rail': rail, 'nav-row--minor': minor }"
    :aria-pressed="active"
    :aria-label="rail ? (count != null ? `${label}，${count} 則` : label) : undefined"
    :title="rail ? railTip : undefined"
    v-bind="$attrs"
  >
    <slot />
    <template v-if="!rail">
      <span class="nav-row__label">{{ label }}<span v-if="tag" class="nav-tag">{{ tag }}</span></span>
      <span v-if="count != null" class="nav-row__count">{{ count }}</span>
    </template>
  </button>
</template>
