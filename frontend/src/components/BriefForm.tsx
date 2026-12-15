import { useMemo, useRef, useState } from 'react'
import { api, formatBytes, type Asset, type Brief, type Category, type Source, type Upload } from '../api'

export interface BriefDraft {
  product_id: string
  source: Source
  uploads: Upload[]
  renderUrls: string[]
  category: string
  true_size_m: string
  description: string
}

export const emptyDraft = (asset: Asset, cat?: Category): BriefDraft => ({
  product_id: asset.sku ?? '',
  source: 'image',
  uploads: [],
  renderUrls: asset.renders.slice(0, 2),
  category: asset.category,
  true_size_m: String(asset.default_true_size_m ?? cat?.default_true_size_m ?? 0.02),
  description: '',
})

const SOURCES: { id: Source; label: string; hint: string; accept: string; icon: string }[] = [
  { id: 'image', label: 'Photo', hint: 'Product photography, any angle', accept: 'image/*', icon: '◐' },
  { id: 'sketch', label: 'Sketch', hint: 'Hand-drawn or digital line art', accept: 'image/*', icon: '✎' },
  { id: 'cad', label: 'CAD file', hint: 'GLB, OBJ, STL, STEP, 3DM + a render', accept: '.glb,.gltf,.obj,.stl,.step,.stp,.3dm,.fbx,image/*', icon: '⬡' },
]

const PRESETS: Record<string, { label: string; m: number }[]> = {
  rings: [
    { label: 'US 5', m: 0.0157 },
    { label: 'US 6', m: 0.0165 },
    { label: 'US 7', m: 0.0173 },
    { label: 'US 8', m: 0.0181 },
    { label: 'US 9', m: 0.0189 },
  ],
  earrings: [
    { label: '8 mm', m: 0.008 },
    { label: '15 mm', m: 0.015 },
    { label: '25 mm', m: 0.025 },
    { label: '40 mm', m: 0.04 },
  ],
}

interface Props {
  asset: Asset
  categories: Category[]
  draft: BriefDraft
  onChange: (d: BriefDraft) => void
  onSubmitted: (b: Brief) => void
}

export default function BriefForm({ asset, categories, draft, onChange, onSubmitted }: Props) {
  const [touched, setTouched] = useState(false)
  const [busy, setBusy] = useState(false)
  const [uploading, setUploading] = useState<string[]>([])
  const [dragOver, setDragOver] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const fileRef = useRef<HTMLInputElement>(null)
  const set = <K extends keyof BriefDraft>(k: K, v: BriefDraft[K]) => onChange({ ...draft, [k]: v })

  const cat = categories.find((c) => c.id === draft.category)
  const size = parseFloat(draft.true_size_m)
  const errors = useMemo(() => {
    const e: Partial<Record<string, string>> = {}
    if (!draft.product_id.trim()) e.product_id = 'Required'
    else if (!/^[A-Za-z0-9._-]+$/.test(draft.product_id.trim())) e.product_id = 'Letters, numbers, . _ - only'
    if (!draft.uploads.length && !draft.renderUrls.length) e.inputs = 'Add at least one image, or pick a reference render'
    if (!Number.isFinite(size) || size <= 0) e.true_size_m = 'Enter a size in metres'
    else if (size > 0.2) e.true_size_m = 'That is over 20 cm — did you enter millimetres?'
    return e
  }, [draft, size])

  const addFiles = async (files: FileList | File[] | null) => {
    if (!files) return
    for (const f of Array.from(files)) {
      setUploading((u) => [...u, f.name])
      try {
        const up = await api.upload(f)
        onChange({ ...draftRef.current, uploads: [...draftRef.current.uploads, up] })
      } catch (e) {
        setError(`${f.name}: ${(e as Error).message}`)
      } finally {
        setUploading((u) => u.filter((n) => n !== f.name))
      }
    }
  }
  const draftRef = useRef(draft)
  draftRef.current = draft

  const toggleRender = (url: string) =>
    set('renderUrls', draft.renderUrls.includes(url) ? draft.renderUrls.filter((u) => u !== url) : [...draft.renderUrls, url])

  const submit = async (e: React.FormEvent) => {
    e.preventDefault()
    setTouched(true)
    setError(null)
    if (Object.keys(errors).length) return
    setBusy(true)
    try {
      const b = await api.createBrief({
        asset_id: asset.id,
        product_id: draft.product_id.trim(),
        source: draft.source,
        input_upload_ids: draft.uploads.map((u) => u.id),
        input_render_urls: draft.renderUrls,
        category: draft.category,
        true_size_m: size,
        description: draft.description.trim(),
      })
      onSubmitted(b)
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const src = SOURCES.find((s) => s.id === draft.source)!
  const showErr = (k: string) => touched && errors[k]

  return (
    <form className="brief" onSubmit={submit} noValidate>
      <div className="field">
        <label htmlFor="pid">Product ID</label>
        <input
          id="pid"
          className={`input input--mono ${showErr('product_id') ? 'is-invalid' : ''}`}
          placeholder="e.g. RG-24-0017"
          value={draft.product_id}
          onChange={(e) => set('product_id', e.target.value)}
          autoComplete="off"
        />
        {showErr('product_id') && <p className="field__err">{errors.product_id}</p>}
      </div>

      <div className="field">
        <label>Source</label>
        <div className="source-pick" role="radiogroup">
          {SOURCES.map((s) => (
            <button
              type="button"
              role="radio"
              aria-checked={draft.source === s.id}
              key={s.id}
              className={`source ${draft.source === s.id ? 'on' : ''}`}
              onClick={() => set('source', s.id)}
            >
              <span className="source__icon">{s.icon}</span>
              <span className="source__label">{s.label}</span>
              <span className="source__hint">{s.hint}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="field">
        <label>
          Input images <span className="muted">· {draft.uploads.length + draft.renderUrls.length} selected</span>
        </label>
        <div
          className={`dropzone ${dragOver ? 'is-over' : ''} ${showErr('inputs') ? 'is-invalid' : ''}`}
          onDragOver={(e) => {
            e.preventDefault()
            setDragOver(true)
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={(e) => {
            e.preventDefault()
            setDragOver(false)
            addFiles(e.dataTransfer.files)
          }}
          onClick={() => fileRef.current?.click()}
          role="button"
          tabIndex={0}
        >
          <input ref={fileRef} type="file" multiple accept={src.accept} hidden onChange={(e) => addFiles(e.target.files)} />
          <div className="dropzone__icon">↑</div>
          <div>
            <strong>Drop {src.label.toLowerCase()} files</strong> or <u>browse</u>
            <p className="muted">{src.hint}</p>
          </div>
        </div>
        {(draft.uploads.length > 0 || uploading.length > 0) && (
          <ul className="files">
            {draft.uploads.map((u) => (
              <li key={u.id} className="file">
                {u.content_type?.startsWith('image/') ? <img src={u.url} alt="" /> : <span className="file__ext">{u.file_name.split('.').pop()}</span>}
                <span className="file__name">{u.file_name}</span>
                <span className="muted">{formatBytes(u.size_bytes)}</span>
                <button type="button" className="icon-btn" onClick={() => set('uploads', draft.uploads.filter((x) => x.id !== u.id))} aria-label="Remove">
                  ×
                </button>
              </li>
            ))}
            {uploading.map((n) => (
              <li key={n} className="file file--pending">
                <span className="ring-loader ring-loader--sm ring-loader--dark" />
                <span className="file__name">{n}</span>
                <span className="muted">Uploading…</span>
              </li>
            ))}
          </ul>
        )}
        {asset.renders.length > 0 && (
          <div className="renders">
            <p className="renders__title">
              Example inputs <span className="muted">· reference images of this piece — tap to include</span>
            </p>
            <div className="renders__row">
              {asset.renders.map((r, i) => (
                <button type="button" key={r} className={`render ${draft.renderUrls.includes(r) ? 'on' : ''}`} onClick={() => toggleRender(r)} aria-pressed={draft.renderUrls.includes(r)}>
                  <img src={r} alt={`Render ${i + 1}`} />
                  <span className="render__check">✓</span>
                </button>
              ))}
            </div>
          </div>
        )}
        {showErr('inputs') && <p className="field__err">{errors.inputs}</p>}
      </div>

      <div className="field-row">
        <div className="field">
          <label htmlFor="cat">Category</label>
          <div className="select">
            <select id="cat" className="input" value={draft.category} onChange={(e) => set('category', e.target.value)}>
              {categories.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.label}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className="field">
          <label htmlFor="size">
            True size <span className="muted">· metres</span>
          </label>
          <div className={`input-affix ${showErr('true_size_m') ? 'is-invalid' : ''}`}>
            <input
              id="size"
              className="input input--mono"
              inputMode="decimal"
              value={draft.true_size_m}
              onChange={(e) => set('true_size_m', e.target.value.replace(',', '.'))}
            />
            <span className="input-affix__readout">{Number.isFinite(size) && size > 0 ? `= ${(size * 1000).toFixed(1)} mm` : ''}</span>
          </div>
          {showErr('true_size_m') ? <p className="field__err">{errors.true_size_m}</p> : <p className="field__hint">{cat?.size_hint}</p>}
        </div>
      </div>
      <div className="presets">
        {(PRESETS[draft.category] ?? []).map((p) => (
          <button type="button" key={p.label} className={`pill ${Math.abs(size - p.m) < 1e-6 ? 'on' : ''}`} onClick={() => set('true_size_m', String(p.m))}>
            {p.label}
            <span className="muted">{(p.m * 1000).toFixed(1)}</span>
          </button>
        ))}
      </div>

      <div className="field">
        <label htmlFor="desc">
          Description <span className="muted">· optional, guides the generator</span>
        </label>
        <textarea
          id="desc"
          className="input"
          rows={3}
          maxLength={2000}
          placeholder={draft.category === 'rings' ? '18k yellow gold band, brilliant-cut solitaire, polished finish…' : 'Gold heart drop on a hinged hoop, high polish…'}
          value={draft.description}
          onChange={(e) => set('description', e.target.value)}
        />
        <p className="field__hint field__hint--right">{draft.description.length} / 2000</p>
      </div>

      {error && <div className="notice notice--error">{error}</div>}
      <button className="btn btn--primary btn--block" disabled={busy || uploading.length > 0}>
        {busy ? 'Saving…' : 'Save brief & continue'}
        <span aria-hidden>→</span>
      </button>
    </form>
  )
}
