<script setup lang="ts">
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import {
  Sparkles, Star, ThumbsUp, ThumbsDown, Clock, CheckCircle2,
  ExternalLink, Compass, History, BookOpen, Loader2, RotateCcw,
  Inbox, ShieldCheck, Radar, Wrench, Palette, Pin, Layers
} from 'lucide-vue-next'
import { Dialog, DialogContent, DialogTitle, DialogDescription } from '@/components/ui/dialog'
import Button from '@/components/ui/button/Button.vue'
import Badge from '@/components/ui/badge/Badge.vue'
import { useUiStore } from '@/stores/ui'
import { useItemsStore } from '@/stores/items'
import { displayCategory } from '@/lib/format'
import { isWebUrl } from '@/lib/originLink'
import {
  getDailyDeck,
  submitSwipeAction,
  submitInboxTriage,
  decideProposal,
  undoDeckAction,
  type DeckCard,
  type DeckMode,
  type InboxTriageAction,
} from '@/lib/api'

const ui = useUiStore()
const itemsStore = useItemsStore()

const MODE_OPTIONS: Array<{ id: DeckMode; label: string; desc: string }> = [
  { id: 'daily', label: '每日回顧', desc: '還沒讀的收藏，加上值得再看一次的舊收藏。' },
  { id: 'inbox', label: '手動分流', desc: '1-tap 幫近期手動收錄標上關注角度（看方法／評工具／借介面／必深挖）。' },
  { id: 'approvals', label: '提案審批', desc: '快速核准或忽略待決專案監看提案，支援單步撤銷。' },
  { id: 'radar', label: '探索雷達', desc: '只篩選自動雷達找到的新內容，用來訓練後續推薦。' },
]

const activeMode = ref<DeckMode>('daily')
const loading = ref(false)
const deckCards = ref<DeckCard[]>([])
const currentIndex = ref(0)
const actionInProgress = ref(false)
const summaryStats = ref({ kept: 0, starred: 0, skipped: 0, snoozed: 0 })
const completed = ref(false)

interface UndoEntry {
  index: number
  label: string
  statKey: 'kept' | 'starred' | 'skipped' | 'snoozed'
  payload: {
    event_id?: number
    proposal_id?: string
    item_id?: string
    prev_state?: Record<string, unknown>
  }
}

const lastUndo = ref<UndoEntry | null>(null)
let undoTimer: ReturnType<typeof setTimeout> | null = null
let fetchSeq = 0

function clearUndoTimer() {
  if (undoTimer) {
    clearTimeout(undoTimer)
    undoTimer = null
  }
}

function scheduleUndo(entry: UndoEntry) {
  clearUndoTimer()
  lastUndo.value = entry
  undoTimer = setTimeout(() => {
    lastUndo.value = null
  }, 4500)
}

// ── Touch Gesture State (Horizontal-only swipe; vertical stays native scroll) ──
let touchStartX = 0
let touchStartY = 0
const touchDeltaX = ref(0)
const touchDeltaY = ref(0)
const isSwiping = ref(false)
const flyOutDirection = ref<'left' | 'right' | null>(null)

const activeModeMeta = computed(
  () => MODE_OPTIONS.find((m) => m.id === activeMode.value) || MODE_OPTIONS[0]
)

const currentCard = computed(() => {
  if (currentIndex.value >= 0 && currentIndex.value < deckCards.value.length) {
    return deckCards.value[currentIndex.value]
  }
  return null
})

const progressPercent = computed(() => {
  if (!deckCards.value.length) return 0
  return Math.round((currentIndex.value / deckCards.value.length) * 100)
})

const swipeIntent = computed(() => {
  const dx = touchDeltaX.value
  const dy = touchDeltaY.value
  const absX = Math.abs(dx)
  const absY = Math.abs(dy)
  // 只承認明確水平手勢，垂直移動永遠保留給原生捲動，防止捲動卡片誤觸核准
  if (absX < 30 || absX <= absY * 1.5) return null
  return dx > 0 ? 'right' : 'left'
})

const swipeLabels = computed(() => {
  if (activeMode.value === 'inbox') {
    return { right: '必深挖（右滑）', left: '封存（左滑）' }
  }
  if (activeMode.value === 'approvals') {
    return { right: '核准提案（右滑）', left: '忽略提案（左滑）' }
  }
  return { right: '加星（右滑）', left: '略過（左滑）' }
})

const cardTransformStyle = computed(() => {
  if (flyOutDirection.value === 'right') {
    return {
      transform: 'translate3d(120vw, 0, 0) rotate(25deg)',
      transition: 'transform 0.28s cubic-bezier(0.2, 0.9, 0.3, 1), opacity 0.25s',
      opacity: 0,
    }
  }
  if (flyOutDirection.value === 'left') {
    return {
      transform: 'translate3d(-120vw, 0, 0) rotate(-25deg)',
      transition: 'transform 0.28s cubic-bezier(0.2, 0.9, 0.3, 1), opacity 0.25s',
      opacity: 0,
    }
  }
  if (isSwiping.value && Math.abs(touchDeltaX.value) >= 12 && Math.abs(touchDeltaX.value) > Math.abs(touchDeltaY.value) * 1.5) {
    const rot = Math.min(20, Math.max(-20, touchDeltaX.value * 0.08))
    return {
      transform: `translate3d(${touchDeltaX.value}px, 0, 0) rotate(${rot}deg)`,
      transition: 'none',
      userSelect: 'none' as const,
    }
  }
  return {
    transform: 'translate3d(0, 0, 0) rotate(0deg)',
    transition: 'transform 0.35s cubic-bezier(0.175, 0.885, 0.32, 1.275)',
  }
})

function triggerHaptic() {
  if (typeof navigator !== 'undefined' && 'vibrate' in navigator) {
    try {
      navigator.vibrate(15)
    } catch {}
  }
}

function resetTouchState() {
  isSwiping.value = false
  touchDeltaX.value = 0
  touchDeltaY.value = 0
}

function onTouchStart(e: TouchEvent) {
  if (loading.value || actionInProgress.value || completed.value || !currentCard.value) return
  const t = e.touches[0]
  touchStartX = t.clientX
  touchStartY = t.clientY
  touchDeltaX.value = 0
  touchDeltaY.value = 0
  isSwiping.value = true
}

function onTouchMove(e: TouchEvent) {
  if (!isSwiping.value || loading.value || actionInProgress.value) return
  const t = e.touches[0]
  const dx = t.clientX - touchStartX
  const dy = t.clientY - touchStartY
  touchDeltaX.value = dx
  touchDeltaY.value = dy

  // WebKit 行動端底線：僅明確水平滑動（dx >= 12px 且 |dx| > |dy| * 1.5）才攔截預設捲動
  if (Math.abs(dx) >= 12 && Math.abs(dx) > Math.abs(dy) * 1.5 && e.cancelable) {
    e.preventDefault()
  }
}

async function onTouchEnd() {
  if (!isSwiping.value || loading.value || actionInProgress.value) {
    resetTouchState()
    return
  }
  const dx = touchDeltaX.value
  const dy = touchDeltaY.value
  const absX = Math.abs(dx)
  const absY = Math.abs(dy)
  const THRESHOLD = 65
  isSwiping.value = false

  // 只由明確水平手勢觸發滑卡決策；垂直滑動永遠保留給卡片內容捲動，絕不誤核准
  if (absX > THRESHOLD && absX > absY * 1.5) {
    triggerHaptic()
    const dir = dx > 0 ? 'right' : 'left'
    flyOutDirection.value = dir
    await finishDirectionGesture(dir)
  } else {
    touchDeltaX.value = 0
    touchDeltaY.value = 0
  }
}

async function finishDirectionGesture(dir: 'left' | 'right') {
  const startedSeq = fetchSeq
  await new Promise((r) => setTimeout(r, 180))
  flyOutDirection.value = null
  touchDeltaX.value = 0
  touchDeltaY.value = 0
  if (startedSeq !== fetchSeq) return

  if (activeMode.value === 'inbox') {
    await handleInboxTriage(dir === 'right' ? 'lens_must' : 'archive')
    return
  }
  if (activeMode.value === 'approvals') {
    await handleProposalDecision(dir === 'right' ? 'approved' : 'dismissed')
    return
  }
  await handleSwipeAction(dir === 'right' ? 'swipe_star' : 'swipe_down')
}

async function fetchDeck(mode: DeckMode = activeMode.value) {
  if (actionInProgress.value) return
  const seq = ++fetchSeq
  activeMode.value = mode
  loading.value = true
  completed.value = false
  deckCards.value = []
  currentIndex.value = 0
  summaryStats.value = { kept: 0, starred: 0, skipped: 0, snoozed: 0 }
  lastUndo.value = null
  clearUndoTimer()
  resetTouchState()
  try {
    const res = await getDailyDeck(12, mode)
    if (seq !== fetchSeq) return
    deckCards.value = res.items || []
  } catch (err) {
    if (seq !== fetchSeq) return
    console.error('Failed to load review deck', err)
    deckCards.value = []
  } finally {
    if (seq === fetchSeq) {
      loading.value = false
    }
  }
}

function advanceCard() {
  if (currentIndex.value + 1 < deckCards.value.length) {
    currentIndex.value++
  } else {
    completed.value = true
    void itemsStore.refreshAll()
  }
}

watch(
  () => ui.showDailyDeckModal,
  (open) => {
    if (open) {
      void fetchDeck(activeMode.value)
    } else {
      clearUndoTimer()
      lastUndo.value = null
    }
  },
  { immediate: true },
)

async function handleSwipeAction(action: 'swipe_up' | 'swipe_down' | 'swipe_star' | 'snooze') {
  if (!currentCard.value || loading.value || actionInProgress.value) return
  actionInProgress.value = true
  const seq = fetchSeq
  const item = currentCard.value
  const itemId = String(item.id)
  const prevIdx = currentIndex.value

  try {
    const res = await submitSwipeAction(itemId, action)
    if (seq !== fetchSeq) return
    const statMap = {
      swipe_up: { key: 'kept' as const, label: '已保留' },
      swipe_star: { key: 'starred' as const, label: '已加星' },
      swipe_down: { key: 'skipped' as const, label: '已略過' },
      snooze: { key: 'snoozed' as const, label: '已設為稍後' },
    }
    const info = statMap[action]
    summaryStats.value[info.key]++
    if (res.id && !res.duplicate) {
      scheduleUndo({
        index: prevIdx,
        label: info.label,
        statKey: info.key,
        payload: { event_id: res.id },
      })
    }
    advanceCard()
  } catch (err) {
    console.error('Failed to record swipe action', err)
  } finally {
    actionInProgress.value = false
  }
}

async function handleInboxTriage(action: InboxTriageAction) {
  if (!currentCard.value || loading.value || actionInProgress.value) return
  actionInProgress.value = true
  const seq = fetchSeq
  const item = currentCard.value
  const itemId = String(item.id)
  const prevIdx = currentIndex.value

  try {
    const res = await submitInboxTriage(itemId, action)
    if (seq !== fetchSeq) return
    const labels: Record<InboxTriageAction, { key: 'kept' | 'starred' | 'skipped' | 'snoozed'; text: string }> = {
      lens_method: { key: 'kept', text: '已標記：看方法' },
      lens_tool: { key: 'kept', text: '已標記：評工具' },
      lens_ui: { key: 'kept', text: '已標記：借介面' },
      lens_must: { key: 'starred', text: '已標記：必深挖' },
      archive: { key: 'skipped', text: '已封存' },
      snooze: { key: 'snoozed', text: '已設為稍後' },
    }
    const info = labels[action]
    summaryStats.value[info.key]++
    if (res.event_id) {
      scheduleUndo({
        index: prevIdx,
        label: info.text,
        statKey: info.key,
        payload: { event_id: res.event_id },
      })
    } else if (res.prev_state) {
      scheduleUndo({
        index: prevIdx,
        label: info.text,
        statKey: info.key,
        payload: { item_id: itemId, prev_state: res.prev_state },
      })
    }
    advanceCard()
  } catch (err) {
    console.error('Failed to submit inbox triage', err)
  } finally {
    actionInProgress.value = false
  }
}

async function handleProposalDecision(decision: 'approved' | 'dismissed' | 'snooze') {
  if (!currentCard.value || loading.value || actionInProgress.value) return
  const propId = currentCard.value.proposal_id
  const prevIdx = currentIndex.value
  if (decision === 'snooze') {
    summaryStats.value.snoozed++
    advanceCard()
    return
  }
  if (!propId) return
  actionInProgress.value = true
  const seq = fetchSeq
  try {
    await decideProposal(propId, { status: decision })
    if (seq !== fetchSeq) return
    const key = decision === 'approved' ? 'starred' : 'skipped'
    summaryStats.value[key]++
    scheduleUndo({
      index: prevIdx,
      label: decision === 'approved' ? '已核准提案' : '已忽略提案',
      statKey: key,
      payload: { proposal_id: propId },
    })
    advanceCard()
  } catch (err) {
    console.error('Failed to decide proposal', err)
  } finally {
    actionInProgress.value = false
  }
}

async function handleUndo() {
  const entry = lastUndo.value
  if (!entry || loading.value || actionInProgress.value) return
  actionInProgress.value = true
  const seq = fetchSeq
  clearUndoTimer()
  try {
    await undoDeckAction(entry.payload)
    if (seq !== fetchSeq) return
    summaryStats.value[entry.statKey] = Math.max(0, summaryStats.value[entry.statKey] - 1)
    completed.value = false
    currentIndex.value = Math.max(0, Math.min(entry.index, deckCards.value.length - 1))
    lastUndo.value = null
    void itemsStore.refreshAll()
  } catch (err) {
    console.error('Failed to undo deck action', err)
    // 失敗時自動重新倒數隱藏撤銷條，不永久滯留
    if (seq === fetchSeq && lastUndo.value === entry) {
      scheduleUndo(entry)
    }
  } finally {
    actionInProgress.value = false
  }
}

function openReader(card: DeckCard) {
  ui.activeItem = card
  ui.detailTab = 'analysis'
  ui.showDailyDeckModal = false
}

function handleTabKeydown(e: KeyboardEvent) {
  if (loading.value || actionInProgress.value) return
  if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return
  e.preventDefault()
  e.stopPropagation()
  const idx = MODE_OPTIONS.findIndex((m) => m.id === activeMode.value)
  const delta = e.key === 'ArrowRight' ? 1 : -1
  const next = MODE_OPTIONS[(idx + delta + MODE_OPTIONS.length) % MODE_OPTIONS.length]
  void fetchDeck(next.id)
}

function handleKeydown(e: KeyboardEvent) {
  if (!ui.showDailyDeckModal || loading.value || actionInProgress.value) return
  const el = e.target as HTMLElement | null
  const tag = el?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA') return
  // 焦點停在模式切換分頁列時，左右鍵只做模式切換，絕不誤觸提案核准或滑卡
  if (el?.closest('[role="tablist"]') && (e.key === 'ArrowRight' || e.key === 'ArrowLeft')) return

  if ((e.key === 'z' || e.key === 'Z') && lastUndo.value) {
    e.preventDefault()
    void handleUndo()
    return
  }
  if (completed.value || !currentCard.value) return

  if (activeMode.value === 'inbox') {
    if (e.key === '1') { e.preventDefault(); void handleInboxTriage('lens_method') }
    else if (e.key === '2') { e.preventDefault(); void handleInboxTriage('lens_tool') }
    else if (e.key === '3') { e.preventDefault(); void handleInboxTriage('lens_ui') }
    else if (e.key === '4') { e.preventDefault(); void handleInboxTriage('lens_must') }
    else if (e.key === 's' || e.key === 'S') { e.preventDefault(); void handleInboxTriage('snooze') }
    else if (e.key === 'j' || e.key === 'J') { e.preventDefault(); void handleInboxTriage('archive') }
    return
  }
  if (activeMode.value === 'approvals') {
    if (e.key === 'l' || e.key === 'L' || e.key === 'ArrowRight') { e.preventDefault(); void handleProposalDecision('approved') }
    else if (e.key === 'j' || e.key === 'J' || e.key === 'ArrowLeft') { e.preventDefault(); void handleProposalDecision('dismissed') }
    else if (e.key === 's' || e.key === 'S') { e.preventDefault(); void handleProposalDecision('snooze') }
    return
  }

  if (e.key === 's' || e.key === 'S') {
    e.preventDefault()
    void handleSwipeAction('snooze')
  } else if (e.key === 'j' || e.key === 'J' || e.key === 'ArrowDown') {
    e.preventDefault()
    void handleSwipeAction('swipe_down')
  } else if (e.key === 'k' || e.key === 'K' || e.key === 'ArrowUp') {
    e.preventDefault()
    void handleSwipeAction('swipe_up')
  } else if (e.key === 'l' || e.key === 'L' || e.key === 'ArrowRight') {
    e.preventDefault()
    void handleSwipeAction('swipe_star')
  }
}

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onUnmounted(() => {
  clearUndoTimer()
  window.removeEventListener('keydown', handleKeydown)
})
</script>

<template>
  <Dialog :open="ui.showDailyDeckModal" @update:open="(v) => (ui.showDailyDeckModal = v)">
    <DialogContent class="max-w-2xl overflow-hidden p-0 sm:rounded-2xl max-h-[92dvh] flex flex-col">
      <!-- Header with Mode Switcher, Progress & iOS Drag Handle -->
      <div class="border-b border-border bg-card/60 px-4 sm:px-5 py-3.5 backdrop-blur-md shrink-0">
        <div class="mx-auto mb-2 h-1 w-10 rounded-full bg-muted-foreground/30 sm:hidden" />

        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2 min-w-0">
            <div class="flex size-7 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
              <Sparkles class="size-4" />
            </div>
            <div class="min-w-0">
              <DialogTitle class="text-lg font-semibold text-foreground truncate">
                {{ activeModeMeta.label }}
              </DialogTitle>
              <DialogDescription class="text-xs sm:text-sm text-muted-foreground line-clamp-1">
                {{ activeModeMeta.desc }}
              </DialogDescription>
            </div>
          </div>

          <div v-if="deckCards.length && !completed" class="flex shrink-0 items-center gap-2">
            <span class="text-sm font-mono font-semibold text-primary">
              {{ currentIndex + 1 }} / {{ deckCards.length }}
            </span>
          </div>
        </div>

        <!-- Multi-mode switcher (min 44px touch target, no horizontal overflow) -->
        <div
          class="mt-3 grid grid-cols-2 sm:grid-cols-4 gap-1.5"
          role="tablist"
          aria-label="滑卡模式切換"
          @keydown="handleTabKeydown"
        >
          <button
            v-for="m in MODE_OPTIONS"
            :key="m.id"
            type="button"
            role="tab"
            :aria-selected="activeMode === m.id"
            :data-deck-mode="m.id"
            :disabled="loading || actionInProgress"
            class="min-h-[44px] inline-flex items-center justify-center gap-1.5 rounded-xl border px-2.5 text-xs sm:text-sm font-medium transition cursor-pointer disabled:opacity-50"
            :class="
              activeMode === m.id
                ? 'border-primary bg-primary/10 text-primary'
                : 'border-border bg-card text-muted-foreground hover:text-foreground hover:bg-accent/50'
            "
            @click="fetchDeck(m.id)"
          >
            <Sparkles v-if="m.id === 'daily'" class="size-3.5 shrink-0" />
            <Inbox v-else-if="m.id === 'inbox'" class="size-3.5 shrink-0" />
            <ShieldCheck v-else-if="m.id === 'approvals'" class="size-3.5 shrink-0" />
            <Radar v-else class="size-3.5 shrink-0" />
            <span class="truncate">{{ m.label }}</span>
          </button>
        </div>

        <!-- Progress bar -->
        <div v-if="deckCards.length && !completed" class="mt-2.5 h-1.5 w-full overflow-hidden rounded-full bg-muted">
          <div
            class="h-full bg-primary transition-all duration-300 ease-out"
            :style="{ width: `${progressPercent}%` }"
          />
        </div>
      </div>

      <!-- Single-step Undo bar (zero confirmation modal; disappears automatically) -->
      <div
        v-if="lastUndo"
        data-testid="deck-undo-bar"
        class="flex items-center justify-between gap-2 border-b border-border bg-primary/5 px-4 sm:px-5 py-2 text-sm shrink-0"
      >
        <span class="text-foreground font-medium truncate">{{ lastUndo.label }}</span>
        <button
          type="button"
          data-testid="deck-undo-btn"
          class="min-h-[44px] inline-flex items-center gap-1.5 rounded-lg border border-primary/30 bg-card px-3 text-sm font-semibold text-primary hover:bg-primary/10 cursor-pointer shrink-0"
          :disabled="actionInProgress"
          @click="handleUndo"
        >
          <RotateCcw class="size-3.5" />
          撤銷
          <kbd class="hidden sm:inline-block font-mono text-3xs opacity-70">Z</kbd>
        </button>
      </div>

      <!-- Loading State -->
      <div v-if="loading" class="flex flex-col items-center justify-center py-20 text-muted-foreground">
        <Loader2 class="size-8 animate-spin text-primary" />
        <p class="mt-3 text-sm font-medium">正在載入「{{ activeModeMeta.label }}」…</p>
      </div>

      <!-- Empty State -->
      <div v-else-if="!deckCards.length" class="flex flex-col items-center justify-center px-6 py-16 text-center">
        <CheckCircle2 class="size-10 text-green-500" />
        <h3 class="mt-3 text-sm font-semibold text-foreground">「{{ activeModeMeta.label }}」目前都清空了</h3>
        <p class="mt-1 text-sm text-muted-foreground">可以切換上方其他模式，或等有新收錄／提案後再回來看。</p>
        <Button class="mt-4 min-h-[44px]" size="sm" @click="ui.showDailyDeckModal = false">關閉</Button>
      </div>

      <!-- Completed State -->
      <div v-else-if="completed" class="mobile-scroll px-6 py-10 text-center overflow-y-auto">
        <div class="mx-auto flex size-12 items-center justify-center rounded-2xl bg-green-500/10 text-green-500">
          <CheckCircle2 class="size-6" />
        </div>
        <h3 class="mt-4 text-base font-bold text-foreground">「{{ activeModeMeta.label }}」這一輪完成了</h3>
        <p class="mt-1 text-sm text-muted-foreground">你的操作已記錄，也可以按上方「撤銷」拉回最後一張。</p>

        <div class="mt-6 flex flex-wrap justify-center gap-2 text-sm">
          <span class="inline-flex items-center gap-1.5 rounded-lg bg-primary/10 px-3 py-1.5 font-medium text-primary">
            <Star class="size-4" />{{ activeMode === 'approvals' ? '核准' : activeMode === 'inbox' ? '必深挖' : '加星' }}：{{ summaryStats.starred }}
          </span>
          <span class="inline-flex items-center gap-1.5 rounded-lg bg-green-500/10 px-3 py-1.5 font-medium text-green-600 dark:text-green-400">
            <ThumbsUp class="size-4" />{{ activeMode === 'inbox' ? '已標角度' : '保留' }}：{{ summaryStats.kept }}
          </span>
          <span class="inline-flex items-center gap-1.5 rounded-lg bg-muted px-3 py-1.5 font-medium text-muted-foreground">
            <Clock class="size-4" />稍後：{{ summaryStats.snoozed }}
          </span>
          <span class="inline-flex items-center gap-1.5 rounded-lg bg-red-500/10 px-3 py-1.5 font-medium text-red-600 dark:text-red-400">
            <ThumbsDown class="size-4" />{{ activeMode === 'approvals' ? '忽略' : activeMode === 'inbox' ? '封存' : '略過' }}：{{ summaryStats.skipped }}
          </span>
        </div>

        <div class="mt-8">
          <Button size="sm" class="min-h-[44px]" @click="ui.showDailyDeckModal = false">回到收藏</Button>
        </div>
      </div>

      <!-- Active Card View with Horizontal-only Touch Swipe Handlers -->
      <div
        v-else-if="currentCard"
        class="mobile-scroll relative flex flex-1 flex-col overflow-y-auto p-4 sm:p-6 touch-pan-y"
        :style="cardTransformStyle"
        @touchstart.passive="onTouchStart"
        @touchmove="onTouchMove"
        @touchend="onTouchEnd"
        @touchcancel="resetTouchState"
      >
        <!-- Floating Swipe Intent Indicator (horizontal swipe only) -->
        <div
          v-if="swipeIntent"
          class="pointer-events-none absolute inset-x-6 top-8 z-20 flex justify-center transition-all duration-150"
        >
          <div
            v-if="swipeIntent === 'right'"
            class="flex items-center gap-1.5 rounded-2xl border-2 border-amber-500 bg-amber-500/25 px-4 py-2 font-bold text-amber-500 backdrop-blur-md shadow-lg"
          >
            <Star class="size-5 fill-amber-500" />
            <span class="text-sm">{{ swipeLabels.right }}</span>
          </div>
          <div
            v-else-if="swipeIntent === 'left'"
            class="flex items-center gap-1.5 rounded-2xl border-2 border-red-500 bg-red-500/25 px-4 py-2 font-bold text-red-500 backdrop-blur-md shadow-lg"
          >
            <ThumbsDown class="size-5" />
            <span class="text-sm">{{ swipeLabels.left }}</span>
          </div>
        </div>

        <!-- Top tags & Badges -->
        <div class="flex flex-wrap items-center gap-1.5">
          <Badge v-if="activeMode === 'approvals'" variant="secondary" class="bg-amber-500/10 text-amber-600 dark:text-amber-400">
            <ShieldCheck class="mr-1 size-3" />
            提案：{{ currentCard.proposal_type || 'watch' }}
          </Badge>

          <Badge v-else-if="activeMode === 'inbox'" variant="secondary" class="bg-primary/10 text-primary">
            <Inbox class="mr-1 size-3" />
            手動收錄
          </Badge>

          <Badge v-else-if="currentCard.is_resurfaced" variant="secondary" class="bg-amber-500/10 text-amber-600 dark:text-amber-400">
            <History class="mr-1 size-3" />
            {{ currentCard.resurfaced_reason || '再看一次' }}
          </Badge>

          <Badge v-else-if="currentCard.is_exploration" variant="secondary" class="bg-indigo-500/10 text-indigo-600 dark:text-indigo-400">
            <Compass class="mr-1 size-3" />
            探索（平常少看的主題）
          </Badge>

          <Badge v-else variant="secondary" class="bg-primary/10 text-primary">
            <Sparkles class="mr-1 size-3" />
            還沒讀
          </Badge>

          <Badge variant="outline" class="text-xs">
            {{ displayCategory(currentCard.category_name) }}
          </Badge>

          <span class="ml-auto text-2xs text-muted-foreground font-mono">
            {{ (currentCard.created_at || '').substring(0, 10) }}
          </span>
        </div>

        <!-- Proposal Score Row -->
        <div
          v-if="activeMode === 'approvals'"
          class="mt-2.5 flex flex-wrap items-center gap-2 text-xs text-muted-foreground"
        >
          <span class="rounded-md bg-muted px-2 py-0.5 font-mono">影響 {{ currentCard.impact ?? '-' }}</span>
          <span class="rounded-md bg-muted px-2 py-0.5 font-mono">信心 {{ currentCard.confidence ?? '-' }}</span>
          <span class="rounded-md bg-muted px-2 py-0.5 font-mono">工時 {{ currentCard.effort ?? '-' }}</span>
        </div>

        <!-- Title & URL -->
        <h2 class="mt-3 text-base sm:text-lg font-bold leading-snug text-foreground line-clamp-2">
          {{ currentCard.title_l1 }}
        </h2>

        <div class="mt-1 flex items-center gap-1 text-2xs text-muted-foreground min-w-0">
          <span class="truncate">{{ currentCard.author || currentCard.url }}</span>
          <a
            v-if="isWebUrl(currentCard.url)"
            :href="currentCard.url"
            target="_blank"
            rel="noopener noreferrer"
            class="text-subtle-foreground hover:text-foreground inline-flex items-center shrink-0"
            title="開啟原始連結"
            @click.stop
          >
            <ExternalLink class="size-3" />
          </a>
        </div>

        <!-- Summary -->
        <div class="mt-3 rounded-xl border border-hairline bg-muted/40 p-3.5 text-sm leading-relaxed text-foreground/90">
          <p class="line-clamp-4">
            {{ currentCard.summary_l1 || '（沒有摘要）' }}
          </p>
        </div>

        <!-- Existing User Note -->
        <div
          v-if="currentCard.user_note"
          class="mt-2.5 rounded-lg border border-primary/20 bg-primary/5 px-3 py-2 text-xs text-foreground"
        >
          <p class="line-clamp-4">
            <span class="font-semibold text-primary">個人備忘：</span>{{ currentCard.user_note }}
          </p>
        </div>

        <!-- Reasons -->
        <div v-if="currentCard.reasons && currentCard.reasons.length" class="mt-2.5 flex flex-wrap gap-1">
          <span
            v-for="r in currentCard.reasons"
            :key="r"
            class="rounded-md bg-accent px-2 py-0.5 text-3xs font-medium text-muted-foreground"
          >
            {{ r }}
          </span>
        </div>

        <!-- Tech Tags -->
        <div v-if="currentCard.tech_tags && currentCard.tech_tags.length" class="mt-2.5 flex flex-wrap gap-1">
          <span
            v-for="tag in currentCard.tech_tags"
            :key="tag"
            class="rounded bg-muted px-1.5 py-0.5 text-2xs text-subtle-foreground font-mono"
          >
            #{{ tag }}
          </span>
        </div>

        <!-- Open Reader Link -->
        <div class="mt-3 flex justify-end">
          <button
            type="button"
            class="min-h-[44px] inline-flex items-center gap-1 text-sm font-medium text-primary hover:underline cursor-pointer"
            @click="openReader(currentCard)"
          >
            <BookOpen class="size-3.5" />
            開啟完整內容
          </button>
        </div>

        <!-- Action Bar: Inbox Intent Triage Mode -->
        <div v-if="activeMode === 'inbox'" class="mt-auto pt-3 space-y-2 border-t border-border">
          <div class="grid grid-cols-2 sm:grid-cols-4 gap-2">
            <button
              type="button"
              data-inbox-action="lens_method"
              class="min-h-[48px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 transition active:scale-95 hover:bg-primary/10 hover:border-primary/40 cursor-pointer"
              :disabled="actionInProgress"
              @click="handleInboxTriage('lens_method')"
            >
              <Layers class="size-4 text-primary" />
              <span class="text-sm font-semibold text-foreground">看方法</span>
            </button>
            <button
              type="button"
              data-inbox-action="lens_tool"
              class="min-h-[48px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 transition active:scale-95 hover:bg-primary/10 hover:border-primary/40 cursor-pointer"
              :disabled="actionInProgress"
              @click="handleInboxTriage('lens_tool')"
            >
              <Wrench class="size-4 text-primary" />
              <span class="text-sm font-semibold text-foreground">評工具</span>
            </button>
            <button
              type="button"
              data-inbox-action="lens_ui"
              class="min-h-[48px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 transition active:scale-95 hover:bg-primary/10 hover:border-primary/40 cursor-pointer"
              :disabled="actionInProgress"
              @click="handleInboxTriage('lens_ui')"
            >
              <Palette class="size-4 text-primary" />
              <span class="text-sm font-semibold text-foreground">借介面</span>
            </button>
            <button
              type="button"
              data-inbox-action="lens_must"
              class="min-h-[48px] flex flex-col items-center justify-center gap-1 rounded-xl border border-primary/40 bg-primary/5 p-2 transition active:scale-95 hover:bg-primary/15 cursor-pointer"
              :disabled="actionInProgress"
              @click="handleInboxTriage('lens_must')"
            >
              <Pin class="size-4 text-amber-500" />
              <span class="text-sm font-semibold text-primary">必深挖</span>
            </button>
          </div>
          <div class="grid grid-cols-2 gap-2">
            <button
              type="button"
              data-inbox-action="snooze"
              class="min-h-[44px] inline-flex items-center justify-center gap-1.5 rounded-xl border border-border bg-card px-3 text-sm font-medium text-muted-foreground hover:bg-accent cursor-pointer"
              :disabled="actionInProgress"
              @click="handleInboxTriage('snooze')"
            >
              <Clock class="size-4" />稍後
            </button>
            <button
              type="button"
              data-inbox-action="archive"
              class="min-h-[44px] inline-flex items-center justify-center gap-1.5 rounded-xl border border-border bg-card px-3 text-sm font-medium text-muted-foreground hover:bg-red-500/10 hover:text-red-500 cursor-pointer"
              :disabled="actionInProgress"
              @click="handleInboxTriage('archive')"
            >
              <ThumbsDown class="size-4" />封存略過
            </button>
          </div>
        </div>

        <!-- Action Bar: Approvals Mode -->
        <div v-else-if="activeMode === 'approvals'" class="mt-auto pt-4 grid grid-cols-3 gap-2 border-t border-border">
          <button
            type="button"
            data-approval-action="snooze"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 transition active:scale-95 hover:bg-accent cursor-pointer"
            :disabled="actionInProgress"
            @click="handleProposalDecision('snooze')"
          >
            <Clock class="size-4 text-muted-foreground" />
            <span class="text-sm font-semibold text-foreground">稍後</span>
          </button>
          <button
            type="button"
            data-approval-action="dismissed"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 transition active:scale-95 hover:bg-red-500/10 hover:border-red-500/30 cursor-pointer"
            :disabled="actionInProgress"
            @click="handleProposalDecision('dismissed')"
          >
            <ThumbsDown class="size-4 text-red-500" />
            <span class="text-sm font-semibold text-foreground">忽略</span>
          </button>
          <button
            type="button"
            data-approval-action="approved"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-primary/40 bg-primary/10 p-2 transition active:scale-95 hover:bg-primary/20 cursor-pointer"
            :disabled="actionInProgress"
            @click="handleProposalDecision('approved')"
          >
            <CheckCircle2 class="size-4 text-primary" />
            <span class="text-sm font-semibold text-primary">核准提案</span>
          </button>
        </div>

        <!-- Action Bar: Daily / Radar Swipe Mode -->
        <div v-else class="mt-auto pt-4 grid grid-cols-4 gap-2 border-t border-border">
          <button
            type="button"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 sm:p-2.5 transition active:scale-95 hover:bg-accent cursor-pointer group"
            :disabled="actionInProgress"
            @click="handleSwipeAction('snooze')"
          >
            <Clock class="size-4 text-muted-foreground group-hover:text-foreground transition-colors" />
            <span class="text-sm font-semibold text-foreground">稍後</span>
            <kbd class="hidden sm:inline-block font-mono text-3xs text-muted-foreground">S</kbd>
          </button>

          <button
            type="button"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 sm:p-2.5 transition active:scale-95 hover:bg-red-500/10 hover:border-red-500/30 cursor-pointer group"
            :disabled="actionInProgress"
            @click="handleSwipeAction('swipe_down')"
          >
            <ThumbsDown class="size-4 text-muted-foreground group-hover:text-red-500 transition-colors" />
            <span class="text-sm font-semibold text-foreground group-hover:text-red-500">略過</span>
            <kbd class="hidden sm:inline-block font-mono text-3xs text-muted-foreground">J / ↓</kbd>
          </button>

          <button
            type="button"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-border bg-card p-2 sm:p-2.5 transition active:scale-95 hover:bg-green-500/10 hover:border-green-500/30 cursor-pointer group"
            :disabled="actionInProgress"
            @click="handleSwipeAction('swipe_up')"
          >
            <ThumbsUp class="size-4 text-muted-foreground group-hover:text-green-500 transition-colors" />
            <span class="text-sm font-semibold text-foreground group-hover:text-green-500">保留</span>
            <kbd class="hidden sm:inline-block font-mono text-3xs text-muted-foreground">K / ↑</kbd>
          </button>

          <button
            type="button"
            class="min-h-[52px] flex flex-col items-center justify-center gap-1 rounded-xl border border-primary/30 bg-primary/5 p-2 sm:p-2.5 transition active:scale-95 hover:bg-primary/15 cursor-pointer group"
            :disabled="actionInProgress"
            @click="handleSwipeAction('swipe_star')"
          >
            <Star class="size-4 text-amber-500 fill-amber-500 transition-transform group-hover:scale-110" />
            <span class="text-sm font-semibold text-primary">加星</span>
            <kbd class="hidden sm:inline-block font-mono text-3xs text-primary/70">L / →</kbd>
          </button>
        </div>
      </div>
    </DialogContent>
  </Dialog>
</template>
