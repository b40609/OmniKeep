<script setup lang="ts">
import { ref } from 'vue'
import { VList } from 'virtua/vue'
import { Loader2 } from 'lucide-vue-next'
import type { Item } from '@/lib/api'
import ItemRow from './ItemRow.vue'
import SwipeableRow from './SwipeableRow.vue'
import { useItemsStore } from '@/stores/items'

export type ListRow =
  | { type: 'heading'; key: string; label: string; count: number | null }
  | { type: 'item'; key: string; item: Item }
  | { type: 'end'; key: string }

defineProps<{
  rows: ListRow[]
  activeId: number
  totalCount: number
}>()

const emit = defineEmits<{ scroll: [] }>()

const items = useItemsStore()
const vlist = ref<InstanceType<typeof VList> | null>(null)

function getScrollMetrics() {
  const list = vlist.value
  if (!list) return null
  return {
    scrollSize: list.scrollSize,
    scrollOffset: list.scrollOffset,
    viewportSize: list.viewportSize,
  }
}

function scrollBy(offset: number) {
  vlist.value?.scrollBy(offset)
}

function scrollToIndex(index: number, opts?: { align?: 'start' | 'center' | 'end' | 'nearest' }) {
  vlist.value?.scrollToIndex(index, opts)
}

defineExpose({ getScrollMetrics, scrollBy, scrollToIndex })
</script>

<template>
  <!-- List mode: virtualized rows (ssrCount renders the first page even
       before/without ResizeObserver measurement, e.g. embedded webviews).
       item-size is the shortest a row gets (beside the open reader): guessing low
       renders a few rows too many at first, guessing high leaves a gap until the
       first scroll. ssr-count rows are mounted before anything is measured: 24 of
       the shortest rows cover the tallest window. buffer-size is in pixels. -->
  <VList
    ref="vlist"
    :data="rows"
    :item-size="110"
    :ssr-count="24"
    class="mobile-scroll min-h-0 flex-1 max-md:pb-20"
    :buffer-size="600"
    @scroll="emit('scroll')"
  >
    <!-- One centred column, wide enough for a large thumbnail and about 45 characters of summary -->
    <template #default="{ item: row }">
      <div :key="row.key" class="wall-column px-2 sm:px-4">
        <h2 v-if="row.type === 'heading'" class="wall-section-title wall-section-title--row">
          {{ row.label }}<span v-if="row.count != null">{{ row.count }} 則</span>
        </h2>
        <SwipeableRow v-else-if="row.type === 'item'" :item="row.item">
          <ItemRow :item="row.item" :active="row.item.id === activeId" />
        </SwipeableRow>
        <div v-else class="wall-end max-md:pb-[calc(5rem+env(safe-area-inset-bottom))]" role="status">
          <template v-if="items.loadingMore"><Loader2 class="animate-spin" aria-hidden="true" />正在載入更多</template>
          <template v-else-if="items.moreError">{{ items.moreError }}<button type="button" class="wall-end__retry" @click="items.loadMore()">重試</button></template>
          <template v-else-if="!items.hasMore">已顯示全部 {{ totalCount }} 則</template>
        </div>
      </div>
    </template>
  </VList>
</template>
