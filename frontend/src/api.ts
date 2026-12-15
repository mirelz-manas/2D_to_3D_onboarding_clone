// Typed client for the FastAPI backend (backend/app.py). All paths are proxied by Vite.

export interface Category {
  id: string
  label: string
  singular: string
  default_true_size_m: number
  size_hint: string
  asset_count: number
}

export interface Asset {
  id: string
  name: string
  sku: string | null
  category: string
  file_name: string
  kicker: string
  size_bytes: number
  /** Suggested true size in metres, when the catalogue knows it. */
  default_true_size_m: number | null
  renders: string[]
  thumbnail_url: string | null
}

export interface ModelImage {
  id: string
  category: string
  label: string
  detail: string
  url: string
}

export interface Upload {
  id: string
  file_name: string
  size_bytes: number
  content_type: string
  url: string
}

export type Source = 'image' | 'sketch' | 'cad'

export interface BriefInput {
  asset_id: string
  product_id: string
  source: Source
  input_upload_ids: string[]
  input_render_urls: string[]
  category: string
  true_size_m: number
  description: string
}

export interface Brief extends BriefInput {
  id: string
  created_at: number
}

export type JobStatus = 'queued' | 'running' | 'succeeded' | 'failed'

export interface Job<O> {
  id: string
  type: 'image_to_3d' | 'image_to_image'
  brief_id: string
  status: JobStatus
  progress: number
  stage: string
  stages: string[]
  eta_seconds: number
  /** 'meshy' = Meshy Multi-Image to 3D; 'tryon' = jewellery try-on API (2D -> 2D); 'mock' = local fixture */
  provider?: 'meshy' | 'tryon' | 'mock'
  /** The try-on service's own job id */
  provider_job_id?: string | null
  /** Finer status than `stage`, e.g. "Queued at Meshy (3 ahead)" */
  stage_detail?: string
  error?: string | null
  meshy_task_id?: string
  input: Record<string, unknown>
  output: O | null
}

export interface ThreeDOutput {
  glb_url: string
  format: 'glb'
  true_size_m: number
  preview_images: string[]
  file_size_bytes: number
  usdz_url?: string | null
  thumbnail_url?: string | null
  consumed_credits?: number | null
  /** Try-on markers (M__OcclusionMarker / M__AttachPlaneMarker) added after Meshy. */
  markers?: { status: 'added' | 'failed' | 'skipped'; warnings?: string[]; category?: string } | null
}

export interface TwoDOutput {
  image_url: string
  model_image_url: string
  /** Model photo cut to the same frame as image_url (try-on API results). */
  before_url?: string | null
  synthetic_fixture: boolean
}

export interface Me {
  user: string
  /** Paid jobs used today (UTC) and the daily limit, per kind. */
  /** limit null = no daily limit for that kind of job */
  quota: Record<'3d' | '2d', { used: number; limit: number | null }>
}

/** Fired after a paid job starts, so the header's remaining-jobs count refreshes. */
export const QUOTA_EVENT = 'atelier:quota'

/** Fired when the backend answers 401: the session ended, so the app shows the login page. */
export const SIGNED_OUT_EVENT = 'atelier:signed-out'

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  // The backend refuses state-changing requests without this header (cross-site request forgery guard).
  const headers = new Headers(init?.headers)
  headers.set('X-Requested-With', 'atelier')
  const res = await fetch(url, { ...init, headers, credentials: 'same-origin' })
  if (res.status === 401 && !url.startsWith('/api/auth/')) window.dispatchEvent(new Event(SIGNED_OUT_EVENT))
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`
    try {
      const body = await res.json()
      msg = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail ?? body)
    } catch {
      /* not json */
    }
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

const json = (body: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(body),
})

export const api = {
  me: () => req<Me>('/api/auth/me'),
  login: (username: string, password: string, remember: boolean) =>
    req<{ user: string; remember: boolean }>('/api/auth/login', json({ username, password, remember })),
  logout: () => req<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),
  categories: () => req<Category[]>('/api/categories'),
  assets: (category?: string) => req<Asset[]>(`/api/assets${category ? `?category=${encodeURIComponent(category)}` : ''}`),
  asset: (id: string) => req<Asset>(`/api/assets/${encodeURIComponent(id)}`),
  saveRenders: (id: string, images: string[]) => req<Asset>(`/api/assets/${encodeURIComponent(id)}/renders`, json({ images })),
  modelImages: (category: string) => req<ModelImage[]>(`/api/model-images?category=${encodeURIComponent(category)}`),
  health: () => req<{ ok: boolean; generator_3d: 'meshy' | 'mock'; generator_2d: 'tryon' | 'mock' }>('/api/health'),
  /** Two steps: the backend says where to send the file (itself locally, S3 when deployed), then
   *  confirms what arrived. Large files never pass through the API, which is capped at 6 MB on Lambda. */
  upload: async (file: File) => {
    const target = await req<{ id: string; upload: { url: string; fields: Record<string, string> } }>(
      '/api/uploads',
      json({ file_name: file.name, size_bytes: file.size }),
    )
    const fd = new FormData()
    for (const [k, v] of Object.entries(target.upload.fields)) fd.append(k, v)
    fd.append('file', file) // last: S3 ignores fields after the file
    const local = target.upload.url.startsWith('/')
    const res = await fetch(target.upload.url, {
      method: 'POST',
      body: fd,
      ...(local ? { headers: { 'X-Requested-With': 'atelier' }, credentials: 'same-origin' } : { credentials: 'omit' }),
    })
    if (!res.ok) throw new Error(`Upload failed (${res.status})`)
    return req<Upload>(`/api/uploads/${target.id}/complete`, { method: 'POST' })
  },
  createBrief: (b: BriefInput) => req<Brief>('/api/briefs', json(b)),
  brief: (id: string) => req<Brief>(`/api/briefs/${encodeURIComponent(id)}`),
  imageTo3d: (brief_id: string) =>
    req<Job<ThreeDOutput>>('/api/v1/generations/image-to-3d', json({ brief_id })).finally(() =>
      window.dispatchEvent(new Event(QUOTA_EVENT)),
    ),
  imageToImage: (brief_id: string, model_image_id: string) =>
    req<Job<TwoDOutput>>('/api/v1/generations/image-to-image', json({ brief_id, model_image_id })).finally(() =>
      window.dispatchEvent(new Event(QUOTA_EVENT)),
    ),
  job: <O>(id: string) => req<Job<O>>(`/api/v1/generations/${id}`),
}

/** Poll a generation job until it settles. */
export async function pollJob<O>(id: string, onUpdate: (j: Job<O>) => void, signal?: AbortSignal): Promise<Job<O>> {
  for (;;) {
    if (signal?.aborted) throw new DOMException('aborted', 'AbortError')
    const j = await api.job<O>(id)
    onUpdate(j)
    if (j.status === 'succeeded' || j.status === 'failed') return j
    await new Promise((r) => setTimeout(r, 450))
  }
}

export const formatBytes = (n: number) =>
  n > 1e6 ? `${(n / 1e6).toFixed(1)} MB` : n > 1e3 ? `${(n / 1e3).toFixed(0)} KB` : `${n} B`
