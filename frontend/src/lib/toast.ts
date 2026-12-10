import { ref } from 'vue'
import type { ExternalToast } from 'vue-sonner'

type SonnerToast = typeof import('vue-sonner').toast
type ToastMethod = 'success' | 'error' | 'info' | 'warning' | 'loading' | 'message'

/** Flips to true on the first toast call so App.vue mounts the lazy <Toaster> on demand. */
export const toasterNeeded = ref(false)

let sonnerToast: SonnerToast | null = null
let toasterReady = false
let resolveMounted: (() => void) | null = null
const mountedPromise = new Promise<void>((resolve) => {
  resolveMounted = resolve
})
let loadPromise: Promise<SonnerToast> | null = null
let seq = 0

export function markToasterMounted() {
  toasterReady = true
  resolveMounted?.()
  resolveMounted = null
}

function ensureReady(): Promise<SonnerToast> {
  toasterNeeded.value = true
  if (!loadPromise) {
    loadPromise = Promise.all([import('vue-sonner'), mountedPromise]).then(([mod]) => {
      sonnerToast = mod.toast
      return mod.toast
    })
  }
  return loadPromise
}

function dispatch(method: ToastMethod | 'call', message: Parameters<SonnerToast>[0], data?: ExternalToast): string | number {
  const id = data?.id ?? `ok-toast-${++seq}`
  const opts: ExternalToast = { ...data, id }
  if (sonnerToast && toasterReady) {
    return method === 'call' ? sonnerToast(message, opts) : sonnerToast[method](message, opts)
  }
  void ensureReady().then((real) => {
    if (method === 'call') real(message, opts)
    else real[method](message, opts)
  })
  return id
}

export const toast = Object.assign(
  (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('call', message, data),
  {
    success: (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('success', message, data),
    error: (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('error', message, data),
    info: (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('info', message, data),
    warning: (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('warning', message, data),
    loading: (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('loading', message, data),
    message: (message: Parameters<SonnerToast>[0], data?: ExternalToast) => dispatch('message', message, data),
    dismiss: (id?: string | number) => {
      if (sonnerToast) {
        sonnerToast.dismiss(id)
        return
      }
      if (loadPromise) void loadPromise.then((real) => real.dismiss(id))
    },
  },
)
