// TODO 2026-06-20: 'short' uitgecommentarieerd. Short-form items worden
// niet meer ondersteund. Om terug te zetten: 'short' weer toevoegen aan
// deze union + RAIL_META.short + FORMAT_BADGE.short in App.tsx +
// ShortCard-component + 'short' branch in ItemCard.
export type ItemFormat = 'article' | 'podcast' | 'video'; // | 'short';

export interface Topic {
  slug: string;
  name: string;
  item_count: number;
}

export interface HuygensItem {
  id: string;
  title: string;
  description: string | null;
  author: string | null;
  thumbnail_url: string | null;
  media_url: string | null;
  source_id: string;
  source_name: string;
  source_image_url: string | null;
  published_at: string | null;
  format?: ItemFormat | null;
  status?: ItemStatus | null;
  processing_status?: ProcessingStatus | null;
  has_summary?: boolean;
  has_transcript?: boolean;
  scheduled_for?: string | null;
  quality_score?: number | null;
}

export interface Rail {
  format: ItemFormat;
  items: HuygensItem[];
}

export interface HuygensTopic {
  slug: string;
  name: string;
  rails: Rail[];
}

export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(detail);
  }
}

// Convert any FastAPI error `detail` (string, array of validation errors, or
// arbitrary object) into a string that's safe to render as a React child.
// FastAPI 422 returns `detail: [{type, loc, msg, input, ctx}, ...]`; rendering
// that array directly would trip React error #31.
function stringifyDetail(raw: unknown, fallback: string): string {
  if (raw == null) return fallback;
  if (typeof raw === 'string') return raw;
  if (Array.isArray(raw)) {
    return raw
      .map((item) => {
        if (item && typeof item === 'object' && 'msg' in item) {
          const loc = Array.isArray((item as { loc?: unknown[] }).loc)
            ? (item as { loc: unknown[] }).loc.join('.')
            : '';
          return loc ? `${loc}: ${(item as { msg: string }).msg}` : (item as { msg: string }).msg;
        }
        return typeof item === 'string' ? item : JSON.stringify(item);
      })
      .join('; ');
  }
  try { return JSON.stringify(raw); } catch { return fallback; }
}

async function apiFetch(input: RequestInfo, init: RequestInit = {}): Promise<Response> {
  const r = await fetch(input, { credentials: 'include', ...init });
  if (!r.ok) {
    const fallback = `${r.status}`;
    let detail: string = fallback;
    try {
      const j = await r.clone().json();
      detail = stringifyDetail(j.detail, fallback);
    } catch {}
    throw new ApiError(r.status, detail);
  }
  return r;
}

export interface User { id: string; email: string; }

export async function fetchMe(): Promise<User> {
  const r = await apiFetch('/api/auth/me');
  return (await r.json()).user;
}

export async function login(email: string, password: string): Promise<User> {
  const r = await apiFetch('/api/auth/login', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  return (await r.json()).user;
}

export async function logout(): Promise<void> {
  await apiFetch('/api/auth/logout', { method: 'POST' });
}

export async function fetchTopics(): Promise<Topic[]> {
  const r = await apiFetch('/api/topics');
  return r.json();
}

export async function fetchHuygens(slug: string): Promise<HuygensTopic> {
  const r = await apiFetch(`/api/huygens/${slug}`);
  return r.json();
}

export type SearchMode = 'hybrid' | 'keyword' | 'semantic';

export interface SearchHit {
  id: string;
  title: string;
  format: ItemFormat;
  source_name: string;
  published_at: string | null;
  // Tekst met <mark>…</mark> rond de treffers (ts_headline); verder ongeëscaped.
  snippet: string;
  rank: number;
  match: 'keyword' | 'semantic' | 'both';
}

export async function searchItems(q: string, opts: { format?: ItemFormat | null; mode?: SearchMode; limit?: number; signal?: AbortSignal } = {}): Promise<SearchHit[]> {
  const p = new URLSearchParams({ q, limit: String(opts.limit ?? 30) });
  if (opts.format) p.set('format', opts.format);
  if (opts.mode) p.set('mode', opts.mode);
  const r = await apiFetch(`/api/search?${p.toString()}`, { signal: opts.signal });
  return r.json();
}

export type ItemStatus = 'new' | 'pinned' | 'later' | 'archived';
export type ProcessingStatus = 'pending' | 'queued' | 'transcribe_queued' | 'summarize_queued' | 'transcribing' | 'summarizing' | 'ready' | 'failed';

export interface TranscriptSegment {
  start: number;
  end: number;
  text: string;
  speaker?: string | null;
}

export interface ItemDetail {
  id: string;
  format: ItemFormat;
  title: string;
  description: string | null;
  summary: string | null;
  summary_model: string | null;
  transcript: string | null;
  transcript_segments: TranscriptSegment[] | null;
  author: string | null;
  media_url: string | null;
  thumbnail_url: string | null;
  source_id: string;
  source_name: string;
  source_url: string;
  source_image_url: string | null;
  published_at: string | null;
  topics: string[];
  status: ItemStatus;
  processing_status: ProcessingStatus;
  queue_position: number | null;
  scheduled_for: string | null;
  quality_score: number | null;
  quality_score_detail?: QualityScoreDetail | null;
}

/** Uitleg van de decision-scorer (nimble). Geen tekstuele reden — wel deelscores
 *  en de kansverdeling per niveau. `error` = item kon niet gescoord worden. */
export interface ScoreRubric {
  score10: number;
  fraction: number;
  probabilities: Record<string, number>;
  confidence: number | null;
}

export interface ScoreCalibration {
  method: 'percentile' | 'linear';
  score: number;
  percentile: number;   // 0-1: aandeel van de referentie met een lagere of gelijke waarde
  n: number;
  days: number;
}

export interface QualityScoreDetail {
  calibration?: ScoreCalibration;
  raw?: number;
  quality?: ScoreRubric;
  interest?: ScoreRubric | null;
  clickbait?: number | null;
  interest_weight?: number;
  model?: string;
  profile_version?: string | null;
  scored_at?: string;
  error?: string;
}

export async function fetchItem(id: string): Promise<ItemDetail> {
  const r = await apiFetch(`/api/huygens/items/${id}`);
  return r.json();
}

async function postAction(id: string, path: string, body?: unknown): Promise<ItemDetail> {
  const r = await apiFetch(`/api/huygens/items/${id}/${path}`, {
    method: 'POST',
    headers: body ? { 'content-type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  return r.json();
}

export const setItemStatus = async (id: string, status: ItemStatus) => {
  const result = await postAction(id, 'status', { status });
  window.dispatchEvent(new CustomEvent('stroom:item-status', { detail: { id, status: result.status } }));
  return result;
};
export async function fetchReadingQueue(offset = 0): Promise<HuygensItem[]> {
  return (await apiFetch(`/api/reading-queue?limit=100&offset=${offset}`)).json();
}
export async function fetchReadingQueueIds(): Promise<string[]> {
  return (await apiFetch('/api/reading-queue/ids')).json();
}
export async function changeReadingQueue(id: string, queued: boolean): Promise<void> {
  await apiFetch(`/api/reading-queue/${encodeURIComponent(id)}`, { method: queued ? 'PUT' : 'DELETE' });
}

export const summarizeItem  = (id: string) => postAction(id, 'summarize');
export const transcribeItem = (id: string) => postAction(id, 'transcribe');
export const scheduleItem   = (id: string, scheduled_for: string | null) =>
  postAction(id, 'schedule', { scheduled_for });

export type ScoreChangeReason = 'auto' | 'wrong_topic' | 'too_many_ads' | 'low_quality' | 'high_quality' | 'personal_interest' | 'not_interesting' | 'other';

export interface QualityScoreUpdate {
  quality_score: number | null;
  reason?: ScoreChangeReason;
  note?: string;
}

export async function updateItemQualityScore(id: string, update: QualityScoreUpdate): Promise<ItemDetail> {
  const r = await apiFetch(`/api/huygens/items/${id}/quality-score`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(update),
  });
  return r.json();
}

export interface Lesson {
  id: string;
  idx: number;
  title: string;
  body: string;
  rating: number | null;
  rated_at: string | null;
  item_id: string;
  item_title: string;
  source_name: string;
  media_url: string | null;
  expansion: string | null;
  expansion_model: string | null;
  expansion_generated_at: string | null;
  vikunja_task_id?: number | null;
}

export async function fetchLessons(itemId: string): Promise<Lesson[]> {
  const r = await apiFetch(`/api/huygens/items/${itemId}/lessons`);
  return r.json();
}

export async function fetchAllLessons(rating?: 1 | -1 | null): Promise<Lesson[]> {
  const p = new URLSearchParams();
  if (rating === 1 || rating === -1) p.set('rating', String(rating));
  const r = await apiFetch(`/api/lessons${p.toString() ? '?' + p.toString() : ''}`);
  return r.json();
}

export async function rateLesson(lessonId: string, rating: 1 | -1 | null): Promise<Lesson> {
  const r = await apiFetch(`/api/lessons/${lessonId}/rate`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ rating }),
  });
  return r.json();
}

export async function sendLessonToVikunja(lessonId: string): Promise<{ success: boolean; task_id: number; already_sent?: boolean }> {
  const r = await apiFetch(`/api/lessons/${lessonId}/send-to-vikunja`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
  });
  return r.json();
}

export type ItemFilter = 'all' | 'saved' | 'summarized' | 'scheduled' | 'archived' | 'inbox';
export type ItemWindow = 'all' | '24h' | '7d' | '30d';

export async function fetchFilteredItems(opts: {
  filter?: ItemFilter; window?: ItemWindow; topic?: string;
  source_id?: string; include_archived?: boolean;
  limit?: number; offset?: number;
}): Promise<HuygensItem[]> {
  const p = new URLSearchParams();
  if (opts.filter && opts.filter !== 'all') p.set('filter', opts.filter);
  if (opts.window && opts.window !== 'all') p.set('window', opts.window);
  if (opts.topic) p.set('topic', opts.topic);
  if (opts.source_id) p.set('source_id', opts.source_id);
  if (opts.include_archived) p.set('include_archived', 'true');
  p.set('limit', String(opts.limit ?? 100));
  if (opts.offset) p.set('offset', String(opts.offset));
  const r = await apiFetch(`/api/huygens/items?${p.toString()}`);
  return r.json();
}

// Voor jou: best gescoorde items van de laatste `days` dagen over alle topics,
// met een maximum per bron (api/routers/for_you.py).
export async function fetchForYou(days: number): Promise<HuygensItem[]> {
  const r = await apiFetch(`/api/for-you?days=${days}`);
  return r.json();
}

export interface SourceDetail {
  id: string;
  name: string;
  url: string;
  kind: 'rss' | 'podcast' | 'youtube';
  image_url: string | null;
  item_count: number;
}

export async function fetchSourceDetail(id: string): Promise<SourceDetail> {
  const r = await apiFetch(`/api/sources/${id}`);
  return r.json();
}

export interface BackfillResult {
  inserted: number;
  checked: number;
  feed_total: number;
}

export async function backfillSource(id: string, count = 20): Promise<BackfillResult> {
  const r = await apiFetch(`/api/sources/${id}/backfill?count=${count}`, { method: 'POST' });
  return r.json();
}

export interface TopicDigest {
  markdown: string | null;
  item_count: number | null;
  model: string | null;
  window_hours: number;
  generated_at: string | null;
  is_generating: boolean;
  error: string | null;
}

export type DigestWindow = 'daily' | 'weekly';

export async function fetchTopicDigest(slug: string, window: DigestWindow = 'daily'): Promise<TopicDigest | null> {
  try {
    const r = await apiFetch(`/api/huygens/${slug}/digest?window=${window}`);
    return r.json();
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) return null;
    throw e;
  }
}

// DigestModel + ModelAction zijn verhuisd naar admin_model_constants.ts zodat
// het frontend de modellen op één plek beheert. Re-export voor backward-compat
// met bestaande call-sites die ze uit `./api` importeren.
export type { DigestModel, ModelAction } from './admin_model_constants';
import type { DigestModel } from './admin_model_constants';

export async function regenerateTopicDigest(slug: string, model: DigestModel = 'cloud-kimi', window: DigestWindow = 'daily'): Promise<TopicDigest> {
  const r = await apiFetch(`/api/huygens/${slug}/digest?model=${model}&window=${window}`, { method: 'POST' });
  return r.json();
}

// --- Lessons: distill / expand / digest ---

export async function distillMoreLessons(itemId: string, model: DigestModel = 'cloud-kimi'): Promise<Lesson[]> {
  const r = await apiFetch(`/api/huygens/items/${itemId}/lessons/distill?model=${model}`, { method: 'POST' });
  return r.json();
}

export async function expandLesson(lessonId: string, model: DigestModel = 'cloud-kimi', force = false): Promise<Lesson> {
  const p = new URLSearchParams({ model });
  if (force) p.set('force', 'true');
  const r = await apiFetch(`/api/lessons/${lessonId}/expand?${p.toString()}`, { method: 'POST' });
  return r.json();
}

export type LessonsDigestFilter = 'useful' | 'not-useful' | 'all';

export interface LessonsDigest {
  markdown: string | null;
  lesson_count: number | null;
  model: string | null;
  window_hours: number;
  rating: number;
  generated_at: string | null;
  is_generating: boolean;
  error: string | null;
}

export async function fetchLessonsDigest(window: DigestWindow = 'weekly', filter: LessonsDigestFilter = 'useful'): Promise<LessonsDigest | null> {
  try {
    const r = await apiFetch(`/api/lessons/digest?window=${window}&filter=${filter}`);
    return r.json();
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) return null;
    throw e;
  }
}

export async function regenerateLessonsDigest(model: DigestModel = 'cloud-kimi', window: DigestWindow = 'weekly', filter: LessonsDigestFilter = 'useful'): Promise<LessonsDigest> {
  const r = await apiFetch(`/api/lessons/digest?model=${model}&window=${window}&filter=${filter}`, { method: 'POST' });
  return r.json();
}

// --- Admin: sources ---

export type SourceKind = 'rss' | 'podcast' | 'youtube';

export interface AdminSource {
  id: string;
  name: string;
  url: string;
  kind: SourceKind;
  image_url: string | null;
  weight: number;
  max_per_rail: number | null;
  active: boolean;
  poll_interval_min: number;
  topic_slugs: string[];
  item_count: number;
}

export type AdminSourceUpdate = Partial<Omit<AdminSource, 'id' | 'item_count'>>;
export type AdminSourceCreate = Omit<AdminSource, 'id' | 'item_count'>;

export async function fetchAdminSources(): Promise<AdminSource[]> {
  const r = await apiFetch('/api/admin/sources');
  return r.json();
}

export async function updateAdminSource(id: string, patch: AdminSourceUpdate): Promise<AdminSource> {
  const r = await apiFetch(`/api/admin/sources/${id}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(patch),
  });
  return r.json();
}

export async function createAdminSource(body: AdminSourceCreate): Promise<AdminSource> {
  const r = await apiFetch('/api/admin/sources', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  return r.json();
}

export async function deleteAdminSource(id: string): Promise<void> {
  await apiFetch(`/api/admin/sources/${id}`, { method: 'DELETE' });
}

export interface RefreshResult { ok: boolean; inserted: number; checked: number; }

export async function refreshAdminSource(id: string): Promise<RefreshResult> {
  const r = await apiFetch(`/api/admin/sources/${id}/refresh`, { method: 'POST' });
  return r.json();
}

export interface RefreshAllResult {
  ok: boolean;
  sources: number;
  errors: number;
  inserted: number;
  checked: number;
  thumbnails_scheduled?: number;
}

export async function refreshAllAdminSources(): Promise<RefreshAllResult> {
  const r = await apiFetch('/api/admin/sources/refresh-all', { method: 'POST' });
  return r.json();
}

export interface QueueItem {
  id: string;
  title: string;
  source_name: string;
  format: ItemFormat;
  processing_status: ProcessingStatus;
  queued_at: string | null;
  queue_position: number | null;
}

export async function fetchAdminQueue(): Promise<QueueItem[]> {
  const r = await apiFetch('/api/admin/queue');
  return r.json();
}

export interface CronResult {
  ok: boolean;
  [key: string]: unknown;
}

export async function cronTranscribePodcasts(hours = 168): Promise<CronResult> {
  const r = await apiFetch(`/api/admin/cron/transcribe-podcasts?hours=${hours}`, { method: 'POST' });
  return r.json();
}
export async function cronTranscribeVideos(hours = 168): Promise<CronResult> {
  const r = await apiFetch(`/api/admin/cron/transcribe-videos?hours=${hours}`, { method: 'POST' });
  return r.json();
}
export async function cronSummarizeArticles(hours = 168): Promise<CronResult> {
  const r = await apiFetch(`/api/admin/cron/summarize-articles?hours=${hours}`, { method: 'POST' });
  return r.json();
}
export async function cronDigestTopics(window: 'daily' | 'weekly' = 'daily',
                                       model?: DigestModel): Promise<CronResult> {
  const q = `window=${window}` + (model ? `&model=${model}` : '');
  const r = await apiFetch(`/api/admin/cron/digest-topics?${q}`, { method: 'POST' });
  return r.json();
}

export async function removeFromQueue(itemId: string): Promise<void> {
  await apiFetch(`/api/admin/queue/${itemId}`, { method: 'DELETE' });
}

export async function restartQueue(): Promise<CronResult> {
  const r = await apiFetch('/api/admin/queue/restart', { method: 'POST' });
  return r.json();
}

export interface BulkArchiveRequest {
  topic_slugs: string[];
  older_than_days: number;
  weight_max: number;
  formats: string[];
}

export interface BulkArchiveResponse {
  archived: number;
}

export async function bulkArchive(body: BulkArchiveRequest): Promise<BulkArchiveResponse> {
  const r = await apiFetch('/api/admin/items/bulk-archive', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return r.json();
}

export interface DigestStatus {
  window: string;
  in_progress: number;
  done: number;
  failed: number;
}
export async function fetchDigestStatus(window: 'daily' | 'weekly' = 'daily'): Promise<DigestStatus> {
  const r = await apiFetch(`/api/admin/cron/digest-status?window=${window}`);
  return r.json();
}

export interface TopicDigestRun {
  id: string;
  generated_at: string;
  model: string | null;
  item_count: number | null;
  markdown: string;
}
export async function fetchTopicDigestHistory(slug: string, window: 'daily' | 'weekly' = 'daily',
                                              limit = 7): Promise<TopicDigestRun[]> {
  const r = await apiFetch(`/api/huygens/${slug}/digest/history?window=${window}&limit=${limit}`);
  return r.json();
}

// ModelAction is verhuisd naar admin_model_constants.ts (zie hierboven).

export interface ModelDefaults {
  expand: DigestModel;
  distill: DigestModel;
  digest: DigestModel;
  digest_weekly: DigestModel;
  ask: DigestModel;
  score: DigestModel;
  podcast_script: DigestModel;
}

export interface AskAnswer {
  id?: string;
  question: string;
  answer: string;
  model: DigestModel;
  sources_used: string[];
  created_at?: string;
}

export async function askItem(itemId: string, question: string, model: DigestModel = 'qwen'): Promise<AskAnswer> {
  const r = await apiFetch(`/api/huygens/items/${itemId}/ask?model=${model}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ question }),
  });
  return r.json();
}

export async function fetchItemQuestions(itemId: string, limit: number = 20): Promise<AskAnswer[]> {
  const r = await apiFetch(`/api/huygens/items/${itemId}/questions?limit=${limit}`);
  return r.json();
}

export async function deleteQuestion(itemId: string, questionId: string): Promise<void> {
  await apiFetch(`/api/huygens/items/${itemId}/questions/${questionId}`, {
    method: 'DELETE',
  });
}

export interface AppSettings {
  model_defaults: ModelDefaults;
}

export async function fetchSettings(): Promise<AppSettings> {
  const r = await apiFetch('/api/admin/settings');
  return r.json();
}

// Dynamische modellijst — wat LiteLLM nú serveert, met labels + live status.
export interface ModelInfo {
  name: string;       // Stroom-naam (gebruik in model_defaults / digest-keuze)
  litellm: string;    // onderliggende LiteLLM-alias
  label: string;      // UI-label
  category: string;   // 'local' | 'cloud'
  hidden: boolean;    // geserveerd maar niet kiesbaar; alleen voor het label van een oude keuze
  status: 'ok' | 'degraded' | 'unknown';
  reason?: string | null;
}

export async function fetchModels(): Promise<ModelInfo[]> {
  const r = await apiFetch('/api/admin/models');
  return r.json();
}

export interface AdminTopic {
  slug: string;
  name: string;
  sort_order: number;
  item_count: number;
  source_count: number;
  // Lens: zoekvraag die items op inhoud aan het topic koppelt (api/services/topic_lenses.py).
  lens_query: string | null;
  lens_match_count: number | null;
  lens_refreshed_at: string | null;
}

export interface LensPreview {
  count: number;
  limit: number;
  hits: { id: string; title: string; source_name: string; published_at: string | null; match: 'keyword' | 'semantic' | 'both' }[];
}

export async function createTopic(name: string, lensQuery: string): Promise<AdminTopic> {
  const r = await apiFetch('/api/admin/topics', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, lens_query: lensQuery }),
  });
  return r.json();
}

// lensQuery '' = lens weg; undefined = lens ongemoeid.
export async function updateTopic(slug: string, patch: { name?: string; lens_query?: string }): Promise<AdminTopic> {
  const r = await apiFetch(`/api/admin/topics/${encodeURIComponent(slug)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
  });
  return r.json();
}

export async function refreshTopicLens(slug: string): Promise<AdminTopic> {
  const r = await apiFetch(`/api/admin/topics/${encodeURIComponent(slug)}/lens/refresh`, { method: 'POST' });
  return r.json();
}

export async function previewLens(q: string): Promise<LensPreview> {
  const r = await apiFetch(`/api/admin/topics/lens-preview?q=${encodeURIComponent(q)}`);
  return r.json();
}

export async function fetchAdminTopics(): Promise<AdminTopic[]> {
  const r = await apiFetch('/api/admin/topics');
  return r.json();
}

export async function updateTopicOrder(slugs: string[]): Promise<void> {
  await apiFetch('/api/admin/topics/order', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ slugs }),
  });
}

export async function deleteTopic(slug: string, reassignTo: string): Promise<void> {
  await apiFetch(`/api/admin/topics/${encodeURIComponent(slug)}`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ reassign_to: reassignTo }),
  });
}

export interface AdminStats {
  total_items: number;
  total_sources: number;
  status_breakdown: Record<string, number>;
  type_breakdown: Record<string, number>;
  type_breakdown_24h: Record<string, number>;
  queue: {
    summarize_queued: number;
    summarizing: number;
    transcribe_queued: number;
    transcribing: number;
  };
  recent_items: {
    hours_24: number;
    days_7: number;
  };
}

export async function fetchAdminStats(): Promise<AdminStats> {
  const r = await apiFetch('/api/admin/stats');
  return r.json();
}

export async function updateSettings(s: AppSettings): Promise<AppSettings> {
  const r = await apiFetch('/api/admin/settings', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(s),
  });
  return r.json();
}

// --- Item Topics ---

export async function addItemToTopic(itemId: string, topicSlug: string): Promise<ItemDetail> {
  const r = await apiFetch(`/api/huygens/items/${itemId}/topics`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ topic_slug: topicSlug }),
  });
  return r.json();
}

export async function removeItemTopic(itemId: string, topicSlug: string): Promise<ItemDetail> {
  const r = await apiFetch(`/api/huygens/items/${itemId}/topics/${topicSlug}`, {
    method: 'DELETE',
  });
  return r.json();
}

// --- Quality Scorer Admin ---

export interface QualityScorerTopic {
  name: string;
  keywords: string[];
}

export interface QualityScorerPerson {
  name: string;
  keywords: string[];
}

export async function fetchQualityScorerTopics(): Promise<{ topics: Record<string, string[]>; count: number }> {
  const r = await apiFetch('/api/admin/quality-scorer/topics');
  return r.json();
}

export async function fetchQualityScorerPersons(): Promise<{ persons: Record<string, string[]>; count: number }> {
  const r = await apiFetch('/api/admin/quality-scorer/persons');
  return r.json();
}

export async function createQualityScorerTopic(topic: QualityScorerTopic): Promise<{ status: string; topic: string }> {
  const r = await apiFetch('/api/admin/quality-scorer/topics', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(topic),
  });
  return r.json();
}

export async function updateQualityScorerTopic(name: string, keywords: string[]): Promise<{ status: string; topic: string }> {
  const r = await apiFetch(`/api/admin/quality-scorer/topics/${encodeURIComponent(name)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ keywords }),
  });
  return r.json();
}

export async function deleteQualityScorerTopic(name: string): Promise<{ status: string; topic: string }> {
  const r = await apiFetch(`/api/admin/quality-scorer/topics/${encodeURIComponent(name)}`, {
    method: 'DELETE',
  });
  return r.json();
}

export async function createQualityScorerPerson(person: QualityScorerPerson): Promise<{ status: string; person: string }> {
  const r = await apiFetch('/api/admin/quality-scorer/persons', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(person),
  });
  return r.json();
}

export async function updateQualityScorerPerson(name: string, keywords: string[]): Promise<{ status: string; person: string }> {
  const r = await apiFetch(`/api/admin/quality-scorer/persons/${encodeURIComponent(name)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ keywords }),
  });
  return r.json();
}

export async function deleteQualityScorerPerson(name: string): Promise<{ status: string; person: string }> {
  const r = await apiFetch(`/api/admin/quality-scorer/persons/${encodeURIComponent(name)}`, {
    method: 'DELETE',
  });
  return r.json();
}

export async function reloadQualityScorerConfig(): Promise<{ status: string; topics: string[]; persons: string[] }> {
  const r = await apiFetch('/api/admin/quality-scorer/reload', {
    method: 'POST',
  });
  return r.json();
}

export interface ExtractedKeyword {
  term: string;
  score: number;
  type: 'bigram' | 'unigram';
}

export interface ExtractKeywordsResponse {
  keywords: ExtractedKeyword[];
  persons_mentioned: string[];
  topics_matched: string[];
}

export async function extractKeywords(text: string, title?: string): Promise<ExtractKeywordsResponse> {
  const r = await apiFetch('/api/admin/quality-scorer/extract-keywords', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: text.slice(0, 5000), title, max_keywords: 15 }),
  });
  return r.json();
}

// --- Inbox ---

export interface InboxSubmitRequest {
  url: string;
  title: string;
  format: 'article' | 'podcast' | 'video';
  topic_slug: string;
  description?: string | null;
  author?: string | null;
}

export interface InboxSubmitResponse {
  id: string;
  title: string;
  message: string;
}

export async function submitToInbox(body: InboxSubmitRequest): Promise<InboxSubmitResponse> {
  const r = await apiFetch('/api/inbox/submit', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return r.json();
}

export interface InboxFetchRequest {
  url: string;
}

export interface InboxFetchResponse {
  url: string;
  title: string | null;
  description: string | null;
  author: string | null;
  format: 'article' | 'podcast' | 'video';
  thumbnail_url: string | null;
}

export async function fetchInboxMetadata(body: InboxFetchRequest): Promise<InboxFetchResponse> {
  const r = await apiFetch('/api/inbox/fetch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return r.json();
}

export async function fetchInboxTopics(): Promise<{ slug: string; name: string }[]> {
  const r = await apiFetch('/api/inbox/topics');
  return r.json();
}

// --- Decision-scorer (nimble): interesseprofiel + status ---

export interface DecisionProfile {
  text: string;
  source: 'auto' | 'manual';
  n_lessons: number | null;
  version: string;
  updated_at: string;
}

export interface DecisionBatchResult {
  selected?: number;
  scored?: number;
  skipped?: number | string;
  item_errors?: number;
  error?: string | null;
  calibration?: { method?: 'percentile' | 'linear'; n?: number; updated?: number; error?: string };
}

export interface DecisionScoreStatus {
  enabled: boolean;
  mode: string;
  model: string;
  interval_sec: number;
  interest_weight: number;
  max_age_days: number;
  calibration_min?: number;
  calibration_days?: number;
  last_run_at: string | null;
  last_result: DecisionBatchResult | null;
  outage_since: string | null;
  outage_notified: boolean;
}

export async function fetchDecisionProfile(): Promise<{ profile: DecisionProfile | null; enabled: boolean; model: string }> {
  const r = await apiFetch('/api/admin/decision-profile');
  return r.json();
}

export async function saveDecisionProfile(text: string): Promise<{ profile: DecisionProfile }> {
  const r = await apiFetch('/api/admin/decision-profile', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  });
  return r.json();
}

export async function rebuildDecisionProfile(): Promise<{ profile: DecisionProfile }> {
  const r = await apiFetch('/api/admin/decision-profile/rebuild', { method: 'POST' });
  return r.json();
}

export async function fetchDecisionScoreStatus(): Promise<DecisionScoreStatus> {
  const r = await apiFetch('/api/admin/decision-score/status');
  return r.json();
}

// --- Schaduwmeting: een tweede model scoort mee naast nimble ---

export interface ShadowInterval { lo: number; hi: number; diff_lo?: number; diff_hi?: number }

export interface ShadowScorerResult {
  auc: number | null;
  auc_within_kind: number | null;
  ci?: ShadowInterval | null;
  ci_within_kind?: ShadowInterval | null;
}

export interface ShadowSignal {
  positives: number;
  negatives: number;
  by_scorer: Record<string, ShadowScorerResult>;
}

export interface ShadowReport {
  days: number;
  settle_days: number;
  baseline: string;
  items: number;
  complete: number;
  scorers: string[];
  coverage: Record<string, number>;
  min_positives: number;
  enough: boolean;
  signals: Record<string, ShadowSignal>;
  manual: { n: number; by_scorer: Record<string, number | null> };
  agreement: Record<string, number | null>;
  kinds: Record<string, { items: number; positives: number; by_scorer: Record<string, number | null> }>;
}

export interface ShadowStatus {
  enabled: boolean;
  model: string;
  variants: string[];
  interval_sec: number;
  max_age_days: number;
  counts: { variant: string; scored: number; errors: number; first_at: string | null; last_at: string | null; mean_fraction: number | null }[];
  last_run_at: string | null;
  last_result: { error?: string | null } | null;
  outage_since: string | null;
}

export async function fetchShadowStatus(): Promise<ShadowStatus> {
  const r = await apiFetch('/api/admin/score-shadow/status');
  return r.json();
}

export async function fetchShadowReport(days = 28): Promise<ShadowReport> {
  const r = await apiFetch(`/api/admin/score-shadow/report?days=${days}`);
  return r.json();
}

// ---- Tips (aanbevelingen uit transcripten) ----

export type TipCategory = 'book' | 'software' | 'film' | 'series' | 'documentary' | 'game' | 'podcast' | 'music' | 'youtube' | 'newsletter' | 'comic' | 'theatre' | 'other';

export type TipSort = 'score' | 'episodes' | 'recent' | 'title';

export type TipStrength = 'strong' | 'medium' | 'weak';

export interface TipWork {
  title: string;
  creator: string | null;
  category: TipCategory;
  title_key: string;
  score: number;
  episodes: number;
  strong: number;
  who: string[];
  blurb: string | null;
  sources: string[];
  last_mentioned: string | null;
  aka: string[];
}

export interface TipMention {
  item_id: string;
  source: string;
  episode: string;
  published: string | null;
  by: string | null;
  strength: TipStrength;
  why: string | null;
  quote: string | null;
}

export interface TipsResponse {
  total: number;
  categories: Record<string, number>;
  sources: { name: string; n: number }[];
  works: TipWork[];
}

export interface TipMentionsResponse {
  title: string;
  creator: string | null;
  category: TipCategory;
  title_key: string;
  episodes: number;
  mentions: TipMention[];
}

export interface TipsQuery {
  category?: TipCategory | null;
  since?: string | null;
  q?: string | null;
  source?: string | null;
  strongOnly?: boolean;
  minEpisodes?: number;
  sort?: TipSort;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}

export async function fetchTips(query: TipsQuery = {}): Promise<TipsResponse> {
  const params = new URLSearchParams();
  if (query.category) params.set('category', query.category);
  if (query.since) params.set('since', query.since);
  if (query.q) params.set('q', query.q);
  if (query.source) params.set('source', query.source);
  if (query.strongOnly) params.set('strong_only', 'true');
  if (query.minEpisodes && query.minEpisodes > 1) params.set('min_episodes', String(query.minEpisodes));
  if (query.sort) params.set('sort', query.sort);
  if (query.limit) params.set('limit', String(query.limit));
  if (query.offset) params.set('offset', String(query.offset));
  const qs = params.toString();
  const res = await apiFetch(qs ? `/api/tips?${qs}` : '/api/tips', { signal: query.signal });
  return (await res.json()) as TipsResponse;
}

export async function fetchTipMentions(
  titleKey: string,
  category: TipCategory,
  since?: string | null,
): Promise<TipMentionsResponse> {
  const params = new URLSearchParams();
  params.set('title_key', titleKey);
  params.set('category', category);
  if (since) params.set('since', since);
  const res = await apiFetch(`/api/tips/mentions?${params.toString()}`);
  return (await res.json()) as TipMentionsResponse;
}


// Text-to-podcast experiments. Audio stays behind the existing session auth.
export type PodcastModel = 'omnivoice' | 'kittentts' | 'cosyvoice';
export interface PodcastCatalog {
  configured: boolean;
  max_characters: number;
  models: { id: PodcastModel; name: string; available: boolean; reason: string | null }[];
}
export interface PodcastTest {
  id: string;
  text: string;
  text_hash: string;
  model: PodcastModel;
  model_name: string;
  voice: string;
  status: 'queued' | 'rendering' | 'ready' | 'failed';
  message: string | null;
  created_at: string;
  elapsed_seconds: number | null;
  audio_bytes: number | null;
  audio_url: string | null;
}
export async function fetchPodcastModels(): Promise<PodcastCatalog> {
  return (await apiFetch('/api/podcast-tests/models')).json();
}
export async function fetchPodcastTests(): Promise<PodcastTest[]> {
  return (await apiFetch('/api/podcast-tests')).json();
}
export async function generatePodcast(text: string, model: PodcastModel): Promise<PodcastTest> {
  return (await apiFetch('/api/podcast-tests', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text, model }),
  })).json();
}
export async function deletePodcastTest(id: string): Promise<void> {
  await apiFetch(`/api/podcast-tests/${encodeURIComponent(id)}`, { method: 'DELETE' });
}

// ---- Dossiers (brede onderzoeksvragen over het hele archief) ----

export type ResearchStatus =
  | 'queued' | 'planning' | 'recall' | 'screening' | 'extracting' | 'deepening'
  | 'writing' | 'critiquing' | 'revising' | 'done' | 'failed' | 'cancelled';

export interface ResearchProgress {
  stage?: string;
  step?: 'planning' | 'recall' | 'screening' | 'extracting';
  done?: number;
  total?: number;
  sources?: number;
  issues?: number;
  queries?: number;
  candidates?: number;
  screened?: number;
  extracted?: number;
  findings?: number;
}

export interface ResearchListItem {
  id: string;
  title: string | null;
  question: string;
  status: ResearchStatus;
  progress: ResearchProgress;
  parent_id: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
  error: string | null;
  n_sources: number;
  superseded: boolean;
}

export interface ResearchFinding {
  claim: string;
  aspect: string;
  stance: string;
  actors: string[];
  sector: string;
  region: string;
  evidence: '' | 'data' | 'case' | 'expert' | 'prediction' | 'anecdote';
  speaker: string;
  quote: string;
}

export interface ResearchSource {
  ref: string;
  item_id: string;
  title: string;
  source: string;
  format: string;
  date: string | null;
  url: string | null;
  relevance: number;
  findings: ResearchFinding[];
  cited?: boolean;
}

export interface ResearchAspect { id: string; name: string; description: string }

export interface ResearchFollowup { question: string; answer: string; model: string; at: string }

export interface ResearchRun {
  id: string;
  parent_id: string | null;
  question: string;
  title: string | null;
  status: ResearchStatus;
  plan: {
    title: string; question: string; aspects: ResearchAspect[]; queries: string[];
    include?: string; exclude?: string; model?: string;
    deepen?: { gaps: string; queries: string[]; model: string | null };
  } | null;
  progress: ResearchProgress | null;
  stats: { llm_calls?: number; llm_failures?: number; secs?: number; by_model?: Record<string, { calls: number; failures: number; secs: number }> } | null;
  critique: { verdict?: string; text?: string; issues?: { type: string; where: string; problem: string; fix: string }[] } | null;
  report: string | null;
  sources: ResearchSource[] | null;
  models: Record<string, string> | null;
  followups: ResearchFollowup[] | null;
  hindsight: boolean;
  error: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
}

export interface ResearchFunnelRow {
  item_id: string;
  title: string;
  source: string;
  format: string;
  date: string | null;
  recall_score: number;
  queries: string[];
  screen_score: number | null;
  relevance: number | null;
  n_findings: number;
}

const jsonPost = (body?: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'content-type': 'application/json' },
  body: body === undefined ? undefined : JSON.stringify(body),
});

export async function fetchResearchRuns(): Promise<ResearchListItem[]> {
  return (await apiFetch('/api/research')).json();
}

export async function fetchResearchRun(id: string, signal?: AbortSignal): Promise<ResearchRun> {
  return (await apiFetch(`/api/research/${id}`, { signal })).json();
}

export async function fetchResearchFunnel(id: string): Promise<ResearchFunnelRow[]> {
  return (await apiFetch(`/api/research/${id}/funnel`)).json();
}

export async function createResearchRun(question: string): Promise<{ id: string }> {
  return (await apiFetch('/api/research', jsonPost({ question }))).json();
}

export async function refreshResearchRun(id: string): Promise<{ id: string }> {
  return (await apiFetch(`/api/research/${id}/refresh`, jsonPost())).json();
}

export async function resumeResearchRun(id: string): Promise<void> {
  await apiFetch(`/api/research/${id}/resume`, jsonPost());
}

export async function cancelResearchRun(id: string): Promise<void> {
  await apiFetch(`/api/research/${id}/cancel`, jsonPost());
}

export async function deleteResearchRun(id: string): Promise<void> {
  await apiFetch(`/api/research/${id}`, { method: 'DELETE' });
}

export async function setResearchHindsight(id: string, include: boolean): Promise<void> {
  await apiFetch(`/api/research/${id}/hindsight`, { ...jsonPost({ include }), method: 'PUT' });
}

export async function askResearchRun(id: string, question: string): Promise<ResearchFollowup> {
  return (await apiFetch(`/api/research/${id}/ask`, jsonPost({ question }))).json();
}

export async function exportResearchToObsidian(id: string): Promise<{ path: string }> {
  return (await apiFetch(`/api/research/${id}/obsidian`, jsonPost())).json();
}

export interface ResearchMoment { t: number; exact: boolean }

export interface ResearchSourceMedia {
  item_id: string;
  ref: string;
  title: string | null;
  source: string | null;
  format: string;
  media_url: string | null;
  thumbnail_url: string | null;
  duration: number | null;
  has_times: boolean;
  moments: (ResearchMoment | null)[];
  pending: boolean;
}

export async function fetchResearchSourceMedia(id: string, ref: string): Promise<ResearchSourceMedia> {
  return (await apiFetch(`/api/research/${id}/sources/${ref}/media`)).json();
}

export async function locateResearchMoments(id: string, ref: string): Promise<{ moments: (ResearchMoment | null)[] }> {
  return (await apiFetch(`/api/research/${id}/sources/${ref}/moments`, jsonPost())).json();
}

export async function fetchResearchMarkdown(id: string): Promise<string> {
  return (await apiFetch(`/api/research/${id}/markdown`)).text();
}
