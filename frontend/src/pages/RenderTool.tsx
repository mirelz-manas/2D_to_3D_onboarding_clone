import { useEffect, useState } from 'react'
import { api, type Asset } from '../api'
import { renderAsset } from '../three/renderViews'

/**
 * Dev-only fixture tool (/tools/renders): renders the 2D reference images shown in the
 * library and offered as example inputs. It is the only screen that loads a library GLB
 * outside of a 2D->3D generation result. Not linked from the product UI.
 */
export default function RenderTool() {
  const [assets, setAssets] = useState<Asset[]>([])
  const [progress, setProgress] = useState<Record<string, number>>({})

  useEffect(() => {
    api.assets().then(setAssets)
  }, [])

  const run = async (force: boolean) => {
    for (const a of assets) {
      if (!force && a.renders.length >= 6) continue
      const updated = await renderAsset(a, (p) => setProgress((s) => ({ ...s, [a.id]: p })), force)
      setAssets((list) => list.map((x) => (x.id === a.id ? updated : x)))
    }
  }

  return (
    <div className="page">
      <p className="eyebrow">Dev tool</p>
      <h1 className="tool__title">Reference renders</h1>
      <p className="muted">Renders 6 views of each library GLB into backend/fixtures/renders. Run once after adding assets.</p>
      <div className="task__actions" style={{ margin: '18px 0' }}>
        <button className="btn btn--primary btn--sm" onClick={() => run(false)}>Render missing</button>
        <button className="btn btn--ghost btn--sm" onClick={() => run(true)}>Re-render all</button>
      </div>
      <div className="tool__list">
        {assets.map((a) => (
          <div key={a.id} className="tool__row">
            <b>{a.name}</b>
            <span className="muted mono">{a.id}</span>
            <span className="muted">{progress[a.id] !== undefined && progress[a.id] < 1 ? `${Math.round(progress[a.id] * 100)}%` : `${a.renders.length} views`}</span>
            <div className="tool__thumbs">
              {a.renders.map((r) => (
                <img key={r} src={`${r}?v=${a.renders.length}-${progress[a.id] ?? 0}`} alt="" />
              ))}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
