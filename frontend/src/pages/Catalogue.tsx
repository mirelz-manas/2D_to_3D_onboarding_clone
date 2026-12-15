import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { api, type Asset, type Category } from '../api'

export default function Catalogue() {
  const { category } = useParams()
  const navigate = useNavigate()
  const [cats, setCats] = useState<Category[]>([])
  const [assets, setAssets] = useState<Asset[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api.categories().then(setCats).catch((e) => setError(e.message))
  }, [])

  const active = category ?? cats[0]?.id
  useEffect(() => {
    if (!active) return
    setAssets(null)
    api.assets(active).then(setAssets).catch((e) => setError(e.message))
  }, [active])

  const activeCat = cats.find((c) => c.id === active)

  return (
    <div className="page catalogue">
      <section className="hero">
        <p className="eyebrow">Step 1 of 3 · Choose a piece</p>
        <h1>
          From a single image <em>to a wearable</em> 3D asset.
        </h1>
        <p className="lede">
          Pick a piece, brief it with your images, then choose a task: generate a true-to-scale 3D model to view in 360°
          and try on live, or place the piece on a model shot.
        </p>
      </section>

      <div className="cat-tabs" role="tablist">
        {cats.map((c) => (
          <button
            key={c.id}
            role="tab"
            aria-selected={c.id === active}
            className={`cat-tab ${c.id === active ? 'on' : ''}`}
            onClick={() => navigate(`/c/${c.id}`)}
          >
            <span className="cat-tab__label">{c.label}</span>
            <span className="cat-tab__count">{c.asset_count}</span>
          </button>
        ))}
      </div>

      {error && <div className="notice notice--error">Backend unreachable: {error}. Is it running on :8000?</div>}

      <div className="grid">
        {assets === null
          ? Array.from({ length: 3 }).map((_, i) => <div key={i} className="card card--skeleton" />)
          : assets.map((a, i) => <AssetCard key={a.id} asset={a} index={i} singular={activeCat?.singular ?? ''} />)}
      </div>
    </div>
  )
}

function AssetCard({ asset, index, singular }: { asset: Asset; index: number; singular: string }) {
  // 2D only: reference images. The 3D model does not exist until the user runs 2D -> 3D.
  const hover = asset.renders[2] ?? asset.renders[1]
  return (
    <Link to={`/asset/${asset.id}`} className="card" style={{ animationDelay: `${index * 70}ms` }}>
      <div className="card__media">
        {asset.thumbnail_url ? (
          <>
            <img src={asset.thumbnail_url} alt={asset.name} className="card__img" />
            {hover && <img src={hover} alt="" className="card__img card__img--alt" />}
          </>
        ) : (
          <div className="card__rendering">
            <span className="card__noimg">◇</span>
            <span>No reference images yet</span>
          </div>
        )}
        <span className="card__badge">{asset.renders.length} reference images</span>
      </div>
      <div className="card__body">
        <div>
          <p className="card__kicker">{asset.kicker} · {singular}</p>
          <h3 className="card__title">{asset.name}</h3>
        </div>
        <span className="card__cta" aria-hidden>
          →
        </span>
      </div>
    </Link>
  )
}
