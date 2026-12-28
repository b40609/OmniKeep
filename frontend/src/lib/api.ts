/**
 * Typed API client — mirrors the FastAPI contract exactly.
 * Backend contract: app/routers/{items,categories,ingest,radar}.py
 */
import type { CoverAnswer } from './coverCache'

export type SourceType = 'youtube' | 'bilibili' | 'github' | 'rss' | 'note' | 'snippet' | string

export interface Citation {
  citation_id: number
  parent_id: number
  parent_title: string
  parent_source_type: SourceType
  mention_context?: string | null
}

export interface SubEntity {
  citation_id: number
  target_item_id?: number | null
  target_name?: string | null
  title_l1?: string | null
  target_canonical_url?: string | null
  category_name?: string | null
  mention_context?: string | null
  tech_tags?: string[] | null
}

export interface RelatedItem {
  id: number | string
  title_l1: string
  summary_l1: string
  category_name: string
  source_type: string
  tech_tags: string[] | null
  similarity: number
  relation_type?: string
}

export interface GraphNode {
  id: string | number
  label: string
  type: 'center' | 'backlink' | 'entity' | 'semantic'
  category: string
  url?: string
  similarity?: number
  is_internal?: boolean
}

export interface GraphEdge {
  source: string | number
  target: string | number
  relation: string
  context?: string
  weight?: number
}

export interface KnowledgeGraph {
  nodes: GraphNode[]
  edges: GraphEdge[]
}

export interface Item {
  id: number
  title_l1: string
  summary_l1: string
  url: string
  source_type: SourceType
  category_name: string
  tech_tags: string[] | null
  is_read: number | boolean
  is_starred: number | boolean
  /** The owner kept it (star, or 想看 in the deck): a radar card shows in the inbox only then. */
  kept_by_owner?: number | boolean
  created_at: string
  published_date?: string | null
  author?: string | null
  origin?: string | null
  /** External image address saved at ingest; may be empty, a favicon, or no longer reachable. */
  cover_image?: string | null
  sub_entities_count?: number
  citations_count?: number
  deep_analysis?: string | null
  content_raw?: string | null
  /** 'pending' while the item has no analysis yet (kept while no AI was connected). */
  analysis_status?: string | null
  user_note?: string | null
  intent?: 'read' | 'agent_eval' | 'project_ref' | string | null
  eval_track?: 'tool' | 'rule' | 'project' | string | null
  agent_status?: string | null
  community_counterpoints?: CommunityCounterpoint[] | null
  /** When the item was archived (封存, ISO); null when it is not. An archived item is kept,
   *  but out of every list except 封存, and found by a search only with 含封存. */
  archived_at?: string | null
  latest_evaluation?: EvaluationRecord | null
  citations?: Citation[]
  sub_entities?: SubEntity[]
  related_items?: RelatedItem[]
  graph?: KnowledgeGraph
}

export interface CommunityCounterpoint {
  point: string
  category: string
  source?: string
}

export interface EvaluationClaim {
  claim: string
  kind?: string
  how_to_verify?: string
}

export interface EvaluationRecord {
  id: string
  item_id: string | number
  eval_track: string
  adapter: 'omnikit' | 'local_lite' | string
  status: 'queued' | 'running_l0' | 'running_l1' | 'ready' | 'failed' | string
  target_repo?: string
  target_url?: string
  security_badge?: string
  security_badge_meta?: { code: string; tone: string; label: string; detail: string }
  l0?: {
    github?: {
      stars?: number
      forks?: number
      license?: string
      archived?: boolean
      pushed_at?: string
    }
    [key: string]: unknown
  }
  l1?: {
    name?: string
    summary?: string
    differences?: string
    slots?: string[]
    scenarios?: string[]
    claims?: EvaluationClaim[]
    recommendation?: string
    slot_comparison?: {
      matched_slots?: string[]
      incumbent_tools?: string[]
      delta_summary?: string
    }
    [key: string]: unknown
  }
  community_counterpoints?: CommunityCounterpoint[]
  decision?: string
  decision_note?: string
  trigger_when?: string
  decided_at?: string
  error_message?: string
  item_title?: string
  item_summary?: string
  item_url?: string
  user_note?: string
  agent_status?: string
  created_at?: string
  updated_at?: string
}

export interface EvaluationCounts {
  needs_decision: number
  evaluating: number
  approved_l2: number
  on_demand: number
  adopted: number
  rejected: number
  failed: number
  total: number
}

export interface EvaluationListResponse {
  evaluations: EvaluationRecord[]
  counts: EvaluationCounts
}

export interface DecisionPayload {
  decision: 'approve_l2' | 'on_demand' | 'reject' | 'defer'
  note?: string
  trigger_when?: string
}

export interface Category {
  id: number
  name: string
  item_count?: number
}

export interface Stats {
  inbox: number
  starred: number
  /** Archived items: kept, but out of every other count and list. */
  archived: number
  radar: number
  total: number
}

export interface RadarSource {
  id: number
  name: string
  source_type: 'youtube' | 'github' | 'rss' | string
  url: string
  tier?: number
  hot_hours?: number[]
  is_active?: number | boolean
}

export interface RadarSettings {
  enabled: boolean
  interval_minutes: number
  max_analyze_per_cycle: number
  notification_mode: 'silent' | 'daily_digest' | 'vip_alert'
  daily_digest_hour: number
  vip_threshold: number
  auto_digest_push?: boolean
  auto_star_push?: boolean
  updated_at?: string
  /** Read-only: whether the server's scheduler task runs at all (background services on). */
  scheduler_running?: boolean
}

export interface RadarTopic {
  topic_tag: string
  weight: number
  is_blocked: number | boolean
}

export interface RadarDigest {
  id: number
  title: string
  created_at: string
  markdown_content: string
}

export interface TriageView {
  read?: 'true' | 'false'
  starred?: 'true'
}


let apiKey = ''
let authVersion = 0
/** The session whose key the server refused; -1 until one is. */
let refusedVersion = -1

/** The server refused the key of the current session `version`: sign it out and ask for a login, once. */
function refuseSession(version: number) {
  refusedVersion = version
  setApiKey('')
  window.dispatchEvent(new Event('omnikeep-auth-required'))
}

export function setApiKey(value: string) {
  if (apiKey !== value) authVersion++
  apiKey = value
}

/** The key this session signed in with, for the owner to copy before switching local sign-in off. */
export function getApiKey(): string {
  return apiKey
}

/** `read` turns a successful response into the result; file downloads pass their own. */
async function request<T>(
  path: string,
  init?: RequestInit,
  read: (res: Response) => Promise<unknown> = (res) => res.json(),
): Promise<T> {
  if (!apiKey) throw new Error('請先登入')
  const version = authVersion
  function ensureCurrentSession() {
    if (version !== authVersion) throw new Error('登入狀態已變更，請重新操作')
  }
  const res = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init?.headers, Authorization: `Bearer ${apiKey}` },
  })
  if (res.status === 401 && version === authVersion) {
    refuseSession(version)
  } else if (res.status !== 401 || version !== refusedVersion) {
    // Requests sent together with a key the server refuses all hear 401. The first signs the
    // session out; the others report the refusal as it is, not as a session that changed.
    ensureCurrentSession()
  }
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    let fieldErrors: Record<string, string> | undefined
    try {
      const body = await res.json()
      detail = body.detail || body.error || detail
      fieldErrors = body.errors
    } catch {
      /* non-json error body */
    }
    throw Object.assign(new Error(detail), { fieldErrors })
  }
  const body = res.status === 204 ? undefined : await read(res)
  ensureCurrentSession()
  return body as T
}

/* ---------------- Items ---------------- */

export interface ItemFilters {
  category?: string
  q?: string
  read?: 'true' | 'false'
  starred?: 'true'
  origin?: 'manual' | 'radar' | 'all' | string
  /** One kind only: project (a github.com address), post, video or article. */
  kind?: 'project' | 'post' | 'video' | 'article'
  /** By the time saved. A search is ranked by relevance whatever this says. */
  sort?: 'newest' | 'oldest'
  /** Page size (the server allows 1 to 100) and how many items to skip. */
  limit?: number
  offset?: number
  /** Archived items: left out unless asked for, too (include, 含封存) or alone (only, the 封存 view). */
  archived?: 'include' | 'only'
}

function itemsQuery(filters: ItemFilters): string {
  const params = new URLSearchParams()
  if (filters.category) params.append('category', filters.category)
  if (filters.q) params.append('q', filters.q)
  if (filters.read) params.append('read', filters.read)
  if (filters.starred) params.append('starred', filters.starred)
  if (filters.origin) params.append('origin', filters.origin)
  if (filters.kind) params.append('kind', filters.kind)
  if (filters.sort && filters.sort !== 'newest') params.append('sort', filters.sort)
  if (filters.limit) params.append('limit', String(filters.limit))
  if (filters.offset) params.append('offset', String(filters.offset))
  if (filters.archived) params.append('archived', filters.archived)
  // Lists only render title/summary/cover/meta; omit multi-MB raw/deep_analysis bodies until ReaderPane opens.
  params.append('include_body', 'false')
  const qs = params.toString()
  return `/api/items${qs ? `?${qs}` : ''}`
}

export function getItems(filters: ItemFilters = {}): Promise<Item[]> {
  return request<Item[]>(itemsQuery(filters))
}

export interface ItemsPage {
  items: Item[]
  /** Items in the whole result, every page counted; null if the server did not say. */
  total: number | null
  /** How many archived items a search matches (asked for or not), from X-Archived-Count; null without a search. */
  archived: number | null
}

function headerCount(res: Response, name: string): number | null {
  const count = Number.parseInt(res.headers.get(name) ?? '', 10)
  return Number.isFinite(count) ? count : null
}

/** One page of the list, with the size of the whole result (the X-Total-Count header). */
export function getItemsPage(filters: ItemFilters = {}): Promise<ItemsPage> {
  return request<ItemsPage>(itemsQuery(filters), undefined, async (res) => ({
    items: (await res.json()) as Item[],
    total: headerCount(res, 'X-Total-Count'),
    archived: headerCount(res, 'X-Archived-Count'),
  }))
}

/** What to archive or bring back: these ids, or every item the list filters hold. */
export type ArchiveTarget = { ids: Array<number | string> } | (Pick<ItemFilters, 'category' | 'q' | 'kind'> & { starred?: boolean; origin?: string })

/** Archive items (archived = true) or bring them back; answers with how many changed, and
 *  the ids it looked at, so that the reverse call undoes it. */
export function setArchived(target: ArchiveTarget, archived: boolean): Promise<{ success: boolean; count: number; ids: string[] }> {
  return request(`/api/items/${archived ? 'archive' : 'unarchive'}`, { method: 'POST', body: JSON.stringify(target) })
}

/** Analyse an item that was kept while no AI was connected; answers with the rewritten item. */
export function analyzeItem(id: number | string): Promise<{ success: boolean; item: Item }> {
  return request(`/api/items/${id}/analyze`, { method: 'POST' })
}

/** One item in full, but for `related_items` and `graph`: each costs the server a vector search, and
 *  the reader asks for them on their own (getItemRelated) so that the article does not wait. */
export function getItem(id: number | string): Promise<Item> {
  return request<Item>(`/api/items/${id}?related=false`)
}

/** What the reader shows under 相關收藏 and 關聯圖. */
export function getItemRelated(id: number | string): Promise<Required<Pick<Item, 'related_items' | 'graph'>>> {
  return request(`/api/items/${id}/related`)
}

export function patchItem(id: number, patch: Partial<Pick<Item, 'is_read' | 'is_starred' | 'category_name'>>): Promise<Item> {
  return request<Item>(`/api/items/${id}`, { method: 'PATCH', body: JSON.stringify(patch) })
}

export function deleteItem(id: number): Promise<void> {
  return request<void>(`/api/items/${id}`, { method: 'DELETE' })
}

export function getStats(): Promise<Stats> {
  return request<Stats>('/api/items/stats')
}

/* ---------------- Telegram owner binding ---------------- */

export interface TelegramStatus {
  configured: boolean
  bound_user_ids: number[]
  /** Epoch seconds while an unused pairing link is still valid. */
  pairing_expires_at: number | null
}

export interface TelegramPairing {
  /** https://t.me/<bot>?start=<one-time code> */
  link: string
  expires_at: number
}

export function getTelegramStatus(): Promise<TelegramStatus> {
  return request<TelegramStatus>('/api/telegram/status')
}

export function createTelegramPairing(): Promise<TelegramPairing> {
  return request<TelegramPairing>('/api/telegram/pairing', { method: 'POST' })
}

/* ---------------- App settings (replaces editing .env) ---------------- */

export type SettingKind = 'text' | 'url' | 'secret' | 'int' | 'float' | 'bool' | 'choice' | 'ids'
/** app = saved in the app; env = from .env / environment; default = built-in. */
export type SettingSource = 'app' | 'env' | 'default'
export type SettingValue = string | number | boolean | string[]

export interface SettingField {
  key: string
  label: string
  kind: SettingKind
  help: string
  source: SettingSource
  env_available: boolean
  choices?: { value: string; label: string }[]
  min?: number
  max?: number
  /** Non-secret fields only: the value in effect. */
  value?: SettingValue
  /** Non-secret fields only: what .env says, when it says something. */
  env_value?: SettingValue
  /** Secret fields only: never the value itself. */
  configured?: boolean
  hint?: string
  undecryptable?: boolean
}

export interface SettingsGroup {
  id: string
  label: string
  fields: SettingField[]
}

/** Web Push key pair: generated by the server on first start, never shown. */
export interface PushKeyStatus {
  ready: boolean
  /** app = generated (or imported) and stored encrypted; env = from .env; none = no pair */
  source: 'app' | 'env' | 'none'
  undecryptable: boolean
  subscriptions: number
}

export interface SettingsSnapshot {
  groups: SettingsGroup[]
  secret_key: { source: 'env' | 'file'; path: string | null; exists: boolean; changed: boolean; undecryptable: string[] }
  env_importable: string[]
  bootstrap: { key: string; value: string | number | boolean }[]
  push: PushKeyStatus
  changed?: string[]
  imported?: string[]
  removed_subscriptions?: number
}

/** set | clear | reset | import | pair | generate | regenerate | rotate */
export interface SettingsAuditEntry {
  id: number
  key: string
  label: string
  group: string
  action: string
  created_at: string
}

export interface ConnectionCheck {
  ok: boolean
  status: number | null
  message: string
  detail: string
}

export type CheckService = 'llm' | 'embeddings' | 'ollama' | 'gemini' | 'brain' | 'telegram' | 'line' | 'github'

export interface ServiceOutcome {
  ok: boolean
  at: string
  status: number | null
  message: string
  /** What happened and what to do, in Chinese (app/error_translate.py). */
  hint?: string
  kind?: string
  /** Retrying cannot help (a disabled key): the fallback chain skips it until fixed. */
  action_required?: boolean
  fix_url?: string | null
  cooldown_seconds?: number
  /** why the chain paused this connection, in the owner's words */
  cooldown_reason?: string
  label?: string
}

export interface ServiceStatus {
  /** Keyed by connection ("c<id>"), plus llm / embeddings / gemini / ollama for the older settings. */
  services: Record<string, ServiceOutcome>
  needs_setup: boolean
  undecryptable: string[]
}

/* ---------------- AI connections (設定 › AI) ---------------- */

export type AiKind = 'openai' | 'gemini' | 'ollama'
export type AiSlotId = 'analysis' | 'brain' | 'radar' | 'embeddings' | 'video'

export interface AiCaps {
  json_mode?: boolean
  embeddings?: boolean
  video?: boolean
  context?: number
  embedding_model?: string
  /** extra request fields merged into every chat call (e.g. a reasoning switch); {} removes them */
  extra_body?: Record<string, unknown>
  /** Gemini / Vertex thinking level; '' uses the model's default */
  thinking_level?: '' | 'low' | 'medium' | 'high'
  /** Vertex AI (Agent Platform) instead of AI Studio */
  vertex?: boolean
}

export interface AiCard {
  id: string
  label: string
  kind: AiKind
  base_url: string
  model: string
  models: string[]
  embedding_model: string
  key_mode: 'required' | 'optional' | 'none'
  key_url: string
  editable_url: boolean
  cost: string
  limits: string
  notes: string
  /** usable with no account at all (Kilo, OVHcloud) */
  no_signup?: boolean
  /** the AiCardGroup it is listed under */
  group?: string
  min_interval: number
  max_concurrency: number
  caps: AiCaps
  verified: string
  /** last day of a limited-time free offer (YYYY-MM-DD), '' when there is none */
  ends?: string
  /** the offer in `ends` is over */
  ended?: boolean
  /** extra request fields a particular model needs, by model name */
  model_extra_body?: Record<string, Record<string, unknown>>
  /** one-click OAuth provider id (e.g. 'openrouter'), '' when manual key entry only */
  oauth?: string
}

export interface AiConnection {
  id: number
  card: string
  kind: AiKind
  label: string
  base_url: string
  model: string
  key_configured: boolean
  key_hint: string
  key_undecryptable: boolean
  caps: AiCaps
  min_interval: number | null
  max_concurrency: number | null
  effective_interval: number
  origin: string
  enabled: boolean
  used_in: AiSlotId[]
  status: (ServiceOutcome & { cooldown_seconds: number }) | null
  updated_at: string
  /** what OmniKeep itself sent through this connection (app/ai_usage.py); {} when unknown */
  usage?: AiUsage
  /** Automatic switch off a retired catalog model (app/ai_connections.py replace_retired_model). */
  model_switch?: { from: string; to: string; date: string; message: string } | null
}

export interface AiUsageTotals {
  requests: number
  failures: number
  tokens: number
  prompt_tokens: number
  completion_tokens: number
}

export interface AiUsage {
  today?: AiUsageTotals
  month?: AiUsageTotals
  total?: AiUsageTotals
  quota?: { unit: 'tokens' | 'requests'; period: 'day' | 'month' | 'once'; limit: number; used: number; percent: number }
}

export interface AiSlotEntry {
  connection_id: number
  model: string
}

export interface AiSlot {
  id: AiSlotId
  label: string
  help: string
  entries: AiSlotEntry[]
}

export interface AiOverview {
  connections: AiConnection[]
  slots: AiSlot[]
  legacy_active: boolean
  needs_setup: boolean
  reindex_hint?: boolean
}

/** Fields of a connection; `key` left out keeps the saved key, '' removes it. */
export interface AiConnectionInput {
  card?: string
  label?: string
  base_url?: string
  model?: string
  key?: string
  caps?: AiCaps
  min_interval?: number | null
  max_concurrency?: number | null
  enabled?: boolean
  cloud_consent?: boolean
}

export interface AiTestResult extends ConnectionCheck {
  models?: string[]
  json_mode?: boolean | null
  latency_ms?: number | null
  hint?: string
  action_required?: boolean
  fix_url?: string | null
}

/** A kind of free the cards are sorted by (app/provider_catalog.py GROUPS). */
export interface AiCardGroup {
  id: string
  title: string
  how: string
}

/** One step of the suggested fallback combo (app/provider_catalog.py RECOMMENDED). */
export interface AiRecommendation {
  card: string
  why: string
}

export interface AiCatalog {
  verified: string
  cards: AiCard[]
  groups?: AiCardGroup[]
  recommended?: AiRecommendation[]
}

export function getAiCatalog(): Promise<AiCatalog> {
  return request<AiCatalog>('/api/ai/catalog')
}

/** 設定 › AI: what works now, how well, and the one step that makes a feature better (app/capabilities.py). */
export interface AiFeature {
  id: string
  name: string
  level: 'good' | 'basic' | 'off'
  now: string
  step?: string
  /** A provider card the page opens a new connection on. */
  card?: string
}

export function getAiFeatures(): Promise<{ features: AiFeature[]; summary: string | null }> {
  return request<{ features: AiFeature[]; summary: string | null }>('/api/ai/features')
}

export function getAiConnections(): Promise<AiOverview> {
  return request<AiOverview>('/api/ai/connections')
}

export function createAiConnection(input: AiConnectionInput & { slot?: AiSlotId }): Promise<AiOverview & { connection: AiConnection }> {
  return request<AiOverview & { connection: AiConnection }>('/api/ai/connections', { method: 'POST', body: JSON.stringify(input) })
}

export function updateAiConnection(id: number, input: AiConnectionInput): Promise<AiOverview & { connection: AiConnection }> {
  return request<AiOverview & { connection: AiConnection }>(`/api/ai/connections/${id}`, { method: 'PATCH', body: JSON.stringify(input) })
}

export function deleteAiConnection(id: number): Promise<AiOverview> {
  return request<AiOverview>(`/api/ai/connections/${id}`, { method: 'DELETE' })
}

/** Test a saved connection; typed fields in `draft` are tested instead of the saved ones. */
export function testAiConnection(
  id: number,
  draft: { base_url?: string; model?: string; key?: string; extra_body?: Record<string, unknown>; purpose?: 'chat' | 'embeddings'; cloud_consent?: boolean } = {},
): Promise<AiTestResult> {
  return request<AiTestResult>(`/api/ai/connections/${id}/test`, { method: 'POST', body: JSON.stringify(draft) })
}

/** Test values typed for a new connection, before anything is saved. */
export function testAiDraft(draft: { card: string; base_url?: string; model?: string; key?: string; extra_body?: Record<string, unknown>; purpose?: 'chat' | 'embeddings'; cloud_consent?: boolean }): Promise<AiTestResult> {
  return request<AiTestResult>('/api/ai/test', { method: 'POST', body: JSON.stringify(draft) })
}

export function saveAiSlots(slots: Partial<Record<AiSlotId, AiSlotEntry[]>>): Promise<AiOverview> {
  return request<AiOverview>('/api/ai/slots', { method: 'PUT', body: JSON.stringify({ slots }) })
}

export function startOpenRouterOAuth(input: {
  callback_url: string
  connection_id?: number
  slot?: AiSlotId | ''
}): Promise<{ auth_url: string; state: string }> {
  return request<{ auth_url: string; state: string }>('/api/ai/oauth/openrouter/start', {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export function exchangeOpenRouterOAuth(input: {
  code: string
  state: string
  label?: string
  model?: string
  slot?: AiSlotId | ''
  min_interval?: number | null
  max_concurrency?: number | null
  caps?: AiCaps
}): Promise<AiOverview & { connection: AiConnection }> {
  return request<AiOverview & { connection: AiConnection }>('/api/ai/oauth/openrouter/exchange', {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

export function getSettings(): Promise<SettingsSnapshot> {
  return request<SettingsSnapshot>('/api/settings')
}

/** `values` sets (a secret set to '' means "no key"); `reset` goes back to .env / default. */
export function saveSettings(values: Record<string, SettingValue>, reset: string[] = []): Promise<SettingsSnapshot> {
  return request<SettingsSnapshot>('/api/settings', { method: 'PUT', body: JSON.stringify({ values, reset }) })
}

/** Tests typed (unsaved) values; blank fields use what is in effect. Saves nothing. */
export function checkConnection(service: CheckService, values: Record<string, SettingValue> = {}): Promise<ConnectionCheck> {
  return request<ConnectionCheck>(`/api/settings/check/${service}`, { method: 'POST', body: JSON.stringify({ values }) })
}

export function importEnvSettings(): Promise<SettingsSnapshot> {
  return request<SettingsSnapshot>('/api/settings/import-env', { method: 'POST' })
}

/** Asked by several components as the page opens: callers that ask while an answer is on its way share it. */
let serviceStatusAsked: { session: number; answer: Promise<ServiceStatus> } | null = null
export function getServiceStatus(): Promise<ServiceStatus> {
  // An answer on its way to a session that has ended is refused when it arrives: not shared with the next one.
  if (serviceStatusAsked?.session !== authVersion) {
    const asked = {
      session: authVersion,
      answer: request<ServiceStatus>('/api/settings/status').finally(() => {
        if (serviceStatusAsked === asked) serviceStatusAsked = null
      }),
    }
    serviceStatusAsked = asked
  }
  return serviceStatusAsked.answer
}

/** Newest first; pass the last id seen as `before` for the next page. */
export function getSettingsAudit(before?: number, limit = 50): Promise<{ entries: SettingsAuditEntry[]; has_more: boolean }> {
  const params = new URLSearchParams({ limit: String(limit) })
  if (before !== undefined) params.set('before', String(before))
  return request<{ entries: SettingsAuditEntry[]; has_more: boolean }>(`/api/settings/audit?${params}`)
}

/** New push key pair; every device has to switch push on again. */
export function regeneratePushKeys(): Promise<SettingsSnapshot> {
  return request<SettingsSnapshot>('/api/settings/push/regenerate', { method: 'POST' })
}

export interface ExportFile {
  blob: Blob
  filename: string
}

export function exportItems(format: 'json' | 'markdown', starredOnly: boolean): Promise<ExportFile> {
  const fallback = format === 'json' ? 'omnikeep_export.json' : 'omnikeep_markdown.zip'
  return request<ExportFile>(`/api/items/export?format=${format}&starred_only=${starredOnly}`, undefined, async (res) => ({
    blob: await res.blob(),
    filename: res.headers.get('content-disposition')?.match(/filename="?([^";]+)"?/)?.[1] || fallback,
  }))
}

export function seedDemoItems(): Promise<{ success: boolean; count: number; message: string }> {
  return request<{ success: boolean; count: number; message: string }>('/api/items/seed-demo', {
    method: 'POST',
  })
}

export function searchSemantic(q: string, limit: number = 20, archived?: 'include' | 'only'): Promise<Item[]> {
  const params = new URLSearchParams()
  params.append('q', q)
  params.append('limit', String(limit))
  if (archived) params.append('archived', archived)
  return request<Item[]>(`/api/items/search/semantic?${params.toString()}`)
}

export interface SnapshotStatus {
  has_snapshot: boolean
  size_bytes: number
  mtime?: number
}

export function getSnapshotStatus(itemId: number | string): Promise<SnapshotStatus> {
  return request<SnapshotStatus>(`/api/items/${itemId}/snapshot/status`)
}

/** The saved page as text. Show it only in the sandboxed frame of lib/snapshot.ts, never as a page of this origin. */
export async function fetchSnapshotHtml(itemId: number | string): Promise<string> {
  if (!apiKey) throw new Error('請先登入')
  const res = await fetch(`/api/items/${itemId}/snapshot`, {
    headers: { Authorization: `Bearer ${apiKey}` },
  })
  if (!res.ok) {
    if (res.status === 404) throw new Error('此項目尚未建立離線快照')
    throw new Error(`獲取快照失敗 (HTTP ${res.status})`)
  }
  return res.text()
}

/**
 * One item's cover through this server (app/cover_proxy.py): the image, or none with how
 * long to wait before asking again. Covers are fetched by lib/coverCache.ts, not by <img>,
 * because the route needs the Authorization header.
 */
export async function fetchItemCover(itemId: number | string): Promise<CoverAnswer> {
  if (!apiKey) return { kind: 'none', retryAfter: null }
  const version = authVersion
  const res = await fetch(`/api/items/${encodeURIComponent(String(itemId))}/cover`, {
    headers: { Authorization: `Bearer ${apiKey}` },
  })
  if (res.status === 401 && version === authVersion) refuseSession(version)
  if (res.status !== 200) {
    const seconds = Number(res.headers.get('Retry-After') ?? '')
    return { kind: 'none', retryAfter: res.status === 204 && Number.isFinite(seconds) && seconds > 0 ? seconds : null }
  }
  return { kind: 'image', blob: await res.blob() }
}

/* ---------------- Agent-drawn architecture diagram (app/deep_diagram.py) ---------------- */

export interface DiagramStatus {
  has_diagram: boolean
  size_bytes: number
  mtime?: number
  /** What to paste into the user's coding agent. */
  prompt: string
}

export function getDiagramStatus(itemId: number | string): Promise<DiagramStatus> {
  return request<DiagramStatus>(`/api/items/${itemId}/diagram/status`)
}

/** The page as text, for a sandboxed frame only (scripts on, no same-origin, no network). */
export async function fetchDiagramHtml(itemId: number | string): Promise<string> {
  return request<string>(`/api/items/${itemId}/diagram`, undefined, (res) => res.text())
}

export function deleteDiagram(itemId: number | string): Promise<{ success: boolean }> {
  return request<{ success: boolean }>(`/api/items/${itemId}/diagram`, { method: 'DELETE' })
}

/* ---------------- Categories ---------------- */

export function getCategories(): Promise<Category[]> {
  return request<Category[]>('/api/categories')
}

export function createCategory(name: string): Promise<Category> {
  return request<Category>('/api/categories', { method: 'POST', body: JSON.stringify({ name }) })
}

export function deleteCategory(name: string): Promise<void> {
  return request<void>(`/api/categories/${encodeURIComponent(name)}`, { method: 'DELETE' })
}

/* ---------------- Ingest ---------------- */

export interface IngestResult {
  success: boolean
  /** "queued": read in the background (several links, or one long video); `message` says so. */
  status?: 'completed' | 'queued'
  item?: Item
  evaluation_id?: string
  detail?: string
  message?: string
}

export interface IngestOptions {
  category?: string | null
  async?: boolean
  /** What the user's browser showed for the page (bookmarklet); the server uses it as a hint. */
  pageTitle?: string
  pageDescription?: string
  /** Save the text as a note even when it holds an address (the server would otherwise save that page). */
  asNote?: boolean
  userNote?: string
  intent?: 'read' | 'agent_eval' | 'project_ref'
}

export function ingest(content: string, opts: IngestOptions = {}): Promise<IngestResult> {
  return request<IngestResult>('/api/ingest', {
    method: 'POST',
    body: JSON.stringify({
      content,
      category: opts.category ?? null,
      async_mode: opts.async ?? false,
      ...(opts.pageTitle ? { page_title: opts.pageTitle } : {}),
      ...(opts.pageDescription ? { page_description: opts.pageDescription } : {}),
      ...(opts.asNote ? { as_note: true } : {}),
      ...(opts.userNote ? { user_note: opts.userNote } : {}),
      ...(opts.intent ? { intent: opts.intent } : {}),
    }),
  })
}

/* ---------------- Agent Tool Evaluations ---------------- */

export function listEvaluations(status?: string, limit = 50): Promise<EvaluationListResponse> {
  const params = new URLSearchParams()
  if (status) params.append('status', status)
  params.append('limit', String(limit))
  return request<EvaluationListResponse>(`/api/evaluations?${params.toString()}`)
}

export function getEvaluation(evalId: string): Promise<EvaluationRecord> {
  return request<EvaluationRecord>(`/api/evaluations/${encodeURIComponent(evalId)}`)
}

export function triggerItemEvaluation(
  itemId: string | number,
  opts: { user_note?: string; eval_track?: string; sync?: boolean } = {},
): Promise<{ success: boolean; evaluation: EvaluationRecord }> {
  return request<{ success: boolean; evaluation: EvaluationRecord }>(
    `/api/items/${encodeURIComponent(String(itemId))}/evaluate`,
    {
      method: 'POST',
      body: JSON.stringify(opts),
    },
  )
}

export function decideEvaluation(
  evalId: string,
  payload: DecisionPayload,
): Promise<{ success: boolean; evaluation: EvaluationRecord; writeback: Record<string, unknown> }> {
  return request(`/api/evaluations/${encodeURIComponent(evalId)}/decide`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

/* ---------------- Radar ---------------- */

export function getRadarSources(): Promise<{ sources: RadarSource[] }> {
  return request<{ sources: RadarSource[] }>('/api/radar/sources')
}

export function addRadarSource(source: { name: string; source_type: string; url: string }): Promise<unknown> {
  return request('/api/radar/sources', { method: 'POST', body: JSON.stringify(source) })
}

export function deleteRadarSource(id: number | string): Promise<unknown> {
  return request(`/api/radar/sources/${id}`, { method: 'DELETE' })
}

export function toggleRadarSourceActive(id: number | string, isActive?: boolean): Promise<{ success: boolean; source: RadarSource }> {
  return request<{ success: boolean; source: RadarSource }>(`/api/radar/sources/${id}/toggle`, {
    method: 'PATCH',
    body: JSON.stringify(isActive !== undefined ? { is_active: isActive } : {}),
  })
}

export function getRadarSettings(): Promise<{ success: boolean; settings: RadarSettings }> {
  return request<{ success: boolean; settings: RadarSettings }>('/api/radar/settings')
}

export function updateRadarSettings(settings: Partial<RadarSettings>): Promise<{ success: boolean; settings: RadarSettings }> {
  return request<{ success: boolean; settings: RadarSettings }>('/api/radar/settings', {
    method: 'PUT',
    body: JSON.stringify(settings),
  })
}

export function getRadarTopics(): Promise<{ topics: RadarTopic[] }> {
  return request<{ topics: RadarTopic[] }>('/api/radar/topics')
}

export function getRadarDigests(): Promise<{ digests: RadarDigest[] }> {
  return request<{ digests: RadarDigest[] }>('/api/radar/digests')
}

export function radarScan(): Promise<{ result?: { new_items_count?: number } }> {
  return request('/api/radar/scan?async_mode=false&force=true', { method: 'POST' })
}

export type SignalAction = 'boost' | 'dampen' | 'mute' | 'reset'

export function radarFeedback(payload: { topic_tag: string; action: SignalAction } | { item_id: number; action: SignalAction }): Promise<{ result: { weight: number } }> {
  return request('/api/radar/feedback', { method: 'POST', body: JSON.stringify(payload) })
}

export interface InterestProfileData {
  success: boolean
  profile: string
  updated_at?: string | null
}

export interface DreamPassProposal {
  id: number
  status: 'pending' | 'applied' | 'dismissed'
  observations: string
  suggested_profile: string
  diff_summary: string
  current_profile: string
  created_at: string
  applied_at?: string | null
}

export function getInterestProfile(): Promise<InterestProfileData> {
  return request<InterestProfileData>('/api/radar/profile')
}

export function updateInterestProfile(profile: string): Promise<InterestProfileData> {
  return request<InterestProfileData>('/api/radar/profile', {
    method: 'PUT',
    body: JSON.stringify({ profile }),
  })
}

export function runDreamPass(days: number = 7): Promise<{ success: boolean; proposal: DreamPassProposal }> {
  return request<{ success: boolean; proposal: DreamPassProposal }>(`/api/radar/profile/dreampass/run?days=${days}`, {
    method: 'POST',
  })
}

export function getLatestDreamPass(status?: string): Promise<{ success: boolean; proposal: DreamPassProposal | null }> {
  const qs = status ? `?status=${encodeURIComponent(status)}` : ''
  return request<{ success: boolean; proposal: DreamPassProposal | null }>(`/api/radar/profile/dreampass/latest${qs}`)
}

export function applyDreamPass(proposalId: number): Promise<{ success: boolean; message: string; profile: string }> {
  return request<{ success: boolean; message: string; profile: string }>(`/api/radar/profile/dreampass/${proposalId}/apply`, {
    method: 'POST',
  })
}

export function dismissDreamPass(proposalId: number): Promise<{ success: boolean; message: string }> {
  return request<{ success: boolean; message: string }>(`/api/radar/profile/dreampass/${proposalId}/dismiss`, {
    method: 'POST',
  })
}

/* ---------------- Hard Rules Engine ---------------- */

export interface HardRule {
  id: number
  name: string
  field: 'url' | 'domain' | 'title' | 'source_type' | 'content' | string
  operator: 'contains' | 'equals' | 'startswith' | 'endswith' | 'regex' | string
  value: string
  action_type: 'add_tag' | 'set_category' | 'star' | 'archive' | 'mute' | string
  action_value: string
  priority: number
  is_active: number
  created_at: string
  updated_at: string
}

export function getRules(activeOnly: boolean = false): Promise<HardRule[]> {
  return request<HardRule[]>(`/api/rules${activeOnly ? '?active_only=true' : ''}`)
}

export function createRule(rule: Partial<HardRule>): Promise<{ success: boolean; rule: HardRule }> {
  return request<{ success: boolean; rule: HardRule }>('/api/rules', {
    method: 'POST',
    body: JSON.stringify(rule),
  })
}

export function updateRule(ruleId: number, patch: Partial<HardRule>): Promise<{ success: boolean; rule: HardRule }> {
  return request<{ success: boolean; rule: HardRule }>(`/api/rules/${ruleId}`, {
    method: 'PATCH',
    body: JSON.stringify(patch),
  })
}

export function deleteRule(ruleId: number): Promise<{ success: boolean; message: string }> {
  return request<{ success: boolean; message: string }>(`/api/rules/${ruleId}`, {
    method: 'DELETE',
  })
}

export function testRule(sampleItem: Record<string, unknown>): Promise<{
  matched_rules: string[]
  changes: Record<string, { before: unknown; after: unknown }>
  result_item: Record<string, unknown>
}> {
  return request('/api/rules/test', {
    method: 'POST',
    body: JSON.stringify(sampleItem),
  })
}

/* ---------------- Session Bridge ---------------- */

export type SessionPlatformId = 'instagram' | 'facebook' | 'google' | 'x'

export interface SessionPlatformStatus {
  id: SessionPlatformId
  connected: boolean
  cookies: number
}

export interface SessionBridgeSnapshot {
  mode: 'cdp' | 'cookiefile' | 'none' | 'unknown'
  playwright_installed?: boolean
  cdp_port?: number
  cdp_reachable?: boolean
  auto_launch?: boolean
  profile_dir?: string
  cookie_file?: string
  cookie_file_exists?: boolean
  total_cookies: number
  platforms: SessionPlatformStatus[]
}

export function getSessionStatus(): Promise<{ bridge: SessionBridgeSnapshot }> {
  return request<{ bridge: SessionBridgeSnapshot }>('/api/session/status')
}

export function openPlatformLogin(platform: SessionPlatformId): Promise<{ success: boolean; url: string }> {
  return request('/api/session/login', { method: 'POST', body: JSON.stringify({ platform }) })
}

export function refreshSession(): Promise<{ bridge: SessionBridgeSnapshot }> {
  return request('/api/session/refresh', { method: 'POST' })
}

/* ---------------- Watch & Proposals (Local Proposal Engine) ---------------- */

export interface WatchToggleMap {
  filenames: boolean
  readme: boolean
  deps: boolean
  code: boolean
  git: boolean
}

export interface OutboundToggleMap {
  summary: boolean
  docs: boolean
  deps: boolean
  code: boolean
  git: boolean
}

export type WatchPreset = 'open' | 'balanced' | 'strict' | 'custom'

export interface WatchTarget {
  id: string
  name: string
  target_type: string
  path: string
  preset: WatchPreset
  read_scope: WatchToggleMap
  outbound_consent: OutboundToggleMap
  is_active: boolean
  last_scan_at?: string | null
  fingerprint_item_id?: string | null
  fingerprint_version?: string | null
  created_at?: string
}

export interface Proposal {
  id: string
  item_id: string
  target_id?: string | null
  proposal_type: string
  impact: number
  confidence: number
  effort: number
  user_impact?: number | null
  user_confidence?: number | null
  user_effort?: number | null
  status: 'pending' | 'approved' | 'dismissed'
  title_l1?: string
  summary_l1?: string
  deep_analysis?: string
  created_at?: string
}

export interface BackupRun {
  id: string
  sink: string
  status: string
  file_path?: string
  size_bytes?: number
  error?: string
  created_at: string
}

export interface BackupStatus {
  sink: string
  backup_dir: string
  keep: number
  backup_hour: number
  runs: BackupRun[]
}

export function getWatchTargets(): Promise<WatchTarget[]> {
  return request('/api/watch/targets')
}

export function createWatchTarget(payload: {
  name: string
  path: string
  target_type?: string
  preset?: WatchPreset
  read_scope?: Partial<WatchToggleMap>
  outbound_consent?: Partial<OutboundToggleMap>
}): Promise<WatchTarget> {
  return request('/api/watch/targets', { method: 'POST', body: JSON.stringify(payload) })
}

export function updateWatchTarget(id: string, payload: Partial<{
  name: string
  path: string
  preset: WatchPreset
  read_scope: Partial<WatchToggleMap>
  outbound_consent: Partial<OutboundToggleMap>
  is_active: boolean
}>): Promise<WatchTarget> {
  return request(`/api/watch/targets/${id}`, { method: 'PATCH', body: JSON.stringify(payload) })
}

export function deleteWatchTarget(id: string): Promise<{ success: boolean }> {
  return request(`/api/watch/targets/${id}`, { method: 'DELETE' })
}

export function scanWatchTarget(id: string): Promise<{ success: boolean }> {
  return request(`/api/watch/targets/${id}/scan`, { method: 'POST' })
}

export function getProposals(status?: string): Promise<Proposal[]> {
  return request(`/api/watch/proposals${status ? `?status=${status}` : ''}`)
}

export function decideProposal(id: string, payload: {
  status: 'approved' | 'dismissed'
  user_impact?: number
  user_confidence?: number
  user_effort?: number
  reason?: string
}): Promise<Proposal> {
  return request(`/api/watch/proposals/${id}/decide`, { method: 'POST', body: JSON.stringify(payload) })
}

export function getBackupStatus(): Promise<BackupStatus> {
  return request('/api/watch/backup/status')
}

export function runBackupNow(): Promise<{ success: boolean }> {
  return request('/api/watch/backup/run', { method: 'POST' })
}

/* ---------------- Behavior events & swipe deck (P1) ---------------- */

export type DeckMode = 'daily' | 'inbox' | 'approvals' | 'radar'

export interface DeckCard extends Item {
  deck_score?: number
  reasons?: string[]
  is_exploration?: boolean
  is_resurfaced?: boolean
  resurfaced_reason?: string
  deck_type?: 'unread' | 'resurface' | 'inbox' | 'proposal'
  proposal_id?: string
  proposal_type?: string
  impact?: number
  confidence?: number
  effort?: number
}

/** Multi-mode swipe deck: daily review (default), manual inbox triage, pending proposal approvals, or radar. */
export function getDailyDeck(limit = 10, mode: DeckMode = 'daily'): Promise<{ mode?: DeckMode; count: number; items: DeckCard[] }> {
  return request(`/api/behavior/deck?mode=${encodeURIComponent(mode)}&limit=${limit}`)
}

export function submitSwipeAction(
  itemId: string,
  action: 'swipe_up' | 'swipe_down' | 'swipe_star' | 'snooze'
): Promise<{ success: boolean; id?: number; duplicate?: boolean }> {
  return request('/api/behavior/event', {
    method: 'POST',
    body: JSON.stringify({ event_type: action, item_id: itemId, source: 'pwa' })
  })
}

export type InboxTriageAction = 'lens_method' | 'lens_tool' | 'lens_ui' | 'lens_must' | 'archive' | 'snooze'

export function submitInboxTriage(
  itemId: string,
  action: InboxTriageAction
): Promise<{ success: boolean; action: string; event_id?: number; intent?: string; prev_state?: Record<string, unknown> }> {
  return request('/api/behavior/inbox-triage', {
    method: 'POST',
    body: JSON.stringify({ item_id: itemId, action, source: 'pwa' })
  })
}

export function undoDeckAction(payload: {
  event_id?: number
  proposal_id?: string
  item_id?: string
  prev_state?: Record<string, unknown>
}): Promise<{ success: boolean; undone: boolean }> {
  return request('/api/behavior/undo', {
    method: 'POST',
    body: JSON.stringify(payload)
  })
}

export interface BehaviorEventPayload {
  event_type: string
  item_id?: string
  proposal_id?: string
  meta?: Record<string, unknown>
}

export function logBehaviorEvent(payload: BehaviorEventPayload): Promise<{ success: boolean }> {
  return request('/api/behavior/event', { method: 'POST', body: JSON.stringify({ ...payload, source: 'pwa' }) })
}

export function getBehaviorStats(days = 7): Promise<{ total_events: number; window_days: number; by_type: Record<string, number> }> {
  return request(`/api/behavior/stats?days=${days}`)
}

/** Same verbs as the Telegram /deck buttons: up/down/star are taste labels, snooze only re-queues. */
export type SwipeAction = 'swipe_up' | 'swipe_down' | 'swipe_star' | 'snooze'

export interface DeckItem extends Item {
  reasons?: string[]
  is_exploration?: boolean
  deck_score?: number
}

export function getSwipeDeck(limit = 50): Promise<{ count: number; items: DeckItem[] }> {
  return request(`/api/behavior/deck?limit=${limit}`)
}

export function recordSwipe(itemId: number | string, action: SwipeAction): Promise<{ success: boolean; event_type: SwipeAction; duplicate?: boolean }> {
  return logBehaviorEvent({ event_type: action, item_id: String(itemId) }) as Promise<{ success: boolean; event_type: SwipeAction; duplicate?: boolean }>
}

/* ---------------- Web Push ---------------- */

export interface PushConfig {
  configured: boolean
  public_key: string
  subscriptions: number
}

/** PushSubscription.toJSON() */
export interface PushSubscriptionPayload {
  endpoint?: string
  keys?: Record<string, string>
}

export interface PushDelivery {
  success: boolean
  sent: number
  removed: number
  failed: number
}

export function getPushConfig(): Promise<PushConfig> {
  return request('/api/push/config')
}

export function subscribePush(subscription: PushSubscriptionPayload): Promise<{ success: boolean }> {
  return request('/api/push/subscribe', {
    method: 'POST',
    body: JSON.stringify({ endpoint: subscription.endpoint, keys: subscription.keys }),
  })
}

export function unsubscribePush(endpoint: string): Promise<{ success: boolean; removed: boolean }> {
  return request('/api/push/unsubscribe', { method: 'POST', body: JSON.stringify({ endpoint }) })
}

export function sendTestPush(): Promise<PushDelivery> {
  return request('/api/push/test', { method: 'POST' })
}

/* ---------------- Bookmark Importer ---------------- */

export interface BookmarkImportResult {
  success: boolean
  total_parsed: number
  imported_count: number
  queued_count: number
  skipped_count: number
  errors: string[]
  sample_ids: string[]
}

export function importBookmarks(
  content: string,
  options?: { filename?: string; enqueue_ai?: boolean; default_category?: string }
): Promise<BookmarkImportResult> {
  return request<BookmarkImportResult>('/api/items/import/bookmarks', {
    method: 'POST',
    body: JSON.stringify({
      content,
      filename: options?.filename || 'bookmarks.html',
      enqueue_ai: options?.enqueue_ai ?? false,
      default_category: options?.default_category || 'Inbox',
    }),
  })
}

/* ---------------- Phone sign-in with a one-time code ---------------- */

export interface PhonePairing {
  code: string
  expires_at: number
  ttl: number
  /** https://<this machine>.<tailnet>.ts.net when the tailscale CLI is on the server. */
  phone_urls: string[]
}

export interface PhonePairingStatus {
  active: boolean
  expires_at: number
  /** When a phone last signed in with a code (0 = not since the code was made). */
  used_at: number
}

export function createPhonePairing(): Promise<PhonePairing> {
  return request<PhonePairing>('/api/session/pairing', { method: 'POST' })
}

export function getPhonePairing(): Promise<PhonePairingStatus> {
  return request<PhonePairingStatus>('/api/session/pairing')
}

export function cancelPhonePairing(): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/api/session/pairing', { method: 'DELETE' })
}

/** Signed out, on the phone: trades the code for the key, or throws with the reason. */
export async function redeemPairingCode(code: string): Promise<string> {
  const res = await fetch('/api/session/pair', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ code }),
  })
  const body = await res.json().catch(() => ({}))
  if (!res.ok || !body.api_key) throw new Error(body.error || body.detail || `HTTP ${res.status}`)
  return body.api_key as string
}

/* ---------------- Localhost Auto-Auth ---------------- */

export interface LocalAuthResult {
  authenticated: boolean
  api_key: string
}

export async function checkLocalAuth(): Promise<LocalAuthResult> {
  try {
    const res = await fetch('/api/session/local-auth')
    if (!res.ok) return { authenticated: false, api_key: '' }
    return await res.json()
  } catch {
    return { authenticated: false, api_key: '' }
  }
}

/* ---------------- Ask Brain Grounded Citations (E3) ---------------- */

export interface BrainSource {
  kind: 'original' | 'summary'
  revision: string
  body: string
}

export function getBrainSource(id: number | string): Promise<BrainSource | null> {
  return request<BrainSource | null>(`/api/brain/source/${encodeURIComponent(id)}`, { cache: 'no-store' })
}

export interface BrainCitation extends Omit<BrainSource, 'body'> {
  quote: string
  start: number
  end: number
  citation_index: number
  id: string | number
  title: string
  url: string
  category_name: string
  summary: string
  rrf_score: number
  similarity: number
}

/** How the citations were found; `semantic` is "unavailable" when only keywords were used. */
export interface BrainRetrieval {
  semantic: 'ok' | 'partial' | 'empty' | 'unavailable'
  reason: string
  query_model: string
  index_model: string
  not_indexed: number
  notice: string
}

export interface AskBrainResponse {
  question: string
  answer: string
  citations: BrainCitation[]
  warnings?: { claim: string; message: string }[]
  model: string
  provider: string
  retrieval?: BrainRetrieval
  /** Non-empty when semantic search took no part in this answer; shown with it. */
  notice?: string
}

export interface BrainStatusResponse {
  configured_model: string
  configured_provider: string
  ollama_ready: boolean
  available_models: string[]
  embedding_model: string
  sqlite_vec_available: boolean
  device_acceleration: string
}

export function askBrain(question: string, history?: { role: string; content: string }[], forceCloud = false): Promise<AskBrainResponse> {
  return request<AskBrainResponse>('/api/brain/ask', {
    method: 'POST',
    body: JSON.stringify({ question, history, force_cloud: forceCloud }),
  })
}

export function getBrainStatus(): Promise<BrainStatusResponse> {
  return request<BrainStatusResponse>('/api/brain/status')
}
