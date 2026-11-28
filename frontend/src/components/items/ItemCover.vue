<script lang="ts">
import { fetchItemCover } from '@/lib/api'
import { createCoverCache } from '@/lib/coverCache'

/** One cache for every card, row and reader cover on the page (lib/coverCache.ts). */
const covers = createCoverCache(fetchItemCover)
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import KindIcon from './KindIcon.vue'
import type { Item } from '@/lib/api'
import { coverRetryMs } from '@/lib/coverCache'
import { coverFit, coverFocus, isIconSized, itemKind, sourceName, usableCover } from '@/lib/wall'

/**
 * An item's cover, filling a 16:9 frame edge to edge. `card` and `thumb` fall back
 * to the kind icon (plus the source name on a card) when there is no usable image;
 * `hero` renders nothing at all, so the reader simply has no cover.
 *
 * The image comes through this server (GET /api/items/{id}/cover), never from the host
 * it was saved from, so a host that blocks hotlinking or rate-limits the wall cannot put
 * failed requests in the browser; it is asked for once the frame is near the viewport.
 */
const props = defineProps<{ item: Item; variant?: 'card' | 'thumb' | 'hero'; href?: string }>()

/** The saved address: decides whether there is a cover to ask for, and how to fit it. */
const src = computed(() => usableCover(props.item.cover_image))
/** Object URL of the fetched image, once the server has given it. */
const imageUrl = ref('')
const failed = ref(false)
/** Tall images keep their top edge in view; known only once the image has loaded. */
const focus = ref<'top' | 'center'>('center')
const root = ref<{ $el?: Element } | Element | null>(null)
let retryTimer: ReturnType<typeof setTimeout> | undefined
let observer: IntersectionObserver | undefined
let near = false
let generation = 0

const showImage = computed(() => !!src.value && !failed.value)

async function load(attempt = 0) {
  const cover = src.value
  if (!cover || !near) return
  const mine = ++generation
  const result = await covers.load(props.item.id, cover)
  if (mine !== generation) return
  if (result.kind === 'image') {
    imageUrl.value = result.url
    return
  }
  failed.value = true
  const delay = coverRetryMs(result, attempt)
  if (delay == null) return
  // The server could not get it yet (the host rate-limited it): ask again after a pause.
  retryTimer = setTimeout(() => {
    failed.value = false
    void load(attempt + 1)
  }, delay + Math.random() * 2_000)
}

function element(): Element | null {
  const value = root.value
  if (!value) return null
  return value instanceof Element ? value : (value.$el ?? null)
}

function watchViewport() {
  observer?.disconnect()
  observer = undefined
  const el = element()
  if (near || !el || typeof IntersectionObserver === 'undefined') {
    near = true
    void load()
    return
  }
  observer = new IntersectionObserver(
    (entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return
      observer?.disconnect()
      observer = undefined
      near = true
      void load()
    },
    { rootMargin: '400px 0px' },
  )
  observer.observe(el)
}

watch(src, () => {
  clearTimeout(retryTimer)
  generation++
  imageUrl.value = ''
  failed.value = false
  focus.value = 'center'
  void load()
})
onMounted(() => {
  // The reader's cover is in view as soon as it opens.
  if (props.variant === 'hero') near = true
  watchViewport()
})
onBeforeUnmount(() => {
  clearTimeout(retryTimer)
  observer?.disconnect()
  generation++
})

function onError() {
  failed.value = true
}

function onLoad(event: Event) {
  const image = event.target as HTMLImageElement
  // A favicon or tracking pixel that slipped through loads fine but is not a cover.
  if (isIconSized(image.naturalWidth, image.naturalHeight)) failed.value = true
  else focus.value = coverFocus(image.naturalWidth, image.naturalHeight)
}
</script>

<template>
  <!-- with an href the whole cover opens that page in a new tab; the reader's button is the keyboard way there -->
  <component
    :is="href ? 'a' : 'div'"
    ref="root"
    v-if="showImage || variant !== 'hero'"
    class="item-cover"
    :class="{
      'item-cover--thumb': variant === 'thumb',
      'item-cover--hero': variant === 'hero',
      'item-cover--image': showImage,
      'item-cover--pad': showImage && coverFit(src) === 'pad',
      'item-cover--link': !!href,
    }"
    :href="href || undefined"
    :target="href ? '_blank' : undefined"
    :rel="href ? 'noopener noreferrer' : undefined"
    :tabindex="href ? -1 : undefined"
    :aria-hidden="href ? 'true' : undefined"
  >
    <img
      v-if="showImage && imageUrl"
      :src="imageUrl"
      :class="{ 'item-cover__top': focus === 'top' }"
      alt=""
      loading="lazy"
      decoding="async"
      referrerpolicy="no-referrer"
      draggable="false"
      @load="onLoad"
      @error="onError"
    />
    <div v-else-if="!showImage" class="item-cover__fallback" aria-hidden="true">
      <KindIcon :kind="itemKind(item)" />
      <span v-if="variant !== 'thumb'">{{ sourceName(item) }}</span>
    </div>
  </component>
</template>
