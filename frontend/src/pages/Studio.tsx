import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { api, pollJob, type Asset, type Brief, type Category, type Job, type ModelImage, type ThreeDOutput, type TwoDOutput } from '../api'
import BriefForm, { emptyDraft, type BriefDraft } from '../components/BriefForm'
import CompareSlider from '../components/CompareSlider'

// 3D code (three.js viewer, MediaPipe try-on) is only fetched once a 2D->3D job has produced a GLB.
const Viewer360 = lazy(() => import('../components/Viewer360'))
const TryOn = lazy(() => import('../components/TryOn'))

type StageView = 'viewer' | 'tryon'
type Task = '3d' | '2d'

interface Saved {
  draft: BriefDraft
  brief: Brief | null
  job3d: string | null
  job2d: string | null
  modelImageId: string | null
  task: Task
  /** Model photos the user uploaded (ids prefixed `upload:`), already checked for a hand / face. */
  ownModels?: ModelImage[]
  /** The own photo the 3D piece was last placed on. */
  ownPlaced?: string | null
}

const OWN = 'upload:'

const storeKey = (id: string) => `atelier:${id}`

export default function Studio() {
  const { assetId = '' } = useParams()
  const [asset, setAsset] = useState<Asset | null>(null)
  const [cats, setCats] = useState<Category[]>([])
  const [error, setError] = useState<string | null>(null)
  const [draft, setDraft] = useState<BriefDraft | null>(null)
  const [brief, setBrief] = useState<Brief | null>(null)
  const [editing, setEditing] = useState(true)
  const [job3d, setJob3d] = useState<Job<ThreeDOutput> | null>(null)
  const [job2d, setJob2d] = useState<Job<TwoDOutput> | null>(null)
  const [models, setModels] = useState<ModelImage[]>([])
  const [modelImageId, setModelImageId] = useState<string | null>(null)
  const [view, setView] = useState<StageView>('viewer')
  const [task, setTask] = useState<Task>('3d')
  const [taskErr, setTaskErr] = useState<{ t3?: string; t2?: string }>({})
  const [ownModels, setOwnModels] = useState<ModelImage[]>([])
  const [ownPlaced, setOwnPlaced] = useState<string | null>(null)
  const [photoCheck, setPhotoCheck] = useState<{ busy?: boolean; error?: string }>({})
  // 'tryon' when the backend has the try-on API: every model photo (own uploads too) goes through it.
  const [gen2d, setGen2d] = useState<'tryon' | 'mock'>('mock')
  useEffect(() => {
    api.health().then((h) => setGen2d(h.generator_2d), () => undefined)
  }, [])
  const abort = useRef(new AbortController())

  // ------------------------------------------------------------ load + restore
  useEffect(() => {
    abort.current = new AbortController()
    let alive = true
    Promise.all([api.asset(assetId), api.categories()])
      .then(async ([a, c]) => {
        if (!alive) return
        setAsset(a)
        setCats(c)
        const saved: Saved | null = JSON.parse(sessionStorage.getItem(storeKey(assetId)) ?? 'null')
        setDraft(saved?.draft ?? emptyDraft(a, c.find((x) => x.id === a.category)))
        // Restore the session only if the backend still knows the brief (it may have been reset).
        const stillThere = saved?.brief ? await api.brief(saved.brief.id).then(() => true, () => false) : false
        if (alive && saved?.brief && stillThere) {
          setBrief(saved.brief)
          setEditing(false)
          setModelImageId(saved.modelImageId)
          setTask(saved.task ?? '3d')
          setOwnModels(saved.ownModels ?? [])
          setOwnPlaced(saved.ownPlaced ?? null)
          // Resume polling saved jobs (they are kept in the backend store); forget any it no longer has.
          if (saved.job3d) pollJob<ThreeDOutput>(saved.job3d, setJob3d, abort.current.signal).catch(() => setJob3d(null))
          if (saved.job2d) pollJob<TwoDOutput>(saved.job2d, setJob2d, abort.current.signal).catch(() => setJob2d(null))
        }
      })
      .catch((e) => setError(e.message))
    return () => {
      alive = false
      abort.current.abort()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [assetId])

  const category = brief?.category ?? draft?.category ?? asset?.category ?? ''
  useEffect(() => {
    if (!category) return
    api.modelImages(category).then((m) => {
      setModels(m)
      setModelImageId((cur) => (cur && (cur.startsWith(OWN) || m.some((x) => x.id === cur)) ? cur : (m[0]?.id ?? null)))
    })
  }, [category])

  useEffect(() => {
    if (!draft) return
    const s: Saved = { draft, brief, job3d: job3d?.id ?? null, job2d: job2d?.id ?? null, modelImageId, task, ownModels, ownPlaced }
    sessionStorage.setItem(storeKey(assetId), JSON.stringify(s))
  }, [assetId, draft, brief, job3d?.id, job2d?.id, modelImageId, task, ownModels, ownPlaced])

  // ------------------------------------------------------------ jobs
  const track3d = (id: string) =>
    pollJob<ThreeDOutput>(id, setJob3d, abort.current.signal).catch((e) => e.name !== 'AbortError' && setTaskErr((t) => ({ ...t, t3: e.message })))
  const track2d = (id: string) =>
    pollJob<TwoDOutput>(id, setJob2d, abort.current.signal).catch((e) => e.name !== 'AbortError' && setTaskErr((t) => ({ ...t, t2: e.message })))

  const run3d = async () => {
    if (!brief) return
    setTaskErr((t) => ({ ...t, t3: undefined }))
    try {
      setTask('3d')
      const j = await api.imageTo3d(brief.id)
      setJob3d(j)
      setView('viewer')
      track3d(j.id)
    } catch (e) {
      setTaskErr((t) => ({ ...t, t3: (e as Error).message }))
    }
  }
  const run2d = async () => {
    if (!brief || !modelImageId) return
    setTaskErr((t) => ({ ...t, t2: undefined }))
    setTask('2d')
    if (modelImageId.startsWith(OWN) && gen2d !== 'tryon') {
      // Without the try-on API there is no 2D -> 2D for arbitrary photos: the 3D model is placed on it instead.
      const own = ownModels.find((m) => m.id === modelImageId)
      if (own) {
        setJob2d(null)
        setOwnPlaced(own.url)
      }
      return
    }
    setOwnPlaced(null)
    try {
      const j = await api.imageToImage(brief.id, modelImageId)
      setJob2d(j)
      track2d(j.id)
    } catch (e) {
      setTaskErr((t) => ({ ...t, t2: (e as Error).message }))
    }
  }

  /** Upload a model photo after checking it shows a hand (rings) or a face (earrings). */
  const onOwnPhoto = async (file?: File) => {
    if (!file) return
    setPhotoCheck({ busy: true })
    const local = URL.createObjectURL(file)
    try {
      const img = new Image()
      img.src = local
      const { checkModelPhoto } = await import('../tryon/tracking')
      const check = await checkModelPhoto(img, category)
      if (!check.ok) {
        setPhotoCheck({ error: check.message })
        return
      }
      const up = await api.upload(file)
      const m: ModelImage = { id: `${OWN}${up.id}`, category, label: 'Your photo', detail: check.message, url: up.url }
      setOwnModels((o) => [...o, m])
      setModelImageId(m.id)
      setPhotoCheck({})
    } catch (e) {
      setPhotoCheck({ error: `Could not check this photo: ${(e as Error).message}` })
    } finally {
      URL.revokeObjectURL(local)
    }
  }

  const onBrief = (b: Brief) => {
    setBrief(b)
    setEditing(false)
    setJob3d(null)
    setJob2d(null)
    setOwnPlaced(null)
  }

  if (error) return <div className="page"><div className="notice notice--error">{error}</div></div>
  if (!asset || !draft) return <div className="page page--center"><div className="ring-loader ring-loader--dark" /></div>

  const catMeta = cats.find((c) => c.id === category)
  const generated = job3d?.status === 'succeeded' ? job3d.output : null
  const generating = isRunning(job3d)
  const hasResults = !!job3d || !!job2d
  // 1 Piece (chosen in the library) · 2 Brief & task · 3 Results
  const step = !brief || editing || !hasResults ? 2 : 3
  // 2D inputs shown on the stage until a GLB exists
  const inputImages =
    brief && !editing
      ? [...brief.input_upload_ids.map((id) => `/api/uploads/${id}`), ...brief.input_render_urls]
      : [...draft.uploads.filter((u) => u.content_type?.startsWith('image/')).map((u) => u.url), ...draft.renderUrls]
  const stageImages = inputImages.length ? inputImages : asset.renders
  const allModels = [...models, ...ownModels]
  const selModel = allModels.find((m) => m.id === modelImageId) ?? null
  // A finished 2D result is shown only while its model shot is the selected one.
  const result2d =
    job2d?.status === 'succeeded' && job2d.output && selModel && job2d.output.model_image_url === selModel.url ? job2d.output : null
  const ownShown = !!(ownPlaced && generated && selModel?.url === ownPlaced && gen2d !== 'tryon')
  // Own photos need the 3D model only when there is no try-on API.
  const needs3d = !!selModel?.id.startsWith(OWN) && !generated && gen2d !== 'tryon'

  return (
    <div className="page studio">
      <div className="studio__head">
        <nav className="crumbs">
          <Link to="/">Library</Link>
          <span>/</span>
          <Link to={`/c/${asset.category}`}>{cats.find((c) => c.id === asset.category)?.label ?? asset.category}</Link>
          <span>/</span>
          <b>{asset.name}</b>
        </nav>
        <ol className="stepper">
          {['Piece', 'Brief & task', 'Results'].map((s, i) => (
            <li key={s} className={i + 1 < step ? 'done' : i + 1 === step ? 'on' : ''}>
              {i === 0 ? (
                <Link to={`/c/${asset.category}`} className="stepper__link" title="Back to the library">
                  <span className="stepper__n">✓</span>
                  {s}
                </Link>
              ) : (
                <>
                  <span className="stepper__n">{i + 1 < step ? '✓' : i + 1}</span>
                  {s}
                </>
              )}
            </li>
          ))}
        </ol>
      </div>

      <div className="studio__grid">
        {/* ------------------------------------------------ stage: follows the selected task */}
        {task === '3d' ? (
          <section className={`stage ${generated ? '' : 'stage--light'}`}>
            <div className="stage__top">
              <div>
                <p className={`eyebrow ${generated ? 'eyebrow--light' : ''}`}>
                  {generated ? `Generated 3D model · ${job3d!.id}` : generating ? '2D → 3D · generating' : brief && !editing ? 'Brief inputs' : 'Input images'}
                </p>
                <h2 className="stage__title">{generated ? brief?.product_id : asset.name}</h2>
              </div>
              {generated && (
                <div className="seg seg--glass seg--lg">
                  <button className={view === 'viewer' ? 'on' : ''} onClick={() => setView('viewer')}>360° Viewer</button>
                  <button className={view === 'tryon' ? 'on' : ''} onClick={() => setView('tryon')}>Live try-on</button>
                </div>
              )}
            </div>
            <div className="stage__body">
              {generated ? (
                <Suspense fallback={<div className="viewer__loading"><div className="ring-loader" /><span>Loading 3D…</span></div>}>
                  {view === 'tryon' ? (
                    <TryOn
                      mode="camera"
                      url={generated.glb_url}
                      category={category}
                      trueSizeM={generated.true_size_m}
                      fakecamPhoto={models[0]?.url}
                      captureName={brief?.product_id}
                    />
                  ) : (
                    <Viewer360 key={generated.glb_url} url={generated.glb_url} category={category} trueSizeM={generated.true_size_m} />
                  )}
                </Suspense>
              ) : (
                <InputStage images={stageImages} job={generating ? job3d : null} onRun={brief && !editing && !generating ? run3d : undefined} />
              )}
            </div>
          </section>
        ) : (
          <section className={`stage ${ownShown ? '' : 'stage--light'}`}>
            <div className="stage__top">
              <div>
                <p className={`eyebrow ${ownShown ? 'eyebrow--light' : ''}`}>
                  {ownShown
                    ? 'Virtual placement · your photo'
                    : isRunning(job2d)
                      ? '2D → 2D · placing'
                      : result2d
                        ? `Placed on model · ${job2d!.id}`
                        : 'Model shot'}
                </p>
                <h2 className="stage__title">{ownShown || result2d ? brief?.product_id : (selModel?.label ?? asset.name)}</h2>
              </div>
            </div>
            <div className="stage__body">
              {ownShown && generated ? (
                <Suspense fallback={<div className="viewer__loading"><div className="ring-loader" /><span>Placing…</span></div>}>
                  <TryOn mode="photo" photo={ownPlaced!} url={generated.glb_url} category={category} trueSizeM={generated.true_size_m} />
                </Suspense>
              ) : result2d ? (
                <div className="inputs-stage">
                  <CompareSlider before={result2d.before_url ?? result2d.model_image_url} after={result2d.image_url} />
                  {result2d.synthetic_fixture && <span className="chip chip--outline">Placeholder fixture</span>}
                </div>
              ) : (
                <div className="inputs-stage">
                  <div className={`inputs-stage__hero ${isRunning(job2d) ? 'is-generating' : ''}`}>
                    {selModel ? <img key={selModel.url} src={selModel.url} alt={selModel.label} /> : <span className="muted">No model shot selected</span>}
                    {isRunning(job2d) && <GenOverlay job={job2d!} />}
                  </div>
                  <div className="locked-3d">
                    <span className="locked-3d__icon">◐</span>
                    <div>
                      <b>Not placed yet</b>
                      <span className="muted">
                        {needs3d
                          ? 'Your own photos are placed with the generated 3D model: run 2D → 3D first.'
                          : 'Run Place on model to put the piece on this shot.'}
                      </span>
                    </div>
                  </div>
                </div>
              )}
            </div>
          </section>
        )}

        {/* ------------------------------------------------ panel */}
        <aside className="panel">
          <section className={`block ${editing ? 'block--active' : ''}`}>
            <header className="block__head">
              <span className="block__n">01</span>
              <div>
                <h3>Product brief</h3>
                <p className="muted">What the generator should know about this piece.</p>
              </div>
              {!editing && (
                <button className="btn btn--ghost btn--sm" onClick={() => setEditing(true)}>
                  Edit
                </button>
              )}
            </header>
            {editing ? (
              <BriefForm asset={asset} categories={cats} draft={draft} onChange={setDraft} onSubmitted={onBrief} />
            ) : (
              brief && <BriefSummary brief={brief} cat={catMeta} />
            )}
          </section>

          <section className={`block ${!editing && brief ? 'block--active' : 'block--locked'}`}>
            <header className="block__head">
              <span className="block__n">02</span>
              <div>
                <h3>Choose a task</h3>
                <p className="muted">Both run from the same brief. You can run one, then the other.</p>
              </div>
            </header>

            <div className="task-pick" role="tablist">
              <TaskTile
                on={task === '3d'}
                onClick={() => setTask('3d')}
                kind="2D → 3D"
                title="3D model"
                hint="True-to-scale GLB, 360° view and live try-on"
                job={job3d}
              />
              <TaskTile
                on={task === '2d'}
                onClick={() => setTask('2d')}
                kind="2D → 2D"
                title="Place on model"
                hint="Composite onto a saved model shot"
                job={job2d}
                done={!!ownPlaced && !!generated}
              />
            </div>

            {task === '3d' ? (
              <div className="task">
                <p className="muted">
                  Reconstructs a GLB from your {brief ? `${brief.input_upload_ids.length + brief.input_render_urls.length} input image(s)` : 'inputs'}, calibrated to{' '}
                  {brief ? `${(brief.true_size_m * 1000).toFixed(1)} mm` : 'the true size'}. The model, 360° viewer and try-on appear once it finishes.
                </p>
                <JobBlock job={job3d} error={taskErr.t3} />
                {generated && (
                  <div className="task__result">
                    {generated.markers && (
                      <p className={generated.markers.status === 'added' && !generated.markers.warnings?.length ? 'muted' : 'notice notice--warn'}>
                        {generated.markers.status === 'added'
                          ? 'Try-on markers added (occlusion + attach plane).'
                          : generated.markers.status === 'skipped'
                            ? 'No try-on markers for this category; try-on uses estimated placement.'
                            : 'Try-on markers could not be generated; try-on uses estimated placement.'}
                        {generated.markers.warnings?.map((w) => <span key={w}> {w}.</span>)}
                      </p>
                    )}
                  </div>
                )}
                {!isRunning(job3d) && (
                  <button className="btn btn--primary btn--block" disabled={!brief || editing} onClick={run3d}>
                    {generated ? 'Regenerate 3D model' : 'Generate 3D model'}
                    <span aria-hidden>→</span>
                  </button>
                )}
              </div>
            ) : (
              <div className="task">
                <p className="muted">
                  Pick a saved model shot for {catMeta?.label.toLowerCase() ?? 'this category'}, or upload your own photo
                  {category === 'rings' ? ' of a hand' : ' showing a face and ear'}. The result appears on the left.
                </p>
                <div className="models">
                  {allModels.map((m) => (
                    <button key={m.id} className={`model ${modelImageId === m.id ? 'on' : ''}`} onClick={() => setModelImageId(m.id)} disabled={isRunning(job2d)}>
                      <img src={m.url} alt={m.label} />
                      <span className="model__label">
                        <b>{m.label}</b>
                        <span>{m.detail}</span>
                      </span>
                    </button>
                  ))}
                  <label className={`model model--add ${photoCheck.busy ? 'is-busy' : ''}`} title="Upload your own model photo">
                    <input
                      type="file"
                      accept="image/jpeg,image/png,image/webp"
                      disabled={photoCheck.busy || isRunning(job2d)}
                      onChange={(e) => {
                        onOwnPhoto(e.target.files?.[0])
                        e.target.value = ''
                      }}
                    />
                    <span className="model--add__icon">{photoCheck.busy ? <span className="ring-loader ring-loader--dark" /> : '+'}</span>
                    <span className="model__label">
                      <b>{photoCheck.busy ? 'Checking photo…' : 'Upload your own'}</b>
                      <span>{category === 'rings' ? 'Hand must be visible' : 'Face and ear visible'}</span>
                    </span>
                  </label>
                </div>
                {photoCheck.error && <div className="notice notice--error">{photoCheck.error}</div>}
                {needs3d && (
                  <p className="notice notice--warn">Your own photos are placed with the generated 3D model. Run 2D → 3D first.</p>
                )}
                <JobBlock job={job2d} error={taskErr.t2} />
                {!isRunning(job2d) && (
                  <button
                    className="btn btn--primary btn--block"
                    disabled={!brief || editing || !selModel || needs3d}
                    onClick={run2d}
                  >
                    {result2d || ownShown ? 'Run again' : 'Place on model'}
                    <span aria-hidden>→</span>
                  </button>
                )}
              </div>
            )}
          </section>
        </aside>
      </div>
    </div>
  )
}

const isRunning = (j: Job<unknown> | null) => !!j && (j.status === 'queued' || j.status === 'running')

function TaskTile({ on, onClick, kind, title, hint, job, done }: { on: boolean; onClick: () => void; kind: string; title: string; hint: string; job: Job<unknown> | null; done?: boolean }) {
  const badge = done && !isRunning(job) ? 'Done' : !job ? null : job.status === 'succeeded' ? 'Done' : isRunning(job) ? `${Math.round(job.progress * 100)}%` : null
  return (
    <button role="tab" aria-selected={on} className={`task-tile ${on ? 'on' : ''}`} onClick={onClick}>
      <span className="task__kind">{kind}</span>
      <span className="task-tile__title">{title}</span>
      <span className="task-tile__hint">{hint}</span>
      {badge && <span className={`task-tile__badge ${badge === 'Done' ? 'is-done' : ''}`}>{badge}</span>}
    </button>
  )
}

/** Pre-generation stage: only 2D content (the brief's input images), plus the generation state. */
function InputStage({ images, job, onRun }: { images: string[]; job: Job<unknown> | null; onRun?: () => void }) {
  const [active, setActive] = useState(0)
  const hero = images[Math.min(active, images.length - 1)]
  return (
    <div className="inputs-stage">
      <div className={`inputs-stage__hero ${job ? 'is-generating' : ''}`}>
        {hero ? <img key={hero} src={hero} alt="Input" /> : <span className="muted">No input images yet</span>}
        {job && <GenOverlay job={job} />}
      </div>
      {images.length > 1 && (
        <div className="inputs-stage__thumbs">
          {images.map((u, i) => (
            <button key={u} className={`thumb thumb--light ${i === active ? 'on' : ''}`} onClick={() => setActive(i)}>
              <img src={u} alt="" />
            </button>
          ))}
        </div>
      )}
      {!job && (
        <div className="locked-3d">
          <span className="locked-3d__icon">⬡</span>
          <div>
            <b>3D model not generated yet</b>
            <span className="muted">Run 2D → 3D to create the GLB, then view it in 360° and try it on.</span>
          </div>
          {onRun && (
            <button className="btn btn--primary btn--sm" onClick={onRun}>
              Generate
            </button>
          )}
        </div>
      )}
    </div>
  )
}

function GenOverlay({ job }: { job: Job<unknown> }) {
  return (
    <div className="gen-overlay">
      <div className="gen-overlay__scan" />
      <div className="gen-overlay__card">
        <div className="ring-loader ring-loader--dark" />
        <div>
          <b>{job.stage_detail ?? job.stage}…</b>
          <span className="muted">
            {Math.round(job.progress * 100)}% · about {Math.ceil(job.eta_seconds)}s left
            {job.provider === 'meshy' ? ' · Meshy' : job.provider === 'tryon' ? ' · Try-on API' : ''}
          </span>
        </div>
      </div>
    </div>
  )
}

function JobBlock({ job, error }: { job: Job<unknown> | null; error?: string }) {
  if (error) return <div className="notice notice--error">{error}</div>
  if (job?.status === 'failed')
    return (
      <div className="notice notice--error">
        {job.error ?? 'Generation failed.'}
        {job.meshy_task_id && <span className="muted"> · Meshy task {job.meshy_task_id}</span>}
        {job.provider_job_id && <span className="muted"> · Try-on job {job.provider_job_id}</span>}
      </div>
    )
  if (!job || job.status === 'succeeded') return null
  const current = job.stages.indexOf(job.stage)
  return (
    <div className="job">
      <div className="job__bar">
        <i style={{ width: `${Math.round(job.progress * 100)}%` }} />
      </div>
      <div className="job__meta">
        <span>{job.stage_detail ?? job.stage}…</span>
        <span className="muted">
          {job.eta_seconds.toFixed(0)}s ·{' '}
          {job.provider === 'meshy' ? `Meshy ${job.meshy_task_id ?? ''}` : job.provider === 'tryon' ? `Try-on ${job.provider_job_id ?? '(starting)'}` : job.id}
        </span>
      </div>
      <ol className="job__stages">
        {job.stages.map((s, i) => (
          <li key={s} className={i < current ? 'done' : i === current ? 'on' : ''}>
            {s}
          </li>
        ))}
      </ol>
    </div>
  )
}

function BriefSummary({ brief, cat }: { brief: Brief; cat?: Category }) {
  const inputs = [...brief.input_upload_ids.map((id) => `/api/uploads/${id}`), ...brief.input_render_urls]
  return (
    <dl className="summary">
      <div>
        <dt>Product ID</dt>
        <dd className="mono">{brief.product_id}</dd>
      </div>
      <div>
        <dt>Source</dt>
        <dd>{{ image: 'Photo', sketch: 'Sketch', cad: 'CAD file' }[brief.source]}</dd>
      </div>
      <div>
        <dt>Category</dt>
        <dd>{cat?.label ?? brief.category}</dd>
      </div>
      <div>
        <dt>True size</dt>
        <dd className="mono">
          {brief.true_size_m} m <span className="muted">({(brief.true_size_m * 1000).toFixed(1)} mm)</span>
        </dd>
      </div>
      {brief.description && (
        <div className="summary__wide">
          <dt>Description</dt>
          <dd>{brief.description}</dd>
        </div>
      )}
      <div className="summary__wide">
        <dt>Inputs · {inputs.length}</dt>
        <dd className="summary__inputs">
          {inputs.map((u) => (
            <img key={u} src={u} alt="" onError={(e) => ((e.target as HTMLImageElement).style.display = 'none')} />
          ))}
        </dd>
      </div>
    </dl>
  )
}
